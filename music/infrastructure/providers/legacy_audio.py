"""Adapter from current synchronous MusicService providers to AudioProvider."""
import time
from threading import Event
from typing import Callable

from music.domain.models.audio_candidate import AudioCandidate
from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus

class LegacyAudioSearchProvider:
    """Expose one legacy provider method through the new typed audio port."""
    def __init__(self, provider_name: str, search_method: Callable, invoke_outcome: Callable) -> None:
        self._provider_name = provider_name
        self._search_method = search_method
        self._invoke_outcome = invoke_outcome

    @property
    def provider_name(self) -> str:
        """Return the stable provider name."""
        return self._provider_name

    def search(self, query: str, *, limit: int, deadline: SearchDeadline,
               cancel_event: Event | None = None) -> ProviderOutcome[AudioCandidate]:
        """Call the legacy provider and preserve its failure classification."""
        started = time.monotonic()
        if deadline.expired():
            return ProviderOutcome.failure(self.provider_name, ProviderStatus.TIMEOUT,
                                           error_type="DeadlineExpiredBeforeStart")
        if cancel_event is not None and cancel_event.is_set():
            return ProviderOutcome.failure(self.provider_name, ProviderStatus.CANCELLED,
                                           error_type="SearchCancelled")
        legacy = self._invoke_outcome(self.provider_name, self._search_method, query, limit,
                                      cancel_event=cancel_event)
        status_value = getattr(getattr(legacy, "status", None), "value", "")
        raw_items = getattr(legacy, "items", ())
        candidates = tuple(c for item in raw_items if isinstance(item, dict)
                           and (c := AudioCandidate.from_legacy_dict(item, provider=self.provider_name)) is not None)
        duration = (time.monotonic() - started) * 1000
        if candidates:
            status = ProviderStatus.OK if status_value == "success" else ProviderStatus.PARTIAL
            return ProviderOutcome(provider=self.provider_name, status=status, items=candidates,
                                   error_type=getattr(legacy, "error_type", None),
                                   retryable=bool(getattr(legacy, "retryable", False)), duration_ms=duration)
        if status_value == "not_found":
            return ProviderOutcome.empty(self.provider_name, duration_ms=duration)
        if status_value == "cancelled":
            return ProviderOutcome.failure(self.provider_name, ProviderStatus.CANCELLED,
                                           error_type=getattr(legacy, "error_type", None), duration_ms=duration)
        error_type = getattr(legacy, "error_type", None)
        normalized = str(error_type or "").casefold()
        status = (ProviderStatus.RATE_LIMITED if "rate" in normalized or "429" in normalized
                  else ProviderStatus.TIMEOUT if "timeout" in normalized
                  else ProviderStatus.ERROR)
        return ProviderOutcome.failure(self.provider_name, status,
                                       error_type=error_type or status_value or "ProviderFailure",
                                       retryable=bool(getattr(legacy, "retryable", False)), duration_ms=duration)
