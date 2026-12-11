from pathlib import Path
from types import SimpleNamespace

import pytest

from core.panic_cleanup import cleanup_after_parent_exit, _shred_and_remove


def test_cleanup_removes_both_databases_sidecars_and_all_log_files(tmp_path, monkeypatch):
    import core.panic_cleanup as panic_cleanup

    data_dir = tmp_path / "storage" / "data"
    log_dir = tmp_path / "logs" / "rotated"
    data_dir.mkdir(parents=True)
    log_dir.mkdir(parents=True)

    expected = []
    for name in ("neurovia.sqlite3", "music_cache.sqlite3"):
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = data_dir / f"{name}{suffix}"
            path.write_bytes(b"database")
            expected.append(path)

    logs = [
        tmp_path / "logs" / "app.log",
        log_dir / "control_manager.log.1",
    ]
    for path in logs:
        path.write_bytes(b"log")
    expected.extend(logs)

    monkeypatch.setattr(panic_cleanup, "_wait_for_process_exit", lambda *_a, **_k: True)

    result = cleanup_after_parent_exit(123, tmp_path, retry_delay=0)

    assert result["success"] is True
    assert len(result["removed"]) == len(expected)
    assert result["failed"] == []
    assert all(not path.exists() for path in expected)
    assert (tmp_path / "logs" / "panic_cleanup.log").is_file()


def test_cleanup_refuses_to_delete_when_parent_does_not_exit(tmp_path, monkeypatch):
    import core.panic_cleanup as panic_cleanup

    database = tmp_path / "storage" / "data" / "neurovia.sqlite3"
    database.parent.mkdir(parents=True)
    database.write_text("keep", encoding="utf-8")
    monkeypatch.setattr(panic_cleanup, "_wait_for_process_exit", lambda *_a, **_k: False)

    with pytest.raises(TimeoutError):
        cleanup_after_parent_exit(123, tmp_path)

    assert database.read_text(encoding="utf-8") == "keep"



def test_cleanup_waits_for_main_process_before_deleting_files(tmp_path, monkeypatch):
    import core.panic_cleanup as panic_cleanup

    target = tmp_path / "storage" / "data" / "neurovia.sqlite3"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"database")
    waited = []
    monkeypatch.setattr(
        panic_cleanup,
        "_wait_for_process_exit",
        lambda pid, **_kwargs: waited.append(pid) or True,
    )

    result = cleanup_after_parent_exit(123, tmp_path, main_pid=456, retry_delay=0)

    assert waited == [123, 456]
    assert result["success"] is True
    assert not target.exists()
    assert set(result["timings"]) == {"shutdown", "resource_check", "deletion"}


def test_cleanup_cancelled_before_process_exit_preserves_files(tmp_path, monkeypatch):
    import core.panic_cleanup as panic_cleanup

    target = tmp_path / "storage" / "data" / "neurovia.sqlite3"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"database")
    cancel_file = tmp_path / "cancel.flag"
    cancel_file.write_text("cancel", encoding="utf-8")
    monkeypatch.setattr(
        panic_cleanup,
        "_wait_for_process_exit",
        lambda *_args, **_kwargs: False,
    )

    with pytest.raises(panic_cleanup.CleanupCancelled):
        cleanup_after_parent_exit(123, tmp_path, cancel_file=cancel_file)

    assert target.read_bytes() == b"database"


def test_cleanup_rejects_invalid_parent_pid(tmp_path):
    with pytest.raises(ValueError, match="positive"):
        cleanup_after_parent_exit(0, tmp_path)


def test_shredder_overwrites_and_removes_file(tmp_path):
    target = tmp_path / "sensitive.sqlite3"
    target.write_bytes(b"original database contents")

    size = _shred_and_remove(target)

    assert size == len(b"original database contents")
    assert not target.exists()


