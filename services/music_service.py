"""Music search, provider orchestration, downloads, and Shazam recognition."""

import asyncio
import contextvars
import inspect
import logging
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, cast
from urllib.parse import parse_qs, urlsplit

import requests
import yt_dlp
from shazamio import Shazam

import config
from core.task_supervisor import TaskSupervisor
from music.application.audio_discovery import AudioDiscovery
from music.domain.identity import parse_provider_track_title
from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderOutcome as TypedProviderOutcome
from music.domain.results.search_result import SearchResult
from music.infrastructure.providers.legacy_audio import LegacyAudioSearchProvider
from services.music_candidates import RawTrackCandidate
from services.provider_outcome import ProviderOutcome, ProviderStatus
from services.music_ranking import (
    assess_music_candidate,
    classify_music_version,
    evaluate_candidate_identity,
    rank_music_results,
)
from services.text_normalization import (
    deobfuscated_text_variants,
    normalize_match_text,
    transliterate_words,
)
from storage.sqlite_music_cache import SQLiteMusicCache

logger = logging.getLogger("music.provider")

CANDIDATE_SEARCH_TIMEOUT = 10
PROVIDER_SEARCH_TIMEOUT = 8
PROVIDER_SLOT_WAIT_TIMEOUT = 2.0
DOWNLOAD_SLOT_WAIT_TIMEOUT = 15.0
DOWNLOAD_TIMEOUT_SECONDS = 180.0
PROVIDER_SEARCH_GRACE = 2
DEOBFUSCATION_RETRY_MIN_REMAINING_SECONDS = 0.15
_ALLOWED_MUSIC_HOSTS = frozenset({
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "soundcloud.com", "www.soundcloud.com", "m.soundcloud.com",
    "on.soundcloud.com", "api-v2.soundcloud.com", "api.soundcloud.com",
})


def _soundcloud_ytdlp_cache_dir() -> str:
    """Return the app-local yt-dlp cache used to retain SoundCloud client IDs."""
    return str(config.DATA_DIR.parent / "cache" / "yt-dlp")


def _music_search_retry_reserve(retry_variants: list[str]) -> float:
    """Reserve provider-search time only when a recovery query is available."""
    if not retry_variants:
        return 0.0
    return min(
        2.0,
        (PROVIDER_SEARCH_TIMEOUT + PROVIDER_SEARCH_GRACE) / 4,
    )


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


# Process-wide provider limits shared by all MusicService instances.
_YOUTUBE_METADATA_SEMAPHORE = threading.BoundedSemaphore(2)
_YOUTUBE_SEARCH_SEMAPHORE = threading.BoundedSemaphore(3)
_SOUNDCLOUD_SEARCH_SEMAPHORE = threading.BoundedSemaphore(3)
_DOWNLOAD_SEMAPHORE = threading.BoundedSemaphore(3)
_SHAZAM_SEMAPHORE = threading.BoundedSemaphore(2)
_YOUTUBE_RATE_LIMITER = _ProviderRateLimiter(0.25)
_SOUNDCLOUD_RATE_LIMITER = _ProviderRateLimiter(0.4)
_YOUTUBE_STATS_RATE_LIMITER = _ProviderRateLimiter(0.25)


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


