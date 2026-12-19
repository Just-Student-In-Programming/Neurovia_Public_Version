"""Кэш музыкальных метаданных и поиска в SQLite с ограниченным LRU в памяти."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from storage.sqlite_connection import connect_database


logger = logging.getLogger("music.cache")

_TRACK_FIELDS = (
    "track_id",
    "uploader",
    "is_flat",
    "raw_metadata",
    "matched_song",
    "title",
    "artist",
    "url",
    "duration",
    "source",
    "channel",
    "channel_id",
    "view_count",
    "like_count",
    "upload_date",
    "published_timestamp",
    "live_status",
    "version_type",
    "title_match",
    "match_confidence",
    "title_match_score",
    "artist_match_score",
    "originality_score",
    "ranking_score",
    "popularity_score",
    "official_channel_signal",
    "id", "provider", "source_url",
    "trackName", "artistName", "albumName", "instrumental",
    "plainLyrics", "syncedLyrics",
)


def _normalize_query(value: str) -> str:
    return " ".join((value or "").casefold().replace("ё", "е").split())


class SQLiteMusicCache:
    """Сохраняет результаты поиска на диске и удерживает ограниченный по объёму LRU в памяти."""

    def __init__(
        self,
        path: str | Path,
        *,
        max_db_bytes: int = 500 * 1024 * 1024,
        max_memory_bytes: int = 48 * 1024 * 1024,
        max_track_records: int = 100_000,
        default_ttl_seconds: int = 30 * 60,
    ) -> None:
        if max_db_bytes < 1024 * 1024 or max_memory_bytes < 1024:
            raise ValueError("Music cache limits are too small")
        if max_track_records < 1 or default_ttl_seconds < 1:
            raise ValueError("Music cache limits must be positive")

        self.path = Path(path)
        self.max_db_bytes = max_db_bytes
        self.max_memory_bytes = max_memory_bytes
        self.max_track_records = max_track_records
        self.default_ttl_seconds = default_ttl_seconds
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._memory: OrderedDict[str, tuple[float, str, int]] = OrderedDict()
        self._memory_size = 0

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = connect_database(self.path, timeout=5.0)
        connection.execute("PRAGMA cache_size=-1024")
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
        connection.execute(
            f"PRAGMA max_page_count={max(1, self.max_db_bytes // page_size)}"
        )
        return connection

    def _initialize(self) -> None:
        connection = connect_database(self.path, timeout=5.0)
        try:
            schema_version = connection.execute(
                "PRAGMA user_version"
            ).fetchone()[0]
            if schema_version > 3:
                raise RuntimeError(
                    f"Unsupported music cache schema version: {schema_version}"
                )
            connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS music_search_cache (
                    cache_key TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    query TEXT NOT NULL,
                    max_results INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    size_bytes INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_music_search_cache_expiry
                ON music_search_cache(expires_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_music_search_cache_created_at
                ON music_search_cache(created_at)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS music_track_metadata (
                    track_key TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    track_id TEXT,
                    title TEXT NOT NULL,
                    artist TEXT,
                    url TEXT,
                    duration INTEGER,
                    channel TEXT,
                    channel_id TEXT,
                    view_count INTEGER,
                    like_count INTEGER,
                    upload_date TEXT,
                    published_timestamp REAL,
                    live_status TEXT,
                    version_type TEXT,
                    originality_score REAL,
                    ranking_score REAL,
                    updated_at REAL NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_music_track_metadata_updated
                ON music_track_metadata(updated_at)
                """
            )
            if schema_version < 2:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS artist_popular_cache (
                        normalized_artist TEXT PRIMARY KEY,
                        artist TEXT NOT NULL,
                        tracks_json TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        expires_at REAL NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_artist_popular_cache_expiry
                    ON artist_popular_cache(expires_at)
                    """
                )
                connection.execute("PRAGMA user_version=2")
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_artist_popular_cache_created_at
                ON artist_popular_cache(created_at)
                """
            )
            if schema_version < 3:
                # Remove malformed legacy Genius metadata once during migration.
                connection.execute(
                    """
                    DELETE FROM music_track_metadata
                    WHERE title = 'Без названия' AND artist = ''
                    """
                )
                connection.execute("PRAGMA user_version=3")
            connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _key(provider: str, query: str, max_results: int) -> str:
        raw = f"{provider}\0{_normalize_query(query)}\0{int(max_results)}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _safe_track(track: dict[str, Any]) -> dict[str, Any]:
        safe: dict[str, Any] = {}
        for field in _TRACK_FIELDS:
            if field not in track:
                continue
            value = track[field]
            if value is None or isinstance(value, (str, int, float, bool)):
                safe[field] = value
            elif field == "raw_metadata" and isinstance(value, dict):
                safe[field] = {
                    str(key): item
                    for key, item in value.items()
                    if isinstance(item, (str, int, float, bool, type(None)))
                }
            else:
                safe[field] = str(value)[:500]
        return safe

    def _remember(self, key: str, payload: str, expires_at: float) -> None:
        size = len(payload.encode("utf-8"))
        if size > self.max_memory_bytes:
            return
        with self._lock:
            previous = self._memory.pop(key, None)
            if previous is not None:
                self._memory_size -= previous[2]
            self._memory[key] = (expires_at, payload, size)
            self._memory_size += size
            while self._memory_size > self.max_memory_bytes and self._memory:
                _old_key, (_expiry, _payload, old_size) = self._memory.popitem(last=False)
                self._memory_size -= old_size

    def get_search(
        self,
        provider: str,
        query: str,
        max_results: int,
    ) -> list[dict] | None:
        """Возвращает сохранённые результаты музыкального поиска."""
        key = self._key(provider, query, max_results)
        now = time.time()
        with self._lock:
            cached = self._memory.get(key)
            if cached is not None:
                expires_at, payload, size = cached
                if expires_at > now:
                    self._memory.move_to_end(key)
                    decoded = json.loads(payload)
                    return decoded if isinstance(decoded, list) and all(isinstance(item, dict) for item in decoded) else None
                self._memory.pop(key, None)
                self._memory_size -= size

        connection = None
        try:
            connection = self._connect()
            row = connection.execute(
                "SELECT payload, expires_at FROM music_search_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            payload, expires_at = row
            if expires_at <= now:
                return None
            decoded = json.loads(payload)
            if not isinstance(decoded, list) or not all(isinstance(item, dict) for item in decoded):
                logger.debug("Ignoring malformed music search cache payload.")
                return None
            self._remember(key, payload, expires_at)
            return decoded
        except (sqlite3.Error, ValueError, TypeError):
            logger.warning("Music disk cache read failed; performing a fresh search.", exc_info=True)
            return None
        finally:
            if connection is not None:
                connection.close()

    def set_search(
        self,
        provider: str,
        query: str,
        max_results: int,
        results: list[dict],
        *,
        ttl_seconds: int | None = None,
    ) -> None:
        """Сохраняет результаты музыкального поиска в кэше."""
        if not results:
            return
        safe_results = [
            self._safe_track(item)
            for item in results
            if isinstance(item, dict)
        ]
        if not safe_results:
            return

        payload = json.dumps(
            safe_results,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        now = time.time()
        expires_at = now + (
            self.default_ttl_seconds
            if ttl_seconds is None
            else max(1, ttl_seconds)
        )
        key = self._key(provider, query, max_results)
        self._remember(key, payload, expires_at)

        connection = None
        try:
            with self._write_lock:
                connection = self._connect()
                query_hash = hashlib.sha256(
                    _normalize_query(query).encode("utf-8")
                ).hexdigest()
                connection.execute(
                    """
                    INSERT OR REPLACE INTO music_search_cache (
                        cache_key, provider, query, max_results, payload,
                        created_at, expires_at, size_bytes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        provider,
                        query_hash,
                        int(max_results),
                        payload,
                        now,
                        expires_at,
                        len(payload.encode("utf-8")),
                    ),
                )
                self._upsert_tracks(connection, safe_results, now)
                connection.commit()
        except sqlite3.Error:
            logger.warning("Music disk cache write failed; RAM cache remains available.", exc_info=True)
        finally:
            if connection is not None:
                connection.close()

    def set_lyrics_record(
        self,
        track_id: str | int,
        record: dict[str, Any],
        *,
        ttl_seconds: int = 24 * 60 * 60,
    ) -> None:
        """Сохраняет текст песни от внешнего источника в существующую таблицу поискового кэша."""
        identity = str(track_id or "").strip()
        if not identity or not isinstance(record, dict):
            return
        payload = dict(record)
        payload["track_id"] = identity
        payload["source"] = str(payload.get("provider") or "LRCLIB")
        self.set_search(
            "lrclib_lyrics",
            identity,
            1,
            [payload],
            ttl_seconds=ttl_seconds,
        )

    def get_lyrics_record(self, track_id: str | int) -> dict[str, Any] | None:
        """Ищет сохранённый текст песни по ID трека во внешнем источнике."""
        identity = str(track_id or "").strip()
        if not identity:
            return None
        records = self.get_search("lrclib_lyrics", identity, 1)
        if not records:
            return None
        record = records[0]
        return record if isinstance(record, dict) else None

    def _upsert_tracks(
        self,
        connection: sqlite3.Connection,
        results: list[dict[str, Any]],
        now: float,
    ) -> None:
        for item in results:
            provider = str(item.get("source") or "unknown")
            if provider.upper() in {"LRCLIB", "GENIUS"}:
                continue
            track_id = str(item.get("track_id") or "")
            url = str(item.get("url") or "")
            if not url and not track_id:
                continue
            identity = track_id or url
            if not identity:
                continue
            track_key = hashlib.sha256(
                f"{provider}\0{identity}".encode("utf-8")
            ).hexdigest()
            connection.execute(
                """
                INSERT INTO music_track_metadata (
                    track_key, provider, track_id, title, artist, url, duration,
                    channel, channel_id, view_count, like_count, upload_date,
                    published_timestamp, live_status, version_type,
                    originality_score, ranking_score, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(track_key) DO UPDATE SET
                    title=excluded.title,
                    artist=COALESCE(NULLIF(excluded.artist, ''), music_track_metadata.artist),
                    url=excluded.url,
                    duration=COALESCE(excluded.duration, music_track_metadata.duration),
                    channel=COALESCE(excluded.channel, music_track_metadata.channel),
                    channel_id=COALESCE(excluded.channel_id, music_track_metadata.channel_id),
                    view_count=COALESCE(excluded.view_count, music_track_metadata.view_count),
                    like_count=COALESCE(excluded.like_count, music_track_metadata.like_count),
                    upload_date=COALESCE(excluded.upload_date, music_track_metadata.upload_date),
                    published_timestamp=COALESCE(excluded.published_timestamp, music_track_metadata.published_timestamp),
                    live_status=COALESCE(excluded.live_status, music_track_metadata.live_status),
                    version_type=excluded.version_type,
                    originality_score=excluded.originality_score,
                    ranking_score=excluded.ranking_score,
                    updated_at=excluded.updated_at
                """,
                (
                    track_key,
                    provider,
                    track_id or None,
                    str(item.get("title") or "Без названия")[:500],
                    (str(item.get("artist") or "").strip()[:300] or None),
                    url[:2000],
                    item.get("duration"),
                    item.get("channel"),
                    item.get("channel_id"),
                    item.get("view_count"),
                    item.get("like_count"),
                    item.get("upload_date"),
                    item.get("published_timestamp"),
                    item.get("live_status"),
                    item.get("version_type"),
                    item.get("originality_score"),
                    item.get("ranking_score"),
                    now,
                ),
            )

    def get_track_metadata(
        self,
        provider: str,
        *,
        track_id: str | None = None,
        url: str | None = None,
        max_age_seconds: int = 7 * 24 * 60 * 60,
    ) -> dict[str, Any] | None:
        """Возвращает сохранённые метаданные трека либо None, если записи нет."""
        identity = track_id or url
        if not identity:
            return None
        track_key = hashlib.sha256(
            f"{provider}\0{identity}".encode("utf-8")
        ).hexdigest()
        connection = None
        try:
            connection = self._connect()
            row = connection.execute(
                """
                SELECT title, artist, url, duration, channel, channel_id,
                       view_count, like_count, upload_date, published_timestamp,
                       live_status, version_type, originality_score, ranking_score,
                       updated_at
                FROM music_track_metadata
                WHERE track_key = ?
                """,
                (track_key,),
            ).fetchone()
            if row is None:
                return None
            if time.time() - row[-1] > max_age_seconds:
                return None
            fields = (
                "title", "artist", "url", "duration", "channel", "channel_id",
                "view_count", "like_count", "upload_date", "published_timestamp",
                "live_status", "version_type", "originality_score", "ranking_score",
            )
            return dict(zip(fields, row[:-1]))
        except sqlite3.Error:
            logger.debug("Music track metadata cache lookup failed.", exc_info=True)
            return None
        finally:
            if connection is not None:
                connection.close()

    def _prune(self, connection: sqlite3.Connection, now: float) -> None:
        connection.execute(
            "DELETE FROM music_search_cache WHERE expires_at <= ?",
            (now,),
        )
        connection.execute(
            "DELETE FROM music_track_metadata WHERE updated_at <= ?",
            (now - 7 * 24 * 60 * 60,),
        )
        connection.execute(
            "DELETE FROM artist_popular_cache WHERE expires_at <= ?",
            (now,),
        )
        track_count = connection.execute(
            "SELECT COUNT(*) FROM music_track_metadata"
        ).fetchone()[0]
        excess = max(0, track_count - self.max_track_records)
        if excess:
            connection.execute(
                """
                DELETE FROM music_track_metadata
                WHERE track_key IN (
                    SELECT track_key FROM music_track_metadata
                    ORDER BY updated_at ASC LIMIT ?
                )
                """,
                (excess,),
            )

        target_size = int(self.max_db_bytes * 0.9)

        def logical_size() -> int:
            search_bytes = connection.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) FROM music_search_cache"
            ).fetchone()[0]
            track_bytes = connection.execute(
                """
                SELECT COALESCE(SUM(
                    length(title) + length(COALESCE(artist, ''))
                    + length(COALESCE(url, '')) + length(COALESCE(channel, ''))
                    + length(COALESCE(channel_id, '')) + 256
                ), 0)
                FROM music_track_metadata
                """
            ).fetchone()[0]
            return int(search_bytes + track_bytes)

        while logical_size() > target_size:
            deleted = connection.execute(
                """
                DELETE FROM music_search_cache
                WHERE cache_key IN (
                    SELECT cache_key FROM music_search_cache
                    ORDER BY created_at ASC LIMIT 100
                )
                """
            ).rowcount
            if not deleted:
                deleted = connection.execute(
                    """
                    DELETE FROM music_track_metadata
                    WHERE track_key IN (
                        SELECT track_key FROM music_track_metadata
                        ORDER BY updated_at ASC LIMIT 100
                    )
                    """
                ).rowcount
            if not deleted:
                break

    def maintenance(self) -> bool:
        """Удаляет просроченные записи и ограничивает размер дискового кэша вне hot path."""
        connection = None
        try:
            with self._write_lock:
                connection = self._connect()
                self._prune(connection, time.time())
                connection.commit()
            logger.info("[MUSIC][CACHE][MAINTENANCE] completed")
            return True
        except sqlite3.Error:
            logger.error(
                "[MUSIC][CACHE][MAINTENANCE] failed; cache remains available",
                exc_info=True,
            )
            return False
        finally:
            if connection is not None:
                connection.close()

    def get_artist_popular(
        self,
        artist: str,
        *,
        ttl_seconds: int = 6 * 60 * 60,
    ) -> dict[str, Any] | None:
        """Возвращает сохранённые данные Top-10 исполнителя, пока действует TTL."""
        normalized = _normalize_query(artist)
        if not normalized:
            return None
        now = time.time()
        connection = None
        try:
            connection = self._connect()
            row = connection.execute(
                """
                SELECT artist, tracks_json, expires_at
                FROM artist_popular_cache
                WHERE normalized_artist = ?
                """,
                (normalized,),
            ).fetchone()
            if row is None:
                return None
            cached_artist, tracks_json, expires_at = row
            if expires_at <= now:
                return None
            tracks = json.loads(tracks_json)
            if not isinstance(tracks, list):
                return None
            normalized_tracks = []
            for track in tracks[:10]:
                if isinstance(track, dict) and track.get("duration_seconds") is None:
                    track = dict(track)
                    track.pop("duration_seconds", None)
                normalized_tracks.append(track)
            return {
                "artist": str(cached_artist),
                "tracks": normalized_tracks,
            }
        except (sqlite3.Error, ValueError, TypeError):
            logger.warning("Artist Top-10 cache read failed; performing a fresh lookup.", exc_info=True)
            return None
        finally:
            if connection is not None:
                connection.close()

    def set_artist_popular(
        self,
        query: str,
        artist: str,
        tracks: list[dict[str, Any]],
        *,
        ttl_seconds: int = 6 * 60 * 60,
        max_artists: int = 1000,
    ) -> None:
        """Сохраняет до десяти названий треков исполнителя с ограничением числа исполнителей."""
        normalized = _normalize_query(query)
        if not normalized or not artist.strip() or not tracks or ttl_seconds < 1 or max_artists < 1:
            return
        safe_tracks = []
        for item in tracks[:10]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()[:500]
            track_artist = str(item.get("artist") or artist).strip()[:300]
            duration = item.get("duration_seconds")
            if not isinstance(duration, int) or isinstance(duration, bool) or duration <= 0:
                duration = None
            if title:
                safe_track = {
                    "title": title,
                    "artist": track_artist,
                }
                if duration is not None:
                    safe_track["duration_seconds"] = duration
                safe_tracks.append(safe_track)
        if not safe_tracks:
            return

        now = time.time()
        connection = None
        try:
            with self._write_lock:
                connection = self._connect()
                connection.execute(
                    """
                    INSERT INTO artist_popular_cache (
                        normalized_artist, artist, tracks_json, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(normalized_artist) DO UPDATE SET
                        artist=excluded.artist,
                        tracks_json=excluded.tracks_json,
                        created_at=excluded.created_at,
                        expires_at=excluded.expires_at
                    """,
                    (
                        normalized,
                        str(artist).strip()[:300],
                        json.dumps(safe_tracks, ensure_ascii=False, separators=(",", ":")),
                        now,
                        now + ttl_seconds,
                    ),
                )
                connection.execute(
                    """
                    DELETE FROM artist_popular_cache
                    WHERE normalized_artist IN (
                        SELECT normalized_artist FROM artist_popular_cache
                        ORDER BY created_at DESC
                        LIMIT -1 OFFSET ?
                    )
                    """,
                    (max_artists,),
                )
                connection.commit()
        except sqlite3.Error:
            logger.warning("Artist Top-10 cache write failed; continuing without persisted cache.", exc_info=True)
        finally:
            if connection is not None:
                connection.close()

    def clear_artist_popular(self, query: str | None = None) -> None:
        """Очищает все записи Top-10 или запись одного нормализованного запроса исполнителя."""
        connection = None
        try:
            with self._write_lock:
                connection = self._connect()
                if query is None:
                    connection.execute("DELETE FROM artist_popular_cache")
                else:
                    connection.execute(
                        "DELETE FROM artist_popular_cache WHERE normalized_artist = ?",
                        (_normalize_query(query),),
                    )
                connection.commit()
        except sqlite3.Error:
            logger.warning("Artist Top-10 cache cleanup failed.", exc_info=True)
        finally:
            if connection is not None:
                connection.close()

    def delete_lyrics_record(self, track_id: str | int) -> None:
        """Delete one LRCLIB/Genius lyric record from RAM and SQLite search cache."""
        identity = str(track_id or "").strip()
        if not identity:
            return
        key = self._key("lrclib_lyrics", identity, 1)
        with self._lock:
            previous = self._memory.pop(key, None)
            if previous is not None:
                self._memory_size -= previous[2]
        connection = None
        try:
            with self._write_lock:
                connection = self._connect()
                connection.execute("DELETE FROM music_search_cache WHERE cache_key = ?", (key,))
                connection.commit()
        except sqlite3.Error:
            logger.warning("Lyrics cache invalidation failed.", exc_info=True)
        finally:
            if connection is not None:
                connection.close()

    def close(self) -> None:
        """Освобождает состояние кэша в памяти; соединения SQLite создаются на каждую операцию."""
        with self._lock:
            self._memory.clear()
            self._memory_size = 0
