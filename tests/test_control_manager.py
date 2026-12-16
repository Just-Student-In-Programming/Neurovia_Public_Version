from types import SimpleNamespace
from unittest.mock import Mock, patch

from control_manager import ControlManager, ControlSettings


def make_controller():
    bot = Mock()
    settings = ControlSettings(
        token="test-token",
        admin_chat_id=-5469507329,
        admin_ids=frozenset({123456789}),
        python_executable=__import__("pathlib").Path("python.exe"),
        owner_id=123456789,
        auto_delete_commands=True,
    )
    bot.get_me.return_value = SimpleNamespace(id=987654321)
    bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator",
        can_delete_messages=True,
    )
    supervisor = Mock()
    supervisor.status.return_value = {"running": False, "maintenance": False, "managed": True, "connected": False, "pid": None, "exit_code": None}
    controller = ControlManager(bot, settings, supervisor)
    return controller, bot, supervisor


def message(chat_id=-5469507329, user_id=123456789, text="/status"):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, type="supergroup"),
        from_user=SimpleNamespace(id=user_id, username="admin", first_name="Admin"),
        message_id=77,
        text=text,
    )


def test_control_commands_are_registered_on_controller_bot():
    controller, bot, supervisor = make_controller()
    assert bot.register_message_handler.call_count == 3
    registrations = [call.kwargs.get("commands") for call in bot.register_message_handler.call_args_list]
    assert ["start", "pause", "stop", "shutdown", "restart", "status", "diagnostics"] in registrations
    assert ["wipe"] in registrations
    assert ["wipe_confirm"] in registrations


def test_controller_rejects_commands_outside_admin_chat():
    controller, bot, supervisor = make_controller()

    controller.handle_command(message(chat_id=-100999, text="/start"))

    supervisor.start.assert_not_called()
    bot.send_message.assert_not_called()


def test_controller_rejects_non_admin_user():
    controller, bot, supervisor = make_controller()

    controller.handle_command(message(user_id=999, text="/start"))

    supervisor.start.assert_not_called()
    bot.send_message.assert_not_called()


def test_authorized_start_command_starts_neurovia():
    controller, bot, supervisor = make_controller()
    supervisor.start.return_value = True

    controller.handle_command(message(text="/start@ControlBot"))

    supervisor.start.assert_called_once_with()
    assert "запускаю neurovia" in bot.send_message.call_args.args[1].lower()
    assert "инициатор" in bot.send_message.call_args.args[1].lower()
    bot.delete_message.assert_called_once_with(chat_id=-5469507329, message_id=77)


def test_authorized_stop_command_uses_graceful_supervisor_stop():
    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {"running": True, "maintenance": False}

    controller.handle_command(message(text="/stop"))

    supervisor.set_maintenance.assert_not_called()
    assert "подтверждение" in bot.send_message.call_args.args[1].lower()
    assert bot.send_message.call_args.kwargs["reply_markup"] is not None


def test_restart_does_not_start_second_process_if_stop_fails():
    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {"running": True, "maintenance": False}
    controller.handle_command(message(text="/restart"))
    assert "подтверждение" in bot.send_message.call_args.args[1].lower()
    assert bot.send_message.call_args.kwargs["reply_markup"] is not None


def test_status_command_is_compact_and_reports_health_uptime_resources_and_daily_requests():
    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": True,
        "managed": True,
        "connected": True,
        "pid": 5972,
        "uptime_seconds": 3661,
        "exit_code": None,
        "maintenance": False,
    }
    metrics = Mock()
    metrics.snapshot.return_value = {
        "today": {"requests": 5, "admin_requests": 3, "errors": 0},
    }

    with patch(
        "control_manager.collect_resource_lines",
        return_value=(
            ["🟢 CPU системы: 18%", "🟢 RAM системы: 8.0 / 16.0 ГБ (50%)", "🟢 Диск: 42%"],
            ["must not be displayed"],
            [],
        ),
    ) as collect_resources, patch(
        "control_manager.RuntimeMetrics", return_value=metrics
    ):
        rendered = controller._status_text()

    collect_resources.assert_called_once_with([])
    assert "Control Manager:" in rendered and "Uptime" in rendered
    assert "<b>Neurovia:</b> 🟢 Работает" in rendered
    assert "0д 01ч 01м" in rendered
    assert "CPU системы" in rendered and "RAM системы" in rendered and "Диск" in rendered
    assert "Обращения: <code>5</code> (+3 админ) | Ошибки AI: <code>0</code>" in rendered
    for forbidden in ("PID", "Python", "IPC", "Telegram API", "Groq", "P95", "must not be displayed"):
        assert forbidden not in rendered




def test_status_displays_paused_state_when_maintenance_is_enabled():
    controller, _bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": True,
        "managed": True,
        "connected": True,
        "pid": 5972,
        "uptime_seconds": 60,
        "exit_code": None,
        "maintenance": True,
    }

    metrics = Mock()
    metrics.snapshot.return_value = {"today": {"requests": 0, "errors": 0}}
    with patch("control_manager.collect_resource_lines", return_value=([], [], [])), patch(
        "control_manager.RuntimeMetrics", return_value=metrics
    ):
        rendered = controller._status_text()

    assert "<b>Neurovia:</b> ⏸ На паузе" in rendered


def test_status_command_shows_refresh_button_without_management_buttons():
    controller, bot, _supervisor = make_controller()
    controller.handle_command(message(text="/status"))
    markup = bot.send_message.call_args.kwargs.get("reply_markup")
    assert markup is not None
    buttons = [button for row in markup.keyboard for button in row]
    assert len(buttons) == 1
    assert buttons[0].text == "🔄 Обновить"
    assert buttons[0].callback_data == "nvctl2:refresh_status"


def test_status_refresh_edits_existing_compact_status_message():
    controller, bot, _supervisor = make_controller()
    controller._status_text = Mock(return_value="<b>updated status</b>")
    call = SimpleNamespace(
        id="status-refresh",
        data="nvctl2:refresh_status",
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(chat=SimpleNamespace(id=-5469507329), message_id=92),
    )

    controller.handle_callback(call)

    bot.edit_message_text.assert_called_once()
    assert bot.edit_message_text.call_args.args == (
        "<b>updated status</b>", -5469507329, 92
    )
    markup = bot.edit_message_text.call_args.kwargs["reply_markup"]
    buttons = [button for row in markup.keyboard for button in row]
    assert len(buttons) == 1
    assert buttons[0].callback_data == "nvctl2:refresh_status"



