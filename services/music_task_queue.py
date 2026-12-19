"""Bounded, fair worker queue for music operations."""

from __future__ import annotations

import contextvars
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable


logger = logging.getLogger("music.queue")


@dataclass
class _Task:
    owner_id: int
    session: object
    name: str
    target: Callable[[], None]
    context: contextvars.Context
    on_start: Callable[[], None] | None = None
    on_finish: Callable[[], None] | None = None


class MusicTaskQueue:
    """Run a bounded number of music tasks with FIFO fairness per user."""

    def __init__(
        self,
        *,
        max_workers: int = 8,
        max_pending: int = 100,
        acquire_slot: Callable[[int], bool] | None = None,
        release_slot: Callable[[int], None] | None = None,
    ) -> None:
        if max_workers < 1 or max_pending < 1:
            raise ValueError("Music queue limits must be positive")
        if (acquire_slot is None) != (release_slot is None):
            raise ValueError("acquire_slot and release_slot must be provided together")

        self.max_workers = max_workers
        self.max_pending = max_pending
        self._acquire_slot = acquire_slot
        self._release_slot = release_slot
        self._condition = threading.Condition()
        self._queue: deque[_Task] = deque()
        self._dispatching: dict[int, _Task] = {}
        self._pending_owners: set[int] = set()
        self._active_owners: set[int] = set()
        self._last_owner: int | None = None
        self._workers: set[threading.Thread] = set()
        self._dispatcher: threading.Thread | None = None
        self._shutdown = False

    def submit(
        self,
        owner_id: int,
        session: object,
        target: Callable[[], None],
        *,
        name: str,
        on_start: Callable[[], None] | None = None,
        on_finish: Callable[[], None] | None = None,
    ) -> tuple[bool, str, int]:
        """Queue one task; at most one task per user may wait at a time."""
        if not isinstance(owner_id, int) or isinstance(owner_id, bool) or owner_id <= 0:
            raise ValueError("owner_id must be a positive integer")
        if not callable(target):
            raise TypeError("target must be callable")

        task = _Task(
            owner_id=owner_id,
            session=session,
            name=name,
            target=target,
            context=contextvars.copy_context(),
            on_start=on_start,
            on_finish=on_finish,
        )
        with self._condition:
            if self._shutdown:
                return False, "shutdown", 0
            if owner_id in self._pending_owners:
                return False, "user_pending", len(self._queue) + len(self._dispatching)
            pending = len(self._queue) + len(self._dispatching)
            if pending >= self.max_pending:
                return False, "queue_full", pending

            self._queue.append(task)
            self._pending_owners.add(owner_id)
            if self._dispatcher is None:
                dispatcher = threading.Thread(
                    target=self._dispatch_loop,
                    name="music-queue-dispatcher",
                    daemon=True,
                )
                self._dispatcher = dispatcher
                try:
                    dispatcher.start()
                except Exception:
                    self._dispatcher = None
                    self._queue.pop()
                    self._pending_owners.discard(owner_id)
                    logger.exception("Could not start music queue dispatcher.")
                    return False, "dispatcher_error", 0
            position = len(self._queue) + len(self._dispatching)
            self._condition.notify_all()
            return True, "queued", position

    def cancel_session(self, session: object) -> int:
        """Remove waiting tasks belonging to a cancelled session."""
        with self._condition:
            kept = deque()
            removed = 0
            removed_owners: set[int] = set()
            for task in self._queue:
                if task.session is session:
                    removed += 1
                    removed_owners.add(task.owner_id)
                else:
                    kept.append(task)
            self._queue = kept

            for owner_id in removed_owners:
                if (
                    owner_id not in self._dispatching
                    and not any(task.owner_id == owner_id for task in self._queue)
                ):
                    self._pending_owners.discard(owner_id)

            self._condition.notify_all()
            return removed

    def begin_shutdown(self) -> None:
        """Reject new work, discard queued tasks and let active tasks observe cancellation."""
        with self._condition:
            self._shutdown = True
            self._queue.clear()
            self._pending_owners.difference_update(
                owner_id
                for owner_id in tuple(self._pending_owners)
                if owner_id not in self._dispatching
            )
            self._condition.notify_all()

    def wait_for_shutdown(self, wait_timeout: float = 5.0) -> bool:
        """Join dispatcher and active workers; report whether every thread stopped."""
        deadline = time.monotonic() + max(0.0, float(wait_timeout))
        current = threading.current_thread()

        while True:
            with self._condition:
                dispatcher = self._dispatcher
                workers = tuple(self._workers)

            for worker in workers:
                if worker is not current and worker.is_alive():
                    worker.join(timeout=max(0.0, deadline - time.monotonic()))
            if dispatcher is not None and dispatcher is not current and dispatcher.is_alive():
                dispatcher.join(timeout=max(0.0, deadline - time.monotonic()))

            with self._condition:
                active_workers = tuple(
                    worker for worker in self._workers if worker.is_alive()
                )
                dispatcher_alive = (
                    self._dispatcher is not None and self._dispatcher.is_alive()
                )
                complete = (
                    not active_workers
                    and not self._dispatching
                    and not self._queue
                    and not dispatcher_alive
                )
                if complete:
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(timeout=min(0.05, remaining))

        with self._condition:
            active_count = sum(worker.is_alive() for worker in self._workers)
            dispatching_count = len(self._dispatching)
            dispatcher_alive = bool(
                self._dispatcher is not None and self._dispatcher.is_alive()
            )
        logger.error(
            "Music queue shutdown incomplete | workers=%s dispatching=%s dispatcher_alive=%s",
            active_count, dispatching_count, dispatcher_alive,
        )
        return False

    def shutdown(self, wait_timeout: float = 5.0) -> bool:
        """Stop accepting work and wait for the dispatcher and every active worker."""
        self.begin_shutdown()
        return self.wait_for_shutdown(wait_timeout)

    @property
    def pending_count(self) -> int:
        """Return the number of queued and dispatching tasks."""
        with self._condition:
            return len(self._queue) + len(self._dispatching)

    @property
    def active_count(self) -> int:
        """Return the number of worker threads currently tracked."""
        with self._condition:
            return len(self._workers)

    def _dispatch_loop(self) -> None:
        """Dispatch queued tasks fairly while respecting worker capacity and cancellation."""
        while True:
            task = None
            with self._condition:
                while task is None:
                    if not self._queue and not self._dispatching and not self._workers:
                        if self._shutdown:
                            return
                        # Do not keep one idle dispatcher thread per bot/test
                        # registration. A later submit starts a fresh one.
                        self._dispatcher = None
                        return
                    if len(self._workers) < self.max_workers and self._queue:
                        for _ in range(len(self._queue)):
                            candidate = self._queue.popleft()
                            if candidate.owner_id in self._active_owners:
                                self._queue.append(candidate)
                                continue
                            another_user_waiting = any(
                                queued.owner_id != candidate.owner_id
                                and queued.owner_id not in self._active_owners
                                for queued in self._queue
                            )
                            if (
                                candidate.owner_id == self._last_owner
                                and another_user_waiting
                            ):
                                self._queue.append(candidate)
                                continue
                            task = candidate
                            self._dispatching[task.owner_id] = task
                            break
                    if task is None:
                        self._condition.wait(timeout=0.25 if self._queue else None)

            cancel_event = getattr(task.session, "cancel_event", None)
            if cancel_event is not None and cancel_event.is_set():
                self._finish_dispatch(task, acquired=False, start_worker=False)
                continue

            acquired = False
            try:
                acquired = self._acquire_slot(task.owner_id) if self._acquire_slot else True
            except Exception:
                logger.exception("Could not reserve a music worker slot.")
            if not acquired:
                with self._condition:
                    self._dispatching.pop(task.owner_id, None)
                    if (
                        not self._shutdown
                        and (cancel_event is None or not cancel_event.is_set())
                    ):
                        self._queue.append(task)
                    else:
                        self._pending_owners.discard(task.owner_id)
                    # If another user is waiting, try that user before
                    # sleeping on a slot held by unrelated work.
                    self._condition.wait(
                        timeout=0.05 if len(self._queue) > 1 else 0.25
                    )
                continue

            self._finish_dispatch(task, acquired=True, start_worker=True)

    def _finish_dispatch(
        self,
        task: _Task,
        *,
        acquired: bool,
        start_worker: bool,
    ) -> None:
        """Atomically move a dispatched task to a worker or release its reserved slot."""
        release_reserved_slot = acquired
        cancel_event = getattr(task.session, "cancel_event", None)
        with self._condition:
            self._dispatching.pop(task.owner_id, None)
            if (
                not start_worker
                or self._shutdown
                or (cancel_event is not None and cancel_event.is_set())
            ):
                self._pending_owners.discard(task.owner_id)
            else:
                self._pending_owners.discard(task.owner_id)
                self._active_owners.add(task.owner_id)
                worker = threading.Thread(
                    target=self._run_task,
                    args=(task,),
                    daemon=True,
                    name=task.name,
                )
                self._workers.add(worker)
                try:
                    worker.start()
                    release_reserved_slot = False
                except Exception:
                    self._workers.discard(worker)
                    self._active_owners.discard(task.owner_id)
                    logger.exception("Could not start music worker %s.", task.name)
            self._condition.notify_all()

        if release_reserved_slot and self._release_slot is not None:
            try:
                self._release_slot(task.owner_id)
            except Exception:
                logger.exception("Could not release reserved music worker slot.")

    def _run_task(self, task: _Task) -> None:
        """Run the task inside its captured context and release all owner and worker resources."""
        try:
            # Cancellation may race with the dispatcher's final state check.
            # Older/custom session implementations may not expose an event.
            cancel_event = getattr(task.session, "cancel_event", None)
            if cancel_event is not None and cancel_event.is_set():
                return
            if task.on_start is not None:
                task.on_start()
            if cancel_event is None or not cancel_event.is_set():
                task.context.run(task.target)
        except Exception:
            logger.exception("Unhandled error in music worker %s.", task.name)
        finally:
            if task.on_finish is not None:
                try:
                    task.on_finish()
                except Exception:
                    logger.exception("Music worker cleanup failed for %s.", task.name)
            if self._release_slot is not None:
                try:
                    self._release_slot(task.owner_id)
                except Exception:
                    logger.exception("Could not release music worker slot.")
            with self._condition:
                self._workers.discard(threading.current_thread())
                self._active_owners.discard(task.owner_id)
                self._last_owner = task.owner_id
                self._condition.notify_all()
