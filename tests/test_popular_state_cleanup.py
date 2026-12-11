import os
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from handlers import popular_handlers
from services.artist_popular_service import PopularArtistResult, PopularArtistTrack


class FakeBot:
    def __init__(self):
        self.message_handlers = []
        self.message_handler_options = []
        self.callback_handlers = []
        self.sent = []
        self.edits = []
        self.edit_event = threading.Event()
        self.replies = []
        self._message_id = 100

    def message_handler(self, **kwargs):
        def decorator(function):
            self.message_handlers.append(function)
            self.message_handler_options.append(kwargs)
            return function
        return decorator

    def callback_query_handler(self, **kwargs):
        def decorator(function):
            self.callback_handlers.append(function)
            return function
        return decorator

    def send_message(self, chat_id, text, **kwargs):
        self._message_id += 1
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=self._message_id)

    def reply_to(self, message, text, **kwargs):
        self.replies.append((message, text, kwargs))

    def edit_message_text(self, text, **kwargs):
        self.edits.append((text, kwargs))
        self.edit_event.set()

    def answer_callback_query(self, *_args, **_kwargs):
        return None

    def edit_message_reply_markup(self, *_args, **_kwargs):
        return None


def make_message(chat_id, text):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=chat_id, first_name="Test", last_name=None, username=None),
        text=text,
        date=None,
        message_id=1,
    )