def test_cleanup_reports_file_errors_and_does_not_claim_success(tmp_path, monkeypatch):
    import core.panic_cleanup as panic_cleanup

    data_dir = tmp_path / "storage" / "data"
    data_dir.mkdir(parents=True)
    target = data_dir / "neurovia.sqlite3"
    target.write_bytes(b"database")
    monkeypatch.setattr(panic_cleanup, "_wait_for_process_exit", lambda *_a, **_k: True)
    monkeypatch.setattr(
        panic_cleanup,
        "_shred_and_remove",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("access denied")),
    )

    result = cleanup_after_parent_exit(
        123, tmp_path, retry_count=1, retry_delay=0
    )

    assert result["success"] is False
    assert result["failed"]
    assert target.exists()
    assert (tmp_path / "logs" / "panic_cleanup.log").is_file()



def test_wait_for_parent_waits_without_terminating_process(monkeypatch):
    import core.panic_cleanup as panic_cleanup

    class Process:
        def __init__(self):
            self.wait_calls = []

        def wait(self, timeout):
            self.wait_calls.append(timeout)
            return 0

    process = Process()
    monkeypatch.setattr(panic_cleanup.psutil, "Process", lambda pid: process)

    assert panic_cleanup._wait_for_process_exit(123, timeout=2) is True
    assert process.wait_calls == [0.25]


def test_wait_for_parent_keeps_waiting_until_process_exits(monkeypatch):
    import core.panic_cleanup as panic_cleanup

    class Process:
        def __init__(self):
            self.wait_calls = []

        def wait(self, timeout):
            self.wait_calls.append(timeout)
            if len(self.wait_calls) < 3:
                raise panic_cleanup.psutil.TimeoutExpired(timeout, 123)
            return -9

    process = Process()
    monkeypatch.setattr(panic_cleanup.psutil, "Process", lambda pid: process)

    assert panic_cleanup._wait_for_process_exit(123, timeout=2) is True
    assert process.wait_calls == [0.25, 0.25, 0.25]


def test_wait_for_parent_stops_waiting_when_cancel_file_appears(monkeypatch, tmp_path):
    import core.panic_cleanup as panic_cleanup

    cancel_file = tmp_path / "cancel.flag"
    cancel_file.write_text("cancel", encoding="utf-8")

    class Process:
        def wait(self, timeout):
            raise panic_cleanup.psutil.TimeoutExpired(timeout, 123)

    monkeypatch.setattr(panic_cleanup.psutil, "Process", lambda pid: Process())

    assert panic_cleanup._wait_for_process_exit(123, cancel_file=cancel_file) is False


def test_console_progress_rewrites_one_line(monkeypatch):
    import core.panic_cleanup as panic_cleanup
    from io import StringIO

    output = StringIO()
    monkeypatch.setattr(panic_cleanup.sys, "stdout", output)

    panic_cleanup._console_progress(45, "Удаление neurovia.sqlite3")

    rendered = output.getvalue()
    assert rendered.startswith("\r[")
    assert "\n" not in rendered
    assert "45%" in rendered
    assert "Удаление neurovia.sqlite3" in rendered


def test_finish_progress_line_keeps_final_state_without_clearing(monkeypatch):
    import core.panic_cleanup as panic_cleanup
    from io import StringIO

    output = StringIO()
    monkeypatch.setattr(panic_cleanup.sys, "stdout", output)

    panic_cleanup._finish_progress_line()

    assert output.getvalue() == "\n"
    assert "\033[K" not in output.getvalue()


def test_telegram_report_uses_system_trust_and_sends(monkeypatch, tmp_path):
    import core.panic_cleanup as panic_cleanup
    monkeypatch.setattr(
        panic_cleanup,
        "dotenv_values",
        lambda _path: {"CONTROL_BOT_TOKEN": "token", "ADMIN_CHAT_ID": "123"},
    )
    context = object()
    monkeypatch.setattr(panic_cleanup.truststore, "SSLContext", lambda _protocol: context)
    captured = {}

    class Response:
        status = 200
        def read(self):
            return b'{"ok": true, "result": {"message_id": 1}}'
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(panic_cleanup.urllib.request, "urlopen", lambda request, timeout, context: (
        captured.update(request=request, timeout=timeout, context=context) or Response()
    ))

    assert panic_cleanup._send_telegram_report(tmp_path, "report") is True
    assert captured["context"] is context
    assert captured["timeout"] == 10


