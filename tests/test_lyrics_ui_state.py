import os

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from handlers.music_handlers import LyricsUIState


def test_lyrics_state_lru_evicts_oldest_and_cleans_related_keys():
    state = LyricsUIState(max_tracks=2, ttl_seconds=100)
    alice = (100, 1)

    state.store(alice, "track-a", ["A"], "Artist — A", "continue", last_page=2)
    state.store(alice, "track-b", ["B"], "Artist — B", "lyrics", last_page=1)

    # Access A so B becomes the least-recently-used entry.
    assert state.get_pages(alice, "track-a") == ["A"]
    state.store(alice, "track-c", ["C"], "Artist — C", "lyrics")

    assert state.get_pages(alice, "track-a") == ["A"]
    assert state.get_pages(alice, "track-b") is None
    assert state.key(alice, "track-b") not in state.titles
    assert state.key(alice, "track-b") not in state.modes
    assert state.key(alice, "track-b") not in state.last_pages
    assert state.active_tracks[alice] == "track-c"
    assert len(state.pages) == 2


def test_lyrics_state_ttl_removes_pages_metadata_and_active_track():
    now = [10.0]
    state = LyricsUIState(
        max_tracks=10,
        ttl_seconds=5,
        clock=lambda: now[0],
    )
    scope = (-100, 22)
    key = state.key(scope, "expired-track")

    state.store(
        scope,
        "expired-track",
        ["lyrics page"],
        "Artist — Track",
        "continue",
        last_page=3,
    )
    assert state.get_pages(scope, "expired-track") == ["lyrics page"]

    now[0] = 15.0
    state.prune()

    assert state.pages == {}
    assert state.access == {}
    assert state.titles == {}
    assert state.modes == {}
    assert state.last_pages == {}
    assert state.active_tracks == {}
    assert state.get_pages(scope, "expired-track") is None
    assert key not in state.pages


def test_lyrics_state_access_refreshes_ttl():
    now = [0.0]
    state = LyricsUIState(
        max_tracks=2,
        ttl_seconds=10,
        clock=lambda: now[0],
    )
    scope = (1, 2)
    state.store(scope, "track", ["page"], "title", "lyrics")

    now[0] = 8.0
    assert state.get_pages(scope, "track") == ["page"]
    now[0] = 17.0
    state.prune()

    assert state.get_pages(scope, "track") == ["page"]


def test_lyrics_state_eviction_clears_active_pointer_for_evicted_track():
    state = LyricsUIState(max_tracks=1, ttl_seconds=100)
    scope = (5, 9)

    state.store(scope, "active", ["A"], "Artist — A", "continue")
    state.store(
        scope,
        "restored-only",
        ["B"],
        "Artist — B",
        "lyrics",
        make_active=False,
    )

    assert state.get_active_track(scope) is None
    assert state.key(scope, "active") not in state.last_pages
    assert state.active_tracks == {}
