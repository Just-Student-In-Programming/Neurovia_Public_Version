import threading
from unittest.mock import Mock

from services.lyrics_service import LyricsService
from services.music_service import MusicService
from services.provider_outcome import ProviderOutcome, ProviderStatus


def test_provider_outcome_distinguishes_empty_search_from_transient_failure():
    empty = ProviderOutcome.from_items("YouTube", [])
    failed = ProviderOutcome(
        provider="YouTube",
        status=ProviderStatus.TRANSIENT_ERROR,
        error_type="Timeout",
        retryable=True,
    )

    assert empty.status is ProviderStatus.NOT_FOUND
    assert failed.status is ProviderStatus.TRANSIENT_ERROR
    assert failed.retryable is True


def test_music_service_adapts_legacy_provider_results():
    service = MusicService()
    try:
        found = service._invoke_provider_outcome(
            "YouTube",
            lambda *_args, **_kwargs: [{"title": "Song"}],
        )
        missing = service._invoke_provider_outcome(
            "SoundCloud",
            lambda *_args, **_kwargs: [],
        )
    finally:
        service.shutdown()

    assert found.status is ProviderStatus.SUCCESS
    assert found.items == ({"title": "Song"},)
    assert missing.status is ProviderStatus.NOT_FOUND


def test_music_service_preserves_native_provider_failure_outcome(monkeypatch):
    import yt_dlp

    service = MusicService()

    class FailingYDL:
        def __init__(self, _options):
            raise yt_dlp.utils.DownloadError("temporary network timeout")

    monkeypatch.setattr("services.music_service.yt_dlp.YoutubeDL", FailingYDL)
    try:
        outcome = service._invoke_provider_outcome(
            "YouTube",
            service._search_youtube,
            "Artist Song",
            3,
        )
    finally:
        service.shutdown()

    assert outcome.status is ProviderStatus.TRANSIENT_ERROR
    assert outcome.error_type == "DownloadError"


def test_music_service_marks_provider_cancellation():
    service = MusicService()
    cancel_event = threading.Event()
    cancel_event.set()
    try:
        outcome = service._invoke_provider_outcome(
            "YouTube",
            service._search_youtube,
            "Artist Song",
            3,
            cancel_event=cancel_event,
        )
    finally:
        service.shutdown()

    assert outcome.status is ProviderStatus.CANCELLED


def test_lyrics_service_exposes_typed_genius_search_outcome(monkeypatch):
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "search",
        Mock(return_value={"candidates": [{"artist": "Artist", "title": "Song"}]}),
    )

    outcome = service.search_outcome("Artist Song")

    assert outcome.provider == "Genius"
    assert outcome.status is ProviderStatus.SUCCESS
    assert outcome.items == ({"artist": "Artist", "title": "Song"},)


def test_lyrics_service_reports_genius_cancellation(monkeypatch):
    service = LyricsService()
    cancel_event = threading.Event()
    cancel_event.set()
    monkeypatch.setattr(service, "search", Mock(return_value=None))

    outcome = service.search_outcome("Artist Song", cancel_event=cancel_event)

    assert outcome.status is ProviderStatus.CANCELLED



def test_music_service_marks_unexpected_provider_exception_as_system_error():
    service = MusicService()
    try:
        outcome = service._invoke_provider_outcome(
            "YouTube",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("bug")),
        )
    finally:
        service.shutdown()

    assert outcome.status is ProviderStatus.SYSTEM_ERROR
    assert outcome.error_type == "RuntimeError"


def test_lyrics_service_classifies_missing_genius_configuration(monkeypatch):
    monkeypatch.setattr("services.lyrics_service.config.GENIUS_TOKEN", "")
    service = LyricsService()

    outcome = service.search_outcome("Artist Song")

    assert outcome.status is ProviderStatus.SYSTEM_ERROR
    assert outcome.error_type == "MissingGeniusToken"



def test_lyrics_service_preserves_transient_genius_request_failure(monkeypatch):
    import requests

    service = LyricsService()
    monkeypatch.setattr("services.lyrics_service.config.GENIUS_TOKEN", "test-token")

    class FakeGenius:
        def __init__(self, *_args, **_kwargs):
            self._session = Mock()

        def search_lyrics(self, *_args, **_kwargs):
            raise requests.Timeout("timeout")

    monkeypatch.setattr("services.lyrics_service.lyricsgenius.Genius", FakeGenius)
    outcome = service.search_outcome(
        "some distinctive words from the song",
        force_lyric_search=True,
    )

    assert outcome.status is ProviderStatus.TRANSIENT_ERROR
    assert outcome.error_type == "Timeout"



def test_music_search_does_not_cache_partial_results_after_provider_failure():
    from concurrent.futures import Future
    from unittest.mock import Mock

    class Cache:
        def __init__(self):
            self.set_search = Mock()

        def get_search(self, *_args):
            return None

        def close(self):
            pass

    service = MusicService()
    cache = Cache()
    service._music_cache = cache
    soundcloud = Future()
    youtube = Future()
    soundcloud.set_exception(TimeoutError("provider timeout"))
    youtube.set_result([{
        "title": "Nightcall",
        "artist": "Kavinsky",
        "url": "https://youtube.com/watch?v=nightcall",
        "source": "YouTube",
    }])
    service._search_executor.submit = Mock(side_effect=[soundcloud, youtube])
    service._enrich_youtube_metadata = lambda results, **_kwargs: results

    try:
        results = service.search(
            "same query",
            expected={"artist": "Kavinsky", "title": "Nightcall"},
        )
    finally:
        service.shutdown()

    assert results
    cache.set_search.assert_not_called()
