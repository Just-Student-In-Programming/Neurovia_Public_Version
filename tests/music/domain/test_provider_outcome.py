import pytest
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus

def test_empty_is_distinct_from_provider_failure():
    empty = ProviderOutcome.empty("youtube")
    timeout = ProviderOutcome.failure("youtube", ProviderStatus.TIMEOUT, error_type="ReadTimeout", retryable=True)
    limited = ProviderOutcome.failure("soundcloud", ProviderStatus.RATE_LIMITED, retry_after_seconds=12.0, retryable=True)
    assert empty.status is ProviderStatus.EMPTY
    assert timeout.status is ProviderStatus.TIMEOUT and timeout.retryable
    assert limited.status is ProviderStatus.RATE_LIMITED and limited.retry_after_seconds == 12.0

def test_ok_and_partial_require_candidates():
    with pytest.raises(ValueError, match="must contain items"):
        ProviderOutcome.ok("youtube", [])
    with pytest.raises(ValueError, match="must contain items"):
        ProviderOutcome.partial("youtube", [])

def test_empty_outcome_cannot_contain_candidates():
    with pytest.raises(ValueError, match="must not contain items"):
        ProviderOutcome("youtube", ProviderStatus.EMPTY, items=("track",))

def test_partial_preserves_candidates_and_failure_context():
    result = ProviderOutcome.partial("youtube", ("track",), error_type="LateFailure", retryable=True, duration_ms=12.5)
    assert result.status is ProviderStatus.PARTIAL and result.items == ("track",) and result.retryable

def test_legacy_adapter_does_not_convert_invalid_payload_to_empty():
    assert ProviderOutcome.from_legacy_items("youtube", []).status is ProviderStatus.EMPTY
    invalid = ProviderOutcome.from_legacy_items("youtube", None)
    assert invalid.status is ProviderStatus.ERROR and invalid.error_type == "InvalidProviderPayload"

def test_rate_limit_retry_after_is_validated():
    with pytest.raises(ValueError, match="only valid for rate limits"):
        ProviderOutcome.failure("youtube", ProviderStatus.TIMEOUT, retry_after_seconds=3)
    with pytest.raises(ValueError, match="finite and non-negative"):
        ProviderOutcome.failure("youtube", ProviderStatus.RATE_LIMITED, retry_after_seconds=float("inf"))
