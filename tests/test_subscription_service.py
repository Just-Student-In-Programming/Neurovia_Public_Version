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
        assert service.check(123) == "checking"
        assert service.check(123, force=True) == "unavailable"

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



def test_concurrent_checks_for_same_user_share_one_provider_request():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered = Event()
    release = Event()
    calls = []

    def checker(chat_id, user_id):
        calls.append((chat_id, user_id))
        entered.set()
        assert release.wait(timeout=2)
        return SimpleNamespace(status="member")

    service = SubscriptionService(
        checker,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(service.check, 123, force=True)
        assert entered.wait(timeout=1)
        second = executor.submit(service.check, 123, force=True)
        assert second.result(timeout=1) == "checking"
        release.set()
        assert first.result(timeout=2) == "subscribed"

    assert calls == [(-100123, 123)]


def test_global_subscription_check_capacity_is_bounded():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import time

    entered = Event()
    release = Event()
    calls = []
    active = 0
    active_lock = __import__("threading").Lock()
    max_active = 0

    def checker(chat_id, user_id):
        nonlocal active, max_active
        with active_lock:
            active += 1
            max_active = max(max_active, active)
            calls.append((chat_id, user_id))
            entered.set()
        assert release.wait(timeout=2)
        with active_lock:
            active -= 1
        return SimpleNamespace(status="member")

    service = SubscriptionService(
        checker,
        channel_id=-100123,
        channel_url="https://t.me/example",
        max_concurrent_checks=2,
    )
    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = [
            executor.submit(service.check, user_id, force=True)
            for user_id in range(100, 106)
        ]
        assert entered.wait(timeout=1)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if sum(future.done() for future in futures) >= 4:
                break
            time.sleep(0.01)
        assert sum(future.done() for future in futures) >= 4
        release.set()
        results = [future.result(timeout=2) for future in futures]

    assert results.count("unavailable") == 4
    assert max_active == 2
    assert len(calls) == 2



def test_unavailable_retry_backoff_is_bypassed_only_by_force_check():
    bot = FakeBot(error=TimeoutError("temporary"))
    service = SubscriptionService(
        bot.get_chat_member,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )

    assert service.check(321) == "unavailable"
    assert service.check(321) == "checking"
    assert len(bot.calls) == 1

    assert service.check(321, force=True) == "unavailable"
    assert len(bot.calls) == 2



def test_inflight_forced_refresh_takes_precedence_over_cached_membership():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered = Event()
    release = Event()
    calls = []

    def checker(_chat_id, _user_id):
        calls.append(True)
        if len(calls) == 1:
            return SimpleNamespace(status="member")
        entered.set()
        assert release.wait(timeout=2)
        return SimpleNamespace(status="left")

    service = SubscriptionService(
        checker,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )
    assert service.check(123) == "subscribed"

    with ThreadPoolExecutor(max_workers=1) as executor:
        refresh = executor.submit(service.check, 123, force=True)
        assert entered.wait(timeout=1)
        assert service.check(123) == "checking"
        release.set()
        assert refresh.result(timeout=2) == "not_subscribed"

    assert calls == [True, True]
