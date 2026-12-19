"""Bounded orchestration for independent lyrics and direct-audio branches."""
import re
import time
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, wait
from threading import Event
from typing import TypeVar

from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus
from music.domain.results.search_result import SearchResult

T = TypeVar("T")


class SearchCoordinator:
    """Run independent branches and return once direct audio is useful."""

    def __init__(self, submit: Callable[..., Future]) -> None:
        """Store the executor-compatible submission callable."""
        self._submit = submit

    def search(
        self,
        *,
        direct: Callable[..., ProviderOutcome[T]],
        lyrics: Callable[..., ProviderOutcome[T]],
        direct_budget: float,
        lyrics_budget: float,
        cancel_event: Event | None = None,
        max_results: int = 10,
        per_provider_limit: int = 4,
    ) -> SearchResult[T]:
        """Run direct and lyrics-derived searches concurrently.

        Each branch receives its own deadline and cancellation token. A ready
        direct result is returned immediately; remaining work is cancelled
        cooperatively. Results are deduplicated by URL and track identity, then
        capped independently for each audio provider.
        """
        if direct_budget <= 0 or lyrics_budget <= 0:
            raise ValueError("branch budgets must be positive")
        if max_results <= 0 or per_provider_limit <= 0:
            raise ValueError("result limits must be positive")

        started = time.monotonic()
        branches: dict[Future, tuple[str, Event, float]] = {}
        outcomes: dict[str, ProviderOutcome[T]] = {}
        for name, function, budget in (
            ("direct", direct, direct_budget),
            ("lyrics", lyrics, lyrics_budget),
        ):
            token = Event()
            try:
                future = self._submit(
                    function,
                    deadline=SearchDeadline.after(budget),
                    cancel_event=token,
                )
                branches[future] = (name, token, time.monotonic() + budget)
            except Exception as exc:
                outcomes[name] = ProviderOutcome.failure(
                    name, ProviderStatus.ERROR, error_type=type(exc).__name__,
                )

        pending = set(branches)
        while pending:
            if cancel_event is not None and cancel_event.is_set():
                for future in tuple(pending):
                    name, token, _ = branches[future]
                    token.set()
                    future.cancel()
                    outcomes[name] = ProviderOutcome.failure(
                        name, ProviderStatus.CANCELLED, error_type="SearchCancelled",
                    )
                break

            now = time.monotonic()
            for future in tuple(pending):
                name, token, expires_at = branches[future]
                if future.done():
                    pending.remove(future)
                    try:
                        outcome = future.result()
                        if not isinstance(outcome, ProviderOutcome):
                            raise TypeError("InvalidProviderOutcome")
                        outcomes[name] = outcome
                    except Exception as exc:
                        outcomes[name] = ProviderOutcome.failure(
                            name, ProviderStatus.ERROR, error_type=type(exc).__name__,
                        )
                elif now >= expires_at:
                    pending.remove(future)
                    token.set()
                    future.cancel()
                    outcomes[name] = ProviderOutcome.failure(
                        name, ProviderStatus.TIMEOUT,
                        error_type="BranchDeadlineExceeded", retryable=True,
                    )

            direct_result = outcomes.get("direct")
            lyrics_result = outcomes.get("lyrics")
            if (
                (direct_result is not None and direct_result.items)
                or (lyrics_result is not None and lyrics_result.items)
            ):
                break
            if pending:
                wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)

        for future in pending:
            name, token, _ = branches[future]
            token.set()
            future.cancel()
            outcomes[name] = ProviderOutcome.failure(
                name, ProviderStatus.CANCELLED,
                error_type="SupersededByReadyBranch",
            )

        direct_result = outcomes.get("direct", ProviderOutcome.empty("direct"))
        lyrics_result = outcomes.get("lyrics", ProviderOutcome.empty("lyrics"))
        primary = self._merge(
            tuple(direct_result.items), max_results=max_results,
            per_provider_limit=per_provider_limit,
        )
        alternatives = self._merge(
            tuple(lyrics_result.items), max_results=max_results,
            per_provider_limit=per_provider_limit,
        )
        primary_identities = {
            identity for candidate in primary
            if (identity := self._identity(candidate))[0] and identity[1]
        }
        primary_urls = {
            str(candidate.get("url") or "").strip()
            for candidate in primary
            if isinstance(candidate, Mapping) and candidate.get("url")
        }
        all_items = primary + tuple(
            item for item in alternatives
            if not (
                (identity := self._identity(item))[0]
                and identity[1]
                and identity in primary_identities
            )
            and not (
                isinstance(item, Mapping)
                and str(item.get("url") or "").strip() in primary_urls
            )
        )
        degraded = any(
            result.status not in {ProviderStatus.OK, ProviderStatus.EMPTY}
            for result in (direct_result, lyrics_result)
        )
        elapsed_ms = (time.monotonic() - started) * 1000
        if all_items:
            combined = ProviderOutcome(
                "music-search",
                ProviderStatus.PARTIAL if degraded else ProviderStatus.OK,
                all_items,
                duration_ms=elapsed_ms,
                metadata={"direct": direct_result.status.value,
                          "lyrics": lyrics_result.status.value},
            )
        elif any(r.status is ProviderStatus.TIMEOUT for r in (direct_result, lyrics_result)):
            combined = ProviderOutcome.failure(
                "music-search", ProviderStatus.TIMEOUT,
                error_type="BranchesTimedOut", retryable=True, duration_ms=elapsed_ms,
            )
        elif any(r.status is ProviderStatus.ERROR for r in (direct_result, lyrics_result)):
            combined = ProviderOutcome.failure(
                "music-search", ProviderStatus.ERROR,
                error_type="BranchesFailed", duration_ms=elapsed_ms,
            )
        elif any(r.status is ProviderStatus.CANCELLED for r in (direct_result, lyrics_result)):
            combined = ProviderOutcome.failure(
                "music-search", ProviderStatus.CANCELLED, duration_ms=elapsed_ms,
            )
        else:
            combined = ProviderOutcome.empty("music-search", duration_ms=elapsed_ms)
        return SearchResult(
            primary=primary,
            alternatives=alternatives,
            outcome=combined,
            metadata={"direct_status": direct_result.status.value,
                      "lyrics_status": lyrics_result.status.value},
        )

    @classmethod
    def _merge(
        cls, items: tuple[T, ...], *, max_results: int, per_provider_limit: int,
    ) -> tuple[T, ...]:
        """Deduplicate candidates and enforce a fair per-provider ceiling."""
        merged: list[T] = []
        seen_urls: set[str] = set()
        seen_identities: set[tuple[str, str, int | None]] = set()
        provider_counts: dict[str, int] = {}
        for item in items:
            if not isinstance(item, Mapping):
                provider = "unknown"
                url = ""
                identity = ("", "", None)
            else:
                provider = str(item.get("source") or item.get("provider") or "unknown").casefold()
                url = str(item.get("url") or "").strip()
                identity = cls._identity(item)
            if provider_counts.get(provider, 0) >= per_provider_limit:
                continue
            if (url and url in seen_urls) or (
                identity[0] and identity[1] and identity in seen_identities
            ):
                continue
            if url:
                seen_urls.add(url)
            if identity[0] and identity[1]:
                seen_identities.add(identity)
            provider_counts[provider] = provider_counts.get(provider, 0) + 1
            merged.append(item)
            if len(merged) >= max_results:
                break
        return tuple(merged)

    @staticmethod
    def _identity(item: object) -> tuple[str, str, int | None]:
        """Build a stable artist/title/duration identity for a candidate."""
        if not isinstance(item, Mapping):
            return "", "", None
        def normalize(value: object) -> str:
            return " ".join(
                re.sub(r"[^\w\s]", " ", str(value or "").casefold()).split()
            )

        artist = normalize(item.get("artist"))
        title = normalize(item.get("title"))
        try:
            duration = float(item.get("duration") or 0)
            duration_bucket = round(duration / 5) if duration > 0 else None
        except (TypeError, ValueError):
            duration_bucket = None
        return artist, title, duration_bucket
