import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from telebot.apihelper import ApiTelegramException

import core.application as application_module
from core.application import (
    Application,
    _TelegramPollingConnectionMonitor,
    _TelegramPollingNetworkError,
)


@pytest.fixture(autouse=True)
def disable_admin_activity_reports_by_default(monkeypatch):
    """Keep admin notifications opt-in in tests that do not cover the report."""
    monkeypatch.setattr(application_module.config, "ADMIN_CHAT_ID", 0)


class FakeBot:
    def __init__(self, polling_effects):
        self.polling_effects = iter(polling_effects)
        self.stop_calls = 0
        self.stop_bot_calls = 0
        self.polling_calls = 0
        self.polling_kwargs = []
        self.update_calls = []
        self.delete_webhook_calls = []

    def get_updates(self, **kwargs):
        self.update_calls.append(kwargs)
        return []

    def send_message(self, chat_id, text):
        return SimpleNamespace(chat=SimpleNamespace(id=chat_id), text=text)

    def delete_webhook(self, **kwargs):
        self.delete_webhook_calls.append(kwargs)
        return True

    def get_me(self):
        return SimpleNamespace(
            id=123456789,
            username="neurovia_test_bot",
            first_name="Neurovia",
        )

    def infinity_polling(self, **kwargs):
        self.polling_calls += 1
        self.polling_kwargs.append(kwargs)
        effect = next(self.polling_effects)
        if isinstance(effect, BaseException):
            raise effect

    def stop_polling(self):
        self.stop_calls += 1

    def stop_bot(self):
        self.stop_bot_calls += 1
        self.stop_polling()


class FakeService:
    def __init__(self):
        self.shutdown_calls = 0

    def shutdown(self):
        self.shutdown_calls += 1


class FakeGroq:
    def __init__(self):
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


@pytest.fixture
def application(monkeypatch):
    monkeypatch.setattr(application_module, "configure_bot_commands", lambda bot: None)
    bot = FakeBot([KeyboardInterrupt()])
    service = FakeService()
    groq = FakeGroq()
    app = Application(bot, groq, service)
    app._lifecycle_client.start = lambda **_kwargs: True
    app._lifecycle_client.stop = lambda: True
    return app, bot, service, groq


def test_ctrl_c_runs_graceful_shutdown(application, caplog):
    app, bot, service, groq = application

    with caplog.at_level(logging.INFO):
        app.start()

    messages = [record.getMessage() for record in caplog.records]
    assert any("штатное завершение Neurovia" in message for message in messages)
    assert any("Telegram bot and worker pool — успешно" in message for message in messages)
    assert any("MusicService — успешно" in message for message in messages)
    assert any("Клиент Groq — успешно" in message for message in messages)
    assert bot.stop_calls >= 1
    assert bot.stop_bot_calls == 1
    assert service.shutdown_calls == 1
    assert groq.close_calls == 1


def test_recoverable_polling_error_retries(application, monkeypatch):
    app, bot, service, groq = application
    bot.polling_effects = iter([RuntimeError("temporary Telegram error"), KeyboardInterrupt()])
    monkeypatch.setattr(
        application_module.threading.Event,
        "wait",
        lambda _event, _timeout=None: False,
    )

    app.start()

    assert bot.polling_calls == 2
    assert service.shutdown_calls == 1
    assert groq.close_calls == 1


def test_startup_failure_still_runs_application_teardown(application):
    app, bot, service, groq = application
    app._lifecycle_client.start = lambda **_kwargs: (_ for _ in ()).throw(
        RuntimeError("IPC start failed")
    )

    with pytest.raises(RuntimeError, match="IPC start failed"):
        app.start()

    assert bot.stop_calls == 1
    assert service.shutdown_calls == 1
    assert groq.close_calls == 1


def test_music_cancellation_failure_keeps_dependent_services_open(monkeypatch):
    monkeypatch.setattr(application_module, "configure_bot_commands", lambda bot: None)
    bot = FakeBot([KeyboardInterrupt()])
    service = FakeService()
    groq = FakeGroq()
    app = Application(
        bot,
        groq,
        service,
        cancel_music_search=Mock(side_effect=RuntimeError("cancel failed")),
    )
    app._lifecycle_client.start = lambda **_kwargs: True
    app._lifecycle_client.stop = lambda: True

    app.start()

    assert service.shutdown_calls == 0
    assert groq.close_calls == 0



