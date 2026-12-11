from types import SimpleNamespace
from unittest.mock import Mock

import core.telegram_identity as identity_module


def test_initialize_bot_identity_fetches_and_publishes_current_bot():
    bot = Mock()
    bot.get_me.return_value = SimpleNamespace(
        id=9283154547,
        username="NEUR0VIA_bot",
        first_name="Neurovia",
    )

    identity = identity_module.initialize_bot_identity(bot)

    bot.get_me.assert_called_once_with()
    assert identity.bot_id == 9283154547
    assert identity.username == "NEUR0VIA_bot"
    assert identity.first_name == "Neurovia"
    assert identity_module.BOT_INFO is bot.get_me.return_value
    assert identity_module.BOT_ID == 9283154547
    assert identity_module.BOT_USERNAME == "NEUR0VIA_bot"
    assert identity_module.get_bot_identity() == identity


def test_initialize_bot_identity_supports_accounts_without_username():
    bot = Mock()
    bot.get_me.return_value = SimpleNamespace(
        id=123456,
        username=None,
        first_name="Control Manager",
    )

    identity = identity_module.initialize_bot_identity(bot)

    assert identity.bot_id == 123456
    assert identity.username is None
    assert identity_module.BOT_USERNAME is None


def test_initialize_bot_identity_rejects_missing_bot_id():
    bot = Mock()
    bot.get_me.return_value = SimpleNamespace(username="broken_bot")

    try:
        identity_module.initialize_bot_identity(bot)
    except RuntimeError as exc:
        assert "числовой ID" in str(exc)
    else:
        raise AssertionError("Expected invalid Telegram identity to be rejected")
