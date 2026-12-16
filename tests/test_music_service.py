import os

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

import yt_dlp
import pytest
from unittest.mock import patch

import config
from services.music_service import MusicService


@pytest.fixture(autouse=True)
def disable_shared_music_cache(monkeypatch):
    # Provider unit tests must not share persistent search results or call
    # the live YouTube Data API unless a test explicitly opts in.
    monkeypatch.setattr(config, "MUSIC_CACHE_ENABLED", False, raising=False)
    monkeypatch.setattr(config, "YOUTUBE_API_KEY", None, raising=False)


def test_yt_dlp_log_sanitizer_redacts_source_urls():
    from services.music_service import _YtDlpLogger

    message = "Download failed: https://example.com/audio?token=secret"
    sanitized = _YtDlpLogger._sanitize(message)

    assert sanitized == "Download failed: [url]"
    assert "secret" not in sanitized


def test_provider_rate_limiter_spaces_requests_and_observes_cancellation():
    import time

    from services.music_service import _ProviderRateLimiter

    limiter = _ProviderRateLimiter(0.08)
    assert limiter.acquire(timeout=0.5)

    started_at = time.monotonic()
    assert limiter.acquire(timeout=0.5)
    assert time.monotonic() - started_at >= 0.06

    class CancellingEvent:
        def is_set(self):
            return False

        def wait(self, _timeout=None):
            return True

    cancellation_limiter = _ProviderRateLimiter(60)
    assert cancellation_limiter.acquire(timeout=0.5)
    assert not cancellation_limiter.acquire(
        cancel_event=CancellingEvent(),
        timeout=0.5,
    )


def test_candidate_search_stops_waiting_promptly_when_cancelled():
    import threading
    import time
    from concurrent.futures import Future
    from unittest.mock import Mock

    service = MusicService()
    cancel_event = threading.Event()
    futures = [Future(), Future()]
    service._candidate_executor.submit = Mock(side_effect=futures)
    timer = threading.Timer(0.1, cancel_event.set)

    try:
        timer.start()
        started_at = time.monotonic()
        result = service.search_candidates(
            [{"artist": "Artist", "title": "Song"}],
            cancel_event=cancel_event,
        )
        elapsed = time.monotonic() - started_at
    finally:
        timer.cancel()
        service.shutdown()

    assert result is None
    assert elapsed < 1.0
    assert all(future.cancelled() for future in futures)


def test_direct_search_stops_waiting_promptly_when_cancelled():
    import threading
    import time
    from concurrent.futures import Future
    from unittest.mock import Mock

    service = MusicService()
    cancel_event = threading.Event()
    futures = [Future(), Future()]
    service._search_executor.submit = Mock(side_effect=futures)
    timer = threading.Timer(0.1, cancel_event.set)

    try:
        timer.start()
        started_at = time.monotonic()
        result = service.search("Artist Song", cancel_event=cancel_event)
        elapsed = time.monotonic() - started_at
    finally:
        timer.cancel()
        service.shutdown()

    assert result is None
    assert elapsed < 1.0
    assert all(future.cancelled() for future in futures)


def test_download_capacity_wait_is_cancellable(tmp_path):
    import threading

    service = MusicService()
    for _ in range(3):
        assert service._download_semaphore.acquire(blocking=False)
    cancel_event = threading.Event()
    timer = threading.Timer(0.05, cancel_event.set)

    try:
        timer.start()
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            result = service.download(
                "https://soundcloud.com/example/track",
                tmp_path / "track",
                cancel_event=cancel_event,
            )
        assert result is None
        mocked_ydl.assert_not_called()
    finally:
        timer.cancel()
        for _ in range(3):
            service._download_semaphore.release()
        service.shutdown()


def test_search_uses_persistent_cache_before_calling_providers(tmp_path, monkeypatch):
    import config
    from unittest.mock import Mock

    monkeypatch.setattr(config, "MUSIC_CACHE_ENABLED", True, raising=False)
    monkeypatch.setattr(
        config,
        "MUSIC_CACHE_DB_PATH",
        tmp_path / "music-cache.sqlite3",
        raising=False,
    )
    service = MusicService()
    youtube = Mock(return_value=[{
        "title": "Song",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=cache-test",
        "source": "YouTube",
        "track_id": "cache-test",
    }])
    soundcloud = Mock(return_value=[])
    service._search_youtube = youtube
    service._search_soundcloud = soundcloud

    try:
        first = service.search("Artist Song")
        second = service.search("Artist Song")
    finally:
        service.shutdown()

    assert first == second
    youtube.assert_called_once()
    soundcloud.assert_called_once()


def test_download_enforces_total_elapsed_time_limit(tmp_path, monkeypatch):
    import services.music_service as music_module

    monkeypatch.setattr(music_module, "DOWNLOAD_TIMEOUT_SECONDS", 0.0)
    service = MusicService()

    class FakeYDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def download(self, _urls):
            self.options["progress_hooks"][0]({"downloaded_bytes": 1})

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL", FakeYDL):
            result = service.download(
                "https://www.youtube.com/watch?v=abc12345678",
                str(tmp_path / "download"),
            )
    finally:
        service.shutdown()

    assert result is None


def test_drm_download_error_is_treated_as_unavailable_source(tmp_path, caplog):
    service = MusicService()
    output_path = tmp_path / "track"

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.download.side_effect = yt_dlp.utils.DownloadError(
                "[soundcloud] 2205169531: This video is DRM protected"
            )

            result = service.download(
                "https://soundcloud.com/example/track",
                output_path,
                attempt_id=42,
            )
    finally:
        service.shutdown()

    assert result is None
    assert "DRM" in caplog.text
    assert "attempt=42" in caplog.text
    assert "reason=drm_protected" in caplog.text