def test_shutdown_during_identity_lookup_prevents_command_registration_and_polling(application, monkeypatch):
    app, bot, service, groq = application
    configure = Mock()
    monkeypatch.setattr(application_module, "configure_bot_commands", configure)

    def identity_then_shutdown(_bot):
        app.request_shutdown("test lifecycle loss during startup")
        return SimpleNamespace(username="test", bot_id=123)

    monkeypatch.setattr(application_module, "initialize_bot_identity", identity_then_shutdown)

    app.start()

    configure.assert_not_called()
    assert bot.polling_calls == 0
    assert service.shutdown_calls == 1
    assert groq.close_calls == 1


def test_shutdown_immediately_after_lifecycle_start_skips_telegram_startup(application):
    app, bot, service, groq = application

    def start_lifecycle(**_kwargs):
        app.request_shutdown("test early lifecycle loss")
        return True

    app._lifecycle_client.start = start_lifecycle
    with pytest.MonkeyPatch.context() as monkeypatch:
        identity = Mock()
        monkeypatch.setattr(application_module, "initialize_bot_identity", identity)
        app.start()

    identity.assert_not_called()
    assert bot.polling_calls == 0
    assert service.shutdown_calls == 1
    assert groq.close_calls == 1

def test_polling_explicitly_requests_callback_updates(application):
    app, bot, service, groq = application

    app.start()

    assert bot.polling_kwargs[0]["allowed_updates"] == [
        "message",
        "callback_query",
        "my_chat_member",
    ]
    assert bot.polling_kwargs[0]["skip_pending"] is False
    # Keep the HTTP read timeout above Telegram's long-polling wait.
    assert bot.polling_kwargs[0]["long_polling_timeout"] == 5
    assert bot.polling_kwargs[0]["timeout"] == 10



class FakeUpdatesBot:
    def __init__(self, effects):
        self.effects = iter(effects)
        self.calls = 0

    def get_updates(self, **_kwargs):
        self.calls += 1
        effect = next(self.effects)
        if isinstance(effect, BaseException):
            raise effect
        return effect


def test_polling_monitor_logs_connection_loss_once_and_confirms_recovery(caplog):
    error = requests.exceptions.ConnectionError("connection reset")
    bot = FakeUpdatesBot([error, error, []])
    monitor = _TelegramPollingConnectionMonitor(bot)

    assert monitor.install()
    monitor.mark_polling_started()

    with caplog.at_level(logging.INFO):
        with pytest.raises(_TelegramPollingNetworkError) as first_error:
            bot.get_updates()
        with pytest.raises(_TelegramPollingNetworkError):
            bot.get_updates()
        assert bot.get_updates() == []

    monitor.close()

    assert first_error.value.__cause__ is error
    messages = [record.getMessage() for record in caplog.records]
    assert sum("Telegram connection lost." in message for message in messages) == 1
    assert sum("Telegram connection restored." in message for message in messages) == 1
    assert bot.calls == 3




def test_polling_monitor_does_not_report_startup_flush_as_polling_ready(caplog):
    bot = FakeUpdatesBot([[], []])
    monitor = _TelegramPollingConnectionMonitor(bot)
    monitor.install()

    with caplog.at_level(logging.INFO):
        assert bot.get_updates() == []
        assert not any(
            "telegram.polling.connected" in record.getMessage()
            for record in caplog.records
        )
        monitor.mark_polling_started()
        assert bot.get_updates() == []

    monitor.close()

    events = [
        record.getMessage()
        for record in caplog.records
        if "telegram.polling.connected" in record.getMessage()
    ]
    assert events == ["telegram.polling.connected | get_updates_succeeded=true"]

def test_polling_monitor_detects_network_error_wrapped_by_telegram_api_exception(caplog):
    network_error = requests.exceptions.ConnectionError("DNS resolution failed")
    api_error = RuntimeError("Telegram API request failed")
    api_error.__cause__ = network_error
    bot = FakeUpdatesBot([api_error, []])
    monitor = _TelegramPollingConnectionMonitor(bot)
    monitor.install()
    monitor.mark_polling_started()

    with caplog.at_level(logging.INFO):
        with pytest.raises(_TelegramPollingNetworkError) as raised:
            bot.get_updates()
        assert bot.get_updates() == []

    monitor.close()

    assert raised.value.original_error is network_error
    messages = [record.getMessage() for record in caplog.records]
    assert sum("Telegram connection lost." in message for message in messages) == 1
    assert sum("Telegram connection restored." in message for message in messages) == 1


