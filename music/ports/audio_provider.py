"""Port for independent audio catalogue search providers."""
from threading import Event
from typing import Protocol
from music.domain.models.audio_candidate import AudioCandidate
from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderOutcome

class AudioProvider(Protocol):
    """Search one catalogue and return a typed outcome before its deadline."""
    @property
    def provider_name(self) -> str:
        """Stable provider identifier used for logs and policy."""
    def search(self, query: str, *, limit: int, deadline: SearchDeadline,
               cancel_event: Event | None = None) -> ProviderOutcome[AudioCandidate]:
        """Return candidates or an explicit empty/degraded outcome."""
