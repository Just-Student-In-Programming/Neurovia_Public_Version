import threading
from unittest.mock import Mock, patch

import pytest

from core.process_supervisor import ProcessSupervisor


class FakeConnection:
    def __init__(self, child_pid=4321):
        self.child_pid = child_pid
        self.sent = []
        self.closed = False

    def recv(self):
        if self.sent and self.sent[-1].get("action") == "maintenance":
            return {
                "type": "maintenance_ack",
                "request_id": self.sent[-1]["request_id"],
                "enabled": self.sent[-1]["enabled"],
                "success": True,
            }
        return {"type": "ready", "pid": self.child_pid}

    def poll(self, timeout=0):
        return True

    def send(self, value):
        self.sent.append(value)

    def close(self):
        self.closed = True


class FakeListener:
    def __init__(self, connection):
        self.connection = connection
        self.closed = False

    def accept(self):
        return self.connection

    def close(self):
        self.closed = True


class FakeProcess:
    pid = 4321

    def __init__(self):
        self.returncode = None
        self.wait_calls = []

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        self.returncode = 0
        return 0


def make_supervisor(tmp_path, *, process=None, listener=None, startup_timeout=0.1, child_pid=4321):
    python = tmp_path / "python.exe"
    python.write_text("python", encoding="utf-8")
    (tmp_path / "main.py").write_text("pass", encoding="utf-8")
    connection = FakeConnection(child_pid=child_pid)
    listener = listener or FakeListener(connection)
    process = process or FakeProcess()
    popen = Mock(return_value=process)
    supervisor = ProcessSupervisor(
        python_executable=python,
        project_dir=tmp_path,
        startup_timeout=startup_timeout,
        shutdown_timeout=2,
        listener_factory=lambda *args, **kwargs: listener,
        popen_factory=popen,
        platform_name=lambda: "Windows",
    )
    return supervisor, process, listener, connection, popen