def test_polling_monitor_logs_distinct_network_errors_once(caplog):
    errors = [
        requests.exceptions.ConnectionError("connection reset"),
        requests.exceptions.ConnectTimeout("connection timed out"),
        requests.exceptions.ConnectTimeout("connection timed out"),
    ]
    bot = FakeUpdatesBot(errors)
    monitor = _TelegramPollingConnectionMonitor(bot)
    monitor.install()

    with caplog.at_level(logging.WARNING):
        for _ in errors:
            with pytest.raises(_TelegramPollingNetworkError):
                bot.get_updates()

    monitor.close()

    messages = [record.getMessage() for record in caplog.records]
    assert sum("Telegram connection lost." in message for message in messages) == 1
    assert sum("different network error" in message for message in messages) == 1


def test_polling_monitor_emits_periodic_reminder_during_long_outage(caplog):
    error = requests.exceptions.ConnectionError("connection reset")
    bot = FakeUpdatesBot([error] * 12)
    monitor = _TelegramPollingConnectionMonitor(bot)
    monitor.install()

    with caplog.at_level(logging.WARNING):
        for _ in range(12):
            with pytest.raises(_TelegramPollingNetworkError):
                bot.get_updates()

    monitor.close()

    messages = [record.getMessage() for record in caplog.records]
    assert sum("Telegram connection lost." in message for message in messages) == 1
    assert sum("still unavailable" in message for message in messages) == 1


def test_polling_monitor_starts_new_incident_after_recovery(caplog):
    first_error = requests.exceptions.ConnectionError("first outage")
    second_error = requests.exceptions.ConnectionError("second outage")
    bot = FakeUpdatesBot([first_error, [], second_error])
    monitor = _TelegramPollingConnectionMonitor(bot)
    monitor.install()
    monitor.mark_polling_started()

    with caplog.at_level(logging.INFO):
        with pytest.raises(_TelegramPollingNetworkError):
            bot.get_updates()
        assert bot.get_updates() == []
        with pytest.raises(_TelegramPollingNetworkError):
            bot.get_updates()

    monitor.close()

    messages = [record.getMessage() for record in caplog.records]
    assert sum("Telegram connection lost." in message for message in messages) == 2
    assert sum("Telegram connection restored." in message for message in messages) == 1


def test_polling_monitor_suppresses_only_its_own_telebot_retry_log():
    bot = FakeUpdatesBot([])
    monitor = _TelegramPollingConnectionMonitor(bot)
    monitor.install()

    monitored_record = logging.LogRecord(
        "TeleBot",
        logging.ERROR,
        __file__,
        1,
        "Infinity polling exception: %s",
        ("[neurovia-network-retry] ConnectionError: reset",),
        None,
    )
    unrelated_record = logging.LogRecord(
        "TeleBot",
        logging.ERROR,
        __file__,
        1,
        "Infinity polling exception: %s",
        ("RuntimeError: unexpected polling failure",),
        None,
    )

    assert monitor._log_filter.filter(monitored_record) is False
    assert monitor._log_filter.filter(unrelated_record) is True
    monitor.close()


def test_polling_monitor_restores_original_get_updates_method():
    bot = FakeUpdatesBot([[]])
    original_get_updates = bot.get_updates
    monitor = _TelegramPollingConnectionMonitor(bot)

    assert monitor.install()
    assert bot.get_updates != original_get_updates

    monitor.close()

    assert bot.get_updates == original_get_updates


def test_polling_monitor_does_not_wrap_non_network_errors():
    error = RuntimeError("unexpected API client failure")
    bot = FakeUpdatesBot([error])
    monitor = _TelegramPollingConnectionMonitor(bot)
    monitor.install()

    with pytest.raises(RuntimeError, match="unexpected API client failure") as raised:
        bot.get_updates()

    monitor.close()

    assert raised.value is error


