import os
os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from types import SimpleNamespace
from unittest.mock import Mock

from handlers.message_handlers import register_message_handlers
from handlers.music_handlers import register_music_handlers
from services.mode_manager import ModeManager


class FakeBot:
    def __init__(self):
        self.handlers = {}
        self.sent_messages = []

    def message_handler(self, content_types=None, **_kwargs):
        def register(function):
            for content_type in content_types or []:
                self.handlers[content_type] = function
            return function
        return register

    def callback_query_handler(self, **_kwargs):
        return lambda function: function

    def send_message(self, chat_id, text, **kwargs):
        self.sent_messages.append((chat_id, text, kwargs))


def test_anonymous_text_cancel_is_limited_to_anonymous_scope():
    bot = FakeBot()
    ai_service = SimpleNamespace(clear_session=Mock())
    music_pending = ModeManager()
    music_pending.set((-100123, 0), "continue")
    def cancel_anonymous_scope(chat_id, *, actor_id):
        music_pending.pop((chat_id, actor_id), None)

    cancel_music_search = Mock(side_effect=cancel_anonymous_scope)

    register_message_handlers(
        bot=bot,
        ai_service=ai_service,
        music_pending=music_pending,
        execute_music_search=Mock(),
        cancel_music_search=cancel_music_search,
    )

    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=None,
        message_id=80,
        date=None,
        caption=None,
        text="отмена",
    )
    bot.handlers["text"](message)

    cancel_music_search.assert_called_once_with(-100123, actor_id=0)
    ai_service.clear_session.assert_called_once_with(-100123, 0)
    assert music_pending.get((-100123, 0)) is None



def test_anonymous_group_sender_is_not_routed_as_a_human_user(monkeypatch):
    bot = FakeBot()
    ai_service = SimpleNamespace(clear_session=Mock())
    process_calls = []
    refinement = Mock(return_value=False)
    monkeypatch.setattr(
        "handlers.message_handlers.process_ai_message",
        lambda *args, **kwargs: process_calls.append((args, kwargs)),
    )
    register_message_handlers(
        bot=bot,
        ai_service=ai_service,
        music_pending=ModeManager(),
        execute_music_search=Mock(),
        handle_music_refinement=refinement,
    )

    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=SimpleNamespace(id=1087968824, username="GroupAnonymousBot"),
        sender_chat=SimpleNamespace(id=-100123),
        message_id=89,
        date=None,
        caption=None,
        text="найди эту песню",
    )
    bot.handlers["text"](message)

    refinement.assert_called_once_with(
        -100123,
        message.text,
        actor_id=None,
        on_admitted=refinement.call_args.kwargs["on_admitted"],
    )
    assert process_calls[0][1]["actor_id"] is None


def test_registered_music_refinement_accepts_admission_callback_and_falls_through_to_ai(monkeypatch):
    bot = FakeBot()
    music_pending = ModeManager()
    ai_service = SimpleNamespace(clear_session=Mock())
    execute_music_search, handle_music_refinement, cancel_music_search = register_music_handlers(
        bot,
        ai_service=ai_service,
        music_service=Mock(),
        lyrics_service=Mock(),
        music_pending=music_pending,
    )

    process_calls = []
    monkeypatch.setattr(
        "handlers.message_handlers.process_ai_message",
        lambda *args, **kwargs: process_calls.append((args, kwargs)),
    )
    register_message_handlers(
        bot=bot,
        ai_service=ai_service,
        music_pending=music_pending,
        execute_music_search=execute_music_search,
        handle_music_refinement=handle_music_refinement,
        cancel_music_search=cancel_music_search,
    )

    message = SimpleNamespace(
        chat=SimpleNamespace(id=123),
        from_user=SimpleNamespace(id=456, first_name="Alice", username="alice"),
        message_id=81,
        date=None,
        caption=None,
        text="Привет",
    )
    bot.handlers["text"](message)

    assert len(process_calls) == 1
    assert process_calls[0][0][3] == "Привет"
    assert callable(process_calls[0][1]["on_admitted"])


def test_music_refinement_invokes_admission_callback_once_for_consumed_message():
    bot = FakeBot()
    execute_music_search, handle_music_refinement, _cancel_music_search = register_music_handlers(
        bot,
        ai_service=SimpleNamespace(clear_session=Mock()),
        music_service=Mock(),
        lyrics_service=Mock(),
        music_pending=ModeManager(),
    )
    # Establish a real active session; cancellation is only consumed within
    # the sender's current music-search scope.
    execute_music_search(
        123,
        "some track",
        actor_id=456,
        direct_track={"artist": "", "title": ""},
    )
    on_admitted = Mock()

    handled = handle_music_refinement(
        123,
        "отмена",
        actor_id=456,
        on_admitted=on_admitted,
    )

    assert handled is True
    on_admitted.assert_called_once_with()