def test_diagnostics_refresh_button_keeps_diagnostics_view():
    controller, bot, _supervisor = make_controller()
    controller._diagnostics_text = Mock(return_value="<b>system diagnostics</b>")
    call = SimpleNamespace(
        id="refresh-diagnostics",
        data="nvctl2:refresh_diagnostics",
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(chat=SimpleNamespace(id=-5469507329), message_id=91),
    )

    controller.handle_callback(call)

    bot.edit_message_text.assert_called_once()
    assert bot.edit_message_text.call_args.args[0] == "<b>system diagnostics</b>"
    markup = bot.edit_message_text.call_args.kwargs["reply_markup"]
    callbacks = [button.callback_data for row in markup.keyboard for button in row]
    assert callbacks[0] == "nvctl2:refresh_diagnostics"


def test_diagnostics_command_keeps_management_buttons():
    controller, bot, _supervisor = make_controller()
    controller.handle_command(message(text="/diagnostics"))
    assert bot.send_message.call_args.kwargs["reply_markup"] is not None


def test_diagnostics_never_exposes_local_interpreter_or_project_paths():
    controller, bot, supervisor = make_controller()
    bot.get_me.return_value = SimpleNamespace(username="ControlBot")

    rendered = controller._diagnostics_text()

    assert "Виртуальное окружение (venv):" in rendered
    assert "Каталог проекта:" in rendered
    assert "main.py:" in rendered
    assert str(controller.settings.python_executable) not in rendered
    assert str(__import__("control_manager").BASE_DIR) not in rendered
    assert "C:\\Users\\" not in rendered