def test_music_workers_are_joined_before_dependent_services_close(monkeypatch):
    events = []

    class OrderedBot(FakeBot):
        def stop_bot(self):
            events.append("telegram_workers")
            super().stop_bot()

    class OrderedService(FakeService):
        def shutdown(self):
            events.append("music_service")
            super().shutdown()

    class OrderedAIService(FakeService):
        def shutdown(self):
            events.append("ai_service")
            super().shutdown()

    class OrderedGroq(FakeGroq):
        def close(self):
            events.append("groq")
            super().close()

    monkeypatch.setattr(application_module, "configure_bot_commands", lambda bot: None)
    bot = OrderedBot([KeyboardInterrupt()])
    service = OrderedService()
    groq = OrderedGroq()
    ai_service = OrderedAIService()

    def stop_music_workers(**kwargs):
        assert kwargs["shutdown"] is True
        assert kwargs["wait_timeout"] >= 30
        events.append("music_workers")
        return True

    app = Application(
        bot,
        groq,
        service,
        cancel_music_search=stop_music_workers,
        ai_service=ai_service,
    )
    app._lifecycle_client.start = lambda **_kwargs: True
    app._lifecycle_client.stop = lambda: True

    app.start()

    assert events == [
        "telegram_workers",
        "music_workers",
        "ai_service",
        "music_service",
        "groq",
    ]


def test_dependent_services_remain_open_when_music_workers_fail_to_stop(monkeypatch):
    monkeypatch.setattr(application_module, "configure_bot_commands", lambda bot: None)
    bot = FakeBot([KeyboardInterrupt()])
    service = FakeService()
    groq = FakeGroq()
    ai_service = FakeService()
    cancel = Mock(return_value=False)
    app = Application(
        bot,
        groq,
        service,
        cancel_music_search=cancel,
        ai_service=ai_service,
    )
    app._lifecycle_client.start = lambda **_kwargs: True
    app._lifecycle_client.stop = lambda: True

    app.start()

    assert bot.stop_bot_calls == 1
    cancel.assert_called_once()
    assert service.shutdown_calls == 0
    assert ai_service.shutdown_calls == 0
    assert groq.close_calls == 0


def test_dependent_services_remain_open_when_telegram_workers_fail_to_stop(monkeypatch):
    monkeypatch.setattr(application_module, "configure_bot_commands", lambda bot: None)

    class BrokenWorkerBot(FakeBot):
        def stop_bot(self):
            raise RuntimeError("Telegram worker pool did not join")

    bot = BrokenWorkerBot([KeyboardInterrupt()])
    service = FakeService()
    groq = FakeGroq()
    cancel_music = Mock(return_value=True)
    app = Application(
        bot,
        groq,
        service,
        cancel_music_search=cancel_music,
    )
    app._lifecycle_client.start = lambda **_kwargs: True
    app._lifecycle_client.stop = lambda: True

    app.start()

    cancel_music.assert_called_once()
    assert service.shutdown_calls == 0
    assert groq.close_calls == 0



def _pending_message(
    chat_id,
    user_id,
    *,
    date,
    text="hello",
    is_bot=False,
    chat_type=None,
    first_name=None,
    username=None,
):
    return SimpleNamespace(
        chat=SimpleNamespace(
            id=chat_id,
            type=chat_type or ("private" if chat_id > 0 else "group"),
        ),
        from_user=SimpleNamespace(
            id=user_id,
            is_bot=is_bot,
            first_name=first_name,
            username=username,
        ),
        date=date,
        text=text,
    )


class PendingUpdatesBot:
    def __init__(self, pages, send_effects=None):
        self.pages = iter(pages)
        self.send_effects = iter(send_effects or [])
        self.get_updates_calls = []
        self.sent_messages = []
        self.sent_message_kwargs = []
        self.delete_webhook_calls = []

    def get_updates(self, **kwargs):
        self.get_updates_calls.append(kwargs)
        try:
            return next(self.pages)
        except StopIteration:
            return []

    def delete_webhook(self, **kwargs):
        self.delete_webhook_calls.append(kwargs)
        return True

    def send_message(self, chat_id, text, **kwargs):
        self.sent_messages.append((chat_id, text))
        self.sent_message_kwargs.append(kwargs)
        try:
            effect = next(self.send_effects)
        except StopIteration:
            return True
        if isinstance(effect, BaseException):
            raise effect
        return True