def test_expired_popular_artist_callback_is_rejected(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(popular_handlers.time, "monotonic", lambda: clock[0])
    bot = FakeBot()
    execute_music_search = MagicMock()
    result = PopularArtistResult(
        artist="Radiohead",
        tracks=(PopularArtistTrack(title="Creep", artist="Radiohead"),),
    )
    service = MagicMock()
    service.get_popular_tracks.return_value = result

    shutdown_workers = popular_handlers.register_popular_handlers(
        bot,
        execute_music_search,
        artist_service=service,
    )

    bot.message_handlers[0](make_message(1001, popular_handlers.POPULAR_BUTTON))
    bot.message_handlers[1](make_message(1001, "Radiohead"))
    assert bot.edit_event.wait(timeout=1.0)
    assert shutdown_workers(wait_timeout=1.0)

    markup = bot.edits[-1][1]["reply_markup"]
    stale_callback_data = markup.keyboard[0][0].callback_data

    clock[0] += popular_handlers.POPULAR_STATE_TTL_SECONDS + 1
    bot.message_handlers[0](make_message(2002, popular_handlers.POPULAR_BUTTON))

    callback = SimpleNamespace(
        id="callback-old",
        data=stale_callback_data,
        message=SimpleNamespace(
            chat=SimpleNamespace(id=1001),
            message_id=55,
        ),
        from_user=SimpleNamespace(id=1001),
    )
    bot.callback_handlers[0](callback)

    execute_music_search.assert_not_called()
    assert any("устарел" in text.lower() for chat_id, text in bot.sent if chat_id == 1001)

 
def test_expired_artist_prompt_does_not_release_unreserved_guard_capacity(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(popular_handlers.time, "monotonic", lambda: clock[0])

    class Guard:
        def __init__(self):
            self.released = []

        def try_acquire(
            self,
            _user_id,
            *,
            content_length,
            category="text",
            count_request=True,
            reserve_concurrency=False,
            chat_id=None,
            defer_limit_warning=False,
        ):
            clock[0] += popular_handlers.POPULAR_STATE_TTL_SECONDS + 1
            return SimpleNamespace(allowed=True)

        def release(self, user_id):
            self.released.append(user_id)

    bot = FakeBot()
    guard = Guard()
    service = MagicMock()
    shutdown_workers = popular_handlers.register_popular_handlers(
        bot,
        MagicMock(),
        artist_service=service,
        request_guard=guard,
    )

    bot.message_handlers[0](make_message(1001, popular_handlers.POPULAR_BUTTON))
    bot.message_handlers[1](make_message(1001, "Radiohead"))

    # Top-10 records the rate-limit event but does not reserve a concurrency
    # lease, so expiration must not release capacity owned by another request.
    assert guard.released == []
    service.get_popular_tracks.assert_not_called()
    assert shutdown_workers(wait_timeout=0.1)


def test_popular_worker_is_joined_during_shutdown():
    import threading

    started = threading.Event()
    finish = threading.Event()
    result = PopularArtistResult(
        artist="Radiohead",
        tracks=(PopularArtistTrack(title="Creep", artist="Radiohead"),),
    )

    class BlockingService:
        def get_popular_tracks(self, _query):
            started.set()
            finish.wait(timeout=2.0)
            return result

    bot = FakeBot()
    shutdown_workers = popular_handlers.register_popular_handlers(
        bot,
        MagicMock(),
        artist_service=BlockingService(),
    )
    bot.message_handlers[0](make_message(1001, popular_handlers.POPULAR_BUTTON))
    bot.message_handlers[1](make_message(1001, "Radiohead"))
    assert started.wait(timeout=1.0)

    assert not shutdown_workers(wait_timeout=0.0)
    finish.set()
    assert shutdown_workers(wait_timeout=1.0)
    assert not bot.edits


def test_group_popular_artist_state_and_callbacks_are_user_scoped():
    import threading

    chat_id = -100123
    alice_id = 111
    bob_id = 222
    both_searches_started = threading.Event()
    edits_ready = threading.Event()
    started_queries = set()
    started_lock = threading.Lock()

    results = {
        "Radiohead": PopularArtistResult(
            artist="Radiohead",
            tracks=(PopularArtistTrack(title="Creep", artist="Radiohead"),),
        ),
        "Nirvana": PopularArtistResult(
            artist="Nirvana",
            tracks=(PopularArtistTrack(title="Heart-Shaped Box", artist="Nirvana"),),
        ),
    }

    class ConcurrentArtistService:
        def get_popular_tracks(self, query):
            with started_lock:
                started_queries.add(query)
                if len(started_queries) == 2:
                    both_searches_started.set()
            assert both_searches_started.wait(timeout=2.0)
            return results[query]

    class EventBot(FakeBot):
        def edit_message_text(self, text, **kwargs):
            super().edit_message_text(text, **kwargs)
            if len(self.edits) >= 2:
                edits_ready.set()

    bot = EventBot()
    execute_music_search = MagicMock()
    shutdown_workers = popular_handlers.register_popular_handlers(
        bot,
        execute_music_search,
        artist_service=ConcurrentArtistService(),
    )

    def message(user_id, text):
        return SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            from_user=SimpleNamespace(
                id=user_id,
                first_name=f"User {user_id}",
                last_name=None,
                username=None,
            ),
            text=text,
            date=None,
            message_id=user_id,
        )

    open_handler = bot.message_handlers[0]
    artist_handler = bot.message_handlers[1]
    artist_filter = bot.message_handler_options[1]["func"]

    open_handler(message(alice_id, popular_handlers.POPULAR_BUTTON))
    assert artist_filter(message(alice_id, "Radiohead"))
    assert not artist_filter(message(bob_id, "Nirvana"))

    open_handler(message(bob_id, popular_handlers.POPULAR_BUTTON))
    assert artist_filter(message(bob_id, "Nirvana"))

    artist_handler(message(alice_id, "Radiohead"))
    artist_handler(message(bob_id, "Nirvana"))
    assert edits_ready.wait(timeout=2.0)

    markup_by_artist = {
        "Radiohead": kwargs["reply_markup"]
        for text, kwargs in bot.edits
        if "Radiohead" in text
    }
    alice_data = markup_by_artist["Radiohead"].keyboard[0][0].callback_data
    bob_data = next(
        kwargs["reply_markup"].keyboard[0][0].callback_data
        for text, kwargs in bot.edits
        if "Nirvana" in text
    )

    alice_status_id = next(
        kwargs["message_id"]
        for text, kwargs in bot.edits
        if "Radiohead" in text
    )

    alice_again_data = next(
        kwargs["reply_markup"].keyboard[-1][0].callback_data
        for text, kwargs in bot.edits
        if "Radiohead" in text
    )

    # The "another artist" button is scoped to the owner as well.
    sent_before_foreign_again = len(bot.sent)
    bot.callback_handlers[0](SimpleNamespace(
        id="bob-using-alice-again-button",
        data=alice_again_data,
        message=SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            message_id=alice_status_id,
        ),
        from_user=SimpleNamespace(id=bob_id),
    ))
    assert len(bot.sent) == sent_before_foreign_again + 1
    assert "другого пользователя" in bot.sent[-1][1].lower()

    # Bob cannot use Alice's visible button to select Alice's track.
    bot.callback_handlers[0](SimpleNamespace(
        id="bob-using-alice-button",
        data=alice_data,
        message=SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            message_id=alice_status_id,
        ),
        from_user=SimpleNamespace(id=bob_id),
    ))
    execute_music_search.assert_not_called()

    # Each owner can still select their own result independently.
    bot.callback_handlers[0](SimpleNamespace(
        id="alice-own-button",
        data=alice_data,
        message=SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            message_id=alice_status_id,
        ),
        from_user=SimpleNamespace(id=alice_id),
    ))
    bot.callback_handlers[0](SimpleNamespace(
        id="bob-own-button",
        data=bob_data,
        message=SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            message_id=999,
        ),
        from_user=SimpleNamespace(id=bob_id),
    ))

    assert [call.kwargs["actor_id"] for call in execute_music_search.call_args_list] == [
        alice_id,
        bob_id,
    ]
    assert execute_music_search.call_args_list[0].kwargs["direct_track"]["title"] == "Creep"
    assert execute_music_search.call_args_list[1].kwargs["direct_track"]["title"] == "Heart-Shaped Box"
    assert shutdown_workers(wait_timeout=1.0)