def test_search_cancels_providers_after_shared_deadline():
    from concurrent.futures import Future
    from unittest.mock import Mock, patch

    service = MusicService()
    soundcloud_future = Future()
    youtube_future = Future()

    try:
        service._search_executor.submit = Mock(
            side_effect=[soundcloud_future, youtube_future]
        )
        with patch(
            "services.music_service.wait",
            side_effect=[
                (set(), {soundcloud_future, youtube_future}),
                (set(), {soundcloud_future, youtube_future}),
            ],
        ) as mocked_wait:
            result = service.search("some song")

        assert result is None
        assert mocked_wait.call_count == 2
        assert mocked_wait.call_args_list[0].kwargs["timeout"] == 45
        assert mocked_wait.call_args_list[1].kwargs["timeout"] == 5
        assert soundcloud_future.cancelled()
        assert youtube_future.cancelled()
    finally:
        service.shutdown()


def test_age_restricted_youtube_search_is_skipped_without_traceback(caplog):
    service = MusicService()

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.extract_info.side_effect = yt_dlp.utils.DownloadError(
                "ERROR: [youtube] cjibOB7qSSk: Sign in to confirm your age"
            )

            result = service._search_youtube("some song", 5)

            options = mocked_ydl.call_args.args[0]
            assert options["ignoreerrors"] is True
            assert hasattr(options["logger"], "error")
            options["logger"].error(
                "ERROR: [youtube] cjibOB7qSSk: Sign in to confirm your age"
            )
    finally:
        service.shutdown()

    assert result == []
    assert "возрастным ограничением" in caplog.text
    assert "Traceback" not in caplog.text

    
def test_soundcloud_timeout_is_logged_without_traceback(caplog):
    service = MusicService()

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.extract_info.side_effect = yt_dlp.utils.DownloadError(
                "ERROR: [soundcloud:search] Unable to download webpage: "
                "HTTPSConnectionPool(host='soundcloud.com'): Read timed out"
            )

            result = service._search_soundcloud("some song", 5)
            options = mocked_ydl.call_args.args[0]
    finally:
        service.shutdown()

    assert result == []
    assert "logger" in options
    assert "[MUSIC][SOURCE][SOUNDCLOUD][NETWORK_ERROR]" in caplog.text
    assert "Traceback" not in caplog.text


def test_yt_dlp_logger_downgrades_transient_network_errors(caplog):
    from services.music_service import _YtDlpLogger

    _YtDlpLogger().error(
        "ERROR: HTTPSConnectionPool(host='example.com'): Read timed out"
    )

    assert "Временная сетевая ошибка yt-dlp" in caplog.text
    assert "ERROR" not in caplog.text


def test_yt_dlp_does_not_depend_on_remote_github_ejs_download():
    service = MusicService()
    try:
        options = service._build_ydl_options({})
    finally:
        service.shutdown()

    assert "remote_components" not in options
    assert options["extractor_args"]["youtube"]["player_client"] == [
        "android_vr",
        "web",
    ]


def test_ydl_options_preserve_explicit_youtube_player_clients():
    service = MusicService()
    options = {
        "extractor_args": {
            "youtube": {"player_client": ["web_safari"]},
        },
    }
    try:
        configured = service._build_ydl_options(options)
    finally:
        service.shutdown()

    assert configured["extractor_args"]["youtube"]["player_client"] == [
        "web_safari",
    ]


@pytest.mark.parametrize(
    ("provider", "url"),
    [
        ("_search_youtube", "https://www.youtube.com/watch?v=short-track"),
        ("_search_soundcloud", "https://soundcloud.com/artist/short-track"),
    ],
)
def test_provider_search_accepts_tracks_between_25_and_39_seconds(provider, url):
    service = MusicService()
    entry = {
        "id": "short-track",
        "title": "Artist - Short Track",
        "uploader": "Artist",
        "duration": 30,
        "webpage_url": url,
    }

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            mocked_ydl.return_value.__enter__.return_value.extract_info.return_value = {
                "entries": [entry],
            }
            results = getattr(service, provider)("Artist Short Track", 5)
    finally:
        service.shutdown()

    assert len(results) == 1
    assert results[0]["duration"] == 30
    assert results[0]["url"] == url


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Artist [Prod. by Producer]", "Artist"),
        ("Track (prod. by Producer)", "Track"),
        ("Track (Official Video)", "Track"),
        ("Track (lyrics)", "Track"),
        ("Track (lyric video)", "Track"),
        ("Track (remastered)", "Track"),
        ("  Track   Name  ", "Track Name"),
    ],
)
def test_provider_query_cleaner_removes_genius_annotations(value, expected):
    assert MusicService._clean_provider_query_part(value) == expected


