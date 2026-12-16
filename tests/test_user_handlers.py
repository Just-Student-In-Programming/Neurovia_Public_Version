import os
os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from types import SimpleNamespace
from unittest.mock import Mock

from handlers.user_handlers import register_user_handlers
from services.mode_manager import ModeManager


class FakeBot:
    def __init__(self):
        self.handlers = []
        self.replies = []
        self.sent_messages = []
        self.deleted_messages = []

    def message_handler(self, **options):
        def register(function):
            self.handlers.append((options, function))
            return function
        return register

    def my_chat_member_handler(self, **options):
        def register(function):
            self.handlers.append(({"my_chat_member": True, **options}, function))
            return function
        return register

    def reply_to(self, message, text, **kwargs):
        self.replies.append((message, text, kwargs))

    def send_message(self, chat_id, text, **kwargs):
        self.sent_messages.append((chat_id, text, kwargs))

    def delete_message(self, chat_id, message_id):
        self.deleted_messages.append((chat_id, message_id))

    def handler_for_command(self, command):
        return next(
            function
            for options, function in self.handlers
            if options.get("commands") == [command]
        )


def register(
    bot,
    ai_service,
    cancel_music_search=None,
    user_repository=None,
    cancel_popular_search=None,
    music_pending=None,
):
    repository = user_repository or Mock()
    register_user_handlers(
        bot=bot,
        ai_service=ai_service,
        user_repository=repository,
        music_pending=music_pending if music_pending is not None else ModeManager(),
        cancel_music_search=cancel_music_search,
        cancel_popular_search=cancel_popular_search,
    )
    return repository


def test_group_reset_without_sender_id_does_not_clear_any_users_state():
    bot = FakeBot()
    history = Mock()
    ai_service = SimpleNamespace(history=history, reset_history=Mock())
    cancel_music_search = Mock()
    register(bot, ai_service, cancel_music_search)

    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=None,
        message_id=77,
        text="/reset",
    )
    bot.handler_for_command("reset")(message)

    history.clear.assert_not_called()
    ai_service.reset_history.assert_not_called()
    cancel_music_search.assert_not_called()
    assert "не изменены" in bot.replies[-1][1]


def test_start_without_sender_id_does_not_cancel_group_music_sessions():
    bot = FakeBot()
    ai_service = SimpleNamespace(history=Mock(), clear_session=Mock())
    cancel_music_search = Mock()
    register(bot, ai_service, cancel_music_search)

    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=None,
        message_id=78,
        date=None,
        text="/start",
    )
    bot.handler_for_command("start")(message)

    cancel_music_search.assert_not_called()
    assert bot.replies


def test_group_reset_with_sender_id_only_clears_that_users_scope():
    bot = FakeBot()
    history = Mock()
    ai_service = SimpleNamespace(history=history, reset_history=Mock())
    cancel_music_search = Mock()
    music_pending = ModeManager()
    music_pending.set((-100123, 111), "search")

    register_user_handlers(
        bot=bot,
        ai_service=ai_service,
        user_repository=Mock(),
        music_pending=music_pending,
        cancel_music_search=cancel_music_search,
    )

    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=SimpleNamespace(id=111, first_name="Alice", last_name=None, username="alice"),
        message_id=79,
        date=None,
        text="/reset",
    )
    bot.handler_for_command("reset")(message)

    ai_service.reset_history.assert_called_once_with(-100123, 111)
    history.clear.assert_not_called()
    cancel_music_search.assert_called_once_with(-100123, actor_id=111)
    assert music_pending.get((-100123, 111)) is None

def test_start_uses_atomic_repository_result_without_separate_reads():
    bot = FakeBot()
    ai_service = SimpleNamespace(history=Mock(), clear_session=Mock())
    repository = Mock()
    repository.register_start.return_value = (
        "returning",
        {"start_count": 8},
    )
    register(bot, ai_service, user_repository=repository)

    message = SimpleNamespace(
        chat=SimpleNamespace(id=123),
        from_user=SimpleNamespace(id=123, first_name="Test", last_name=None, username="tester"),
        message_id=81,
        date=None,
        text="/start",
    )
    bot.handler_for_command("start")(message)

    repository.register_start.assert_called_once_with("123")
    repository.get.assert_not_called()
    assert "8" in bot.replies[-1][1]
    assert "С возвращением" in bot.replies[-1][1]


