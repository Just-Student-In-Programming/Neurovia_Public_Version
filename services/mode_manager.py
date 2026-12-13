"""Thread-safe, expiring storage for per-chat interaction modes."""

import threading
import time
import uuid

from dataclasses import dataclass
from typing import Hashable


@dataclass
class _ModeState:
    mode: str
    session_id: str
    last_activity: float


class ModeManager:
    """Store chat modes with a sliding inactivity timeout.

    Expiration is checked lazily on access, so the bot does not need one timer
    thread per chat. The mapping-like methods preserve the previous dict API.
    """

    # Keep this allowlist aligned with MUSIC_PROMPTS and music callback actions.
    # Lyrics and continuation modes resolve LRCLIB records; read position stays in handler RAM.
    SUPPORTED_MODES = frozenset({"continue", "lyrics", "search"})

    def __init__(self, ttl_seconds: int = 30 * 60, clock=time.monotonic):
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._lock = threading.RLock()
        self._states: dict[Hashable, _ModeState] = {}

    def _purge_expired(self, now: float) -> None:
        """Remove expired chat modes using the monotonic clock."""
        expired = [
            chat_id
            for chat_id, entry in self._states.items()
            if now - entry.last_activity >= self._ttl_seconds
        ]
        for chat_id in expired:
            self._states.pop(chat_id, None)

    def _active_entry(self, chat_id: Hashable) -> _ModeState | None:
        """Return a live mode entry after applying TTL expiration."""
        entry = self._states.get(chat_id)
        if entry is None:
            return None

        now = self._clock()
        if now - entry.last_activity >= self._ttl_seconds:
            self._states.pop(chat_id, None)
            return None

        entry.last_activity = now
        return entry

    def set(self, chat_id: Hashable, mode: str) -> str:
        """Replace the chat mode and refresh its expiration and session identity."""
        if mode not in self.SUPPORTED_MODES:
            raise ValueError(f"Unsupported interaction mode: {mode}")

        session_id = uuid.uuid4().hex[:8]
        with self._lock:
            now = self._clock()
            self._purge_expired(now)
            self._states[chat_id] = _ModeState(
                mode=mode,
                session_id=session_id,
                last_activity=now,
            )
        return session_id

    def get(self, chat_id: Hashable, default=None):
        """Return the active mode for a chat, or default when no mode exists."""
        with self._lock:
            entry = self._active_entry(chat_id)
            return entry.mode if entry is not None else default

    def get_session_id(self, chat_id: Hashable) -> str | None:
        """Return the active session identifier for a chat, if present."""
        with self._lock:
            entry = self._active_entry(chat_id)
            return entry.session_id if entry is not None else None

    def pop(self, chat_id: Hashable, default=None):
        """Remove a chat mode and return its previous value, if present."""
        with self._lock:
            entry = self._active_entry(chat_id)
            if entry is None:
                return default
            self._states.pop(chat_id, None)
            return entry.mode

    def pop_chat(self, chat_id: int) -> int:
        """Remove every scoped mode belonging to a chat."""
        with self._lock:
            keys = [
                key for key in self._states
                if key == chat_id or (
                    isinstance(key, tuple) and len(key) >= 1 and key[0] == chat_id
                )
            ]
            for key in keys:
                self._states.pop(key, None)
            return len(keys)

    def clear(self) -> None:
        """Remove all tracked chat modes and their session identifiers."""
        with self._lock:
            self._states.clear()

    def __setitem__(self, chat_id: Hashable, mode: str) -> None:
        self.set(chat_id, mode)

    def __getitem__(self, chat_id: Hashable) -> str:
        value = self.get(chat_id)
        if value is None:
            raise KeyError(chat_id)
        return value

    def __contains__(self, chat_id: Hashable) -> bool:
        with self._lock:
            return self._active_entry(chat_id) is not None

    def __len__(self) -> int:
        with self._lock:
            # Introspection must not refresh every mode's sliding TTL.
            self._purge_expired(self._clock())
            return len(self._states)