class MusicService:
    """Поиск, скачивание и распознавание музыки."""

    def __init__(self, task_supervisor: TaskSupervisor | None = None):
        self._task_supervisor = task_supervisor or TaskSupervisor()
        self._search_executor = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="music-search",
        )
        self._candidate_executor = ThreadPoolExecutor(
            max_workers=6,
            thread_name_prefix="music-candidate-provider",
        )
        # Instance-scoped admission avoids executor-private queue/thread inspection.
        self._candidate_task_slots = threading.BoundedSemaphore(6)
        self._provider_outcome_local = threading.local()
        # Instance aliases preserve existing patch.object/monkeypatch integrations.
        self._youtube_metadata_semaphore = _YOUTUBE_METADATA_SEMAPHORE
        self._youtube_search_semaphore = _YOUTUBE_SEARCH_SEMAPHORE
        self._soundcloud_search_semaphore = _SOUNDCLOUD_SEARCH_SEMAPHORE
        self._download_semaphore = _DOWNLOAD_SEMAPHORE
        self._shazam_semaphore = _SHAZAM_SEMAPHORE
        self._youtube_rate_limiter = _YOUTUBE_RATE_LIMITER
        self._soundcloud_rate_limiter = _SOUNDCLOUD_RATE_LIMITER
        self._youtube_stats_rate_limiter = _YOUTUBE_STATS_RATE_LIMITER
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

    def _submit_with_context(self, executor, function, *args, **kwargs):
        """Submit work with request context and register its Future lifecycle."""
        context = contextvars.copy_context()
        return self._task_supervisor.submit(
            executor,
            context.run,
            function,
            *args,
            **kwargs,
        )

    @staticmethod
    def _coerce_provider_outcome(provider: str, value: Any) -> ProviderOutcome:
        """Accept raw list Futures used by older callers and test doubles."""
        if isinstance(value, ProviderOutcome):
            return value
        return ProviderOutcome.from_items(provider, value)

    def _record_provider_outcome(
        self,
        status: ProviderStatus,
        *,
        error_type: str | None = None,
        retryable: bool = False,
    ) -> None:
        """Record the current worker's outcome without shared mutable state."""
        self._provider_outcome_local.outcome = (status, error_type, retryable)

    def _invoke_provider_outcome(
        self,
        provider: str,
        method,
        *args,
        **kwargs,
    ) -> ProviderOutcome:
        """Adapt a legacy list-returning provider method to a typed outcome."""
        self._provider_outcome_local.outcome = None
        try:
            items = method(*args, **kwargs)
        except Exception as exc:
            logger.exception("[MUSIC][PROVIDER][SYSTEM_ERROR] provider=%s", provider)
            return ProviderOutcome(
                provider=provider,
                status=ProviderStatus.SYSTEM_ERROR,
                error_type=type(exc).__name__,
            )

        recorded = getattr(self._provider_outcome_local, "outcome", None)
        if recorded is None:
            return ProviderOutcome.from_items(provider, items)
        status, error_type, retryable = recorded
        return ProviderOutcome.from_items(
            provider,
            items,
            status=status,
            error_type=error_type,
            retryable=retryable,
        )

    def _submit_candidate_provider(self, function, *args, **kwargs):
        """Submit provider work only when an instance-level task slot is available."""
        slots = self._candidate_task_slots
        if not slots.acquire(blocking=False):
            return None

        release_lock = threading.Lock()
        released = False

        def release_slot(_future=None):
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            slots.release()

        def run():
            return function(*args, **kwargs)

        try:
            future = self._submit_with_context(self._candidate_executor, run)
        except Exception as exc:
            release_slot()
            # Admission failure is local to this provider attempt; callers can
            # continue with the other source or remaining candidate slots.
            logger.warning(
                "[MUSIC][CANDIDATE][SUBMIT_REJECTED] error=%s",
                type(exc).__name__,
            )
            return None
        # Future callbacks also cover already-completed mocked Futures and cancellation.
        future.add_done_callback(release_slot)
        return future

    def _extract_candidate_metadata(
        self,
        candidate: dict,
        cancel_event: threading.Event | None = None,
    ) -> dict | None:
        """Resolve complete public metadata for one ambiguous flat candidate."""
        source = str(candidate.get("source") or "")
        semaphore = (
            self._youtube_metadata_semaphore
            if source == "YouTube"
            else self._soundcloud_search_semaphore
        )
        if not self._acquire_provider_slot(semaphore, cancel_event, 0.2):
            return None

        try:
            if cancel_event is not None and cancel_event.is_set():
                return None
            options: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "skip_download": True,
                "cachedir": (
                    _soundcloud_ytdlp_cache_dir()
                    if source == "SoundCloud"
                    else False
                ),
                "socket_timeout": 2,
                "retries": 0,
                "extractor_retries": 0,
                "logger": _YtDlpLogger(),
            }
            self._build_ydl_options(options)
            with yt_dlp.YoutubeDL(cast(Any, options)) as ydl:
                info = ydl.extract_info(
                    str(candidate.get("url") or ""),
                    download=False,
                )
            if not isinstance(info, dict):
                return None

            artist_value = info.get("artist")
            artist = str(artist_value).strip() if artist_value else None
            uploader = str(info.get("uploader") or "").strip() or None
            channel = str(info.get("channel") or uploader or "").strip() or None
            duration_value = info.get("duration")
            try:
                duration = (
                    float(duration_value)
                    if duration_value not in (None, "")
                    else None
                )
            except (TypeError, ValueError):
                duration = None
            return {
                "artist": artist,
                "uploader": uploader,
                "channel": channel,
                "duration": duration,
                # A channel is not artist evidence unless the extractor
                # returned an explicit artist/creator field.
                "is_flat": not bool(artist),
            }
        except Exception as exc:
            logger.debug(
                "[MUSIC][METADATA][UNAVAILABLE] source=%s type=%s",
                source,
                type(exc).__name__,
            )
            return None
        finally:
            semaphore.release()

    def _resolve_flat_candidate_metadata(
        self,
        candidates: list[dict],
        cancel_event: threading.Event | None = None,
    ) -> list[dict]:
        """Resolve at most three ambiguous flat results within a short deadline."""
        if cancel_event is not None and cancel_event.is_set():
            return candidates
        eligible = [
            item for item in candidates
            if item.get("is_flat")
            and (
                not item.get("artist")
                or item.get("match_confidence") != "high"
            )
        ][:3]
        if not eligible:
            return candidates

        futures = {
            self._submit_with_context(
                self._search_executor,
                self._extract_candidate_metadata,
                candidate,
                cancel_event,
            ): candidate
            for candidate in eligible
        }
        pending = set(futures)
        completed = set()
        metadata_deadline = time.monotonic() + 2.5
        while pending and not (
            cancel_event is not None and cancel_event.is_set()
        ):
            remaining = metadata_deadline - time.monotonic()
            if remaining <= 0:
                break
            done_now, pending = wait(
                pending,
                timeout=min(0.2, remaining),
                return_when=FIRST_COMPLETED,
            )
            completed.update(done_now)
        for future in pending:
            future.cancel()

        resolved_by_url = {}
        for future in completed:
            if cancel_event is not None and cancel_event.is_set():
                break
            try:
                metadata = future.result()
            except Exception:
                logger.debug(
                    "[MUSIC][METADATA][ERROR]",
                    exc_info=True,
                )
                continue
            if metadata:
                url = str(futures[future].get("url") or "")
                if url:
                    resolved_by_url[url] = metadata

        resolved = []
        for candidate in candidates:
            item = dict(candidate)
            metadata = resolved_by_url.get(str(item.get("url") or ""))
            if metadata:
                item.update(metadata)
            resolved.append(item)
        return resolved

    @staticmethod
    def _normalise_provider_track_identity(candidate: dict) -> dict:
        """Recover explicit artist/title pairs embedded in provider titles."""
        item = dict(candidate)
        provider_artist = str(item.get("artist") or "").strip()
        if provider_artist and provider_artist.casefold() not in {
            "youtube", "soundcloud", "vk"
        }:
            return item
        provider_title = str(item.get("title") or "").strip()
        parsed_artist, parsed_title = parse_provider_track_title(provider_title)
        if parsed_artist and parsed_title:
            if provider_artist:
                item["provider_artist"] = item.get("artist")
            item["provider_title"] = provider_title
            item["artist"] = parsed_artist
            item["title"] = parsed_title
        return item

    def _rank_raw_candidates(
        self,
        raw_candidates: list[dict],
        query: str,
        *,
        expected: dict | None,
        max_results: int,
        cancel_event: threading.Event | None = None,
    ) -> list[dict]:
        """Enrich a bounded top-three sample, then rank the complete raw pool."""
        raw_candidates = [
            self._normalise_provider_track_identity(item)
            for item in raw_candidates
        ]
        ranked = rank_music_results(
            raw_candidates,
            query,
            expected=expected,
        )
        if expected and expected.get("title"):
            ranked = [
                item for item in ranked
                if self._candidate_title_matches(item, expected)
                and not self._candidate_has_explicit_artist_mismatch(
                    item,
                    str(expected.get("artist") or ""),
                )
            ]
        elif not expected:
            # Keep flat candidates with unknown artist metadata eligible for
            # top-three resolution even when the visible title is incomplete.
            ranked = [
                item for item in ranked
                if item.get("title_match")
                or (item.get("is_flat") and not item.get("artist"))
            ]
        top_candidates = self._resolve_flat_candidate_metadata(
            ranked[:3],
            cancel_event=cancel_event,
        )
        enriched = self._enrich_youtube_metadata(
            top_candidates,
            cancel_event=cancel_event,
        )
        enriched_by_url = {
            str(item.get("url") or ""): item
            for item in enriched
            if item.get("url")
        }
        merge_fields = (
            "artist", "uploader", "channel", "channel_id", "duration",
            "is_flat", "view_count", "like_count", "upload_date",
            "published_timestamp", "live_status",
        )
        complete_pool = []
        for candidate in raw_candidates:
            item = dict(candidate)
            # Metadata resolution may return the provider's generic uploader
            # label ("SoundCloud") after the title already yielded a reliable
            # artist/title pair. Keep that parsed identity authoritative.
            parsed_identity = bool(item.get("provider_title"))
            parsed_artist = item.get("artist")
            parsed_title = item.get("title")
            extra = enriched_by_url.get(str(item.get("url") or ""))
            if extra:
                for field in merge_fields:
                    if extra.get(field) is not None:
                        item[field] = extra[field]
            if parsed_identity:
                item["artist"] = parsed_artist
                item["title"] = parsed_title
            complete_pool.append(item)

        ranked = rank_music_results(
            complete_pool,
            query,
            expected=expected,
        )
        if expected:
            ranked = self._filter_relevant_candidates(ranked, expected)
        else:
            ranked = [
                item for item in ranked
                if item.get("title_match")
            ]
        return ranked[:max_results]

    def _enrich_youtube_metadata(
        self,
        results: list[dict],
        cancel_event: threading.Event | None = None,
    ) -> list[dict]:
        """Fetch public statistics for a small batch of YouTube video IDs."""
        if cancel_event is not None and cancel_event.is_set():
            return results

        cache = getattr(self, "_music_cache", None)
        get_track_metadata = getattr(cache, "get_track_metadata", None)
        if callable(get_track_metadata):
            for result in results:
                cached = get_track_metadata(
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
            timeout=0.5,
        ):
            self._youtube_metadata_semaphore.release()
            return results

        try:
            response = None
            retryable_statuses = {429, 500, 502, 503, 504}
            for attempt in range(2):
                if cancel_event is not None and cancel_event.is_set():
                    return results
                try:
                    response = requests.get(
                        "https://www.googleapis.com/youtube/v3/videos",
                        params={
                            "part": "snippet,statistics,contentDetails",
                            "id": ",".join(video_ids),
                            "key": api_key,
                        },
                        timeout=(1.0, 2.0),
                    )
                except requests.RequestException:
                    if attempt or (cancel_event is not None and cancel_event.is_set()):
                        raise
                    if cancel_event is not None:
                        if cancel_event.wait(0.25):
                            return results
                    else:
                        time.sleep(0.25)
                    continue

                status = int(getattr(response, "status_code", 200))
                if status in retryable_statuses and attempt == 0:
                    if cancel_event is not None:
                        if cancel_event.wait(0.25):
                            return results
                    else:
                        time.sleep(0.25)
                    if cancel_event is not None and cancel_event.is_set():
                        return results
                    continue

                # Non-retryable HTTP errors (e.g. 404) fail immediately.
                response.raise_for_status()
                break
            if response is None or (cancel_event is not None and cancel_event.is_set()):
                return results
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
            if cancel_event is not None and cancel_event.is_set():
                self._record_provider_outcome(ProviderStatus.CANCELLED)
            else:
                self._record_provider_outcome(
                    ProviderStatus.TRANSIENT_ERROR,
                    error_type="CapacityTimeout",
                    retryable=True,
                )
                logger.warning("[MUSIC][SOURCE][SOUNDCLOUD][CAPACITY_TIMEOUT]")
            return []

        if not self._soundcloud_rate_limiter.acquire(
            cancel_event=cancel_event,
            timeout=PROVIDER_SLOT_WAIT_TIMEOUT,
        ):
            self._soundcloud_search_semaphore.release()
            if cancel_event is not None and cancel_event.is_set():
                self._record_provider_outcome(ProviderStatus.CANCELLED)
            else:
                self._record_provider_outcome(
                    ProviderStatus.TRANSIENT_ERROR,
                    error_type="RateLimitWaitTimeout",
                    retryable=True,
                )
                logger.warning("[MUSIC][SOURCE][SOUNDCLOUD][RATE_LIMIT_WAIT_TIMEOUT]")
            return []

        options: dict[str, Any] = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "default_search": f"scsearch{max_results * 2}:",
            "extract_flat": "in_playlist",
            # SoundCloud's public client ID is cached by yt-dlp. Keep this
            # cache enabled so a transient homepage/WAF failure does not
            # break every subsequent search.
            "cachedir": _soundcloud_ytdlp_cache_dir(),
            "socket_timeout": 6,
            "retries": 0,
            "extractor_retries": 0,
            "logger": _YtDlpLogger(),
        }

        results = []
        provider_error = False

        try:
            if cancel_event is not None and cancel_event.is_set():
                self._record_provider_outcome(ProviderStatus.CANCELLED)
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

                    duration = entry.get("duration")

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
                        RawTrackCandidate.from_provider_entry(
                            entry,
                            source="SoundCloud",
                            url=url,
                            duration=duration,
                        ).to_dict()
                    )

        except yt_dlp.utils.DownloadError as exc:
            provider_error = True
            message = str(exc)
            normalized_message = message.casefold()
            rate_limited = "429" in normalized_message or "too many requests" in normalized_message or "rate limit" in normalized_message
            provider_timeout = _YtDlpLogger._is_transient_network_error(message) and any(
                marker in normalized_message for marker in ("timeout", "timed out", "timed-out")
            )
            self._record_provider_outcome(
                ProviderStatus.TRANSIENT_ERROR,
                error_type=(
                    "RateLimited" if rate_limited
                    else "ProviderTimeout" if provider_timeout
                    else type(exc).__name__
                ),
                retryable=rate_limited or _YtDlpLogger._is_transient_network_error(message),
            )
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
        except Exception as exc:
            provider_error = True
            self._record_provider_outcome(
                ProviderStatus.SYSTEM_ERROR,
                error_type=type(exc).__name__,
            )
            logger.exception("[MUSIC][SOURCE][SOUNDCLOUD][ERROR] query_len=%s", len(query))
        finally:
            self._soundcloud_search_semaphore.release()

        if getattr(self._provider_outcome_local, "outcome", None) is None:
            if cancel_event is not None and cancel_event.is_set():
                self._record_provider_outcome(ProviderStatus.CANCELLED)
            else:
                self._record_provider_outcome(
                    ProviderStatus.SUCCESS if results else ProviderStatus.NOT_FOUND,
                )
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
            if cancel_event is not None and cancel_event.is_set():
                self._record_provider_outcome(ProviderStatus.CANCELLED)
            else:
                self._record_provider_outcome(
                    ProviderStatus.TRANSIENT_ERROR,
                    error_type="CapacityTimeout",
                    retryable=True,
                )
                logger.warning("[MUSIC][SOURCE][YOUTUBE][CAPACITY_TIMEOUT]")
            return []

        if not self._youtube_rate_limiter.acquire(
            cancel_event=cancel_event,
            timeout=PROVIDER_SLOT_WAIT_TIMEOUT,
        ):
            self._youtube_search_semaphore.release()
            if cancel_event is not None and cancel_event.is_set():
                self._record_provider_outcome(ProviderStatus.CANCELLED)
            else:
                self._record_provider_outcome(
                    ProviderStatus.TRANSIENT_ERROR,
                    error_type="RateLimitWaitTimeout",
                    retryable=True,
                )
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
            "socket_timeout": 6,
            "retries": 0,
            "extractor_retries": 0,
            # Skip unavailable/age-restricted entries without aborting the
            # entire YouTube search playlist.
            "ignoreerrors": True,
            "logger": _YtDlpLogger(),
        }

        results = []
        provider_error = False

        try:
            if cancel_event is not None and cancel_event.is_set():
                self._record_provider_outcome(ProviderStatus.CANCELLED)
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

                    duration = entry.get("duration")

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
                        RawTrackCandidate.from_provider_entry(
                            entry,
                            source="YouTube",
                            url=url,
                            duration=duration,
                        ).to_dict()
                    )

        except yt_dlp.utils.DownloadError as exc:
            provider_error = True
            message = str(exc)
            normalized_message = message.casefold()
            rate_limited = "429" in normalized_message or "too many requests" in normalized_message or "rate limit" in normalized_message
            provider_timeout = _YtDlpLogger._is_transient_network_error(message) and any(
                marker in normalized_message for marker in ("timeout", "timed out", "timed-out")
            )
            self._record_provider_outcome(
                ProviderStatus.TRANSIENT_ERROR,
                error_type=(
                    "RateLimited" if rate_limited
                    else "ProviderTimeout" if provider_timeout
                    else type(exc).__name__
                ),
                retryable=rate_limited or _YtDlpLogger._is_transient_network_error(message),
            )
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
        except Exception as exc:
            provider_error = True
            self._record_provider_outcome(
                ProviderStatus.SYSTEM_ERROR,
                error_type=type(exc).__name__,
            )
            logger.exception("[MUSIC][SOURCE][YOUTUBE][ERROR] query_len=%s", len(query))
        finally:
            self._youtube_search_semaphore.release()

        if getattr(self._provider_outcome_local, "outcome", None) is None:
            self._record_provider_outcome(
                ProviderStatus.SUCCESS if results else ProviderStatus.NOT_FOUND,
            )
        logger.debug(
            "[MUSIC][SOURCE][YOUTUBE][%s] query_len=%s results=%s",
            "SUCCESS" if results else ("ERROR" if provider_error else "NO_RESULTS"),
            len(query),
            len(results),
        )
        return results

    def search_with_discovery(
        self,
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
    ) -> list[dict] | None:
        """Run direct audio discovery through isolated legacy-provider adapters."""
        if not query or not query.strip():
            return None
        deadline = SearchDeadline.after(PROVIDER_SEARCH_TIMEOUT + PROVIDER_SEARCH_GRACE)
        providers = (
            LegacyAudioSearchProvider("YouTube", self._search_youtube, self._invoke_provider_outcome),
            LegacyAudioSearchProvider("SoundCloud", self._search_soundcloud, self._invoke_provider_outcome),
        )
        discovery = AudioDiscovery(
            lambda function, *args, **kwargs: self._submit_with_context(
                self._search_executor, function, *args, **kwargs
            ),
            per_provider_timeout_seconds=PROVIDER_SEARCH_TIMEOUT,
        )
        outcome = discovery.search(
            query, providers, limit=max_results, deadline=deadline, cancel_event=cancel_event
        )
        if cancel_event is not None and cancel_event.is_set():
            return None
        raw_candidates = [candidate.to_legacy_dict() for candidate in outcome.items]
        if not raw_candidates:
            logger.warning(
                "[MUSIC][AUDIO][NO_CANDIDATES] outcome=%s partial_degraded=%s",
                outcome.status.value, bool(outcome.metadata.get("partial_degraded")),
            )
            return None
        ranked = rank_music_results(raw_candidates, query, expected=None)
        if not ranked:
            ranked = raw_candidates
        title_confirmed = [item for item in ranked if item.get("title_match")]
        if title_confirmed:
            ranked = title_confirmed
        else:
            # Lyric fragments rarely occur in track titles. Provider search
            # relevance is retained as a user-selectable fallback, never as
            # an identity confirmation or an automatic download decision.
            ranked = ranked[:min(3, max_results)]
            for item in ranked:
                item["identity_status"] = "uncertain"
                item["identity_reason"] = "direct_lyric_query_fallback"
        ranked = self._filter_unwanted_variants(ranked, query)
        results = ranked[:max_results] or None
        ranked_outcome = "filtered" if raw_candidates and not results else outcome.status.value
        logger.info(
            "[MUSIC][AUDIO][RANKED] outcome=%s candidates=%s results=%s partial_degraded=%s",
            ranked_outcome, len(raw_candidates), len(results or []),
            bool(outcome.metadata.get("partial_degraded")),
        )
        return results

    @staticmethod
    def _canonical_music_fallback_url(item: dict) -> str:
        """Canonicalize provider URLs before deduplicating merged fallback results."""
        url = str(item.get("url") or "").strip()
        if not url:
            return ""

        track_id = str(item.get("track_id") or "").strip()
        if track_id and str(item.get("source") or "").casefold() == "youtube":
            return f"youtube:{track_id}"

        parsed = urlsplit(url)
        host = (parsed.hostname or "").casefold()
        path = parsed.path.rstrip("/")
        if host in {"youtu.be"}:
            video_id = path.lstrip("/").split("/", maxsplit=1)[0]
            return f"youtube:{video_id}" if video_id else url
        if host in {
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
            "music.youtube.com",
        }:
            video_id = parse_qs(parsed.query).get("v", [""])[0]
            if video_id:
                return f"youtube:{video_id}"
            for marker in ("shorts/", "embed/", "live/"):
                if marker in path:
                    video_id = path.split(marker, maxsplit=1)[1].split("/", maxsplit=1)[0]
                    return f"youtube:{video_id}" if video_id else url

        if host in {
            "soundcloud.com",
            "www.soundcloud.com",
            "m.soundcloud.com",
            "on.soundcloud.com",
        }:
            return f"soundcloud:{host}{path}".casefold()
        return f"{host}{path}".casefold() if host else url.casefold()

    def search_candidates_with_fallback(
        self,
        candidates: list[dict],
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
    ) -> list[dict] | None:
        """Run lyric-candidate and original-query discovery concurrently in one budget.

        The direct path is reserved for a single or weakly verified lyric result,
        where uncertain Genius matching must not block audio discovery.
        """
        if cancel_event is not None and cancel_event.is_set():
            return None
        deadline = SearchDeadline.after(CANDIDATE_SEARCH_TIMEOUT)
        operation_cancel = threading.Event()
        futures = {}
        degraded_paths: list[str] = []
        try:
            future = self._submit_with_context(
                self._search_executor, self.search_candidates, candidates,
                max_results, operation_cancel,
            )
            futures[future] = "lyrics_candidates"
        except Exception as exc:
            degraded_paths.append("lyrics_candidates")
            logger.warning("[MUSIC][AUDIO][FALLBACK_SUBMIT_FAILED] path=lyrics_candidates error=%s",
                           type(exc).__name__)
        try:
            future = self._submit_with_context(
                self._search_executor, self.search_with_discovery, query,
                max_results, operation_cancel,
            )
            futures[future] = "original_query"
        except Exception as exc:
            degraded_paths.append("original_query")
            logger.warning("[MUSIC][AUDIO][FALLBACK_SUBMIT_FAILED] path=original_query error=%s",
                           type(exc).__name__)

        pending = set(futures)
        done = set()
        while pending and not deadline.expired():
            if cancel_event is not None and cancel_event.is_set():
                operation_cancel.set()
                break
            completed, pending = wait(
                pending,
                timeout=min(0.2, deadline.remaining_seconds()),
                return_when=FIRST_COMPLETED,
            )
            done.update(completed)
            # Return useful direct audio without waiting for a slow lyrics branch.
            direct_future = next(
                (future for future, label in futures.items() if label == "original_query"),
                None,
            )
            if direct_future is not None and direct_future in done:
                try:
                    if direct_future.result():
                        operation_cancel.set()
                        break
                except Exception:
                    pass
        if cancel_event is not None and cancel_event.is_set():
            operation_cancel.set()
            for future in pending:
                future.cancel()
            return None
        if deadline.expired():
            # Future.cancel() cannot stop an already running worker; signal both
            # branches cooperatively before releasing the caller's stage slot.
            operation_cancel.set()
        for future in pending:
            if future.done():
                done.add(future)
            else:
                future.cancel()

        candidate_results: list[dict] = []
        direct_results: list[dict] = []
        for future, label in futures.items():
            if future not in done:
                degraded_paths.append(label)
                logger.warning("[MUSIC][AUDIO][FALLBACK_TIMEOUT] path=%s", label)
                continue
            try:
                target = candidate_results if label == "lyrics_candidates" else direct_results
                target.extend(future.result() or [])
            except Exception:
                degraded_paths.append(label)
                logger.exception("[MUSIC][AUDIO][FALLBACK_ERROR] path=%s", label)

        def _ranking_score(item: dict, source: str) -> float:
            try:
                score = float(item.get("ranking_score") or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            if source == "original_query":
                if item.get("identity_status") == "uncertain":
                    score -= 0.12
                elif not item.get("title_match"):
                    score -= 0.05
            else:
                score += 0.02
            return score

        ranked_candidates = sorted(
            candidate_results,
            key=lambda item: _ranking_score(item, "lyrics_candidates"),
            reverse=True,
        )
        ranked_direct = sorted(
            direct_results,
            key=lambda item: _ranking_score(item, "original_query"),
            reverse=True,
        )
        confirmed_direct = [
            item for item in ranked_direct
            if item.get("title_match") and item.get("identity_status") != "uncertain"
        ]
        direct_quota = min(
            2 if confirmed_direct else 1,
            len(ranked_direct),
            max_results,
        )
        candidate_quota = max(0, max_results - direct_quota)
        prioritized_results = [
            *ranked_candidates[:candidate_quota],
            *ranked_direct[:direct_quota],
            *ranked_candidates[candidate_quota:],
            *ranked_direct[direct_quota:],
        ]
        merged: list[dict] = []
        seen_urls: set[str] = set()
        seen_identities: set[tuple[str, str, int | None]] = set()
        for item in prioritized_results:
            canonical_url = self._canonical_music_fallback_url(item)
            artist_key = normalize_match_text(item.get("artist") or "")
            title_key = normalize_match_text(item.get("title") or "")
            try:
                duration = float(item.get("duration") or 0)
                duration_bucket = round(duration / 5) if duration > 0 else None
            except (TypeError, ValueError):
                duration_bucket = None
            identity_key = (artist_key, title_key, duration_bucket)
            if (
                not canonical_url or canonical_url in seen_urls
                or (artist_key and title_key and identity_key in seen_identities)
            ):
                continue
            seen_urls.add(canonical_url)
            if artist_key and title_key:
                seen_identities.add(identity_key)
            merged.append(item)
            if len(merged) >= max_results:
                break
        cascade_status = (
            "partial" if merged and degraded_paths
            else "error" if degraded_paths
            else "success" if merged
            else "no_accepted_results"
        )
        logger.info(
            "[MUSIC][AUDIO][CASCADE_COMPLETE] outcome=%s lyrics_candidates=%s "
            "direct_candidates=%s results=%s degraded_paths=%s duration_ms=%.1f",
            cascade_status,
            len(candidate_results), len(direct_results), len(merged),
            ",".join(degraded_paths) or "none",
            (CANDIDATE_SEARCH_TIMEOUT - deadline.remaining_seconds()) * 1000,
        )
        return merged or None

    def search(
        self,
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        expected: dict | None = None,
    ) -> list[dict] | None:
        """Ищет треки на двух площадках параллельно."""
        if (
            not query
            or not query.strip()
            or (cancel_event is not None and cancel_event.is_set())
        ):
            return None

        expected = expected if expected is not None else self._split_artist_title(query)
        cache = getattr(self, "_music_cache", None)
        cache_query = (
            "v2|"
            + query
            + "|artist="
            + str((expected or {}).get("artist") or "")
            + "|title="
            + str((expected or {}).get("title") or "")
        )
        if cache is not None:
            cached_raw = cache.get_search(
                "audio_raw:v2:combined",
                cache_query,
                max_results,
            )
            if cached_raw is not None:
                cached_results = self._rank_raw_candidates(
                    cached_raw,
                    query,
                    expected=expected,
                    max_results=max_results,
                    cancel_event=cancel_event,
                )
                if cancel_event is not None and cancel_event.is_set():
                    return None
                if cached_results:
                    logger.info(
                        "[MUSIC][CACHE][RAW_HIT] results=%s",
                        len(cached_raw),
                    )
                    return cached_results
                logger.info(
                    "[MUSIC][CACHE][RAW_MISS] reason=no_relevant_candidates"
                )

        external_cancel_event = cancel_event
        if cancel_event is None:
            cancel_event = threading.Event()
        logger.info("[MUSIC][SEARCH][START] query_len=%s", len(query))

        provider_kwargs = {"cancel_event": cancel_event}
        provider_started_at = {"SoundCloud": time.monotonic()}
        soundcloud_future = self._submit_with_context(
            self._search_executor,
            self._invoke_provider_outcome,
            "SoundCloud",
            self._search_soundcloud,
            query,
            max_results,
            **provider_kwargs,
        )

        provider_started_at["YouTube"] = time.monotonic()
        youtube_future = self._submit_with_context(
            self._search_executor,
            self._invoke_provider_outcome,
            "YouTube",
            self._search_youtube,
            query,
            max_results,
            **provider_kwargs,
        )

        soundcloud_results = []
        youtube_results = []
        provider_outcomes: list[ProviderOutcome] = []

        # Both providers share one deadline. Waiting on Future.result()
        # sequentially could make the user wait indefinitely when a provider
        # stalls; unfinished work is cancelled where possible and ignored.
        def wait_for_providers(futures, timeout, *, first_completed=False):
            pending_futures = set(futures)
            if external_cancel_event is None:
                kwargs = {"timeout": timeout}
                if first_completed:
                    kwargs["return_when"] = FIRST_COMPLETED
                return wait(pending_futures, **kwargs)

            completed_futures = set()
            deadline = time.monotonic() + timeout
            while pending_futures:
                if cancel_event.is_set():
                    break
                remaining = deadline - time.monotonic()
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

        retry_variants = deobfuscated_text_variants(query)[:2]
        search_started_at = time.monotonic()
        total_search_deadline = (
            search_started_at + PROVIDER_SEARCH_TIMEOUT + PROVIDER_SEARCH_GRACE
        )
        # Keep time for recovery only when normalization produced another query.
        retry_reserve = _music_search_retry_reserve(retry_variants)
        search_deadline = total_search_deadline - retry_reserve - PROVIDER_SEARCH_GRACE
        done, pending = wait_for_providers(
            (soundcloud_future, youtube_future),
            max(0.0, search_deadline - time.monotonic()),
            first_completed=True,
        )

        if cancel_event.is_set():
            for future in pending:
                future.cancel()
            return None

        # Phase A waits for both providers up to the shared deadline.
        # A full page from one source is not evidence that the other source
        # cannot contribute better matches or useful alternatives.
        if pending:
            remaining = max(0.0, search_deadline - time.monotonic())
            if remaining:
                late_done, pending = wait_for_providers(pending, remaining)
                done.update(late_done)
            if pending and not cancel_event.is_set():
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
            if future.done():
                # Close the small race between wait() returning and timeout cleanup.
                done.add(future)
            else:
                future.cancel()

        timed_out_sources = []
        if soundcloud_future in done:
            try:
                soundcloud_outcome = self._coerce_provider_outcome(
                    "SoundCloud", soundcloud_future.result(),
                )
                provider_outcomes.append(soundcloud_outcome)
                soundcloud_results = list(soundcloud_outcome.items)
            except Exception as exc:
                provider_outcomes.append(ProviderOutcome(
                    provider="SoundCloud",
                    status=ProviderStatus.SYSTEM_ERROR,
                    error_type=type(exc).__name__,
                ))
                logger.exception("[MUSIC][SOURCE][SOUNDCLOUD][ERROR] query_len=%s", len(query))
        else:
            timed_out_sources.append("SoundCloud")
            provider_outcomes.append(ProviderOutcome(
                provider="SoundCloud",
                status=ProviderStatus.TRANSIENT_ERROR,
                error_type="ProviderTimeout",
                retryable=True,
            ))
            logger.warning(
                "[MUSIC][SOURCE][SOUNDCLOUD][TIMEOUT] query_len=%s deadline=%ss",
                len(query),
                PROVIDER_SEARCH_TIMEOUT + PROVIDER_SEARCH_GRACE,
            )

        if youtube_future in done:
            try:
                youtube_outcome = self._coerce_provider_outcome(
                    "YouTube", youtube_future.result(),
                )
                provider_outcomes.append(youtube_outcome)
                youtube_results = list(youtube_outcome.items)
            except Exception as exc:
                provider_outcomes.append(ProviderOutcome(
                    provider="YouTube",
                    status=ProviderStatus.SYSTEM_ERROR,
                    error_type=type(exc).__name__,
                ))
                logger.exception("[MUSIC][SOURCE][YOUTUBE][ERROR] query_len=%s", len(query))
        else:
            timed_out_sources.append("YouTube")
            provider_outcomes.append(ProviderOutcome(
                provider="YouTube",
                status=ProviderStatus.TRANSIENT_ERROR,
                error_type="ProviderTimeout",
                retryable=True,
            ))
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

        raw_results = [
            self._normalise_provider_track_identity(item)
            for item in results
        ]
        preliminary = rank_music_results(
            raw_results,
            query,
            expected=expected,
        )
        if expected and expected.get("title"):
            preliminary = [
                item for item in preliminary
                if self._candidate_title_matches(item, expected)
                and not self._candidate_has_explicit_artist_mismatch(
                    item,
                    str(expected.get("artist") or ""),
                )
            ]
        elif expected and expected.get("artist"):
            preliminary = [
                item for item in preliminary
                if item.get("artist_match_score", 0.0) >= 0.5
                or self._candidate_artist_in_title(
                    str(expected["artist"]),
                    str(item.get("title") or ""),
                )
            ]
        elif not expected:
            preliminary = [
                item for item in preliminary
                if item.get("title_match")
            ]
        final_results = preliminary[:max_results] or None

        # Recovery runs before the slower phase-B metadata lookup so a
        # candidate-resolution request cannot consume its reserved time.
        needs_artist_recovery = bool(
            expected
            and expected.get("artist")
            and any(
                item.get("is_flat") and not item.get("artist")
                for item in preliminary
            )
        )
        if (
            (final_results is None or needs_artist_recovery)
            and not cancel_event.is_set()
            and total_search_deadline - time.monotonic()
            >= DEOBFUSCATION_RETRY_MIN_REMAINING_SECONDS
        ):
            retry_futures = {}
            for retry_query in retry_variants:
                if (
                    cancel_event.is_set()
                    or total_search_deadline - time.monotonic()
                    < DEOBFUSCATION_RETRY_MIN_REMAINING_SECONDS
                ):
                    break
                for source, provider in (
                    ("YouTube", self._search_youtube),
                    ("SoundCloud", self._search_soundcloud),
                ):
                    if (
                        cancel_event.is_set()
                        or total_search_deadline - time.monotonic()
                        < DEOBFUSCATION_RETRY_MIN_REMAINING_SECONDS
                    ):
                        break
                    future = self._submit_with_context(
                        self._search_executor,
                        self._invoke_provider_outcome,
                        source,
                        provider,
                        retry_query,
                        max_results,
                        cancel_event=cancel_event,
                    )
                    retry_futures[future] = retry_query

            if retry_futures:
                retry_done, retry_pending = wait_for_providers(
                    retry_futures,
                    max(0.0, total_search_deadline - time.monotonic()),
                )
                if cancel_event.is_set():
                    for future in retry_pending:
                        future.cancel()
                    return None

                retry_results = []
                for future in retry_done:
                    try:
                        outcome = self._coerce_provider_outcome(
                            "Music provider", future.result(),
                        )
                        provider_outcomes.append(outcome)
                        retry_results.extend(outcome.items)
                    except Exception as exc:
                        provider_outcomes.append(ProviderOutcome(
                            provider="Music provider",
                            status=ProviderStatus.SYSTEM_ERROR,
                            error_type=type(exc).__name__,
                        ))
                        logger.warning(
                            "[MUSIC][SEARCH][DEOBFUSCATION_ERROR]",
                            exc_info=True,
                        )
                for future in retry_pending:
                    if future.done():
                        try:
                            outcome = self._coerce_provider_outcome(
                                "Music provider", future.result(),
                            )
                            provider_outcomes.append(outcome)
                            retry_results.extend(outcome.items)
                        except Exception as exc:
                            provider_outcomes.append(ProviderOutcome(
                                provider="Music provider",
                                status=ProviderStatus.SYSTEM_ERROR,
                                error_type=type(exc).__name__,
                            ))
                            logger.exception(
                                "[MUSIC][SEARCH][DEOBFUSCATION_LATE_ERROR]",
                            )
                    else:
                        provider_outcomes.append(ProviderOutcome(
                            provider="Music provider",
                            status=ProviderStatus.TRANSIENT_ERROR,
                            error_type="ProviderTimeout",
                            retryable=True,
                        ))
                        future.cancel()

                if retry_results:
                    combined_results = list(results)
                    seen_retry_urls = {
                        str(item.get("url") or "") for item in combined_results
                    }
                    for item in retry_results:
                        url = str(item.get("url") or "")
                        if url and url not in seen_retry_urls:
                            combined_results.append(item)
                            seen_retry_urls.add(url)
                    raw_results = [dict(item) for item in combined_results]
                    final_results = (
                        self._rank_raw_candidates(
                            raw_results,
                            query,
                            expected=expected,
                            max_results=max_results,
                            cancel_event=cancel_event,
                        )
                        or None
                    )
                    if final_results:
                        logger.info(
                            "[MUSIC][SEARCH][DEOBFUSCATION_RETRY] raw_candidates=%s",
                            len(raw_results),
                        )

        if raw_results and not cancel_event.is_set():
            final_results = (
                self._rank_raw_candidates(
                    raw_results,
                    query,
                    expected=expected,
                    max_results=max_results,
                    cancel_event=cancel_event,
                )
                or None
            )

        if cancel_event.is_set():
            return None

        has_provider_failure = any(
            outcome.status in {
                ProviderStatus.TRANSIENT_ERROR,
                ProviderStatus.SYSTEM_ERROR,
            }
            for outcome in provider_outcomes
        )
        if raw_results and cache is not None and not has_provider_failure:
            cache.set_search(
                "audio_raw:v2:combined",
                cache_query,
                max_results,
                raw_results,
            )

        result_count = len(final_results) if final_results else 0
        for outcome in provider_outcomes:
            if (
                getattr(outcome, "error_type", None) == "ProviderTimeout"
                and outcome.provider not in timed_out_sources
            ):
                timed_out_sources.append(outcome.provider)
        for outcome in provider_outcomes:
            legacy_status = getattr(outcome.status, "value", str(outcome.status))
            error_type = str(getattr(outcome, "error_type", "") or "")
            normalized_status = {
                "success": "ok", "not_found": "empty",
                "system_error": "error",
            }.get(legacy_status, legacy_status)
            if legacy_status == "transient_error":
                normalized_status = (
                    "rate_limited" if error_type == "RateLimited"
                    else "timeout" if error_type == "ProviderTimeout"
                    else "error"
                )
            provider_started = provider_started_at.get(outcome.provider, search_started_at)
            logger.info(
                "[MUSIC][AUDIO][PROVIDER] provider=%s outcome=%s duration_ms=%.1f candidates_count=%s",
                outcome.provider, normalized_status,
                (time.monotonic() - provider_started) * 1000, len(outcome.items),
            )
        raw_candidate_count = sum(len(outcome.items) for outcome in provider_outcomes)
        partial_degraded = bool(result_count and has_provider_failure)
        rate_limited_sources = [
            outcome.provider for outcome in provider_outcomes
            if getattr(outcome, "error_type", None) == "RateLimited"
        ]
        search_status = (
            "PARTIAL" if result_count and has_provider_failure
            else "SUCCESS" if result_count
            else "TIMEOUT" if timed_out_sources
            else "RATE_LIMITED" if rate_limited_sources
            else "ERROR" if has_provider_failure
            else "FILTERED" if raw_candidate_count
            else "NO_RESULTS"
        )
        logger.info(
            "[MUSIC][SEARCH][%s] query_len=%s candidates_received=%s results=%s timed_out=%s rate_limited=%s partial_degraded=%s",
            search_status,
            len(query),
            raw_candidate_count,
            result_count,
            ",".join(timed_out_sources) or "none",
            ",".join(rate_limited_sources) or "none",
            partial_degraded,
        )
        return final_results

    @staticmethod
    def _split_artist_title(query: str) -> dict[str, str] | None:
        """Parse explicit Artist — Title input without splitting hyphenated names."""
        normalized = " ".join(str(query or "").split())
        if len(normalized.split()) > 8:
            return None
        match = re.fullmatch(r"(.+?)\s+[-—–]\s+(.+)", normalized)
        if not match:
            return None
        artist, title = (part.strip() for part in match.groups())
        return {"artist": artist, "title": title} if artist and title else None

    @classmethod
    def _filter_relevant_candidates(
        cls,
        tracks: list[dict],
        expected: dict[str, str] | None,
    ) -> list[dict]:
        """Filter title and explicit artist contradictions only for parsed intent."""
        if not expected:
            return tracks
        if not expected.get("title"):
            # Artist-only queries need positive identity evidence. A provider
            # may omit artist metadata, but then the requested artist must be
            # present in the displayed title instead.
            expected_artist = str(expected.get("artist") or "")
            if not expected_artist:
                return [track for track in tracks if isinstance(track, dict)]
            return [
                track for track in tracks
                if isinstance(track, dict)
                and not cls._candidate_has_explicit_artist_mismatch(
                    track, expected_artist
                )
                and (
                    assess_music_candidate(
                        track, {"artist": expected_artist}
                    ).get("artist_match_score", 0.0) >= 0.5
                    or cls._candidate_artist_in_title(
                        expected_artist,
                        str(track.get("title") or ""),
                    )
                )
            ]
        return [
            track for track in tracks
            if isinstance(track, dict)
            and cls._candidate_title_matches(track, expected)
            and not cls._candidate_has_explicit_artist_mismatch(
                track, expected.get("artist", "")
            )
        ]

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
            normalized = normalize_match_text(value)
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
                expected_translit = tokens(
                    transliterate_words(normalize_match_text(variant))
                )
                actual_translit = tokens(
                    transliterate_words(normalize_match_text(str(track.get("title") or "")))
                )
                if expected_translit:
                    overlaps.append(
                        len(expected_translit & actual_translit) / len(expected_translit)
                    )
        return max(overlaps, default=0.0)

    @staticmethod
    def _candidate_artist_in_title(artist: str, title: str) -> bool:
        """Check whether the normalized artist name occurs in the full provider title."""
        def normalize(value: str) -> str:
            return normalize_match_text(value)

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
        generic_values = {"youtube", "soundcloud", "unknown", "unknown artist"}

        def normalize(value: object) -> str:
            return normalize_match_text(value)

        expected = normalize(expected_artist)
        evidence_fields = ["artist"]
        if not track.get("is_flat"):
            evidence_fields.append("channel")
        evidence = {
            normalize(track.get(field))
            for field in evidence_fields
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
            normalized = normalize_match_text(value)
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
            minimum_overlap = 1.0 if len(expected) == 1 else 0.6
            overlap = len(expected & actual) / len(expected)
            expected_translit = tokens(
                transliterate_words(normalize_match_text(variant))
            )
            actual_translit = tokens(
                transliterate_words(normalize_match_text(str(track.get("title") or "")))
            )
            translit_overlap = (
                len(expected_translit & actual_translit) / len(expected_translit)
                if expected_translit else 0.0
            )
            if max(overlap, translit_overlap) >= minimum_overlap:
                return True
        return False

    def search_candidates(
        self,
        candidates: list[dict],
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
    ) -> list[dict] | None:
        """Search providers concurrently and collect verified matches through a shared deadline."""
        if cancel_event is not None and cancel_event.is_set():
            return None
        external_cancel_event = cancel_event
        if cancel_event is None:
            cancel_event = threading.Event()

        usable = []
        cleaned_queries = []
        for candidate in candidates:
            if not isinstance(candidate, dict) or not candidate.get("title"):
                continue
            clean_artist = self._clean_provider_query_part(
                str(candidate.get("artist") or "")
            )
            clean_title = self._clean_provider_query_part(str(candidate["title"]))
            if not clean_title:
                continue
            usable.append(candidate)
            cleaned_queries.append((clean_artist, clean_title))
            if len(usable) >= 5:
                break
        if not usable:
            logger.info("[MUSIC][CANDIDATES][NO_RESULTS] no usable lyric candidates")
            return None

        futures = {}
        submit_rejected_by_source: dict[str, int] = {}

        def submit_provider(index: int, song: dict, source: str, query: str) -> bool:
            method = self._search_youtube if source == "YouTube" else self._search_soundcloud
            try:
                future = self._submit_candidate_provider(
                    self._invoke_provider_outcome,
                    source,
                    method,
                    query,
                    max_results,
                    cancel_event=cancel_event,
                )
            except Exception:
                submit_rejected_by_source[source] = submit_rejected_by_source.get(source, 0) + 1
                logger.exception(
                    "[MUSIC][CANDIDATE][SUBMIT_ERROR] provider=%s dropped_reason=provider_submit_rejected",
                    source,
                )
                return False
            if future is None:
                submit_rejected_by_source[source] = submit_rejected_by_source.get(source, 0) + 1
                logger.warning(
                    "[MUSIC][CANDIDATE][SUBMIT_REJECTED] provider=%s dropped_reason=provider_submit_rejected",
                    source,
                )
                return False
            futures[future] = (index, song, source, time.monotonic())
            return True

        # Genius candidates arrive in relevance order; start only the first wave.
        for index, song in enumerate(usable[:3]):
            clean_artist, clean_title = cleaned_queries[index]
            query = f"{clean_artist} {clean_title}".strip()
            for source in ("YouTube", "SoundCloud"):
                # Provider admission is independent: a full slot for one source
                # must not prevent the other source from starting.
                submit_provider(index, song, source, query)


        deadline = time.monotonic() + CANDIDATE_SEARCH_TIMEOUT
        # Reserve part of the total deadline for mixed-script recovery. Without
        # this, slow primary providers can consume the entire budget before retry.
        retry_reserve = min(2.0, CANDIDATE_SEARCH_TIMEOUT * 0.2)
        primary_deadline = deadline - retry_reserve
        pending = set(futures)
        grouped: list[list[dict]] = [[] for _ in usable]
        alternatives: list[dict] = []
        timed_out = []
        processed = set()
        received_audio_candidates = 0
        dropped_by_reason: dict[str, int] = {
            f"provider_submit_rejected_{source.casefold()}": count
            for source, count in submit_rejected_by_source.items()
        }

        def record_drop(reason: str) -> None:
            dropped_by_reason[reason] = dropped_by_reason.get(reason, 0) + 1

        def wait_with_cancellation(futures_to_wait, timeout, *, first_completed=False):
            pending_futures = set(futures_to_wait)
            completed_futures = set()
            if external_cancel_event is None:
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
            nonlocal received_audio_candidates
            for future in completed:
                if future in processed:
                    continue
                processed.add(future)
                index, song, source, _submitted_at = futures[future]
                try:
                    outcome = future.result()
                    tracks = outcome.items if isinstance(outcome, ProviderOutcome) else (outcome or [])
                    received_audio_candidates += len(tracks)
                    provider_status = getattr(getattr(outcome, "status", None), "value", "legacy_success")
                    provider_error_type = str(getattr(outcome, "error_type", "") or "")
                    if provider_status == "transient_error":
                        provider_status = (
                            "rate_limited" if provider_error_type == "RateLimited"
                            else "timeout" if provider_error_type == "ProviderTimeout"
                            else "error"
                        )
                    logger.info(
                        "[MUSIC][CANDIDATE][PROVIDER] provider=%s outcome=%s duration_ms=%.1f candidates_count=%s",
                        source, provider_status, (time.monotonic() - _submitted_at) * 1000, len(tracks),
                    )
                    if provider_status not in {"success", "legacy_success", "not_found"}:
                        record_drop(f"provider_{provider_status}")
                        logger.warning(
                            "[MUSIC][CANDIDATE][PROVIDER_DEGRADED] provider=%s outcome=%s candidates_count=%s",
                            source, provider_status, len(tracks),
                        )
                except Exception:
                    record_drop("provider_error")
                    logger.exception(
                        "[MUSIC][CANDIDATE][ERROR] song=%s — %s source=%s",
                        (song.get("artist") or ""),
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
                    if not isinstance(track, dict):
                        record_drop("invalid_provider_payload")
                        logger.debug(
                            "[MUSIC][CANDIDATE][FILTERED] dropped_reason=invalid_provider_payload song=%s — %s title=%r source=%s",
                            song.get("artist") or "", song["title"], type(track).__name__, source,
                        )
                        continue
                    identity_track = self._normalise_provider_track_identity(track)
                    parsed_provider_title = bool(identity_track.get("provider_title"))
                    if parsed_provider_title:
                        identity_track["provider_artist"] = track.get("artist")
                    item = assess_music_candidate(
                        identity_track,
                        matching_song,
                        query=f"{clean_artist} {clean_title}",
                    )
                    verdict = evaluate_candidate_identity(
                        identity_track, matching_song, query=f"{clean_artist} {clean_title}",
                    )
                    if parsed_provider_title:
                        item["provider_title"] = track.get("title")
                        item["title"] = identity_track["title"]
                        item["artist"] = identity_track["artist"]
                    if verdict["status"] == "rejected":
                        reason = str(verdict.get("reason") or "rejected")
                        if reason == "title_mismatch":
                            item.update({
                                "identity_status": "alternative",
                                "identity_reason": reason,
                                "match_confidence": 0.2,
                                "demotion_reason": reason,
                                "title_match": False,
                                "ranking_score": min(float(item.get("ranking_score") or 0.0), 0.2),
                                "matched_song": f"{song.get('artist') or ''} — {song['title']}",
                            })
                            alternatives.append(item)
                            record_drop("identity_title_mismatch_demoted")
                            continue
                        record_drop(f"identity_{reason}")
                        logger.debug(
                            "[MUSIC][CANDIDATE][FILTERED] dropped_reason=%s unrelated provider artist "
                            "song=%s — %s provider_artist=%r channel=%r "
                            "artist_score=%.3f source=%s",
                            verdict.get("reason", "identity_rejected"),
                            (song.get("artist") or ""),
                            song["title"],
                            track.get("artist"),
                            track.get("channel") or track.get("uploader"),
                            item.get("artist_match_score", 0.0),
                            source,
                        )
                        continue
                    item["title_match"] = True
                    item["identity_status"] = verdict["status"]
                    item["identity_reason"] = verdict["reason"]
                    item["match_confidence"] = 0.9 if verdict["status"] == "confirmed" else 0.55
                    item["demotion_reason"] = None if verdict["status"] == "confirmed" else verdict["reason"]
                    item["matched_song"] = f"{song.get('artist') or ''} — {song['title']}"
                    grouped[index].append(item)

        def combine() -> list[dict]:
            combined: list[dict] = []
            seen_urls: set[str] = set()
            seen_identities: set[tuple[str, str, int | None]] = set()
            provider_counts: dict[str, int] = {}
            provider_limit = max(1, max_results)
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
                    url = str(track.get("url") or "").strip()
                    source_name = str(track.get("source") or "unknown").casefold()
                    artist_key = normalize_match_text(track.get("artist") or "")
                    title_key = normalize_match_text(track.get("title") or "")
                    try:
                        duration = float(track.get("duration") or 0)
                        duration_bucket = round(duration / 5) if duration > 0 else None
                    except (TypeError, ValueError):
                        duration_bucket = None
                    identity_key = (artist_key, title_key, duration_bucket)
                    if (
                        not url or url in seen_urls
                        or provider_counts.get(source_name, 0) >= provider_limit
                        or (
                            artist_key and title_key
                            and identity_key in seen_identities
                        )
                    ):
                        continue
                    seen_urls.add(url)
                    if artist_key and title_key:
                        seen_identities.add(identity_key)
                    provider_counts[source_name] = provider_counts.get(source_name, 0) + 1
                    combined.append(track)
                    if len(combined) >= max_results:
                        return combined
            return combined

        # Wait for both providers through the shared primary deadline. A
        # complete first page from one source must not suppress better matches
        # or alternatives that the other source may still return.
        done, pending = wait_with_cancellation(
            pending,
            max(0.0, primary_deadline - time.monotonic()),
            first_completed=True,
        )
        if cancel_event is not None and cancel_event.is_set():
            for future in pending:
                future.cancel()
            return None
        collect(done)
        combined = combine()

        if done and pending:
            remaining = max(0.0, primary_deadline - time.monotonic())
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

        for future in pending:
            index, song, source, submitted_at = futures[future]

            # A future can finish between wait() returning and this loop.
            # Collect it instead of incorrectly reporting a timeout.
            if future.done():
                collect((future,))
                continue

            timed_out.append(source)
            cancelled = future.cancel()
            if not cancelled:
                def log_late_completion(
                    completed,
                    *,
                    candidate=song,
                    provider=source,
                    started_at=submitted_at,
                ):
                    elapsed_ms = (time.monotonic() - started_at) * 1000
                    try:
                        late_result = completed.result()
                        late_tracks = (
                            late_result.items
                            if isinstance(late_result, ProviderOutcome)
                            else (late_result or [])
                        )
                    except Exception:
                        logger.debug(
                            "[MUSIC][CANDIDATE][LATE_COMPLETION] "
                            "song=%s — %s source=%s status=error elapsed_ms=%.1f",
                            candidate.get("artist") or "",
                            candidate["title"],
                            provider,
                            elapsed_ms,
                        )
                        return
                    logger.debug(
                        "[MUSIC][CANDIDATE][LATE_COMPLETION] "
                        "song=%s — %s source=%s status=success results=%s elapsed_ms=%.1f",
                        candidate.get("artist") or "",
                        candidate["title"],
                        provider,
                        len(late_tracks),
                        elapsed_ms,
                    )

                future.add_done_callback(log_late_completion)
            logger.debug(
                "[MUSIC][CANDIDATE][TIMEOUT] song=%s — %s source=%s deadline=%ss",
                (song.get("artist") or ""),
                song["title"],
                source,
                CANDIDATE_SEARCH_TIMEOUT,
            )

        # Admit candidates four and five only if completed work released real slots.
        if len(combined) < max_results and time.monotonic() < primary_deadline:
            wave_two = set()
            for index in range(3, min(5, len(usable))):
                clean_artist, clean_title = cleaned_queries[index]
                query = f"{clean_artist} {clean_title}".strip()
                for source in ("YouTube", "SoundCloud"):
                    if time.monotonic() >= primary_deadline:
                        break
                    if submit_provider(index, usable[index], source, query):
                        wave_two.add(next(reversed(futures)))
            if wave_two:
                wave_done, wave_pending = wait_with_cancellation(
                    wave_two, max(0.0, primary_deadline - time.monotonic()),
                )
                if cancel_event.is_set():
                    for future in wave_pending:
                        future.cancel()
                    return None
                collect(wave_done)
                for future in wave_pending:
                    future.cancel()
                combined = combine()

        combined = combine()

        # Retry each candidate that produced no verified result. A match for
        # another song must not suppress recovery for this candidate.
        if (
            not cancel_event.is_set()
            and deadline - time.monotonic() >= DEOBFUSCATION_RETRY_MIN_REMAINING_SECONDS
        ):
            retry_futures = {}
            retry_budget = max(0.0, deadline - time.monotonic())
            retry_deadline = time.monotonic() + retry_budget
            for index, song in enumerate(usable[:3]):
                if grouped[index] or cancel_event.is_set():
                    continue
                clean_artist, clean_title = cleaned_queries[index]
                variants = deobfuscated_text_variants(
                    f"{clean_artist} {clean_title}"
                )
                for retry_query in variants[:2]:
                    for source, search_method in (
                        ("YouTube", self._search_youtube),
                        ("SoundCloud", self._search_soundcloud),
                    ):
                        # Do not enqueue provider work after the shared search
                        # deadline; cancelling a running Future cannot stop its thread.
                        if (
                            cancel_event.is_set()
                            or retry_deadline - time.monotonic()
                            < DEOBFUSCATION_RETRY_MIN_REMAINING_SECONDS
                        ):
                            break
                        future = self._submit_candidate_provider(
                            self._invoke_provider_outcome,
                            source,
                            search_method,
                            retry_query,
                            max_results,
                            cancel_event=cancel_event,
                        )
                        if future is None:
                            continue
                        retry_futures[future] = (index, song, source)
                    if time.monotonic() >= retry_deadline:
                        break

            if retry_futures:
                logger.info(
                    "[MUSIC][CANDIDATES][DEOBFUSCATION_RETRY] queries=%s candidates=%s",
                    len(retry_futures),
                    len({details[0] for details in retry_futures.values()}),
                )
                retry_timeout = max(0.0, retry_deadline - time.monotonic())
                retry_done, retry_pending = wait_with_cancellation(
                    set(retry_futures),
                    retry_timeout,
                )
                if cancel_event.is_set():
                    for future in retry_pending:
                        future.cancel()
                    return None

                seen_retry_urls = {
                    str(item.get("url") or "")
                    for group in grouped for item in group
                }
                for future in retry_done:
                    index, song, source = retry_futures[future]
                    try:
                        outcome = future.result()
                        tracks = outcome.items if isinstance(outcome, ProviderOutcome) else (outcome or [])
                    except Exception:
                        logger.warning(
                            "[MUSIC][CANDIDATE][DEOBFUSCATION_ERROR] source=%s",
                            source,
                            exc_info=True,
                        )
                        continue
                    clean_artist, clean_title = cleaned_queries[index]
                    matching_song = {
                        **song, "artist": clean_artist, "title": clean_title,
                    }
                    for track in tracks:
                        if not isinstance(track, dict):
                            continue
                        item = assess_music_candidate(
                            track, matching_song,
                            query=f"{clean_artist} {clean_title}",
                        )
                        verdict = evaluate_candidate_identity(
                            track, matching_song, query=f"{clean_artist} {clean_title}",
                        )
                        if verdict["status"] == "rejected":
                            continue
                        item["identity_status"] = verdict["status"]
                        item["identity_reason"] = verdict["reason"]
                        url = str(item.get("url") or "")
                        if not url or url in seen_retry_urls:
                            continue
                        item["matched_song"] = f"{song.get('artist') or ''} — {song['title']}"
                        grouped[index].append(item)
                        seen_retry_urls.add(url)

                for future in retry_pending:
                    future.cancel()
                combined = combine()

        if combined:
            # Resolve only the strongest three flat candidates. This prevents
            # a channel/uploader label from being mistaken for artist identity.
            resolved = self._resolve_flat_candidate_metadata(
                combined[:3],
                cancel_event=cancel_event,
            )
            if cancel_event.is_set():
                return None
            resolved_by_url = {
                str(item.get("url") or ""): item
                for item in resolved
                if item.get("url")
            }
            for index, group in enumerate(grouped):
                clean_artist, clean_title = cleaned_queries[index]
                matching_song = {
                    "artist": clean_artist,
                    "title": clean_title,
                }
                validated_group = []
                for track in group:
                    item = dict(track)
                    # Preserve the identity parsed from the provider title if
                    # flat-metadata lookup returns a generic source/uploader.
                    parsed_identity = bool(item.get("provider_title"))
                    parsed_artist = item.get("artist")
                    parsed_title = item.get("title")
                    metadata = resolved_by_url.get(str(item.get("url") or ""))
                    if metadata:
                        item.update(metadata)
                    if parsed_identity:
                        item["artist"] = parsed_artist
                        item["title"] = parsed_title
                    verdict = evaluate_candidate_identity(
                        item, matching_song, query=f"{clean_artist} {clean_title}",
                    )
                    if verdict["status"] == "rejected":
                        continue
                    short_title = (
                        self._candidate_significant_title_word_count(matching_song) < 3
                    )
                    # yt-dlp may populate artist/channel with a source label.
                    # Such labels must not unlock short, ambiguous titles.
                    generic_provider_labels = {
                        "youtube", "soundcloud", "vk", "unknown", "unknown artist",
                    }
                    artist_label = normalize_match_text(item.get("artist"))
                    channel_label = normalize_match_text(item.get("channel"))
                    has_artist_evidence = bool(
                        (
                            artist_label
                            and artist_label not in generic_provider_labels
                        )
                        or (
                            channel_label
                            and not item.get("is_flat")
                            and channel_label not in generic_provider_labels
                        )
                        or self._candidate_artist_in_title(
                            clean_artist, str(item.get("title") or ""),
                        )
                    )
                    if verdict["status"] == "uncertain" and short_title and not has_artist_evidence:
                        continue
                    item.update(
                        assess_music_candidate(
                            item, matching_song, query=f"{clean_artist} {clean_title}",
                        )
                    )
                    item["identity_status"] = verdict["status"]
                    item["identity_reason"] = verdict["reason"]
                    validated_group.append(item)
                grouped[index] = validated_group

            combined = combine()
            stats_enriched = self._enrich_youtube_metadata(
                combined[:3],
                cancel_event=cancel_event,
            )
            stats_by_url = {
                str(item.get("url") or ""): item
                for item in stats_enriched
                if item.get("url")
            }
            for item in combined:
                stats = stats_by_url.get(str(item.get("url") or ""))
                if stats:
                    parsed_identity = bool(item.get("provider_title"))
                    parsed_artist = item.get("artist")
                    parsed_title = item.get("title")
                    for field in (
                        "artist", "channel", "channel_id", "view_count",
                        "like_count", "upload_date", "published_timestamp",
                        "live_status", "duration",
                    ):
                        if stats.get(field) is not None:
                            item[field] = stats[field]
                    if parsed_identity:
                        item["artist"] = parsed_artist
                        item["title"] = parsed_title
                matched_artist, _separator, matched_title = str(
                    item.get("matched_song") or ""
                ).partition(" — ")
                clean_artist = self._clean_provider_query_part(matched_artist)
                clean_title = self._clean_provider_query_part(matched_title)
                item.update(
                    assess_music_candidate(
                        item,
                        {"artist": clean_artist, "title": clean_title},
                        query=f"{clean_artist} {clean_title}".strip(),
                    )
                )
            for group in grouped:
                group.sort(
                    key=lambda item: item.get("ranking_score", 0.0),
                    reverse=True,
                )
            if cancel_event.is_set():
                return None
            combined = combine()
            has_provider_failure = any(
                reason.startswith("provider_") for reason in dropped_by_reason
            ) or bool(timed_out)
            logger.info(
                "[MUSIC][CANDIDATES][%s] received=%s verified=%s audio_candidates_received=%s results=%s timed_out=%s partial_degraded=%s dropped_by_reason=%s",
                "PARTIAL" if has_provider_failure else "SUCCESS",
                len(candidates),
                len(usable),
                received_audio_candidates,
                len(combined),
                ",".join(timed_out) or "none",
                has_provider_failure,
                dropped_by_reason,
            )
            remaining = max(0, max_results - len(combined))
            return (combined[:max_results] + alternatives[:remaining]) or None

        has_provider_failure = any(
            reason.startswith("provider_") for reason in dropped_by_reason
        )
        has_rate_limit = "provider_rate_limited" in dropped_by_reason
        has_provider_timeout = "provider_timeout" in dropped_by_reason
        final_outcome = (
            "TIMEOUT" if timed_out or has_provider_timeout
            else "RATE_LIMITED" if has_rate_limit
            else "ERROR" if has_provider_failure
            else "FILTERED" if received_audio_candidates
            else "NO_RESULTS"
        )
        logger.warning(
            "[MUSIC][CANDIDATES][%s] received=%s verified=%s audio_candidates_received=%s timed_out=%s dropped_by_reason=%s",
            final_outcome,
            len(candidates),
            len(usable),
            received_audio_candidates,
            ",".join(timed_out) or "none",
            dropped_by_reason,
        )
        return None

    def search_candidates_result(
        self,
        candidates: list[dict],
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
    ) -> SearchResult[dict]:
        """Typed counterpart to the legacy list-returning candidate search."""
        items = self.search_candidates(
            candidates, max_results=max_results, cancel_event=cancel_event,
        ) or []
        primary = tuple(
            item for item in items
            if item.get("identity_status") not in {"alternative", "uncertain"}
        )
        alternatives = tuple(
            item for item in items
            if item.get("identity_status") in {"alternative", "uncertain"}
        )
        if primary:
            outcome = TypedProviderOutcome.ok("lyrics-candidate-audio", primary)
        elif alternatives:
            outcome = TypedProviderOutcome.partial(
                "lyrics-candidate-audio", alternatives,
                error_type="NoConfidentPrimaryMatches",
            )
        else:
            outcome = TypedProviderOutcome.empty("lyrics-candidate-audio")
        return SearchResult(
            primary=primary, alternatives=alternatives, outcome=outcome,
            metadata={"primary_count": len(primary), "alternative_count": len(alternatives)},
        )

    def search_candidates_with_fallback_result(
        self,
        candidates: list[dict],
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
    ) -> SearchResult[dict]:
        """Typed counterpart to the legacy lyrics/direct fallback search."""
        items = self.search_candidates_with_fallback(
            candidates,
            query,
            max_results=max_results,
            cancel_event=cancel_event,
        ) or []
        primary = tuple(
            item for item in items
            if item.get("identity_status") not in {"alternative", "uncertain"}
        )
        alternatives = tuple(
            item for item in items
            if item.get("identity_status") in {"alternative", "uncertain"}
        )
        if primary:
            outcome = TypedProviderOutcome.ok("lyrics-direct-fallback", primary)
        elif alternatives:
            outcome = TypedProviderOutcome.partial(
                "lyrics-direct-fallback",
                alternatives,
                error_type="NoConfidentPrimaryMatches",
            )
        else:
            outcome = TypedProviderOutcome.empty("lyrics-direct-fallback")
        return SearchResult(
            primary=primary,
            alternatives=alternatives,
            outcome=outcome,
            metadata={
                "primary_count": len(primary),
                "alternative_count": len(alternatives),
            },
        )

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

        return hostname in _ALLOWED_MUSIC_HOSTS

    def download(
        self,
        url: str,
        output_path: str | Path,
        cancel_event: threading.Event | None = None,
        attempt_id: int | None = None,
        on_failure: Callable[[str], None] | None = None,
    ) -> str | None:
        """Скачивает аудио в MP3 и поддерживает отмену текущей операции.

        `on_failure` получает причину распознанного YouTube sign-in или bot-check.
        """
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
                normalized_message = message.casefold().replace("’", "'")
                is_youtube_source = source_host.casefold().endswith(
                    ("youtube.com", "youtu.be")
                )
                is_youtube_bot_check = is_youtube_source and any(
                    marker in normalized_message
                    for marker in (
                        "not a bot",
                        "bot check",
                        "bot-check",
                        "verify you're human",
                        "confirm you're human",
                        "confirm you are human",
                    )
                )
                is_youtube_sign_in_required = (
                    is_youtube_source
                    and not _YtDlpLogger._is_age_restriction(message)
                    and (
                        "sign in to confirm" in normalized_message
                        or "sign in to view" in normalized_message
                    )
                )
                if is_youtube_bot_check or is_youtube_sign_in_required:
                    failure_reason = (
                        "youtube_bot_check"
                        if is_youtube_bot_check
                        else "youtube_sign_in_required"
                    )
                    log_download_failure(failure_reason, type(exc).__name__)
                    logger.warning(
                        "YouTube требует входа или проверки пользователя; источник "
                        "этой площадки в текущем поиске будет исключён. source=%s",
                        source_host,
                    )
                    if on_failure is not None:
                        try:
                            on_failure(failure_reason)
                        except Exception:
                            logger.exception(
                                "[MUSIC][DOWNLOAD][FAILURE_CALLBACK_ERROR] attempt=%s",
                                attempt_label,
                            )
                elif _YtDlpLogger._is_age_restriction(message):
                    # An age gate is specific to this video, not evidence that
                    # the whole YouTube provider is blocked for this session.
                    log_download_failure("youtube_age_restricted", type(exc).__name__)
                elif "DRM protected" in message:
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
                recognize_method = shazam.recognize
                try:
                    parameters = inspect.signature(recognize_method).parameters
                except (TypeError, ValueError):
                    parameters = {}
                supports_kwargs = any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters.values()
                )
                if "max_skew" in parameters or supports_kwargs:
                    result = await recognize_method(
                        str(filepath),
                        max_skew=1e-3,
                    )
                else:
                    logger.warning(
                        "[MUSIC][SHAZAM][MAX_SKEW_UNSUPPORTED] "
                        "shazamio_version_compatibility=true"
                    )
                    result = await recognize_method(str(filepath))

            if not isinstance(result, dict):
                return None
            track = result.get("track")
            if not track:
                return None

            return {
                "title": track.get("title", "Неизвестно"),
                "artist": track.get("subtitle", "Неизвестен"),
            }

        except Exception as exc:
            if type(exc).__name__ == "SignatureError":
                logger.warning(
                    "[MUSIC][SHAZAM][UNSUPPORTED_FORMAT] error_type=%s",
                    type(exc).__name__,
                )
                return None
            logger.exception("Ошибка распознавания Shazam.")
            return None

    def recognize(self, filepath: str | Path) -> dict | None:
        """Run Shazam only when a bounded polling-thread slot is immediately available."""
        if not self._shazam_semaphore.acquire(blocking=False):
            logger.info("[MUSIC][SHAZAM][BUSY] reason=semaphore_unavailable fallback=voice_transcription")
            return None
        try:
            return asyncio.run(self._recognize_shazam_async(filepath))
        except Exception:
            logger.exception("Критическая ошибка Shazam.")
            return None
        finally:
            self._shazam_semaphore.release()

    def maintenance_cache(self) -> bool:
        """Run deferred SQLite music-cache maintenance outside request handlers."""
        cache = getattr(self, "_music_cache", None)
        return True if cache is None else cache.maintenance()

    def shutdown(self) -> None:
        """Cancel queued work and wait for active provider operations to finish."""
        self._candidate_executor.shutdown(
            wait=True,
            cancel_futures=True,
        )
        self._candidate_task_slots = threading.BoundedSemaphore(6)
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
        self._candidate_task_slots = threading.BoundedSemaphore(6)
        self._search_executor.shutdown(
            wait=False,
            cancel_futures=True,
        )
        cache = getattr(self, "_music_cache", None)
        if cache is not None:
            cache.close()