def test_pending_updates_are_deduplicated_and_confirmed(monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(application_module.time, "time", lambda: now)
    monkeypatch.setattr(application_module.time, "sleep", lambda _delay: None)
    bot = PendingUpdatesBot([[
        SimpleNamespace(update_id=10, message=_pending_message(-100, 1, date=now - 10)),
        SimpleNamespace(update_id=11, message=_pending_message(-100, 2, date=now - 9)),
        SimpleNamespace(update_id=12, message=_pending_message(200, 3, date=now - 8)),
    ]])
    app = Application(bot, FakeGroq(), FakeService())

    app._flush_pending_updates("neurovia_test_bot")

    assert [chat_id for chat_id, _ in bot.sent_messages] == [-100, 200]
    assert bot.get_updates_calls[-1] == {
        "offset": 13,
        "limit": 100,
        "timeout": 10,
        "long_polling_timeout": 1,
    }
    assert bot.delete_webhook_calls == []


def test_pending_updates_filter_old_silent_and_foreign_bot_commands(monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(application_module.time, "time", lambda: now)
    bot = PendingUpdatesBot([[
        SimpleNamespace(update_id=1, message=_pending_message(1, 1, date=now - 12 * 3600 - 1)),
        SimpleNamespace(update_id=2, message=_pending_message(-500, 2, date=now - 1)),
        SimpleNamespace(update_id=3, message=_pending_message(3, 3, date=now - 1, text="/start@OtherBot")),
        SimpleNamespace(update_id=4, message=_pending_message(4, 4, date=now - 1, is_bot=True)),
        SimpleNamespace(update_id=5, message=_pending_message(5, 5, date=now - 1)),
    ]])
    app = Application(bot, FakeGroq(), FakeService())
    monkeypatch.setattr(application_module.config, "SILENT_CHAT_IDS", frozenset({-500}))

    app._flush_pending_updates("neurovia_test_bot")

    assert [chat_id for chat_id, _ in bot.sent_messages] == [5]


def test_pending_updates_skip_blocked_users_without_mutating_moderation(monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(application_module.time, "time", lambda: now)
    bot = PendingUpdatesBot([[
        SimpleNamespace(update_id=1, message=_pending_message(1, 10, date=now - 1)),
        SimpleNamespace(update_id=2, message=_pending_message(2, 20, date=now - 1)),
    ]])
    app = Application(
        bot,
        FakeGroq(),
        FakeService(),
        is_user_blocked=lambda user_id: user_id == 10,
    )

    app._flush_pending_updates("neurovia_test_bot")

    assert [chat_id for chat_id, _ in bot.sent_messages] == [2]


def test_pending_updates_continue_after_forbidden_notification(monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(application_module.time, "time", lambda: now)
    monkeypatch.setattr(application_module.time, "sleep", lambda _delay: None)
    forbidden = ApiTelegramException(
        "send_message",
        SimpleNamespace(status_code=403),
        {
            "error_code": 403,
            "description": "Forbidden: bot was blocked by the user",
        },
    )
    bot = PendingUpdatesBot(
        [[
            SimpleNamespace(update_id=1, message=_pending_message(1, 10, date=now - 1)),
            SimpleNamespace(update_id=2, message=_pending_message(2, 20, date=now - 1)),
        ]],
        send_effects=[forbidden, None],
    )
    app = Application(bot, FakeGroq(), FakeService())

    app._flush_pending_updates("neurovia_test_bot")

    assert [chat_id for chat_id, _ in bot.sent_messages] == [1, 2]



def test_pending_updates_drop_backlog_when_safety_page_limit_is_reached(monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(application_module.time, "time", lambda: now)
    monkeypatch.setattr(application_module.time, "sleep", lambda _delay: None)
    page = [
        SimpleNamespace(
            update_id=page_index * 100 + item_index,
            message=_pending_message(
                page_index * 100 + item_index,
                page_index * 100 + item_index,
                date=now - 1,
            ),
        )
        for page_index in range(100)
        for item_index in range(100)
    ]
    pages = [
        page[index:index + 100]
        for index in range(0, len(page), 100)
    ]
    # A non-empty final probe means the backlog exceeds the 10,000-update cap.
    pages.append([
        SimpleNamespace(
            update_id=10_000,
            message=_pending_message(10_000, 10_000, date=now - 1),
        )
    ])
    bot = PendingUpdatesBot(pages)
    app = Application(bot, FakeGroq(), FakeService())

    app._flush_pending_updates("neurovia_test_bot")

    assert len(bot.get_updates_calls) == 101
    assert bot.delete_webhook_calls == [{"drop_pending_updates": True}]
    assert len(bot.sent_messages) == 10_000



def test_pending_activity_report_counts_unique_people_messages_and_callbacks(monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(application_module.time, "time", lambda: now)
    monkeypatch.setattr(application_module.time, "sleep", lambda _delay: None)
    monkeypatch.setattr(application_module.config, "ADMIN_CHAT_ID", -999)
    monkeypatch.setattr(application_module.config, "SILENT_CHAT_IDS", frozenset({-999}))
    monkeypatch.setattr(application_module.config, "ADMIN_IDS", frozenset({30}))

    registered_user = SimpleNamespace(
        id=20,
        first_name="Registered",
        username="registered",
    )
    updates = [
        SimpleNamespace(
            update_id=1,
            message=_pending_message(
                10, 10, date=now - 10, first_name="New", username="new_person"
            ),
        ),
        SimpleNamespace(
            update_id=2,
            message=_pending_message(
                10, 10, date=now - 9, text="/help@neurovia_test_bot",
                first_name="New", username="new_person",
            ),
        ),
        SimpleNamespace(
            update_id=3,
            message=_pending_message(
                -100, 20, date=now - 8, first_name="Registered",
                username="registered",
            ),
        ),
        SimpleNamespace(
            update_id=4,
            message=_pending_message(
                30, 30, date=now - 6, first_name="Admin", username="admin_user"
            ),
        ),
        SimpleNamespace(
            update_id=5,
            callback_query=SimpleNamespace(
                id="callback-1",
                from_user=registered_user,
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=-100, type="group"),
                    date=now - 7,
                ),
                data="menu:help",
            ),
        ),
    ]

    class UserRepositoryStub:
        def get_all(self):
            return {"20": {"user_id": "20"}}

    bot = PendingUpdatesBot([updates])
    app = Application(
        bot,
        FakeGroq(),
        FakeService(),
        user_repository=UserRepositoryStub(),
    )

    app._flush_pending_updates("neurovia_test_bot")

    report = next(
        text for chat_id, text in bot.sent_messages if chat_id == -999
    )
    assert "Уникальных людей: 2" in report
    assert "Новых (не зарегистрированы): 1" in report
    assert "Зарегистрированных: 1" in report
    assert "Всего взаимодействий: 4" in report
    assert "Сообщений и команд: 3" in report
    assert "Нажатий inline-кнопок: 1" in report
    assert "Обращений администраторов: 1" in report
    assert "New (@new_person)" in report
    assert "Admin (@admin_user)" not in report
    assert "Registered (@registered)" in report
    assert "личный чат" in report
    assert "группа" in report
    assert "Новые пользователи:" in report
    assert "Зарегистрированные пользователи:" in report


def test_admin_only_pending_activity_is_reported_without_user_classification(monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(application_module.time, "time", lambda: now)
    monkeypatch.setattr(application_module.config, "ADMIN_CHAT_ID", -999)
    monkeypatch.setattr(application_module.config, "SILENT_CHAT_IDS", frozenset({-999}))
    monkeypatch.setattr(application_module.config, "ADMIN_IDS", frozenset({30}))
    bot = PendingUpdatesBot([[
        SimpleNamespace(
            update_id=1,
            message=_pending_message(
                30, 30, date=now - 1, first_name="Admin", username="admin_user"
            ),
        )
    ]])
    app = Application(bot, FakeGroq(), FakeService())

    app._flush_pending_updates("neurovia_test_bot")

    report = next(text for chat_id, text in bot.sent_messages if chat_id == -999)
    assert "За время простоя обращений от пользователей не было." in report
    assert "Обращений администраторов: 1" in report
    assert "Новых (не зарегистрированы)" not in report
    assert "Admin (@admin_user)" not in report


def test_pending_activity_report_limits_user_details_to_one_hundred(monkeypatch):
    monkeypatch.setattr(application_module.config, "ADMIN_CHAT_ID", -999)
    monkeypatch.setattr(application_module.config, "SILENT_CHAT_IDS", frozenset({-999}))
    users = {
        str(user_id): {
            "user_id": str(user_id),
            "sender": SimpleNamespace(
                first_name=f"User{user_id}",
                last_name=None,
                username=None,
            ),
            "chat_types": {"private"},
        }
        for user_id in range(1, 106)
    }
    bot = PendingUpdatesBot([])
    app = Application(bot, FakeGroq(), FakeService())

    app._send_pending_activity_report(
        {
            "users": users,
            "total": 125,
            "messages": 120,
            "callbacks": 5,
        },
        queue_drained=True,
    )

    report = "\n".join(
        text for chat_id, text in bot.sent_messages if chat_id == -999
    )
    assert "Уникальных людей: 105" in report
    assert "Всего взаимодействий: 125" in report
    assert "Остальные 5 пользователей не перечислены (лимит: 100)." in report
    assert sum(
        "— личный чат" in line
        for line in report.splitlines()
    ) == 100


def test_pending_activity_report_excludes_channels_bots_and_anonymous_senders(monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(application_module.time, "time", lambda: now)
    monkeypatch.setattr(application_module.config, "ADMIN_CHAT_ID", -999)
    monkeypatch.setattr(application_module.config, "SILENT_CHAT_IDS", frozenset({-999}))
    channel_message = _pending_message(
        -100, 1, date=now - 1, chat_type="channel"
    )
    anonymous_message = SimpleNamespace(
        chat=SimpleNamespace(id=-200, type="supergroup"),
        sender_chat=SimpleNamespace(id=-200),
        date=now - 1,
    )
    bot_message = _pending_message(
        2, 2, date=now - 1, is_bot=True
    )
    updates = [
        SimpleNamespace(update_id=1, message=channel_message),
        SimpleNamespace(update_id=2, message=anonymous_message),
        SimpleNamespace(update_id=3, message=bot_message),
    ]
    bot = PendingUpdatesBot([updates])
    app = Application(bot, FakeGroq(), FakeService())

    app._flush_pending_updates("neurovia_test_bot")

    assert not any(chat_id == -999 for chat_id, _ in bot.sent_messages)


def test_pending_activity_report_failure_does_not_interrupt_startup_flush(monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(application_module.time, "time", lambda: now)
    monkeypatch.setattr(application_module.config, "ADMIN_CHAT_ID", -999)
    monkeypatch.setattr(application_module.config, "SILENT_CHAT_IDS", frozenset({-999}))

    class FailingAdminBot(PendingUpdatesBot):
        def send_message(self, chat_id, text):
            if chat_id == -999:
                raise RuntimeError("admin group unavailable")
            return super().send_message(chat_id, text)

    bot = FailingAdminBot([[
        SimpleNamespace(
            update_id=1,
            message=_pending_message(10, 10, date=now - 1),
        )
    ]])
    app = Application(bot, FakeGroq(), FakeService())

    app._flush_pending_updates("neurovia_test_bot")

    assert bot.get_updates_calls[-1]["offset"] == 2


def test_zero_activity_report_is_persisted_for_delivery(monkeypatch):
    monkeypatch.setattr(application_module.config, "ADMIN_CHAT_ID", -999)
    report_service = Mock()
    app = Application(
        PendingUpdatesBot([]),
        FakeGroq(),
        FakeService(),
        pending_activity_report_service=report_service,
    )

    app._send_pending_activity_report(
        {"users": {}, "total": 0, "messages": 0, "callbacks": 0},
        queue_drained=True,
    )

    report_service.enqueue.assert_called_once()
    report_id, chunks = report_service.enqueue.call_args.args
    assert report_id
    assert any("За время простоя обращений от пользователей не было." in chunk for chunk in chunks)



def test_report_workers_are_stopped_when_later_worker_startup_fails(monkeypatch):
    monkeypatch.setattr(application_module, "configure_bot_commands", lambda bot: None)

    class ReportWorker:
        def __init__(self, *, fail_start=False):
            self.fail_start = fail_start
            self.start_calls = 0
            self.stop_calls = 0

        def start(self):
            self.start_calls += 1
            if self.fail_start:
                raise RuntimeError("report worker startup failed")

        def stop(self):
            self.stop_calls += 1
            return True

    daily = ReportWorker()
    pending = ReportWorker(fail_start=True)
    bot = FakeBot([KeyboardInterrupt()])
    music = FakeService()
    groq = FakeGroq()
    app = Application(
        bot,
        groq,
        music,
        daily_report_service=daily,
        pending_activity_report_service=pending,
    )
    app._lifecycle_client.start = lambda **_kwargs: True
    app._lifecycle_client.stop = lambda: True

    with pytest.raises(RuntimeError, match="report worker startup failed"):
        app.start()

    assert daily.start_calls == 1
    assert pending.start_calls == 1
    assert daily.stop_calls == 1
    assert pending.stop_calls == 1
    assert music.shutdown_calls == 1
    assert groq.close_calls == 1


def test_report_worker_shutdown_failure_keeps_dependent_resources_open(monkeypatch):
    monkeypatch.setattr(application_module, "configure_bot_commands", lambda bot: None)

    class ReportWorker:
        def start(self):
            return None

        def stop(self):
            return False

    bot = FakeBot([KeyboardInterrupt()])
    music = FakeService()
    groq = FakeGroq()
    ai = FakeService()
    maintenance_calls = []
    app = Application(
        bot,
        groq,
        music,
        ai_service=ai,
        daily_report_service=ReportWorker(),
        sqlite_maintenance=lambda: maintenance_calls.append(True),
    )
    app._lifecycle_client.start = lambda **_kwargs: True
    app._lifecycle_client.stop = lambda: True

    app.start()

    assert bot.stop_calls >= 1
    assert bot.stop_bot_calls == 0
    assert music.shutdown_calls == 0
    assert ai.shutdown_calls == 0
    assert groq.close_calls == 0
    assert maintenance_calls == []


def test_pending_update_notification_restores_reply_keyboard_only_for_private_chat(monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(application_module.time, "time", lambda: now)
    monkeypatch.setattr(application_module.time, "sleep", lambda _delay: None)
    import handlers.keyboards as keyboards_module

    keyboard_calls = []
    original_keyboard_builder = keyboards_module.build_main_keyboard

    def tracking_keyboard_builder(chat_id):
        markup = original_keyboard_builder(chat_id)
        keyboard_calls.append((chat_id, markup))
        return markup

    monkeypatch.setattr(
        keyboards_module,
        "build_main_keyboard",
        tracking_keyboard_builder,
    )
    monkeypatch.setattr(application_module.config, "SILENT_CHAT_IDS", frozenset())
    bot = PendingUpdatesBot([[
        SimpleNamespace(update_id=1, message=_pending_message(111, 1, date=now - 1)),
        SimpleNamespace(update_id=2, message=_pending_message(-100111, 2, date=now - 1)),
    ]])
    app = Application(bot, FakeGroq(), FakeService())

    app._flush_pending_updates("neurovia_test_bot")

    assert [chat_id for chat_id, _ in keyboard_calls] == [111, -100111]
    assert type(keyboard_calls[0][1]).__name__ == "ReplyKeyboardMarkup"
    assert type(keyboard_calls[1][1]).__name__ == "ReplyKeyboardRemove"
    assert bot.sent_message_kwargs[0]["reply_markup"] is keyboard_calls[0][1]
    assert bot.sent_message_kwargs[1]["reply_markup"] is keyboard_calls[1][1]


def test_application_waits_for_supervised_futures_before_closing_services(application):
    app, _bot, service, _groq = application
    events = []

    class Supervisor:
        remaining = application_module.BACKGROUND_TASK_SHUTDOWN_TIMEOUT_SECONDS

        def begin_shutdown(self, timeout):
            events.append(("begin", timeout))

        def wait_for_shutdown(self):
            events.append(("wait", None))
            return True

    original_shutdown = service.shutdown

    def shutdown_service():
        events.append(("service", None))
        original_shutdown()

    service.shutdown = shutdown_service
    app.task_supervisor = Supervisor()

    app.start()

    assert events[0] == ("begin", application_module.BACKGROUND_TASK_SHUTDOWN_TIMEOUT_SECONDS)
    assert [event[0] for event in events].index("wait") < [event[0] for event in events].index("service")
    assert service.shutdown_calls == 1


def test_application_keeps_dependencies_open_when_supervised_work_does_not_stop(application):
    app, _bot, service, groq = application

    class StuckSupervisor:
        remaining = 0.0

        def begin_shutdown(self, _timeout):
            pass

        def wait_for_shutdown(self):
            return False

    app.task_supervisor = StuckSupervisor()
    app.start()

    assert service.shutdown_calls == 0
    assert groq.close_calls == 0
