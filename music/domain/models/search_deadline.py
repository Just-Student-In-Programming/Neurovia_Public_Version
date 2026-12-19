"""Monotonic deadline shared by one search stage and its provider calls."""
from dataclasses import dataclass
import math
import time

@dataclass(frozen=True, slots=True)
class SearchDeadline:
    """Absolute monotonic deadline safe to pass across worker boundaries."""
    expires_at: float

    def __post_init__(self) -> None:
        if not math.isfinite(self.expires_at):
            raise ValueError("expires_at must be finite")

    @classmethod
    def after(cls, timeout_seconds: float, *, now: float | None = None) -> "SearchDeadline":
        """Create a deadline from a positive duration."""
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be finite and positive")
        return cls((time.monotonic() if now is None else now) + timeout_seconds)

    def remaining_seconds(self, *, now: float | None = None) -> float:
        """Return non-negative time remaining."""
        return max(0.0, self.expires_at - (time.monotonic() if now is None else now))

    def expired(self, *, now: float | None = None) -> bool:
        """Whether the deadline has elapsed."""
        return self.remaining_seconds(now=now) <= 0

    def child(self, timeout_seconds: float, *, now: float | None = None) -> "SearchDeadline":
        """Create a provider deadline capped by the stage deadline."""
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be finite and positive")
        current = time.monotonic() if now is None else now
        return SearchDeadline(min(self.expires_at, current + timeout_seconds))
