"""Typed outcomes for provider calls at the music subsystem boundary."""
from dataclasses import dataclass, field
from enum import StrEnum
import math
from typing import Generic, Mapping, TypeVar

T = TypeVar("T")

class ProviderStatus(StrEnum):
    """Distinguish successful results, absence, and provider degradation."""
    OK = "ok"
    PARTIAL = "partial"
    EMPTY = "empty"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    ERROR = "error"
    CANCELLED = "cancelled"

@dataclass(frozen=True, slots=True)
class ProviderOutcome(Generic[T]):
    """Immutable provider result; failures are never represented as empty."""
    provider: str
    status: ProviderStatus
    items: tuple[T, ...] = ()
    error_type: str | None = None
    retryable: bool = False
    retry_after_seconds: float | None = None
    duration_ms: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.provider.strip():
            raise ValueError("provider must not be empty")
        if self.status in (ProviderStatus.OK, ProviderStatus.PARTIAL) and not self.items:
            raise ValueError(f"{self.status.value} outcome must contain items")
        if self.status is ProviderStatus.EMPTY and self.items:
            raise ValueError("EMPTY outcome must not contain items")
        if self.status in (ProviderStatus.TIMEOUT, ProviderStatus.RATE_LIMITED,
                           ProviderStatus.ERROR, ProviderStatus.CANCELLED) and self.items:
            raise ValueError("failure outcome items must use PARTIAL status")
        if not math.isfinite(self.duration_ms) or self.duration_ms < 0:
            raise ValueError("duration_ms must be finite and non-negative")
        if self.retry_after_seconds is not None:
            if not math.isfinite(self.retry_after_seconds) or self.retry_after_seconds < 0:
                raise ValueError("retry_after_seconds must be finite and non-negative")
            if self.status is not ProviderStatus.RATE_LIMITED:
                raise ValueError("retry_after_seconds is only valid for rate limits")

    @classmethod
    def ok(cls, provider: str, items: tuple[T, ...] | list[T], *, duration_ms: float = 0.0,
           metadata: Mapping[str, object] | None = None) -> "ProviderOutcome[T]":
        """Build a successful outcome with at least one candidate."""
        return cls(provider, ProviderStatus.OK, tuple(items), duration_ms=duration_ms, metadata=metadata or {})

    @classmethod
    def partial(cls, provider: str, items: tuple[T, ...] | list[T], *, error_type: str | None = None,
                retryable: bool = False, duration_ms: float = 0.0,
                metadata: Mapping[str, object] | None = None) -> "ProviderOutcome[T]":
        """Build a degraded outcome that preserves already collected items."""
        return cls(provider, ProviderStatus.PARTIAL, tuple(items), error_type=error_type,
                   retryable=retryable, duration_ms=duration_ms, metadata=metadata or {})

    @classmethod
    def empty(cls, provider: str, *, duration_ms: float = 0.0) -> "ProviderOutcome[T]":
        """Build a completed search that genuinely found no candidates."""
        return cls(provider, ProviderStatus.EMPTY, duration_ms=duration_ms)

    @classmethod
    def failure(cls, provider: str, status: ProviderStatus, *, error_type: str | None = None,
                retryable: bool = False, retry_after_seconds: float | None = None,
                duration_ms: float = 0.0, metadata: Mapping[str, object] | None = None) -> "ProviderOutcome[T]":
        """Build a failure outcome without converting it into not-found."""
        if status in (ProviderStatus.OK, ProviderStatus.PARTIAL, ProviderStatus.EMPTY):
            raise ValueError("failure() requires a failure status")
        return cls(provider, status, error_type=error_type, retryable=retryable,
                   retry_after_seconds=retry_after_seconds, duration_ms=duration_ms, metadata=metadata or {})

    @classmethod
    def from_legacy_items(cls, provider: str, value: object) -> "ProviderOutcome[object]":
        """Adapt legacy list responses; malformed payloads remain explicit errors."""
        if not isinstance(value, (list, tuple)):
            return cls.failure(provider, ProviderStatus.ERROR, error_type="InvalidProviderPayload")
        items = tuple(value)
        return cls.ok(provider, items) if items else cls.empty(provider)
