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
    from services import music_service as music_module

    for limiter in (
        music_module._YOUTUBE_RATE_LIMITER,
        music_module._SOUNDCLOUD_RATE_LIMITER,
        music_module._YOUTUBE_STATS_RATE_LIMITER,
    ):
        monkeypatch.setattr(limiter, "_next_allowed_at", 0.0)


def test_yt_dlp_log_sanitizer_redacts_source_urls():
    from services.music_service import _YtDlpLogger

    message = "Download failed: https://example.com/audio?token=secret"
    sanitized = _YtDlpLogger._sanitize(message)

    assert sanitized == "Download failed: [url]"
    assert "secret" not in sanitized


def test_provider_titles_recover_artist_for_youtube_and_soundcloud():
    youtube = MusicService._normalise_provider_track_identity({
        "title": "L3ntxr - ShadowFiend",
        "artist": None,
        "source": "YouTube",
    })
    soundcloud = MusicService._normalise_provider_track_identity({
        "title": "Mimimamumu мимимамуму „Я трахал суку, ей было 40“",
        "artist": None,
        "source": "SoundCloud",
    })
    joined_hyphen = MusicService._normalise_provider_track_identity({
        "title": "M0rry$-Ando Flama🔥",
        "artist": None,
        "source": "YouTube",
    })
    provider_label = MusicService._normalise_provider_track_identity({
        "title": "Artist - Song Title",
        "artist": "YouTube",
        "source": "YouTube",
    })

    assert youtube["artist"] == "L3ntxr"
    assert youtube["title"] == "ShadowFiend"
    assert youtube["provider_title"] == "L3ntxr - ShadowFiend"
    assert soundcloud["artist"] == "Mimimamumu мимимамуму"
    assert soundcloud["title"] == "Я трахал суку, ей было 40"
    assert joined_hyphen["artist"] == "M0rry$-Ando"
    assert joined_hyphen["title"] == "Flama🔥"
    assert provider_label["artist"] == "Artist"
    assert provider_label["title"] == "Song Title"
    assert provider_label["provider_artist"] == "YouTube"


def test_ranked_provider_result_keeps_parsed_artist_for_card_and_download():
    service = MusicService()
    service._resolve_flat_candidate_metadata = lambda results, cancel_event=None: results
    service._enrich_youtube_metadata = lambda results, cancel_event=None: results

    try:
        results = service._rank_raw_candidates(
            [{
                "title": "L3ntxr - ShadowFiend",
                "artist": None,
                "url": "https://youtube.com/watch?v=shadowfiend123",
                "source": "YouTube",
                "is_flat": True,
            }],
            "ShadowFiend",
            expected=None,
            max_results=5,
        )
    finally:
        service.shutdown()

    assert results
    assert results[0]["artist"] == "L3ntxr"
    assert results[0]["title"] == "ShadowFiend"


def test_provider_rate_limiter_spaces_requests_and_observes_cancellation():
    import time

    from services.music_service import _ProviderRateLimiter

    limiter = _ProviderRateLimiter(0.08)
    assert limiter.acquire(timeout=0.5)

    started_at = time.monotonic()
    assert limiter.acquire(timeout=0.5)
    assert time.monotonic() - started_at >= 0.06
    # Without a cancellation event, the caller timeout still bounds the wait.
    assert not limiter.acquire(timeout=0.01)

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


@pytest.mark.parametrize(
    ("message", "expected_reason"),
    [
        ("Sign in to confirm you’re not a bot.", "youtube_bot_check"),
        ("Bot-check required before download.", "youtube_bot_check"),
        ("Sign in to view this video.", "youtube_sign_in_required"),
    ],
)
def test_youtube_sign_in_restrictions_report_a_non_retryable_source_failure(
    tmp_path,
    caplog,
    message,
    expected_reason,
):
    service = MusicService()
    output_path = tmp_path / "youtube-track"
    failure_reasons = []

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.download.side_effect = yt_dlp.utils.DownloadError(message)
            result = service.download(
                "https://www.youtube.com/watch?v=abc12345678",
                output_path,
                on_failure=failure_reasons.append,
            )
    finally:
        service.shutdown()

    assert result is None
    assert failure_reasons == [expected_reason]
    assert f"reason={expected_reason}" in caplog.text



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
                (set(), {soundcloud_future, youtube_future}),
            ],
        ) as mocked_wait:
            result = service.search("some song")

        assert result is None
        from services.music_service import _music_search_retry_reserve
        from services.text_normalization import deobfuscated_text_variants

        expected_primary_budget = (
            8
            + 2
            - _music_search_retry_reserve(
                deobfuscated_text_variants("some song")[:2]
            )
            - 2
        )
        assert mocked_wait.call_count == 3
        assert mocked_wait.call_args_list[0].kwargs["timeout"] == pytest.approx(
            expected_primary_budget,
            abs=0.01,
        )
        assert mocked_wait.call_args_list[1].kwargs["timeout"] <= expected_primary_budget
        assert mocked_wait.call_args_list[2].kwargs["timeout"] == 2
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


def test_soundcloud_search_uses_persistent_yt_dlp_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data", raising=False)
    service = MusicService()

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            mocked_ydl.return_value.__enter__.return_value.extract_info.return_value = {
                "entries": [],
            }
            service._search_soundcloud("some song", 5)
            options = mocked_ydl.call_args.args[0]
    finally:
        service.shutdown()

    assert options["cachedir"] == str(tmp_path / "cache" / "yt-dlp")


