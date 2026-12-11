import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

import core.application as application_module
from core.application import (
    Application,
    _TelegramPollingConnectionMonitor,
    _TelegramPollingNetworkError,
)


class FakeBot:
    def __init__(self, polling_effects):
        self.polling_effects = iter(polling_effects)
        self.stop_calls = 0
        self.stop_bot_calls = 0
        self.polling_calls = 0
        self.polling_kwargs = []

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
    assert bot.polling_kwargs[0]["skip_pending"] is True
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


def test_polling_monitor_detects_network_error_wrapped_by_telegram_api_exception(caplog):
    network_error = requests.exceptions.ConnectionError("DNS resolution failed")
    api_error = RuntimeError("Telegram API request failed")
    api_error.__cause__ = network_error
    bot = FakeUpdatesBot([api_error, []])
    monitor = _TelegramPollingConnectionMonitor(bot)
    monitor.install()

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
