from concurrent.futures import ThreadPoolExecutor

from services.music_service import MusicService


def test_single_lyric_candidate_runs_direct_fallback_and_merges_results():
    service = object.__new__(MusicService)
    executor = ThreadPoolExecutor(max_workers=4)
    service._search_executor = executor
    service._submit_with_context = lambda pool, function, *args, **kwargs: pool.submit(
        function, *args, **kwargs
    )
    lyric_candidate = {"artist": "Artist", "title": "Resolved title"}
    from_lyrics = {"title": "Resolved title", "url": "https://youtube.com/watch?v=one"}
    from_query = {"title": "Original query result", "url": "https://soundcloud.com/two"}
    calls = []

    def candidate_search(*_args):
        calls.append("lyrics")
        return [from_lyrics]

    def direct_search(*_args):
        calls.append("direct")
        return [from_query]

    service.search_candidates = candidate_search
    service.search_with_discovery = direct_search
    try:
        result = service.search_candidates_with_fallback(
            [lyric_candidate], "original lyric fragment", max_results=5
        )
    finally:
        executor.shutdown(wait=True)

    assert set(calls) == {"lyrics", "direct"}
    assert result == [from_lyrics, from_query]


def test_single_candidate_fallback_deduplicates_same_audio_url():
    service = object.__new__(MusicService)
    executor = ThreadPoolExecutor(max_workers=4)
    service._search_executor = executor
    service._submit_with_context = lambda pool, function, *args, **kwargs: pool.submit(
        function, *args, **kwargs
    )
    duplicate = {"title": "Track", "url": "https://youtube.com/watch?v=same"}
    service.search_candidates = lambda *_args: [duplicate]
    service.search_with_discovery = lambda *_args: [dict(duplicate)]
    try:
        result = service.search_candidates_with_fallback([{"title": "Track"}], "lyrics")
    finally:
        executor.shutdown(wait=True)
    assert result == [duplicate]


def test_direct_lyric_query_fallback_keeps_provider_relevant_non_title_match():
    from concurrent.futures import ThreadPoolExecutor
    from threading import local

    service = object.__new__(MusicService)
    executor = ThreadPoolExecutor(max_workers=4)
    service._search_executor = executor
    service._provider_outcome_local = local()
    service._submit_with_context = lambda pool, function, *args, **kwargs: pool.submit(
        function, *args, **kwargs
    )
    service._search_youtube = lambda *_args, **_kwargs: [{
        "title": "A track discovered from the lyric fragment",
        "url": "https://youtube.com/watch?v=lyric-fallback",
        "source": "YouTube",
    }]
    service._search_soundcloud = lambda *_args, **_kwargs: []
    try:
        results = service.search_with_discovery("я трахал суку ей было 40", max_results=5)
    finally:
        executor.shutdown(wait=True)

    assert results
    assert results[0]["url"] == "https://youtube.com/watch?v=lyric-fallback"
    assert results[0]["identity_status"] == "uncertain"
    assert results[0]["identity_reason"] == "direct_lyric_query_fallback"


def test_direct_fallback_keeps_a_slot_when_lyric_path_fills_results():
    service = object.__new__(MusicService)
    executor = ThreadPoolExecutor(max_workers=4)
    service._search_executor = executor
    service._submit_with_context = lambda pool, function, *args, **kwargs: pool.submit(
        function, *args, **kwargs
    )
    lyric_results = [
        {"title": f"Lyric result {index}", "url": f"https://youtube.com/watch?v=lyric-{index}"}
        for index in range(5)
    ]
    direct_result = {"title": "Direct query result", "url": "https://soundcloud.com/direct"}
    service.search_candidates = lambda *_args: lyric_results
    service.search_with_discovery = lambda *_args: [direct_result]
    try:
        result = service.search_candidates_with_fallback(
            [{"artist": "Artist", "title": "Single"}], "raw lyric phrase", max_results=5
        )
    finally:
        executor.shutdown(wait=True)
    assert len(result) == 5
    assert result[-1] == direct_result