def test_soundcloud_metadata_resolution_uses_persistent_yt_dlp_cache(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data", raising=False)
    service = MusicService()
    candidate = {
        "source": "SoundCloud",
        "url": "https://soundcloud.com/example/track",
    }

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            mocked_ydl.return_value.__enter__.return_value.extract_info.return_value = {
                "artist": "Artist",
            }
            service._extract_candidate_metadata(candidate)
            options = mocked_ydl.call_args.args[0]
    finally:
        service.shutdown()

    assert options["cachedir"] == str(tmp_path / "cache" / "yt-dlp")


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


def test_search_candidates_uses_clean_metadata_for_matching_without_mutating_candidate(monkeypatch):
    from services import music_service as music_module

    assessed = []
    original_assess = music_module.assess_music_candidate

    def capture_assessment(track, expected=None, *, query=None):
        assessed.append((expected, query))
        return original_assess(track, expected, query=query)

    monkeypatch.setattr(music_module, "assess_music_candidate", capture_assessment)
    service = MusicService()
    candidate = {
        "artist": "Artist [Prod. by Producer]",
        "title": "Song Title (Official Video)",
    }
    try:
        service._search_youtube = lambda query, max_results, **_kwargs: [{
            "artist": "YouTube",
            "title": "Artist - Song Title",
            "url": "https://youtube.com/clean-metadata-match",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results, **_kwargs: []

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
    assert assessed[-1] == (
        {"artist": "Artist", "title": "Song Title"},
        "Artist Song Title",
    )


def test_search_candidates_clean_genius_annotations_without_ranked_cache_queries():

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
    service._search_youtube = lambda query, _limit, **_kwargs: calls.append(("YouTube", query)) or []
    service._search_soundcloud = lambda query, _limit, **_kwargs: calls.append(("SoundCloud", query)) or []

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
    assert cache.queries == []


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
        def fake_youtube(query, max_results, **_kwargs):
            calls.append(("YouTube", query))
            return [{
                "title": f"{query} Ночная дорога official audio",
                "artist": "YouTube",
                "url": f"https://youtube.com/{query.replace(' ', '-')}",
                "source": "YouTube",
            }]

        def fake_soundcloud(query, max_results, **_kwargs):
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
        def fake_youtube(query, max_results, **_kwargs):
            calls.append(("YouTube", query))
            return [{
                "title": "Eminem - Love The Way You Lie ft. Rihanna (Official Audio)",
                "artist": "Eminem",
                "url": "https://youtube.com/exact-track",
                "source": "YouTube",
            }]

        def fake_soundcloud(query, max_results, **_kwargs):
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
        service._search_youtube = lambda query, max_results, **_kwargs: [{
            "title": "Unrelated viral song",
            "artist": "Another Artist",
            "url": "https://youtube.com/unrelated",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results, **_kwargs: []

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


def test_candidate_search_waits_for_second_provider_even_after_first_page():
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
        assert mocked_wait.call_args_list[1].kwargs["timeout"] > 6.0
    finally:
        service.shutdown()


def test_candidate_search_uses_extended_shared_deadline():
    from concurrent.futures import FIRST_COMPLETED, Future
    from unittest.mock import Mock, patch
    from services.music_service import CANDIDATE_SEARCH_TIMEOUT

    service = MusicService()
    service._candidate_executor.submit = Mock(
        side_effect=lambda *_args, **_kwargs: Future()
    )
    retry_reserve = min(2.0, CANDIDATE_SEARCH_TIMEOUT * 0.2)
    expected_primary_budget = CANDIDATE_SEARCH_TIMEOUT - retry_reserve
    try:
        with (
            patch(
                "services.music_service.deobfuscated_text_variants",
                return_value=[],
            ),
            patch(
                "services.music_service.wait",
                side_effect=lambda futures, **_kwargs: (set(), set(futures)),
            ) as mocked_wait,
        ):
            result = service.search_candidates(
                [{"artist": "Исполнитель", "title": "Песня"}],
            )
        assert result is None
        assert mocked_wait.call_count == 1
        assert (
            mocked_wait.call_args_list[0].kwargs["timeout"]
            <= expected_primary_budget
        )
        assert (
            mocked_wait.call_args_list[0].kwargs["timeout"]
            > expected_primary_budget - 1
        )
        assert mocked_wait.call_args_list[0].kwargs["return_when"] == FIRST_COMPLETED
        assert CANDIDATE_SEARCH_TIMEOUT == 10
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
                (set(), {soundcloud_future}),
            ],
        ) as mocked_wait:
            results = service.search("wanted song")

        assert mocked_wait.call_count == 3
        assert len(results) == 1
        assert results[0]["url"] == youtube_result[0]["url"]
        assert results[0]["match_confidence"] == "high"
        assert results[0]["originality_score"] == 0.65
    finally:
        service.shutdown()



def test_candidate_search_logs_timeout_after_waiting_for_second_provider(caplog):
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

    assert "[MUSIC][CANDIDATE][TIMEOUT]" in caplog.text
    assert "[MUSIC][CANDIDATE][EARLY_STOP]" not in caplog.text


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

    assert "[MUSIC][CANDIDATE][TIMEOUT]" in caplog.text
    assert "[MUSIC][CANDIDATE][EARLY_STOP]" not in caplog.text
    assert "[MUSIC][CANDIDATE][LATE_COMPLETION]" in caplog.text
    assert "source=SoundCloud status=success results=1" in caplog.text



def test_music_search_accepts_only_youtube_and_soundcloud_urls():
    assert MusicService._is_allowed_music_url("https://www.youtube.com/watch?v=abc")
    assert MusicService._is_allowed_music_url("https://soundcloud.com/artist/track")
    assert not MusicService._is_allowed_music_url("https://vk.com/wall-123_456")
    assert not MusicService._is_allowed_music_url(
        "https://cs1-123.vkuseraudio.net/audio/example.m4a"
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
    assert mocked_get.call_args.kwargs["timeout"] == (1.0, 2.0)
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

        result = service.search_candidates(
            [{"artist": "Artist", "title": "Song"}],
            cancel_event=cancel_event,
        )

        assert result is None
        service._candidate_executor.submit.assert_not_called()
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


def test_shazam_recognition_falls_back_when_concurrency_limit_is_full(monkeypatch, caplog):
    from unittest.mock import Mock

    service = MusicService()
    recognizer = Mock()
    monkeypatch.setattr(service, "_recognize_shazam_async", recognizer)
    assert service._shazam_semaphore.acquire(blocking=False)
    assert service._shazam_semaphore.acquire(blocking=False)

    try:
        import logging

        with caplog.at_level(logging.INFO, logger="music.provider"):
            assert service.recognize("voice.ogg") is None
        recognizer.assert_not_called()
        assert "[MUSIC][SHAZAM][BUSY]" in caplog.text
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
        service._search_youtube = lambda query, max_results, **_kwargs: [{
            "artist": "RID - SO2",
            "title": "На Плаге",
            "url": "https://youtube.com/wrong-artist",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results, **_kwargs: []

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
        service._search_youtube = lambda query, max_results, **_kwargs: [{
            "artist": "YouTube",
            "title": "Время и Стекло - На Стиле (Official Video)",
            "url": "https://youtube.com/right-artist",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results, **_kwargs: []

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
        service._search_youtube = lambda query, max_results, **_kwargs: [{
            "artist": "Metallica",
            "channel": "Metallica",
            "title": "Halo",
            "url": "https://youtube.com/wrong-artist-exact-title",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results, **_kwargs: []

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
        service._search_youtube = lambda query, max_results, **_kwargs: [{
            "artist": "YouTube",
            "channel": "YouTube",
            "title": title,
            "url": "https://youtube.com/wrong-short-title",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results, **_kwargs: []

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
        service._search_youtube = lambda query, max_results, **_kwargs: [{
            "artist": "YouTube",
            "channel": "YouTube",
            "title": "Never Gonna Leave",
            "url": "https://youtube.com/three-word-title",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results, **_kwargs: []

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
        service._search_youtube = lambda query, max_results, **_kwargs: [{
            "artist": "Beyonce",
            "channel": "Metallica",
            "title": "Halo",
            "url": "https://youtube.com/matching-artist",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results, **_kwargs: []

        result = service.search_candidates(
            [{"artist": "Beyonce", "title": "Halo"}],
            max_results=5,
        )
    finally:
        service.shutdown()

    assert result
    assert result[0]["url"] == "https://youtube.com/matching-artist"



def test_search_splits_artist_title_and_filters_wrong_artist():
    from concurrent.futures import Future
    from unittest.mock import Mock

    service = MusicService()
    expected = service._split_artist_title("Кино - Группа крови")
    assert expected == {"artist": "Кино", "title": "Группа крови"}
    assert service._split_artist_title("Blink-182 - What's My Age Again") == {
        "artist": "Blink-182", "title": "What's My Age Again"
    }
    assert service._split_artist_title("длинный фрагмент текста песни — который содержит более восьми слов в запросе") is None

    tracks = [
        {"title": "Группа крови", "artist": "Кино", "url": "https://youtube.com/watch?v=right", "source": "YouTube"},
        {"title": "Группа крови", "artist": "Другой артист", "url": "https://youtube.com/watch?v=wrong", "source": "YouTube"},
    ]
    soundcloud, youtube = Future(), Future()
    soundcloud.set_result([])
    youtube.set_result(tracks)
    service._search_executor.submit = Mock(side_effect=[soundcloud, youtube])
    service._enrich_youtube_metadata = lambda results, **_kwargs: results
    try:
        found = service.search("Кино - Группа крови")
        assert [item["artist"] for item in found] == ["Кино"]
    finally:
        service.shutdown()


def test_search_passes_local_cancel_event_to_youtube_metadata_enrichment():
    import threading
    from concurrent.futures import Future
    from unittest.mock import Mock

    service = MusicService()
    soundcloud, youtube = Future(), Future()
    soundcloud.set_result([])
    youtube.set_result([{
        "title": "Song",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=cancel-event-test",
        "source": "YouTube",
        "track_id": "cancel-event-test",
    }])
    service._search_executor.submit = Mock(side_effect=[soundcloud, youtube])
    received = []

    def enrich(results, *, cancel_event=None):
        received.append(cancel_event)
        return results

    service._enrich_youtube_metadata = enrich
    try:
        # Use an explicit identity so this test isolates cancellation-event
        # propagation rather than relying on unrelated lyric-title matching.
        results = service.search("Artist - Song")
    finally:
        service.shutdown()

    assert results
    assert len(received) == 1
    assert isinstance(received[0], threading.Event)


def test_search_fallback_without_expected_keeps_lyric_fragment_matches():
    tracks = [
        {"title": "Official Music Video", "artist": "Artist", "url": "https://youtube.com/watch?v=fragment", "source": "YouTube"}
    ]
    assert MusicService._filter_relevant_candidates(tracks, None) == tracks


def test_music_service_semaphores_and_rate_limiters_are_shared():
    first = MusicService()
    second = MusicService()
    try:
        assert first._youtube_metadata_semaphore is second._youtube_metadata_semaphore
        assert first._youtube_search_semaphore is second._youtube_search_semaphore
        assert first._soundcloud_search_semaphore is second._soundcloud_search_semaphore
        assert first._download_semaphore is second._download_semaphore
        assert first._shazam_semaphore is second._shazam_semaphore
        assert first._youtube_rate_limiter is second._youtube_rate_limiter
        assert first._soundcloud_rate_limiter is second._soundcloud_rate_limiter
        assert first._youtube_stats_rate_limiter is second._youtube_stats_rate_limiter
    finally:
        first.shutdown()
        second.shutdown()


def test_soundcloud_search_capacity_and_provider_slot_wait_timeout():
    import services.music_service as music_module

    service = MusicService()
    acquired = 0
    try:
        assert music_module.PROVIDER_SLOT_WAIT_TIMEOUT == 2.0
        for _ in range(3):
            assert service._soundcloud_search_semaphore.acquire(blocking=False)
            acquired += 1
        assert not service._soundcloud_search_semaphore.acquire(blocking=False)
    finally:
        for _ in range(acquired):
            service._soundcloud_search_semaphore.release()
        service.shutdown()


def test_enrich_youtube_metadata_retries_transient_503(monkeypatch):
    from unittest.mock import Mock
    from types import SimpleNamespace
    import requests
    import services.music_service as music_module

    monkeypatch.setattr(config, "YOUTUBE_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(music_module.time, "sleep", lambda _seconds: None)
    service = MusicService()
    monkeypatch.setattr(service._youtube_stats_rate_limiter, "_next_allowed_at", 0.0)

    def response(status, payload=None):
        def raise_for_status():
            if status >= 400:
                raise requests.HTTPError(f"HTTP {status}")
        return SimpleNamespace(status_code=status, json=lambda: payload or {"items": []}, raise_for_status=raise_for_status)

    get = Mock(side_effect=[response(503), response(200, {"items": [{"id": "v1", "snippet": {"channelTitle": "Artist"}, "statistics": {"viewCount": "12"}}]})])
    monkeypatch.setattr(music_module.requests, "get", get)
    try:
        tracks = [{"source": "YouTube", "track_id": "v1", "title": "Song", "url": "https://youtube.com/watch?v=v1"}]
        result = service._enrich_youtube_metadata(tracks)
    finally:
        service.shutdown()

    assert get.call_count == 2
    assert result[0]["view_count"] == 12


def test_search_explicit_expected_uses_isolated_raw_cache_key():
    from concurrent.futures import Future
    from unittest.mock import Mock

    class Cache:
        def __init__(self):
            self.get_search = Mock(return_value=None)
            self.set_search = Mock()

        def close(self):
            pass

    service = MusicService()
    cache = Cache()
    service._music_cache = cache
    soundcloud, youtube = Future(), Future()
    soundcloud.set_result([])
    youtube.set_result([
        {
            "title": "Nightcall",
            "artist": "Kavinsky",
            "url": "https://youtube.com/watch?v=right",
            "source": "YouTube",
        },
        {
            "title": "Nightcall",
            "artist": "Different Artist",
            "url": "https://youtube.com/watch?v=wrong",
            "source": "YouTube",
        },
    ])
    service._search_executor.submit = Mock(side_effect=[soundcloud, youtube])
    service._enrich_youtube_metadata = lambda results, **_kwargs: results

    try:
        results = service.search(
            "same query",
            expected={"artist": "Kavinsky", "title": "Nightcall"},
        )
    finally:
        service.shutdown()

    assert [item["artist"] for item in results] == ["Kavinsky"]
    cache.get_search.assert_called_once_with(
        "audio_raw:v2:combined",
        "v2|same query|artist=Kavinsky|title=Nightcall",
        5,
    )
    cache.set_search.assert_called_once()
    cached_raw = cache.set_search.call_args.args[3]
    assert len(cached_raw) == 2
    assert all("ranking_score" not in item for item in cached_raw)


def test_shazam_recognize_passes_max_skew(monkeypatch):
    import asyncio
    import services.music_service as music_module

    calls = []

    class FakeShazam:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def recognize(self, filepath, max_skew=None):
            calls.append((filepath, max_skew))
            return {"track": {"title": "Song", "subtitle": "Artist"}}

    monkeypatch.setattr(music_module, "Shazam", FakeShazam)
    service = MusicService()
    try:
        result = asyncio.run(service._recognize_shazam_async("voice.ogg"))
    finally:
        service.shutdown()

    assert result == {"title": "Song", "artist": "Artist"}
    assert calls == [("voice.ogg", 1e-3)]


def test_shazam_signature_error_is_logged_without_traceback(monkeypatch, caplog):
    import asyncio
    import logging
    import services.music_service as music_module

    class SignatureError(Exception):
        pass

    class FakeShazam:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def recognize(self, filepath, max_skew=None):
            raise SignatureError("unsupported media")

    monkeypatch.setattr(music_module, "Shazam", FakeShazam)
    service = MusicService()
    try:
        with caplog.at_level(logging.WARNING, logger="music.provider"):
            result = asyncio.run(service._recognize_shazam_async("voice.ogg"))
    finally:
        service.shutdown()

    assert result is None
    assert "[MUSIC][SHAZAM][UNSUPPORTED_FORMAT]" in caplog.text
    assert "Traceback" not in caplog.text


def test_shazam_without_max_skew_support_falls_back_with_warning(monkeypatch, caplog):
    import asyncio
    import logging
    import services.music_service as music_module

    calls = []

    class FakeShazam:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def recognize(self, filepath):
            calls.append(filepath)
            return None

    monkeypatch.setattr(music_module, "Shazam", FakeShazam)
    service = MusicService()
    try:
        with caplog.at_level(logging.WARNING, logger="music.provider"):
            result = asyncio.run(service._recognize_shazam_async("voice.ogg"))
    finally:
        service.shutdown()

    assert result is None
    assert calls == ["voice.ogg"]
    assert "[MUSIC][SHAZAM][MAX_SKEW_UNSUPPORTED]" in caplog.text


def test_enrich_youtube_metadata_does_not_retry_non_transient_http_error(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import requests
    import services.music_service as music_module

    monkeypatch.setattr(config, "YOUTUBE_API_KEY", "test-key", raising=False)
    service = MusicService()
    monkeypatch.setattr(service._youtube_stats_rate_limiter, "_next_allowed_at", 0.0)

    def raise_404():
        raise requests.HTTPError("HTTP 404")

    response = SimpleNamespace(
        status_code=404,
        json=lambda: {},
        raise_for_status=raise_404,
    )
    get = Mock(return_value=response)
    monkeypatch.setattr(music_module.requests, "get", get)
    try:
        service._enrich_youtube_metadata([
            {
                "source": "YouTube",
                "track_id": "missing",
                "url": "https://youtube.com/watch?v=missing",
            }
        ])
    finally:
        service.shutdown()

    assert get.call_count == 1


def test_search_without_parsed_expected_rejects_unrelated_low_confidence_results():
    from concurrent.futures import Future
    from unittest.mock import Mock

    service = MusicService()
    soundcloud, youtube = Future(), Future()
    soundcloud.set_result([])
    youtube.set_result([{
        "title": "Official Music Video",
        "artist": "Uploader",
        "url": "https://youtube.com/watch?v=low-confidence",
        "source": "YouTube",
    }])
    service._search_executor.submit = Mock(side_effect=[soundcloud, youtube])
    service._enrich_youtube_metadata = lambda results, **_kwargs: results

    try:
        results = service.search(
            "несколько слов из длинного фрагмента текста песни без явного исполнителя"
        )
    finally:
        service.shutdown()

    assert results is None



def test_search_candidates_retries_mixed_script_title_after_no_verified_results(monkeypatch):
    monkeypatch.setattr(
        "services.music_service.config.MUSIC_CACHE_ENABLED",
        False,
        raising=False,
    )
    service = MusicService()
    calls = []
    track = {
        "title": "cuteplugg - gichik",
        "artist": "cuteplugg",
        "url": "https://youtube.com/watch?v=mixed-script-title",
        "source": "YouTube",
    }

    def youtube_search(query, max_results, cancel_event=None):
        calls.append(query)
        return [track] if "gichik" in query else []

    service._search_youtube = youtube_search
    service._search_soundcloud = (
        lambda query, max_results, cancel_event=None: []
    )
    try:
        results = service.search_candidates(
            [{"artist": "cuteplugg", "title": "Gи4иk"}],
            max_results=3,
        )
    finally:
        service.shutdown()

    assert results
    assert results[0]["url"] == track["url"]
    assert results[0]["matched_song"] == "cuteplugg — Gи4иk"
    assert any("гичик" in query for query in calls)
    assert any("gichik" in query for query in calls)



def test_search_candidates_retries_only_the_candidate_without_results(monkeypatch):
    monkeypatch.setattr(
        "services.music_service.config.MUSIC_CACHE_ENABLED",
        False,
        raising=False,
    )
    service = MusicService()
    calls = []
    first_track = {
        "title": "Artist - First Song",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=first-song",
        "source": "YouTube",
    }
    second_track = {
        "title": "Artist - gichik",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=second-song",
        "source": "YouTube",
    }

    def youtube_search(query, max_results, cancel_event=None):
        calls.append(query)
        if "First Song" in query:
            return [first_track]
        if "гичик" in query:
            return [second_track]
        return []

    service._search_youtube = youtube_search
    service._search_soundcloud = (
        lambda query, max_results, cancel_event=None: []
    )
    try:
        results = service.search_candidates(
            [
                {"artist": "Artist", "title": "First Song"},
                {"artist": "Artist", "title": "Gи4иk"},
            ],
            max_results=5,
        )
    finally:
        service.shutdown()

    assert {item["url"] for item in results} == {
        first_track["url"], second_track["url"],
    }
    assert any("гичик" in query for query in calls)



def test_artist_only_filter_keeps_requested_artist_and_rejects_explicit_conflicts():
    tracks = [
        {"title": "Popular hit", "artist": "Kavinsky"},
        {"title": "Uploader-only result", "artist": "YouTube"},
        {"title": "Unknown Artist upload", "artist": "Unknown Artist"},
        {"title": "Wrong artist", "artist": "Different Artist"},
        {"title": "Kavinsky - metadata-free upload", "artist": "YouTube"},
    ]

    filtered = MusicService._filter_relevant_candidates(
        tracks,
        {"artist": "Kavinsky"},
    )

    assert [item["title"] for item in filtered] == [
        "Popular hit",
        "Kavinsky - metadata-free upload",
    ]


def test_artist_only_search_uses_artist_aware_ranking():
    from concurrent.futures import Future
    from unittest.mock import Mock

    service = MusicService()
    soundcloud, youtube = Future(), Future()
    soundcloud.set_result([])
    youtube.set_result([
        {
            "title": "Low-view track",
            "artist": "Kavinsky",
            "view_count": 12,
            "url": "https://youtube.com/watch?v=low-view",
            "source": "YouTube",
        },
        {
            "title": "Popular hit",
            "artist": "Kavinsky",
            "view_count": 30_000_000,
            "url": "https://youtube.com/watch?v=popular-hit",
            "source": "YouTube",
        },
        {
            "title": "Wrong artist hit",
            "artist": "Different Artist",
            "view_count": 100_000_000,
            "url": "https://youtube.com/watch?v=wrong-artist",
            "source": "YouTube",
        },
    ])
    service._search_executor.submit = Mock(side_effect=[soundcloud, youtube])
    service._enrich_youtube_metadata = lambda results, **_kwargs: results

    try:
        results = service.search(
            "Kavinsky",
            expected={"artist": "Kavinsky"},
        )
    finally:
        service.shutdown()

    assert results[0]["title"] == "Popular hit"
    assert all(item["artist"] == "Kavinsky" for item in results)



def test_search_candidates_keeps_time_for_mixed_script_retry(monkeypatch):
    import time

    monkeypatch.setattr(
        "services.music_service.config.MUSIC_CACHE_ENABLED",
        False,
        raising=False,
    )
    monkeypatch.setattr(
        "services.music_service.CANDIDATE_SEARCH_TIMEOUT",
        1.2,
    )
    service = MusicService()
    calls = []
    track = {
        "title": "Artist — гичик",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=reserved-retry",
        "source": "YouTube",
    }

    def youtube_search(query, max_results, cancel_event=None):
        calls.append(query)
        if "Gи4иk" in query:
            time.sleep(1.0)
            return []
        if "гичик" in query:
            return [track]
        return []

    def soundcloud_search(query, max_results, cancel_event=None):
        if "Gи4иk" in query:
            time.sleep(1.0)
        return []

    service._search_youtube = youtube_search
    service._search_soundcloud = soundcloud_search

    try:
        results = service.search_candidates(
            [{"artist": "Artist", "title": "Gи4иk"}],
            max_results=3,
        )
    finally:
        service.shutdown()

    assert results
    assert results[0]["url"] == track["url"]
    assert any("гичик" in query for query in calls)



def test_search_waits_for_second_provider_when_first_fills_the_page(monkeypatch):
    import time
    from concurrent.futures import Future
    from unittest.mock import Mock

    monkeypatch.setattr(
        "services.music_service.PROVIDER_SEARCH_TIMEOUT",
        0.5,
    )
    monkeypatch.setattr(
        "services.music_service.PROVIDER_SEARCH_GRACE",
        0.05,
    )
    service = MusicService()
    soundcloud, youtube = Future(), Future()
    youtube.set_result([
        {
            "title": "Song",
            "artist": "Artist",
            "url": f"https://youtube.com/watch?v=fast-{index}",
            "source": "YouTube",
        }
        for index in range(5)
    ])
    service._search_executor.submit = Mock(side_effect=[soundcloud, youtube])
    service._enrich_youtube_metadata = lambda results, **_kwargs: results

    started = time.monotonic()
    try:
        results = service.search("Song", max_results=5)
        elapsed = time.monotonic() - started
    finally:
        service.shutdown()

    assert len(results) == 5
    assert 0.35 <= elapsed < 0.8
    assert soundcloud.cancelled()


def test_search_returns_partial_relevant_cache_hit_without_provider_search():
    from unittest.mock import Mock

    class Cache:
        def get_search(self, provider, query, max_results):
            assert (provider, query, max_results) == (
                "audio_raw:v2:combined",
                "v2|Kavinsky - Nightcall|artist=Kavinsky|title=Nightcall",
                5,
            )
            return [
                {
                    "title": "Nightcall",
                    "artist": "Kavinsky",
                    "url": f"https://youtube.com/watch?v=cached-{index}",
                    "source": "YouTube",
                }
                for index in range(3)
            ]

        def close(self):
            pass

    service = MusicService()
    service._music_cache = Cache()
    service._search_executor.submit = Mock(
        side_effect=AssertionError("provider search must not run on cache hit")
    )
    try:
        results = service.search("Kavinsky - Nightcall", max_results=5)
    finally:
        service.shutdown()

    assert results is not None
    assert len(results) == 3
    assert all(item["artist"] == "Kavinsky" for item in results)


def test_search_retries_deobfuscated_query_when_primary_has_no_relevant_results(
    monkeypatch,
):
    monkeypatch.setattr("services.music_service.PROVIDER_SEARCH_TIMEOUT", 0.6)
    monkeypatch.setattr("services.music_service.PROVIDER_SEARCH_GRACE", 0.2)
    service = MusicService()
    calls = []
    track = {
        "title": "Artist - гичик",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=deobfuscated-search",
        "source": "YouTube",
    }

    def provider(query, max_results, cancel_event=None):
        calls.append(query)
        return [track] if "гичик" in query else []

    service._search_youtube = provider
    service._search_soundcloud = provider
    try:
        results = service.search(
            "Artist Gи4иk",
            max_results=3,
            expected={"artist": "Artist", "title": "Gи4иk"},
        )
    finally:
        service.shutdown()

    assert results
    assert results[0]["url"] == track["url"]
    assert any("гичик" in query for query in calls)


def test_search_does_not_deobfuscate_retry_when_primary_has_results(monkeypatch):
    monkeypatch.setattr("services.music_service.PROVIDER_SEARCH_TIMEOUT", 0.6)
    monkeypatch.setattr("services.music_service.PROVIDER_SEARCH_GRACE", 0.2)
    service = MusicService()
    calls = []
    track = {
        "title": "Artist - Gи4иk",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=primary-result",
        "source": "YouTube",
    }

    def provider(query, max_results, cancel_event=None):
        calls.append(query)
        return [track]

    service._search_youtube = provider
    service._search_soundcloud = lambda *_args, **_kwargs: []
    try:
        results = service.search(
            "Artist Gи4иk",
            max_results=3,
            expected={"artist": "Artist", "title": "Gи4иk"},
        )
    finally:
        service.shutdown()

    assert results
    assert results[0]["url"] == track["url"]
    assert calls == ["Artist Gи4иk"]


def test_search_does_not_start_deobfuscation_retry_after_cancellation(monkeypatch):
    import threading

    monkeypatch.setattr("services.music_service.PROVIDER_SEARCH_TIMEOUT", 0.6)
    monkeypatch.setattr("services.music_service.PROVIDER_SEARCH_GRACE", 0.2)
    service = MusicService()
    cancel_event = threading.Event()
    calls = []

    def provider(query, max_results, cancel_event=None):
        calls.append(query)
        if cancel_event is not None:
            cancel_event.set()
        return []

    service._search_youtube = provider
    service._search_soundcloud = provider
    try:
        results = service.search(
            "Artist Gи4иk",
            max_results=3,
            cancel_event=cancel_event,
            expected={"artist": "Artist", "title": "Gи4иk"},
        )
    finally:
        service.shutdown()

    assert results is None
    assert calls
    assert all(query == "Artist Gи4иk" for query in calls)


def test_candidate_search_deobfuscates_artist_and_title_together():
    from services.text_normalization import deobfuscated_text_variants

    variants = deobfuscated_text_variants("Кишл4к Gи4иk")
    assert "кишлчк гичик" in variants
    assert "kishlchk gichik" in variants



def test_search_retry_reserve_is_zero_without_recovery_variants():
    from services.music_service import _music_search_retry_reserve

    assert _music_search_retry_reserve([]) == 0.0


def test_search_retry_reserve_is_bounded_when_recovery_is_available():
    from services.music_service import (
        PROVIDER_SEARCH_GRACE,
        PROVIDER_SEARCH_TIMEOUT,
        _music_search_retry_reserve,
    )

    expected = min(
        PROVIDER_SEARCH_GRACE * 2,
        2.0,
        (PROVIDER_SEARCH_TIMEOUT + PROVIDER_SEARCH_GRACE) / 4,
    )
    assert _music_search_retry_reserve(["normalized query"]) == expected


def test_provider_search_returns_raw_uploader_without_promoting_it_to_artist():
    service = MusicService()
    entry = {
        "id": "raw-candidate-1",
        "title": "Exact Song",
        "uploader": "Fan Upload Channel",
        "creator": "Fan Upload Channel",
        "channel": "Fan Upload Channel",
        "webpage_url": "https://www.youtube.com/watch?v=rawcandidate1",
        "duration": 180,
    }

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            mocked_ydl.return_value.__enter__.return_value.extract_info.return_value = {
                "entries": [entry],
            }
            results = service._search_youtube("Exact Song", 5)
    finally:
        service.shutdown()

    assert len(results) == 1
    assert results[0]["artist"] is None
    assert results[0]["uploader"] == "Fan Upload Channel"
    assert results[0]["is_flat"] is True
    assert results[0]["raw_metadata"]["id"] == "raw-candidate-1"


def test_candidate_search_does_not_reuse_ranked_cache_entries():
    from unittest.mock import Mock

    class Cache:
        def get_search(self, *_args):
            raise AssertionError("ranked candidate cache must not be read")

        def set_search(self, *_args, **_kwargs):
            raise AssertionError("ranked candidate cache must not be written")

        def close(self):
            pass

    service = MusicService()
    service._music_cache = Cache()
    service._search_youtube = Mock(return_value=[])
    service._search_soundcloud = Mock(return_value=[])
    try:
        result = service.search_candidates(
            [{"artist": "Artist", "title": "Song"}],
            max_results=2,
        )
    finally:
        service.shutdown()

    assert result is None



def test_raw_candidate_contract_survives_sqlite_cache(tmp_path):
    from storage.sqlite_music_cache import SQLiteMusicCache

    cache = SQLiteMusicCache(tmp_path / "music-cache.sqlite3")
    candidate = {
        "title": "Song",
        "artist": None,
        "uploader": "Fan Channel",
        "url": "https://www.youtube.com/watch?v=rawcache123",
        "duration": 180.0,
        "source": "YouTube",
        "is_flat": True,
        "raw_metadata": {"id": "rawcache123", "channel": "Fan Channel"},
    }

    cache.set_search(
        "audio_raw:v2:combined",
        "v2|Song|artist=|title=",
        5,
        [candidate],
    )
    cached = cache.get_search(
        "audio_raw:v2:combined",
        "v2|Song|artist=|title=",
        5,
    )

    assert cached == [candidate]


def test_phase_b_metadata_resolution_is_limited_to_three_candidates():
    from unittest.mock import Mock

    service = MusicService()
    service._extract_candidate_metadata = Mock(
        side_effect=lambda candidate, _cancel_event=None: {
            "artist": f"Artist {candidate['url']}",
            "uploader": "Uploader",
            "channel": "Uploader",
            "duration": 120.0,
            "is_flat": False,
        }
    )
    candidates = [
        {
            "title": f"Song {index}",
            "artist": None,
            "url": f"https://youtube.com/watch?v=metadata{index}",
            "source": "YouTube",
            "is_flat": True,
            "match_confidence": "medium",
        }
        for index in range(4)
    ]

    try:
        resolved = service._resolve_flat_candidate_metadata(candidates)
    finally:
        service.shutdown()

    assert service._extract_candidate_metadata.call_count == 3
    assert sum(not item["is_flat"] for item in resolved) == 3
    assert resolved[3]["is_flat"] is True


def test_phase_b_metadata_resolution_observes_cancellation():
    import threading
    from unittest.mock import Mock

    service = MusicService()
    cancel_event = threading.Event()
    cancel_event.set()
    service._extract_candidate_metadata = Mock(return_value=None)
    candidates = [{
        "title": "Song",
        "url": "https://youtube.com/watch?v=metadata-cancel",
        "source": "YouTube",
        "is_flat": True,
    }]

    try:
        result = service._resolve_flat_candidate_metadata(
            candidates,
            cancel_event=cancel_event,
        )
    finally:
        service.shutdown()

    assert result == candidates
    service._extract_candidate_metadata.assert_not_called()



def test_raw_cache_update_does_not_erase_resolved_artist_or_duration(tmp_path):
    from storage.sqlite_music_cache import SQLiteMusicCache

    cache = SQLiteMusicCache(tmp_path / "metadata-cache.sqlite3")
    provider = "YouTube"
    url = "https://www.youtube.com/watch?v=resolvedartist1"

    cache.set_search(
        "audio_raw:v2:combined",
        "resolved-query",
        5,
        [{
            "title": "Song",
            "artist": "Artist",
            "url": url,
            "duration": 180,
            "source": provider,
            "track_id": "resolvedartist1",
        }],
    )
    cache.set_search(
        "audio_raw:v2:combined",
        "raw-query",
        5,
        [{
            "title": "Song",
            "artist": None,
            "uploader": "Fan Channel",
            "url": url,
            "duration": None,
            "source": provider,
            "track_id": "resolvedartist1",
            "is_flat": True,
            "raw_metadata": {"id": "resolvedartist1"},
        }],
    )

    metadata = cache.get_track_metadata(
        provider,
        track_id="resolvedartist1",
    )

    assert metadata["artist"] == "Artist"
    assert metadata["duration"] == 180



def test_lyric_candidate_flat_uploader_is_resolved_before_artist_acceptance():
    from unittest.mock import Mock

    service = MusicService()
    raw_track = {
        "title": "Halo",
        "artist": None,
        "uploader": "Fan Upload Channel",
        "channel": "Fan Upload Channel",
        "url": "https://www.youtube.com/watch?v=flatcandidatehalo",
        "source": "YouTube",
        "is_flat": True,
    }
    service._search_youtube = Mock(return_value=[raw_track])
    service._search_soundcloud = Mock(return_value=[])
    service._extract_candidate_metadata = Mock(
        return_value={
            "artist": "Beyonce",
            "uploader": "Fan Upload Channel",
            "channel": "Fan Upload Channel",
            "duration": 220.0,
            "is_flat": False,
        }
    )

    try:
        results = service.search_candidates(
            [{"artist": "Beyonce", "title": "Halo"}],
            max_results=3,
        )
    finally:
        service.shutdown()

    assert results
    assert results[0]["artist"] == "Beyonce"
    assert results[0]["matched_song"] == "Beyonce — Halo"
    service._extract_candidate_metadata.assert_called_once()


def test_lyric_candidate_rejects_flat_result_after_wrong_artist_is_resolved():
    from unittest.mock import Mock

    service = MusicService()
    raw_track = {
        "title": "Halo",
        "artist": None,
        "uploader": "Fan Upload Channel",
        "channel": "Fan Upload Channel",
        "url": "https://www.youtube.com/watch?v=wronghalocandidate",
        "source": "YouTube",
        "is_flat": True,
    }
    service._search_youtube = Mock(return_value=[raw_track])
    service._search_soundcloud = Mock(return_value=[])
    service._extract_candidate_metadata = Mock(
        return_value={
            "artist": "Other Singer",
            "uploader": "Fan Upload Channel",
            "channel": "Fan Upload Channel",
            "duration": 220.0,
            "is_flat": False,
        }
    )

    try:
        results = service.search_candidates(
            [{"artist": "Beyonce", "title": "Halo"}],
            max_results=3,
        )
    finally:
        service.shutdown()

    assert results is None
    service._extract_candidate_metadata.assert_called_once()



def test_lyric_candidate_search_stops_if_cancelled_during_phase_b():
    import threading
    from unittest.mock import Mock

    service = MusicService()
    cancel_event = threading.Event()
    raw_track = {
        "title": "Halo",
        "artist": None,
        "uploader": "Fan Channel",
        "url": "https://www.youtube.com/watch?v=phasebcancel",
        "source": "YouTube",
        "is_flat": True,
    }
    service._search_youtube = Mock(return_value=[raw_track])
    service._search_soundcloud = Mock(return_value=[])

    def resolve_and_cancel(_candidate, event=None):
        event.set()
        return None

    service._extract_candidate_metadata = Mock(side_effect=resolve_and_cancel)

    try:
        result = service.search_candidates(
            [{"artist": "Beyonce", "title": "Halo"}],
            max_results=3,
            cancel_event=cancel_event,
        )
    finally:
        service.shutdown()

    assert result is None



def test_search_candidates_accepts_genius_candidate_without_artist():
    from unittest.mock import Mock

    service = MusicService()
    service._search_youtube = Mock(return_value=[])
    service._search_soundcloud = Mock(return_value=[])
    try:
        result = service.search_candidates(
            [{"title": "Long Distinctive Song Name"}], max_results=2,
        )
    finally:
        service.shutdown()

    assert result is None
    assert service._search_youtube.call_count >= 1
    assert service._search_soundcloud.call_count >= 1


def test_candidate_provider_admission_is_bounded_and_released_on_submit_error():
    from unittest.mock import Mock

    service = MusicService()
    original_submit = service._candidate_executor.submit
    service._candidate_executor.submit = Mock(side_effect=RuntimeError("submit failed"))
    try:
        assert service._submit_candidate_provider(lambda: None) is None
        assert service._candidate_task_slots.acquire(blocking=False)
        service._candidate_task_slots.release()
    finally:
        service._candidate_executor.submit = original_submit
        service.shutdown()



def test_candidate_search_starts_with_three_highest_ranked_candidates():
    from unittest.mock import Mock

    service = MusicService()
    calls = []
    def provider(query, _max_results, cancel_event=None):
        calls.append(query)
        return []
    service._search_youtube = Mock(side_effect=provider)
    service._search_soundcloud = Mock(side_effect=provider)
    candidates = [
        {"artist": "Artist", "title": f"Song {index}"}
        for index in range(1, 6)
    ]
    try:
        service.search_candidates(candidates, max_results=2)
    finally:
        service.shutdown()

    assert sorted(calls[:6]) == sorted([
        "Artist Song 1", "Artist Song 1",
        "Artist Song 2", "Artist Song 2",
        "Artist Song 3", "Artist Song 3",
    ])


def test_search_candidates_does_not_treat_provider_labels_as_artist_evidence():
    service = MusicService()
    try:
        service._search_youtube = lambda query, max_results, **_kwargs: [{
            "title": "Halo",
            "artist": "YouTube",
            "channel": "YouTube",
            "is_flat": False,
            "url": "https://youtube.com/provider-label-is-not-artist",
            "source": "YouTube",
        }]
        service._search_soundcloud = lambda query, max_results, **_kwargs: []

        result = service.search_candidates(
            [{"artist": "Beyonce", "title": "Halo"}],
            max_results=5,
        )
    finally:
        service.shutdown()

    assert result is None


def test_parsed_soundcloud_artist_survives_metadata_enrichment():
    service = MusicService()
    service._resolve_flat_candidate_metadata = lambda results, cancel_event=None: results
    service._enrich_youtube_metadata = lambda results, cancel_event=None: [
        {
            **item,
            "artist": "SoundCloud",
            "title": item["title"],
        }
        for item in results
    ]

    try:
        results = service._rank_raw_candidates(
            [{
                "title": "Mimimamumu мимимамуму „Я трахал суку, ей было 40“",
                "artist": "SoundCloud",
                "url": "https://soundcloud.com/artist/track",
                "source": "SoundCloud",
                "is_flat": True,
            }],
            "Я трахал суку",
            expected=None,
            max_results=5,
        )
    finally:
        service.shutdown()

    assert results
    assert results[0]["artist"] == "Mimimamumu мимимамуму"
    assert results[0]["title"] == "Я трахал суку, ей было 40"
    assert results[0]["provider_title"] == (
        "Mimimamumu мимимамуму „Я трахал суку, ей было 40“"
    )


def test_youtube_age_restriction_does_not_disable_provider_for_session(
    tmp_path,
    caplog,
):
    service = MusicService()
    output_path = tmp_path / "youtube-age-restricted"
    failure_reasons = []

    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as mocked_ydl:
            instance = mocked_ydl.return_value.__enter__.return_value
            instance.download.side_effect = yt_dlp.utils.DownloadError(
                "Sign in to confirm your age."
            )
            result = service.download(
                "https://www.youtube.com/watch?v=age12345678",
                output_path,
                on_failure=failure_reasons.append,
            )
    finally:
        service.shutdown()

    assert result is None
    assert failure_reasons == []
    assert "reason=youtube_age_restricted" in caplog.text


def test_candidate_search_preserves_parsed_artist_through_metadata_resolution():
    from concurrent.futures import Future

    service = MusicService()
    provider_title = "Mimimamumu мимимамуму „Я трахал суку, ей было 40“"
    candidate = {
        "title": provider_title,
        "artist": "SoundCloud",
        "url": "https://soundcloud.com/artist/parsed-identity",
        "source": "SoundCloud",
        "is_flat": True,
    }

    def submit_provider(_function, source, _method, _query, _limit, cancel_event=None):
        future = Future()
        future.set_result([candidate] if source == "SoundCloud" else [])
        return future

    def resolve_metadata(items, cancel_event=None):
        return [
            {**item, "artist": "SoundCloud", "title": provider_title}
            for item in items
        ]

    def enrich_metadata(items, cancel_event=None):
        return [
            {**item, "artist": "SoundCloud", "title": provider_title}
            for item in items
        ]

    service._submit_candidate_provider = submit_provider
    service._resolve_flat_candidate_metadata = resolve_metadata
    service._enrich_youtube_metadata = enrich_metadata

    try:
        results = service.search_candidates(
            [{
                "artist": "Mimimamumu мимимамуму",
                "title": "Я трахал суку, ей было 40",
            }],
            max_results=5,
        )
    finally:
        service.shutdown()

    assert results
    assert results[0]["artist"] == "Mimimamumu мимимамуму"
    assert results[0]["title"] == "Я трахал суку, ей было 40"
    assert results[0]["provider_title"] == provider_title