def test_removing_bot_from_group_invalidates_active_top10_result():
    import threading

    started = threading.Event()
    finish = threading.Event()
    result = PopularArtistResult(
        artist="Radiohead",
        tracks=(PopularArtistTrack(title="Creep", artist="Radiohead"),),
    )

    class BlockingService:
        def get_popular_tracks(self, _query):
            started.set()
            finish.wait(timeout=2)
            return result

    chat_id = -100123
    user_id = 111
    bot = FakeBot()
    shutdown_workers = popular_handlers.register_popular_handlers(
        bot,
        MagicMock(),
        artist_service=BlockingService(),
    )

    def message(text):
        return SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            from_user=SimpleNamespace(
                id=user_id,
                first_name="Alice",
                last_name=None,
                username="alice",
            ),
            text=text,
            date=None,
            message_id=77,
        )

    bot.message_handlers[0](message(popular_handlers.POPULAR_BUTTON))
    bot.message_handlers[1](message("Radiohead"))
    assert started.wait(timeout=1)

    # The bot was removed from this group while the provider request was
    # running. The worker may finish, but its late result must be discarded.
    assert shutdown_workers(chat_id=chat_id)
    finish.set()
    assert shutdown_workers(wait_timeout=1)

    assert bot.edits == []

def test_chat_removal_does_not_cancel_top10_searches_in_other_groups():
    import threading
    import time

    started = set()
    started_lock = threading.Lock()
    both_started = threading.Event()
    finish = threading.Event()

    results = {
        "Group A": PopularArtistResult(
            artist="Radiohead",
            tracks=(PopularArtistTrack(title="Creep", artist="Radiohead"),),
        ),
        "Group B": PopularArtistResult(
            artist="Nirvana",
            tracks=(PopularArtistTrack(title="Lithium", artist="Nirvana"),),
        ),
    }

    class MultiGroupService:
        def get_popular_tracks(self, query):
            with started_lock:
                started.add(query)
                if len(started) == 2:
                    both_started.set()
            assert both_started.wait(timeout=2)
            finish.wait(timeout=2)
            return results[query]

    chat_a = -100123
    chat_b = -100456
    bot = FakeBot()
    shutdown_workers = popular_handlers.register_popular_handlers(
        bot,
        MagicMock(),
        artist_service=MultiGroupService(),
    )

    def message(chat_id, user_id, text):
        return SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            from_user=SimpleNamespace(
                id=user_id,
                first_name=f"User {user_id}",
                last_name=None,
                username=None,
            ),
            text=text,
            date=None,
            message_id=user_id,
        )

    open_handler, artist_handler = bot.message_handlers[:2]
    open_handler(message(chat_a, 111, popular_handlers.POPULAR_BUTTON))
    open_handler(message(chat_b, 222, popular_handlers.POPULAR_BUTTON))
    artist_handler(message(chat_a, 111, "Group A"))
    artist_handler(message(chat_b, 222, "Group B"))
    assert both_started.wait(timeout=1)

    # Removing the bot from Group A must invalidate only Group A's Top-10
    # generation. Group B remains usable and may still show its own result.
    assert shutdown_workers(chat_id=chat_a)
    finish.set()

    deadline = time.monotonic() + 1
    while time.monotonic() < deadline and not bot.edits:
        time.sleep(0.01)

    assert shutdown_workers(wait_timeout=1)
    assert len(bot.edits) == 1
    assert "Nirvana" in bot.edits[0][0]

def test_anonymous_sender_cannot_open_top10_prompt():
    bot = FakeBot()
    service = MagicMock()
    shutdown_workers = popular_handlers.register_popular_handlers(
        bot,
        MagicMock(),
        artist_service=service,
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=None,
        text=popular_handlers.POPULAR_BUTTON,
        date=None,
        message_id=99,
    )

    bot.message_handlers[0](message)

    assert bot.sent == []
    assert bot.replies
    assert "не удалось определить" in bot.replies[-1][1].lower()
    assert shutdown_workers(wait_timeout=0.1)


def test_top10_callback_without_sender_id_cannot_select_track():
    bot = FakeBot()
    execute_music_search = MagicMock()
    result = PopularArtistResult(
        artist="Radiohead",
        tracks=(PopularArtistTrack(title="Creep", artist="Radiohead"),),
    )
    service = MagicMock()
    service.get_popular_tracks.return_value = result
    shutdown_workers = popular_handlers.register_popular_handlers(
        bot,
        execute_music_search,
        artist_service=service,
    )
    user = SimpleNamespace(
        id=111,
        first_name="Alice",
        last_name=None,
        username="alice",
    )
    open_message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=user,
        text=popular_handlers.POPULAR_BUTTON,
        date=None,
        message_id=1,
    )
    artist_message = SimpleNamespace(
        chat=open_message.chat,
        from_user=user,
        text="Radiohead",
        date=None,
        message_id=2,
    )
    bot.message_handlers[0](open_message)
    bot.message_handlers[1](artist_message)
    assert bot.edit_event.wait(timeout=1.0)
    assert shutdown_workers(wait_timeout=1)

    callback_data = bot.edits[-1][1]["reply_markup"].keyboard[0][0].callback_data
    callback = SimpleNamespace(
        id="anonymous-click",
        data=callback_data,
        message=SimpleNamespace(
            chat=open_message.chat,
            message_id=bot.edits[-1][1]["message_id"],
        ),
        from_user=None,
    )
    bot.callback_handlers[0](callback)

    execute_music_search.assert_not_called()

