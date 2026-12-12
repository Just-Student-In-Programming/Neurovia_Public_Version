import json
from types import SimpleNamespace

from telebot import types

from handlers.subscription_handlers import SubscriptionHandlers
from services.subscription_service import SubscriptionService


class FakeBot:
    def __init__(self, error=None):
        self.error = error
        self.calls = []
        self.messages = []
        self.callback_handlers = []

    def get_chat_member(self, chat_id, user_id):
        self.calls.append((chat_id, user_id))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(status="left")

    def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text, kwargs))

    def callback_query_handler(self, func):
        def decorator(handler):
            self.callback_handlers.append((func, handler))
            return handler
        return decorator

    def answer_callback_query(self, callback_id, **kwargs):
        self.callback_answer = (callback_id, kwargs)

    def edit_message_text(self, text, **kwargs):
        self.edited_message = (text, kwargs)


def test_api_outage_shows_retry_not_a_false_subscription_prompt(monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    bot = FakeBot(error=TimeoutError("Telegram API timeout"))
    service = SubscriptionService(
        bot.get_chat_member,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )
    handlers = SubscriptionHandlers(bot, service)
    message = types.Message.de_json(json.dumps({
        "message_id": 1,
        "date": 1760000000,
        "chat": {"id": 456, "type": "private"},
        "from": {"id": 123, "is_bot": False, "first_name": "Test"},
        "text": "hello",
    }))

    assert handlers.admit_update(message) is False
    chat_id, text, kwargs = bot.messages[0]
    assert chat_id == 456
    assert "Telegram временно не отвечает" in text
    assert "подпишись на наш канал" not in text
    buttons = [
        button.callback_data
        for row in kwargs["reply_markup"].keyboard
        for button in row
    ]
    assert buttons == ["nvsub:check"]


def test_non_member_gets_join_prompt(monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    bot = FakeBot()
    service = SubscriptionService(
        bot.get_chat_member,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )
    handlers = SubscriptionHandlers(bot, service)
    message = types.Message.de_json(json.dumps({
        "message_id": 2,
        "date": 1760000000,
        "chat": {"id": 456, "type": "private"},
        "from": {"id": 123, "is_bot": False, "first_name": "Test"},
        "text": "hello",
    }))

    assert handlers.admit_update(message) is False
    markup = bot.messages[0][2]["reply_markup"]
    assert markup.keyboard[0][0].url == "https://t.me/example"
    assert markup.keyboard[1][0].callback_data == "nvsub:check"


def test_subscription_check_callback_is_registered():
    bot = FakeBot()
    service = SubscriptionService(
        bot.get_chat_member,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )
    handlers = SubscriptionHandlers(bot, service)

    handlers.register_handlers()

    assert len(bot.callback_handlers) == 1
    predicate, _callback = bot.callback_handlers[0]
    assert predicate(SimpleNamespace(data="nvsub:check")) is True
    assert predicate(SimpleNamespace(data="other")) is False


def test_invalid_channel_url_does_not_create_invalid_url_button(monkeypatch, caplog):
    import logging

    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    bot = FakeBot()
    service = SubscriptionService(
        bot.get_chat_member,
        channel_id=-100123,
        channel_url="not-a-url",
    )
    handlers = SubscriptionHandlers(bot, service)
    message = types.Message.de_json(json.dumps({
        "message_id": 3,
        "date": 1760000000,
        "chat": {"id": 456, "type": "private"},
        "from": {"id": 123, "is_bot": False, "first_name": "Test"},
        "text": "hello",
    }))

    with caplog.at_level(logging.ERROR, logger="neurovia.subscription"):
        assert handlers.admit_update(message) is False

    markup = bot.messages[0][2]["reply_markup"]
    buttons = [button for row in markup.keyboard for button in row]
    assert len(buttons) == 1
    assert buttons[0].callback_data == "nvsub:check"
    assert "subscription.prompt_invalid_channel_url" in caplog.text


def test_non_private_chat_is_not_sent_subscription_prompt(monkeypatch, caplog):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    bot = FakeBot()
    service = SubscriptionService(
        bot.get_chat_member,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )
    handlers = SubscriptionHandlers(bot, service)
    message = types.Message.de_json(json.dumps({
        "message_id": 4,
        "date": 1760000000,
        "chat": {"id": -100456, "type": "supergroup"},
        "from": {"id": 123, "is_bot": False, "first_name": "Test"},
        "text": "hello",
    }))

    import logging

    with caplog.at_level(logging.INFO, logger="neurovia.subscription"):
        assert handlers.admit_update(message) is False

    assert bot.messages == []
    assert "subscription.prompt_skipped_non_private" in caplog.text



def test_required_channel_url_validation():
    import pytest

    import config

    assert config._validate_required_channel_url("https://t.me/NEUR0VIA_AI") == (
        "https://t.me/NEUR0VIA_AI"
    )
    assert config._validate_required_channel_url("https://t.me/+invite-code") == (
        "https://t.me/+invite-code"
    )
    invalid_urls = (
        "",
        "not-a-url",
        "http://t.me/channel",
        "https://t.me",
        "https://t.me.evil/channel",
    )
    for invalid_url in invalid_urls:
        with pytest.raises(ValueError, match="REQUIRED_CHANNEL_URL"):
            config._validate_required_channel_url(invalid_url)



def test_prompt_failure_logs_channel_user_chat_and_traceback(monkeypatch, caplog):
    import logging

    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    bot = FakeBot()

    def fail_send_message(*args, **kwargs):
        raise RuntimeError("Telegram send failed")

    bot.send_message = fail_send_message
    service = SubscriptionService(
        bot.get_chat_member,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )
    handlers = SubscriptionHandlers(bot, service)
    message = types.Message.de_json(json.dumps({
        "message_id": 5,
        "date": 1760000000,
        "chat": {"id": 456, "type": "private"},
        "from": {"id": 123, "is_bot": False, "first_name": "Test"},
        "text": "hello",
    }))

    with caplog.at_level(logging.ERROR, logger="neurovia.subscription"):
        assert handlers.admit_update(message) is False

    records = [
        record for record in caplog.records
        if "subscription.prompt_failed" in record.message
    ]
    assert len(records) == 1
    assert "channel_id=-100123" in records[0].message
    assert "user_id=123" in records[0].message
    assert "chat_id=456" in records[0].message
    assert "error_type=RuntimeError" in records[0].message
    assert records[0].exc_info is not None



def test_successful_subscription_resumes_start_handler_once(monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    bot = FakeBot()
    service = SubscriptionService(
        bot.get_chat_member,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )
    service.check = lambda user_id, force=False: "subscribed"
    handlers = SubscriptionHandlers(bot, service)
    started = []
    handlers.set_start_handler(
        lambda message, **kwargs: started.append((message, kwargs))
    )
    handlers.register_handlers()
    _predicate, callback_handler = bot.callback_handlers[0]
    callback = SimpleNamespace(
        id="callback-1",
        data="nvsub:check",
        from_user=SimpleNamespace(id=123),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=456),
            message_id=789,
        ),
    )

    callback_handler(callback)
    callback_handler(callback)

    assert len(started) == 1
    assert started[0][0] is callback.message
    assert started[0][1] == {
        "user_override": callback.from_user,
        "reply": False,
    }
    assert bot.edited_message[0] == (
        "✅ Подписка подтверждена. Neurovia снова доступна."
    )