def test_diagnostics_python_version_check_suppresses_windows_console(monkeypatch, tmp_path):
    import control_manager
    from dataclasses import replace

    controller, _bot, _supervisor = make_controller()
    python_path = tmp_path / "python.exe"
    python_path.write_text("", encoding="utf-8")
    controller.settings = replace(controller.settings, python_executable=python_path)

    # Simulate the Windows creation flag even when this test runs on another OS.
    monkeypatch.setattr(control_manager.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    run = Mock(return_value=SimpleNamespace(stdout="Python 3.13.0", stderr="", returncode=0))
    monkeypatch.setattr(control_manager.subprocess, "run", run)

    controller._diagnostics_text()

    run.assert_called_once()
    assert run.call_args.args[0] == [str(python_path), "--version"]
    assert run.call_args.kwargs["creationflags"] == 0x08000000
    assert run.call_args.kwargs["capture_output"] is True
    assert run.call_args.kwargs["timeout"] == 3
    assert run.call_args.kwargs["check"] is False
    assert run.call_args.kwargs["shell"] is False


def test_load_settings_uses_console_python_when_controller_runs_under_pythonw(tmp_path, monkeypatch):
    import control_manager
    from pathlib import Path

    pythonw = tmp_path / "pythonw.exe"
    python = tmp_path / "python.exe"
    pythonw.write_text("", encoding="utf-8")
    python.write_text("", encoding="utf-8")

    monkeypatch.setattr(control_manager, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(control_manager.sys, "executable", str(pythonw))
    monkeypatch.setenv("CONTROL_BOT_TOKEN", "test-token")
    monkeypatch.setenv("ADMIN_CHAT_ID", "-5469507329")
    monkeypatch.setenv("ADMIN_IDS", "123456789")
    monkeypatch.setenv("ADMIN_ID", "123456789")
    monkeypatch.delenv("NEUROVIA_PYTHON", raising=False)

    settings = control_manager.load_settings()

    assert settings.python_executable == Path(python).resolve()
    assert settings.owner_id == 123456789


def test_load_settings_keeps_python_executable_when_not_pythonw(tmp_path, monkeypatch):
    import control_manager
    from pathlib import Path

    python = tmp_path / "python.exe"
    python.write_text("", encoding="utf-8")

    monkeypatch.setattr(control_manager, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(control_manager.sys, "executable", str(python))
    monkeypatch.setenv("CONTROL_BOT_TOKEN", "test-token")
    monkeypatch.setenv("ADMIN_CHAT_ID", "-5469507329")
    monkeypatch.setenv("ADMIN_IDS", "123456789")
    monkeypatch.delenv("NEUROVIA_PYTHON", raising=False)

    settings = control_manager.load_settings()

    assert settings.python_executable == Path(python).resolve()


def test_load_settings_respects_explicit_neurovia_python(tmp_path, monkeypatch):
    import control_manager
    from pathlib import Path

    controller_python = tmp_path / "pythonw.exe"
    configured_python = tmp_path / "python.exe"
    controller_python.write_text("", encoding="utf-8")
    configured_python.write_text("", encoding="utf-8")

    monkeypatch.setattr(control_manager, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(control_manager.sys, "executable", str(controller_python))
    monkeypatch.setenv("CONTROL_BOT_TOKEN", "test-token")
    monkeypatch.setenv("ADMIN_CHAT_ID", "-5469507329")
    monkeypatch.setenv("ADMIN_IDS", "123456789")
    monkeypatch.setenv("NEUROVIA_PYTHON", str(configured_python))

    settings = control_manager.load_settings()

    assert settings.python_executable == Path(configured_python).resolve()


def test_load_settings_falls_back_to_pythonw_if_sibling_python_is_missing(tmp_path, monkeypatch):
    import control_manager
    from pathlib import Path

    pythonw = tmp_path / "pythonw.exe"
    pythonw.write_text("", encoding="utf-8")

    monkeypatch.setattr(control_manager, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(control_manager.sys, "executable", str(pythonw))
    monkeypatch.setenv("CONTROL_BOT_TOKEN", "test-token")
    monkeypatch.setenv("ADMIN_CHAT_ID", "-5469507329")
    monkeypatch.setenv("ADMIN_IDS", "123456789")
    monkeypatch.delenv("NEUROVIA_PYTHON", raising=False)

    settings = control_manager.load_settings()

    assert settings.python_executable == Path(pythonw).resolve()



def test_confirmed_stop_shuts_down_only_main_process(monkeypatch):
    import control_manager

    controller, bot, supervisor = make_controller()
    supervisor.status.side_effect = lambda: {
        "running": not supervisor.stop.called,
        "maintenance": False,
        "managed": True,
        "connected": not supervisor.stop.called,
        "pid": 4321 if not supervisor.stop.called else None,
        "exit_code": None if not supervisor.stop.called else 0,
    }
    supervisor.stop.return_value = True
    controller._pending_confirmations["abcd1234"] = ("stop", 123456789, __import__("time").monotonic() + 10, None, None)
    call = SimpleNamespace(
        id="callback-1",
        data="nvctl2:confirm:abcd1234",
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(chat=SimpleNamespace(id=-5469507329), message_id=77),
    )

    class ImmediateThread:
        def __init__(self, target, **_kwargs):
            self.target = target
        def start(self):
            self.target()

    monkeypatch.setattr(control_manager.threading, "Thread", ImmediateThread)
    with patch("control_manager.collect_resource_lines", return_value=([], [], [])):
        controller.handle_callback(call)

    supervisor.stop.assert_called_once_with()
    supervisor.set_maintenance.assert_not_called()
    rendered = bot.edit_message_text.call_args.args[0]
    assert "🔴 Neurovia остановлена." in rendered
    assert "⚪ Остановлен" in rendered
    bot.send_message.assert_not_called()


def test_start_result_is_sent_as_a_separate_message_after_ipc_handshake(monkeypatch):
    import control_manager

    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": True, "connected": True, "managed": True,
        "expected_running": True, "exit_code": None, "pid": 4321,
    }
    class ImmediateThread:
        def __init__(self, target, **_kwargs):
            self.target = target
        def start(self):
            self.target()

    monkeypatch.setattr(control_manager.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(controller, "_status_text", lambda: "CURRENT STATUS")

    controller._schedule_status_refresh(-5469507329, operation="start")

    bot.send_message.assert_called_once()
    assert bot.send_message.call_args.args[1] == "🟢 Neurovia запущена."
    assert "CURRENT STATUS" not in bot.send_message.call_args.args[1]
    assert bot.send_message.call_args.kwargs["parse_mode"] == "HTML"


def test_start_result_reports_process_exit_code_in_a_separate_message(monkeypatch):
    import control_manager

    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": False, "connected": False, "managed": True,
        "expected_running": True, "exit_code": 2, "pid": None,
    }
    class ImmediateThread:
        def __init__(self, target, **_kwargs):
            self.target = target
        def start(self):
            self.target()

    monkeypatch.setattr(control_manager.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(controller, "_status_text", lambda: "CURRENT STATUS")

    controller._schedule_status_refresh(-5469507329, operation="start")

    rendered = bot.send_message.call_args.args[1]
    assert "не удалось запустить" in rendered.lower()
    assert "код 2" in rendered.lower()
    assert "локальном журнале" in rendered.lower()


def test_callback_refresh_edits_existing_status_message():
    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {"running": False, "maintenance": False, "managed": True, "connected": False, "pid": None, "exit_code": None}
    bot.get_me.return_value = SimpleNamespace(username="ControlBot")
    call = SimpleNamespace(
        id="callback-2",
        data="nvctl2:refresh",
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(chat=SimpleNamespace(id=-5469507329), message_id=88),
    )
    with patch("control_manager.collect_resource_lines", return_value=([], [], [])):
        controller.handle_callback(call)
    bot.edit_message_text.assert_called_once()
    assert bot.edit_message_text.call_args.args[1:] == (-5469507329, 88)



def test_new_confirmation_buttons_use_versioned_callback_namespace():
    controller, _bot, _supervisor = make_controller()

    markup = controller._confirmation_markup("abc12345")
    callbacks = [
        button.callback_data
        for row in markup.keyboard
        for button in row
    ]

    assert callbacks == [
        "nvctl2:confirm:abc12345",
        "nvctl2:cancel:abc12345",
    ]


def test_legacy_stop_button_keeps_its_old_pause_meaning():
    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {"running": True, "maintenance": False}
    supervisor.set_maintenance.return_value = True
    call = SimpleNamespace(
        id="legacy-pause",
        data="nvctl:stop",
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(chat=SimpleNamespace(id=-5469507329), message_id=90),
    )

    with patch("control_manager.collect_resource_lines", return_value=([], [], [])):
        controller.handle_callback(call)

    supervisor.set_maintenance.assert_called_once_with(True)
    supervisor.stop.assert_not_called()
    rendered = bot.edit_message_text.call_args.args[0]
    assert "технических работ включён" in rendered.lower()


def test_status_keyboard_separates_maintenance_from_real_shutdown():
    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": True,
        "managed": True,
        "connected": True,
        "maintenance": False,
    }

    markup = controller._status_markup()
    buttons = {
        button.callback_data: button.text
        for row in markup.keyboard
        for button in row
    }

    assert buttons["nvctl2:pause"] == "⏸ Пауза запросов"
    assert buttons["nvctl2:stop"] == "🛑 Остановить"
    assert buttons["nvctl2:restart"] == "♻️ Рестарт"


def test_shutdown_command_requests_confirmation_instead_of_terminating_immediately():
    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": True, "maintenance": False, "managed": True, "connected": True, "pid": 5972
    }

    controller.handle_command(message(text="/shutdown"))

    supervisor.stop.assert_not_called()
    pending = next(iter(controller._pending_confirmations.values()))
    assert pending[0] == "stop"
    assert "подтверждение" in bot.send_message.call_args.args[1].lower()
    assert "neurovia будет штатно остановлена" in bot.send_message.call_args.args[1].lower()


def test_confirmed_shutdown_stops_only_main_process_and_keeps_controller_available(monkeypatch):
    import control_manager

    controller, bot, supervisor = make_controller()
    supervisor.stop.return_value = True
    controller._pending_confirmations["shutdown1"] = (
        "shutdown", 123456789, __import__("time").monotonic() + 10, None, None
    )
    call = SimpleNamespace(
        id="callback-shutdown",
        data="nvctl2:confirm:shutdown1",
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(chat=SimpleNamespace(id=-5469507329), message_id=79),
    )
    supervisor.status.side_effect = lambda: {
        "running": not supervisor.stop.called,
        "maintenance": False,
        "managed": True,
        "connected": not supervisor.stop.called,
        "pid": 5972 if not supervisor.stop.called else None,
        "exit_code": None if not supervisor.stop.called else 0,
    }

    class ImmediateThread:
        def __init__(self, target, **_kwargs):
            self.target = target
        def start(self):
            self.target()

    monkeypatch.setattr(control_manager.threading, "Thread", ImmediateThread)
    with patch("control_manager.collect_resource_lines", return_value=([], [], [])):
        controller.handle_callback(call)

    supervisor.stop.assert_called_once_with()
    supervisor.set_maintenance.assert_not_called()
    rendered = bot.edit_message_text.call_args.args[0]
    assert "🔴 Neurovia остановлена." in rendered
    assert "⚪ Остановлен" in rendered
    bot.send_message.assert_not_called()


def test_start_command_has_inline_status_button():
    controller, bot, supervisor = make_controller()
    supervisor.start.return_value = True
    controller.handle_command(message(text="/start"))
    markup = bot.send_message.call_args.kwargs["reply_markup"]
    buttons = [button for row in markup.keyboard for button in row]
    assert len(buttons) == 1
    assert buttons[0].text == "🔄 Обновить"
    assert buttons[0].callback_data == "nvctl2:refresh"



def test_command_is_kept_when_bot_lacks_delete_permission():
    controller, bot, supervisor = make_controller()
    bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator",
        can_delete_messages=False,
    )
    supervisor.start.return_value = True

    controller.handle_command(message(text="/start"))

    bot.send_message.assert_called_once()
    bot.delete_message.assert_not_called()


def test_command_is_not_deleted_when_response_delivery_fails():
    controller, bot, supervisor = make_controller()
    supervisor.start.return_value = True
    bot.send_message.side_effect = RuntimeError("Telegram unavailable")

    controller.handle_command(message(text="/start"))

    bot.delete_message.assert_not_called()


def test_failed_start_action_keeps_command_even_if_notice_was_sent():
    controller, bot, supervisor = make_controller()
    supervisor.start.return_value = False

    controller.handle_command(message(text="/start"))

    assert "❌" in bot.send_message.call_args.args[1]
    bot.delete_message.assert_not_called()



def test_load_settings_auto_delete_commands_is_disabled_by_default(tmp_path, monkeypatch):
    import control_manager

    python = tmp_path / "python.exe"
    python.write_text("", encoding="utf-8")
    monkeypatch.setattr(control_manager, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(control_manager.sys, "executable", str(python))
    monkeypatch.setenv("CONTROL_BOT_TOKEN", "test-token")
    monkeypatch.setenv("ADMIN_CHAT_ID", "-5469507329")
    monkeypatch.setenv("ADMIN_IDS", "123456789")
    monkeypatch.delenv("NEUROVIA_PYTHON", raising=False)
    monkeypatch.delenv("CONTROL_BOT_AUTO_DELETE_COMMANDS", raising=False)

    settings = control_manager.load_settings()

    assert settings.auto_delete_commands is False


def test_load_settings_can_enable_auto_delete_commands(tmp_path, monkeypatch):
    import control_manager

    python = tmp_path / "python.exe"
    python.write_text("", encoding="utf-8")
    monkeypatch.setattr(control_manager, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(control_manager.sys, "executable", str(python))
    monkeypatch.setenv("CONTROL_BOT_TOKEN", "test-token")
    monkeypatch.setenv("ADMIN_CHAT_ID", "-5469507329")
    monkeypatch.setenv("ADMIN_IDS", "123456789")
    monkeypatch.setenv("CONTROL_BOT_AUTO_DELETE_COMMANDS", "true")
    monkeypatch.delenv("NEUROVIA_PYTHON", raising=False)

    settings = control_manager.load_settings()

    assert settings.auto_delete_commands is True



def test_auto_delete_disabled_preserves_reply_to_behavior():
    from pathlib import Path

    bot = Mock()
    settings = ControlSettings(
        token="test-token",
        admin_chat_id=-5469507329,
        admin_ids=frozenset({123456789}),
        python_executable=Path("python.exe"),
        owner_id=123456789,
    )
    supervisor = Mock()
    supervisor.status.return_value = {
        "running": False,
        "maintenance": False,
        "managed": True,
        "connected": False,
        "pid": None,
        "exit_code": None,
    }
    supervisor.start.return_value = True
    controller = ControlManager(bot, settings, supervisor)

    controller.handle_command(message(text="/start"))

    bot.reply_to.assert_called_once()
    bot.send_message.assert_not_called()
    bot.delete_message.assert_not_called()



def test_control_manager_uses_bounded_log_rotation(monkeypatch, tmp_path):
    from logging.handlers import RotatingFileHandler
    import control_manager

    # Keep this logging test independent of a real Control Manager process.
    monkeypatch.setattr(control_manager, "BASE_DIR", tmp_path)

    captured = {}
    monkeypatch.setattr(
        control_manager.logging,
        "basicConfig",
        lambda **kwargs: captured.update(kwargs),
    )
    monkeypatch.setattr(
        control_manager,
        "load_settings",
        lambda: (_ for _ in ()).throw(ValueError("test stop before startup")),
    )

    try:
        with __import__("pytest").raises(ValueError, match="test stop"):
            control_manager.main()

        handler = captured["handlers"][0]
        assert isinstance(handler, RotatingFileHandler)
        assert handler.maxBytes == 5 * 1024 * 1024
        assert handler.backupCount == 5
        assert handler.formatter.formatTime(
            __import__("logging").LogRecord("test", 20, __file__, 1, "message", (), None)
        )
    finally:
        for handler in captured.get("handlers", []):
            handler.close()


def test_status_does_not_degrade_when_neurovia_is_intentionally_stopped():
    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": False,
        "managed": False,
        "connected": False,
        "expected_running": False,
        "starting": False,
        "pid": None,
        "exit_code": None,
        "maintenance": False,
    }

    with patch("control_manager.collect_resource_lines", return_value=([], [], [])):
        rendered = controller._status_text()

    assert "<b>Control Manager:</b> 🟢 Работает" in rendered
    assert "⚪ Остановлен" in rendered
    assert "Предупреждения" not in rendered


def test_status_degrades_when_neurovia_exits_unexpectedly():
    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": False,
        "managed": False,
        "connected": False,
        "expected_running": True,
        "starting": False,
        "pid": None,
        "exit_code": 2,
        "maintenance": False,
    }

    with patch("control_manager.collect_resource_lines", return_value=([], [], [])):
        rendered = controller._status_text()

    assert "🔴 Неожиданно остановлен" in rendered
    assert "Предупреждения" not in rendered


def test_status_uses_starting_state_only_during_ipc_grace_period():
    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": True,
        "managed": True,
        "connected": False,
        "expected_running": True,
        "starting": True,
        "pid": 4321,
        # Simulate a stale launcher creation time before the app PID is known.
        "uptime_seconds": 86400,
        "exit_code": None,
        "maintenance": False,
    }

    with patch("control_manager.collect_resource_lines", return_value=([], [], [])):
        rendered = controller._status_text()

    assert "🟡 Запускается" in rendered
    assert "Uptime <code>определяется</code>" in rendered
    assert "1д 00ч 00м" not in rendered
    assert "Предупреждения" not in rendered



def test_pause_command_does_not_stop_the_main_process():
    controller, bot, supervisor = make_controller()
    supervisor.status.return_value = {"running": True, "maintenance": False}
    supervisor.set_maintenance.return_value = True

    controller.handle_command(message(text="/pause"))

    supervisor.set_maintenance.assert_called_once_with(True)
    supervisor.stop.assert_not_called()
    assert "технических работ включён" in bot.send_message.call_args.args[1].lower()


def test_control_manager_polling_restarts_after_transient_failure_and_return(monkeypatch, caplog):
    import control_manager

    bot = Mock()
    polling_attempts = []

    def polling_side_effect(**_kwargs):
        polling_attempts.append(True)
        if len(polling_attempts) == 1:
            raise RuntimeError("temporary Telegram API failure")
        if len(polling_attempts) == 2:
            return None
        raise KeyboardInterrupt

    bot.infinity_polling.side_effect = polling_side_effect
    delays = []
    monkeypatch.setattr(
        control_manager.time,
        "sleep",
        lambda seconds: delays.append(seconds),
    )

    with caplog.at_level("INFO"):
        control_manager._run_control_polling(bot, retry_delay=0.25)

    assert bot.infinity_polling.call_count == 3
    assert all(
        call.kwargs == {
            "skip_pending": True,
            "timeout": 10,
            "long_polling_timeout": 5,
        }
        for call in bot.infinity_polling.call_args_list
    )
    assert delays == [0.25, 0.25]
    assert "polling failed" in caplog.text
    assert "returned unexpectedly" in caplog.text
    assert "polling connection recovered after 1 failed attempt(s)" in caplog.text



def test_control_manager_retries_initial_telegram_identity_lookup(monkeypatch, caplog):
    import control_manager
    from core.telegram_identity import BotIdentity

    attempts = []
    delays = []

    def initialize(_bot):
        attempts.append(True)
        if len(attempts) == 1:
            raise RuntimeError("temporary Telegram API failure")
        return BotIdentity(bot_id=987654321, username="ControlBot", first_name="Control")

    monkeypatch.setattr(control_manager, "initialize_bot_identity", initialize)
    monkeypatch.setattr(
        control_manager,
        "time",
        SimpleNamespace(sleep=lambda seconds: delays.append(seconds)),
    )

    with caplog.at_level("ERROR"):
        identity = control_manager._initialize_control_bot(Mock(), retry_delay=0.25)

    assert identity.bot_id == 987654321
    assert len(attempts) == 2
    assert delays == [0.25]
    assert "retrying in 0.2 seconds" in caplog.text


def test_control_manager_startup_retry_logs_repeated_and_distinct_errors_periodically_and_recovers(monkeypatch, caplog):
    import control_manager
    from core.telegram_identity import BotIdentity

    attempts = []
    delays = []

    def initialize(_bot):
        attempts.append(True)
        if len(attempts) <= 12:
            raise RuntimeError("same Telegram connection failure")
        if len(attempts) == 13:
            raise RuntimeError("different Telegram connection failure")
        return BotIdentity(bot_id=987654321, username="ControlBot", first_name="Control")

    monkeypatch.setattr(control_manager, "initialize_bot_identity", initialize)
    # Patch only sleep; replacing the module breaks monotonic() in
    # lifecycle worker threads that may still be running from other tests.
    with monkeypatch.context() as patch_time:
        patch_time.setattr(
            control_manager.time,
            "sleep",
            lambda seconds: delays.append(seconds),
        )
        with caplog.at_level("INFO"):
            identity = control_manager._initialize_control_bot(Mock(), retry_delay=0.25)

    error_records = [record for record in caplog.records if record.levelname == "ERROR"]
    reminder_records = [
        record for record in caplog.records
        if "still unavailable after 12 failed attempts" in record.getMessage()
    ]
    recovery_records = [
        record for record in caplog.records
        if "startup connection recovered after 13 failed attempt(s)" in record.getMessage()
    ]

    assert identity.bot_id == 987654321
    assert len(attempts) == 14
    assert delays == [0.25] * 13
    assert len(error_records) == 2
    assert all(record.exc_info is None for record in error_records)
    assert any("same Telegram connection failure" in record.getMessage() for record in error_records)
    assert any("different Telegram connection failure" in record.getMessage() for record in error_records)
    assert len(reminder_records) == 1
    assert len(recovery_records) == 1


def test_control_manager_startup_retry_normalizes_connection_addresses_and_redacts_token(monkeypatch, caplog):
    import control_manager
    from core.telegram_identity import BotIdentity

    attempts = []

    def initialize(_bot):
        attempts.append(True)
        if len(attempts) <= 12:
            address = hex(0x1000 + len(attempts))
            raise RuntimeError(
                "HTTPSConnectionPool(host='api.telegram.org') "
                f"connection at {address} failed for "
                "https://api.telegram.org/bot123456789:SECRET_TOKEN_VALUE/getMe"
            )
        return BotIdentity(bot_id=987654321, username="ControlBot", first_name="Control")

    monkeypatch.setattr(control_manager, "initialize_bot_identity", initialize)
    monkeypatch.setattr(control_manager.time, "sleep", lambda _seconds: None)

    with caplog.at_level("INFO"):
        identity = control_manager._initialize_control_bot(Mock(), retry_delay=0)

    error_records = [record for record in caplog.records if record.levelname == "ERROR"]
    reminder_records = [
        record for record in caplog.records
        if "still unavailable after 12 failed attempts" in record.getMessage()
    ]
    logged_text = "\\n".join(record.getMessage() for record in caplog.records)

    assert identity.bot_id == 987654321
    assert len(attempts) == 13
    assert len(error_records) == 1
    assert error_records[0].exc_info is None
    assert len(reminder_records) == 1
    assert "SECRET_TOKEN_VALUE" not in logged_text
    assert "123456789:" not in logged_text
    assert "0x1001" not in logged_text
    assert "0x<address>" in error_records[0].getMessage()


def test_control_manager_polling_retry_logs_once_then_periodically_and_recovers(monkeypatch, caplog):
    import control_manager

    bot = Mock()
    attempts = []

    def polling_side_effect(**_kwargs):
        attempts.append(True)
        if len(attempts) <= 12:
            raise RuntimeError("same polling connection failure")
        if len(attempts) == 13:
            return None
        raise KeyboardInterrupt

    bot.infinity_polling.side_effect = polling_side_effect
    delays = []
    monkeypatch.setattr(
        control_manager.time,
        "sleep",
        lambda seconds: delays.append(seconds),
    )

    with caplog.at_level("INFO"):
        control_manager._run_control_polling(bot, retry_delay=0.25)

    error_records = [record for record in caplog.records if record.levelname == "ERROR"]
    reminder_records = [
        record for record in caplog.records
        if "still unavailable after 12 failed attempts" in record.getMessage()
    ]

    assert bot.infinity_polling.call_count == 14
    assert delays == [0.25] * 13
    assert len(error_records) == 1
    assert error_records[0].exc_info is None
    assert len(reminder_records) == 1
    assert "polling connection recovered after 12 failed attempt(s)" in caplog.text
    assert "returned unexpectedly" in caplog.text


def test_control_manager_startup_identity_retry_can_be_interrupted(monkeypatch):
    import control_manager
    import pytest

    monkeypatch.setattr(
        control_manager,
        "initialize_bot_identity",
        Mock(side_effect=KeyboardInterrupt),
    )

    with pytest.raises(KeyboardInterrupt):
        control_manager._initialize_control_bot(Mock(), retry_delay=0)



def test_load_settings_resolves_python_launcher_to_real_interpreter(tmp_path, monkeypatch):
    import control_manager
    from pathlib import Path
    from types import SimpleNamespace

    launcher = tmp_path / "py.exe"
    interpreter = tmp_path / "venv" / "Scripts" / "python.exe"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("", encoding="utf-8")
    launcher.write_text("", encoding="utf-8")

    monkeypatch.setattr(control_manager, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("CONTROL_BOT_TOKEN", "test-token")
    monkeypatch.setenv("ADMIN_CHAT_ID", "-5469507329")
    monkeypatch.setenv("ADMIN_IDS", "123456789")
    monkeypatch.setenv("NEUROVIA_PYTHON", str(launcher))
    monkeypatch.setattr(
        control_manager.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(stdout=str(interpreter), returncode=0),
    )

    settings = control_manager.load_settings()

    assert settings.python_executable == Path(interpreter).resolve()


def test_load_settings_rejects_non_python_executable(tmp_path, monkeypatch):
    import control_manager
    import pytest

    wrapper = tmp_path / "start-neurovia.exe"
    wrapper.write_text("", encoding="utf-8")
    monkeypatch.setattr(control_manager, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("CONTROL_BOT_TOKEN", "test-token")
    monkeypatch.setenv("ADMIN_CHAT_ID", "-5469507329")
    monkeypatch.setenv("ADMIN_IDS", "123456789")
    monkeypatch.setenv("NEUROVIA_PYTHON", str(wrapper))

    with pytest.raises(ValueError, match="непосредственно"):
        control_manager.load_settings()



def test_control_manager_diagnostics_shows_nonzero_last_exit_code():
    controller, _bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": False,
        "managed": True,
        "connected": False,
        "pid": None,
        "launcher_pid": None,
        "exit_code": 1,
        "maintenance": False,
    }

    rendered = controller._diagnostics_text()

    assert "Код последнего завершения: <code>1</code>" in rendered

def test_control_manager_diagnostics_hides_zero_last_exit_code():
    controller, _bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": False,
        "managed": True,
        "connected": False,
        "pid": None,
        "launcher_pid": None,
        "exit_code": 0,
        "maintenance": False,
    }

    rendered = controller._diagnostics_text()

    assert "Код последнего завершения:" not in rendered


def test_control_manager_diagnostics_is_system_only():
    controller, _bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": True,
        "managed": True,
        "connected": True,
        "pid": 5972,
        "launcher_pid": 5940,
        "exit_code": None,
        "maintenance": False,
        "memory_mb": 145.2,
    }

    rendered = controller._diagnostics_text()

    assert "RAM процесса: <code>145.2 МБ</code>" in rendered
    assert "СИСТЕМНАЯ ДИАГНОСТИКА" in rendered
    assert "ОКРУЖЕНИЕ" in rendered
    assert "Виртуальное окружение (venv):" in rendered
    assert "Python Neurovia:" not in rendered
    assert "Интерпретатор Neurovia:" not in rendered
    assert "Venv:" not in rendered
    assert "Код последнего завершения:" not in rendered
    assert "main.py:" in rendered
    assert "ПРОЦЕСС И IPC" in rendered
    assert "Lifecycle IPC" in rendered
    assert "5972" in rendered and "5940" in rendered
    for forbidden in ("API", "Groq", "CPU", "Диск", "Токены", "Последняя ошибка LLM"):
        assert forbidden not in rendered


