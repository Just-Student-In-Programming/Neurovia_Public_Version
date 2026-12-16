"""Music search, provider orchestration, downloads, and Shazam recognition."""

import asyncio
import contextvars
import logging
import re
import threading
import time
from datetime import datetime

import requests
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, cast

import yt_dlp
from shazamio import Shazam

from services.music_ranking import (
    assess_music_candidate,
    classify_music_version,
    rank_music_results,
)
from storage.sqlite_music_cache import SQLiteMusicCache
from services.vk_public_music_service import VKPublicMusicService

import config

logger = logging.getLogger("music.provider")

CANDIDATE_SEARCH_TIMEOUT = 65
PROVIDER_SEARCH_TIMEOUT = 45
PROVIDER_SLOT_WAIT_TIMEOUT = 5.0
DOWNLOAD_SLOT_WAIT_TIMEOUT = 15.0
DOWNLOAD_TIMEOUT_SECONDS = 180.0
PROVIDER_SEARCH_GRACE = 5
_ALLOWED_MUSIC_HOSTS = frozenset({
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "soundcloud.com", "www.soundcloud.com", "m.soundcloud.com",
    "on.soundcloud.com", "api-v2.soundcloud.com", "api.soundcloud.com",
    "vk.com",
})
_VK_AUDIO_CDN_SUFFIXES = (".vkuseraudio.net", ".useraudio.net")


class _ProviderRateLimiter:
    """Reserve evenly spaced request start times without holding a lock while waiting."""

    def __init__(self, min_interval_seconds: float) -> None:
        if min_interval_seconds < 0:
            raise ValueError("min_interval_seconds cannot be negative")
        self.min_interval_seconds = min_interval_seconds
        self._lock = threading.Lock()
        self._next_allowed_at = 0.0

    def acquire(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout: float = 5.0,
    ) -> bool:
        now = time.monotonic()
        with self._lock:
            scheduled_at = max(now, self._next_allowed_at)
            if scheduled_at - now > timeout:
                return False
            self._next_allowed_at = scheduled_at + self.min_interval_seconds

        while True:
            if cancel_event is not None and cancel_event.is_set():
                return False
            remaining = scheduled_at - time.monotonic()
            if remaining <= 0:
                return True
            wait_for = min(0.25, remaining)
            if cancel_event is not None:
                if cancel_event.wait(wait_for):
                    return False
            else:
                time.sleep(wait_for)


class _YtDlpLogger:
    """Route sanitized yt-dlp messages through the application logger."""

    @staticmethod
    def _sanitize(message: str) -> str:
        lines = str(message).splitlines()
        first_line = lines[0][:300] if lines else ""
        return re.sub(r"https?://\S+", "[url]", first_line)

    @staticmethod
    def _is_age_restriction(message: str) -> bool:
        normalized = str(message).casefold()
        return (
            "sign in to confirm your age" in normalized
            or "confirm your age" in normalized
            or "age-restricted" in normalized
        )

    @staticmethod
    def _is_transient_network_error(message: str) -> bool:
        normalized = str(message).casefold()
        return any(
            marker in normalized
            for marker in (
                "read timed out",
                "connect timeout",
                "handshake operation timed out",
                "connection reset",
                "temporary failure in name resolution",
                "name or service not known",
            )
        )

    def debug(self, message: str) -> None:
        logger.debug("%s", self._sanitize(message))

    def warning(self, message: str) -> None:
        logger.warning("%s", self._sanitize(message))

    def error(self, message: str) -> None:
        if self._is_age_restriction(message):
            logger.debug("YouTube пропустил ролик с возрастным ограничением.")
            return
        if self._is_transient_network_error(message):
            first_line = self._sanitize(message)
            first_line = re.sub(r"^\s*ERROR:\s*", "", first_line, flags=re.IGNORECASE)
            logger.warning(
                "Временная сетевая ошибка yt-dlp: %s",
                first_line,
            )
            return
        logger.error("%s", self._sanitize(message))


def _submit_with_context(executor, function, *args, **kwargs):
    """Submit work with the caller's request context copied into the worker."""
    context = contextvars.copy_context()
    return executor.submit(context.run, function, *args, **kwargs)


