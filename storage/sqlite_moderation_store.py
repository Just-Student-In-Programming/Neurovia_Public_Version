"""Хранит состояние модерации пользователей и сводную историю нарушений."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from time import monotonic
from pathlib import Path
from typing import Any

from core.timezone_config import BOT_TZ
from storage.sqlite_connection import connect_database

logger = logging.getLogger(__name__)


class SQLiteModerationStore:
    """Потокобезопасное SQLite-хранилище блокировок, временных мутов и эпизодов нарушений."""

    MUTE_SECONDS = 5 * 60
    SHORT_MUTE_SECONDS = 60
    EPISODE_WINDOW_SECONDS = 60
    ESCALATION_WINDOW_SECONDS = 24 * 60 * 60
    ADMIN_ALERT_COOLDOWN_SECONDS = 24 * 60 * 60
    USER_EVENT_RETENTION_DAYS = 90
    ATTEMPT_RETENTION_HOURS = 24
    RETENTION_PRUNE_WRITE_INTERVAL = 1_000
    RETENTION_PRUNE_INTERVAL_SECONDS = 24 * 60 * 60

    def __init__(self, database_path: str | Path, *, timeout: float = 5.0) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.database_path = Path(database_path)
        self.timeout = float(timeout)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._retention_lock = threading.Lock()
        self._writes_since_retention_prune = 0
        self._last_retention_prune = monotonic()
        self._initialize()

    @contextmanager
    def _connection(self):
        connection = connect_database(
            self.database_path,
            timeout=self.timeout,
            isolation_level="DEFERRED",
            row_factory=sqlite3.Row,
        )
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS moderation_users (
                    user_id INTEGER PRIMARY KEY CHECK (user_id > 0),
                    username TEXT,
                    first_name TEXT,
                    last_name TEXT,
                    last_activity_at TEXT,
                    first_seen_at TEXT,
                    is_blocked INTEGER NOT NULL DEFAULT 0 CHECK (is_blocked IN (0, 1)),
                    blocked_at TEXT,
                    blocked_by INTEGER,
                    mute_until TEXT,
                    escalation_reset_at TEXT,
                    last_admin_alert_at TEXT
                )
                """
            )
            user_columns = {row["name"] for row in connection.execute("PRAGMA table_info(moderation_users)")}
            for column in ("first_name", "last_name", "last_activity_at", "first_seen_at"):
                if column not in user_columns:
                    connection.execute(f"ALTER TABLE moderation_users ADD COLUMN {column} TEXT")
            connection.execute(
                "UPDATE moderation_users SET first_seen_at = COALESCE(first_seen_at, last_activity_at, ?)",
                (self._stamp(),),
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS moderation_user_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    event_key TEXT,
                    occurred_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_moderation_user_events_user_time "
                "ON moderation_user_events(user_id, occurred_at DESC)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_moderation_user_events_time "
                "ON moderation_user_events(occurred_at)"
            )
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_moderation_user_events_key "
                "ON moderation_user_events(user_id, event_key) WHERE event_key IS NOT NULL"
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO moderation_user_events(user_id, event_key, occurred_at)
                SELECT user_id, 'migration:' || user_id, last_activity_at
                FROM moderation_users
                WHERE last_activity_at IS NOT NULL
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_moderation_users_last_activity
                ON moderation_users(last_activity_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_moderation_users_username_lower
                ON moderation_users(LOWER(username))
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS moderation_daily_stats (
                    day TEXT PRIMARY KEY,
                    mutes INTEGER NOT NULL DEFAULT 0 CHECK (mutes >= 0),
                    blocks INTEGER NOT NULL DEFAULT 0 CHECK (blocks >= 0),
                    spam_rejections INTEGER NOT NULL DEFAULT 0
                        CHECK (spam_rejections >= 0)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS moderation_activity (
                    user_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    timestamps TEXT NOT NULL DEFAULT '[]',
                    PRIMARY KEY (user_id, action)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS moderation_admin_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    admin_id INTEGER,
                    action TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_moderation_admin_actions_user_created
                ON moderation_admin_actions(user_id, created_at DESC)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS moderation_episodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    started_at TEXT NOT NULL,
                    last_rejected_at TEXT NOT NULL,
                    rejected_count INTEGER NOT NULL CHECK (rejected_count >= 1),
                    recent_rejections TEXT NOT NULL DEFAULT '[]',
                    category_counts TEXT NOT NULL DEFAULT '{}',
                    category TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('active', 'muted'))
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_moderation_episodes_user_time
                ON moderation_episodes (user_id, started_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_moderation_episodes_active_latest
                ON moderation_episodes(user_id, id DESC)
                WHERE status = 'active'
                """
            )
            episode_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(moderation_episodes)")
            }
            if "recent_rejections" not in episode_columns:
                connection.execute(
                    "ALTER TABLE moderation_episodes "
                    "ADD COLUMN recent_rejections TEXT NOT NULL DEFAULT '[]'"
                )
            if "category_counts" not in episode_columns:
                connection.execute(
                    "ALTER TABLE moderation_episodes "
                    "ADD COLUMN category_counts TEXT NOT NULL DEFAULT '{}'"
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS moderation_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    attempt_key TEXT,
                    attempted_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_moderation_attempts_user_time
                ON moderation_attempts (user_id, attempted_at)
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_moderation_attempts_time "
                "ON moderation_attempts(attempted_at)"
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_moderation_attempts_user_key
                ON moderation_attempts (user_id, attempt_key)
                WHERE attempt_key IS NOT NULL
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS moderation_mutes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    muted_at TEXT NOT NULL,
                    mute_until TEXT NOT NULL,
                    trigger_rejections INTEGER NOT NULL,
                    rejected_during_mute INTEGER NOT NULL DEFAULT 0
                        CHECK (rejected_during_mute >= 0),
                    mute_seconds INTEGER NOT NULL DEFAULT 300
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_moderation_mutes_user_until
                ON moderation_mutes(user_id, mute_until, id DESC)
                """
            )
            mute_columns = {row["name"] for row in connection.execute("PRAGMA table_info(moderation_mutes)")}
            if "mute_seconds" not in mute_columns:
                connection.execute("ALTER TABLE moderation_mutes ADD COLUMN mute_seconds INTEGER NOT NULL DEFAULT 300")
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_moderation_mutes_user_time
                ON moderation_mutes (user_id, muted_at)
                """
            )

    @staticmethod
    def _validate_user_id(user_id: int) -> None:
        if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
            raise ValueError("user_id must be a positive Telegram user ID")

    @staticmethod
    def _now(now: datetime | None = None) -> datetime:
        value = now or datetime.now(timezone.utc)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @classmethod
    def _stamp(cls, now: datetime | None = None) -> str:
        return cls._now(now).isoformat(timespec="microseconds")

    @staticmethod
    def _record_daily_counter(
        connection: sqlite3.Connection,
        counter: str,
        timestamp: datetime,
    ) -> None:
        """Increment one allowlisted moderation event in its local calendar day."""
        if counter not in {"mutes", "blocks", "spam_rejections"}:
            raise ValueError("unsupported moderation daily counter")
        day = timestamp.astimezone(BOT_TZ).date().isoformat()
        connection.execute(
            f"""
            INSERT INTO moderation_daily_stats (day, {counter})
            VALUES (?, 1)
            ON CONFLICT(day) DO UPDATE SET {counter} = {counter} + 1
            """,
            (day,),
        )

    @classmethod
    def _ensure_user(
        cls,
        connection: sqlite3.Connection,
        user_id: int,
        username: str | None,
        now: datetime | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
        update_profile: bool = False,
    ) -> sqlite3.Row:
        safe_username = username.strip().lstrip("@")[:64] if isinstance(username, str) and username.strip() else None
        safe_first_name = first_name.strip()[:128] if isinstance(first_name, str) and first_name.strip() else None
        safe_last_name = last_name.strip()[:128] if isinstance(last_name, str) and last_name.strip() else None
        row = connection.execute(
            "SELECT * FROM moderation_users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            connection.execute(
                """
                INSERT OR IGNORE INTO moderation_users
                    (user_id, username, first_name, last_name, first_seen_at, escalation_reset_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, safe_username, safe_first_name, safe_last_name, cls._stamp(now), cls._stamp(now)),
            )
            row = connection.execute(
                "SELECT * FROM moderation_users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        elif update_profile and (
            row["username"] != safe_username
            or row["first_name"] != safe_first_name
            or row["last_name"] != safe_last_name
        ):
            connection.execute(
                """
                UPDATE moderation_users
                SET username = ?, first_name = ?, last_name = ?
                WHERE user_id = ?
                """,
                (safe_username, safe_first_name, safe_last_name, user_id),
            )
            row = connection.execute(
                "SELECT * FROM moderation_users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return row

    def register_user_if_new(
        self,
        user_id: int,
        *,
        username: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> bool:
        """Атомарно создаёт профиль модерации и сообщает, что пользователь появился впервые."""
        self._validate_user_id(user_id)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            exists = connection.execute(
                "SELECT 1 FROM moderation_users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            self._ensure_user(
                connection, user_id, username, first_name=first_name,
                last_name=last_name, update_profile=True,
            )
            return exists is None

    def prune_retention(self, *, now: datetime | None = None) -> dict[str, int]:
        """Удаляет только истёкшие operational events и попытки, сохраняя audit history."""
        current = self._now(now)
        events_cutoff = (
            current - timedelta(days=self.USER_EVENT_RETENTION_DAYS)
        ).isoformat(timespec="microseconds")
        attempts_cutoff = (
            current - timedelta(hours=self.ATTEMPT_RETENTION_HOURS)
        ).isoformat(timespec="microseconds")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            events = connection.execute(
                "DELETE FROM moderation_user_events WHERE occurred_at < ?",
                (events_cutoff,),
            ).rowcount
            attempts = connection.execute(
                "DELETE FROM moderation_attempts WHERE attempted_at < ?",
                (attempts_cutoff,),
            ).rowcount
            daily_cutoff = (
                current.astimezone(BOT_TZ).date()
                - timedelta(days=90 - 1)
            ).isoformat()
            report_queue_exists = connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'runtime_daily_reports'
                """
            ).fetchone()
            if report_queue_exists:
                daily_stats = connection.execute(
                    """
                    DELETE FROM moderation_daily_stats
                    WHERE day < ?
                      AND day NOT IN (
                          SELECT report_day FROM runtime_daily_reports
                          WHERE status IN ('pending', 'sending')
                      )
                    """,
                    (daily_cutoff,),
                ).rowcount
            else:
                daily_stats = connection.execute(
                    "DELETE FROM moderation_daily_stats WHERE day < ?",
                    (daily_cutoff,),
                ).rowcount
        return {
            "user_events": max(0, events),
            "attempts": max(0, attempts),
            "daily_stats": max(0, daily_stats),
        }

    def _maybe_prune_retention(self, *, now: datetime | None = None) -> None:
        """Периодически очищает operational tables независимо от активности конкретного user_id."""
        current_monotonic = monotonic()
        with self._retention_lock:
            self._writes_since_retention_prune += 1
            due = (
                self._writes_since_retention_prune
                >= self.RETENTION_PRUNE_WRITE_INTERVAL
                or current_monotonic - self._last_retention_prune
                >= self.RETENTION_PRUNE_INTERVAL_SECONDS
            )
            if not due:
                return
            self._writes_since_retention_prune = 0
            self._last_retention_prune = current_monotonic
        try:
            deleted = self.prune_retention(now=now)
            if any(deleted.values()):
                logger.info(
                    "[MODERATION][RETENTION] user_events=%s attempts=%s daily_stats=%s",
                    deleted["user_events"],
                    deleted["attempts"],
                    deleted["daily_stats"],
                )
        except (OSError, sqlite3.Error):
            with self._retention_lock:
                # Back off after a busy/failed cleanup instead of retrying on
                # every incoming update and adding pressure to the same database.
                self._writes_since_retention_prune = 0
                self._last_retention_prune = current_monotonic
            logger.exception("[MODERATION][RETENTION] pruning failed")

    def record_user_event(
        self, user_id: int, *, event_key: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Сохраняет одно уникальное обращение пользователя для месячной статистики."""
        self._validate_user_id(user_id)
        stamp = self._stamp(now)
        self._maybe_prune_retention(now=now)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._ensure_user(connection, user_id, None, now)
            if event_key is None:
                cursor = connection.execute(
                    "INSERT INTO moderation_user_events(user_id, occurred_at) VALUES (?, ?)",
                    (user_id, stamp),
                )
            else:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO moderation_user_events(user_id, event_key, occurred_at) "
                    "VALUES (?, ?, ?)",
                    (user_id, str(event_key)[:160], stamp),
                )
            if cursor.rowcount > 0:
                connection.execute(
                    "UPDATE moderation_users SET last_activity_at = ? WHERE user_id = ?",
                    (stamp, user_id),
                )
            return cursor.rowcount > 0

    def is_user_blocked(self, user_id: int) -> bool:
        """Проверяет постоянную блокировку без регистрации активности пользователя."""
        self._validate_user_id(user_id)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT is_blocked FROM moderation_users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return bool(row["is_blocked"]) if row is not None else False

    def check_access(
        self,
        user_id: int,
        *,
        username: str | None = None,
        now: datetime | None = None,
        count_muted_attempt: bool = True,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> dict[str, Any]:
        """Проверяет постоянную блокировку и мут; при необходимости учитывает попытки во время мута."""
        self._validate_user_id(user_id)
        current = self._now(now)
        timestamp = current.isoformat(timespec="microseconds")
        with self._connection() as connection:
            # check_access may update the profile, clear an expired mute, or
            # increment rejected attempts. Acquire the write reservation before
            # reading so concurrent readers cannot race while upgrading to write.
            connection.execute("BEGIN IMMEDIATE")
            row = self._ensure_user(connection, user_id, username, current, first_name, last_name, update_profile=True)
            if row["is_blocked"]:
                return {"status": "blocked"}
            mute_until = row["mute_until"]
            if mute_until and mute_until > timestamp:
                if count_muted_attempt:
                    connection.execute(
                        """
                        UPDATE moderation_mutes
                        SET rejected_during_mute = rejected_during_mute + 1
                        WHERE id = (
                            SELECT id FROM moderation_mutes
                            WHERE user_id = ? AND mute_until = ?
                            ORDER BY id DESC LIMIT 1
                        )
                        """,
                        (user_id, mute_until),
                    )
                return {"status": "muted", "mute_until": mute_until}
            if mute_until:
                connection.execute(
                    "UPDATE moderation_users SET mute_until = NULL WHERE user_id = ?",
                    (user_id,),
                )
            return {"status": "allowed"}

    def record_incoming_attempt(
        self,
        user_id: int,
        *,
        attempt_key: str | None = None,
        username: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
        activity_action: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Сохраняет входящий апдейт и применяет общие пороги: предупреждения и ограничение после одиннадцатого апдейта."""
        self._validate_user_id(user_id)
        current = self._now(now)
        self._maybe_prune_retention(now=current)
        stamp = current.isoformat(timespec="microseconds")
        cutoff = (current - timedelta(seconds=self.EPISODE_WINDOW_SECONDS)).isoformat(timespec="microseconds")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            user = self._ensure_user(
                connection, user_id, username, current, first_name, last_name,
                update_profile=True,
            )
            if user["is_blocked"]:
                return {"status": "blocked", "count_60s": 0}
            if attempt_key is not None:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO moderation_attempts (user_id, attempt_key, attempted_at) VALUES (?, ?, ?)",
                    (user_id, str(attempt_key)[:160], stamp),
                )
                if cursor.rowcount == 0:
                    count = int(connection.execute(
                        "SELECT COUNT(*) FROM moderation_attempts WHERE user_id = ? AND attempted_at > ?",
                        (user_id, cutoff),
                    ).fetchone()[0])
                    return {"status": "duplicate", "count_60s": count}
            else:
                connection.execute(
                    "INSERT INTO moderation_attempts (user_id, attempted_at) VALUES (?, ?)",
                    (user_id, stamp),
                )
            if attempt_key is None:
                connection.execute(
                    "INSERT INTO moderation_user_events(user_id, occurred_at) VALUES (?, ?)",
                    (user_id, stamp),
                )
            else:
                connection.execute(
                    "INSERT OR IGNORE INTO moderation_user_events(user_id, event_key, occurred_at) "
                    "VALUES (?, ?, ?)",
                    (user_id, str(attempt_key)[:160], stamp),
                )
            connection.execute(
                "UPDATE moderation_users SET last_activity_at = ? WHERE user_id = ?",
                (stamp, user_id),
            )
            if activity_action:
                activity_row = connection.execute(
                    "SELECT timestamps FROM moderation_activity WHERE user_id = ? AND action = ?",
                    (user_id, activity_action),
                ).fetchone()
                try:
                    activity_stamps = json.loads(activity_row["timestamps"]) if activity_row else []
                except (TypeError, ValueError):
                    activity_stamps = []
                activity_stamps = [
                    value for value in activity_stamps
                    if isinstance(value, str) and value >= (current - timedelta(hours=24)).isoformat(timespec="microseconds")
                ]
                activity_stamps.append(stamp)
                connection.execute(
                    """INSERT INTO moderation_activity(user_id, action, timestamps)
                       VALUES (?, ?, ?)
                       ON CONFLICT(user_id, action) DO UPDATE SET timestamps=excluded.timestamps""",
                    (user_id, activity_action, json.dumps(activity_stamps)),
                )
            connection.execute(
                "DELETE FROM moderation_attempts WHERE user_id = ? AND attempted_at <= ?",
                (user_id, cutoff),
            )
            count = int(connection.execute(
                "SELECT COUNT(*) FROM moderation_attempts WHERE user_id = ? AND attempted_at > ?",
                (user_id, cutoff),
            ).fetchone()[0])
            oldest_attempt = connection.execute(
                "SELECT MIN(attempted_at) FROM moderation_attempts "
                "WHERE user_id = ? AND attempted_at > ?",
                (user_id, cutoff),
            ).fetchone()[0]
            retry_after = max(
                0.0,
                self.EPISODE_WINDOW_SECONDS
                - (current - datetime.fromisoformat(oldest_attempt)).total_seconds(),
            ) if oldest_attempt else 0.0
            mute_until = user["mute_until"]
            active_mute = None
            if mute_until and mute_until > stamp:
                active_mute = connection.execute(
                    """
                    SELECT id, mute_seconds FROM moderation_mutes
                    WHERE user_id = ? AND mute_until = ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (user_id, mute_until),
                ).fetchone()
                if active_mute is not None:
                    connection.execute(
                        """
                        UPDATE moderation_mutes
                        SET rejected_during_mute = rejected_during_mute + 1
                        WHERE id = ?
                        """,
                        (active_mute["id"],),
                    )
                # A five-minute mute is final for its whole duration. Keep
                # recording attempts, but do not warn or replace it with a
                # shorter mute when the rolling counter reaches another tier.
                # If the active mute has no history row, fail closed.
                if active_mute is None or int(active_mute["mute_seconds"]) >= self.MUTE_SECONDS:
                    return {
                        "status": "muted",
                        "count_60s": count,
                        "mute_until": mute_until,
                        "mute_seconds": (
                            int(active_mute["mute_seconds"])
                            if active_mute is not None else None
                        ),
                        "retry_after": retry_after,
                    }
            # The tenth update starts a short mute. Any further update while
            # that mute is active escalates immediately to the five-minute tier.
            if active_mute is not None and int(active_mute["mute_seconds"]) == self.SHORT_MUTE_SECONDS:
                mute_seconds = self.MUTE_SECONDS
            elif count == 10:
                mute_seconds = self.SHORT_MUTE_SECONDS
            elif count == 11:
                mute_seconds = self.MUTE_SECONDS
            else:
                mute_seconds = None
            if mute_seconds is not None:
                until = (current + timedelta(seconds=mute_seconds)).isoformat(timespec="microseconds")
                connection.execute(
                    "INSERT INTO moderation_mutes (user_id, username, muted_at, mute_until, trigger_rejections, mute_seconds) VALUES (?, ?, ?, ?, ?, ?)",
                    (user_id, user["username"], stamp, until, count, mute_seconds),
                )
                self._record_daily_counter(connection, "mutes", current)
                connection.execute(
                    "UPDATE moderation_users SET mute_until = ? WHERE user_id = ?",
                    (until, user_id),
                )
                reset_at = user["escalation_reset_at"] or "1970-01-01T00:00:00+00:00"
                count_since = max(
                    reset_at,
                    (current - timedelta(seconds=self.ESCALATION_WINDOW_SECONDS)).isoformat(timespec="microseconds"),
                )
                long_mute_count = int(connection.execute(
                    "SELECT COUNT(*) FROM moderation_mutes WHERE user_id = ? AND muted_at >= ? AND mute_seconds = 300",
                    (user_id, count_since),
                ).fetchone()[0])
                alert_cutoff = (current - timedelta(seconds=self.ADMIN_ALERT_COOLDOWN_SECONDS)).isoformat(timespec="microseconds")
                notify_admins = (
                    mute_seconds == self.MUTE_SECONDS
                    and long_mute_count >= 10
                    and (not user["last_admin_alert_at"] or user["last_admin_alert_at"] <= alert_cutoff)
                )
                if notify_admins:
                    connection.execute(
                        "UPDATE moderation_users SET last_admin_alert_at = ? WHERE user_id = ?",
                        (stamp, user_id),
                    )
                return {
                    "status": "short_muted" if mute_seconds == self.SHORT_MUTE_SECONDS else "long_muted",
                    "count_60s": count, "mute_until": until, "mute_seconds": mute_seconds,
                    "mute_count_24h": long_mute_count, "notify_admins": bool(notify_admins),
                    "username": user["username"], "first_name": user["first_name"],
                    "last_name": user["last_name"], "category": "overall",
                    "limit": 9,
                    "escalated": bool(active_mute is not None and int(active_mute["mute_seconds"]) == self.SHORT_MUTE_SECONDS),
                    "retry_after": retry_after,
                }
            status = "warn_8" if count == 8 else (
                "muted" if mute_until and mute_until > stamp else "allowed"
            )
            return {
                "status": status,
                "count_60s": count,
                "mute_until": mute_until,
                "retry_after": retry_after,
            }

    def record_rejection(
        self,
        user_id: int,
        *,
        category: str,
        reason: str,
        username: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Записывает отклонённый запрос для диагностики без применения санкций."""
        self._validate_user_id(user_id)
        if not isinstance(category, str) or not category.strip():
            raise ValueError("category must be non-empty")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be non-empty")

        current = self._now(now)
        timestamp = current.isoformat(timespec="microseconds")
        episode_cutoff = (
            current - timedelta(seconds=self.EPISODE_WINDOW_SECONDS)
        ).isoformat(timespec="microseconds")

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            user = self._ensure_user(connection, user_id, username, current)
            if user["is_blocked"]:
                return {"status": "blocked"}
            if user["mute_until"] and user["mute_until"] > timestamp:
                return {"status": "muted", "mute_until": user["mute_until"]}

            latest = connection.execute(
                """
                SELECT * FROM moderation_episodes
                WHERE user_id = ? AND status = 'active'
                ORDER BY id DESC LIMIT 1
                """,
                (user_id,),
            ).fetchone()

            if latest is None or latest["last_rejected_at"] <= episode_cutoff:
                recent_rejections = [timestamp]
                category_counts = {category: 1}
                rejected_count = 1
                connection.execute(
                    """
                    INSERT INTO moderation_episodes
                        (user_id, username, started_at, last_rejected_at,
                         rejected_count, recent_rejections, category_counts,
                         category, reason, status)
                    VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, 'active')
                    """,
                    (
                        user_id,
                        user["username"],
                        timestamp,
                        timestamp,
                        json.dumps(recent_rejections),
                        json.dumps(category_counts, ensure_ascii=False),
                        category,
                        reason,
                    ),
                )
                warning = True
            else:
                try:
                    recent_rejections = json.loads(latest["recent_rejections"] or "[]")
                except (TypeError, ValueError):
                    recent_rejections = []
                recent_rejections = [
                    item for item in recent_rejections
                    if isinstance(item, str) and item > episode_cutoff
                ]
                recent_rejections.append(timestamp)
                try:
                    category_counts = json.loads(latest["category_counts"] or "{}")
                except (TypeError, ValueError):
                    category_counts = {}
                if not isinstance(category_counts, dict):
                    category_counts = {}
                category_counts = {
                    key: value for key, value in category_counts.items()
                    if isinstance(key, str) and isinstance(value, int) and value >= 0
                }
                category_counts[category] = category_counts.get(category, 0) + 1
                rejected_count = int(latest["rejected_count"]) + 1
                connection.execute(
                    """
                    UPDATE moderation_episodes
                    SET last_rejected_at = ?, rejected_count = ?,
                        recent_rejections = ?, category_counts = ?,
                        category = ?, reason = ?, username = COALESCE(?, username)
                    WHERE id = ?
                    """,
                    (
                        timestamp,
                        rejected_count,
                        json.dumps(recent_rejections),
                        json.dumps(category_counts, ensure_ascii=False),
                        category,
                        reason,
                        user["username"],
                        latest["id"],
                    ),
                )
                warning = False

            self._record_daily_counter(
                connection,
                "spam_rejections",
                current,
            )
            return {
                "status": "warning" if warning else "aggregated",
                "warning": warning,
                "escalation_warning": rejected_count == 2,
                "rejected_count": rejected_count,
                "recent_rejection_count": len(recent_rejections),
                "category_counts": category_counts,
            }

    def record_activity(
        self,
        user_id: int,
        *,
        action: str,
        limit: int,
        username: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
        warning_at: int | None = None,
        enforce_mute: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Учитывает скользящий бюджет действий и категорий пользователя и при необходимости применяет уровень мута."""
        self._validate_user_id(user_id)
        if not action or not isinstance(action, str):
            raise ValueError("action must be non-empty")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be positive")
        if warning_at is not None and (
            not isinstance(warning_at, int)
            or isinstance(warning_at, bool)
            or not 1 <= warning_at <= limit
        ):
            raise ValueError("warning_at must be between 1 and limit")
        current = self._now(now)
        stamp = current.isoformat(timespec="microseconds")
        cutoff_24h = (current - timedelta(hours=24)).isoformat(timespec="microseconds")
        cutoff_60s = (current - timedelta(seconds=60)).isoformat(timespec="microseconds")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            user = self._ensure_user(
                connection,
                user_id,
                username,
                current,
                first_name,
                last_name,
                update_profile=any(value is not None for value in (username, first_name, last_name)),
            )
            row = connection.execute(
                "SELECT timestamps FROM moderation_activity WHERE user_id = ? AND action = ?",
                (user_id, action),
            ).fetchone()
            try:
                stamps = json.loads(row["timestamps"]) if row else []
            except (TypeError, ValueError):
                stamps = []
            stamps = [value for value in stamps if isinstance(value, str) and value >= cutoff_24h]
            recent_stamps = [value for value in stamps if value > cutoff_60s]
            count_60s = len(recent_stamps) + 1
            oldest_stamp = min(recent_stamps) if recent_stamps else stamp
            retry_after = max(
                0.0,
                60.0 - (current - datetime.fromisoformat(oldest_stamp)).total_seconds(),
            )
            stamps.append(stamp)
            connection.execute(
                """INSERT INTO moderation_activity(user_id, action, timestamps)
                   VALUES (?, ?, ?)
                   ON CONFLICT(user_id, action) DO UPDATE SET timestamps=excluded.timestamps""",
                (user_id, action, json.dumps(stamps)),
            )
            connection.execute(
                "UPDATE moderation_users SET last_activity_at = ? WHERE user_id = ?",
                (stamp, user_id),
            )

            active_mute = None
            if enforce_mute and user["mute_until"] and user["mute_until"] > stamp:
                active_mute = connection.execute(
                    """SELECT id, mute_seconds FROM moderation_mutes
                       WHERE user_id = ? AND mute_until = ?
                       ORDER BY id DESC LIMIT 1""",
                    (user_id, user["mute_until"]),
                ).fetchone()
                if active_mute is not None:
                    connection.execute(
                        "UPDATE moderation_mutes SET rejected_during_mute = rejected_during_mute + 1 WHERE id = ?",
                        (active_mute["id"],),
                    )
                if active_mute is None or int(active_mute["mute_seconds"]) >= self.MUTE_SECONDS:
                    return {
                        "allowed": False, "status": "muted", "count_60s": count_60s,
                        "mute_until": user["mute_until"],
                        "mute_seconds": int(active_mute["mute_seconds"]) if active_mute else None,
                        "limit": limit, "action": action,
                        "retry_after": retry_after,
                    }
                mute_seconds = self.MUTE_SECONDS
                until = (current + timedelta(seconds=mute_seconds)).isoformat(timespec="microseconds")
                connection.execute(
                    """INSERT INTO moderation_mutes
                       (user_id, username, muted_at, mute_until, trigger_rejections, mute_seconds)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (user_id, user["username"], stamp, until, count_60s, mute_seconds),
                )
                self._record_daily_counter(connection, "mutes", current)
                connection.execute(
                    "UPDATE moderation_users SET mute_until = ? WHERE user_id = ?",
                    (until, user_id),
                )
                return {
                    "allowed": False, "status": "long_muted", "count_60s": count_60s,
                    "mute_until": until, "mute_seconds": mute_seconds,
                    "limit": limit, "action": action, "escalated": True,
                    "retry_after": retry_after,
                }

            if enforce_mute and count_60s > limit:
                mute_seconds = self.SHORT_MUTE_SECONDS
                until = (current + timedelta(seconds=mute_seconds)).isoformat(timespec="microseconds")
                connection.execute(
                    """INSERT INTO moderation_mutes
                       (user_id, username, muted_at, mute_until, trigger_rejections, mute_seconds)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (user_id, user["username"], stamp, until, count_60s, mute_seconds),
                )
                self._record_daily_counter(connection, "mutes", current)
                connection.execute(
                    "UPDATE moderation_users SET mute_until = ? WHERE user_id = ?",
                    (until, user_id),
                )
                return {
                    "allowed": False, "status": "short_muted", "count_60s": count_60s,
                    "mute_until": until, "mute_seconds": mute_seconds,
                    "limit": limit, "action": action,
                    "retry_after": retry_after,
                }

            threshold = warning_at if warning_at is not None else (limit + 1) // 2
            return {
                "allowed": count_60s <= limit,
                "status": "warning" if count_60s == threshold else "allowed",
                "count_60s": count_60s,
                "count_24h": len(stamps),
                "warning": count_60s == threshold,
                "retry_after": retry_after,
                "limit": limit,
                "action": action,
                "timestamp": stamp,
            }

    def reclassify_activity(
        self,
        user_id: int,
        *,
        source_action: str,
        action: str,
        timestamp: str,
        limit: int,
        warning_at: int | None = None,
        enforce_mute: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Атомарно переносит конкретную запись активности между категориями."""
        self._validate_user_id(user_id)
        if not source_action or not isinstance(source_action, str):
            raise ValueError("source_action must be non-empty")
        if not action or not isinstance(action, str):
            raise ValueError("action must be non-empty")
        if not isinstance(timestamp, str) or not timestamp:
            raise ValueError("timestamp must be non-empty")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be positive")
        if warning_at is not None and (
            not isinstance(warning_at, int)
            or isinstance(warning_at, bool)
            or not 1 <= warning_at <= limit
        ):
            raise ValueError("warning_at must be between 1 and limit")
        if source_action == action:
            return {
                "allowed": True,
                "status": "allowed",
                "count_60s": 0,
                "warning": False,
                "action": action,
                "timestamp": timestamp,
                "retry_after": max(
                    0.0,
                    60.0 - (self._now(now) - datetime.fromisoformat(timestamp)).total_seconds(),
                ),
            }

        current = self._now(now)
        stamp = current.isoformat(timespec="microseconds")
        cutoff_24h = (current - timedelta(hours=24)).isoformat(timespec="microseconds")
        cutoff_60s = (current - timedelta(seconds=60)).isoformat(timespec="microseconds")

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            user = self._ensure_user(connection, user_id, None, current)

            def read_stamps(category: str) -> list[str]:
                row = connection.execute(
                    "SELECT timestamps FROM moderation_activity WHERE user_id = ? AND action = ?",
                    (user_id, category),
                ).fetchone()
                try:
                    values = json.loads(row["timestamps"]) if row else []
                except (TypeError, ValueError):
                    values = []
                return [
                    value for value in values
                    if isinstance(value, str) and value >= cutoff_24h
                ]

            source_stamps = read_stamps(source_action)
            try:
                source_stamps.remove(timestamp)
            except ValueError as exc:
                raise ValueError("Source moderation activity entry was not found") from exc

            target_stamps = read_stamps(action)
            target_stamps.append(timestamp)
            target_stamps.sort()
            connection.execute(
                """INSERT INTO moderation_activity(user_id, action, timestamps)
                   VALUES (?, ?, ?)
                   ON CONFLICT(user_id, action) DO UPDATE SET timestamps=excluded.timestamps""",
                (user_id, source_action, json.dumps(source_stamps)),
            )
            connection.execute(
                """INSERT INTO moderation_activity(user_id, action, timestamps)
                   VALUES (?, ?, ?)
                   ON CONFLICT(user_id, action) DO UPDATE SET timestamps=excluded.timestamps""",
                (user_id, action, json.dumps(target_stamps)),
            )
            connection.execute(
                "UPDATE moderation_users SET last_activity_at = ? WHERE user_id = ?",
                (stamp, user_id),
            )

            recent_stamps = [value for value in target_stamps if value > cutoff_60s]
            count_60s = len(recent_stamps)
            oldest_stamp = min(recent_stamps) if recent_stamps else timestamp
            retry_after = max(
                0.0,
                60.0 - (current - datetime.fromisoformat(oldest_stamp)).total_seconds(),
            )
            active_mute = None
            if enforce_mute and user["mute_until"] and user["mute_until"] > stamp:
                active_mute = connection.execute(
                    """SELECT id, mute_seconds FROM moderation_mutes
                       WHERE user_id = ? AND mute_until = ?
                       ORDER BY id DESC LIMIT 1""",
                    (user_id, user["mute_until"]),
                ).fetchone()
                if active_mute is not None:
                    connection.execute(
                        "UPDATE moderation_mutes SET rejected_during_mute = rejected_during_mute + 1 WHERE id = ?",
                        (active_mute["id"],),
                    )
                if active_mute is None or int(active_mute["mute_seconds"]) >= self.MUTE_SECONDS:
                    return {
                        "allowed": False, "status": "muted", "count_60s": count_60s,
                        "mute_until": user["mute_until"],
                        "mute_seconds": int(active_mute["mute_seconds"]) if active_mute else None,
                        "limit": limit, "action": action, "timestamp": timestamp,
                        "retry_after": retry_after,
                    }
                mute_seconds = self.MUTE_SECONDS
                until = (current + timedelta(seconds=mute_seconds)).isoformat(timespec="microseconds")
                connection.execute(
                    """INSERT INTO moderation_mutes
                       (user_id, username, muted_at, mute_until, trigger_rejections, mute_seconds)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (user_id, user["username"], stamp, until, count_60s, mute_seconds),
                )
                self._record_daily_counter(connection, "mutes", current)
                connection.execute(
                    "UPDATE moderation_users SET mute_until = ? WHERE user_id = ?",
                    (until, user_id),
                )
                return {
                    "allowed": False, "status": "long_muted", "count_60s": count_60s,
                    "mute_until": until, "mute_seconds": mute_seconds,
                    "limit": limit, "action": action, "escalated": True,
                    "timestamp": timestamp,
                    "retry_after": retry_after,
                }

            if enforce_mute and count_60s > limit:
                mute_seconds = self.SHORT_MUTE_SECONDS
                until = (current + timedelta(seconds=mute_seconds)).isoformat(timespec="microseconds")
                connection.execute(
                    """INSERT INTO moderation_mutes
                       (user_id, username, muted_at, mute_until, trigger_rejections, mute_seconds)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (user_id, user["username"], stamp, until, count_60s, mute_seconds),
                )
                self._record_daily_counter(connection, "mutes", current)
                connection.execute(
                    "UPDATE moderation_users SET mute_until = ? WHERE user_id = ?",
                    (until, user_id),
                )
                return {
                    "allowed": False, "status": "short_muted", "count_60s": count_60s,
                    "mute_until": until, "mute_seconds": mute_seconds,
                    "limit": limit, "action": action, "timestamp": timestamp,
                    "retry_after": retry_after,
                }

            threshold = warning_at if warning_at is not None else (limit + 1) // 2
            return {
                "allowed": count_60s <= limit,
                "status": "warning" if count_60s == threshold else "allowed",
                "count_60s": count_60s,
                "count_24h": len(target_stamps),
                "warning": count_60s == threshold,
                "retry_after": retry_after,
                "limit": limit,
                "action": action,
                "timestamp": timestamp,
            }

    def unmute_user(self, user_id: int, *, admin_id: int | None = None,
                    now: datetime | None = None) -> bool:
        """Снимает временное ограничение с пользователя."""
        self._validate_user_id(user_id)
        stamp = self._stamp(now)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._ensure_user(connection, user_id, None, self._now(now))
            row = connection.execute("SELECT mute_until FROM moderation_users WHERE user_id=?", (user_id,)).fetchone()
            active = bool(row and row["mute_until"] and row["mute_until"] > stamp)
            if active:
                connection.execute("UPDATE moderation_users SET mute_until=NULL WHERE user_id=?", (user_id,))
            connection.execute(
                "INSERT INTO moderation_admin_actions(user_id,admin_id,action,created_at) VALUES(?,?,?,?)",
                (user_id, admin_id, "unmute" if active else "unmute_noop", stamp),
            )
            return active

    def set_blocked(self, user_id: int, blocked: bool, *, admin_id: int | None = None, now: datetime | None = None) -> None:
        """Устанавливает или снимает постоянную блокировку пользователя."""
        self._validate_user_id(user_id)
        if not isinstance(blocked, bool):
            raise TypeError("blocked must be bool")
        timestamp = self._stamp(now)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._ensure_user(connection, user_id, None, self._now(now))
            previous = connection.execute(
                "SELECT is_blocked FROM moderation_users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            was_blocked = bool(previous and previous["is_blocked"])
            connection.execute(
                """
                UPDATE moderation_users
                SET is_blocked = ?, blocked_at = ?, blocked_by = ?
                WHERE user_id = ?
                """,
                (int(blocked), timestamp if blocked else None, admin_id if blocked else None, user_id),
            )
            if blocked and not was_blocked:
                self._record_daily_counter(
                    connection,
                    "blocks",
                    self._now(now),
                )
            connection.execute(
                "INSERT INTO moderation_admin_actions(user_id,admin_id,action,created_at) VALUES(?,?,?,?)",
                (user_id, admin_id, "block" if blocked else "unblock", timestamp),
            )

    def reset_escalation_counter(self, user_id: int, *, admin_id: int | None = None, now: datetime | None = None) -> None:
        """Сбрасывает счётчик последовательных нарушений пользователя."""
        self._validate_user_id(user_id)
        timestamp = self._stamp(now)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._ensure_user(connection, user_id, None)
            connection.execute(
                """
                UPDATE moderation_users
                SET escalation_reset_at = ?, last_admin_alert_at = NULL
                WHERE user_id = ?
                """,
                (timestamp, user_id),
            )
            connection.execute(
                "DELETE FROM moderation_attempts WHERE user_id = ?",
                (user_id,),
            )
            connection.execute(
                "INSERT INTO moderation_admin_actions(user_id,admin_id,action,created_at) VALUES(?,?,?,?)",
                (user_id, admin_id, "reset_escalation", timestamp),
            )


    def list_recent_users(self, *, limit: int = 20, offset: int = 0, now: datetime | None = None) -> list[dict[str, Any]]:
        """Возвращает недавно активных пользователей, сначала показывая случаи с нарушениями модерации."""
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("offset must be non-negative")
        cutoff = (self._now(now) - timedelta(hours=24)).isoformat(timespec="microseconds")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT u.user_id, u.username, u.first_name, u.last_name,
                       u.is_blocked, u.mute_until,
                       COALESCE((SELECT SUM(e.rejected_count) FROM moderation_episodes e
                                 WHERE e.user_id=u.user_id AND e.started_at>=?), 0)
                       + COALESCE((SELECT SUM(m.rejected_during_mute) FROM moderation_mutes m
                                   WHERE m.user_id=u.user_id AND m.muted_at>=?), 0) AS rejected_24h,
                       (SELECT COUNT(*) FROM moderation_mutes m
                        WHERE m.user_id=u.user_id AND m.muted_at>=? AND m.mute_seconds=300) AS mutes_24h,
                       (SELECT COALESCE(SUM(m.rejected_during_mute), 0) FROM moderation_mutes m
                        WHERE m.user_id=u.user_id AND m.muted_at>=?) AS muted_attempts_24h
                FROM moderation_users u
                WHERE u.last_activity_at >= ?
                ORDER BY rejected_24h DESC, mutes_24h DESC, u.user_id DESC
                """,
                (cutoff, cutoff, cutoff, cutoff, cutoff),
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                activity_rows = connection.execute(
                    "SELECT action, timestamps FROM moderation_activity WHERE user_id=?",
                    (item["user_id"],),
                ).fetchall()
                activity = {}
                for activity_row in activity_rows:
                    try:
                        stamps = json.loads(activity_row["timestamps"] or "[]")
                    except (TypeError, ValueError):
                        stamps = []
                    activity[activity_row["action"]] = sum(
                        1 for value in stamps if isinstance(value, str) and value >= cutoff
                    )
                item["activity_24h"] = activity
                item["muted_attempts_24h"] = int(item.get("muted_attempts_24h") or 0)
                item["incoming_messages_24h"] = sum(
                    value for key, value in activity.items() if key.startswith("message:")
                )
                result.append(item)
            result.sort(
                key=lambda item: (
                    item["rejected_24h"], item["mutes_24h"],
                    item["incoming_messages_24h"],
                ),
                reverse=True,
            )
            return result[offset:offset + limit]

    def count_recent_users(self, *, now: datetime | None = None) -> int:
        """Возвращает количество пользователей, активных за недавний период."""
        cutoff = (self._now(now) - timedelta(hours=24)).isoformat(timespec="microseconds")
        with self._connection() as connection:
            return int(connection.execute(
                "SELECT COUNT(*) FROM moderation_users WHERE last_activity_at >= ?",
                (cutoff,),
            ).fetchone()[0])

    def list_monthly_users(
        self, limit: int = 10, offset: int = 0, days: int = 30,
        now: datetime | None = None,
        *,
        exclude_user_ids: set[int] | None = None,
        only_user_ids: set[int] | None = None,
    ) -> list[dict[str, Any]]:
        """List monthly users, or all requested IDs for the administrator tab."""
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("offset must be non-negative")
        if not isinstance(days, int) or isinstance(days, bool) or days < 1:
            raise ValueError("days must be positive")
        if only_user_ids is not None and exclude_user_ids:
            raise ValueError("only_user_ids and exclude_user_ids are mutually exclusive")
        cutoff = (self._now(now) - timedelta(days=days)).isoformat(timespec="microseconds")
        selected = tuple(sorted(
            user_id for user_id in (only_user_ids or set())
            if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0
        ))
        if only_user_ids is not None:
            if not selected:
                return []
            values_sql = ",".join("(?)" for _ in selected)
            with self._connection() as connection:
                rows = connection.execute(
                    f"""
                    WITH requested(user_id) AS (VALUES {values_sql})
                    SELECT requested.user_id,
                           u.username, u.first_name, u.last_name,
                           u.first_seen_at, u.last_activity_at AS last_seen_at,
                           COALESCE(u.is_blocked, 0) AS is_blocked,
                           u.mute_until, COUNT(e.id) AS total_messages
                    FROM requested
                    LEFT JOIN moderation_users u ON u.user_id = requested.user_id
                    LEFT JOIN moderation_user_events e
                      ON e.user_id = requested.user_id AND e.occurred_at >= ?
                    GROUP BY requested.user_id
                    ORDER BY last_seen_at DESC, requested.user_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (*selected, cutoff, limit, offset),
                ).fetchall()
                return [dict(row) for row in rows]

        excluded = tuple(sorted(
            user_id for user_id in (exclude_user_ids or set())
            if isinstance(user_id, int) and not isinstance(user_id, bool)
        ))
        exclusion_sql = (
            f" AND u.user_id NOT IN ({','.join('?' for _ in excluded)})"
            if excluded else ""
        )
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT u.user_id, u.username, u.first_name, u.last_name,
                       u.first_seen_at, u.last_activity_at AS last_seen_at,
                       u.is_blocked, u.mute_until, COUNT(e.id) AS total_messages
                FROM moderation_users u
                LEFT JOIN moderation_user_events e
                    ON e.user_id = u.user_id AND e.occurred_at >= ?
                WHERE u.last_activity_at >= ?{exclusion_sql}
                GROUP BY u.user_id
                ORDER BY last_seen_at DESC, u.user_id DESC
                LIMIT ? OFFSET ?
                """,
                (cutoff, cutoff, *excluded, limit, offset),
            ).fetchall()
            return [dict(row) for row in rows]

    def count_monthly_users(
        self, days: int = 30, now: datetime | None = None,
        *,
        exclude_user_ids: set[int] | None = None,
        only_user_ids: set[int] | None = None,
    ) -> int:
        """Count monthly users, or all configured IDs for the administrator tab."""
        if not isinstance(days, int) or isinstance(days, bool) or days < 1:
            raise ValueError("days must be positive")
        if only_user_ids is not None and exclude_user_ids:
            raise ValueError("only_user_ids and exclude_user_ids are mutually exclusive")
        if only_user_ids is not None:
            return len({
                user_id for user_id in only_user_ids
                if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0
            })
        cutoff = (self._now(now) - timedelta(days=days)).isoformat(timespec="microseconds")
        excluded = tuple(sorted(
            user_id for user_id in (exclude_user_ids or set())
            if isinstance(user_id, int) and not isinstance(user_id, bool)
        ))
        exclusion_sql = (
            f" AND user_id NOT IN ({','.join('?' for _ in excluded)})"
            if excluded else ""
        )
        with self._connection() as connection:
            return int(connection.execute(
                f"SELECT COUNT(*) FROM moderation_users "
                f"WHERE last_activity_at >= ?{exclusion_sql}",
                (cutoff, *excluded),
            ).fetchone()[0])

    def find_user_id_by_username(self, username: str) -> int | None:
        """Находит самый недавно активный профиль по username без учёта регистра."""
        if not isinstance(username, str) or not username.strip():
            return None
        normalized = username.strip().lstrip("@").casefold()
        if not normalized:
            return None
        with self._connection() as connection:
            row = connection.execute(
                "SELECT user_id FROM moderation_users WHERE username IS NOT NULL "
                "AND LOWER(username) = LOWER(?) "
                "ORDER BY last_activity_at DESC, user_id DESC LIMIT 1",
                (normalized,),
            ).fetchone()
            return int(row["user_id"]) if row else None

    def list_blocked_users(self, *, limit: int = 10, offset: int = 0) -> list[dict[str, Any]]:
        """Возвращает постоянно заблокированных пользователей, начиная с недавно заблокированных."""
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("offset must be non-negative")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT user_id, username, first_name, last_name, blocked_at, blocked_by
                FROM moderation_users
                WHERE is_blocked = 1
                ORDER BY blocked_at DESC, user_id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            return [dict(row) for row in rows]

    def count_blocked_users(self) -> int:
        """Возвращает количество заблокированных пользователей."""
        with self._connection() as connection:
            return int(connection.execute(
                "SELECT COUNT(*) FROM moderation_users WHERE is_blocked = 1"
            ).fetchone()[0])

    def get_user_summary(self, user_id: int, *, now: datetime | None = None) -> dict[str, Any]:
        """Возвращает сводку активности и ограничений пользователя."""
        self._validate_user_id(user_id)
        current = self._now(now)
        timestamp = current.isoformat(timespec="microseconds")
        cutoff = (current - timedelta(seconds=self.ESCALATION_WINDOW_SECONDS)).isoformat(timespec="microseconds")
        with self._connection() as connection:
            user = connection.execute(
                "SELECT * FROM moderation_users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if user is None:
                return {
                    "user_id": user_id,
                    "username": None,
                    "first_name": None,
                    "last_name": None,
                    "first_seen_at": None,
                    "last_seen_at": None,
                    "total_messages_30d": 0,
                    "activity_24h": {},
                    "rejection_categories_24h": {},
                    "is_blocked": False,
                    "blocked_at": None,
                    "blocked_by": None,
                    "mute_until": None,
                    "mute_count_24h": 0,
                    "muted_attempts_24h": 0,
                    "rejected_messages_24h": 0,
                    "admin_actions_24h": [],
                }
            since = max(user["escalation_reset_at"] or cutoff, cutoff)
            month_cutoff = (current - timedelta(days=30)).isoformat(timespec="microseconds")
            monthly_count = connection.execute(
                "SELECT COUNT(*) FROM moderation_user_events WHERE user_id = ? AND occurred_at >= ?",
                (user_id, month_cutoff),
            ).fetchone()[0]
            mute_count = connection.execute(
                "SELECT COUNT(*) FROM moderation_mutes WHERE user_id = ? AND muted_at >= ? AND mute_seconds = 300",
                (user_id, since),
            ).fetchone()[0]
            muted_attempts = connection.execute(
                "SELECT COALESCE(SUM(rejected_during_mute), 0) FROM moderation_mutes WHERE user_id = ? AND muted_at >= ?",
                (user_id, since),
            ).fetchone()[0]
            rejected_count = connection.execute(
                """
                SELECT
                    COALESCE((SELECT SUM(rejected_count) FROM moderation_episodes
                              WHERE user_id = ? AND started_at >= ?), 0)
                    +
                    COALESCE((SELECT SUM(rejected_during_mute) FROM moderation_mutes
                              WHERE user_id = ? AND muted_at >= ?), 0)
                """,
                (user_id, since, user_id, since),
            ).fetchone()[0]
            rejection_categories = {}
            activity_rows = connection.execute(
                "SELECT action, timestamps FROM moderation_activity WHERE user_id = ?",
                (user_id,),
            ).fetchall()
            admin_actions = [
                dict(row) for row in connection.execute(
                    """
                    SELECT admin_id, action, created_at
                    FROM moderation_admin_actions
                    WHERE user_id = ? AND created_at >= ?
                    ORDER BY created_at DESC LIMIT 20
                    """,
                    (user_id, cutoff),
                ).fetchall()
            ]
            activity_24h = {}
            for activity in activity_rows:
                try:
                    stamps = json.loads(activity["timestamps"] or "[]")
                except (TypeError, ValueError):
                    stamps = []
                action_count = sum(
                    1 for value in stamps if isinstance(value, str) and value >= cutoff
                )
                activity_24h[activity["action"]] = action_count
                if activity["action"].startswith("rejected:"):
                    category = activity["action"].split(":", 1)[1]
                    rejection_categories[category] = action_count
            return {
                "user_id": user_id,
                "username": user["username"],
                "first_name": user["first_name"],
                "last_name": user["last_name"],
                "first_seen_at": user["first_seen_at"],
                "last_seen_at": user["last_activity_at"],
                "total_messages_30d": int(monthly_count),
                "activity_24h": activity_24h,
                "rejection_categories_24h": rejection_categories,
                "admin_actions_24h": admin_actions,
                "is_blocked": bool(user["is_blocked"]),
                "blocked_at": user["blocked_at"],
                "blocked_by": user["blocked_by"],
                "mute_until": user["mute_until"] if user["mute_until"] and user["mute_until"] > timestamp else None,
                "mute_count_24h": int(mute_count),
                "muted_attempts_24h": int(muted_attempts),
                "rejected_messages_24h": int(rejected_count),
            }