def test_selected_search_mode_passes_admission_callback_to_real_music_search(monkeypatch):
    from handlers import music_handlers

    class QueuedTaskStub:
        def __init__(self, **_kwargs):
            self.active_count = 0

        def submit(self, *_args, **_kwargs):
            return True, None, 1

        def cancel_session(self, _session):
            return True

        def shutdown(self, **_kwargs):
            return None

    monkeypatch.setattr(music_handlers, "MusicTaskQueue", QueuedTaskStub)

    bot = FakeBot()
    music_pending = ModeManager()
    ai_service = SimpleNamespace(clear_session=Mock())
    execute_music_search, handle_music_refinement, cancel_music_search = (
        music_handlers.register_music_handlers(
            bot,
            ai_service=ai_service,
            music_service=Mock(),
            lyrics_service=Mock(),
            music_pending=music_pending,
        )
    )
    music_pending.set((123, 456), "search")

    register_message_handlers(
        bot=bot,
        ai_service=ai_service,
        music_pending=music_pending,
        execute_music_search=execute_music_search,
        handle_music_refinement=handle_music_refinement,
        cancel_music_search=cancel_music_search,
    )

    message = SimpleNamespace(
        chat=SimpleNamespace(id=123),
        from_user=SimpleNamespace(id=456, first_name="Alice", username="alice"),
        message_id=82,
        date=None,
        caption=None,
        text="Nightcall Kavinsky",
    )

    bot.handlers["text"](message)

    assert music_pending.get((123, 456)) is None
    assert any("Ищу по фрагменту" in text for _chat_id, text, _kwargs in bot.sent_messages)
    assert any("Nightcall Kavinsky" in text for _chat_id, text, _kwargs in bot.sent_messages)

    cancel_music_search(123, actor_id=456)


def test_background_music_session_does_not_capture_ordinary_chat_text(monkeypatch):
    bot = FakeBot()
    music_pending = ModeManager()
    ai_service = SimpleNamespace(clear_session=Mock())
    execute_music_search = Mock()
    handle_music_refinement = Mock(return_value=False)
    process_calls = []
    monkeypatch.setattr(
        "handlers.message_handlers.process_ai_message",
        lambda *args, **kwargs: process_calls.append((args, kwargs)),
    )

    register_message_handlers(
        bot=bot,
        ai_service=ai_service,
        music_pending=music_pending,
        execute_music_search=execute_music_search,
        handle_music_refinement=handle_music_refinement,
    )

    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=SimpleNamespace(id=111, first_name="Alice", username="alice"),
        message_id=83,
        date=None,
        caption=None,
        text="Расскажи, что думаешь об этой песне",
    )
    bot.handlers["text"](message)

    handle_music_refinement.assert_called_once_with(
        -100123,
        message.text,
        actor_id=111,
        on_admitted=handle_music_refinement.call_args.kwargs["on_admitted"],
    )
    assert len(process_calls) == 1
    assert process_calls[0][0][3] == message.text


def test_unrecognized_command_clears_only_sender_mode_and_never_enters_ai(monkeypatch):
    bot = FakeBot()
    music_pending = ModeManager()
    music_pending.set((-100123, 111), "lyrics")
    music_pending.set((-100123, 222), "search")
    ai_service = SimpleNamespace(clear_session=Mock())
    process_ai_message = Mock()
    monkeypatch.setattr("handlers.message_handlers.process_ai_message", process_ai_message)

    register_message_handlers(
        bot=bot,
        ai_service=ai_service,
        music_pending=music_pending,
        execute_music_search=Mock(),
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=SimpleNamespace(id=111),
        message_id=84,
        date=None,
        caption=None,
        text="/unknown",
    )
    bot.handlers["text"](message)

    assert music_pending.get((-100123, 111)) is None
    assert music_pending.get((-100123, 222)) == "search"
    process_ai_message.assert_not_called()

def test_active_music_refinement_is_routed_before_general_ai(monkeypatch):
    bot = FakeBot()
    ai_service = SimpleNamespace(clear_session=Mock())
    refinement = Mock(return_value=True)
    process_ai_message = Mock()
    monkeypatch.setattr(
        "handlers.message_handlers.process_ai_message",
        process_ai_message,
    )
    register_message_handlers(
        bot=bot,
        ai_service=ai_service,
        music_pending=ModeManager(),
        execute_music_search=Mock(),
        handle_music_refinement=refinement,
    )

    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=SimpleNamespace(id=456, first_name="Alice", username="alice"),
        message_id=90,
        date=None,
        caption=None,
        text="Нет, Кишлак поёт",
    )
    bot.handlers["text"](message)

    refinement.assert_called_once()
    assert refinement.call_args.args == (-100123, "Нет, Кишлак поёт")
    assert refinement.call_args.kwargs["actor_id"] == 456
    assert callable(refinement.call_args.kwargs["on_admitted"])
    process_ai_message.assert_not_called()




def test_text_reply_to_message_passes_text_as_transient_routing_context(monkeypatch):
    bot = FakeBot()
    calls = []
    monkeypatch.setattr(
        "handlers.message_handlers.process_ai_message",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    register_message_handlers(
        bot=bot,
        ai_service=SimpleNamespace(),
        music_pending=ModeManager(),
        execute_music_search=Mock(),
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=123),
        from_user=SimpleNamespace(id=456, first_name="Alice", username="alice"),
        message_id=91,
        date=None,
        caption=None,
        text="Что за песня?",
        reply_to_message=SimpleNamespace(text="A long lyric fragment from the song", caption=None),
    )

    bot.handlers["text"](message)

    assert calls[0][1]["routing_context"] == "A long lyric fragment from the song"
