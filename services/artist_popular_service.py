"""Получение популярных треков выбранного исполнителя через YouTube Music."""

import logging
import threading
from concurrent.futures import Future
from functools import partial

import requests

from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Callable

from services.text_normalization import normalize_text, transliterate_words


logger = logging.getLogger("music.artist_popular")

DEFAULT_CACHE_TTL = 6 * 60 * 60
MAX_CACHE_ENTRIES = 1000
TRACK_LIMIT = 10
ARTIST_CACHE_NAMESPACE = "artist-popular-v2"
YTMUSIC_REQUEST_TIMEOUT = (3.05, 10.0)


@dataclass(frozen=True)
class PopularArtistTrack:
    """Normalized track metadata returned by the artist catalog."""

    title: str
    artist: str
    duration_seconds: int | None = None


class ArtistPopularNotFound(LookupError):
    """Raised when the provider cannot supply usable popular tracks."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class PopularArtistResult:
    """Artist name and immutable list of normalized popular tracks."""

    artist: str
    tracks: tuple[PopularArtistTrack, ...]


class ArtistPopularTracksService:
    """Изолированный адаптер над публичным каталогом YouTube Music."""

    def __init__(
        self,
        cache_ttl: int = DEFAULT_CACHE_TTL,
        client_factory: Callable | None = None,
        cache=None,
    ) -> None:
        self.cache_ttl = max(0, int(cache_ttl))
        self._client_factory = client_factory
        self._cache = cache
        self._lock = threading.RLock()
        self._inflight: dict[str, Future] = {}

    def _create_client(self):
        factory = self._client_factory
        if factory is None:
            from ytmusicapi import YTMusic

            session = requests.Session()
            session.request = partial(session.request, timeout=YTMUSIC_REQUEST_TIMEOUT)
            try:
                client = YTMusic(requests_session=session)
            except Exception:
                try:
                    session.close()
                except Exception:
                    logger.debug(
                        "Не удалось закрыть HTTP-сессию после ошибки создания YTMusic.",
                        exc_info=True,
                    )
                raise
            return client, session
        return factory(), None

    @staticmethod
    def _artist_name(item: dict) -> str:
        return str(item.get("artist") or item.get("title") or "").strip()

    @staticmethod
    def _artist_match_score(expected: str, actual: str) -> float:
        """Compare artist names across punctuation, case and Cyrillic transliteration."""
        expected_normalized = normalize_text(expected)
        actual_normalized = normalize_text(actual)
        if not expected_normalized or not actual_normalized:
            return 0.0

        expected_variants = {
            expected_normalized,
            transliterate_words(expected_normalized),
        }
        actual_variants = {
            actual_normalized,
            transliterate_words(actual_normalized),
        }
        score = max(
            SequenceMatcher(None, left, right).ratio()
            for left in expected_variants
            for right in actual_variants
        )
        for left in expected_variants:
            left_tokens = set(left.split())
            if not left_tokens:
                continue
            for right in actual_variants:
                right_tokens = set(right.split())
                if left_tokens <= right_tokens:
                    score = max(score, 0.9)
        return score

    @classmethod
    def _artist_matches(cls, expected: str, actual: str) -> bool:
        """Require a strong artist identity match before using catalog data."""
        return cls._artist_match_score(expected, actual) >= 0.84

    @classmethod
    def _track_artist_matches(cls, track: dict, expected_artist: str) -> bool:
        """Accept tracks only when provider artist metadata includes the requested artist."""
        artists = track.get("artists") or []
        names = [
            str(item.get("name") or "").strip()
            for item in artists
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        if not names and track.get("artist"):
            names = [str(track["artist"]).strip()]
        # Missing provider artist metadata is tolerated; an explicit contradiction is not.
        return not names or any(
            cls._artist_matches(expected_artist, name) for name in names
        )

    @staticmethod
    def _track_artist(track: dict, fallback: str) -> str:
        artists = track.get("artists") or []
        names = [
            str(item.get("name") or "").strip()
            for item in artists
            if isinstance(item, dict)
        ]
        if not names and track.get("artist"):
            names = [str(track["artist"]).strip()]
        return ", ".join(name for name in names if name) or fallback

    @staticmethod
    def _duration_seconds(track: dict) -> int | None:
        value = track.get("duration_seconds")
        if value is None:
            value = track.get("duration")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            seconds = int(value)
            return seconds if seconds > 0 else None
        if isinstance(value, str):
            parts = value.strip().split(":")
            if parts and all(part.isdigit() for part in parts):
                seconds = 0
                for part in parts:
                    seconds = seconds * 60 + int(part)
                return seconds if seconds > 0 else None
        return None

    @staticmethod
    def _extract_tracks(client, artist_info: dict, artist_name: str):
        songs = artist_info.get("songs") or {}
        tracks = songs.get("results") or []
        browse_id = songs.get("browseId")

        if browse_id:
            try:
                playlist = client.get_playlist(browse_id, limit=TRACK_LIMIT)
            except Exception as exc:
                # The artist response may already contain usable songs.results.
                # A playlist endpoint failure must not discard that fallback.
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][PLAYLIST_FALLBACK] artist_len=%s error=%s",
                    len(artist_name),
                    type(exc).__name__,
                )
            else:
                if isinstance(playlist, dict) and isinstance(playlist.get("tracks"), list):
                    playlist_tracks = playlist["tracks"]
                    if any(
                        isinstance(item, dict)
                        and str(item.get("title") or "").strip()
                        and ArtistPopularTracksService._track_artist_matches(
                            item, artist_name
                        )
                        for item in playlist_tracks
                    ):
                        tracks = playlist_tracks

        if not isinstance(tracks, list) or not tracks:
            raise ArtistPopularNotFound(
                f"У исполнителя «{artist_name}» API не вернул список популярных треков.",
                reason="empty_api_response",
            )

        normalized = []
        seen = set()
        for item in tracks:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            if not ArtistPopularTracksService._track_artist_matches(item, artist_name):
                continue
            artist = ArtistPopularTracksService._track_artist(item, artist_name)
            key = (title.casefold(), artist.casefold())
            if key in seen:
                continue
            seen.add(key)
            normalized.append(
                PopularArtistTrack(
                    title=title,
                    artist=artist,
                    duration_seconds=ArtistPopularTracksService._duration_seconds(item),
                )
            )
            if len(normalized) >= TRACK_LIMIT:
                break
        if not normalized:
            raise ArtistPopularNotFound(
                f"У исполнителя «{artist_name}» получены только пустые или некорректные записи.",
                reason="filtered",
            )
        return tuple(normalized)

    def get_popular_tracks(self, query: str) -> PopularArtistResult:
        """Read persistent cache or share one provider lookup among concurrent callers."""
        query = " ".join(str(query or "").split())
        if not query:
            raise ValueError("Укажи имя исполнителя.")

        cache_key = query.casefold().replace("ё", "е")
        cache_query = f"{ARTIST_CACHE_NAMESPACE} {query}"
        if self._cache is not None and self.cache_ttl > 0:
            cached = self._cache.get_artist_popular(
                cache_query,
                ttl_seconds=self.cache_ttl,
            )
            if cached is not None:
                cached_artist = str(cached.get("artist") or query).strip()
                if not self._artist_matches(query, cached_artist):
                    logger.warning(
                        "[MUSIC][ARTIST_POPULAR][CACHE_REJECTED] query_len=%s reason=artist_mismatch",
                        len(query),
                    )
                    clear = getattr(self._cache, "clear_artist_popular", None)
                    if callable(clear):
                        clear(cache_query)
                    cached = None
                cached_tracks = tuple(
                    PopularArtistTrack(
                        title=str(item["title"]).strip(),
                        artist=str(item.get("artist") or cached_artist).strip(),
                        duration_seconds=self._duration_seconds(item),
                    )
                    for item in ((cached or {}).get("tracks") or [])
                    if isinstance(item, dict)
                    and str(item.get("title") or "").strip()
                )[:TRACK_LIMIT]
                if cached_tracks and cached is not None:
                    cached_tracks = tuple(
                        track for track in cached_tracks
                        if self._artist_matches(query, track.artist)
                    )
                if cached_tracks and cached is not None:
                    logger.info(
                        "[MUSIC][ARTIST_POPULAR][CACHE_HIT] query_len=%s tracks=%s",
                        len(query),
                        len(cached_tracks),
                    )
                    return PopularArtistResult(
                        artist=cached_artist,
                        tracks=cached_tracks,
                    )
                logger.info(
                    "[MUSIC][ARTIST_POPULAR][CACHE_EMPTY] query_len=%s reason=filtered",
                    len(query),
                )
            else:
                logger.info(
                    "[MUSIC][ARTIST_POPULAR][CACHE_MISS] query_len=%s",
                    len(query),
                )

        with self._lock:
            future = self._inflight.get(cache_key)
            is_owner = future is None
            if is_owner:
                future = Future()
                self._inflight[cache_key] = future

        if not is_owner:
            return future.result()

        try:
            result = self._fetch_popular_tracks(query)
            if self._cache is not None and self.cache_ttl > 0:
                self._cache.set_artist_popular(
                    cache_query,
                    result.artist,
                    [
                        {
                            "title": track.title,
                            "artist": track.artist,
                            "duration_seconds": track.duration_seconds,
                        }
                        for track in result.tracks[:TRACK_LIMIT]
                    ],
                    ttl_seconds=self.cache_ttl,
                    max_artists=MAX_CACHE_ENTRIES,
                )
            future.set_result(result)
            return result
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self._lock:
                if self._inflight.get(cache_key) is future:
                    self._inflight.pop(cache_key, None)

    def _fetch_popular_tracks(self, query: str) -> PopularArtistResult:
        """Запрашивает каталог YouTube Music без обращения к кэшу."""
        logger.info("[MUSIC][ARTIST_POPULAR][FETCH] query_len=%s", len(query))
        client, session = self._create_client()
        try:
            artists = client.search(query, filter="artists", limit=5)
            if not artists:
                raise ArtistPopularNotFound(f"Исполнитель не найден: {query}", reason="no_artist_candidates")

            candidates = [
                item for item in artists
                if isinstance(item, dict) and str(item.get("browseId") or "").strip()
            ]
            logger.info(
                "[MUSIC][ARTIST_POPULAR][CANDIDATES] query=%r returned=%s selectable=%s names=%r",
                query,
                len(artists),
                len(candidates),
                [self._artist_name(item) for item in artists[:5] if isinstance(item, dict)],
            )
            if not candidates:
                raise ArtistPopularNotFound(
                    f"Не найден исполнитель: {query}",
                    reason="no_artist_candidates",
                )

            scored_candidates = [
                (
                    self._artist_match_score(query, self._artist_name(item)),
                    item,
                )
                for item in candidates
                if self._artist_name(item)
            ]
            if not scored_candidates:
                raise ArtistPopularNotFound(
                    f"Не найден исполнитель: {query}",
                    reason="no_artist_candidates",
                )
            best_score, artist_item = max(
                scored_candidates,
                key=lambda candidate: candidate[0],
            )
            if best_score < 0.84:
                raise ArtistPopularNotFound(
                    f"Не удалось подтвердить исполнителя: {query}",
                    reason="artist_mismatch",
                )
            artist_id = artist_item["browseId"]
            artist_name = self._artist_name(artist_item)
            logger.info(
                "[MUSIC][ARTIST_POPULAR][ARTIST_SELECTED] query=%r artist=%r",
                query,
                artist_name,
            )

            artist_info = client.get_artist(artist_id)
            if not isinstance(artist_info, dict):
                raise ArtistPopularNotFound(
                    "YouTube Music не вернул информацию об исполнителе.",
                    reason="empty_api_response",
                )

            profile_name = str(artist_info.get("name") or artist_name).strip()
            if not self._artist_matches(query, profile_name):
                raise ArtistPopularNotFound(
                    f"YouTube Music вернул профиль другого исполнителя вместо «{query}».",
                    reason="artist_profile_mismatch",
                )
            artist_name = profile_name

            tracks = self._extract_tracks(client, artist_info, artist_name)

            result = PopularArtistResult(artist=artist_name, tracks=tracks)
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    logger.warning(
                        "Не удалось закрыть HTTP-сессию YouTube Music.",
                        exc_info=True,
                    )
        logger.info(
            "[MUSIC][ARTIST_POPULAR][SUCCESS] artist_len=%s tracks=%s",
            len(artist_name),
            len(tracks),
        )
        return result

    def clear_cache(self, query: str | None = None) -> None:
        """Compatibility hook; persisted cache cleanup is owned by SQLite maintenance."""
        if self._cache is None:
            return
        clear = getattr(self._cache, "clear_artist_popular", None)
        if callable(clear):
            clear(query)