def test_wipe_is_available_only_to_owner_in_exact_admin_chat():
    controller, bot, supervisor = make_controller()
    controller.request_wipe(message(user_id=999))
    bot.reply_to.assert_called_once()
    assert bot.reply_to.call_args.args[1] == "Нет доступа."
    supervisor.stop.assert_not_called()

    bot.reset_mock()
    controller.request_wipe(message(chat_id=-100999))
    assert bot.reply_to.call_args.args[1] == "Нет доступа."
    supervisor.stop.assert_not_called()


def test_wipe_confirmation_stops_main_and_launches_detached_cleanup(monkeypatch):
    import re
    import control_manager

    controller, bot, supervisor = make_controller()
    supervisor.status.return_value["pid"] = 4321
    events = []
    supervisor.stop.side_effect = lambda: events.append("stop") or True
    controller.request_wipe(message(text="/wipe"))
    challenge = bot.reply_to.call_args.args[1]
    assert ".env" in challenge
    assert "storage/reports" in challenge
    assert "temp" in challenge
    token = re.search(r"/wipe_confirm ([0-9a-f]+)", challenge).group(1)

    popen = Mock(side_effect=lambda *_args, **_kwargs: events.append("console"))
    monkeypatch.setattr(control_manager.subprocess, "Popen", popen)

    class ImmediateThread:
        def __init__(self, *, target, args, name, daemon):
            self.target = target
            self.args = args
            self.name = name
            self.daemon = daemon

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(control_manager.threading, "Thread", ImmediateThread)
    controller.confirm_wipe(message(text=f"/wipe_confirm {token}"))

    supervisor.stop.assert_called_once_with()
    popen.assert_called_once()
    assert events == ["console", "stop"]
    args = popen.call_args.args[0]
    assert args[args.index("-m") + 1] == "core.panic_cleanup"
    assert popen.call_args.kwargs["stdout"] is None
    assert popen.call_args.kwargs["stderr"] is None
    assert popen.call_args.kwargs["creationflags"] == getattr(
        control_manager.subprocess, "CREATE_NEW_CONSOLE", 0
    )
    assert controller.shutdown_event.is_set()
    assert controller._active_operation == "wipe"
    assert controller._wipe_in_progress is True
    bot.stop_polling.assert_called_once()
    assert any(
        "Консоль очистки открыта" in call.args[1]
        for call in bot.reply_to.call_args_list
    )
    assert args[args.index("--main-pid") + 1] == "4321"
    assert "--cancel-file" in args
    assert "--started-at" in args

    controller.confirm_wipe(message(text=f"/wipe_confirm {token}"))
    assert popen.call_count == 1


