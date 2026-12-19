"""Deadline-bounded fan-out for independent audio search providers."""
from concurrent.futures import FIRST_COMPLETED, Future, wait
import logging
import time
from collections.abc import Callable, Sequence
from threading import Event

from music.domain.models.audio_candidate import AudioCandidate
from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus
from music.ports.audio_provider import AudioProvider

logger = logging.getLogger("music.search")

class AudioDiscovery:
    """Run providers independently and retain every completed provider result."""
    def __init__(self, submit: Callable[..., Future], *, per_provider_timeout_seconds: float) -> None:
        if per_provider_timeout_seconds <= 0:
            raise ValueError("per_provider_timeout_seconds must be positive")
        self._submit = submit
        self._per_provider_timeout_seconds = per_provider_timeout_seconds

    def search(self, query: str, providers: Sequence[AudioProvider], *, limit: int,
               deadline: SearchDeadline, cancel_event: Event | None = None) -> ProviderOutcome[AudioCandidate]:
        """Collect results until each provider or the shared stage deadline."""
        started = time.monotonic()
        futures: dict[Future, tuple[AudioProvider, SearchDeadline, float, Event]] = {}
        outcomes: dict[str, ProviderOutcome[AudioCandidate]] = {}
        for provider in providers:
            submitted_at = time.monotonic()
            stage_remaining = deadline.remaining_seconds(now=submitted_at)
            if stage_remaining <= 0:
                outcomes[provider.provider_name] = ProviderOutcome.failure(
                    provider.provider_name, ProviderStatus.TIMEOUT,
                    error_type="StageDeadlineExpiredBeforeSubmit",
                )
                continue
            # Keep each provider deadline strictly inside the shared stage budget,
            # including when the orchestrator itself starts with little time left.
            provider_budget = min(self._per_provider_timeout_seconds, stage_remaining * 0.9)
            provider_deadline = deadline.child(provider_budget, now=submitted_at)
            provider_cancel = Event()
            try:
                future = self._submit(provider.search, query, limit=limit,
                                      deadline=provider_deadline, cancel_event=provider_cancel)
                futures[future] = (provider, provider_deadline, submitted_at, provider_cancel)
            except Exception as exc:
                outcomes[provider.provider_name] = ProviderOutcome.failure(
                    provider.provider_name, ProviderStatus.ERROR, error_type=type(exc).__name__)

        pending = set(futures)
        while pending:
            if cancel_event is not None and cancel_event.is_set():
                for future in pending:
                    futures[future][3].set()
                    future.cancel()
                    provider = futures[future][0]
                    outcomes[provider.provider_name] = ProviderOutcome.failure(
                        provider.provider_name, ProviderStatus.CANCELLED, error_type="SearchCancelled")
                break
            now = time.monotonic()
            for future in tuple(pending):
                provider, provider_deadline, submitted_at, provider_cancel = futures[future]
                if future.done():
                    pending.remove(future)
                    outcomes[provider.provider_name] = self._read_outcome(
                        future, provider.provider_name, submitted_at)
                elif provider_deadline.expired(now=now) or deadline.expired(now=now):
                    pending.remove(future)
                    provider_cancel.set()
                    future.cancel()
                    outcomes[provider.provider_name] = ProviderOutcome.failure(
                        provider.provider_name, ProviderStatus.TIMEOUT,
                        error_type="ProviderDeadlineExceeded", retryable=True,
                        duration_ms=(now - submitted_at) * 1000)
            if pending:
                next_expiry = min([deadline.expires_at] + [futures[f][1].expires_at for f in pending])
                timeout = max(0.0, next_expiry - time.monotonic())
                if cancel_event is not None:
                    timeout = min(timeout, 0.1)
                if timeout:
                    wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)

        ordered = [outcomes[p.provider_name] for p in providers if p.provider_name in outcomes]
        candidates: list[AudioCandidate] = []
        seen: set[str] = set()
        for outcome in ordered:
            for candidate in outcome.items:
                if candidate.url and candidate.url not in seen:
                    seen.add(candidate.url)
                    candidates.append(candidate)
        degraded = any(o.status in {ProviderStatus.PARTIAL, ProviderStatus.TIMEOUT,
                                    ProviderStatus.RATE_LIMITED, ProviderStatus.ERROR,
                                    ProviderStatus.CANCELLED} for o in ordered)
        if candidates:
            status = ProviderStatus.PARTIAL if degraded else ProviderStatus.OK
        elif any(o.status is ProviderStatus.TIMEOUT for o in ordered):
            status = ProviderStatus.TIMEOUT
        elif any(o.status is ProviderStatus.RATE_LIMITED for o in ordered):
            status = ProviderStatus.RATE_LIMITED
        elif any(o.status is ProviderStatus.ERROR for o in ordered):
            status = ProviderStatus.ERROR
        elif any(o.status is ProviderStatus.CANCELLED for o in ordered):
            status = ProviderStatus.CANCELLED
        else:
            status = ProviderStatus.EMPTY
        provider_meta = tuple({"provider": o.provider, "outcome": o.status.value,
                               "duration_ms": round(o.duration_ms, 1),
                               "candidates_count": len(o.items), "error_type": o.error_type}
                              for o in ordered)
        duration_ms = (time.monotonic() - started) * 1000
        for outcome in ordered:
            logger.info("[MUSIC][AUDIO][PROVIDER] provider=%s outcome=%s duration_ms=%.1f candidates_count=%s",
                        outcome.provider, outcome.status.value, outcome.duration_ms, len(outcome.items))
            if outcome.status in {ProviderStatus.TIMEOUT, ProviderStatus.RATE_LIMITED, ProviderStatus.ERROR}:
                logger.warning("[MUSIC][AUDIO][PROVIDER_DEGRADED] provider=%s outcome=%s error_type=%s",
                               outcome.provider, outcome.status.value, outcome.error_type or "none")
        logger.info("[MUSIC][AUDIO][DISCOVERY_COMPLETE] outcome=%s candidates=%s partial_degraded=%s duration_ms=%.1f",
                    status.value, len(candidates), degraded, duration_ms)
        return ProviderOutcome(provider="audio-discovery", status=status,
                               items=tuple(candidates) if status in (ProviderStatus.OK, ProviderStatus.PARTIAL) else (),
                               duration_ms=duration_ms,
                               metadata={"providers": provider_meta, "partial_degraded": degraded})

    @staticmethod
    def _read_outcome(future: Future, provider_name: str, submitted_at: float) -> ProviderOutcome[AudioCandidate]:
        """Normalize a provider Future without converting exceptions to empty."""
        duration_ms = (time.monotonic() - submitted_at) * 1000
        try:
            outcome = future.result()
        except Exception as exc:
            return ProviderOutcome.failure(provider_name, ProviderStatus.ERROR,
                                           error_type=type(exc).__name__, duration_ms=duration_ms)
        if not isinstance(outcome, ProviderOutcome):
            return ProviderOutcome.failure(provider_name, ProviderStatus.ERROR,
                                           error_type="InvalidProviderOutcome", duration_ms=duration_ms)
        return ProviderOutcome(provider=provider_name, status=outcome.status, items=outcome.items,
                               error_type=outcome.error_type, retryable=outcome.retryable,
                               retry_after_seconds=outcome.retry_after_seconds,
                               duration_ms=duration_ms, metadata=outcome.metadata)
