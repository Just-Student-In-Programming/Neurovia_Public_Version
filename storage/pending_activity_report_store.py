"""SQLite outbox for downtime activity reports."""
from __future__ import annotations
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from core.timezone_config import BOT_TZ
from storage.sqlite_connection import connect_database

RETRY_INTERVAL_SECONDS = 300

class SQLitePendingActivityReportStore:
    """Persist report chunks until Telegram delivery is confirmed."""
    def __init__(self, database_path: str | Path) -> None:
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection(write=True) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS runtime_pending_activity_reports (
                    report_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending','sending','sent')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, next_retry_at TEXT,
                    sent_at TEXT, last_error TEXT
                )
            """)
            db.execute("""
                UPDATE runtime_pending_activity_reports
                SET status='pending', next_retry_at=NULL WHERE status='sending'
            """)

    @contextmanager
    def _connection(self, *, write=False):
        db = connect_database(self.database_path, timeout=5.0,
                              isolation_level="DEFERRED", row_factory=sqlite3.Row)
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
        except Exception:
            if write:
                db.rollback()
            raise
        finally:
            db.close()

    def enqueue(self, report_id: str, chunks: list[str], now: datetime) -> bool:
        """Insert a report once; return whether this call created the outbox row."""
        with self._connection(write=True) as db:
            cursor = db.execute("""
                INSERT OR IGNORE INTO runtime_pending_activity_reports
                    (report_id,payload,created_at) VALUES (?,?,?)
            """, (report_id, json.dumps(chunks, ensure_ascii=False),
                  now.astimezone(BOT_TZ).isoformat()))
            return cursor.rowcount == 1

    def claim_next(self, now: datetime):
        """Atomically claim the oldest due report and return its ID and chunks."""
        now_text = now.astimezone(BOT_TZ).isoformat()
        with self._connection(write=True) as db:
            row = db.execute("""
                SELECT report_id,payload,next_retry_at
                FROM runtime_pending_activity_reports
                WHERE status='pending' ORDER BY created_at,report_id LIMIT 1
            """).fetchone()
            if row is None or (row["next_retry_at"] and row["next_retry_at"] > now_text):
                return None
            db.execute("""
                UPDATE runtime_pending_activity_reports
                SET status='sending',attempts=attempts+1
                WHERE report_id=? AND status='pending'
            """, (row["report_id"],))
            return row["report_id"], json.loads(row["payload"])

    def finish(self, report_id: str, now: datetime, error=None) -> None:
        """Mark a report sent or return it to pending with the five-minute retry time."""
        with self._connection(write=True) as db:
            if error is None:
                db.execute("""
                    UPDATE runtime_pending_activity_reports
                    SET status='sent',sent_at=?,next_retry_at=NULL,last_error=NULL
                    WHERE report_id=?
                """, (now.astimezone(BOT_TZ).isoformat(), report_id))
            else:
                retry_at = (now.astimezone(BOT_TZ) +
                            timedelta(seconds=RETRY_INTERVAL_SECONDS)).isoformat()
                db.execute("""
                    UPDATE runtime_pending_activity_reports
                    SET status='pending',next_retry_at=?,last_error=?
                    WHERE report_id=?
                """, (retry_at, f"{type(error).__name__}: {str(error)[:200]}", report_id))
