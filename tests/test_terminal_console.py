import threading
from unittest.mock import Mock, patch

import core.terminal_console as console_module

from core.terminal_console import TerminalConsole


def test_console_help_uses_shared_catalogue_and_lists_all_commands():
    console = TerminalConsole()
    rendered = console.execute("help")

    for command in ("help", "status", "diagnostics", "uptime", "clear", "exit"):
        assert command in rendered
    assert "ИНФОРМАЦИЯ" in rendered
    assert "МОНИТОРИНГ" in rendered


def test_console_accepts_slash_prefix_and_reports_uptime():
    console = TerminalConsole()
    with patch("core.terminal_console.format_uptime", return_value="00ч 00м"):
        assert console.execute("/uptime") == "🟢 Время работы консоли: 00ч 00м"


def test_console_clear_is_a_client_side_action():
    console = TerminalConsole()
    assert console.execute("clear") == "__CLEAR__"


def test_console_exit_only_closes_console_client():
    console = TerminalConsole()
    assert console.execute("exit") == "__CLOSE__"


def test_console_unknown_command_has_consistent_warning():
    console = TerminalConsole()
    assert console.execute("format c:") == "⚠️ Неизвестная команда. Введи help."




def test_relaunch_reuses_live_listener_with_project_working_directory(
    monkeypatch, tmp_path
):
    class BlockingListener:
        def __init__(self, address, **kwargs):
            self.address = address
            self.closed = threading.Event()

        def accept(self):
            self.closed.wait(5)
            raise OSError("listener closed")

        def close(self):
            self.closed.set()

    class FakeProcess:
        def __init__(self):
            self.returncode = None

        def poll(self):
            return self.returncode

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(console_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(console_module, "Listener", BlockingListener)
    monkeypatch.setattr(
        console_module.subprocess, "CREATE_NEW_CONSOLE", 0, raising=False
    )
    processes = [FakeProcess(), FakeProcess()]
    popen = Mock(side_effect=processes)
    monkeypatch.setattr(console_module.subprocess, "Popen", popen)

    console = TerminalConsole()
    assert console.start_external() is True
    listener = console._listener
    assert popen.call_args.kwargs["cwd"] == str(console_module.config.BASE_DIR)

    processes[0].returncode = 0
    assert console.start_external() is True
    assert console._listener is listener
    assert popen.call_count == 2
    assert popen.call_args.kwargs["cwd"] == str(console_module.config.BASE_DIR)
    console.stop()


def test_stop_closes_active_client_connection_and_joins_server_thread():
    class BlockingConnection:
        def __init__(self):
            self.recv_started = threading.Event()
            self.closed = threading.Event()

        def recv(self):
            self.recv_started.set()
            self.closed.wait(5)
            raise EOFError

        def close(self):
            self.closed.set()

    class BlockingListener:
        def __init__(self, connection):
            self.connection = connection
            self.accepted = False
            self.closed = threading.Event()

        def accept(self):
            if not self.accepted:
                self.accepted = True
                return self.connection
            self.closed.wait(5)
            raise OSError("listener closed")

        def close(self):
            self.closed.set()

    console = TerminalConsole()
    connection = BlockingConnection()
    listener = BlockingListener(connection)
    thread = threading.Thread(
        target=console._serve, args=(listener,), daemon=True
    )
    console._listener = listener
    console._thread = thread
    thread.start()

    assert connection.recv_started.wait(1)
    console.stop()

    assert connection.closed.is_set()
    assert not thread.is_alive()
    assert console._active_connection is None
    assert console._thread is None


def test_start_after_stop_creates_a_fresh_listener_and_auth_environment(
    monkeypatch, tmp_path
):
    class BlockingListener:
        def __init__(self, address, **kwargs):
            self.address = address
            self.closed = threading.Event()

        def accept(self):
            self.closed.wait(5)
            raise OSError("listener closed")

        def close(self):
            self.closed.set()

    class FakeProcess:
        def __init__(self):
            self.returncode = None

        def poll(self):
            return self.returncode

    listeners = []
    processes = [FakeProcess(), FakeProcess()]

    def make_listener(address, **kwargs):
        listener = BlockingListener(address, **kwargs)
        listeners.append(listener)
        return listener

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(console_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(console_module, "Listener", make_listener)
    monkeypatch.setattr(
        console_module.subprocess, "CREATE_NEW_CONSOLE", 0, raising=False
    )
    popen = Mock(side_effect=processes)
    monkeypatch.setattr(console_module.subprocess, "Popen", popen)

    console = TerminalConsole()
    assert console.start_external() is True
    first_environment = dict(console._environment)
    first_thread = console._thread
    assert popen.call_args.kwargs["cwd"] == str(console_module.config.BASE_DIR)

    processes[0].returncode = 0
    console.stop()
    first_thread.join(timeout=1)
    assert not first_thread.is_alive()

    assert console.start_external() is True
    assert len(listeners) == 2
    assert listeners[0] is not listeners[1]
    assert listeners[0].address != listeners[1].address
    assert console._environment != first_environment
    assert popen.call_args.kwargs["cwd"] == str(console_module.config.BASE_DIR)

    console.stop()
    assert popen.call_count == 2
