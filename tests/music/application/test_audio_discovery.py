import pytest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from music.application.audio_discovery import AudioDiscovery
from music.domain.models.audio_candidate import AudioCandidate
from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus

class FakeProvider:
    def __init__(self, name, callback):
        self.provider_name, self.callback = name, callback
    def search(self, query, *, limit, deadline, cancel_event=None):
        return self.callback(query, limit, deadline, cancel_event)

def test_timeout_of_one_provider_keeps_other_provider_candidates():
    release_slow = Event()
    candidate = AudioCandidate("Wanted track", "https://youtube.com/watch?v=valid", "YouTube")
    def slow(*_args):
        release_slow.wait(1)
        return ProviderOutcome.empty("SoundCloud")
    def fast(*_args):
        return ProviderOutcome.ok("YouTube", [candidate])
    with ThreadPoolExecutor(max_workers=2) as executor:
        discovery = AudioDiscovery(executor.submit, per_provider_timeout_seconds=0.05)
        try:
            result = discovery.search("wanted", [FakeProvider("SoundCloud", slow), FakeProvider("YouTube", fast)],
                                      limit=5, deadline=SearchDeadline.after(0.2))
            assert result.status is ProviderStatus.PARTIAL
            assert result.items == (candidate,)
            assert result.metadata["partial_degraded"] is True
            statuses = {item["provider"]: item["outcome"] for item in result.metadata["providers"]}
            assert statuses == {"SoundCloud": "timeout", "YouTube": "ok"}
        finally:
            release_slow.set()

def test_all_successful_empty_providers_return_empty():
    with ThreadPoolExecutor(max_workers=2) as executor:
        discovery = AudioDiscovery(executor.submit, per_provider_timeout_seconds=0.2)
        result = discovery.search("unknown", [FakeProvider("YouTube", lambda *_: ProviderOutcome.empty("YouTube")),
                                               FakeProvider("SoundCloud", lambda *_: ProviderOutcome.empty("SoundCloud"))],
                                  limit=5, deadline=SearchDeadline.after(0.5))
    assert result.status is ProviderStatus.EMPTY and result.items == ()

def test_provider_exception_is_error_not_empty():
    def fail(*_args):
        raise RuntimeError("provider down")
    with ThreadPoolExecutor(max_workers=1) as executor:
        discovery = AudioDiscovery(executor.submit, per_provider_timeout_seconds=0.2)
        result = discovery.search("track", [FakeProvider("YouTube", fail)], limit=5,
                                  deadline=SearchDeadline.after(0.5))
    assert result.status is ProviderStatus.ERROR

def test_search_deadline_child_is_capped_by_stage_deadline():
    stage = SearchDeadline.after(10, now=100)
    assert stage.child(6, now=102).expires_at == 108
    assert stage.child(20, now=102).expires_at == 110


def test_provider_deadline_is_strictly_inside_stage_deadline():
    seen = []
    def capture(_query, _limit, provider_deadline, _cancel_event):
        seen.append(provider_deadline)
        return ProviderOutcome.empty("YouTube")
    with ThreadPoolExecutor(max_workers=1) as executor:
        discovery = AudioDiscovery(executor.submit, per_provider_timeout_seconds=8)
        stage = SearchDeadline.after(10)
        result = discovery.search("track", [FakeProvider("YouTube", capture)],
                                  limit=5, deadline=stage)
    assert result.status is ProviderStatus.EMPTY
    assert seen and seen[0].expires_at < stage.expires_at


@pytest.mark.parametrize("degraded_status", [ProviderStatus.RATE_LIMITED, ProviderStatus.ERROR])
def test_rate_limit_or_error_keeps_other_provider_results(degraded_status):
    candidate = AudioCandidate("Track", "https://youtube.com/watch?v=valid", "YouTube")
    failed = FakeProvider(
        "SoundCloud",
        lambda *_args: ProviderOutcome.failure(
            "SoundCloud", degraded_status, error_type="ProviderUnavailable", retryable=True
        ),
    )
    successful = FakeProvider(
        "YouTube", lambda *_args: ProviderOutcome.ok("YouTube", [candidate])
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        discovery = AudioDiscovery(executor.submit, per_provider_timeout_seconds=0.2)
        result = discovery.search("track", [failed, successful], limit=5,
                                  deadline=SearchDeadline.after(0.5))
    assert result.status is ProviderStatus.PARTIAL
    assert result.items == (candidate,)