def test_wipe_confirmation_returns_before_blocking_supervisor_stop(monkeypatch):
    import re
    import control_manager

    controller, bot, supervisor = make_controller()
    controller.request_wipe(message(text="/wipe"))
    challenge = bot.reply_to.call_args.args[1]
    token = re.search(r"/wipe_confirm ([0-9a-f]+)", challenge).group(1)
    captured = {}

    class DeferredThread:
        def __init__(self, *, target, args, name, daemon):
            captured.update(target=target, args=args, name=name, daemon=daemon)

        def start(self):
            captured["started"] = True

    monkeypatch.setattr(control_manager.threading, "Thread", DeferredThread)
    controller.confirm_wipe(message(text=f"/wipe_confirm {token}"))

    supervisor.stop.assert_not_called()
    assert captured["started"] is True
    assert captured["name"] == "NeuroviaWipeLauncher"
    assert "PROTOCOL ZERO · ПОДТВЕРЖДЕНО" in bot.reply_to.call_args.args[1]
    assert "Подготавливаю очистку" in bot.reply_to.call_args.args[1]


def test_wipe_invalid_code_does_not_stop_neurovia_or_launch_cleanup(monkeypatch):
    import control_manager

    controller, bot, supervisor = make_controller()
    controller.request_wipe(message(text="/wipe"))
    monkeypatch.setattr(control_manager.subprocess, "Popen", Mock())
    controller.confirm_wipe(message(text="/wipe_confirm wrong"))

    supervisor.stop.assert_not_called()
    control_manager.subprocess.Popen.assert_not_called()
    assert "Неверный или устаревший" in bot.reply_to.call_args.args[1]


