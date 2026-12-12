from types import SimpleNamespace

from services.subscription_service import SubscriptionService


class FakeBot:
    def __init__(self, members=None, error=None):
        self.members = list(members or [])
        self.error = error
        self.calls = []
        self.messages = []

    def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text, kwargs))

    def get_chat_member(self, chat_id, user_id):
        self.calls.append((chat_id, user_id))
        if self.error is not None:
            raise self.error
        return self.members.pop(0)


def test_subscription_statuses_and_restricted_membership():
    bot = FakeBot([
        SimpleNamespace(status="creator"),
        SimpleNamespace(status="administrator"),
        SimpleNamespace(status="member"),
        SimpleNamespace(status="restricted", is_member=True),
        SimpleNamespace(status="restricted", is_member=False),
        SimpleNamespace(status="left"),
        SimpleNamespace(status="kicked"),
    ])
    service = SubscriptionService(bot.get_chat_member, channel_id=-100123, channel_url="https://t.me/example")

    assert [service.check(user_id, force=True) for user_id in range(1, 8)] == [
        "subscribed", "subscribed", "subscribed", "subscribed",
        "not_subscribed", "not_subscribed", "not_subscribed",
    ]
    assert bot.calls == [(-100123, user_id) for user_id in range(1, 8)]


def test_subscription_result_is_cached_and_force_check_refreshes():
    bot = FakeBot([
        SimpleNamespace(status="left"),
        SimpleNamespace(status="member"),
    ])
    service = SubscriptionService(
        bot.get_chat_member, channel_id=-100123, channel_url="https://t.me/example",
    )

    assert service.check(123) == "not_subscribed"
    assert service.check(123) == "not_subscribed"
    assert len(bot.calls) == 1
    assert bot.calls[0] == (-100123, 123)

    assert service.check(123, force=True) == "subscribed"
    assert len(bot.calls) == 2


def test_api_failure_is_unavailable_is_not_cached_and_logs_context(caplog):
    import logging

    bot = FakeBot(error=TimeoutError("Telegram API timeout"))
    service = SubscriptionService(
        bot.get_chat_member, channel_id=-100123, channel_url="https://t.me/example",
    )

    with caplog.at_level(logging.ERROR, logger="neurovia.subscription"):
        assert service.check(123) == "unavailable"
        assert service.check(123) == "unavailable"

    assert len(bot.calls) == 2
    error_records = [
        record for record in caplog.records
        if "subscription.check_unavailable" in record.message
    ]
    assert len(error_records) == 2
    assert all("channel_id=-100123" in record.message for record in error_records)
    assert all("user_id=123" in record.message for record in error_records)
    assert all("error_type=TimeoutError" in record.message for record in error_records)
    assert all(record.exc_info is not None for record in error_records)


def test_empty_channel_id_disables_subscription_gate():
    bot = FakeBot()
    service = SubscriptionService(bot.get_chat_member, channel_id="", channel_url="")

    assert service.enabled is False
    assert service.check(123) == "subscribed"
    assert bot.calls == []
