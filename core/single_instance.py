"""Межпроцессные блокировки файлов для единственного экземпляра Neurovia и координации запуска."""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import IO


logger = logging.getLogger(__name__)


_local_locks_guard = threading.Lock()
_local_locks: dict[str, threading.Lock] = {}


def _local_lock_for(path: Path) -> threading.Lock:
    key = os.path.normcase(str(path.resolve()))
    with _local_locks_guard:
        return _local_locks.setdefault(key, threading.Lock())


class SingleInstanceLock:
    """Удерживает системную блокировку диапазона файла на протяжении жизни владельца."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._stream: IO[bytes] | None = None
        self._locked = False
        self._local_lock = _local_lock_for(self.path)

    def acquire(self) -> bool:
        """Пытается без ожидания захватить локальную и системную блокировки файла."""
        if self._locked:
            return True
        if not self._local_lock.acquire(blocking=False):
            return False
        stream = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            stream = self.path.open("a+b")
            if self.path.stat().st_size == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError):
            if stream is not None:
                stream.close()
            self._local_lock.release()
            return False
        self._stream = stream
        self._locked = True
        return True

    def release(self) -> None:
        """Освобождает системную блокировку, файловый дескриптор и локальный замок."""
        stream = self._stream
        self._stream = None
        if stream is None:
            self._locked = False
            return
        try:
            try:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            except OSError:
                logger.warning(
                    "single_instance.unlock_failed | path=%s",
                    self.path,
                    exc_info=True,
                )
        finally:
            try:
                stream.close()
            except OSError:
                logger.warning(
                    "single_instance.close_failed | path=%s",
                    self.path,
                    exc_info=True,
                )
            finally:
                self._locked = False
                self._local_lock.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.release()
