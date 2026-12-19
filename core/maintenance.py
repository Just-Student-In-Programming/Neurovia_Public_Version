"""Хранит режим обслуживания и lifecycle worker-ы фонового обслуживания."""

import logging
import math
import threading
from collections.abc import Callable
from threading import RLock
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_lock = RLock()
_enabled = False
_started_at = None


def set_maintenance_mode(enabled: bool) -> dict:
    """Включает или отключает режим обслуживания и возвращает обновлённое состояние."""
    global _enabled, _started_at
    with _lock:
        enabled = bool(enabled)
        if enabled and not _enabled:
            _started_at = datetime.now(timezone.utc).isoformat()
        elif not enabled:
            _started_at = None
        _enabled = enabled
        return {"enabled": _enabled, "started_at": _started_at}


def get_maintenance_state() -> dict:
    """Возвращает текущее состояние режима обслуживания."""
    with _lock:
        return {"enabled": _enabled, "started_at": _started_at}


class PeriodicMaintenanceWorker:
    """Runs one maintenance callback periodically under application lifecycle control."""

    def __init__(
        self,
        callback: Callable[[], bool | None],
        *,
        interval_seconds: float = 15 * 60,
        name: str = "periodic-maintenance",
    ) -> None:
        if not callable(callback):
            raise TypeError("callback must be callable")
        if (
            not isinstance(interval_seconds, (int, float))
            or isinstance(interval_seconds, bool)
            or not math.isfinite(interval_seconds)
            or interval_seconds <= 0
        ):
            raise ValueError("interval_seconds must be a finite positive number")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must not be empty")

        self._callback = callback
        self._interval_seconds = float(interval_seconds)
        self._name = name
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        """Start the single worker; return False when it is already running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run,
                name=self._name,
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self, timeout: float = 5.0) -> bool:
        """Stop the worker and report whether its callback finished before timeout."""
        if (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            raise ValueError("timeout must be a finite non-negative number")
        with self._lock:
            self._stop_event.set()
            thread = self._thread
        if thread is None:
            return True
        if thread is threading.current_thread():
            return False
        thread.join(timeout)
        stopped = not thread.is_alive()
        if stopped:
            with self._lock:
                if self._thread is thread:
                    self._thread = None
        return stopped

    def _run(self) -> None:
        while not self._stop_event.wait(self._interval_seconds):
            try:
                self._callback()
            except Exception:
                logger.exception(
                    "maintenance.worker_failed | worker=%s",
                    self._name,
                )