class MusicService:
    """Поиск, скачивание и распознавание музыки."""

    def __init__(self):
        self._search_executor = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="music-search",
        )
        self._candidate_executor = ThreadPoolExecutor(
            max_workers=6,
            thread_name_prefix="music-candidate-provider",
        )
        self._vk_public_service = VKPublicMusicService()
        self._youtube_metadata_semaphore = threading.BoundedSemaphore(2)
        self._youtube_search_semaphore = threading.BoundedSemaphore(3)
        self._soundcloud_search_semaphore = threading.BoundedSemaphore(2)
        self._download_semaphore = threading.BoundedSemaphore(3)
        # Shazam runs synchronously inside TeleBot handler threads; keep its
        # network-bound concurrency low so voice bursts cannot starve polling.
        self._shazam_semaphore = threading.BoundedSemaphore(2)
        # Keep provider request starts spaced under bursts from multiple users.
        self._youtube_rate_limiter = _ProviderRateLimiter(0.25)
        self._soundcloud_rate_limiter = _ProviderRateLimiter(0.4)
        self._youtube_stats_rate_limiter = _ProviderRateLimiter(0.25)
        self._music_cache = None
        if getattr(config, "MUSIC_CACHE_ENABLED", True):
            try:
                self._music_cache = SQLiteMusicCache(
                    config.MUSIC_CACHE_DB_PATH,
                    max_db_bytes=config.MUSIC_CACHE_MAX_BYTES,
                    max_memory_bytes=config.MUSIC_CACHE_MEMORY_BYTES,
                    max_track_records=config.MUSIC_CACHE_MAX_TRACKS,
                    default_ttl_seconds=config.MUSIC_SEARCH_CACHE_TTL_SECONDS,
                )
            except Exception:
                logger.exception("Music SQLite cache is unavailable; continuing without disk cache.")

    def _enrich_youtube_metadata(
        self,
        results: list[dict],
        cancel_event: threading.Event | None = None,
    ) -> list[dict]:
        """Fetch public statistics for a small batch of YouTube video IDs."""
        if cancel_event is not None and cancel_event.is_set():
            return results

        cache = getattr(self, "_music_cache", None)
        if cache is not None:
            for result in results:
                cached = cache.get_track_metadata(
                    str(result.get("source") or "unknown"),
                    track_id=str(result.get("track_id") or "") or None,
                    url=str(result.get("url") or "") or None,
                )
                if cached:
                    for field in (
                        "channel", "channel_id", "view_count", "like_count",
                        "upload_date", "published_timestamp", "live_status",
                    ):
                        if result.get(field) in (None, 0, "") and cached.get(field) is not None:
                            result[field] = cached[field]

        api_key = getattr(config, "YOUTUBE_API_KEY", None)
        if not api_key or (cancel_event is not None and cancel_event.is_set()):
            return results

        video_ids = list(dict.fromkeys(
            str(item.get("track_id"))
            for item in results
            if item.get("source") == "YouTube" and item.get("track_id")
        ))[:50]
        if not video_ids or not self._youtube_metadata_semaphore.acquire(blocking=False):
            return results

        if not self._youtube_stats_rate_limiter.acquire(
            cancel_event=cancel_event,
            timeout=PROVIDER_SLOT_WAIT_TIMEOUT,
        ):
            self._youtube_metadata_semaphore.release()
            return results

        try:
            response = requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={
                    "part": "snippet,statistics,contentDetails",
                    "id": ",".join(video_ids),
                    "key": api_key,
                },
                timeout=(2.0, 4.0),
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                return results

            by_id = {
                str(item.get("id")): item
                for item in payload.get("items", [])
                if isinstance(item, dict) and item.get("id")
            }
            for result in results:
                metadata = by_id.get(str(result.get("track_id") or ""))
                if not metadata:
                    continue

                snippet = metadata.get("snippet") or {}
                statistics = metadata.get("statistics") or {}
                if snippet.get("channelTitle"):
                    result["channel"] = snippet["channelTitle"]
                    result["artist"] = result.get("artist") or snippet["channelTitle"]
                if snippet.get("channelId"):
                    result["channel_id"] = snippet["channelId"]
                if snippet.get("publishedAt"):
                    published_at = str(snippet["publishedAt"])
                    result["upload_date"] = published_at[:10].replace("-", "")
                    try:
                        result["published_timestamp"] = datetime.fromisoformat(
                            published_at.replace("Z", "+00:00")
                        ).timestamp()
                    except ValueError:
                        pass
                for api_field, result_field in (
                    ("viewCount", "view_count"),
                    ("likeCount", "like_count"),
                ):
                    value = statistics.get(api_field)
                    if value is not None:
                        try:
                            result[result_field] = int(value)
                        except (TypeError, ValueError):
                            continue
                if snippet.get("liveBroadcastContent"):
                    result["live_status"] = snippet["liveBroadcastContent"]

                content_details = metadata.get("contentDetails") or {}
                duration = content_details.get("duration")
                if duration:
                    duration_match = re.fullmatch(
                        r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?",
                        str(duration),
                    )
                    if duration_match:
                        hours, minutes, seconds = (
                            int(value or 0)
                            for value in duration_match.groups()
                        )
                        result["duration"] = hours * 3600 + minutes * 60 + seconds

            logger.debug(
                "[MUSIC][YOUTUBE][STATS] requested=%s returned=%s",
                len(video_ids),
                len(by_id),
            )
        except (requests.RequestException, ValueError, TypeError) as exc:
            logger.warning(
                "[MUSIC][YOUTUBE][STATS_UNAVAILABLE] error_type=%s",
                type(exc).__name__,
            )
        finally:
            self._youtube_metadata_semaphore.release()

        return results

    @staticmethod
    def _clean_provider_query_part(value: str) -> str:
        """Remove Genius annotations while preserving meaningful title metadata."""
        cleaned = str(value or "")
        cleaned = re.sub(r"\[[^\]]*\]", " ", cleaned)
        cleaned = re.sub(
            r"\(\s*(?:prod\.?\s*[^)]*|official(?:\s+[^)]*)?|lyrics?|lyric\s+video|remastered)\s*\)",
            " ",
            cleaned,
            flags=re.IGNORECASE,
        )
        return " ".join(cleaned.split())

    def _build_ydl_options(self, options: dict) -> dict:
        """Добавляет настройки внешних программ, если они доступны."""
        extractor_args = options.setdefault("extractor_args", {})
        youtube_args = extractor_args.setdefault("youtube", {})
        youtube_args.setdefault("player_client", ["android_vr", "web"])

        if config.NODE_PATH:
            options["js_runtimes"] = {
                "node": {
                    "path": str(config.NODE_PATH),
                }
            }

        if config.FFMPEG_PATH:
            options["ffmpeg_location"] = str(config.FFMPEG_PATH)

        return options

    @staticmethod
    def _filter_unwanted_variants(results: list[dict], query: str) -> list[dict]:
        """Exclude karaoke/instrumental copies unless the user asked for them."""
        requested_variant = classify_music_version(query)
        if requested_variant in {"karaoke", "instrumental"}:
            return results

        filtered = []
        for item in results:
            version = classify_music_version(item.get("title"))
            if version in {"karaoke", "instrumental"}:
                logger.debug(
                    "[MUSIC][FILTER][REJECTED] karaoke/instrumental result: %s",
                    item.get("title", "Без названия"),
                )
                continue
            filtered.append(item)
        return filtered

    @staticmethod
    def _acquire_provider_slot(
        semaphore: threading.BoundedSemaphore,
        cancel_event: threading.Event | None,
        timeout: float,
    ) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if semaphore.acquire(timeout=min(0.25, remaining)):
                if cancel_event is not None and cancel_event.is_set():
                    semaphore.release()
                    return False
                return True

    def _search_soundcloud(
        self,
        query: str,
        max_results: int,
        cancel_event: threading.Event | None = None,
    ) -> list[dict]:
        logger.debug("[MUSIC][SOURCE][SOUNDCLOUD][START] query_len=%s", len(query))
        if not self._acquire_provider_slot(
            self._soundcloud_search_semaphore,
            cancel_event,
            PROVIDER_SLOT_WAIT_TIMEOUT,
        ):
            if cancel_event is None or not cancel_event.is_set():
                logger.warning("[MUSIC][SOURCE][SOUNDCLOUD][CAPACITY_TIMEOUT]")
            return []

        if not self._soundcloud_rate_limiter.acquire(
            cancel_event=cancel_event,
            timeout=PROVIDER_SLOT_WAIT_TIMEOUT,
        ):
            self._soundcloud_search_semaphore.release()
            if cancel_event is None or not cancel_event.is_set():
                logger.warning("[MUSIC][SOURCE][SOUNDCLOUD][RATE_LIMIT_WAIT_TIMEOUT]")
            return []

        options: dict[str, Any] = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "default_search": f"scsearch{max_results * 2}:",
            "extract_flat": "in_playlist",
            "cachedir": False,
            "socket_timeout": 15,
            "retries": 1,
            "extractor_retries": 1,
            "logger": _YtDlpLogger(),
        }

        results = []
        provider_error = False

        try:
            if cancel_event is not None and cancel_event.is_set():
                return []
            self._build_ydl_options(options)
            with yt_dlp.YoutubeDL(cast(Any, options)) as ydl:
                info = ydl.extract_info(f"scsearch{max_results * 2}:{query}", download=False)

            if info and "entries" in info:
                for entry in info["entries"]:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    if not entry:
                        continue

                    duration = entry.get("duration") or 0

                    if duration and not 25 <= duration <= 600:
                        continue

                    url = next(
                        (
                            str(candidate_url)
                            for candidate_url in (
                                entry.get("webpage_url"),
                                entry.get("url"),
                            )
                            if candidate_url
                            and self._is_allowed_music_url(str(candidate_url))
                        ),
                        None,
                    )
                    if not url:
                        continue

                    results.append(
                        {
                            "title": entry.get("title", "Без названия"),
                            "artist": entry.get("uploader", "SoundCloud"),
                            "url": url,
                            "duration": duration,
                            "source": "SoundCloud",
                            "track_id": entry.get("id"),
                            "channel": entry.get("channel") or entry.get("uploader"),
                            "channel_id": entry.get("channel_id") or entry.get("uploader_id"),
                            "view_count": entry.get("view_count"),
                            "like_count": entry.get("like_count"),
                            "upload_date": entry.get("upload_date") or entry.get("release_date"),
                            "published_timestamp": entry.get("release_timestamp") or entry.get("timestamp"),
                            "live_status": entry.get("live_status"),
                        }
                    )

        except yt_dlp.utils.DownloadError as exc:
            provider_error = True
            message = str(exc)
            first_line = _YtDlpLogger._sanitize(message)
            if _YtDlpLogger._is_transient_network_error(message):
                logger.warning(
                    "[MUSIC][SOURCE][SOUNDCLOUD][NETWORK_ERROR] query_len=%s error=%s",
                    len(query),
                    first_line,
                )
            else:
                logger.warning(
                    "[MUSIC][SOURCE][SOUNDCLOUD][ERROR] query_len=%s error=%s",
                    len(query),
                    first_line,
                )
        except Exception:
            provider_error = True
            logger.exception("[MUSIC][SOURCE][SOUNDCLOUD][ERROR] query_len=%s", len(query))
        finally:
            self._soundcloud_search_semaphore.release()

        results = self._filter_unwanted_variants(results, query)
        logger.debug(
            "[MUSIC][SOURCE][SOUNDCLOUD][%s] query_len=%s results=%s",
            "SUCCESS" if results else ("ERROR" if provider_error else "NO_RESULTS"),
            len(query),
            len(results),
        )
        return results

    def _search_youtube(
        self,
        query: str,
        max_results: int,
        cancel_event: threading.Event | None = None,
    ) -> list[dict]:
        logger.debug("[MUSIC][SOURCE][YOUTUBE][START] query_len=%s", len(query))
        if not self._acquire_provider_slot(
            self._youtube_search_semaphore,
            cancel_event,
            PROVIDER_SLOT_WAIT_TIMEOUT,
        ):
            if cancel_event is None or not cancel_event.is_set():
                logger.warning("[MUSIC][SOURCE][YOUTUBE][CAPACITY_TIMEOUT]")
            return []

        if not self._youtube_rate_limiter.acquire(
            cancel_event=cancel_event,
            timeout=PROVIDER_SLOT_WAIT_TIMEOUT,
        ):
            self._youtube_search_semaphore.release()
            if cancel_event is None or not cancel_event.is_set():
                logger.warning("[MUSIC][SOURCE][YOUTUBE][RATE_LIMIT_WAIT_TIMEOUT]")
            return []

        options: dict[str, Any] = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "default_search": f"ytsearch{max_results * 2}:",
            # Search metadata only; resolve the selected video during download.
            # Expanding every result here makes exact-track searches needlessly slow.
            "extract_flat": "in_playlist",
            "cachedir": False,
            "socket_timeout": 15,
            "retries": 1,
            "extractor_retries": 1,
            # Skip unavailable/age-restricted entries without aborting the
            # entire YouTube search playlist.
            "ignoreerrors": True,
            "logger": _YtDlpLogger(),
        }

        results = []
        provider_error = False

        try:
            if cancel_event is not None and cancel_event.is_set():
                return []
            self._build_ydl_options(options)
            with yt_dlp.YoutubeDL(cast(Any, options)) as ydl:
                info = ydl.extract_info(f"ytsearch{max_results * 2}:{query}", download=False)

            if info and "entries" in info:
                for entry in info["entries"]:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    if not entry:
                        continue

                    duration = entry.get("duration") or 0

                    if duration and not 25 <= duration <= 600:
                        continue

                    url = next(
                        (
                            str(candidate_url)
                            for candidate_url in (
                                entry.get("webpage_url"),
                                entry.get("url"),
                            )
                            if candidate_url
                            and self._is_allowed_music_url(str(candidate_url))
                        ),
                        None,
                    )
                    if not url:
                        video_id = str(entry.get("id") or "")
                        if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", video_id):
                            canonical_url = (
                                f"https://www.youtube.com/watch?v={video_id}"
                            )
                            if self._is_allowed_music_url(canonical_url):
                                url = canonical_url

                    if not url:
                        continue

                    results.append(
                        {
                            "title": entry.get("title", "Без названия"),
                            "artist": entry.get("uploader", "YouTube"),
                            "url": url,
                            "duration": duration,
                            "source": "YouTube",
                            "track_id": entry.get("id"),
                            "channel": entry.get("channel") or entry.get("uploader"),
                            "channel_id": entry.get("channel_id") or entry.get("uploader_id"),
                            "view_count": entry.get("view_count"),
                            "like_count": entry.get("like_count"),
                            "upload_date": entry.get("upload_date") or entry.get("release_date"),
                            "published_timestamp": entry.get("release_timestamp") or entry.get("timestamp"),
                            "live_status": entry.get("live_status"),
                        }
                    )

        except yt_dlp.utils.DownloadError as exc:
            provider_error = True
            message = str(exc)
            if "Sign in to confirm your age" in message or "confirm your age" in message.lower():
                logger.warning(
                    "YouTube пропустил результаты с возрастным ограничением. "
                    "Продолжаем поиск по другим источникам."
                )
            else:
                logger.warning(
                    "YouTube не смог выполнить поиск: %s",
                    _YtDlpLogger._sanitize(message),
                )
        except Exception:
            provider_error = True
            logger.exception("[MUSIC][SOURCE][YOUTUBE][ERROR] query_len=%s", len(query))
        finally:
            self._youtube_search_semaphore.release()

        results = self._filter_unwanted_variants(results, query)
        logger.debug(
            "[MUSIC][SOURCE][YOUTUBE][%s] query_len=%s results=%s",
            "SUCCESS" if results else ("ERROR" if provider_error else "NO_RESULTS"),
            len(query),
            len(results),
        )
        return results

    def search(
        self,
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
    ) -> list[dict] | None:
        """Ищет треки на двух площадках параллельно."""
        if (
            not query
            or not query.strip()
            or (cancel_event is not None and cancel_event.is_set())
        ):
            return None

        cache = getattr(self, "_music_cache", None)
        if cache is not None:
            cached = cache.get_search("combined", query, max_results)
            if cached is not None:
                logger.info(
                    "[MUSIC][CACHE][HIT] provider=combined results=%s",
                    len(cached),
                )
                return cached

        logger.info("[MUSIC][SEARCH][START] query_len=%s", len(query))

        provider_kwargs = (
            {"cancel_event": cancel_event}
            if cancel_event is not None
            else {}
        )
        soundcloud_future = _submit_with_context(
            self._search_executor,
            self._search_soundcloud,
            query,
            max_results,
            **provider_kwargs,
        )

        youtube_future = _submit_with_context(
            self._search_executor,
            self._search_youtube,
            query,
            max_results,
            **provider_kwargs,
        )

        soundcloud_results = []
        youtube_results = []

        # Both providers share one deadline. Waiting on Future.result()
        # sequentially could make the user wait indefinitely when a provider
        # stalls; unfinished work is cancelled where possible and ignored.
        def wait_for_providers(futures, timeout):
            pending_futures = set(futures)
            if cancel_event is None:
                return wait(pending_futures, timeout=timeout)

            completed_futures = set()
            deadline = time.monotonic() + timeout
            while pending_futures:
                if cancel_event.is_set():
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                completed, pending_futures = wait(
                    pending_futures,
                    timeout=min(0.25, remaining),
                )
                completed_futures.update(completed)
            return completed_futures, pending_futures

        done, pending = wait_for_providers(
            (soundcloud_future, youtube_future),
            PROVIDER_SEARCH_TIMEOUT,
        )

        # A provider may finish just after the main deadline. Give already
        # running requests a small final window so late-but-useful results
        # are not discarded immediately.
        if pending and not (cancel_event is not None and cancel_event.is_set()):
            grace_done, pending = wait_for_providers(
                pending,
                PROVIDER_SEARCH_GRACE,
            )
            done.update(grace_done)

        if cancel_event is not None and cancel_event.is_set():
            for future in pending:
                future.cancel()
            return None

        for future in pending:
            future.cancel()

        timed_out_sources = []
        if soundcloud_future in done:
            try:
                soundcloud_results = soundcloud_future.result()
            except Exception:
                logger.exception("[MUSIC][SOURCE][SOUNDCLOUD][ERROR] query_len=%s", len(query))
        else:
            timed_out_sources.append("SoundCloud")
            logger.warning(
                "[MUSIC][SOURCE][SOUNDCLOUD][TIMEOUT] query_len=%s deadline=%ss",
                len(query),
                PROVIDER_SEARCH_TIMEOUT + PROVIDER_SEARCH_GRACE,
            )

        if youtube_future in done:
            try:
                youtube_results = youtube_future.result()
            except Exception:
                logger.exception("[MUSIC][SOURCE][YOUTUBE][ERROR] query_len=%s", len(query))
        else:
            timed_out_sources.append("YouTube")
            logger.warning(
                "[MUSIC][SOURCE][YOUTUBE][TIMEOUT] query_len=%s deadline=%ss",
                len(query),
                PROVIDER_SEARCH_TIMEOUT + PROVIDER_SEARCH_GRACE,
            )

        # Alternate platforms instead of letting SoundCloud dominate the
        # first page. This also gives the user YouTube alternatives when a
        # SoundCloud item later turns out to be unavailable or DRM-protected.
        results = []
        seen_urls = set()
        for index in range(max(len(youtube_results), len(soundcloud_results))):
            for collection in (youtube_results, soundcloud_results):
                if index >= len(collection):
                    continue
                item = collection[index]
                url = item.get("url")
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                results.append(item)

        if results:
            results = self._enrich_youtube_metadata(
                results,
                cancel_event=cancel_event,
            )
        final_results = (
            rank_music_results(results, query)[:max_results]
            if results else None
        )
        if final_results and cache is not None:
            cache.set_search(
                "combined",
                query,
                max_results,
                final_results,
            )

        result_count = len(final_results) if final_results else 0
        logger.info(
            "[MUSIC][SEARCH][%s] query_len=%s results=%s timed_out=%s",
            "SUCCESS" if result_count else ("TIMEOUT" if timed_out_sources else "NO_RESULTS"),
            len(query),
            result_count,
            ",".join(timed_out_sources) or "none",
        )
        return final_results

    @staticmethod
    def _candidate_significant_title_word_count(candidate: dict) -> int:
        """Count meaningful words in the primary song title variant."""
        ignored = {
            "official", "audio", "video", "lyrics", "lyric", "music",
            "клип", "песня", "трек", "officially", "hd", "4k",
        }
        stopwords = {
            "на", "по", "за", "от", "до", "из", "не", "ни", "но",
            "да", "ты", "он", "мы", "вы", "in", "on", "at", "to",
            "of", "by", "my", "is", "it", "the", "and",
        }
        title = MusicService._clean_provider_query_part(
            str(candidate.get("title") or "")
        )
        normalized = title.casefold().replace("ё", "е")
        normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
        tokens = [
            token for token in normalized.split()
            if len(token) > 1 and token not in ignored
        ]
        significant_tokens = [
            token for token in tokens if token not in stopwords
        ]
        return len(significant_tokens or tokens)

    @staticmethod
    def _candidate_title_overlap(track: dict, candidate: dict) -> float:
        """Return the best significant-token overlap across title variants."""
        ignored = {
            "official", "audio", "video", "lyrics", "lyric", "music",
            "клип", "песня", "трек", "officially", "hd", "4k",
        }
        stopwords = {
            "на", "по", "за", "от", "до", "из", "не", "ни", "но",
            "да", "ты", "он", "мы", "вы", "in", "on", "at", "to",
            "of", "by", "my", "is", "it", "the", "and",
        }

        def tokens(value: str) -> set[str]:
            normalized = (value or "").casefold().replace("ё", "е")
            normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
            all_tokens = {
                token for token in normalized.split()
                if len(token) > 1 and token not in ignored
            }
            significant_tokens = all_tokens - stopwords
            return significant_tokens or all_tokens

        raw_title = str(candidate.get("title") or "")
        title_variants = [raw_title]
        title_variants.extend(re.findall(r"\(([^()]*)\)", raw_title))
        title_variants.insert(0, re.sub(r"\([^()]*\)", " ", raw_title))

        actual = tokens(str(track.get("title") or ""))
        if not actual:
            return 0.0
        overlaps = []
        for variant in title_variants:
            expected = tokens(variant)
            if expected:
                overlaps.append(len(expected & actual) / len(expected))
        return max(overlaps, default=0.0)

    @staticmethod
    def _candidate_artist_in_title(artist: str, title: str) -> bool:
        """Check whether the normalized artist name occurs in the full provider title."""
        def normalize(value: str) -> str:
            normalized = (value or "").casefold().replace("ё", "е")
            normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
            return " ".join(normalized.split())

        normalized_artist = normalize(artist)
        normalized_title = normalize(title)
        return bool(
            normalized_artist
            and re.search(
                rf"(?<!\w){re.escape(normalized_artist)}(?!\w)",
                normalized_title,
            )
        )

    @staticmethod
    def _candidate_has_explicit_artist_mismatch(
        track: dict,
        expected_artist: str,
    ) -> bool:
        """Detect contradictory provider artist metadata without penalizing omissions."""
        generic_values = {"youtube", "soundcloud", "vk", "unknown", "unknown artist"}

        def normalize(value: object) -> str:
            normalized = str(value or "").casefold().replace("ё", "е")
            normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
            return " ".join(normalized.split())

        expected = normalize(expected_artist)
        evidence = {
            normalize(track.get(field))
            for field in ("artist", "channel", "uploader")
        }
        evidence.discard("")
        evidence.difference_update(generic_values)
        if not expected or not evidence:
            return False

        # Evaluate provider fields independently: a wrong uploader must not
        # overrule an artist field that explicitly identifies the song.
        evidence_scores = [
            assess_music_candidate(
                {"artist": value},
                {"artist": expected_artist},
            ).get("artist_match_score", 0.0)
            for value in evidence
        ]
        return all(score < 0.5 for score in evidence_scores)

    @staticmethod
    def _candidate_title_matches(track: dict, candidate: dict) -> bool:
        """Match provider results against any language variant of a song title."""
        ignored = {
            "official", "audio", "video", "lyrics", "lyric", "music",
            "клип", "песня", "трек", "officially", "hd", "4k",
        }
        stopwords = {
            "на", "по", "за", "от", "до", "из", "не", "ни", "но",
            "да", "ты", "он", "мы", "вы", "in", "on", "at", "to",
            "of", "by", "my", "is", "it", "the", "and",
        }

        def tokens(value: str) -> set[str]:
            normalized = (value or "").casefold().replace("ё", "е")
            normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
            all_tokens = {
                token for token in normalized.split()
                if len(token) > 1 and token not in ignored
            }
            significant_tokens = all_tokens - stopwords
            return significant_tokens or all_tokens

        raw_title = str(candidate.get("title") or "")
        title_variants = [raw_title]
        title_variants.extend(re.findall(r"\(([^()]*)\)", raw_title))
        title_variants.insert(0, re.sub(r"\([^()]*\)", " ", raw_title))

        actual = tokens(str(track.get("title") or ""))
        if not actual:
            return False

        for variant in title_variants:
            expected = tokens(variant)
            if not expected:
                continue
            overlap = len(expected & actual) / len(expected)
            minimum_overlap = 1.0 if len(expected) == 1 else 0.6
            if overlap >= minimum_overlap:
                return True
        return False

    def search_candidates(
        self,
        candidates: list[dict],
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
    ) -> list[dict] | None:
        """Search providers concurrently and return early when enough verified matches exist."""
        if cancel_event is not None and cancel_event.is_set():
            return None

        usable = []
        cleaned_queries = []
        for candidate in candidates:
            if not candidate.get("artist") or not candidate.get("title"):
                continue
            clean_artist = self._clean_provider_query_part(
                str(candidate["artist"])
            )
            clean_title = self._clean_provider_query_part(
                str(candidate["title"])
            )
            if not clean_artist or not clean_title:
                continue
            usable.append(candidate)
            cleaned_queries.append((clean_artist, clean_title))
            if len(usable) >= 5:
                break
        cache_query = "\n".join(
            f"{artist} — {title}"
            for artist, title in cleaned_queries
        )
        cache = getattr(self, "_music_cache", None)
        if cache is not None and usable:
            cached = cache.get_search("candidates", cache_query, max_results)
            if cached is not None:
                logger.info(
                    "[MUSIC][CACHE][HIT] provider=candidates results=%s",
                    len(cached),
                )
                return cached
        if not usable:
            logger.info("[MUSIC][CANDIDATES][NO_RESULTS] no usable lyric candidates")
            return None

        futures = {}
        for index, song in enumerate(usable):
            clean_artist, clean_title = cleaned_queries[index]
            query = f"{clean_artist} {clean_title}".strip()
            logger.debug(
                "[MUSIC][CANDIDATE][START] index=%s song=%s — %s",
                index + 1,
                song["artist"],
                song["title"],
            )
            submitted_at = time.monotonic()
            provider_kwargs = (
                {"cancel_event": cancel_event}
                if cancel_event is not None
                else {}
            )
            youtube_future = _submit_with_context(
                self._candidate_executor,
                self._search_youtube,
                query,
                max_results,
                **provider_kwargs,
            )
            futures[youtube_future] = (index, song, "YouTube", submitted_at)

            submitted_at = time.monotonic()
            soundcloud_future = _submit_with_context(
                self._candidate_executor,
                self._search_soundcloud,
                query,
                max_results,
                **provider_kwargs,
            )
            futures[soundcloud_future] = (index, song, "SoundCloud", submitted_at)

        deadline = time.monotonic() + CANDIDATE_SEARCH_TIMEOUT
        pending = set(futures)
        grouped: list[list[dict]] = [[] for _ in usable]
        timed_out = []
        processed = set()

        def wait_with_cancellation(futures_to_wait, timeout, *, first_completed=False):
            pending_futures = set(futures_to_wait)
            completed_futures = set()
            if cancel_event is None:
                kwargs = {"timeout": timeout}
                if first_completed:
                    kwargs["return_when"] = FIRST_COMPLETED
                return wait(pending_futures, **kwargs)

            wait_deadline = time.monotonic() + timeout
            while pending_futures:
                if cancel_event.is_set():
                    break
                remaining = wait_deadline - time.monotonic()
                if remaining <= 0:
                    break
                kwargs = {"timeout": min(0.25, remaining)}
                if first_completed:
                    kwargs["return_when"] = FIRST_COMPLETED
                completed, pending_futures = wait(pending_futures, **kwargs)
                completed_futures.update(completed)
                if first_completed and completed:
                    break
            return completed_futures, pending_futures

        def collect(completed) -> None:
            for future in completed:
                if future in processed:
                    continue
                processed.add(future)
                index, song, source, _submitted_at = futures[future]
                try:
                    tracks = future.result() or []
                except Exception:
                    logger.exception(
                        "[MUSIC][CANDIDATE][ERROR] song=%s — %s source=%s",
                        song["artist"],
                        song["title"],
                        source,
                    )
                    continue

                clean_artist, clean_title = cleaned_queries[index]
                matching_song = {
                    **song,
                    "artist": clean_artist,
                    "title": clean_title,
                }
                for track in tracks:
                    if not self._candidate_title_matches(track, matching_song):
                        logger.debug(
                            "[MUSIC][CANDIDATE][FILTERED] unrelated provider result song=%s — %s title=%r source=%s",
                            song["artist"], song["title"], track.get("title"), source,
                        )
                        continue
                    item = assess_music_candidate(
                        track,
                        matching_song,
                        query=f"{clean_artist} {clean_title}",
                    )
                    artist_in_title = self._candidate_artist_in_title(
                        clean_artist,
                        str(track.get("title") or ""),
                    )
                    exact_title_match = (
                        self._candidate_title_overlap(track, matching_song) >= 1.0
                        and self._candidate_significant_title_word_count(
                            matching_song
                        ) >= 3
                    )
                    explicit_artist_mismatch = (
                        self._candidate_has_explicit_artist_mismatch(
                            track,
                            clean_artist,
                        )
                    )
                    if explicit_artist_mismatch or not (
                        item.get("artist_match_score", 0.0) >= 0.5
                        or artist_in_title
                        or exact_title_match
                    ):
                        logger.debug(
                            "[MUSIC][CANDIDATE][FILTERED] unrelated provider artist "
                            "song=%s — %s provider_artist=%r channel=%r "
                            "artist_score=%.3f source=%s",
                            song["artist"],
                            song["title"],
                            track.get("artist"),
                            track.get("channel") or track.get("uploader"),
                            item.get("artist_match_score", 0.0),
                            source,
                        )
                        continue
                    item["matched_song"] = f"{song['artist']} — {song['title']}"
                    grouped[index].append(item)

        def combine() -> list[dict]:
            combined: list[dict] = []
            seen_urls: set[str] = set()
            for group in grouped:
                group.sort(
                    key=lambda item: item.get("ranking_score", 0.0),
                    reverse=True,
                )
            max_group_size = max((len(group) for group in grouped), default=0)
            for rank in range(max_group_size):
                for group in grouped:
                    if rank >= len(group):
                        continue
                    track = group[rank]
                    url = track.get("url")
                    if not url or url in seen_urls:
                        continue
                    seen_urls.add(url)
                    combined.append(track)
                    if len(combined) >= max_results:
                        return combined
            return combined

        # First wait only until the first provider finishes. If it already
        # supplied enough verified choices, give other providers a short
        # opportunity to add alternatives instead of waiting for their full
        # network timeout.
        done, pending = wait_with_cancellation(
            pending,
            min(CANDIDATE_SEARCH_TIMEOUT, max(0.0, deadline - time.monotonic())),
            first_completed=True,
        )
        if cancel_event is not None and cancel_event.is_set():
            for future in pending:
                future.cancel()
            return None
        collect(done)
        combined = combine()

        if len(combined) >= max_results and pending:
            grace_seconds = 1.5
            logger.info(
                "[MUSIC][CANDIDATES][EARLY_RESULTS] results=%s grace=%.1fs pending=%s",
                len(combined),
                grace_seconds,
                len(pending),
            )
            grace_done, pending = wait_with_cancellation(
                pending,
                grace_seconds,
                first_completed=True,
            )
            if cancel_event is not None and cancel_event.is_set():
                for future in pending:
                    future.cancel()
                return None
            collect(grace_done)
            combined = combine()

        if pending and len(combined) < max_results:
            remaining = min(CANDIDATE_SEARCH_TIMEOUT, max(0.0, deadline - time.monotonic()))
            if remaining:
                late_done, pending = wait_with_cancellation(
                    pending,
                    remaining,
                )
                if cancel_event is not None and cancel_event.is_set():
                    for future in pending:
                        future.cancel()
                    return None
                collect(late_done)
                combined = combine()

        early_stopped = []
        for future in pending:
            index, song, source, submitted_at = futures[future]

            # A future can finish between wait() returning and this loop.
            # Collect it instead of incorrectly reporting a timeout.
            if future.done():
                collect((future,))
                continue

            if len(combine()) >= max_results and time.monotonic() < deadline:
                early_stopped.append(source)
                cancelled = future.cancel()
                if cancelled:
                    logger.debug(
                        "[MUSIC][CANDIDATE][EARLY_STOP] song=%s — %s source=%s "
                        "reason=enough_results state=cancelled",
                        song["artist"],
                        song["title"],
                        source,
                    )
                else:
                    # Running thread-pool work cannot be cancelled. Observe its
                    # eventual completion so the log shows the real provider time.
                    def log_late_completion(
                        completed,
                        *,
                        candidate=song,
                        provider=source,
                        started_at=submitted_at,
                    ):
                        elapsed_ms = (time.monotonic() - started_at) * 1000
                        try:
                            late_tracks = completed.result() or []
                        except Exception:
                            logger.debug(
                                "[MUSIC][CANDIDATE][LATE_COMPLETION] "
                                "song=%s — %s source=%s status=error elapsed_ms=%.1f",
                                candidate["artist"],
                                candidate["title"],
                                provider,
                                elapsed_ms,
                            )
                            return

                        logger.debug(
                            "[MUSIC][CANDIDATE][LATE_COMPLETION] "
                            "song=%s — %s source=%s status=success results=%s elapsed_ms=%.1f",
                            candidate["artist"],
                            candidate["title"],
                            provider,
                            len(late_tracks),
                            elapsed_ms,
                        )

                    future.add_done_callback(log_late_completion)
                    logger.debug(
                        "[MUSIC][CANDIDATE][EARLY_STOP] song=%s — %s source=%s "
                        "reason=enough_results state=running",
                        song["artist"],
                        song["title"],
                        source,
                    )
                continue

            timed_out.append(source)
            future.cancel()
            logger.debug(
                "[MUSIC][CANDIDATE][TIMEOUT] song=%s — %s source=%s deadline=%ss",
                song["artist"],
                song["title"],
                source,
                CANDIDATE_SEARCH_TIMEOUT,
            )

        combined = combine()
        if combined:
            combined = self._enrich_youtube_metadata(
                combined,
                cancel_event=cancel_event,
            )
            for item in combined:
                matched_artist, _separator, matched_title = str(
                    item.get("matched_song") or ""
                ).partition(" — ")
                item.update(
                    assess_music_candidate(
                        item,
                        {"artist": matched_artist, "title": matched_title},
                        query=str(item.get("matched_song") or ""),
                    )
                )
            for group in grouped:
                group.sort(
                    key=lambda item: item.get("ranking_score", 0.0),
                    reverse=True,
                )
            combined = combine()
            if cache is not None:
                cache.set_search(
                    "candidates",
                    cache_query,
                    max_results,
                    combined,
                )
            logger.info(
                "[MUSIC][CANDIDATES][SUCCESS] verified_songs=%s results=%s timed_out=%s early_stopped=%s",
                len(usable),
                len(combined),
                ",".join(timed_out) or "none",
                ",".join(early_stopped) or "none",
            )
            return combined[:max_results]

        # VK is a last-resort source: it searches only externally indexed
        # public wall posts and validates that yt-dlp can resolve matching audio.
        # Do not start a fresh fallback network request after the user has
        # already cancelled this music session.
        if cancel_event is not None and cancel_event.is_set():
            return None

        if usable:
            vk_results: list[dict] = []
            seen_vk_urls: set[str] = set()
            songs_checked = 0

            for song in usable:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                songs_checked += 1

                try:
                    candidate_results = self._vk_public_service.search_track(
                        song["artist"],
                        song["title"],
                        max_results=min(2, max_results - len(vk_results)),
                        cancel_event=cancel_event,
                    ) or []
                except Exception:
                    logger.exception(
                        "[MUSIC][CANDIDATES][VK_FALLBACK_ERROR] artist_len=%s title_len=%s",
                        len(song["artist"]),
                        len(song["title"]),
                    )
                    continue

                if cancel_event is not None and cancel_event.is_set():
                    return None

                for track in candidate_results:
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    track_url = track.get("url")
                    if not track_url or track_url in seen_vk_urls:
                        continue

                    matched_track = dict(track)
                    matched_track["matched_song"] = (
                        f"{song['artist']} — {song['title']}"
                    )
                    matched_track.update(
                        assess_music_candidate(
                            matched_track,
                            song,
                            query=f"{song['artist']} {song['title']}",
                        )
                    )
                    vk_results.append(matched_track)
                    seen_vk_urls.add(track_url)
                    if len(vk_results) >= max_results:
                        break

                if len(vk_results) >= max_results:
                    break

            if vk_results:
                final_results = vk_results[:max_results]
                if cache is not None:
                    cache.set_search(
                        "candidates",
                        cache_query,
                        max_results,
                        final_results,
                    )
                logger.info(
                    "[MUSIC][CANDIDATES][VK_FALLBACK_SUCCESS] results=%s songs_checked=%s",
                    len(final_results),
                    songs_checked,
                )
                return final_results

        logger.warning(
            "[MUSIC][CANDIDATES][%s] verified_songs=%s timed_out=%s",
            "TIMEOUT" if timed_out else "NO_RESULTS",
            len(usable),
            ",".join(timed_out) or "none",
        )
        return None

    @staticmethod
    def _is_allowed_music_url(url: str) -> bool:
        """Allow HTTPS track URLs only from the supported music providers."""
        try:
            parsed = urlsplit(str(url).strip())
            hostname = (parsed.hostname or "").lower()
            port = parsed.port
        except ValueError:
            return False
        if (
            parsed.scheme.lower() != "https"
            or port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
        ):
            return False

        if hostname in _ALLOWED_MUSIC_HOSTS - {"vk.com"}:
            return True

        # VK wall posts and its dedicated audio CDN are the only VK URL
        # forms accepted. Do not trust arbitrary subdomains or arbitrary
        # vk.com pages as downloader input.
        if hostname == "vk.com":
            return bool(
                re.fullmatch(r"/wall-?\d+_\d+/?", parsed.path)
                or re.fullmatch(r"/", parsed.path)
                and re.fullmatch(r"w=wall-?\d+_\d+", parsed.query)
            )

        return any(
            hostname == suffix.lstrip(".") or hostname.endswith(suffix)
            for suffix in _VK_AUDIO_CDN_SUFFIXES
        )

    def download(
        self,
        url: str,
        output_path: str | Path,
        cancel_event: threading.Event | None = None,
        attempt_id: int | None = None,
    ) -> str | None:
        """Скачивает аудио в MP3 и поддерживает отмену текущей операции."""
        attempt_label = attempt_id if attempt_id is not None else "-"
        if not url or not self._is_allowed_music_url(url):
            logger.warning(
                "[MUSIC][DOWNLOAD][PROVIDER_FAILED] attempt=%s reason=invalid_source_url",
                attempt_label,
            )
            return None

        output_path = str(output_path)
        source_host = urlsplit(url).hostname or "unknown"
        download_started_at = time.monotonic()

        def log_download_failure(reason: str, error_type: str = "-") -> None:
            logger.warning(
                "[MUSIC][DOWNLOAD][PROVIDER_FAILED] attempt=%s reason=%s source=%s error=%s",
                attempt_label,
                reason,
                source_host,
                error_type,
            )

        def check_cancellation(status: dict) -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise yt_dlp.utils.DownloadCancelled(
                    "Загрузка отменена пользователем."
                )
            if time.monotonic() - download_started_at > DOWNLOAD_TIMEOUT_SECONDS:
                raise yt_dlp.utils.DownloadError(
                    "Загрузка аудио превысила общий лимит времени."
                )
            downloaded_bytes = status.get("downloaded_bytes", 0)
            if downloaded_bytes > config.MAX_AUDIO_SOURCE_BYTES:
                raise yt_dlp.utils.DownloadError(
                    "Размер исходного аудио превышает безопасный лимит загрузки."
                )

        options: dict[str, Any] = {
            "format": "bestaudio/best",
            "outtmpl": output_path,
            "noplaylist": True,
            "quiet": True,
            "cachedir": False,
            # Bound stalled network operations. Hooks handle user cancellation
            # between chunks; socket_timeout bounds the wait for the next chunk.
            "socket_timeout": 20,
            "retries": 1,
            "fragment_retries": 1,
            "file_access_retries": 1,
            "extractor_retries": 1,
            "max_filesize": config.MAX_AUDIO_SOURCE_BYTES,
            "progress_hooks": [check_cancellation],
            "postprocessor_hooks": [check_cancellation],
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }

        if not self._acquire_provider_slot(
            self._download_semaphore,
            cancel_event,
            DOWNLOAD_SLOT_WAIT_TIMEOUT,
        ):
            if cancel_event is None or not cancel_event.is_set():
                log_download_failure("provider_capacity_timeout")
            else:
                logger.info(
                    "[MUSIC][DOWNLOAD][CANCELLED] attempt=%s stage=capacity_wait",
                    attempt_label,
                )
            return None

        output_base = Path(output_path)
        mp3_path = Path(output_path + ".mp3")
        download_succeeded = False

        try:
            if cancel_event is not None and cancel_event.is_set():
                logger.info(
                    "[MUSIC][DOWNLOAD][CANCELLED] attempt=%s stage=before_provider",
                    attempt_label,
                )
                return None
            self._build_ydl_options(options)

            with yt_dlp.YoutubeDL(cast(Any, options)) as ydl:
                ydl.download([url])

            if cancel_event is not None and cancel_event.is_set():
                logger.info(
                    "[MUSIC][DOWNLOAD][CANCELLED] attempt=%s stage=after_provider",
                    attempt_label,
                )
                return None

            if not mp3_path.is_file() or mp3_path.stat().st_size == 0:
                log_download_failure("output_missing")
                logger.error("После скачивания MP3-файл не найден или пуст.")
                return None

            if mp3_path.stat().st_size > config.MAX_AUDIO_UPLOAD_BYTES:
                log_download_failure("upload_file_too_large")
                logger.warning("MP3 превышает безопасный лимит отправки в Telegram.")
                try:
                    mp3_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Не удалось удалить слишком большой MP3.")
                return None

            logger.info(
                "[MUSIC][DOWNLOAD][PROVIDER_SUCCESS] attempt=%s source=%s size_bytes=%s",
                attempt_label,
                source_host,
                mp3_path.stat().st_size,
            )
            logger.info("Музыка успешно скачана. size_bytes=%s", mp3_path.stat().st_size)
            download_succeeded = True
            return output_path

        except yt_dlp.utils.DownloadCancelled:
            logger.info(
                "[MUSIC][DOWNLOAD][CANCELLED] attempt=%s stage=provider",
                attempt_label,
            )
            logger.info("Скачивание музыки отменено.")
            return None

        except yt_dlp.utils.DownloadError as exc:
            if cancel_event is None or not cancel_event.is_set():
                message = _YtDlpLogger._sanitize(str(exc))
                if "DRM protected" in message:
                    log_download_failure("drm_protected", type(exc).__name__)
                    logger.warning(
                        "Источник недоступен для скачивания из-за DRM. source=%s",
                        source_host,
                    )
                elif "HTTP Error 403" in message or "403 Forbidden" in message:
                    log_download_failure("http_403", type(exc).__name__)
                    logger.warning(
                        "Источник отклонил запрос (HTTP 403). source=%s. "
                        "Пробуем следующий вариант, если он есть.",
                        source_host,
                    )
                elif any(marker in message.casefold() for marker in ("timed out", "timeout", "превысила общий лимит времени")):
                    log_download_failure("download_timeout", type(exc).__name__)
                    logger.warning(
                        "yt-dlp не смог завершить загрузку из-за тайм-аута. source=%s",
                        source_host,
                    )
                elif any(marker in message.casefold() for marker in ("size", "размер", "max_filesize")):
                    log_download_failure("source_too_large", type(exc).__name__)
                    logger.warning(
                        "yt-dlp остановил загрузку из-за ограничения размера. source=%s",
                        source_host,
                    )
                else:
                    log_download_failure("provider_error", type(exc).__name__)
                    logger.warning(
                        "yt-dlp не смог скачать источник %s: %s",
                        source_host,
                        _YtDlpLogger._sanitize(message),
                    )
            return None

        except Exception as exc:
            if cancel_event is None or not cancel_event.is_set():
                log_download_failure("unexpected_error", type(exc).__name__)
                logger.exception("Ошибка скачивания музыки.")
            else:
                logger.info(
                    "[MUSIC][DOWNLOAD][CANCELLED] attempt=%s stage=provider_exception",
                    attempt_label,
                )
            return None
        finally:
            # yt-dlp may leave source media and partial downloads when a
            # postprocessor is cancelled or fails. Keep only the validated MP3
            # returned to the caller; remove every other artifact for this job.
            try:
                for artifact in output_base.parent.glob(f"{output_base.name}*"):
                    if download_succeeded and artifact == mp3_path:
                        continue
                    if artifact.is_file() or artifact.is_symlink():
                        try:
                            artifact.unlink(missing_ok=True)
                        except OSError as exc:
                            logger.warning(
                                "[MUSIC][DOWNLOAD][CLEANUP_FAILED] attempt=%s "
                                "artifact=%s error=%s",
                                attempt_label,
                                artifact.name,
                                type(exc).__name__,
                            )
            except OSError as exc:
                logger.warning(
                    "[MUSIC][DOWNLOAD][CLEANUP_FAILED] attempt=%s error=%s",
                    attempt_label,
                    type(exc).__name__,
                )
            self._download_semaphore.release()

    async def _recognize_shazam_async(
        self,
        filepath: str | Path,
    ) -> dict | None:
        try:
            # Shazam управляет собственной HTTP-сессией. Закрываем её
            # после запроса, чтобы последовательные распознавания
            # не накапливали незакрытые aiohttp-сессии.
            async with Shazam() as shazam:
                result = await shazam.recognize(str(filepath))

            track = result.get("track")
            if not track:
                return None

            return {
                "title": track.get("title", "Неизвестно"),
                "artist": track.get("subtitle", "Неизвестен"),
            }

        except Exception:
            logger.exception("Ошибка распознавания Shazam.")
            return None

    def recognize(self, filepath: str | Path) -> dict | None:
        """Run Shazam only when a bounded polling-thread slot is immediately available."""
        if not self._shazam_semaphore.acquire(blocking=False):
            logger.debug("Shazam concurrency limit reached; falling back to voice transcription.")
            return None
        try:
            return asyncio.run(self._recognize_shazam_async(filepath))
        except Exception:
            logger.exception("Критическая ошибка Shazam.")
            return None
        finally:
            self._shazam_semaphore.release()

    def shutdown(self) -> None:
        """Cancel queued work and wait for active provider operations to finish."""
        self._candidate_executor.shutdown(
            wait=True,
            cancel_futures=True,
        )
        self._search_executor.shutdown(
            wait=True,
            cancel_futures=True,
        )
        cache = getattr(self, "_music_cache", None)
        if cache is not None:
            cache.close()

    def shutdown_now(self) -> None:
        """Cancel queued work without waiting; reserved for emergency process exit."""
        self._candidate_executor.shutdown(
            wait=False,
            cancel_futures=True,
        )
        self._search_executor.shutdown(
            wait=False,
            cancel_futures=True,
        )
        cache = getattr(self, "_music_cache", None)
        if cache is not None:
            cache.close()