def test_start_uses_recent_status_from_atomic_registration():
    bot = FakeBot()
    ai_service = SimpleNamespace(history=Mock(), clear_session=Mock())
    repository = Mock()
    repository.register_start.return_value = (
        "recent",
        {"start_count": 8},
    )
    register(bot, ai_service, user_repository=repository)

    message = SimpleNamespace(
        chat=SimpleNamespace(id=123),
        from_user=SimpleNamespace(id=123, first_name="Test", last_name=None, username="tester"),
        message_id=82,
        date=None,
        text="/start",
    )
    bot.handler_for_command("start")(message)

    assert bot.replies[-1][1] == (
        "Neurovia уже готов к работе.\n"
        "Продолжайте диалог или выберите нужную функцию в меню. Чем могу помочь?"
    )


def test_start_new_user_receives_professional_welcome():
    bot = FakeBot()
    repository = Mock()
    repository.register_start.return_value = ("new", {"start_count": 1})
    register(bot, SimpleNamespace(history=Mock()), user_repository=repository)

    message = SimpleNamespace(
        chat=SimpleNamespace(id=123),
        from_user=SimpleNamespace(id=123, first_name="Test", last_name=None, username="tester"),
        message_id=83,
        date=None,
        text="/start",
    )
    bot.handler_for_command("start")(message)

    assert bot.replies[-1][1] == (
        "Здравствуйте. Я Neurovia — AI-ассистент для диалога, "
        "работы с информацией и музыкой.\n\n"
        "Задайте вопрос или выберите функцию в меню."
    )


def test_help_uses_plain_text_labels_and_documents_commands():
    bot = FakeBot()
    register(bot, SimpleNamespace(history=Mock()), user_repository=Mock())
    message = SimpleNamespace(
        chat=SimpleNamespace(id=123),
        from_user=SimpleNamespace(id=123),
        message_id=84,
        date=None,
        text="/help",
    )
    bot.handler_for_command("help")(message)

    help_text = bot.replies[-1][1]
    assert "NEUROVIA — ВОЗМОЖНОСТИ" in help_text
    for command in ("/start", "/help", "/music", "/reset", "/cancel"):
        assert command in help_text
    assert not any(0x1F000 <= ord(char) <= 0x1FAFF for char in help_text)


def test_bot_removal_from_group_cancels_all_group_music_searches():
    bot = FakeBot()
    ai_service = SimpleNamespace(history=Mock(), clear_session=Mock())
    cancel_music_search = Mock()
    cancel_popular_search = Mock()
    register(
        bot,
        ai_service,
        cancel_music_search,
        cancel_popular_search=cancel_popular_search,
    )

    handler = next(
        function
        for options, function in bot.handlers
        if options.get("my_chat_member")
    )
    update = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=None,
        new_chat_member=SimpleNamespace(status="kicked"),
    )

    handler(update)

    cancel_music_search.assert_called_once_with(-100123)
    cancel_popular_search.assert_called_once_with(chat_id=-100123)


def test_private_bot_block_cancels_only_the_private_users_music_session():
    bot = FakeBot()
    ai_service = SimpleNamespace(history=Mock(), clear_session=Mock())
    cancel_music_search = Mock()
    cancel_popular_search = Mock()
    register(
        bot,
        ai_service,
        cancel_music_search,
        cancel_popular_search=cancel_popular_search,
    )

    handler = next(
        function
        for options, function in bot.handlers
        if options.get("my_chat_member")
    )
    update = SimpleNamespace(
        chat=SimpleNamespace(id=123),
        from_user=SimpleNamespace(id=123, first_name="Test", last_name=None, username="tester"),
        new_chat_member=SimpleNamespace(status="kicked"),
    )

    handler(update)

    cancel_music_search.assert_called_once_with(123, actor_id=123)
    cancel_popular_search.assert_called_once_with(chat_id=123, actor_id=123)

