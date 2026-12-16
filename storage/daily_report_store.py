"""SQLite persistence and durable JSON snapshots for daily reports."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from core.timezone_config import BOT_TZ
from storage.sqlite_connection import connect_database
from storage.sqlite_metrics_store import SQLiteRuntimeMetricsStore

logger = logging.getLogger(__name__)

DAILY_RETENTION_DAYS = 90
RETRY_INTERVAL_SECONDS = 300


class SQLiteDailyReportStore:
    """Owns the report queue, daily aggregates snapshot and JSON file lifecycle."""

    def __init__(
        self,
        database_path: str | Path,
        reports_dir: str | Path,
        *,
        admin_user_ids: set[str] | None = None,
    ) -> None:
        self.database_path = Path(database_path)
        self.reports_dir = Path(reports_dir)
        self.admin_user_ids = admin_user_ids or set()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self._metrics_store = SQLiteRuntimeMetricsStore(
            self.database_path,
            daily_retention_days=DAILY_RETENTION_DAYS,
        )
        self._initialize()

    @contextmanager
    def _connection(self, *, write: bool = False):
        connection = connect_database(
            self.database_path,
            timeout=5.0,
            isolation_level="DEFERRED",
            row_factory=sqlite3.Row,
        )
        try:
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
            if write:
                connection.commit()
        except Exception:
            if write:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_daily_reports (
                    report_day TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'sending', 'sent')),
                    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                    next_retry_at TEXT,
                    sent_at TEXT,
                    last_error TEXT,
                    summary_sent INTEGER NOT NULL DEFAULT 0
                        CHECK (summary_sent IN (0, 1))
                )
                """
            )
            columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(runtime_daily_reports)"
                ).fetchall()
            }
            if "summary_sent" not in columns:
                connection.execute(
                    """
                    ALTER TABLE runtime_daily_reports
                    ADD COLUMN summary_sent INTEGER NOT NULL DEFAULT 0
                    CHECK (summary_sent IN (0, 1))
                    """
                )
            connection.execute(
                """
                UPDATE runtime_daily_reports
                SET status = 'pending', next_retry_at = NULL
                WHERE status = 'sending'
                """
            )

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone() is not None

    def ensure_backlog(self, today: date) -> None:
        """Create missing report rows from the oldest retained metric day."""
        yesterday = today - timedelta(days=1)
        cutoff = today - timedelta(days=DAILY_RETENTION_DAYS - 1)
        with self._connection(write=True) as connection:
            connection.execute(
                """
                DELETE FROM runtime_daily_reports
                WHERE report_day < ? AND status = 'sent'
                """,
                (cutoff.isoformat(),),
            )
            existing = connection.execute(
                "SELECT MIN(report_day) FROM runtime_daily_reports"
            ).fetchone()[0]
            metric_day = connection.execute(
                "SELECT MIN(day) FROM runtime_daily_stats"
            ).fetchone()[0]
            moderation_day = None
            if self._table_exists(connection, "moderation_daily_stats"):
                moderation_day = connection.execute(
                    "SELECT MIN(day) FROM moderation_daily_stats"
                ).fetchone()[0]
            candidates = [
                value
                for value in (existing, metric_day, moderation_day)
                if isinstance(value, str) and value
            ]
            first_day = (
                max(cutoff, min(date.fromisoformat(value) for value in candidates))
                if candidates
                else yesterday
            )
            current = first_day
            while current <= yesterday:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO runtime_daily_reports (report_day)
                    VALUES (?)
                    """,
                    (current.isoformat(),),
                )
                current += timedelta(days=1)

    def build_report(self, report_day: str) -> dict:
        """Read a consistent daily aggregate snapshot without personal content."""
        with self._connection() as connection:
            connection.execute("BEGIN")
            metrics = connection.execute(
                "SELECT * FROM runtime_daily_stats WHERE day = ?",
                (report_day,),
            ).fetchone()
            excluded_admins = tuple(sorted(self.admin_user_ids))
            admin_filter = (
                f" AND user_id NOT IN ({','.join('?' for _ in excluded_admins)})"
                if excluded_admins else ""
            )
            unique_users = connection.execute(
                """
                SELECT COUNT(DISTINCT user_id)
                FROM runtime_user_daily_stats
                WHERE day = ?
                  AND user_id NOT GLOB '*[^0-9]*'
                  AND CAST(user_id AS INTEGER) > 0
                """ + admin_filter,
                (report_day, *excluded_admins),
            ).fetchone()[0]
            usage = {
                row["usage_type"]: {
                    "tokens": int(row["tokens"]),
                    "prompt_tokens": int(row["prompt_tokens"]),
                    "completion_tokens": int(row["completion_tokens"]),
                }
                for row in connection.execute(
                    """
                    SELECT usage_type, tokens, prompt_tokens, completion_tokens
                    FROM runtime_usage_type_daily_stats
                    WHERE day = ? AND tokens > 0 ORDER BY usage_type
                    """,
                    (report_day,),
                ).fetchall()
            }
            models = {
                row["model"]: int(row["tokens"])
                for row in connection.execute(
                    """
                    SELECT model, tokens FROM runtime_model_daily_stats
                    WHERE day = ? AND tokens > 0 ORDER BY model
                    """,
                    (report_day,),
                ).fetchall()
            }
            admin_usage = {
                row["usage_type"]: {
                    "tokens": int(row["admin_tokens"]),
                    "prompt_tokens": int(row["admin_prompt_tokens"]),
                    "completion_tokens": int(row["admin_completion_tokens"]),
                }
                for row in connection.execute(
                    """
                    SELECT usage_type, admin_tokens, admin_prompt_tokens,
                           admin_completion_tokens
                    FROM runtime_usage_type_daily_stats
                    WHERE day = ? AND admin_tokens > 0 ORDER BY usage_type
                    """,
                    (report_day,),
                ).fetchall()
            }
            admin_models = {
                row["model"]: int(row["admin_tokens"])
                for row in connection.execute(
                    """
                    SELECT model, admin_tokens FROM runtime_model_daily_stats
                    WHERE day = ? AND admin_tokens > 0 ORDER BY model
                    """,
                    (report_day,),
                ).fetchall()
            }
            features = {}
            admin_features = {}
            for row in connection.execute(
                """
                SELECT feature, requests, success, errors,
                       admin_requests, admin_success, admin_errors
                FROM runtime_feature_daily_stats
                WHERE day = ? ORDER BY feature
                """,
                (report_day,),
            ).fetchall():
                unique = connection.execute(
                    """
                    SELECT COUNT(DISTINCT user_id)
                    FROM runtime_feature_user_daily_stats
                    WHERE day = ? AND feature = ?
                      AND user_id NOT GLOB '*[^0-9]*'
                      AND CAST(user_id AS INTEGER) > 0
                    """ + (
                        f" AND user_id NOT IN ({','.join('?' for _ in excluded_admins)})"
                        if excluded_admins else ""
                    ),
                    (report_day, row["feature"], *excluded_admins),
                ).fetchone()[0]
                user_values = {
                    "requests": int(row["requests"]),
                    "success": int(row["success"]),
                    "errors": int(row["errors"]),
                    "unique_users": int(unique),
                }
                admin_values = {
                    "requests": int(row["admin_requests"]),
                    "success": int(row["admin_success"]),
                    "errors": int(row["admin_errors"]),
                }
                if any(user_values.values()):
                    features[row["feature"]] = user_values
                if any(admin_values.values()):
                    admin_features[row["feature"]] = admin_values
            moderation = {
                "available": False,
                "mutes": 0,
                "blocks": 0,
                "spam_rejections": 0,
            }
            if self._table_exists(connection, "moderation_daily_stats"):
                moderation_row = connection.execute(
                    """
                    SELECT mutes, blocks, spam_rejections
                    FROM moderation_daily_stats WHERE day = ?
                    """,
                    (report_day,),
                ).fetchone()
                moderation = {
                    "available": True,
                    "mutes": int(moderation_row["mutes"]) if moderation_row else 0,
                    "blocks": int(moderation_row["blocks"]) if moderation_row else 0,
                    "spam_rejections": (
                        int(moderation_row["spam_rejections"])
                        if moderation_row else 0
                    ),
                }
            new_users = 0
            sources = {}
            if self._table_exists(connection, "users"):
                new_user_rows = connection.execute(
                    """
                    SELECT user_id, first_source FROM users
                    WHERE substr(first_seen, 1, 10) = ?
                    """,
                    (report_day,),
                ).fetchall()
                eligible_users = [
                    row for row in new_user_rows
                    if row["user_id"] not in self.admin_user_ids
                ]
                new_users = len(eligible_users)
                for row in eligible_users:
                    source = row["first_source"] or "organic"
                    sources[source] = sources.get(source, 0) + 1
            fields = (
                "requests", "ai_requests", "success", "errors", "delegated",
                "tokens", "prompt_tokens", "completion_tokens",
            )
            activity = {
                field: int(metrics[field]) if metrics is not None else 0
                for field in fields
            }
            admin = {
                "requests": int(metrics["admin_requests"]) if metrics is not None else 0,
                "ai_requests": int(metrics["admin_ai_requests"]) if metrics is not None else 0,
                "tokens": int(metrics["admin_tokens"]) if metrics is not None else 0,
                "prompt_tokens": int(metrics["admin_prompt_tokens"]) if metrics is not None else 0,
                "completion_tokens": int(metrics["admin_completion_tokens"]) if metrics is not None else 0,
                "by_usage_type": admin_usage,
                "by_model": admin_models,
                "feature_usage": admin_features,
            }
        return {
            "schema_version": 3,
            "date": report_day,
            "timezone": str(BOT_TZ),
            "period": {
                "start": f"{report_day}T00:00:00",
                "end_exclusive": (
                    f"{date.fromisoformat(report_day) + timedelta(days=1)}T00:00:00"
                ),
            },
            "activity": {
                **activity,
                "unique_users": int(unique_users),
                "new_users": new_users,
            },
            "groq": {
                "tokens": activity["tokens"],
                "prompt_tokens": activity["prompt_tokens"],
                "completion_tokens": activity["completion_tokens"],
                "by_usage_type": usage,
                "by_model": models,
            },
            "acquisition": {"new_users_by_first_source": sources},
            "admin": admin,
            "product": {
                "ai_feature_usage": {
                    name: values for name, values in features.items()
                    if name in {"chat", "voice", "photo"}
                },
                "feature_usage": {
                    name: values for name, values in features.items()
                    if name not in {"chat", "voice", "photo"}
                },
            },
            "moderation": moderation,
        }

    def write_report_file(self, report: dict) -> Path:
        """Atomically persist one report JSON snapshot in the report directory."""
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        target = self.reports_dir / f"daily-{report['date']}.json"
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=self.reports_dir,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(report, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_name, target)
        except Exception:
            try:
                os.unlink(temporary_name)
            except OSError:
                logger.warning("daily_report.temp_cleanup_failed", exc_info=True)
            raise
        return target

    def load_or_create_report(self, report_day: str) -> tuple[dict, Path]:
        """Reuse the first durable snapshot across retries and process restarts."""
        path = self.reports_dir / f"daily-{report_day}.json"
        if path.is_file():
            try:
                with path.open("r", encoding="utf-8") as stream:
                    report = json.load(stream)
                if (
                    isinstance(report, dict)
                    and report.get("schema_version") == 3
                    and report.get("date") == report_day
                    and all(
                        key in report
                        for key in ("activity", "groq", "acquisition", "product")
                    )
                ):
                    return report, path
            except (OSError, ValueError):
                logger.warning(
                    "daily_report.snapshot_read_failed | day=%s",
                    report_day,
                    exc_info=True,
                )
        report = self.build_report(report_day)
        return report, self.write_report_file(report)

    def claim_next(self, now: datetime) -> str | None:
        """Atomically claim the oldest pending report whose retry time has arrived."""
        now_text = now.astimezone(BOT_TZ).isoformat()
        with self._connection(write=True) as connection:
            row = connection.execute(
                """
                SELECT report_day, next_retry_at
                FROM runtime_daily_reports
                WHERE status = 'pending'
                ORDER BY report_day LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            retry_at = row["next_retry_at"]
            if retry_at is not None and retry_at > now_text:
                return None
            report_day = row["report_day"]
            connection.execute(
                """
                UPDATE runtime_daily_reports
                SET status = 'sending', attempts = attempts + 1
                WHERE report_day = ? AND status = 'pending'
                """,
                (report_day,),
            )
            return report_day

    def summary_sent(self, report_day: str) -> bool:
        """Return whether the summary was confirmed by Telegram for this report."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT summary_sent FROM runtime_daily_reports WHERE report_day = ?",
                (report_day,),
            ).fetchone()
        return bool(row and row["summary_sent"])

    def mark_summary_sent(self, report_day: str) -> None:
        """Persist summary delivery before attempting the JSON document."""
        with self._connection(write=True) as connection:
            cursor = connection.execute(
                """
                UPDATE runtime_daily_reports
                SET summary_sent = 1
                WHERE report_day = ? AND status = 'sending'
                """,
                (report_day,),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(
                    f"Daily report {report_day} is not in the sending state"
                )

    def finish(
        self,
        report_day: str,
        now: datetime,
        *,
        error: Exception | None = None,
    ) -> None:
        """Persist delivery success or schedule the next retry after five minutes."""
        with self._connection(write=True) as connection:
            if error is None:
                connection.execute(
                    """
                    UPDATE runtime_daily_reports
                    SET status = 'sent', sent_at = ?, next_retry_at = NULL,
                        last_error = NULL
                    WHERE report_day = ?
                    """,
                    (now.astimezone(BOT_TZ).isoformat(), report_day),
                )
            else:
                connection.execute(
                    """
                    UPDATE runtime_daily_reports
                    SET status = 'pending', next_retry_at = ?, last_error = ?
                    WHERE report_day = ?
                    """,
                    (
                        (
                            now.astimezone(BOT_TZ)
                            + timedelta(seconds=RETRY_INTERVAL_SECONDS)
                        ).isoformat(),
                        f"{type(error).__name__}: {str(error)[:200]}",
                        report_day,
                    ),
                )

    def rotate_files(self, today: date) -> None:
        """Remove sent JSON files older than the shared 90-day retention window."""
        cutoff = today - timedelta(days=DAILY_RETENTION_DAYS - 1)
        for path in self.reports_dir.glob("daily-*.json"):
            try:
                file_day = date.fromisoformat(path.stem.removeprefix("daily-"))
            except ValueError:
                continue
            if file_day >= cutoff:
                continue
            with self._connection() as connection:
                row = connection.execute(
                    "SELECT status FROM runtime_daily_reports WHERE report_day = ?",
                    (file_day.isoformat(),),
                ).fetchone()
            if row is not None and row["status"] != "sent":
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "daily_report.rotation_failed | day=%s",
                    file_day,
                    exc_info=True,
                )
