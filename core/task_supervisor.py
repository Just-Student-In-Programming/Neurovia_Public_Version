"""Tracks background futures and coordinates their bounded shutdown."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, wait
from typing import TypeVar

logger = logging.getLogger(__name__)
T = TypeVar("T")


class TaskSupervisor:
    """Owns submitted Future lifetimes across services without owning their executors.

    Executors retain their existing worker limits and provider-specific admission
    controls. The supervisor only tracks submitted work, rejects late submissions
    during shutdown, cancels queued futures, and waits for running work to finish.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._futures: set[Future] = set()
        self._accepting = True
        self._shutdown_deadline: float | None = None

    def submit(self, executor, function, *args, **kwargs) -> Future[T]:
        """Submit and register work atomically against the shutdown admission gate."""
        with self._lock:
            if not self._accepting:
                future: Future[T] = Future()
                future.cancel()
                return future
            future = executor.submit(function, *args, **kwargs)
            self._futures.add(future)

        future.add_done_callback(self._discard)
        return future

    def track(self, future: Future[T]) -> Future[T]:
        """Register a future and remove it atomically when it completes."""
        with self._lock:
            self._futures.add(future)
            accepting = self._accepting

        future.add_done_callback(self._discard)
        if not accepting:
            # A running Future cannot be force-stopped; cancellation only removes
            # work that has not started, while wait_for_shutdown observes the rest.
            future.cancel()
        return future

    def _discard(self, future: Future) -> None:
        with self._lock:
            self._futures.discard(future)

    def begin_shutdown(self, timeout: float) -> None:
        """Stop admission and establish one monotonic deadline for all waiters."""
        normalized_timeout = max(0.0, float(timeout))
        with self._lock:
            if self._shutdown_deadline is None:
                self._accepting = False
                self._shutdown_deadline = time.monotonic() + normalized_timeout
            futures = tuple(self._futures)

        for future in futures:
            future.cancel()

    @property
    def remaining(self) -> float:
        """Return the remaining shared shutdown budget, or zero before shutdown."""
        with self._lock:
            deadline = self._shutdown_deadline
        if deadline is None:
            return 0.0
        return max(0.0, deadline - time.monotonic())

    @property
    def pending_count(self) -> int:
        """Return the number of tracked futures that have not completed."""
        with self._lock:
            return sum(not future.done() for future in self._futures)

    def wait_for_shutdown(self) -> bool:
        """Wait only until the shared deadline; never pretend running threads stopped."""
        with self._lock:
            futures = tuple(self._futures)
            deadline = self._shutdown_deadline
        if deadline is None:
            raise RuntimeError("begin_shutdown() must be called before waiting")
        if futures:
            wait(futures, timeout=max(0.0, deadline - time.monotonic()))
        with self._lock:
            # wait() observes Future completion before done callbacks necessarily
            # finish; count state, not callback bookkeeping, to avoid false timeouts.
            pending_futures = {
                future for future in self._futures if not future.done()
            }
            self._futures.intersection_update(pending_futures)
            pending = len(pending_futures)
        if pending:
            logger.error(
                "Background task shutdown incomplete | pending_futures=%s",
                pending,
            )
            return False
        return True

    def shutdown(self, timeout: float) -> bool:
        """Stop admission, cancel queued work, and wait within one time budget."""
        self.begin_shutdown(timeout)
        return self.wait_for_shutdown()