def test_search_candidates_uses_clean_metadata_for_matching_without_mutating_candidate():
    service = MusicService()
    candidate = {
        "artist": "Artist [Prod. by Producer]",
        "title": "Song Title (Official Video)",
    }
    try:
        service._search_youtube = lambda query, max_results: [{
            "artist": "YouTube",
            "title": "Artist - Song Title",
            "url": "https://youtube.com/clean-metadata-match",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results: []

        result = service.search_candidates([candidate], max_results=5)
    finally:
        service.shutdown()

    assert result
    assert result[0]["url"] == "https://youtube.com/clean-metadata-match"
    assert result[0]["matched_song"] == (
        "Artist [Prod. by Producer] — Song Title (Official Video)"
    )
    assert candidate == {
        "artist": "Artist [Prod. by Producer]",
        "title": "Song Title (Official Video)",
    }


def test_search_candidates_clean_genius_annotations_from_provider_and_cache_queries():
    from unittest.mock import Mock

    class SearchCache:
        def __init__(self):
            self.queries = []

        def get_search(self, provider, query, max_results):
            self.queries.append((provider, query, max_results))
            return None

        def close(self):
            pass

    service = MusicService()
    cache = SearchCache()
    calls = []
    service._music_cache = cache
    service._search_youtube = lambda query, _limit: calls.append(("YouTube", query)) or []
    service._search_soundcloud = lambda query, _limit: calls.append(("SoundCloud", query)) or []
    service._vk_public_service.search_track = Mock(return_value=[])

    try:
        result = service.search_candidates(
            [{
                "artist": "Artist [Prod. by Producer]",
                "title": "Track (Official Video)",
            }],
            max_results=3,
        )
    finally:
        service.shutdown()

    expected_query = "Artist Track"
    assert result is None
    assert sorted(calls) == [
        ("SoundCloud", expected_query),
        ("YouTube", expected_query),
    ]
    assert cache.queries == [
        ("candidates", "Artist — Track", 3),
    ]


def test_http_403_download_error_is_logged_as_unavailable_source(tmp_path, caplog):
    service = MusicService()
    output_path = tmp_path / "track"

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.download.side_effect = yt_dlp.utils.DownloadError(
                "ERROR: unable to download video data: HTTP Error 403: Forbidden"
            )

            result = service.download(
                "https://www.youtube.com/watch?v=example",
                output_path,
                attempt_id=9,
            )
    finally:
        service.shutdown()

    assert result is None
    assert "HTTP 403" in caplog.text
    assert "attempt=9" in caplog.text
    assert "reason=http_403" in caplog.text
    assert "Пробуем следующий вариант" in caplog.text
    assert "Traceback" not in caplog.text



def test_search_candidates_calls_each_provider_once_per_lyric_candidate():
    service = MusicService()
    calls = []

    try:
        def fake_youtube(query, max_results):
            calls.append(("YouTube", query))
            return [{
                "title": f"{query} Ночная дорога official audio",
                "artist": "YouTube",
                "url": f"https://youtube.com/{query.replace(' ', '-')}",
                "source": "YouTube",
            }]

        def fake_soundcloud(query, max_results):
            calls.append(("SoundCloud", query))
            return [{
                "title": f"{query} Ночная дорога audio",
                "artist": "SoundCloud",
                "url": f"https://soundcloud.com/{query.replace(' ', '-')}",
                "source": "SoundCloud",
            }]

        service._search_youtube = fake_youtube
        service._search_soundcloud = fake_soundcloud

        results = service.search_candidates([
            {"artist": "Исполнитель A", "title": "Ночная Дорога"},
            {"artist": "Исполнитель B", "title": "Синий Ветер"},
        ], max_results=5)
    finally:
        service.shutdown()

    assert len(calls) == 4
    assert sorted(source for source, _ in calls) == [
        "SoundCloud", "SoundCloud", "YouTube", "YouTube"
    ]
    assert results
    assert {item["matched_song"] for item in results} == {
        "Исполнитель A — Ночная Дорога",
        "Исполнитель B — Синий Ветер",
    }


def test_search_filters_karaoke_and_instrumental_versions_unless_requested():
    tracks = [
        {"title": "Песня (Караоке)", "url": "karaoke"},
        {"title": "Песня Instrumental", "url": "instrumental"},
        {"title": "Песня Official Audio", "url": "official"},
    ]

    filtered = MusicService._filter_unwanted_variants(tracks, "Исполнитель Песня")
    explicit = MusicService._filter_unwanted_variants(tracks, "Песня караоке")

    assert [item["url"] for item in filtered] == ["official"]
    assert explicit == tracks

 

def test_search_candidates_supports_one_exact_popular_track():
    service = MusicService()
    calls = []

    try:
        def fake_youtube(query, max_results):
            calls.append(("YouTube", query))
            return [{
                "title": "Eminem - Love The Way You Lie ft. Rihanna (Official Audio)",
                "artist": "Eminem",
                "url": "https://youtube.com/exact-track",
                "source": "YouTube",
            }]

        def fake_soundcloud(query, max_results):
            calls.append(("SoundCloud", query))
            return []

        service._search_youtube = fake_youtube
        service._search_soundcloud = fake_soundcloud

        results = service.search_candidates(
            [{
                "artist": "Eminem",
                "title": "Love The Way You Lie (feat. Rihanna)",
            }],
            max_results=5,
        )
    finally:
        service.shutdown()

    assert sorted(calls) == sorted([
        ("YouTube", "Eminem Love The Way You Lie (feat. Rihanna)"),
        ("SoundCloud", "Eminem Love The Way You Lie (feat. Rihanna)"),
    ])
    assert results
    assert results[0]["url"] == "https://youtube.com/exact-track"
    assert results[0]["matched_song"] == (
        "Eminem — Love The Way You Lie (feat. Rihanna)"
    )


def test_search_candidates_rejects_results_unrelated_to_lyric_candidate():
    service = MusicService()
    try:
        service._search_youtube = lambda query, max_results: [{
            "title": "Unrelated viral song",
            "artist": "Another Artist",
            "url": "https://youtube.com/unrelated",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results: []

        result = service.search_candidates(
            [{"artist": "Пошлая Молли", "title": "Буду твоим пёсиком"}],
            max_results=5,
        )
    finally:
        service.shutdown()

    assert result is None


def test_candidate_title_match_accepts_original_or_translated_title():
    candidate = {
        "artist": "Пошлая Молли",
        "title": "Буду твоим пёсиком (I'll Be Your Puppy)",
    }
    track = {
        "title": "I'll Be Your Puppy (Official Audio)",
        "artist": "Poshlaya Molly",
    }

    assert MusicService._candidate_title_matches(track, candidate)


def test_candidate_title_match_accepts_exact_primary_language_variant():
    candidate = {
        "artist": "Пошлая Молли",
        "title": "Буду твоим пёсиком (I'll Be Your Puppy)",
    }
    track = {
        "title": "Буду твоим пёсиком",
        "artist": "Пошлая Молли",
    }

    assert MusicService._candidate_title_matches(track, candidate)


def test_candidate_title_match_rejects_different_song_by_same_artist():
    candidate = {
        "artist": "Пошлая Молли",
        "title": "Буду твоим пёсиком (I'll Be Your Puppy)",
    }
    track = {
        "title": "Нон стоп",
        "artist": "Пошлая Молли",
    }

    assert not MusicService._candidate_title_matches(track, candidate)


def test_youtube_search_uses_flat_metadata_for_faster_result_listing():
    service = MusicService()
    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.extract_info.return_value = {"entries": []}
            service._search_youtube("Artist Song", 5)
            options = mocked_ydl.call_args.args[0]
    finally:
        service.shutdown()

    assert options["extract_flat"] == "in_playlist"


def test_candidate_search_returns_after_first_provider_has_enough_matches():
    from concurrent.futures import Future
    from unittest.mock import Mock, patch

    service = MusicService()
    fast_future = Future()
    slow_future = Future()
    fast_future.set_result([
        {
            "title": f"Artist Song Version {index}",
            "artist": "Artist",
            "url": f"https://youtube.com/watch?v={index}",
            "source": "YouTube",
        }
        for index in range(5)
    ])

    try:
        service._candidate_executor.submit = Mock(
            side_effect=[fast_future, slow_future]
        )
        with patch(
            "services.music_service.wait",
            side_effect=[
                ({fast_future}, {slow_future}),
                (set(), {slow_future}),
            ],
        ) as mocked_wait:
            results = service.search_candidates(
                [{"artist": "Artist", "title": "Song"}],
                max_results=5,
            )

        assert len(results) == 5
        assert mocked_wait.call_count == 2
        assert mocked_wait.call_args_list[1].kwargs["timeout"] == 1.5
    finally:
        service.shutdown()


def test_candidate_search_uses_extended_shared_deadline():
    from concurrent.futures import FIRST_COMPLETED, Future
    from unittest.mock import Mock, patch
    from services.music_service import CANDIDATE_SEARCH_TIMEOUT

    service = MusicService()
    pending = [Future() for _ in range(2)]
    try:
        service._candidate_executor.submit = Mock(side_effect=pending)
        with patch(
            "services.music_service.wait",
            side_effect=[
                (set(), set(pending)),
                (set(), set(pending)),
            ],
        ) as mocked_wait:
            result = service.search_candidates(
                [{"artist": "Исполнитель", "title": "Песня"}],
            )
        assert result is None
        assert mocked_wait.call_args_list[0].kwargs["timeout"] <= CANDIDATE_SEARCH_TIMEOUT
        assert mocked_wait.call_args_list[0].kwargs["timeout"] > CANDIDATE_SEARCH_TIMEOUT - 1
        assert mocked_wait.call_args_list[0].kwargs["return_when"] == FIRST_COMPLETED
        assert mocked_wait.call_args_list[1].kwargs["timeout"] <= CANDIDATE_SEARCH_TIMEOUT
        assert CANDIDATE_SEARCH_TIMEOUT >= 55
    finally:
        service.shutdown()


def test_download_uses_bounded_network_timeouts(tmp_path, caplog):
    service = MusicService()
    output_path = tmp_path / "track"

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.download.side_effect = yt_dlp.utils.DownloadError(
                "temporary network failure"
            )

            result = service.download(
                "https://soundcloud.com/example/track",
                output_path,
            )

            options = mocked_ydl.call_args.args[0]
    finally:
        service.shutdown()

    assert result is None
    assert options["socket_timeout"] == 20
    assert options["retries"] == 1
    assert options["fragment_retries"] == 1
    assert options["file_access_retries"] == 1



def test_search_keeps_youtube_results_that_finish_during_grace_period():
    from concurrent.futures import Future
    from unittest.mock import Mock, patch

    service = MusicService()
    soundcloud_future = Future()
    youtube_future = Future()
    youtube_result = [{
        "title": "Wanted song",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=late-result",
        "source": "YouTube",
    }]
    youtube_future.set_result(youtube_result)

    try:
        service._search_executor.submit = Mock(
            side_effect=[soundcloud_future, youtube_future]
        )
        with patch(
            "services.music_service.wait",
            side_effect=[
                (set(), {soundcloud_future, youtube_future}),
                ({youtube_future}, {soundcloud_future}),
            ],
        ) as mocked_wait:
            results = service.search("wanted song")

        assert mocked_wait.call_count == 2
        assert len(results) == 1
        assert results[0]["url"] == youtube_result[0]["url"]
        assert results[0]["match_confidence"] == "high"
        assert results[0]["originality_score"] == 0.65
    finally:
        service.shutdown()



def test_candidate_search_logs_early_stop_instead_of_timeout(caplog):
    from concurrent.futures import Future

    caplog.set_level("DEBUG", logger="music.provider")
    from unittest.mock import Mock, patch

    service = MusicService()
    fast_future = Future()
    slow_future = Future()
    fast_future.set_result([
        {
            "title": f"Artist Song Version {index}",
            "artist": "Artist",
            "url": f"https://youtube.com/early-stop-{index}",
            "source": "YouTube",
        }
        for index in range(5)
    ])

    try:
        service._candidate_executor.submit = Mock(
            side_effect=[fast_future, slow_future]
        )
        with patch(
            "services.music_service.wait",
            side_effect=[
                ({fast_future}, {slow_future}),
                (set(), {slow_future}),
            ],
        ):
            results = service.search_candidates(
                [{"artist": "Artist", "title": "Song"}],
                max_results=5,
            )

        assert len(results) == 5
        assert slow_future.cancelled()
    finally:
        service.shutdown()

    assert "[MUSIC][CANDIDATE][EARLY_STOP]" in caplog.text
    assert "state=cancelled" in caplog.text
    assert "[MUSIC][CANDIDATE][TIMEOUT]" not in caplog.text


def test_candidate_search_logs_late_completion_of_running_provider(caplog):
    from concurrent.futures import Future

    caplog.set_level("DEBUG", logger="music.provider")
    from unittest.mock import Mock, patch

    service = MusicService()
    fast_future = Future()
    slow_future = Future()
    slow_future.set_running_or_notify_cancel()
    fast_future.set_result([
        {
            "title": f"Artist Song Version {index}",
            "artist": "Artist",
            "url": f"https://youtube.com/late-stop-{index}",
            "source": "YouTube",
        }
        for index in range(5)
    ])

    try:
        service._candidate_executor.submit = Mock(
            side_effect=[fast_future, slow_future]
        )
        with patch(
            "services.music_service.wait",
            side_effect=[
                ({fast_future}, {slow_future}),
                (set(), {slow_future}),
            ],
        ):
            results = service.search_candidates(
                [{"artist": "Artist", "title": "Song"}],
                max_results=5,
            )

        assert len(results) == 5
        slow_future.set_result([{
            "title": "Artist Song SoundCloud version",
            "artist": "Artist",
            "url": "https://soundcloud.com/late-track",
            "source": "SoundCloud",
        }])
    finally:
        service.shutdown()

    assert "[MUSIC][CANDIDATE][EARLY_STOP]" in caplog.text
    assert "state=running" in caplog.text
    assert "[MUSIC][CANDIDATE][LATE_COMPLETION]" in caplog.text
    assert "source=SoundCloud status=success results=1" in caplog.text
    assert "[MUSIC][CANDIDATE][TIMEOUT]" not in caplog.text



def test_vk_public_wall_and_audio_cdn_urls_are_allowed_but_arbitrary_vk_urls_are_not():
    assert MusicService._is_allowed_music_url("https://vk.com/wall-123_456")
    assert MusicService._is_allowed_music_url(
        "https://cs1-123.vkuseraudio.net/audio/example.m4a"
    )
    assert MusicService._is_allowed_music_url(
        "https://cs1.useraudio.net/audio/example.m4a"
    )
    assert not MusicService._is_allowed_music_url("https://vk.com/id123")
    assert not MusicService._is_allowed_music_url("https://vk.com/audio")
    assert not MusicService._is_allowed_music_url(
        "https://evilvkuseraudio.net/audio/example.m4a"
    )
    assert not MusicService._is_allowed_music_url(
        "http://cs1-123.vkuseraudio.net/audio/example.m4a"
    )


def test_download_rejects_unsupported_url_before_network_access(tmp_path):
    service = MusicService()
    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            result = service.download("http://127.0.0.1:8000/admin", tmp_path / "track")
        assert result is None
        mocked_ydl.assert_not_called()
    finally:
        service.shutdown()


@pytest.mark.parametrize(
    "failure",
    [yt_dlp.utils.DownloadCancelled, yt_dlp.utils.DownloadError],
)
def test_download_cleans_partial_files_after_failure(tmp_path, failure):
    import threading

    service = MusicService()
    cancel_event = threading.Event()
    output_path = tmp_path / "track"
    source_path = tmp_path / "track.webm"
    partial_path = tmp_path / "track.part"

    def fail_after_creating_artifacts(_urls):
        source_path.write_bytes(b"source audio")
        partial_path.write_bytes(b"partial audio")
        if failure is yt_dlp.utils.DownloadCancelled:
            cancel_event.set()
            hook = mocked_ydl.call_args.args[0]["postprocessor_hooks"][0]
            hook({"status": "finished"})
        raise failure("simulated post-download failure")

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.download.side_effect = fail_after_creating_artifacts
            result = service.download(
                "https://www.youtube.com/watch?v=example",
                output_path,
                cancel_event=cancel_event,
            )
    finally:
        service.shutdown()

    assert result is None
    assert not source_path.exists()
    assert not partial_path.exists()
    assert not (tmp_path / "track.mp3").exists()


def test_download_keeps_only_final_mp3_after_success(tmp_path):
    service = MusicService()
    output_path = tmp_path / "track"
    source_path = tmp_path / "track.webm"
    partial_path = tmp_path / "track.part"
    mp3_path = tmp_path / "track.mp3"

    def create_download_artifacts(_urls):
        source_path.write_bytes(b"source audio")
        partial_path.write_bytes(b"partial audio")
        mp3_path.write_bytes(b"converted audio")

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.download.side_effect = create_download_artifacts
            result = service.download(
                "https://www.youtube.com/watch?v=example",
                output_path,
            )
    finally:
        service.shutdown()

    assert result == str(output_path)
    assert mp3_path.read_bytes() == b"converted audio"
    assert not source_path.exists()
    assert not partial_path.exists()


def test_download_rejects_oversized_converted_audio(tmp_path, monkeypatch):
    from pathlib import Path
    import config

    monkeypatch.setattr(config, "MAX_AUDIO_UPLOAD_BYTES", 10)
    monkeypatch.setattr(config, "MAX_AUDIO_SOURCE_BYTES", 100)
    service = MusicService()
    output_path = tmp_path / "track"
    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            def create_oversized_audio(_urls):
                Path(str(output_path) + ".mp3").write_bytes(
                    b"x" * (config.MAX_AUDIO_UPLOAD_BYTES + 1)
                )
            instance.download.side_effect = create_oversized_audio

            result = service.download(
                "https://www.youtube.com/watch?v=example",
                output_path,
            )
        assert result is None
        assert not Path(str(output_path) + ".mp3").exists()
        assert mocked_ydl.call_args.args[0]["max_filesize"] == config.MAX_AUDIO_SOURCE_BYTES
    finally:
        service.shutdown()


def test_search_uses_explicit_provider_search_extractors():
    service = MusicService()
    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.extract_info.return_value = {"entries": []}
            service._search_youtube("plain search text", 5)
            assert instance.extract_info.call_args.args[0] == "ytsearch10:plain search text"
    finally:
        service.shutdown()



def test_music_url_allowlist_accepts_soundcloud_api_track_urls():
    assert MusicService._is_allowed_music_url(
        "https://api-v2.soundcloud.com/tracks/123"
    )
    assert MusicService._is_allowed_music_url(
        "https://www.youtube.com/watch?v=example"
    )


def test_music_url_allowlist_rejects_credentials_and_nonstandard_ports():
    assert not MusicService._is_allowed_music_url(
        "https://user:password@youtube.com/watch?v=example"
    )
    assert not MusicService._is_allowed_music_url(
        "https://youtube.com:8443/watch?v=example"
    )



def test_music_search_logs_query_length_without_logging_user_text(caplog):
    caplog.set_level("DEBUG", logger="music.provider")
    service = MusicService()
    private_query = "private lyric phrase must not appear in logs"
    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.extract_info.return_value = {"entries": []}
            service._search_youtube(private_query, 5)
    finally:
        service.shutdown()

    assert private_query not in caplog.text
    assert f"query_len={len(private_query)}" in caplog.text


def test_emergency_shutdown_does_not_wait_for_executor_threads():
    from unittest.mock import Mock

    service = object.__new__(MusicService)
    service._candidate_executor = Mock()
    service._search_executor = Mock()

    service.shutdown_now()

    service._candidate_executor.shutdown.assert_called_once_with(
        wait=False,
        cancel_futures=True,
    )
    service._search_executor.shutdown.assert_called_once_with(
        wait=False,
        cancel_futures=True,
    )

def test_youtube_data_api_enriches_video_statistics_in_one_bounded_call(monkeypatch):
    import config
    from types import SimpleNamespace

    monkeypatch.setattr(config, "YOUTUBE_API_KEY", "test-api-key", raising=False)
    service = MusicService()
    results = [{
        "source": "YouTube",
        "track_id": "video-1",
        "title": "Artist - Song",
        "artist": "Artist",
    }]
    response = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {
            "items": [{
                "id": "video-1",
                "snippet": {
                    "channelTitle": "Artist - Topic",
                    "channelId": "channel-1",
                    "publishedAt": "2026-11-01T12:00:00Z",
                    "liveBroadcastContent": "none",
                },
                "statistics": {
                    "viewCount": "123456",
                    "likeCount": "789",
                },
                "contentDetails": {
                    "duration": "PT3M20S",
                },
            }]
        },
    )

    try:
        with patch("services.music_service.requests.get", return_value=response) as mocked_get:
            enriched = service._enrich_youtube_metadata(results)
    finally:
        service.shutdown()

    assert enriched[0]["view_count"] == 123456
    assert enriched[0]["like_count"] == 789
    assert enriched[0]["channel"] == "Artist - Topic"
    assert enriched[0]["channel_id"] == "channel-1"
    assert enriched[0]["upload_date"] == "20261101"
    assert enriched[0]["live_status"] == "none"
    assert enriched[0]["duration"] == 200
    mocked_get.assert_called_once()
    assert mocked_get.call_args.kwargs["timeout"] == (2.0, 4.0)
    assert mocked_get.call_args.kwargs["params"]["id"] == "video-1"
    assert mocked_get.call_args.kwargs["params"]["part"] == "snippet,statistics,contentDetails"
    assert mocked_get.call_args.kwargs["params"]["key"] == "test-api-key"


def test_youtube_search_preserves_available_publication_and_channel_metadata():
    service = MusicService()
    entry = {
        "id": "video-id",
        "title": "Artist - Song",
        "uploader": "Artist - Topic",
        "uploader_id": "channel-id",
        "channel": "Artist - Topic",
        "channel_id": "channel-id",
        "view_count": 12345,
        "like_count": 678,
        "upload_date": "20261101",
        "duration": 180,
        "url": "video-id",
        "webpage_url": "https://www.youtube.com/watch?v=video-id",
    }

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.extract_info.return_value = {
                "entries": [
                    entry,
                    {
                        "id": "video-id-2",
                        "title": "Artist - Song Two",
                        "uploader": "Artist",
                        "duration": 180,
                        "url": "https://rr.googlevideo.com/videoplayback",
                    },
                ]
            }
            results = service._search_youtube("Artist Song", 5)
    finally:
        service.shutdown()

    assert results
    assert results[0]["track_id"] == "video-id"
    assert results[0]["url"] == "https://www.youtube.com/watch?v=video-id"
    assert results[0]["channel"] == "Artist - Topic"
    assert results[0]["channel_id"] == "channel-id"
    assert results[0]["view_count"] == 12345
    assert results[0]["like_count"] == 678
    assert results[0]["upload_date"] == "20261101"
    assert results[1]["url"] == "https://www.youtube.com/watch?v=video-id-2"


def test_audio_provider_rate_limiters_are_isolated():
    from unittest.mock import Mock

    service = MusicService()
    soundcloud_gate = Mock(return_value=True)
    youtube_gate = Mock(return_value=True)
    service._soundcloud_rate_limiter.acquire = soundcloud_gate
    service._youtube_rate_limiter.acquire = youtube_gate
    entry = {
        "id": "provider-id",
        "title": "Artist - Song",
        "uploader": "Artist",
        "duration": 120,
        "url": "provider-id",
        "webpage_url": "https://soundcloud.com/artist/song",
    }

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.extract_info.return_value = {"entries": [entry]}
            soundcloud_results = service._search_soundcloud("Artist Song", 3)
            soundcloud_gate.assert_called_once()
            youtube_gate.assert_not_called()
            assert soundcloud_results[0]["url"] == "https://soundcloud.com/artist/song"

            soundcloud_gate.reset_mock()
            youtube_gate.reset_mock()
            instance.extract_info.return_value = {
                "entries": [{
                    **entry,
                    "webpage_url": "https://www.youtube.com/watch?v=provider-id",
                }]
            }
            youtube_results = service._search_youtube("Artist Song", 3)
            youtube_gate.assert_called_once()
            soundcloud_gate.assert_not_called()
            assert youtube_results[0]["url"] == "https://www.youtube.com/watch?v=provider-id"
    finally:
        service.shutdown()


def test_candidate_search_skips_all_provider_work_when_already_cancelled():
    import threading
    from unittest.mock import Mock

    service = MusicService()
    cancel_event = threading.Event()
    cancel_event.set()
    try:
        service._candidate_executor.submit = Mock()
        service._vk_public_service.search_track = Mock()

        result = service.search_candidates(
            [{"artist": "Artist", "title": "Song"}],
            cancel_event=cancel_event,
        )

        assert result is None
        service._candidate_executor.submit.assert_not_called()
        service._vk_public_service.search_track.assert_not_called()
    finally:
        service.shutdown()


def test_candidate_search_does_not_start_vk_fallback_after_cancellation():
    import threading
    from concurrent.futures import Future
    from unittest.mock import Mock, patch

    service = MusicService()
    cancel_event = threading.Event()
    first = Future()
    second = Future()
    first.set_result([])
    second.set_result([])
    service._candidate_executor.submit = Mock(side_effect=[first, second])
    service._vk_public_service.search_track = Mock(return_value=[])
    
    def complete_then_cancel(futures, **_kwargs):
        cancel_event.set()
        return set(futures), set()

    try:
        with patch("services.music_service.wait", side_effect=complete_then_cancel):
            result = service.search_candidates(
                [{"artist": "Artist", "title": "Song"}],
                cancel_event=cancel_event,
            )

        assert result is None
        service._vk_public_service.search_track.assert_not_called()
    finally:
        service.shutdown()


def test_candidate_title_match_does_not_use_artist_tokens():
    service = MusicService()
    try:
        assert not service._candidate_title_matches(
            {
                "title": "Unrelated Recording",
                "artist": "Target Song",
            },
            {"artist": "Another Artist", "title": "Target Song"},
        )
    finally:
        service.shutdown()


def test_variant_filter_uses_word_boundaries_and_requested_variant():
    results = [
        {"title": "Olive Tree", "url": "https://example.com/olive"},
        {"title": "Song Instrumentalist", "url": "https://example.com/instrumentalist"},
        {"title": "Song Karaoke Version", "url": "https://example.com/karaoke"},
        {"title": "Song (Instrumental)", "url": "https://example.com/minus"},
    ]

    filtered = MusicService._filter_unwanted_variants(results, "Artist Song")

    assert [item["title"] for item in filtered] == [
        "Olive Tree",
        "Song Instrumentalist",
    ]
    assert MusicService._filter_unwanted_variants(
        results,
        "Artist Song karaoke",
    ) == results
    assert MusicService._filter_unwanted_variants(
        results,
        "Artist Song instrumental",
    ) == results


def test_vk_candidate_fallback_is_saved_in_search_cache():
    from unittest.mock import Mock

    class SearchCache:
        def __init__(self):
            self.entries = {}

        def get_search(self, provider, query, max_results):
            return self.entries.get((provider, query, max_results))

        def set_search(self, provider, query, max_results, results):
            self.entries[(provider, query, max_results)] = results

        def close(self):
            pass

    service = MusicService()
    cache = SearchCache()
    service._music_cache = cache
    service._search_youtube = Mock(return_value=[])
    service._search_soundcloud = Mock(return_value=[])
    vk_results = [{
        "title": "Song",
        "artist": "Artist",
        "url": "https://vk.com/wall-123_456",
        "source": "VK",
    }]
    vk_search = Mock(return_value=vk_results)
    service._vk_public_service.search_track = vk_search

    try:
        candidates = [{"artist": "Artist", "title": "Song"}]
        result = service.search_candidates(candidates, max_results=3)
        cached_result = service.search_candidates(candidates, max_results=3)
    finally:
        service.shutdown()

    assert len(result) == 1
    assert result[0]["title"] == "Song"
    assert result[0]["artist"] == "Artist"
    assert result[0]["url"] == "https://vk.com/wall-123_456"
    assert result[0]["source"] == "VK"
    assert result[0]["matched_song"] == "Artist — Song"
    assert vk_results == [{
        "title": "Song",
        "artist": "Artist",
        "url": "https://vk.com/wall-123_456",
        "source": "VK",
    }]
    assert cached_result == result
    vk_search.assert_called_once()
    service._search_youtube.assert_called_once()
    service._search_soundcloud.assert_called_once()


def test_candidate_search_passes_cancellation_to_vk_fallback():
    import threading
    from concurrent.futures import Future
    from unittest.mock import Mock

    service = MusicService()
    cancel_event = threading.Event()
    youtube_future = Future()
    soundcloud_future = Future()
    youtube_future.set_result([])
    soundcloud_future.set_result([])
    service._candidate_executor.submit = Mock(
        side_effect=[youtube_future, soundcloud_future]
    )
    service._vk_public_service.search_track = Mock(return_value=[])

    try:
        result = service.search_candidates(
            [{"artist": "Artist", "title": "Song"}],
            cancel_event=cancel_event,
        )
        assert result is None
        service._vk_public_service.search_track.assert_called_once_with(
            "Artist",
            "Song",
            max_results=2,
            cancel_event=cancel_event,
        )
    finally:
        service.shutdown()


def test_vk_search_stops_after_cancellation_during_public_search():
    import threading
    from unittest.mock import MagicMock, patch

    from services.vk_public_music_service import VKPublicMusicService

    cancel_event = threading.Event()
    response = MagicMock()
    response.status = 200

    def read_response(_limit):
        cancel_event.set()
        return b"<html></html>"

    response.read.side_effect = read_response
    response.__enter__.return_value = response
    response.__exit__.return_value = False

    with patch(
        "services.vk_public_music_service.urlopen",
        return_value=response,
    ), patch(
        "services.vk_public_music_service.yt_dlp.YoutubeDL",
    ) as mocked_ydl:
        result = VKPublicMusicService().search_track(
            "Artist",
            "Song",
            cancel_event=cancel_event,
        )

    assert result is None
    mocked_ydl.assert_not_called()

def test_shazam_recognition_falls_back_when_concurrency_limit_is_full(monkeypatch):
    from unittest.mock import Mock

    service = MusicService()
    recognizer = Mock()
    monkeypatch.setattr(service, "_recognize_shazam_async", recognizer)
    assert service._shazam_semaphore.acquire(blocking=False)
    assert service._shazam_semaphore.acquire(blocking=False)

    try:
        assert service.recognize("voice.ogg") is None
        recognizer.assert_not_called()
    finally:
        service._shazam_semaphore.release()
        service._shazam_semaphore.release()
        service.shutdown()




def test_candidate_title_match_ignores_short_stopwords():
    candidate = {"artist": "Время и Стекло", "title": "На стиле"}
    unrelated = {"artist": "RID - SO2", "title": "На Плаге"}

    assert not MusicService._candidate_title_matches(unrelated, candidate)
    assert MusicService._candidate_title_overlap(unrelated, candidate) == 0.0


def test_candidate_title_match_accepts_full_artist_and_title_in_video_title():
    candidate = {"artist": "Время и Стекло", "title": "На стиле"}
    track = {
        "artist": "YouTube",
        "title": "Время и Стекло - На Стиле (Official Video)",
    }

    assert MusicService._candidate_title_matches(track, candidate)
    assert MusicService._candidate_artist_in_title(
        candidate["artist"],
        track["title"],
    )


def test_search_candidates_rejects_wrong_artist_with_shared_stopword_title():
    service = MusicService()
    try:
        service._search_youtube = lambda query, max_results: [{
            "artist": "RID - SO2",
            "title": "На Плаге",
            "url": "https://youtube.com/wrong-artist",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results: []

        result = service.search_candidates(
            [{"artist": "Время и Стекло", "title": "На стиле"}],
            max_results=5,
        )
    finally:
        service.shutdown()

    assert result is None


def test_search_candidates_accepts_artist_named_in_full_video_title():
    service = MusicService()
    try:
        service._search_youtube = lambda query, max_results: [{
            "artist": "YouTube",
            "title": "Время и Стекло - На Стиле (Official Video)",
            "url": "https://youtube.com/right-artist",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results: []

        result = service.search_candidates(
            [{"artist": "Время и Стекло", "title": "На стиле"}],
            max_results=5,
        )
    finally:
        service.shutdown()

    assert result
    assert result[0]["url"] == "https://youtube.com/right-artist"



def test_search_candidates_rejects_exact_title_when_provider_artist_conflicts():
    service = MusicService()
    try:
        service._search_youtube = lambda query, max_results: [{
            "artist": "Metallica",
            "channel": "Metallica",
            "title": "Halo",
            "url": "https://youtube.com/wrong-artist-exact-title",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results: []

        result = service.search_candidates(
            [{"artist": "Beyonce", "title": "Halo"}],
            max_results=5,
        )
    finally:
        service.shutdown()

    assert result is None



@pytest.mark.parametrize("title", ["Halo", "Love Story"])
def test_search_candidates_rejects_short_exact_title_without_artist_match(title):
    service = MusicService()
    try:
        service._search_youtube = lambda query, max_results: [{
            "artist": "YouTube",
            "channel": "YouTube",
            "title": title,
            "url": "https://youtube.com/wrong-short-title",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results: []

        result = service.search_candidates(
            [{"artist": "Beyonce", "title": title}],
            max_results=5,
        )
    finally:
        service.shutdown()

    assert result is None


def test_search_candidates_allows_exact_title_with_three_significant_words():
    service = MusicService()
    try:
        service._search_youtube = lambda query, max_results: [{
            "artist": "YouTube",
            "channel": "YouTube",
            "title": "Never Gonna Leave",
            "url": "https://youtube.com/three-word-title",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results: []

        result = service.search_candidates(
            [{"artist": "Beyonce", "title": "Never Gonna Leave"}],
            max_results=5,
        )
    finally:
        service.shutdown()

    assert result
    assert result[0]["url"] == "https://youtube.com/three-word-title"


def test_search_candidates_keeps_matching_artist_when_channel_conflicts():
    service = MusicService()
    try:
        service._search_youtube = lambda query, max_results: [{
            "artist": "Beyonce",
            "channel": "Metallica",
            "title": "Halo",
            "url": "https://youtube.com/matching-artist",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results: []

        result = service.search_candidates(
            [{"artist": "Beyonce", "title": "Halo"}],
            max_results=5,
        )
    finally:
        service.shutdown()

    assert result
    assert result[0]["url"] == "https://youtube.com/matching-artist"



def test_vk_candidate_fallback_continues_when_first_lyric_candidate_has_no_results():
    from unittest.mock import Mock

    service = MusicService()
    service._search_youtube = Mock(return_value=[])
    service._search_soundcloud = Mock(return_value=[])
    vk_result = {
        "title": "Second Song",
        "artist": "Second Artist",
        "url": "https://vk.com/wall-123_456",
        "source": "VK",
    }
    vk_search = Mock(side_effect=[[], [vk_result]])
    service._vk_public_service.search_track = vk_search

    try:
        result = service.search_candidates(
            [
                {"artist": "First Artist", "title": "First Song"},
                {"artist": "Second Artist", "title": "Second Song"},
            ],
            max_results=3,
        )
    finally:
        service.shutdown()

    assert result
    assert result[0]["url"] == vk_result["url"]
    assert result[0]["matched_song"] == "Second Artist — Second Song"
    assert vk_search.call_count == 2
    assert vk_search.call_args_list[0].args == ("First Artist", "First Song")
    assert vk_search.call_args_list[1].args == ("Second Artist", "Second Song")
