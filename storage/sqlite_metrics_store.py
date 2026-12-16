"""Хранит в SQLite агрегированные метрики запросов и работы Groq."""

from __future__ import annotations

import math
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from core.timezone_config import BOT_TZ
from storage.sqlite_connection import connect_database


class SQLiteRuntimeMetricsStore:
    """Хранит эксплуатационные счётчики в нормализованных таблицах, общих для процессов бота."""

    _RATE_LIMIT_COLUMNS = {
        "x-ratelimit-limit-requests": "limit_requests",
        "x-ratelimit-remaining-requests": "remaining_requests",
        "x-ratelimit-reset-requests": "reset_requests",
        "x-ratelimit-limit-tokens": "limit_tokens",
        "x-ratelimit-remaining-tokens": "remaining_tokens",
        "x-ratelimit-reset-tokens": "reset_tokens",
    }

    def __init__(
        self,
        database_path: str | Path,
        *,
        timeout: float = 5.0,
        max_events: int = 20_000,
        event_retention: timedelta = timedelta(hours=24),
        daily_retention_days: int = 90,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout должен быть положительным числом.")
        if not isinstance(max_events, int) or isinstance(max_events, bool) or max_events < 1:
            raise ValueError("max_events должен быть положительным целым числом.")
        if not isinstance(daily_retention_days, int) or isinstance(daily_retention_days, bool) or daily_retention_days < 1:
            raise ValueError("daily_retention_days должен быть положительным целым числом.")
        if event_retention.total_seconds() <= 0:
            raise ValueError("event_retention должен быть положительным интервалом.")

        self.database_path = Path(database_path)
        self.timeout = float(timeout)
        self.max_events = max_events
        self.event_retention = event_retention
        self.daily_retention_days = daily_retention_days
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self, *, write: bool = False):
        connection = connect_database(
            self.database_path,
            timeout=self.timeout,
            isolation_level="DEFERRED",
            row_factory=sqlite3.Row,
        )
        try:
            if write:
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    yield connection
            else:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS runtime_daily_stats (
                    day TEXT PRIMARY KEY,
                    requests INTEGER NOT NULL DEFAULT 0 CHECK (requests >= 0),
                    ai_requests INTEGER NOT NULL DEFAULT 0 CHECK (ai_requests >= 0),
                    success INTEGER NOT NULL DEFAULT 0 CHECK (success >= 0),
                    errors INTEGER NOT NULL DEFAULT 0 CHECK (errors >= 0),
                    delegated INTEGER NOT NULL DEFAULT 0 CHECK (delegated >= 0),
                    tokens INTEGER NOT NULL DEFAULT 0 CHECK (tokens >= 0),
                    prompt_tokens INTEGER NOT NULL DEFAULT 0 CHECK (prompt_tokens >= 0),
                    completion_tokens INTEGER NOT NULL DEFAULT 0 CHECK (completion_tokens >= 0),
                    admin_tokens INTEGER NOT NULL DEFAULT 0 CHECK (admin_tokens >= 0),
                    admin_prompt_tokens INTEGER NOT NULL DEFAULT 0 CHECK (admin_prompt_tokens >= 0),
                    admin_completion_tokens INTEGER NOT NULL DEFAULT 0 CHECK (admin_completion_tokens >= 0)
                );

                CREATE TABLE IF NOT EXISTS runtime_user_daily_stats (
                    day TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    requests INTEGER NOT NULL DEFAULT 0 CHECK (requests >= 0),
                    tokens INTEGER NOT NULL DEFAULT 0 CHECK (tokens >= 0),
                    prompt_tokens INTEGER NOT NULL DEFAULT 0 CHECK (prompt_tokens >= 0),
                    completion_tokens INTEGER NOT NULL DEFAULT 0 CHECK (completion_tokens >= 0),
                    PRIMARY KEY (day, user_id),
                    FOREIGN KEY (day) REFERENCES runtime_daily_stats(day) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS runtime_usage_type_daily_stats (
                    day TEXT NOT NULL,
                    usage_type TEXT NOT NULL,
                    tokens INTEGER NOT NULL DEFAULT 0 CHECK (tokens >= 0),
                    prompt_tokens INTEGER NOT NULL DEFAULT 0 CHECK (prompt_tokens >= 0),
                    completion_tokens INTEGER NOT NULL DEFAULT 0 CHECK (completion_tokens >= 0),
                    admin_tokens INTEGER NOT NULL DEFAULT 0 CHECK (admin_tokens >= 0),
                    admin_prompt_tokens INTEGER NOT NULL DEFAULT 0 CHECK (admin_prompt_tokens >= 0),
                    admin_completion_tokens INTEGER NOT NULL DEFAULT 0 CHECK (admin_completion_tokens >= 0),
                    PRIMARY KEY (day, usage_type),
                    FOREIGN KEY (day) REFERENCES runtime_daily_stats(day) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS runtime_model_daily_stats (
                    day TEXT NOT NULL,
                    model TEXT NOT NULL,
                    tokens INTEGER NOT NULL DEFAULT 0 CHECK (tokens >= 0),
                    admin_tokens INTEGER NOT NULL DEFAULT 0 CHECK (admin_tokens >= 0),
                    PRIMARY KEY (day, model),
                    FOREIGN KEY (day) REFERENCES runtime_daily_stats(day) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS runtime_feature_daily_stats (
                    day TEXT NOT NULL,
                    feature TEXT NOT NULL,
                    requests INTEGER NOT NULL DEFAULT 0 CHECK (requests >= 0),
                    success INTEGER NOT NULL DEFAULT 0 CHECK (success >= 0),
                    errors INTEGER NOT NULL DEFAULT 0 CHECK (errors >= 0),
                    admin_requests INTEGER NOT NULL DEFAULT 0 CHECK (admin_requests >= 0),
                    admin_success INTEGER NOT NULL DEFAULT 0 CHECK (admin_success >= 0),
                    admin_errors INTEGER NOT NULL DEFAULT 0 CHECK (admin_errors >= 0),
                    PRIMARY KEY (day, feature),
                    FOREIGN KEY (day) REFERENCES runtime_daily_stats(day) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS runtime_feature_user_daily_stats (
                    day TEXT NOT NULL,
                    feature TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    PRIMARY KEY (day, feature, user_id),
                    FOREIGN KEY (day, feature)
                        REFERENCES runtime_feature_daily_stats(day, feature)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS runtime_user_model_daily_stats (
                    day TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    model TEXT NOT NULL,
                    tokens INTEGER NOT NULL DEFAULT 0 CHECK (tokens >= 0),
                    PRIMARY KEY (day, user_id, model),
                    FOREIGN KEY (day, user_id)
                        REFERENCES runtime_user_daily_stats(day, user_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS runtime_request_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    occurred_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    user_id TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_runtime_request_events_occurred_at
                    ON runtime_request_events (occurred_at);

                CREATE TABLE IF NOT EXISTS runtime_rate_limits (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    observed_at TEXT NOT NULL,
                    limit_requests TEXT,
                    remaining_requests TEXT,
                    reset_requests TEXT,
                    limit_tokens TEXT,
                    remaining_tokens TEXT,
                    reset_tokens TEXT
                );

                CREATE TABLE IF NOT EXISTS runtime_latency_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recorded_at TEXT NOT NULL,
                    latency_ms REAL NOT NULL CHECK (latency_ms >= 0)
                );

                CREATE TABLE IF NOT EXISTS runtime_llm_state (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    last_response_at TEXT,
                    last_response_latency_ms REAL,
                    last_error_at TEXT,
                    last_error_model TEXT,
                    last_error_type TEXT,
                    last_error_status_code INTEGER
                );
                """
            )
            # Migrate existing installations without rebuilding their metrics.
            migrations = {
                "runtime_daily_stats": (
                    "ai_requests", "delegated", "admin_requests",
                    "admin_ai_requests", "admin_tokens", "admin_prompt_tokens",
                    "admin_completion_tokens",
                ),
                "runtime_usage_type_daily_stats": (
                    "admin_tokens", "admin_prompt_tokens", "admin_completion_tokens",
                ),
                "runtime_model_daily_stats": ("admin_tokens",),
                "runtime_feature_daily_stats": (
                    "admin_requests", "admin_success", "admin_errors",
                ),
            }
            for table, names in migrations.items():
                existing = {
                    row["name"] for row in connection.execute(
                        f"PRAGMA table_info({table})"
                    ).fetchall()
                }
                for name in names:
                    if name not in existing:
                        connection.execute(
                            f"ALTER TABLE {table} ADD COLUMN {name} "
                            f"INTEGER NOT NULL DEFAULT 0 CHECK ({name} >= 0)"
                        )

    @staticmethod
    def _ensure_day(connection: sqlite3.Connection, day: str) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO runtime_daily_stats (day) VALUES (?)",
            (day,),
        )

    @staticmethod
    def _ensure_user_day(
        connection: sqlite3.Connection,
        day: str,
        user_id: str,
    ) -> None:
        connection.execute(
            """
            INSERT OR IGNORE INTO runtime_user_daily_stats (day, user_id)
            VALUES (?, ?)
            """,
            (day, user_id),
        )

    def _prune(self, connection: sqlite3.Connection, now: datetime) -> None:
        day_cutoff = (
            now.astimezone(BOT_TZ).date()
            - timedelta(days=self.daily_retention_days - 1)
        ).isoformat()
        report_queue_exists = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'runtime_daily_reports'
            """
        ).fetchone()
        if report_queue_exists:
            connection.execute(
                """
                DELETE FROM runtime_daily_stats
                WHERE day < ?
                  AND day NOT IN (
                      SELECT report_day FROM runtime_daily_reports
                      WHERE status IN ('pending', 'sending')
                  )
                """,
                (day_cutoff,),
            )
        else:
            connection.execute(
                "DELETE FROM runtime_daily_stats WHERE day < ?",
                (day_cutoff,),
            )

        event_cutoff = (now - self.event_retention).isoformat()
        connection.execute(
            "DELETE FROM runtime_request_events WHERE occurred_at < ?",
            (event_cutoff,),
        )
        connection.execute(
            """
            DELETE FROM runtime_request_events
            WHERE id NOT IN (
                SELECT id FROM runtime_request_events
                ORDER BY id DESC LIMIT ?
            )
            """,
            (self.max_events,),
        )

    def record_user_request(
        self,
        user_id: int | None,
        now: datetime,
        *,
        is_admin: bool = False,
    ) -> None:
        """Учитывает входящий запрос в пользовательской или административной статистике."""
        day = now.astimezone(BOT_TZ).date().isoformat()
        normalized_user = str(user_id) if user_id is not None and not is_admin else None
        request_column = "admin_requests" if is_admin else "requests"
        with self._connection(write=True) as connection:
            self._ensure_day(connection, day)
            connection.execute(
                f"UPDATE runtime_daily_stats SET {request_column} = {request_column} + 1 WHERE day = ?",
                (day,),
            )
            if normalized_user is not None:
                self._ensure_user_day(connection, day, normalized_user)
                connection.execute(
                    """
                    UPDATE runtime_user_daily_stats
                    SET requests = requests + 1
                    WHERE day = ? AND user_id = ?
                    """,
                    (day, normalized_user),
                )
            connection.execute(
                """
                INSERT INTO runtime_request_events (occurred_at, status, user_id)
                VALUES (?, 'received', ?)
                """,
                (now.isoformat(), normalized_user),
            )
            self._prune(connection, now)

    def record_request(
        self,
        *,
        is_error: bool,
        user_id: int | None,
        now: datetime,
        feature: str | None = None,
        is_delegated: bool = False,
        is_admin: bool = False,
    ) -> None:
        """Persist one AI request outcome; delegation is neither success nor failure."""
        if not isinstance(is_error, bool) or not isinstance(is_delegated, bool):
            raise TypeError("Outcome flags must be bool")
        if is_error and is_delegated:
            raise ValueError("A request cannot be both failed and delegated")
        day = now.astimezone(BOT_TZ).date().isoformat()
        normalized_user = str(user_id) if user_id is not None and not is_admin else None
        outcome = "delegated" if is_delegated else (
            "result_error" if is_error else "result_success"
        )
        with self._connection(write=True) as connection:
            self._ensure_day(connection, day)
            if is_admin:
                connection.execute(
                    "UPDATE runtime_daily_stats "
                    "SET admin_ai_requests = admin_ai_requests + 1 WHERE day = ?",
                    (day,),
                )
            else:
                connection.execute(
                    """
                    UPDATE runtime_daily_stats
                    SET ai_requests = ai_requests + 1,
                        success = success + ?,
                        errors = errors + ?,
                        delegated = delegated + ?
                    WHERE day = ?
                    """,
                    (
                        int(not is_error and not is_delegated),
                        int(is_error),
                        int(is_delegated),
                        day,
                    ),
                )
            connection.execute(
                """
                INSERT INTO runtime_request_events (occurred_at, status, user_id)
                VALUES (?, ?, ?)
                """,
                (now.isoformat(), outcome, normalized_user),
            )
            # Delegation is routing, not a completed product-feature response.
            if not is_delegated:
                feature_key = str(feature or "unknown").strip().lower()[:32] or "unknown"
                request_column = "admin_requests" if is_admin else "requests"
                success_column = "admin_success" if is_admin else "success"
                error_column = "admin_errors" if is_admin else "errors"
                connection.execute(
                    f"""
                    INSERT INTO runtime_feature_daily_stats (
                        day, feature, {request_column}, {success_column}, {error_column}
                    )
                    VALUES (?, ?, 1, ?, ?)
                    ON CONFLICT(day, feature) DO UPDATE SET
                        {request_column} = {request_column} + 1,
                        {success_column} = {success_column} + excluded.{success_column},
                        {error_column} = {error_column} + excluded.{error_column}
                    """,
                    (day, feature_key, int(not is_error), int(is_error)),
                )
                if normalized_user is not None and not is_admin:
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO runtime_feature_user_daily_stats (
                            day, feature, user_id
                        ) VALUES (?, ?, ?)
                        """,
                        (day, feature_key, normalized_user),
                    )
            self._prune(connection, now)

    def record_feature_event(
        self,
        *,
        feature: str,
        is_error: bool,
        user_id: int | None,
        now: datetime,
        is_admin: bool = False,
    ) -> None:
        """Record one non-AI product outcome without changing global AI totals."""
        if not isinstance(feature, str) or not feature.strip():
            raise ValueError("feature must be a non-empty string")
        if not isinstance(is_error, bool):
            raise TypeError("is_error must be bool")
        day = now.astimezone(BOT_TZ).date().isoformat()
        normalized_user = str(user_id) if user_id is not None and not is_admin else None
        feature_key = feature.strip().lower()[:32]
        request_column = "admin_requests" if is_admin else "requests"
        success_column = "admin_success" if is_admin else "success"
        error_column = "admin_errors" if is_admin else "errors"
        field = error_column if is_error else success_column
        with self._connection(write=True) as connection:
            self._ensure_day(connection, day)
            connection.execute(
                f"""
                INSERT INTO runtime_feature_daily_stats (
                    day, feature, {request_column}, {success_column}, {error_column}
                )
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(day, feature) DO UPDATE SET
                    {request_column} = {request_column} + 1,
                    {field} = {field} + 1
                """,
                (day, feature_key, int(not is_error), int(is_error)),
            )
            if normalized_user is not None:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO runtime_feature_user_daily_stats (
                        day, feature, user_id
                    ) VALUES (?, ?, ?)
                    """,
                    (day, feature_key, normalized_user),
                )
            self._prune(connection, now)

    def record_usage(
        self,
        *,
        model: str | None,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        user_id: int | None,
        now: datetime,
        usage_type: str = "unknown",
        include_user_stats: bool = True,
        is_admin: bool = False,
    ) -> None:
        """Сохраняет расход токенов отдельно для пользователей и администраторов."""
        day = now.astimezone(BOT_TZ).date().isoformat()
        normalized_user = (
            str(user_id)
            if user_id is not None and include_user_stats and not is_admin
            else None
        )
        token_column = "admin_tokens" if is_admin else "tokens"
        prompt_column = "admin_prompt_tokens" if is_admin else "prompt_tokens"
        completion_column = "admin_completion_tokens" if is_admin else "completion_tokens"
        model_key = str(model)[:100] if model else None
        with self._connection(write=True) as connection:
            self._ensure_day(connection, day)
            connection.execute(
                f"""
                UPDATE runtime_daily_stats
                SET {token_column} = {token_column} + ?,
                    {prompt_column} = {prompt_column} + ?,
                    {completion_column} = {completion_column} + ?
                WHERE day = ?
                """,
                (total_tokens, prompt_tokens, completion_tokens, day),
            )
            if normalized_user is not None:
                self._ensure_user_day(connection, day, normalized_user)
            category = str(usage_type or "unknown").strip().lower()[:24] or "unknown"
            connection.execute(
                """
                INSERT INTO runtime_usage_type_daily_stats (
                    day, usage_type, tokens, prompt_tokens, completion_tokens,
                    admin_tokens, admin_prompt_tokens, admin_completion_tokens
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(day, usage_type) DO UPDATE SET
                    tokens = tokens + excluded.tokens,
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    completion_tokens = completion_tokens + excluded.completion_tokens,
                    admin_tokens = admin_tokens + excluded.admin_tokens,
                    admin_prompt_tokens = admin_prompt_tokens + excluded.admin_prompt_tokens,
                    admin_completion_tokens = admin_completion_tokens + excluded.admin_completion_tokens
                """,
                (
                    day, category,
                    0 if is_admin else total_tokens,
                    0 if is_admin else prompt_tokens,
                    0 if is_admin else completion_tokens,
                    total_tokens if is_admin else 0,
                    prompt_tokens if is_admin else 0,
                    completion_tokens if is_admin else 0,
                ),
            )
            if normalized_user is not None:
                connection.execute(
                    """
                    UPDATE runtime_user_daily_stats
                    SET tokens = tokens + ?,
                        prompt_tokens = prompt_tokens + ?,
                        completion_tokens = completion_tokens + ?
                    WHERE day = ? AND user_id = ?
                    """,
                    (total_tokens, prompt_tokens, completion_tokens, day, normalized_user),
                )

            if model_key:
                connection.execute(
                    """
                    INSERT INTO runtime_model_daily_stats (day, model, tokens, admin_tokens)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(day, model) DO UPDATE
                    SET tokens = tokens + excluded.tokens,
                        admin_tokens = admin_tokens + excluded.admin_tokens
                    """,
                    (
                        day, model_key,
                        0 if is_admin else total_tokens,
                        total_tokens if is_admin else 0,
                    ),
                )
                if normalized_user is not None:
                    connection.execute(
                        """
                        INSERT INTO runtime_user_model_daily_stats (day, user_id, model, tokens)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(day, user_id, model) DO UPDATE
                        SET tokens = tokens + excluded.tokens
                        """,
                        (day, normalized_user, model_key, total_tokens),
                    )
            self._prune(connection, now)

    def record_latency_sample(self, latency_ms: float, now: datetime) -> None:
        """Добавляет измерение задержки ответа в ограниченную выборку."""
        with self._connection(write=True) as connection:
            connection.execute(
                """
                INSERT INTO runtime_latency_samples (recorded_at, latency_ms)
                VALUES (?, ?)
                """,
                (now.isoformat(), latency_ms),
            )
            connection.execute(
                """
                DELETE FROM runtime_latency_samples
                WHERE id NOT IN (
                    SELECT id FROM runtime_latency_samples
                    ORDER BY id DESC LIMIT 50
                )
                """
            )
            self._prune(connection, now)

    def record_response(self, latency_ms: float, now: datetime) -> None:
        """Сохраняет время и задержку последнего успешного ответа модели."""
        with self._connection(write=True) as connection:
            connection.execute(
                """
                INSERT INTO runtime_llm_state (
                    singleton_id, last_response_at, last_response_latency_ms
                )
                VALUES (1, ?, ?)
                ON CONFLICT(singleton_id) DO UPDATE SET
                    last_response_at = excluded.last_response_at,
                    last_response_latency_ms = excluded.last_response_latency_ms
                """,
                (now.isoformat(), latency_ms),
            )
            self._prune(connection, now)

    def record_error(self, error: dict) -> None:
        """Сохраняет сведения о последней ошибке модели."""
        with self._connection(write=True) as connection:
            connection.execute(
                """
                INSERT INTO runtime_llm_state (
                    singleton_id, last_error_at, last_error_model,
                    last_error_type, last_error_status_code
                )
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(singleton_id) DO UPDATE SET
                    last_error_at = excluded.last_error_at,
                    last_error_model = excluded.last_error_model,
                    last_error_type = excluded.last_error_type,
                    last_error_status_code = excluded.last_error_status_code
                """,
                (
                    error["at"],
                    error["model"],
                    error["error_type"],
                    error["status_code"],
                ),
            )
            error_time = datetime.fromisoformat(error["at"])
            self._prune(connection, error_time)

    def record_rate_limits(self, values: dict, now: datetime) -> None:
        """Обновляет последние наблюдаемые лимиты API."""
        columns = {
            column: values.get(header)
            for header, column in self._RATE_LIMIT_COLUMNS.items()
        }
        with self._connection(write=True) as connection:
            connection.execute(
                """
                INSERT INTO runtime_rate_limits (
                    singleton_id, observed_at, limit_requests,
                    remaining_requests, reset_requests, limit_tokens,
                    remaining_tokens, reset_tokens
                )
                VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(singleton_id) DO UPDATE SET
                    observed_at = excluded.observed_at,
                    limit_requests = excluded.limit_requests,
                    remaining_requests = excluded.remaining_requests,
                    reset_requests = excluded.reset_requests,
                    limit_tokens = excluded.limit_tokens,
                    remaining_tokens = excluded.remaining_tokens,
                    reset_tokens = excluded.reset_tokens
                """,
                (
                    now.isoformat(),
                    columns["limit_requests"],
                    columns["remaining_requests"],
                    columns["reset_requests"],
                    columns["limit_tokens"],
                    columns["remaining_tokens"],
                    columns["reset_tokens"],
                ),
            )
            self._prune(connection, now)

    def snapshot(self, now: datetime) -> dict:
        """Возвращает согласованный снимок накопленных метрик на указанный момент."""
        today = now.astimezone(BOT_TZ).date().isoformat()
        month_prefix = today[:7]
        threshold = (now - self.event_retention).isoformat()

        with self._connection() as connection:
            # Keep all component reads on the same SQLite snapshot even while
            # the bot and Control Manager update metrics concurrently.
            connection.execute("BEGIN")
            today_row = connection.execute(
                "SELECT * FROM runtime_daily_stats WHERE day = ?",
                (today,),
            ).fetchone()
            month_rows = connection.execute(
                """
                SELECT
                    COALESCE(SUM(requests), 0) AS requests,
                    COALESCE(SUM(admin_requests), 0) AS admin_requests,
                    COALESCE(SUM(success), 0) AS success,
                    COALESCE(SUM(errors), 0) AS errors,
                    COALESCE(SUM(tokens + admin_tokens), 0) AS tokens,
                    COALESCE(SUM(prompt_tokens + admin_prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens + admin_completion_tokens), 0) AS completion_tokens
                FROM runtime_daily_stats
                WHERE day LIKE ?
                """,
                (f"{month_prefix}%",),
            ).fetchone()

            user_rows = connection.execute(
                """
                SELECT
                    user_id,
                    SUM(requests) AS requests,
                    SUM(tokens) AS tokens,
                    SUM(prompt_tokens) AS prompt_tokens,
                    SUM(completion_tokens) AS completion_tokens
                FROM runtime_user_daily_stats
                WHERE day LIKE ?
                GROUP BY user_id
                """,
                (f"{month_prefix}%",),
            ).fetchall()
            usage_type_today_rows = connection.execute(
                "SELECT usage_type, tokens + admin_tokens AS tokens, "
                "prompt_tokens + admin_prompt_tokens AS prompt_tokens, "
                "completion_tokens + admin_completion_tokens AS completion_tokens "
                "FROM runtime_usage_type_daily_stats WHERE day = ? ORDER BY usage_type",
                (today,),
            ).fetchall()
            usage_type_month_rows = connection.execute(
                """
                SELECT usage_type, SUM(tokens + admin_tokens) AS tokens,
                    SUM(prompt_tokens + admin_prompt_tokens) AS prompt_tokens,
                    SUM(completion_tokens + admin_completion_tokens) AS completion_tokens
                FROM runtime_usage_type_daily_stats WHERE day LIKE ? GROUP BY usage_type ORDER BY usage_type
                """,
                (f"{month_prefix}%",),
            ).fetchall()
            user_model_rows = connection.execute(
                """
                SELECT user_id, model, SUM(tokens) AS tokens
                FROM runtime_user_model_daily_stats
                WHERE day LIKE ?
                GROUP BY user_id, model
                """,
                (f"{month_prefix}%",),
            ).fetchall()
            model_rows = connection.execute(
                """
                SELECT model, SUM(tokens + admin_tokens) AS tokens
                FROM runtime_model_daily_stats
                WHERE day LIKE ?
                GROUP BY model
                """,
                (f"{month_prefix}%",),
            ).fetchall()
            events = connection.execute(
                """
                SELECT status
                FROM runtime_request_events
                WHERE occurred_at >= ?
                ORDER BY id ASC
                """,
                (threshold,),
            ).fetchall()
            rate_limits_row = connection.execute(
                "SELECT * FROM runtime_rate_limits WHERE singleton_id = 1"
            ).fetchone()
            latency_rows = connection.execute(
                """
                SELECT latency_ms
                FROM runtime_latency_samples
                ORDER BY id DESC
                LIMIT 50
                """
            ).fetchall()
            llm_state = connection.execute(
                "SELECT * FROM runtime_llm_state WHERE singleton_id = 1"
            ).fetchone()

        fields = (
            "requests", "admin_requests", "success", "errors",
            "tokens", "prompt_tokens", "completion_tokens",
        )
        today_data = {
            field: (
                int(today_row[field] + today_row[f"admin_{field}"])
                if today_row is not None and field in {"tokens", "prompt_tokens", "completion_tokens"}
                else int(today_row[field]) if today_row is not None else 0
            )
            for field in fields
        }
        month_data = {
            field: int(month_rows[field]) if month_rows is not None else 0
            for field in fields
        }

        users = {
            row["user_id"]: {
                "requests": int(row["requests"]),
                "tokens": int(row["tokens"]),
                "prompt_tokens": int(row["prompt_tokens"]),
                "completion_tokens": int(row["completion_tokens"]),
                "models": {},
            }
            for row in user_rows
        }
        for row in user_model_rows:
            users.setdefault(
                row["user_id"],
                {
                    "requests": 0,
                    "tokens": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "models": {},
                },
            )["models"][row["model"]] = int(row["tokens"])

        models_month = {row["model"]: int(row["tokens"]) for row in model_rows}
        usage_types_today = {
            row["usage_type"]: {
                "tokens": int(row["tokens"]),
                "prompt_tokens": int(row["prompt_tokens"]),
                "completion_tokens": int(row["completion_tokens"]),
            }
            for row in usage_type_today_rows
        }
        usage_types_month = {
            row["usage_type"]: {
                "tokens": int(row["tokens"]),
                "prompt_tokens": int(row["prompt_tokens"]),
                "completion_tokens": int(row["completion_tokens"]),
            }
            for row in usage_type_month_rows
        }
        statuses = [row["status"] for row in events]
        last_24h = {
            "requests": sum(status in {"received", "success", "error"} for status in statuses),
            "success": sum(status in {"success", "result_success"} for status in statuses),
            "errors": sum(status in {"error", "result_error"} for status in statuses),
        }

        rate_limits = {}
        if rate_limits_row is not None:
            rate_limits = {
                header: rate_limits_row[column]
                for header, column in self._RATE_LIMIT_COLUMNS.items()
                if rate_limits_row[column] is not None
            }
            rate_limits["observed_at"] = rate_limits_row["observed_at"]

        samples = [float(row["latency_ms"]) for row in reversed(latency_rows)]
        ordered_samples = sorted(samples)
        average_latency = sum(samples) / len(samples) if samples else None
        p95_latency = (
            ordered_samples[max(0, math.ceil(len(ordered_samples) * 0.95) - 1)]
            if ordered_samples else None
        )

        last_error = None
        last_response_at = None
        last_response_latency = None
        if llm_state is not None:
            last_response_at = llm_state["last_response_at"]
            last_response_latency = llm_state["last_response_latency_ms"]
            if llm_state["last_error_at"] is not None:
                last_error = {
                    "at": llm_state["last_error_at"],
                    "model": llm_state["last_error_model"],
                    "error_type": llm_state["last_error_type"],
                    "status_code": llm_state["last_error_status_code"],
                }

        return {
            "last_24h": last_24h,
            "today": today_data,
            "month": month_data,
            "users_month": users,
            "models_month": models_month,
            "usage_types_today": usage_types_today,
            "usage_types_month": usage_types_month,
            "rate_limits": rate_limits,
            "llm_latency": {
                "sample_count": len(samples),
                "avg_ms": average_latency,
                "p95_ms": p95_latency,
                "last_response_at": last_response_at,
                "last_response_latency_ms": last_response_latency,
                "last_error": last_error,
            },
        }