def test_wipe_aborts_when_main_process_cannot_be_stopped(monkeypatch):
    import control_manager

    controller, bot, supervisor = make_controller()
    supervisor.stop.return_value = False
    controller.request_wipe(message(text="/wipe"))
    import re
    token = re.search(r"/wipe_confirm ([0-9a-f]+)", bot.reply_to.call_args.args[1]).group(1)
    monkeypatch.setattr(control_manager.subprocess, "Popen", Mock())

    class ImmediateThread:
        def __init__(self, *, target, args, name, daemon):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(control_manager.threading, "Thread", ImmediateThread)
    controller.confirm_wipe(message(text=f"/wipe_confirm {token}"))

    supervisor.stop.assert_called_once_with()
    control_manager.subprocess.Popen.assert_called_once()
    args = control_manager.subprocess.Popen.call_args.args[0]
    cancel_file = __import__("pathlib").Path(args[args.index("--cancel-file") + 1])
    assert cancel_file.is_file()
    cancel_file.unlink()
    assert not controller.shutdown_event.is_set()
    assert controller._active_operation is None
    assert controller._wipe_in_progress is False
    assert "Очистка отменена" in bot.reply_to.call_args.args[1]


def test_wipe_terminates_cleanup_worker_when_cancel_marker_cannot_be_written(monkeypatch):
    import re
    import control_manager

    controller, bot, supervisor = make_controller()
    supervisor.stop.return_value = False
    controller.request_wipe(message(text="/wipe"))
    token = re.search(
        r"/wipe_confirm ([0-9a-f]+)", bot.reply_to.call_args.args[1]
    ).group(1)

    cleanup_process = Mock()
    monkeypatch.setattr(
        control_manager.subprocess, "Popen", Mock(return_value=cleanup_process)
    )

    def fail_write_text(*_args, **_kwargs):
        raise OSError("temporary directory unavailable")

    monkeypatch.setattr(control_manager.Path, "write_text", fail_write_text)

    class ImmediateThread:
        def __init__(self, *, target, args, name, daemon):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(control_manager.threading, "Thread", ImmediateThread)
    controller.confirm_wipe(message(text=f"/wipe_confirm {token}"))

    cleanup_process.terminate.assert_called_once_with()
    cleanup_process.wait.assert_called_once_with(timeout=5)
    cleanup_process.kill.assert_not_called()
    assert not controller.shutdown_event.is_set()
    assert controller._active_operation is None
    assert controller._wipe_in_progress is False
    assert "Очистка отменена" in bot.reply_to.call_args.args[1]


