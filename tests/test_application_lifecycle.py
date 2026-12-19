from unittest.mock import Mock, patch

from core.application import Application


class FakeBot:
    def __init__(self):
        self.stopped = False

    def get_me(self):
        return Mock(id=123456789, username="test_bot", first_name="Neurovia")

    def get_updates(self, **_kwargs):
        return []

    def infinity_polling(self, **_kwargs):
        raise KeyboardInterrupt

    def stop_polling(self):
        self.stopped = True


def test_application_cancels_music_before_shutting_down_services():
    events = []
    bot = FakeBot()
    music_service = Mock()
    cancel_music = Mock(side_effect=lambda **_kwargs: events.append("cancel_music"))
    music_service.shutdown.side_effect = lambda: events.append("music_shutdown")

    application = Application(
        bot=bot,
        groq_client=Mock(),
        music_service=music_service,
        cancel_music_search=cancel_music,
    )
    application._lifecycle_client.start = lambda **_kwargs: True
    application._lifecycle_client.stop = lambda: True

    with patch("core.application.configure_bot_commands"):
        application.start()

    assert bot.stopped
    cancel_music.assert_called_once()
    shutdown_kwargs = cancel_music.call_args.kwargs
    assert shutdown_kwargs["shutdown"] is True
    # The queue receives the remaining shared budget, not a fresh fixed timeout.
    assert 0.0 < shutdown_kwargs["wait_timeout"] <= 210.0
    assert events == ["cancel_music", "music_shutdown"]


def test_application_stops_ai_compaction_before_closing_groq_client():
    events = []
    bot = FakeBot()
    music_service = Mock()
    music_service.shutdown.side_effect = lambda: events.append("music_shutdown")
    ai_service = Mock()
    ai_service.shutdown.side_effect = lambda: events.append("ai_shutdown")
    groq_client = Mock()
    groq_client.close.side_effect = lambda: events.append("groq_close")

    application = Application(
        bot=bot,
        groq_client=groq_client,
        music_service=music_service,
        ai_service=ai_service,
    )
    application._lifecycle_client.start = lambda **_kwargs: True
    application._lifecycle_client.stop = lambda: True

    with patch("core.application.configure_bot_commands"):
        application.start()

    assert events == ["ai_shutdown", "music_shutdown", "groq_close"]
    ai_service.shutdown.assert_called_once_with()


def test_application_keeps_dependent_services_open_if_music_cancellation_fails():
    bot = FakeBot()
    music_service = Mock()
    groq_client = Mock()
    application = Application(
        bot=bot,
        groq_client=groq_client,
        music_service=music_service,
        cancel_music_search=Mock(side_effect=RuntimeError("cancel failed")),
    )
    application._lifecycle_client.start = lambda **_kwargs: True
    application._lifecycle_client.stop = lambda: True

    with patch("core.application.configure_bot_commands"):
        application.start()

    assert bot.stopped
    music_service.shutdown.assert_not_called()
    groq_client.close.assert_not_called()


def test_application_runs_sqlite_maintenance_after_all_dependencies_close():
    events = []
    bot = FakeBot()
    ai_service = Mock()
    ai_service.shutdown.side_effect = lambda: events.append("ai_shutdown")
    music_service = Mock()
    music_service.shutdown.side_effect = lambda: events.append("music_shutdown")
    groq_client = Mock()
    groq_client.close.side_effect = lambda: events.append("groq_close")

    def maintain_sqlite():
        events.append("sqlite_maintenance")
        return True

    application = Application(
        bot=bot,
        groq_client=groq_client,
        music_service=music_service,
        ai_service=ai_service,
        sqlite_maintenance=maintain_sqlite,
    )
    application._lifecycle_client.start = lambda **_kwargs: True
    application._lifecycle_client.stop = lambda: True

    with patch("core.application.configure_bot_commands"):
        application.start()

    assert events == [
        "ai_shutdown",
        "music_shutdown",
        "groq_close",
        "sqlite_maintenance",
    ]


