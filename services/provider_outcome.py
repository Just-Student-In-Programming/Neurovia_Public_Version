"""Typed outcomes for calls to external music and lyrics providers."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class ProviderStatus(StrEnum):
    """Distinguishes valid empty searches from provider and runtime failures."""

    SUCCESS = "success"
    NOT_FOUND = "not_found"
    TRANSIENT_ERROR = "transient_error"
    CANCELLED = "cancelled"
    SYSTEM_ERROR = "system_error"


@dataclass(frozen=True, slots=True)
class ProviderOutcome:
    """Result of one provider operation, including unsuccessful outcomes."""

    provider: str
    status: ProviderStatus
    items: tuple[Any, ...] = ()
    error_type: str | None = None
    retryable: bool = False

    @classmethod
    def from_items(
        cls,
        provider: str,
        items: Any,
        *,
        status: ProviderStatus | None = None,
        error_type: str | None = None,
        retryable: bool = False,
    ) -> "ProviderOutcome":
        """Adapt a legacy list response without treating invalid payloads as empty."""
        if not isinstance(items, (list, tuple)):
            return cls(
                provider=provider,
                status=ProviderStatus.SYSTEM_ERROR,
                error_type=error_type or "InvalidProviderPayload",
            )
        normalized = tuple(items)
        resolved_status = status or (
            ProviderStatus.SUCCESS if normalized else ProviderStatus.NOT_FOUND
        )
        return cls(
            provider=provider,
            status=resolved_status,
            items=normalized,
            error_type=error_type,
            retryable=retryable,
        )