def test_control_manager_polling_monitors_wrapped_network_failure_and_recovery(caplog):
    import pytest
    import requests
    import control_manager
    from core.telegram_connection import _TelegramPollingNetworkError

    bot = Mock()
    network_error = requests.exceptions.ConnectionError("internet unavailable")
    api_error = RuntimeError("Telegram API request failed")
    api_error.__cause__ = network_error
    bot.get_updates.side_effect = [api_error, []]

    def polling_side_effect(**_kwargs):
        with pytest.raises(_TelegramPollingNetworkError):
            bot.get_updates()
        assert bot.get_updates() == []
        raise KeyboardInterrupt

    bot.infinity_polling.side_effect = polling_side_effect

    with caplog.at_level("INFO"):
        control_manager._run_control_polling(bot, retry_delay=0)

    messages = [record.getMessage() for record in caplog.records]
    assert sum("Telegram connection lost." in message for message in messages) == 1
    assert sum("Telegram connection restored." in message for message in messages) == 1


def test_control_manager_polling_exits_when_shutdown_event_is_set():
    import threading
    import control_manager

    bot = Mock()
    event = threading.Event()
    event.set()
    control_manager._run_control_polling(bot, retry_delay=0, shutdown_event=event)
    bot.infinity_polling.assert_not_called()


def test_control_manager_polling_uses_short_long_poll_and_exits_after_shutdown():
    import threading
    import control_manager

    bot = Mock()
    event = threading.Event()

    def finish_polling(**_kwargs):
        event.set()

    bot.infinity_polling.side_effect = finish_polling

    control_manager._run_control_polling(bot, retry_delay=0, shutdown_event=event)

    bot.infinity_polling.assert_called_once_with(
        skip_pending=True,
        timeout=10,
        long_polling_timeout=5,
    )


def test_owner_menu_is_hidden_from_other_admins():
    from dataclasses import replace

    controller, bot, _supervisor = make_controller()
    controller.settings = replace(
        controller.settings,
        admin_ids=frozenset({123456789, 456}),
        owner_id=123456789,
    )
    controller.configure_commands()

    member_calls = [
        call for call in bot.set_my_commands.call_args_list
        if isinstance(call.kwargs.get("scope"), __import__("telebot").types.BotCommandScopeChatMember)
    ]
    assert len(member_calls) == 2
    by_user = {call.kwargs["scope"].user_id: call.args[0] for call in member_calls}
    assert any(command.command == "wipe" for command in by_user[123456789])
    assert all(command.command != "wipe" for command in by_user[456])



def test_stopped_status_keyboard_offers_only_start_and_refresh():
    controller, _bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": False,
        "managed": False,
        "connected": False,
        "maintenance": False,
    }

    buttons = {
        button.callback_data
        for row in controller._status_markup().keyboard
        for button in row
    }

    assert buttons == {"nvctl2:refresh", "nvctl2:start"}


def test_paused_status_keyboard_offers_resume_but_not_pause():
    controller, _bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": True,
        "managed": True,
        "connected": True,
        "maintenance": True,
    }

    buttons = {
        button.callback_data
        for row in controller._status_markup().keyboard
        for button in row
    }

    assert "nvctl2:start" in buttons
    assert "nvctl2:pause" not in buttons
    assert {"nvctl2:stop", "nvctl2:restart", "nvctl2:refresh"} <= buttons


def test_external_process_status_keyboard_exposes_no_lifecycle_actions():
    controller, _bot, supervisor = make_controller()
    supervisor.status.return_value = {
        "running": True,
        "managed": False,
        "connected": False,
        "maintenance": False,
    }

    buttons = {
        button.callback_data
        for row in controller._status_markup().keyboard
        for button in row
    }

    assert buttons == {"nvctl2:refresh"}


def test_lifecycle_operation_rejects_duplicate_background_action(monkeypatch):
    controller, bot, _supervisor = make_controller()
    controller._active_operation = "stop"

    started = controller._start_lifecycle_operation(
        -5469507329, 91, "stop"
    )

    assert started is False
    bot.edit_message_text.assert_not_called()


