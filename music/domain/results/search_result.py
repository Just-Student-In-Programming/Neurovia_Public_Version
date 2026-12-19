"""Typed search result separating confident matches from alternatives."""
from dataclasses import dataclass, field
from typing import Generic, TypeVar

from music.domain.results.provider_outcome import ProviderOutcome

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class SearchResult(Generic[T]):
    """Immutable result with explicit confidence tiers."""

    primary: tuple[T, ...] = ()
    alternatives: tuple[T, ...] = ()
    outcome: ProviderOutcome[T] | None = None
    metadata: dict[str, object] = field(default_factory=dict)

    @property
    def items(self) -> tuple[T, ...]:
        """Return all candidates without collapsing their confidence tiers."""
        return self.primary + self.alternatives
