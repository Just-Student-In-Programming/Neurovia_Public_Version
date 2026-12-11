import threading
import time
from types import SimpleNamespace

from security.request_guard import RequestGuard
from services.artist_popular_service import PopularArtistResult, PopularArtistTrack
from handlers.popular_handlers import register_popular_handlers
from handlers.keyboards import POPULAR_BUTTON, SYSTEM_REPLY_BUTTONS
from services.mode_manager import ModeManager


class FakeBot:
    def __init__(self):
        self.message_handlers = []
        self.callback_handlers = []
        self.sent = []
        self.edited = []

    def message_handler(self, **kwargs):
        def register(function):
            self.message_handlers.append((kwargs, function))
            return function
        return register

    def callback_query_handler(self, **kwargs):
        def register(function):
            self.callback_handlers.append((kwargs, function))
            return function
        return register

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=len(self.sent))

    def edit_message_text(self, text, **kwargs):
        self.edited.append((text, kwargs))

    def reply_to(self, message, text, **kwargs):
        self.sent.append((message.chat.id, text, kwargs))

    def answer_callback_query(self, *_args, **_kwargs):
        return None


class FakeArtistService:
    def __init__(self):
        self.calls = []

    def get_popular_tracks(self, query):
        self.calls.append(query)
        return PopularArtistResult(
            artist=query,
            tracks=(PopularArtistTrack("Song", query),),
        )


def test_top_ten_workers_do_not_reserve_or_release_general_request_slots(monkeypatch):
    import handlers.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    bot = FakeBot()
    guard = RequestGuard(
        min_interval_seconds=0,
        max_concurrent_global=1,
        max_concurrent_per_user=1,
    )
    ordinary_request = guard.try_acquire(123)
    assert ordinary_request.allowed

    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
        request_guard=guard,
    )
    open_handler = next(
        function
        for options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=123, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=456)
    open_handler(SimpleNamespace(
        chat=chat,
        from_user=actor,
        text=POPULAR_BUTTON,
    ))
    receive_handler(SimpleNamespace(
        chat=chat,
        from_user=actor,
        text="Example Artist",
    ))

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not bot.edited:
        time.sleep(0.01)

    try:
        assert bot.edited
        # The existing general-purpose lease must remain untouched. Top-10
        # admission is rate-counted but active capacity belongs to its pool.
        assert guard._global_in_flight == 1
        assert guard._users[123].in_flight == 1
    finally:
        shutdown(wait_timeout=1)
        guard.release(123)

    assert guard._global_in_flight == 0


def test_top_ten_rejects_artist_input_over_500_characters_before_queueing(monkeypatch):
    import handlers.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    bot = FakeBot()
    service = FakeArtistService()
    guard = RequestGuard(min_interval_seconds=0)
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=service,
        request_guard=guard,
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=789, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=987)
    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="A" * 501))

    try:
        assert service.calls == []
        assert guard._users == {}
        assert any("500 символов" in text for _chat_id, text, _kwargs in bot.sent)
    finally:
        shutdown(wait_timeout=1)


def test_top_ten_button_clears_only_requesting_users_pending_music_mode(monkeypatch):
    import handlers.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    bot = FakeBot()
    music_pending = ModeManager()
    chat_id, alice_id, bob_id = -100123, 111, 222
    music_pending.set((chat_id, alice_id), "lyrics")
    music_pending.set((chat_id, bob_id), "search")

    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
        music_pending=music_pending,
    )
    open_handler = next(
        function for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=alice_id, first_name="Alice", username="alice")
    open_handler(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=actor,
        text=POPULAR_BUTTON,
    ))

    assert music_pending.get((chat_id, alice_id)) is None
    assert music_pending.get((chat_id, bob_id)) == "search"

    predicate = next(
        options["func"] for options, function in bot.message_handlers
        if function is receive_handler
    )
    for text in {"/help", "/reset"} | SYSTEM_REPLY_BUTTONS:
        assert predicate(SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            from_user=actor,
            text=text,
        )) is False

    shutdown(wait_timeout=1)
