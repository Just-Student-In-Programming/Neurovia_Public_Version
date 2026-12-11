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

    def get_chat_member(self, chat_id, user_id, timeout=None):
        self.calls.append((chat_id, user_id, timeout))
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