def test_fallback_ranks_uncertain_direct_result_below_verified_candidate():
    service = object.__new__(MusicService)
    executor = ThreadPoolExecutor(max_workers=4)
    service._search_executor = executor
    service._submit_with_context = lambda pool, function, *args, **kwargs: pool.submit(
        function, *args, **kwargs
    )
    verified = {
        "title": "Resolved Track",
        "url": "https://youtube.com/watch?v=verified",
        "ranking_score": 0.72,
    }
    uncertain = {
        "title": "Lyric fragment result",
        "url": "https://soundcloud.com/unrelated",
        "ranking_score": 0.68,
        "identity_status": "uncertain",
    }
    service.search_candidates = lambda *_args: [verified]
    service.search_with_discovery = lambda *_args: [uncertain]
    try:
        result = service.search_candidates_with_fallback(
            [{"artist": "Artist", "title": "Resolved Track"}],
            "raw lyric phrase",
        )
    finally:
        executor.shutdown(wait=True)

    assert result == [verified, uncertain]


def test_fallback_deduplicates_alternate_youtube_urls():
    service = object.__new__(MusicService)
    executor = ThreadPoolExecutor(max_workers=4)
    service._search_executor = executor
    service._submit_with_context = lambda pool, function, *args, **kwargs: pool.submit(
        function, *args, **kwargs
    )
    candidate = {
        "title": "Track",
        "url": "https://www.youtube.com/watch?v=abc123",
        "source": "YouTube",
    }
    direct = {
        "title": "Track alternate",
        "url": "https://youtu.be/abc123",
        "source": "YouTube",
    }
    service.search_candidates = lambda *_args: [candidate]
    service.search_with_discovery = lambda *_args: [direct]
    try:
        result = service.search_candidates_with_fallback(
            [{"artist": "Artist", "title": "Track"}],
            "raw lyric phrase",
        )
    finally:
        executor.shutdown(wait=True)

    assert result == [candidate]


def test_candidate_provider_submit_rejection_does_not_skip_other_source(monkeypatch, caplog):
    from concurrent.futures import Future
    monkeypatch.setattr("services.music_service.config.MUSIC_CACHE_ENABLED", False, raising=False)
    monkeypatch.setattr("services.music_service.deobfuscated_text_variants", lambda _value: [])
    service = MusicService()
    attempted = []

    def submit_provider(_function, source, *_args, **_kwargs):
        attempted.append(source)
        if source == "YouTube":
            return None
        future = Future()
        future.set_result([])
        return future

    service._submit_candidate_provider = submit_provider
    caplog.set_level("WARNING", logger="music.provider")
    try:
        result = service.search_candidates([{"artist": "Artist", "title": "Track"}])
    finally:
        service.shutdown()

    assert attempted == ["YouTube", "SoundCloud"]
    assert result is None
    assert "dropped_reason=provider_submit_rejected" in caplog.text


def test_legacy_audio_discovery_keeps_youtube_result_when_soundcloud_times_out(monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import local

    monkeypatch.setattr("services.music_service.PROVIDER_SEARCH_TIMEOUT", 0.05)
    monkeypatch.setattr("services.music_service.PROVIDER_SEARCH_GRACE", 0.10)
    service = object.__new__(MusicService)
    executor = ThreadPoolExecutor(max_workers=4)
    service._search_executor = executor
    service._provider_outcome_local = local()
    service._submit_with_context = lambda pool, function, *args, **kwargs: pool.submit(
        function, *args, **kwargs
    )
    service._search_youtube = lambda *_args, **_kwargs: [{
        "title": "Wanted Track Official Audio",
        "url": "https://youtube.com/watch?v=survives-timeout",
        "source": "YouTube",
    }]

    def slow_soundcloud(*_args, **_kwargs):
        time.sleep(0.2)
        return []

    service._search_soundcloud = slow_soundcloud
    try:
        results = service.search_with_discovery("Wanted Track", max_results=5)
    finally:
        executor.shutdown(wait=True)

    assert results
    assert results[0]["url"] == "https://youtube.com/watch?v=survives-timeout"
