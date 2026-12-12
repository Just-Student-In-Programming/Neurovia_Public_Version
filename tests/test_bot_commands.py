import os
os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-api-key")
from unittest.mock import MagicMock
import core.bot as bot_module

def test_configure_bot_commands_registers_public_and_admin_commands_only_in_scoped_menus(monkeypatch):
    bot = MagicMock()
    monkeypatch.setattr(bot_module.config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(bot_module.config, "ADMIN_IDS", frozenset({123, 456}))
    bot_module.configure_bot_commands(bot)
    calls = bot.set_my_commands.call_args_list
    assert len(calls) == 6
    for call, scope_type in zip(calls[:3], (bot_module.types.BotCommandScopeDefault,
            bot_module.types.BotCommandScopeAllPrivateChats, bot_module.types.BotCommandScopeAllGroupChats)):
        assert isinstance(call.kwargs["scope"], scope_type)
        assert [item.command for item in call.args[0]] == ["start", "help", "music", "reset", "cancel"]
    assert calls[3].args == ([],)
    assert isinstance(calls[3].kwargs["scope"], bot_module.types.BotCommandScopeChat)
    assert calls[3].kwargs["scope"].chat_id == -5469507329
    for call, admin_id in zip(calls[4:], (123, 456)):
        scope = call.kwargs["scope"]
        assert isinstance(scope, bot_module.types.BotCommandScopeChatMember)
        assert scope.chat_id == -5469507329 and scope.user_id == admin_id
        assert [item.command for item in call.args[0]] == ["console", "help", "diagnostics", "moderation", "users", "user", "blacklist", "block", "unblock", "unmute"]

def test_configure_bot_commands_removes_legacy_reply_keyboard_from_admin_group(monkeypatch):
    bot = MagicMock()
    monkeypatch.setattr(bot_module.config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(bot_module.config, "ADMIN_IDS", frozenset({123}))

    bot_module.configure_bot_commands(bot)

    bot.send_message.assert_called_once()
    args = bot.send_message.call_args
    assert args.args[:2] == (-5469507329, "\u2063")
    assert args.kwargs["disable_notification"] is True
    assert isinstance(args.kwargs["reply_markup"], bot_module.types.ReplyKeyboardRemove)
    bot.delete_message.assert_called_once_with(-5469507329, bot.send_message.return_value.message_id)


def test_configure_bot_commands_skips_admin_menu_without_configuration(monkeypatch):
    bot = MagicMock()
    monkeypatch.setattr(bot_module.config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(bot_module.config, "ADMIN_IDS", frozenset())
    bot_module.configure_bot_commands(bot)
    assert bot.set_my_commands.call_count == 3

def test_configure_bot_commands_does_not_raise_when_telegram_api_fails(monkeypatch):
    bot = MagicMock()
    bot.set_my_commands.side_effect = RuntimeError("Telegram API unavailable")
    monkeypatch.setattr(bot_module.config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(bot_module.config, "ADMIN_IDS", frozenset({123}))
    bot_module.configure_bot_commands(bot)


def test_telegram_request_timeouts_allow_slow_audio_uploads():
    assert bot_module.apihelper.CONNECT_TIMEOUT == 90
    assert bot_module.apihelper.READ_TIMEOUT == 120
    assert bot_module.apihelper.RETRY_ON_ERROR is False



def test_create_bot_installs_shared_message_safety(monkeypatch):
    bot = MagicMock()
    monkeypatch.setattr(bot_module.telebot, "TeleBot", lambda *_args, **_kwargs: bot)

    created = bot_module.create_bot("test-token")

    assert created is bot
    assert bot._neurovia_message_safety_installed is True
    assert callable(bot.send_message)
    assert callable(bot.edit_message_text)


def test_create_bot_uses_explicit_configured_handler_thread_count(monkeypatch):
    created = {}
    fake_bot = MagicMock()

    def fake_telebot(token, **kwargs):
        created["token"] = token
        created["kwargs"] = kwargs
        return fake_bot

    monkeypatch.setattr(bot_module.config, "TELEGRAM_NUM_THREADS", 7)
    monkeypatch.setattr(bot_module.telebot, "TeleBot", fake_telebot)
    monkeypatch.setattr(bot_module, "wrap_bot_handler_registration", lambda bot: None)

    result = bot_module.create_bot("test-token")

    assert result is fake_bot
    assert created == {
        "token": "test-token",
        "kwargs": {
            "parse_mode": None,
            "threaded": True,
            "num_threads": 7,
        },
    }