def test_group_reset_cancels_only_requesting_users_top10_state():
    bot = FakeBot()
    ai_service = SimpleNamespace(history=Mock(), reset_history=Mock())
    cancel_music_search = Mock()
    cancel_popular_search = Mock()
    register(
        bot,
        ai_service,
        cancel_music_search,
        cancel_popular_search=cancel_popular_search,
    )

    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=SimpleNamespace(id=111, first_name="Alice", last_name=None, username="alice"),
        message_id=90,
        text="/reset",
    )
    bot.handler_for_command("reset")(message)

    cancel_music_search.assert_called_once_with(-100123, actor_id=111)
    cancel_popular_search.assert_called_once_with(chat_id=-100123, actor_id=111)



def test_joke_prompt_bounds_each_recent_assistant_message(monkeypatch):
    import handlers.user_handlers as module
    from handlers.keyboards import JOKE_BUTTON

    bot = FakeBot()
    long_text = "A" * 500
    history = Mock()
    history.get.return_value = [
        {"role": "assistant", "content": long_text},
        {"role": "user", "content": "ignore this"},
        {"role": "assistant", "content": long_text},
        {"role": "assistant", "content": long_text},
        {"role": "assistant", "content": None},
    ]
    ai_service = SimpleNamespace(history=history)
    process_ai_message = Mock()
    monkeypatch.setattr(module, "process_ai_message", process_ai_message)

    register_user_handlers(
        bot=bot,
        ai_service=ai_service,
        user_repository=Mock(),
        music_pending=ModeManager(),
    )
    joke_handler = next(
        function for _options, function in bot.handlers
        if function.__name__ == "joke_button"
    )
    joke_handler(SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=SimpleNamespace(id=111, first_name="Alice", username="alice"),
        text=JOKE_BUTTON,
    ))

    prompt = process_ai_message.call_args.args[3]
    assert prompt.count("A" * 200) == 3
    assert "A" * 201 not in prompt
    assert "ignore this" not in prompt


def test_help_and_joke_buttons_clear_only_requesting_users_mode(monkeypatch):
    import handlers.user_handlers as module
    from handlers.keyboards import HELP_BUTTON, JOKE_BUTTON

    bot = FakeBot()
    music_pending = ModeManager()
    chat_id, alice_id, bob_id = -100123, 111, 222
    music_pending.set((chat_id, alice_id), "lyrics")
    music_pending.set((chat_id, bob_id), "search")
    ai_service = SimpleNamespace(history=Mock())
    ai_service.history.get.return_value = []
    cancel_popular_search = Mock()
    cancel_music_search = Mock()
    process_ai_message = Mock()
    monkeypatch.setattr(module, "process_ai_message", process_ai_message)

    register_user_handlers(
        bot=bot,
        ai_service=ai_service,
        user_repository=Mock(),
        music_pending=music_pending,
        cancel_music_search=cancel_music_search,
        cancel_popular_search=cancel_popular_search,
    )
    help_handler = next(
        function for _options, function in bot.handlers
        if function.__name__ == "help_button"
    )
    joke_handler = next(
        function for _options, function in bot.handlers
        if function.__name__ == "joke_button"
    )

    help_handler(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=alice_id),
        text=HELP_BUTTON,
    ))
    assert music_pending.get((chat_id, alice_id)) is None
    assert music_pending.get((chat_id, bob_id)) == "search"

    music_pending.set((chat_id, alice_id), "continue")
    joke_handler(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=alice_id),
        text=JOKE_BUTTON,
    ))
    assert music_pending.get((chat_id, alice_id)) is None
    assert music_pending.get((chat_id, bob_id)) == "search"
    assert cancel_popular_search.call_count == 2
    assert cancel_music_search.call_count == 2
    assert all(
        call.kwargs == {
            "actor_id": alice_id,
            "clear_awaiting_clue": True,
        }
        for call in cancel_music_search.call_args_list
    )
    process_ai_message.assert_called_once()
