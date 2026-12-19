from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderStatus
from music.infrastructure.providers.legacy_audio import LegacyAudioSearchProvider
from services.music_service import MusicService


def _legacy(status, items=(), error_type=None, retryable=False):
    return SimpleNamespace(
        status=SimpleNamespace(value=status),
        items=tuple(items),
        error_type=error_type,
        retryable=retryable,
    )


def test_legacy_adapter_preserves_candidate_metadata():
    item = {
        "title": "Track", "url": "https://youtube.com/watch?v=one",
        "source": "YouTube", "artist": "Artist", "uploader": "Channel",
        "duration": 123, "track_id": "one",
    }
    adapter = LegacyAudioSearchProvider("YouTube", lambda *_: [item],
                                        lambda *_args, **_kwargs: _legacy("success", [item]))
    outcome = adapter.search("track", limit=5, deadline=SearchDeadline.after(1))
    assert outcome.status is ProviderStatus.OK
    assert outcome.items[0].to_legacy_dict()["track_id"] == "one"
    assert outcome.items[0].uploader == "Channel"
    assert outcome.items[0].artist == "Artist"


def test_legacy_adapter_does_not_convert_rate_limit_to_empty():
    adapter = LegacyAudioSearchProvider(
        "SoundCloud", lambda *_: [],
        lambda *_args, **_kwargs: _legacy("transient_error", error_type="RateLimited", retryable=True),
    )
    outcome = adapter.search("track", limit=5, deadline=SearchDeadline.after(1))
    assert outcome.status is ProviderStatus.RATE_LIMITED
    assert outcome.retryable


@pytest.mark.parametrize("query", ["я трахал суку ей было 40", "секс по-питерски"])
def test_single_candidate_fallback_passes_original_query_to_direct_path(query):
    service = object.__new__(MusicService)
    executor = ThreadPoolExecutor(max_workers=4)
    service._search_executor = executor
    service._submit_with_context = lambda pool, function, *args, **kwargs: pool.submit(
        function, *args, **kwargs
    )
    received = []
    service.search_candidates = lambda *_args: []

    def direct_search(value, *_args):
        received.append(value)
        return [{"title": "matched", "url": "https://youtube.com/watch?v=ok"}]

    service.search_with_discovery = direct_search
    try:
        result = service.search_candidates_with_fallback(
            [{"artist": "Unknown", "title": "Single candidate"}], query
        )
    finally:
        executor.shutdown(wait=True)
    assert received == [query]
    assert result and result[0]["title"] == "matched"


def test_legacy_adapter_drops_transport_credentials_from_candidate_metadata():
    item = {
        "title": "Track", "url": "https://youtube.com/watch?v=one",
        "source": "YouTube", "channel": "Official channel",
        "http_headers": {"Authorization": "Bearer secret"},
        "cookies": "session-cookie", "access_token": "private-token",
        "signature": "signed-value", "manifest_url": "https://cdn.invalid/signed",
        "webpage_url": "https://youtube.com/watch?v=one&token=signed",
        "thumbnail": "https://cdn.invalid/thumb?signature=signed",
    }
    adapter = LegacyAudioSearchProvider(
        "YouTube", lambda *_: [item],
        lambda *_args, **_kwargs: _legacy("success", [item]),
    )
    candidate = adapter.search("track", limit=5, deadline=SearchDeadline.after(1)).items[0]
    restored = candidate.to_legacy_dict()
    assert restored["channel"] == "Official channel"
    assert not any(key in restored for key in (
        "http_headers", "cookies", "access_token", "signature", "manifest_url",
        "webpage_url", "thumbnail"
    ))