def test_start_launches_only_fixed_main_script_without_shell(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(tmp_path)

    assert supervisor.start() is True
    assert supervisor._connected.wait(1)

    args, kwargs = popen.call_args
    assert args[0] == [str((tmp_path / "python.exe").resolve()), str((tmp_path / "main.py").resolve())]
    assert kwargs["shell"] is False
    assert kwargs["cwd"] == str(tmp_path.resolve())
    assert "NEUROVIA_LIFECYCLE_PIPE" in kwargs["env"]
    assert "NEUROVIA_LIFECYCLE_AUTHKEY" in kwargs["env"]
    assert supervisor.status()["running"] is True
    assert supervisor.status()["connected"] is True


def test_two_supervisors_cannot_launch_main_concurrently(tmp_path):
    entered_popen = threading.Event()
    release_popen = threading.Event()
    first = make_supervisor(tmp_path)
    second = make_supervisor(tmp_path)
    first_supervisor, first_process, _first_listener, _first_connection, first_popen = first
    second_supervisor, _second_process, _second_listener, _second_connection, second_popen = second

    def slow_popen(*args, **kwargs):
        entered_popen.set()
        assert release_popen.wait(5)
        return first_process

    first_popen.side_effect = slow_popen
    result = []
    worker = threading.Thread(target=lambda: result.append(first_supervisor.start()))
    worker.start()
    try:
        assert entered_popen.wait(5)

        assert second_supervisor.start() is False
        assert second_popen.call_count == 0
    finally:
        release_popen.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert result == [True]
    assert first_supervisor.stop(timeout=2) is True


def test_status_uses_application_pid_from_authenticated_ipc_handshake(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(
        tmp_path, child_pid=4321
    )

    assert supervisor.start() is True
    assert supervisor._connected.wait(1)

    state = supervisor.status()

    assert state["pid"] == process.pid
    assert state["child_pid"] == process.pid
    assert state["launcher_pid"] == process.pid

    assert supervisor.stop(timeout=2) is True
    stopped = supervisor.status()
    assert stopped["child_pid"] is None


def test_status_reports_application_process_memory(tmp_path):
    import time

    supervisor, process, listener, connection, popen = make_supervisor(tmp_path)
    assert supervisor.start() is True
    assert supervisor._connected.wait(1)

    process_info = Mock()
    process_info.create_time.return_value = time.time() - 30
    process_info.memory_info.return_value = Mock(rss=145 * 1024 * 1024)
    with patch("core.process_supervisor.psutil.Process", return_value=process_info):
        state = supervisor.status()

    assert state["memory_mb"] == 145

    assert supervisor.stop(timeout=2) is True


def test_handshake_rejects_invalid_application_pid(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(
        tmp_path, child_pid=True
    )

    assert supervisor.start() is True
    assert not supervisor._connected.wait(0.1)
    state = supervisor.status()

    assert state["running"] is True
    assert state["connected"] is False
    assert state["pid"] == process.pid
    assert state["child_pid"] is None
    assert connection.closed is True



def test_handshake_accepts_python_child_spawned_by_venv_launcher(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(
        tmp_path, child_pid=98765
    )
    child = Mock()
    child.name.return_value = "python.exe"
    parent = Mock()
    parent.pid = process.pid
    child.parent.return_value = parent
    child.cmdline.return_value = [
        r"C:\\Users\\q\\AppData\\Local\\Programs\\Python\\Python313\\python.exe",
        str((tmp_path / "main.py").resolve()),
    ]

    with patch("core.process_supervisor.psutil.Process", return_value=child):
        assert supervisor.start() is True
        assert supervisor._connected.wait(1)

    state = supervisor.status()
    assert state["running"] is True
    assert state["connected"] is True
    assert state["pid"] == 98765
    assert state["child_pid"] == 98765
    assert state["launcher_pid"] == process.pid

    assert supervisor.stop(timeout=2) is True


def test_handshake_rejects_python_process_with_wrong_parent(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(
        tmp_path, child_pid=98765
    )
    child = Mock()
    child.name.return_value = "python.exe"
    unrelated_parent = Mock()
    unrelated_parent.pid = process.pid + 1
    child.parent.return_value = unrelated_parent
    child.cmdline.return_value = [
        "python.exe",
        str((tmp_path / "main.py").resolve()),
    ]

    with patch("core.process_supervisor.psutil.Process", return_value=child):
        assert supervisor.start() is True
        assert not supervisor._connected.wait(0.1)

    assert supervisor.status()["connected"] is False
    assert connection.closed is True


def test_handshake_rejects_pid_that_does_not_match_launched_process(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(
        tmp_path, child_pid=98765
    )

    assert supervisor.start() is True
    assert not supervisor._connected.wait(0.1)

    state = supervisor.status()
    assert state["running"] is True
    assert state["connected"] is False
    assert state["pid"] == process.pid
    assert state["child_pid"] is None
    assert connection.closed is True


def test_stop_sends_only_graceful_shutdown_request(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(tmp_path)

    assert supervisor.start() is True
    assert supervisor._connected.wait(1)
    assert supervisor.stop(timeout=2) is True

    assert connection.sent == [{"action": "shutdown"}]
    assert process.returncode == 0
    assert process.wait_calls == [2]
    assert connection.closed
    assert supervisor.status()["expected_running"] is False


def test_start_is_idempotent_while_process_is_running(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(tmp_path)

    assert supervisor.start() is True
    assert supervisor.start() is False
    assert popen.call_count == 1


def test_stop_returns_false_when_managed_process_already_exited_nonzero(tmp_path):
    class FailedProcess(FakeProcess):
        def __init__(self):
            super().__init__()
            self.returncode = 2

    supervisor, process, listener, connection, popen = make_supervisor(
        tmp_path, process=FailedProcess()
    )

    # Register the already-exited process as a managed child first.
    # Without start(), ProcessSupervisor has no process to inspect.
    assert supervisor.start() is True
    assert supervisor.stop(timeout=0.01) is False
    assert supervisor.status()["exit_code"] == 2


def test_stop_returns_false_when_process_exits_nonzero_before_ipc_connects(tmp_path):
    class NoConnectionListener:
        def accept(self):
            raise OSError("no client")

        def close(self):
            pass

    supervisor, process, listener, connection, popen = make_supervisor(
        tmp_path,
        listener=NoConnectionListener(),
        startup_timeout=0.01,
    )
    assert supervisor.start() is True
    process.returncode = 1

    assert supervisor.stop(timeout=0.01) is False
    assert supervisor.status()["exit_code"] == 1
    assert supervisor.status()["running"] is False


def test_stop_does_not_force_terminate_without_authenticated_channel(tmp_path):
    class NoConnectionListener:
        def accept(self):
            raise OSError("no client")

        def close(self):
            pass

    supervisor, process, listener, connection, popen = make_supervisor(
        tmp_path,
        listener=NoConnectionListener(),
        startup_timeout=0.01,
    )

    assert supervisor.start() is True
    assert supervisor.stop(timeout=0.01) is False
    assert process.returncode is None
    assert not hasattr(process, "terminate")


def test_process_supervisor_is_windows_only(tmp_path):
    python = tmp_path / "python.exe"
    python.write_text("python", encoding="utf-8")
    (tmp_path / "main.py").write_text("pass", encoding="utf-8")
    supervisor = ProcessSupervisor(
        python_executable=python,
        project_dir=tmp_path,
        platform_name=lambda: "Linux",
    )

    with pytest.raises(RuntimeError, match="только на Windows"):
        supervisor.start()

def test_start_does_not_duplicate_a_manually_running_neurovia(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(tmp_path)
    external = Mock()
    external.pid = 9876
    external.info = {
        "pid": 9876,
        "cmdline": ["python.exe", str((tmp_path / "main.py").resolve())],
    }

    with patch("core.process_supervisor.psutil.process_iter", return_value=[external]):
        assert supervisor.start() is False
        state = supervisor.status()
        assert state["running"] is True
        assert state["managed"] is False
        assert state["pid"] == 9876
        assert supervisor.stop() is False

    popen.assert_not_called()



def test_maintenance_mode_keeps_process_running_and_uses_authenticated_ipc(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(tmp_path)
    assert supervisor.start() is True
    assert supervisor._connected.wait(1)
    assert supervisor.set_maintenance(True) is True
    assert supervisor.status()["maintenance"] is True
    assert connection.sent[-1]["action"] == "maintenance"
    assert connection.sent[-1]["enabled"] is True
    assert connection.sent[-1]["request_id"]
    assert process.poll() is None
    assert supervisor.set_maintenance(False) is True
    assert supervisor.status()["maintenance"] is False



def test_status_is_not_blocked_while_maintenance_ack_is_pending(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(tmp_path)
    assert supervisor.start() is True
    assert supervisor._connected.wait(1)

    poll_entered = threading.Event()
    release_poll = threading.Event()

    def blocking_poll(timeout=0):
        poll_entered.set()
        return release_poll.wait(timeout)

    connection.poll = blocking_poll
    result = []
    thread = threading.Thread(target=lambda: result.append(supervisor.set_maintenance(True)))
    thread.start()
    try:
        assert poll_entered.wait(1)
        state = supervisor.status()
        assert state["running"] is True
    finally:
        release_poll.set()
        thread.join(1)

    assert not thread.is_alive()
    assert result == [True]


def test_stop_treats_closed_lifecycle_pipe_as_success_only_after_clean_exit(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(tmp_path)
    assert supervisor.start() is True
    assert supervisor._connected.wait(1)

    def broken_send(value):
        raise BrokenPipeError(232, "The pipe is being closed")
    connection.send = broken_send

    assert supervisor.stop(timeout=2) is True
    assert process.returncode == 0
    assert supervisor.status()["running"] is False


def test_stop_returns_false_if_pipe_closes_but_process_does_not_exit(tmp_path):
    class StuckProcess(FakeProcess):
        def wait(self, timeout=None):
            self.wait_calls.append(timeout)
            raise __import__("subprocess").TimeoutExpired("python", timeout)

    supervisor, process, listener, connection, popen = make_supervisor(
        tmp_path, process=StuckProcess()
    )
    assert supervisor.start() is True
    assert supervisor._connected.wait(1)

    def broken_send(value):
        raise BrokenPipeError(232, "The pipe is being closed")
    connection.send = broken_send

    assert supervisor.stop(timeout=0.01) is False
    assert process.returncode is None


def test_stop_returns_false_when_process_exits_with_nonzero_code(tmp_path):
    class FailedProcess(FakeProcess):
        def wait(self, timeout=None):
            self.wait_calls.append(timeout)
            self.returncode = 1
            return 1

    supervisor, process, listener, connection, popen = make_supervisor(
        tmp_path, process=FailedProcess()
    )
    assert supervisor.start() is True
    assert supervisor._connected.wait(1)

    assert supervisor.stop(timeout=2) is False
    assert process.returncode == 1
    assert supervisor.status()["running"] is False
    assert supervisor.status()["exit_code"] == 1



def test_initial_status_reports_child_as_intentionally_stopped(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(tmp_path)

    state = supervisor.status()

    assert state["running"] is False
    assert state["expected_running"] is False
    assert state["starting"] is False


def test_status_marks_managed_child_as_starting_during_ipc_grace_period(tmp_path):
    class NoConnectionListener:
        def accept(self):
            raise OSError("no client")
        def close(self):
            pass

    supervisor, process, listener, connection, popen = make_supervisor(
        tmp_path, listener=NoConnectionListener(), startup_timeout=5
    )
    assert supervisor.start() is True

    state = supervisor.status()

    assert state["running"] is True
    assert state["expected_running"] is True
    assert state["starting"] is True
    assert state["connected"] is False


def test_unexpected_child_exit_keeps_expected_running_state(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(tmp_path)
    assert supervisor.start() is True
    assert supervisor._connected.wait(1)
    process.returncode = 2

    state = supervisor.status()

    assert state["running"] is False
    assert state["expected_running"] is True
    assert state["starting"] is False
    assert state["exit_code"] == 2


def test_stop_respects_short_timeout_while_waiting_for_startup_handshake(tmp_path, monkeypatch):
    class NoConnectionListener:
        def accept(self):
            raise OSError("no client")

        def close(self):
            pass

    supervisor, process, _listener, _connection, _popen = make_supervisor(
        tmp_path,
        listener=NoConnectionListener(),
        startup_timeout=20.0,
    )
    clock = [100.0]
    waits = []

    def fake_wait(timeout):
        waits.append(timeout)
        clock[0] += timeout

    monkeypatch.setattr("core.process_supervisor.time.monotonic", lambda: clock[0])
    supervisor._connected.wait = fake_wait

    assert supervisor.start() is True
    assert supervisor.stop(timeout=0.01) is False
    assert waits == [pytest.approx(0.01)]
    assert process.returncode is None



def test_closed_ipc_handle_value_error_does_not_escape_lifecycle_methods(tmp_path):
    supervisor, process, listener, connection, popen = make_supervisor(tmp_path)
    assert supervisor.start() is True
    assert supervisor._connected.wait(1)

    connection.send = Mock(side_effect=ValueError("handle is closed"))

    assert supervisor.set_maintenance(True) is False
    # stop() treats a closed pipe as success only after a clean process exit.
    assert supervisor.stop(timeout=2) is True
    assert process.returncode == 0

def test_maintenance_ignores_late_acknowledgement_from_previous_timeout(tmp_path):
    class DelayedAckConnection(FakeConnection):
        def __init__(self):
            super().__init__()
            self.allow_poll = False
            self.acknowledgements = []
            self.first_request_id = None

        def send(self, value):
            super().send(value)
            if value.get("action") != "maintenance":
                return
            if self.first_request_id is None:
                self.first_request_id = value["request_id"]
                return
            self.acknowledgements = [
                {
                    "type": "maintenance_ack",
                    "request_id": self.first_request_id,
                    "enabled": True,
                    "success": True,
                },
                {
                    "type": "maintenance_ack",
                    "request_id": value["request_id"],
                    "enabled": value["enabled"],
                    "success": True,
                },
            ]

        def poll(self, timeout=0):
            return self.allow_poll

        def recv(self):
            if self.sent and self.sent[-1].get("action") == "maintenance":
                return self.acknowledgements.pop(0)
            return {"type": "ready", "pid": self.child_pid}

    connection = DelayedAckConnection()
    supervisor, process, listener, _default_connection, popen = make_supervisor(
        tmp_path, listener=FakeListener(connection)
    )
    assert supervisor.start() is True
    assert supervisor._connected.wait(1)

    assert supervisor.set_maintenance(True) is False
    assert connection.sent[-1]["request_id"] == connection.first_request_id

    connection.allow_poll = True
    assert supervisor.set_maintenance(False) is True
    assert supervisor.status()["maintenance"] is False
    assert connection.sent[-1]["enabled"] is False
    assert connection.sent[-1]["request_id"] != connection.first_request_id

    assert supervisor.stop(timeout=2) is True

