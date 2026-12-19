import time
from concurrent.futures import ThreadPoolExecutor

from music.application.search import SearchCoordinator
from music.domain.identity import parse_provider_track_title
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus


def test_ready_direct_audio_does_not_wait_for_slow_lyrics_branch():
    executor = ThreadPoolExecutor(max_workers=2)
    coordinator = SearchCoordinator(executor.submit)

    def direct(*, deadline, cancel_event):
        return ProviderOutcome.ok("direct", [{"title": "Ready", "url": "audio://ready"}])

    def slow_lyrics(*, deadline, cancel_event):
        cancel_event.wait(1.0)
        return ProviderOutcome.failure("lyrics", ProviderStatus.CANCELLED)

    started = time.monotonic()
    try:
        result = coordinator.search(
            direct=direct,
            lyrics=slow_lyrics,
            direct_budget=0.5,
            lyrics_budget=1.5,
        )
    finally:
        executor.shutdown(wait=True)

    assert time.monotonic() - started < 0.5
    assert [item["title"] for item in result.primary] == ["Ready"]
    assert result.outcome is not None
    assert result.outcome.status is ProviderStatus.PARTIAL
    assert result.metadata["lyrics_status"] == "cancelled"


def test_soundcloud_quoted_title_is_split_without_losing_version_markers():
    artist, title = parse_provider_track_title(
        'Mimimamumu мимимамуму „Трек (Live)“'
    )
    assert artist == "Mimimamumu мимимамуму"
    assert title == "Трек (Live)"


def test_soundcloud_separator_is_split_but_ambiguous_title_is_preserved():
    artist, title = parse_provider_track_title(
        "Artist Name — Track Name (Slowed + Reverb)"
    )
    assert artist == "Artist Name"
    assert title == "Track Name (Slowed + Reverb)"

    artist, title = parse_provider_track_title("Track Name Remix")
    assert artist is None
    assert title == "Track Name Remix"



def test_coordinator_deduplicates_track_identity_and_caps_each_provider():
    executor = ThreadPoolExecutor(max_workers=2)
    coordinator = SearchCoordinator(executor.submit)
    candidates = [
        {
            "artist": "Artist", "title": "Track", "duration": 180,
            "source": "YouTube", "url": "yt://1",
        },
        {
            "artist": "Artist", "title": "Track", "duration": 181,
            "source": "SoundCloud", "url": "sc://1",
        },
        {"artist": "Other", "title": "Song 1", "source": "YouTube", "url": "yt://2"},
        {"artist": "Other", "title": "Song 2", "source": "YouTube", "url": "yt://3"},
        {"artist": "Other", "title": "Song 3", "source": "YouTube", "url": "yt://4"},
    ]

    def direct(*, deadline, cancel_event):
        return ProviderOutcome.ok("direct", candidates)

    def lyrics(*, deadline, cancel_event):
        return ProviderOutcome.empty("lyrics")

    try:
        result = coordinator.search(
            direct=direct,
            lyrics=lyrics,
            direct_budget=0.5,
            lyrics_budget=0.5,
            max_results=10,
            per_provider_limit=2,
        )
    finally:
        executor.shutdown(wait=True)

    assert len(result.primary) == 2
    assert [item["url"] for item in result.primary] == ["yt://1", "yt://2"]


def test_coordinator_returns_lyrics_branch_when_it_finishes_before_direct():
    executor = ThreadPoolExecutor(max_workers=2)
    coordinator = SearchCoordinator(executor.submit)

    def direct(*, deadline, cancel_event):
        cancel_event.wait(1.0)
        return ProviderOutcome.empty("direct")

    def lyrics(*, deadline, cancel_event):
        return ProviderOutcome.ok("lyrics", [{"lyrics_payload": {"candidates": []}}])

    try:
        result = coordinator.search(
            direct=direct,
            lyrics=lyrics,
            direct_budget=1.0,
            lyrics_budget=1.0,
        )
    finally:
        executor.shutdown(wait=True)

    assert not result.primary
    assert result.alternatives[0]["lyrics_payload"] == {"candidates": []}
    assert result.metadata["lyrics_status"] == "ok"
