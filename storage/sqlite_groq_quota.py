"""Транзакционное хранение резервов квот моделей Groq в SQLite."""

from __future__ import annotations

from datetime import datetime, timezone
import sqlite3
from pathlib import Path
from typing import Literal, TypeAlias
from uuid import uuid4

from storage.sqlite_connection import connect_database


QuotaSnapshotValue: TypeAlias = int | float | str | dict[str, int]
QuotaSnapshot: TypeAlias = dict[str, dict[str, QuotaSnapshotValue]]


class SQLiteGroqQuotaStore:
    """Согласует резервирование квот между потоками, перезапусками и процессами бота."""

    def __init__(self, database_path: str | Path, *, timeout: float = 5.0) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.database_path = Path(database_path)
        self.timeout = float(timeout)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return connect_database(
            self.database_path,
            timeout=self.timeout,
            isolation_level=None,
        )

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS groq_quota_reservations (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reservation_id TEXT NOT NULL UNIQUE,
                    model TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    reserved_tokens INTEGER NOT NULL DEFAULT 0,
                    actual_tokens INTEGER,
                    audio_seconds REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'reserved',
                    dispatch_order INTEGER
                );

                CREATE TABLE IF NOT EXISTS groq_quota_model_state (
                    model TEXT PRIMARY KEY,
                    blocked_until REAL,
                    observed_at REAL,
                    observed_event_id INTEGER,
                    header_limit_requests INTEGER,
                    header_remaining_requests INTEGER,
                    header_reset_requests_at REAL,
                    header_limit_tokens INTEGER,
                    header_remaining_tokens INTEGER,
                    header_reset_tokens_at REAL,
                    observed_dispatch_order INTEGER,
                    last_dispatch_order INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS groq_quota_alerts (
                    alert_key TEXT PRIMARY KEY,
                    created_at REAL NOT NULL
                );
                """
            )

            reservation_table_migrated = False
            reservation_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(groq_quota_reservations)"
                ).fetchall()
            }
            if "event_id" not in reservation_columns:
                # Upgrade reservations created by an earlier development
                # version while preserving all recorded quota usage.
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.execute(
                        "DROP TABLE IF EXISTS groq_quota_reservations_v2"
                    )
                    connection.execute(
                        """
                        CREATE TABLE groq_quota_reservations_v2 (
                            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                            reservation_id TEXT NOT NULL UNIQUE,
                            model TEXT NOT NULL,
                            kind TEXT NOT NULL,
                            created_at REAL NOT NULL,
                            reserved_tokens INTEGER NOT NULL DEFAULT 0,
                            actual_tokens INTEGER,
                            audio_seconds REAL NOT NULL DEFAULT 0,
                            status TEXT NOT NULL DEFAULT 'reserved'
                        )
                        """
                    )
                    connection.execute(
                        """
                        INSERT INTO groq_quota_reservations_v2 (
                            reservation_id, model, kind, created_at,
                            reserved_tokens, actual_tokens, audio_seconds, status
                        )
                        SELECT
                            reservation_id, model, kind, created_at,
                            reserved_tokens, actual_tokens, audio_seconds, status
                        FROM groq_quota_reservations
                        ORDER BY rowid
                        """
                    )
                    connection.execute("DROP TABLE groq_quota_reservations")
                    connection.execute(
                        """
                        ALTER TABLE groq_quota_reservations_v2
                        RENAME TO groq_quota_reservations
                        """
                    )
                    connection.commit()
                except Exception:
                    if connection.in_transaction:
                        connection.rollback()
                    raise
                reservation_table_migrated = True

            reservation_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(groq_quota_reservations)"
                ).fetchall()
            }
            if "dispatch_order" not in reservation_columns:
                connection.execute(
                    "ALTER TABLE groq_quota_reservations ADD COLUMN dispatch_order INTEGER"
                )

            state_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(groq_quota_model_state)"
                ).fetchall()
            }
            state_column_added = "observed_event_id" not in state_columns
            if state_column_added:
                connection.execute(
                    "ALTER TABLE groq_quota_model_state ADD COLUMN observed_event_id INTEGER"
                )
            if "observed_dispatch_order" not in state_columns:
                connection.execute(
                    "ALTER TABLE groq_quota_model_state ADD COLUMN observed_dispatch_order INTEGER"
                )
            if "last_dispatch_order" not in state_columns:
                connection.execute(
                    "ALTER TABLE groq_quota_model_state ADD COLUMN last_dispatch_order INTEGER NOT NULL DEFAULT 0"
                )

            # Rebase saved header cursors only when the underlying event IDs
            # have been migrated or the cursor column has just been introduced.
            if reservation_table_migrated or state_column_added:
                connection.execute(
                    """
                    UPDATE groq_quota_model_state
                    SET observed_event_id = (
                        SELECT COALESCE(MAX(event_id), 0)
                        FROM groq_quota_reservations
                        WHERE model = groq_quota_model_state.model
                    )
                    """
                )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_groq_quota_model_time
                ON groq_quota_reservations(model, kind, created_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_groq_quota_model_event
                ON groq_quota_reservations(model, event_id)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_groq_quota_created_at
                ON groq_quota_reservations(created_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_groq_quota_model_dispatch
                ON groq_quota_reservations(model, dispatch_order)
                """
            )
        finally:
            connection.close()

    @staticmethod
    def _day_start(timestamp: float) -> float:
        current = datetime.fromtimestamp(timestamp, timezone.utc)
        return current.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    @staticmethod
    def _effective_limit(value: int, safety_margin: float) -> int:
        return max(1, int(value * safety_margin))

    def reserve(
        self,
        *,
        model: str,
        kind: Literal["chat", "whisper"],
        now: float,
        limits: dict[str, int],
        safety_margin: float,
        estimated_tokens: int = 0,
        audio_seconds: float = 0.0,
    ) -> str:
        """Атомарно проверяет все применимые окна и резервирует один вызов провайдера."""
        reservation_id = uuid4().hex
        minute_start = now - 60
        hour_start = now - 3600
        day_start = self._day_start(now)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM groq_quota_reservations WHERE created_at < ?",
                (now - 48 * 60 * 60,),
            )
            state = connection.execute(
                """
                SELECT blocked_until, observed_at, observed_event_id,
                       header_limit_requests, header_remaining_requests,
                       header_reset_requests_at, header_limit_tokens,
                       header_remaining_tokens, header_reset_tokens_at,
                       observed_dispatch_order
                FROM groq_quota_model_state WHERE model = ?
                """,
                (model,),
            ).fetchone()

            if state and state[0] is not None and state[0] > now:
                self._reject(
                    connection,
                    model,
                    "provider_cooldown",
                    state[0] - now,
                )

            request_count_minute, tokens_minute = connection.execute(
                """
                SELECT COUNT(*),
                       COALESCE(SUM(COALESCE(actual_tokens, reserved_tokens)), 0)
                FROM groq_quota_reservations
                WHERE model = ? AND kind = 'chat' AND created_at >= ?
                """,
                (model, minute_start),
            ).fetchone()
            request_count_day, tokens_day = connection.execute(
                """
                SELECT COUNT(*),
                       COALESCE(SUM(COALESCE(actual_tokens, reserved_tokens)), 0)
                FROM groq_quota_reservations
                WHERE model = ? AND kind = 'chat' AND created_at >= ?
                """,
                (model, day_start),
            ).fetchone()

            effective_rpm = self._effective_limit(limits["rpm"], safety_margin)
            effective_rpd = self._effective_limit(limits["rpd"], safety_margin)
            if state and state[3] is not None:
                effective_rpm = min(
                    effective_rpm,
                    self._effective_limit(state[3], safety_margin),
                )

            if kind == "chat":
                effective_tpm = self._effective_limit(limits["tpm"], safety_margin)
                effective_tpd = self._effective_limit(limits["tpd"], safety_margin)
                if state and state[6] is not None:
                    effective_tpm = min(
                        effective_tpm,
                        self._effective_limit(state[6], safety_margin),
                    )
                if request_count_minute >= effective_rpm:
                    oldest = connection.execute(
                        """
                        SELECT MIN(created_at) FROM groq_quota_reservations
                        WHERE model = ? AND kind = 'chat' AND created_at >= ?
                        """,
                        (model, minute_start),
                    ).fetchone()[0]
                    self._reject(connection, model, "requests_per_minute", max(1.0, 60 - (now - oldest)))
                if request_count_day >= effective_rpd:
                    self._reject(connection, model, "requests_per_day", self._seconds_to_midnight(now))
                if tokens_minute + estimated_tokens > effective_tpm:
                    if estimated_tokens > effective_tpm:
                        self._reject(connection, model, "tokens_per_minute", None)
                    excess_tokens = tokens_minute + estimated_tokens - effective_tpm
                    recent_usage = connection.execute(
                        """
                        SELECT created_at, COALESCE(actual_tokens, reserved_tokens)
                        FROM groq_quota_reservations
                        WHERE model = ? AND kind = 'chat' AND created_at >= ?
                        ORDER BY created_at ASC, event_id ASC
                        """,
                        (model, minute_start),
                    ).fetchall()
                    released_tokens = 0
                    retry_after = None
                    for created_at, token_count in recent_usage:
                        released_tokens += token_count
                        if released_tokens >= excess_tokens:
                            retry_after = max(1.0, created_at + 60 - now)
                            break
                    self._reject(connection, model, "tokens_per_minute", retry_after)
                if tokens_day + estimated_tokens > effective_tpd:
                    self._reject(connection, model, "tokens_per_day", self._seconds_to_midnight(now))

                if state and state[1] is not None:
                    observed_event_id = state[2] or 0
                    if state[5] is not None and state[5] > now and state[4] is not None:
                        if state[9] is None:
                            calls_since_header = connection.execute(
                                """
                                SELECT COUNT(*) FROM groq_quota_reservations
                                WHERE model = ? AND event_id > ?
                                """,
                                (model, observed_event_id),
                            ).fetchone()[0]
                        else:
                            calls_since_header = connection.execute(
                                """
                                SELECT COUNT(*) FROM groq_quota_reservations
                                WHERE model = ?
                                  AND (
                                      status IN ('reserved', 'unknown')
                                      OR dispatch_order > ?
                                  )
                                """,
                                (model, state[9]),
                            ).fetchone()[0]
                        if state[4] - calls_since_header <= 0:
                            self._reject(connection, model, "provider_requests_remaining", state[5] - now)
                    if state[8] is not None and state[8] > now and state[7] is not None:
                        if state[9] is None:
                            tokens_since_header = connection.execute(
                                """
                                SELECT COALESCE(SUM(COALESCE(actual_tokens, reserved_tokens)), 0)
                                FROM groq_quota_reservations
                                WHERE model = ? AND kind = 'chat' AND event_id > ?
                                """,
                                (model, observed_event_id),
                            ).fetchone()[0]
                        else:
                            tokens_since_header = connection.execute(
                                """
                                SELECT COALESCE(SUM(COALESCE(actual_tokens, reserved_tokens)), 0)
                                FROM groq_quota_reservations
                                WHERE model = ? AND kind = 'chat'
                                  AND (
                                      status IN ('reserved', 'unknown')
                                      OR dispatch_order > ?
                                  )
                                """,
                                (model, state[9]),
                            ).fetchone()[0]
                        if state[7] - tokens_since_header < estimated_tokens:
                            self._reject(connection, model, "provider_tokens_remaining", state[8] - now)

                reserved_tokens = estimated_tokens
                reserved_audio = 0.0
            elif kind == "whisper":
                whisper_requests_minute = connection.execute(
                    """
                    SELECT COUNT(*) FROM groq_quota_reservations
                    WHERE model = ? AND kind = 'whisper' AND created_at >= ?
                    """,
                    (model, minute_start),
                ).fetchone()[0]
                whisper_requests_day = connection.execute(
                    """
                    SELECT COUNT(*) FROM groq_quota_reservations
                    WHERE model = ? AND kind = 'whisper' AND created_at >= ?
                    """,
                    (model, day_start),
                ).fetchone()[0]
                seconds_hour = connection.execute(
                    """
                    SELECT COALESCE(SUM(audio_seconds), 0)
                    FROM groq_quota_reservations
                    WHERE model = ? AND kind = 'whisper' AND created_at >= ?
                    """,
                    (model, hour_start),
                ).fetchone()[0]
                seconds_day = connection.execute(
                    """
                    SELECT COALESCE(SUM(audio_seconds), 0)
                    FROM groq_quota_reservations
                    WHERE model = ? AND kind = 'whisper' AND created_at >= ?
                    """,
                    (model, day_start),
                ).fetchone()[0]
                effective_rpm = self._effective_limit(limits["rpm"], safety_margin)
                effective_rpd = self._effective_limit(limits["rpd"], safety_margin)
                effective_hour = self._effective_limit(limits["audio_hour"], safety_margin)
                effective_day = self._effective_limit(limits["audio_day"], safety_margin)
                if state:
                    if state[3] is not None:
                        effective_rpm = min(
                            effective_rpm,
                            self._effective_limit(state[3], safety_margin),
                        )
                    if (
                        state[1] is not None
                        and state[5] is not None
                        and state[5] > now
                        and state[4] is not None
                    ):
                        if state[9] is None:
                            calls_since_header = connection.execute(
                                """
                                SELECT COUNT(*) FROM groq_quota_reservations
                                WHERE model = ? AND event_id > ?
                                """,
                                (model, state[2] or 0),
                            ).fetchone()[0]
                        else:
                            calls_since_header = connection.execute(
                                """
                                SELECT COUNT(*) FROM groq_quota_reservations
                                WHERE model = ?
                                  AND (
                                      status IN ('reserved', 'unknown')
                                      OR dispatch_order > ?
                                  )
                                """,
                                (model, state[9]),
                            ).fetchone()[0]
                        if state[4] - calls_since_header <= 0:
                            self._reject(
                                connection,
                                model,
                                "provider_requests_remaining",
                                state[5] - now,
                            )
                if whisper_requests_minute >= effective_rpm:
                    oldest = connection.execute(
                        """
                        SELECT MIN(created_at) FROM groq_quota_reservations
                        WHERE model = ? AND kind = 'whisper' AND created_at >= ?
                        """,
                        (model, minute_start),
                    ).fetchone()[0]
                    self._reject(connection, model, "requests_per_minute", max(1.0, 60 - (now - oldest)))
                if whisper_requests_day >= effective_rpd:
                    self._reject(connection, model, "requests_per_day", self._seconds_to_midnight(now))
                if audio_seconds > effective_hour:
                    self._reject(connection, model, "audio_seconds_per_hour", 3600.0)
                if seconds_hour + audio_seconds > effective_hour:
                    self._reject(connection, model, "audio_seconds_per_hour", 3600.0)
                if audio_seconds > effective_day or seconds_day + audio_seconds > effective_day:
                    self._reject(connection, model, "audio_seconds_per_day", self._seconds_to_midnight(now))
                reserved_tokens = 0
                reserved_audio = audio_seconds
            else:
                raise ValueError(f"Unsupported Groq quota kind: {kind}")

            connection.execute(
                """
                INSERT INTO groq_quota_reservations (
                    reservation_id, model, kind, created_at,
                    reserved_tokens, audio_seconds, status
                ) VALUES (?, ?, ?, ?, ?, ?, 'reserved')
                """,
                (
                    reservation_id,
                    model,
                    kind,
                    now,
                    reserved_tokens,
                    reserved_audio,
                ),
            )
            connection.commit()
            return reservation_id
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def claim_alert(self, alert_key: str, now: float, cooldown_seconds: float) -> bool:
        """Атомарно резервирует окно уведомления между потоками, перезапусками и процессами."""
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT created_at FROM groq_quota_alerts WHERE alert_key = ?",
                (alert_key,),
            ).fetchone()
            if row is not None and now - row[0] < cooldown_seconds:
                connection.commit()
                return False
            connection.execute(
                """
                INSERT INTO groq_quota_alerts (alert_key, created_at)
                VALUES (?, ?)
                ON CONFLICT(alert_key) DO UPDATE SET created_at = excluded.created_at
                """,
                (alert_key, now),
            )
            connection.execute(
                "DELETE FROM groq_quota_alerts WHERE created_at < ?",
                (now - 48 * 60 * 60,),
            )
            connection.commit()
            return True
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def release_alert(self, alert_key: str, claimed_at: float) -> None:
        """Освобождает резерв неудачной доставки, чтобы следующее событие квоты могло повторить отправку."""
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    "DELETE FROM groq_quota_alerts WHERE alert_key = ? AND created_at = ?",
                    (alert_key, claimed_at),
                )
        finally:
            connection.close()

    def usage_snapshot(
        self,
        models: dict[str, dict[str, int]],
        now: float,
    ) -> QuotaSnapshot:
        """Возвращает расход по моделям в текущих скользящих окнах и за день UTC."""
        minute_start = now - 60
        hour_start = now - 3600
        day_start = self._day_start(now)
        connection = self._connect()
        try:
            result: QuotaSnapshot = {}
            for model, limits in models.items():
                if "audio_hour" in limits:
                    row = connection.execute(
                        """
                        SELECT
                            SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END),
                            SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END),
                            COALESCE(SUM(CASE WHEN created_at >= ? THEN audio_seconds ELSE 0 END), 0),
                            COALESCE(SUM(CASE WHEN created_at >= ? THEN audio_seconds ELSE 0 END), 0)
                        FROM groq_quota_reservations
                        WHERE model = ? AND kind = 'whisper'
                        """,
                        (minute_start, day_start, hour_start, day_start, model),
                    ).fetchone()
                    result[model] = {
                        "kind": "whisper",
                        "requests_minute": int(row[0] or 0),
                        "requests_day": int(row[1] or 0),
                        "audio_seconds_hour": float(row[2] or 0),
                        "audio_seconds_day": float(row[3] or 0),
                    }
                else:
                    row = connection.execute(
                        """
                        SELECT
                            SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END),
                            SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END),
                            COALESCE(SUM(CASE WHEN created_at >= ? THEN COALESCE(actual_tokens, reserved_tokens) ELSE 0 END), 0),
                            COALESCE(SUM(CASE WHEN created_at >= ? THEN COALESCE(actual_tokens, reserved_tokens) ELSE 0 END), 0)
                        FROM groq_quota_reservations
                        WHERE model = ? AND kind = 'chat'
                        """,
                        (minute_start, day_start, minute_start, day_start, model),
                    ).fetchone()
                    result[model] = {
                        "kind": "chat",
                        "requests_minute": int(row[0] or 0),
                        "requests_day": int(row[1] or 0),
                        "tokens_minute": int(row[2] or 0),
                        "tokens_day": int(row[3] or 0),
                    }
            return result
        finally:
            connection.close()

    def mark_dispatched(self, reservation_id: str) -> int:
        """Назначает монотонный порядок запросу модели непосредственно перед отправкой провайдеру."""
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT model, dispatch_order
                FROM groq_quota_reservations
                WHERE reservation_id = ?
                """,
                (reservation_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Unknown Groq quota reservation")
            model, dispatch_order = row
            if dispatch_order is None:
                connection.execute(
                    """
                    INSERT INTO groq_quota_model_state (model, last_dispatch_order)
                    VALUES (?, 1)
                    ON CONFLICT(model) DO UPDATE SET
                        last_dispatch_order = COALESCE(last_dispatch_order, 0) + 1
                    """,
                    (model,),
                )
                dispatch_order = connection.execute(
                    """
                    SELECT last_dispatch_order
                    FROM groq_quota_model_state WHERE model = ?
                    """,
                    (model,),
                ).fetchone()[0]
                connection.execute(
                    """
                    UPDATE groq_quota_reservations
                    SET dispatch_order = ?
                    WHERE reservation_id = ? AND dispatch_order IS NULL
                    """,
                    (dispatch_order, reservation_id),
                )
            connection.commit()
            return int(dispatch_order)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def release_reservation(self, reservation_id: str) -> None:
        """Удаляет резерв, для которого подтверждено отсутствие инференса у провайдера."""
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    "DELETE FROM groq_quota_reservations WHERE reservation_id = ? AND status = 'reserved'",
                    (reservation_id,),
                )
        finally:
            connection.close()

    @staticmethod
    def _seconds_to_midnight(now: float) -> float:
        return SQLiteGroqQuotaStore._day_start(now) + 24 * 60 * 60 - now

    @staticmethod
    def _reject(
        connection: sqlite3.Connection,
        model: str,
        reason: str,
        retry_after: float | None,
    ) -> None:
        raise GroqQuotaExceeded(model, reason, retry_after)

    def finalize(
        self,
        reservation_id: str,
        *,
        actual_tokens: int | None = None,
        audio_seconds: float | None = None,
        status: str = "success",
    ) -> None:
        """Фиксирует фактическое использование и итоговый статус резервирования."""
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    """
                    UPDATE groq_quota_reservations
                    SET actual_tokens = COALESCE(?, actual_tokens),
                        audio_seconds = COALESCE(?, audio_seconds),
                        status = ?
                    WHERE reservation_id = ?
                    """,
                    (actual_tokens, audio_seconds, status, reservation_id),
                )
        finally:
            connection.close()

    def set_cooldown(
        self,
        model: str,
        retry_after: float | None,
        now: float,
        reservation_id: str | None = None,
    ) -> None:
        """Устанавливает период ожидания модели после ограничения провайдера."""
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if reservation_id:
                connection.execute(
                    """
                    UPDATE groq_quota_reservations
                    SET actual_tokens = 0, audio_seconds = 0, status = 'rate_limited'
                    WHERE reservation_id = ?
                    """,
                    (reservation_id,),
                )
            if retry_after is not None:
                connection.execute(
                    """
                    INSERT INTO groq_quota_model_state (model, blocked_until)
                    VALUES (?, ?)
                    ON CONFLICT(model) DO UPDATE SET
                        blocked_until = MAX(
                            COALESCE(groq_quota_model_state.blocked_until, 0),
                            excluded.blocked_until
                        )
                    """,
                    (model, now + max(1.0, retry_after)),
                )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def observe_headers(
        self,
        model: str,
        values: dict[str, int | float | None],
        now: float,
        reservation_id: str | None = None,
    ) -> None:
        """Сохраняет наблюдаемые заголовки лимитов провайдера для модели."""
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            observed_event_id = connection.execute(
                "SELECT COALESCE(MAX(event_id), 0) FROM groq_quota_reservations WHERE model = ?",
                (model,),
            ).fetchone()[0]
            if reservation_id is None:
                row = connection.execute(
                    """
                    SELECT COALESCE(last_dispatch_order, 0)
                    FROM groq_quota_model_state WHERE model = ?
                    """,
                    (model,),
                ).fetchone()
                dispatch_order = row[0] if row else 0
            else:
                row = connection.execute(
                    """
                    SELECT dispatch_order FROM groq_quota_reservations
                    WHERE reservation_id = ? AND model = ?
                    """,
                    (reservation_id, model),
                ).fetchone()
                if row is None or row[0] is None:
                    connection.commit()
                    return
                dispatch_order = row[0]

            previous = connection.execute(
                """
                SELECT observed_dispatch_order
                FROM groq_quota_model_state WHERE model = ?
                """,
                (model,),
            ).fetchone()
            if (
                previous is not None
                and previous[0] is not None
                and dispatch_order < previous[0]
            ):
                connection.commit()
                return

            connection.execute(
                """
                INSERT INTO groq_quota_model_state (
                    model, observed_at, observed_event_id, observed_dispatch_order,
                    header_limit_requests, header_remaining_requests,
                    header_reset_requests_at, header_limit_tokens,
                    header_remaining_tokens, header_reset_tokens_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(model) DO UPDATE SET
                    observed_at = excluded.observed_at,
                    observed_event_id = excluded.observed_event_id,
                    observed_dispatch_order = excluded.observed_dispatch_order,
                    header_limit_requests = COALESCE(excluded.header_limit_requests, groq_quota_model_state.header_limit_requests),
                    header_remaining_requests = excluded.header_remaining_requests,
                    header_reset_requests_at = excluded.header_reset_requests_at,
                    header_limit_tokens = COALESCE(excluded.header_limit_tokens, groq_quota_model_state.header_limit_tokens),
                    header_remaining_tokens = excluded.header_remaining_tokens,
                    header_reset_tokens_at = excluded.header_reset_tokens_at
                """,
                (
                    model,
                    now,
                    observed_event_id,
                    dispatch_order,
                    values.get("limit_requests"),
                    values.get("remaining_requests"),
                    values.get("reset_requests_at"),
                    values.get("limit_tokens"),
                    values.get("remaining_tokens"),
                    values.get("reset_tokens_at"),
                ),
            )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()


class GroqQuotaExceeded(RuntimeError):
    """Возникает до вызова провайдера, если настроенная квота исчерпана."""

    def __init__(
        self,
        model: str,
        reason: str,
        retry_after: float | None,
    ) -> None:
        self.model = model
        self.reason = reason
        self.retry_after = (
            max(1.0, float(retry_after))
            if retry_after is not None
            else None
        )
        message = f"Лимит Groq для модели {model} исчерпан ({reason})."
        if self.retry_after is not None:
            message += f" Повтори запрос примерно через {self.retry_after:.0f} сек."
        super().__init__(message)