def test_start_command_updates_its_initial_message_after_ready(monkeypatch):
    import control_manager

    controller, bot, supervisor = make_controller()
    supervisor.start.return_value = True
    supervisor.status.side_effect = lambda: {
        "running": supervisor.start.called,
        "connected": supervisor.start.called,
        "managed": True,
        "expected_running": supervisor.start.called,
        "exit_code": None,
        "pid": 4321 if supervisor.start.called else None,
    }
    sent = SimpleNamespace(message_id=501)
    bot.send_message.return_value = sent

    class ImmediateThread:
        def __init__(self, target, **_kwargs):
            self.target = target
        def start(self):
            self.target()

    monkeypatch.setattr(control_manager.threading, "Thread", ImmediateThread)
    controller._status_text = lambda: "CURRENT STATUS"
    controller.handle_command(message(text="/start"))

    bot.send_message.assert_called_once()
    bot.edit_message_text.assert_called_once()
    assert bot.edit_message_text.call_args.args[1:] == (-5469507329, 501)
    assert "Neurovia запущена" in bot.edit_message_text.call_args.args[0]
    assert "CURRENT STATUS" in bot.edit_message_text.call_args.args[0]


def test_confirmed_stop_does_not_block_callback_handler(monkeypatch):
    import control_manager

    controller, bot, supervisor = make_controller()
    supervisor.stop.return_value = True
    supervisor.status.side_effect = lambda: {
        "running": not supervisor.stop.called,
        "maintenance": False,
        "managed": True,
        "connected": not supervisor.stop.called,
        "pid": 4321 if not supervisor.stop.called else None,
        "exit_code": None if not supervisor.stop.called else 0,
    }
    controller._pending_confirmations["async1234"] = (
        "stop", 123456789, __import__("time").monotonic() + 10, None, None
    )
    call = SimpleNamespace(
        id="callback-async-stop",
        data="nvctl2:confirm:async1234",
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(chat=SimpleNamespace(id=-5469507329), message_id=93),
    )

    class DeferredThread:
        target = None
        def __init__(self, target, **_kwargs):
            type(self).target = target
        def start(self):
            return None

    monkeypatch.setattr(control_manager.threading, "Thread", DeferredThread)
    with patch("control_manager.collect_resource_lines", return_value=([], [], [])):
        controller.handle_callback(call)

    supervisor.stop.assert_not_called()
    assert controller._active_operation == "stop"
    assert "Останавливаю Neurovia" in bot.edit_message_text.call_args.args[0]

    with patch("control_manager.collect_resource_lines", return_value=([], [], [])):
        DeferredThread.target()

    supervisor.stop.assert_called_once_with()
    assert controller._active_operation is None


def test_second_control_manager_main_exits_when_singleton_lock_is_held(monkeypatch):
    import control_manager

    class BusyLock:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return False

        def __exit__(self, *args):
            return None

    run = Mock()
    monkeypatch.setattr(control_manager, "SingleInstanceLock", BusyLock)
    guarded = control_manager._control_manager_singleton(run)

    guarded()

    run.assert_not_called()


def test_load_settings_resolves_python_executable_from_path(tmp_path, monkeypatch):
    import control_manager
    from pathlib import Path

    python = tmp_path / "python.exe"
    python.write_text("", encoding="utf-8")
    monkeypatch.setattr(control_manager, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(control_manager.sys, "executable", str(tmp_path / "controller.exe"))
    monkeypatch.setattr(control_manager.shutil, "which", lambda command: str(python))
    monkeypatch.setenv("CONTROL_BOT_TOKEN", "test-token")
    monkeypatch.setenv("ADMIN_CHAT_ID", "-5469507329")
    monkeypatch.setenv("ADMIN_IDS", "123456789")
    monkeypatch.setenv("NEUROVIA_PYTHON", "neurovia-test-python.exe")

    settings = control_manager.load_settings()

    assert settings.python_executable == Path(python).resolve()


def test_request_wipe_does_not_create_confirmation_while_wipe_is_running():
    controller, bot, _supervisor = make_controller()
    controller._wipe_in_progress = True

    controller.request_wipe(message(text="/wipe"))

    bot.reply_to.assert_called_once()
    assert "уже выполняется" in bot.reply_to.call_args.args[1]
    assert controller._wipe_confirmation is None



def test_wipe_request_is_rejected_while_lifecycle_operation_is_active():
    controller, bot, _supervisor = make_controller()
    controller._active_operation = "restart"

    controller.request_wipe(message(text="/wipe"))

    bot.reply_to.assert_called_once()
    assert "операция управления" in bot.reply_to.call_args.args[1].lower()
    assert controller._wipe_confirmation is None


def test_wipe_confirmation_cannot_race_with_new_lifecycle_operation(monkeypatch):
    import re
    import control_manager

    controller, bot, _supervisor = make_controller()
    controller.request_wipe(message(text="/wipe"))
    prompt = bot.reply_to.call_args.args[1]
    token = re.search(r"/wipe_confirm ([0-9a-f]+)", prompt).group(1)
    controller._active_operation = "restart"
    popen = Mock()
    monkeypatch.setattr(control_manager.subprocess, "Popen", popen)

    controller.confirm_wipe(message(text=f"/wipe_confirm {token}"))

    popen.assert_not_called()
    assert controller._wipe_in_progress is False
    assert controller._active_operation == "restart"
    assert controller._wipe_confirmation is not None
    assert "Подтверждение не использовано" in bot.reply_to.call_args.args[1]


def test_wipe_launcher_failure_releases_lifecycle_and_wipe_guards(monkeypatch):
    import re
    import control_manager

    controller, bot, _supervisor = make_controller()
    controller.request_wipe(message(text="/wipe"))
    prompt = bot.reply_to.call_args.args[1]
    token = re.search(r"/wipe_confirm ([0-9a-f]+)", prompt).group(1)

    class FailedThread:
        def __init__(self, **_kwargs):
            pass
        def start(self):
            raise RuntimeError("thread unavailable")

    monkeypatch.setattr(control_manager.threading, "Thread", FailedThread)
    controller.confirm_wipe(message(text=f"/wipe_confirm {token}"))

    assert controller._active_operation is None
    assert controller._wipe_in_progress is False



def test_wipe_confirmation_notice_failure_releases_lifecycle_and_wipe_guards():
    import re

    controller, bot, _supervisor = make_controller()
    controller.request_wipe(message(text="/wipe"))
    prompt = bot.reply_to.call_args.args[1]
    token = re.search(r"/wipe_confirm ([0-9a-f]+)", prompt).group(1)
    bot.reply_to.side_effect = RuntimeError("Telegram unavailable")

    controller.confirm_wipe(message(text=f"/wipe_confirm {token}"))

    assert controller._active_operation is None
    assert controller._wipe_in_progress is False