def test_telegram_report_retries_transient_tls_or_network_failures(monkeypatch, tmp_path):
    import core.panic_cleanup as panic_cleanup
    import urllib.error

    monkeypatch.setattr(
        panic_cleanup,
        "dotenv_values",
        lambda _path: {"CONTROL_BOT_TOKEN": "token", "ADMIN_CHAT_ID": "123"},
    )
    monkeypatch.setattr(panic_cleanup.truststore, "SSLContext", lambda _protocol: object())
    attempts = []
    sleeps = []

    def fail_then_succeed(_request, *, timeout, context):
        attempts.append(True)
        if len(attempts) < 3:
            raise urllib.error.URLError("temporary network failure")

        class Response:
            status = 200
            def read(self):
                return b'{"ok": true, "result": {"message_id": 1}}'
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
        return Response()

    monkeypatch.setattr(panic_cleanup.urllib.request, "urlopen", fail_then_succeed)
    monkeypatch.setattr(
        panic_cleanup,
        "time",
        SimpleNamespace(sleep=lambda delay: sleeps.append(delay)),
    )

    assert panic_cleanup._send_telegram_report(tmp_path, "report") is True
    assert len(attempts) == 3
    assert sleeps == [2, 4]



def test_telegram_report_retries_when_api_returns_ok_false(monkeypatch, tmp_path):
    import core.panic_cleanup as panic_cleanup

    monkeypatch.setattr(
        panic_cleanup,
        "dotenv_values",
        lambda _path: {"CONTROL_BOT_TOKEN": "token", "ADMIN_CHAT_ID": "123"},
    )
    monkeypatch.setattr(panic_cleanup.truststore, "SSLContext", lambda _protocol: object())
    attempts = []

    class Response:
        status = 200
        def __init__(self, body):
            self.body = body
        def read(self):
            return self.body
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False

    def reject_then_accept(_request, *, timeout, context):
        attempts.append(True)
        body = b'{"ok": false, "description": "chat not found"}' if len(attempts) == 1 else b'{"ok": true}'
        return Response(body)

    monkeypatch.setattr(panic_cleanup.urllib.request, "urlopen", reject_then_accept)
    monkeypatch.setattr(panic_cleanup, "time", SimpleNamespace(sleep=lambda _delay: None))

    assert panic_cleanup._send_telegram_report(tmp_path, "report") is True
    assert len(attempts) == 2


def test_telegram_report_does_not_accept_http_200_with_api_error(monkeypatch, tmp_path):
    import core.panic_cleanup as panic_cleanup

    monkeypatch.setattr(
        panic_cleanup,
        "dotenv_values",
        lambda _path: {"CONTROL_BOT_TOKEN": "token", "ADMIN_CHAT_ID": "123"},
    )
    monkeypatch.setattr(panic_cleanup.truststore, "SSLContext", lambda _protocol: object())

    class Response:
        status = 200
        def read(self):
            return b'{"ok": false, "description": "chat not found"}'
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(panic_cleanup.urllib.request, "urlopen", lambda *_a, **_k: Response())
    monkeypatch.setattr(panic_cleanup.time, "sleep", lambda _delay: None)

    assert panic_cleanup._send_telegram_report(tmp_path, "report") is False


def test_cleanup_report_summarizes_database_results_and_total_size():
    from core.panic_cleanup import _format_telegram_report

    report = _format_telegram_report({
        "success": False,
        "removed": [
            {"path": "storage/data/neurovia.sqlite3", "size_bytes": 2048},
            {"path": "storage/data/music_cache.sqlite3-wal", "size_bytes": 1024},
        ],
        "failed": [
            {"path": "storage/data/neurovia.sqlite3-wal", "error": "access denied"},
        ],
        "total_bytes_removed": 3072,
        "timings": {"shutdown": 1.0, "resource_check": 0.1, "deletion": 2.0},
        "total_seconds": 3.2,
        "fresh_log": "logs/panic_cleanup.log",
    })

    assert "ОЧИСТКА ЗАВЕРШЕНА НЕ ПОЛНОСТЬЮ" in report
    assert "Основная БД" in report
    assert "Музыкальный кэш" in report
    assert "3.0 КБ" in report
    assert "access denied" in report
    assert "3.20 сек." in report
