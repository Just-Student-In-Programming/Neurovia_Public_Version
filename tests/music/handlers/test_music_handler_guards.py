import os
from types import SimpleNamespace

import pytest
from unittest.mock import MagicMock

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from handlers import music_handlers
from services.mode_manager import ModeManager


class FakeBot:
    def __init__(self):
        self.fail_send = False

    def message_handler(self, **_kwargs):
        return lambda callback: callback

    def callback_query_handler(self, **_kwargs):
        return lambda callback: callback

    def send_message(self, *_args, **_kwargs):
        if self.fail_send:
            raise RuntimeError("Telegram unavailable")
        return SimpleNamespace(message_id=123)

    def delete_message(self, *_args, **_kwargs):
        return None


class FakeGuard:
    def __init__(self):
        self.released = []
        self.acquire_calls = []

    def try_acquire(
        self,
        user_id,
        *,
        content_length,
        category="text",
        count_request=True,
        reserve_concurrency=True,
        audit_rejection=True,
        chat_id=None,
        defer_limit_warning=False,
        check_min_interval=True,
    ):
        self.acquire_calls.append(
            {
                "user_id": user_id,
                "content_length": content_length,
                "category": category,
                "count_request": count_request,
                "reserve_concurrency": reserve_concurrency,
                "audit_rejection": audit_rejection,
                "chat_id": chat_id,
                "defer_limit_warning": defer_limit_warning,
                "check_min_interval": check_min_interval,
            }
        )
        return SimpleNamespace(allowed=True)

    def release(self, user_id):
        self.released.append(user_id)


def make_search(bot, guard):
    return music_handlers.register_music_handlers(
        bot,
        ai_service=MagicMock(),
        music_service=MagicMock(),
        lyrics_service=MagicMock(),
        music_pending=ModeManager(),
        request_guard=guard,
    )[0]


def test_invalid_direct_track_does_not_release_unreserved_request_guard():
    bot = FakeBot()
    guard = FakeGuard()
    execute_music_search = make_search(bot, guard)

    execute_music_search(
        123,
        "some track",
        actor_id=123,
        direct_track={"artist": "", "title": ""},
    )

    assert [call["category"] for call in guard.acquire_calls] == [
        "music", "music_search"
    ]
    assert all(call["reserve_concurrency"] is False for call in guard.acquire_calls)
    assert all(call["user_id"] == 123 for call in guard.acquire_calls)
    assert guard.released == []


def test_failed_search_status_message_does_not_release_unreserved_request_guard(monkeypatch):
    bot = FakeBot()
    bot.fail_send = True
    guard = FakeGuard()
    execute_music_search = make_search(bot, guard)
    monkeypatch.setattr(music_handlers, "extract_artist_search_query", lambda _query: None)

    with pytest.raises(RuntimeError, match="Telegram unavailable"):
        execute_music_search(
            123,
            "a remembered line from a song",
            actor_id=123,
        )

    assert [call["category"] for call in guard.acquire_calls] == [
        "music", "music_search"
    ]
    assert [call["content_length"] for call in guard.acquire_calls] == [29, 29]
    assert all(call["reserve_concurrency"] is False for call in guard.acquire_calls)
    assert guard.released == []


def test_transferred_guard_is_released_once_when_empty_search_feedback_fails():
    bot = FakeBot()
    bot.fail_send = True
    guard = FakeGuard()
    execute_music_search = make_search(bot, guard)

    with pytest.raises(RuntimeError, match="Telegram unavailable"):
        execute_music_search(
            123,
            "",
            actor_id=123,
            guard_checked=True,
        )

    assert guard.acquire_calls == []
    assert guard.released == [123]


def test_variant_query_uses_resolved_track_identity_instead_of_lyric_clue():
    query = music_handlers._build_music_variant_query(
        ["я трахал суку ей было сорок"],
        [{"artist": "cuteplugg", "title": "Gи4иk"}],
        "speed up",
    )
    assert query == "cuteplugg Gи4иk speed up"


def test_variant_query_falls_back_to_latest_clue_without_candidate():
    assert music_handlers._build_music_variant_query(
        ["первая строка", "последняя строка"], [], "slowed"
    ) == "последняя строка slowed"



@pytest.mark.parametrize("phase", ["audio_candidates", "completed"])
def test_variant_refinement_is_allowed_after_audio_results(phase):
    import threading

    session = music_handlers.MusicSearchSession(
        session_id=1,
        cancel_event=threading.Event(),
        phase=phase,
        mode="search",
    )
    assert music_handlers._detect_session_music_variant(
        session, "сделай speed up"
    ) == "speed up"


def test_variant_refinement_is_not_allowed_in_lyrics_mode_or_other_phases():
    import threading

    session = music_handlers.MusicSearchSession(
        session_id=1,
        cancel_event=threading.Event(),
        phase="completed",
        mode="lyrics",
    )
    assert music_handlers._detect_session_music_variant(
        session, "сделай speed up"
    ) is None
    session.mode = "search"
    session.phase = "lyrics_search"
    assert music_handlers._detect_session_music_variant(
        session, "сделай speed up"
    ) is None