def test_application_does_not_close_dependencies_if_ai_shutdown_fails():
    bot = FakeBot()
    ai_service = Mock()
    ai_service.shutdown.return_value = False
    music_service = Mock()
    groq_client = Mock()
    maintenance = Mock(return_value=True)

    application = Application(
        bot=bot,
        groq_client=groq_client,
        music_service=music_service,
        ai_service=ai_service,
        sqlite_maintenance=maintenance,
    )
    application._lifecycle_client.start = lambda **_kwargs: True
    application._lifecycle_client.stop = lambda: True

    with patch("core.application.configure_bot_commands"):
        application.start()

    ai_service.shutdown.assert_called_once_with()
    music_service.shutdown.assert_not_called()
    groq_client.close.assert_not_called()
    maintenance.assert_not_called()


def test_lifecycle_shutdown_records_its_initiator():
    bot = FakeBot()
    application = Application(
        bot=bot,
        groq_client=Mock(),
        music_service=Mock(),
    )

    application.request_shutdown("Control Manager")

    assert application._shutdown_event.is_set()
    assert application._shutdown_reason == "Control Manager"
    assert bot.stopped


def test_application_keeps_groq_open_if_music_service_shutdown_fails():
    bot = FakeBot()
    ai_service = Mock()
    music_service = Mock()
    music_service.shutdown.return_value = False
    groq_client = Mock()
    maintenance = Mock(return_value=True)

    application = Application(
        bot=bot,
        groq_client=groq_client,
        music_service=music_service,
        ai_service=ai_service,
        sqlite_maintenance=maintenance,
    )
    application._lifecycle_client.start = lambda **_kwargs: True
    application._lifecycle_client.stop = lambda: True

    with patch("core.application.configure_bot_commands"):
        application.start()

    ai_service.shutdown.assert_called_once_with()
    music_service.shutdown.assert_called_once_with()
    groq_client.close.assert_not_called()
    maintenance.assert_not_called()


def test_application_logs_polling_error_without_traceback(caplog):
    bot = FakeBot()
    application = Application(
        bot=bot,
        groq_client=Mock(),
        music_service=Mock(),
    )
    application._lifecycle_client.start = lambda **_kwargs: True
    application._lifecycle_client.stop = lambda: True
    application._shutdown_event.wait = Mock(
        side_effect=lambda *_args, **_kwargs: application._shutdown_event.set()
    )

    with (
        patch(
            "core.application.initialize_bot_identity",
            side_effect=RuntimeError("401 Unauthorized"),
        ),
        caplog.at_level("ERROR", logger="core.application"),
    ):
        application.start()

    assert "Ошибка Telegram polling: 401 Unauthorized" in caplog.text
    assert "Traceback" not in caplog.text
    assert "File \"" not in caplog.text



def test_application_stops_periodic_maintenance_before_music_service():
    events = []
    bot = FakeBot()
    music_service = Mock()
    music_service.shutdown.side_effect = lambda: events.append("music_shutdown")
    maintenance_worker = Mock()
    maintenance_worker.start.side_effect = lambda: events.append("maintenance_start")
    maintenance_worker.stop.side_effect = lambda: events.append("maintenance_stop")

    application = Application(
        bot=bot,
        groq_client=Mock(),
        music_service=music_service,
        maintenance_worker=maintenance_worker,
    )
    application._lifecycle_client.start = lambda **_kwargs: True
    application._lifecycle_client.stop = lambda: True

    with patch("core.application.configure_bot_commands"):
        application.start()

    assert events == [
        "maintenance_start",
        "maintenance_stop",
        "music_shutdown",
    ]


def test_application_keeps_music_cache_open_if_maintenance_worker_does_not_stop():
    bot = FakeBot()
    music_service = Mock()
    maintenance_worker = Mock()
    maintenance_worker.stop.return_value = False

    application = Application(
        bot=bot,
        groq_client=Mock(),
        music_service=music_service,
        maintenance_worker=maintenance_worker,
    )
    application._lifecycle_client.start = lambda **_kwargs: True
    application._lifecycle_client.stop = lambda: True

    with patch("core.application.configure_bot_commands"):
        application.start()

    maintenance_worker.stop.assert_called_once_with()
    music_service.shutdown.assert_not_called()
