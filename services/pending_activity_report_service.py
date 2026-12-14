"""Retryable Telegram delivery for downtime activity reports."""
from __future__ import annotations
import logging
import threading
from datetime import datetime
from pathlib import Path
from core.timezone_config import BOT_TZ
from presentation.telegram_delivery import _send_with_rate_limit_retry
from storage.pending_activity_report_store import (
    RETRY_INTERVAL_SECONDS, SQLitePendingActivityReportStore,
)
logger = logging.getLogger(__name__)

class PendingActivityReportService:
    """Persist reports before delivery and retry failures every five minutes."""
    def __init__(self, *, bot, database_path: str | Path, admin_chat_id, clock=None):
        self.bot = bot
        self.admin_chat_id = admin_chat_id
        self._clock = clock or (lambda: datetime.now(BOT_TZ))
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self.store = SQLitePendingActivityReportStore(database_path)

    def enqueue(self, report_id: str, chunks: list[str]) -> bool:
        """Persist a report and wake the worker when a new row is created."""
        if not self.admin_chat_id:
            raise RuntimeError("ADMIN_CHAT_ID is not configured")
        created = self.store.enqueue(report_id, chunks, self._clock())
        if created:
            self._wake_event.set()
            logger.info("pending_activity_report.created | report_id=%s | chunks=%s",
                        report_id, len(chunks))
        return created

    def start(self) -> None:
        """Start the single background delivery worker if it is not running."""
        if not self.admin_chat_id:
            logger.warning("pending_activity_report.worker_disabled | reason=no_admin_chat")
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run,
                name="neurovia-pending-activity-reports", daemon=True)
            self._thread.start()

    def stop(self) -> bool:
        """Request worker shutdown and report whether it stopped within the join timeout."""
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is None:
            return True
        self._thread.join(3.0)
        return not self._thread.is_alive()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            # stop() can set both events between the loop condition and clear().
            # Re-check after clear so the shutdown wake-up cannot be lost.
            if self._stop_event.is_set():
                break
            try:
                self.run_pending()
            except Exception:
                logger.exception("pending_activity_report.worker_failed")
            if self._stop_event.is_set():
                break
            self._wake_event.wait(RETRY_INTERVAL_SECONDS)

    def run_pending(self) -> int:
        """Deliver all currently due reports in creation order and return the count sent."""
        if not self.admin_chat_id:
            return 0
        delivered = 0
        while not self._stop_event.is_set():
            claimed = self.store.claim_next(self._clock())
            if claimed is None:
                break
            report_id, chunks = claimed
            try:
                for index, chunk in enumerate(chunks, start=1):
                    result = _send_with_rate_limit_retry(
                        lambda chunk=chunk: self.bot.send_message(self.admin_chat_id, chunk)
                    )
                    if result is None or getattr(result, "_neurovia_delivery_failed", False):
                        raise RuntimeError(f"Telegram did not confirm report chunk {index}")
                    if index < len(chunks):
                        self._stop_event.wait(3.1)
            except Exception as error:
                self.store.finish(report_id, self._clock(), error=error)
                logger.warning(
                    "pending_activity_report.delivery_failed | report_id=%s | "
                    "error=%s | retry_in_seconds=%s",
                    report_id, type(error).__name__, RETRY_INTERVAL_SECONDS,
                    exc_info=True)
                break
            self.store.finish(report_id, self._clock())
            logger.info("pending_activity_report.delivered | report_id=%s", report_id)
            delivered += 1
        return delivered
