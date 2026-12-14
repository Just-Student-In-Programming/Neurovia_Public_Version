from types import SimpleNamespace

import pytest

from core.panic_cleanup import cleanup_after_parent_exit, _shred_and_remove


def test_cleanup_removes_both_databases_sidecars_and_all_log_files(tmp_path, monkeypatch):
    import core.panic_cleanup as panic_cleanup

    data_dir = tmp_path / "storage" / "data"
    log_dir = tmp_path / "logs" / "rotated"
    data_dir.mkdir(parents=True)
    log_dir.mkdir(parents=True)

    env_file = tmp_path / ".env"
    env_file.write_text("GROQ_API_KEY=secret", encoding="utf-8")
    report_dir = tmp_path / "storage" / "reports"
    report_dir.mkdir(parents=True)
    report_file = report_dir / "daily-2026-12-13.json"
    report_file.write_text('{"users": 5}', encoding="utf-8")
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    temp_media = temp_dir / "request-audio.ogg"
    temp_media.write_bytes(b"private media")

    expected = [report_file, temp_media]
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
    assert env_file.read_text(encoding="utf-8") == "GROQ_API_KEY=secret"
    assert (tmp_path / "logs" / "panic_cleanup.log").is_file()
    from core.panic_cleanup import _format_telegram_report
    report = _format_telegram_report(result)
    assert "Конфигурация (.env) сохранена" in report
    assert "Архив ежедневных отчётов" in report
    assert "Временные медиафайлы" in report


def test_wait_for_parent_honors_cancel_when_pid_is_already_missing(monkeypatch, tmp_path):
    import core.panic_cleanup as panic_cleanup

    cancel_file = tmp_path / "cancel.flag"
    cancel_file.write_text("cancel", encoding="utf-8")
    monkeypatch.setattr(
        panic_cleanup.psutil,
        "Process",
        lambda _pid: pytest.fail("Process lookup must not happen after cancellation"),
    )

    assert panic_cleanup._wait_for_process_exit(
        987654, cancel_file=cancel_file
    ) is False


def test_wait_for_parent_rechecks_cancel_when_process_disappears(monkeypatch, tmp_path):
    import core.panic_cleanup as panic_cleanup

    cancel_file = tmp_path / "cancel.flag"

    class Process:
        def wait(self, timeout=None):
            cancel_file.write_text("cancel", encoding="utf-8")
            raise panic_cleanup.psutil.NoSuchProcess(123)

    monkeypatch.setattr(panic_cleanup.psutil, "Process", lambda _pid: Process())

    assert panic_cleanup._wait_for_process_exit(
        123, cancel_file=cancel_file
    ) is False


def test_cleanup_rechecks_cancel_after_parent_wait_before_inventory(tmp_path, monkeypatch):
    import core.panic_cleanup as panic_cleanup

    target = tmp_path / "storage" / "data" / "neurovia.sqlite3"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"keep")
    cancel_file = tmp_path / "cancel.flag"

    def finish_wait(*_args, **_kwargs):
        cancel_file.write_text("cancel", encoding="utf-8")
        return True

    monkeypatch.setattr(panic_cleanup, "_wait_for_process_exit", finish_wait)

    with pytest.raises(panic_cleanup.CleanupCancelled):
        cleanup_after_parent_exit(123, tmp_path, cancel_file=cancel_file)

    assert target.read_bytes() == b"keep"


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
    assert result["success"] is True, result["failed"]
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



def test_cleanup_continues_when_one_target_cannot_be_statted(tmp_path, monkeypatch):
    import core.panic_cleanup as panic_cleanup
    from pathlib import Path

    blocked = tmp_path / "blocked.sqlite3"
    good = tmp_path / "good.sqlite3"
    blocked.write_bytes(b"blocked")
    good.write_bytes(b"good")
    monkeypatch.setattr(panic_cleanup, "_wait_for_process_exit", lambda *_a, **_k: True)
    monkeypatch.setattr(panic_cleanup, "_cleanup_targets", lambda _root, _failed: [blocked, good])

    original_stat = Path.stat

    def selective_stat(path, *args, **kwargs):
        if path == blocked:
            raise PermissionError("access denied")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", selective_stat)
    result = cleanup_after_parent_exit(123, tmp_path, retry_count=1, retry_delay=0)

    assert result["success"] is False
    assert any(item["path"] == "blocked.sqlite3" for item in result["failed"])
    assert any(item["path"] == "good.sqlite3" for item in result["removed"])
    assert not good.exists()


def test_cleanup_preserves_deletion_result_when_fresh_log_cannot_be_created(tmp_path, monkeypatch):
    import core.panic_cleanup as panic_cleanup
    from pathlib import Path

    target = tmp_path / "storage" / "data" / "neurovia.sqlite3"
    target.parent.mkdir(parents=True)
    target.write_text("database", encoding="utf-8")
    monkeypatch.setattr(panic_cleanup, "_wait_for_process_exit", lambda *_a, **_k: True)
    original_mkdir = Path.mkdir

    def fail_logs_mkdir(path, *args, **kwargs):
        if path == tmp_path / "logs":
            raise PermissionError("logs directory is unavailable")
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fail_logs_mkdir)
    result = cleanup_after_parent_exit(123, tmp_path, retry_delay=0)

    assert not target.exists()
    assert result["success"] is False
    assert result["removed"] == [{"path": "storage/data/neurovia.sqlite3", "size_bytes": len("database")}]
    assert result["fresh_log"] is None
    assert any(item["path"] == "logs/panic_cleanup.log" for item in result["failed"])
    from core.panic_cleanup import _format_telegram_report
    assert "Локальный журнал создать не удалось" in _format_telegram_report(result)


def test_cleanup_rejects_non_positive_retry_count(tmp_path):
    with pytest.raises(ValueError, match="retry_count"):
        cleanup_after_parent_exit(123, tmp_path, retry_count=0)


def test_cleanup_report_mentions_preserved_configuration_reports_temp_and_logs():
    from core.panic_cleanup import _format_telegram_report

    report = _format_telegram_report({
        "success": True,
        "removed": [
            {"path": "storage/reports/daily-2026-12-13.json", "size_bytes": 200},
            {"path": "temp/audio.ogg", "size_bytes": 300},
            {"path": "logs/app.log", "size_bytes": 400},
        ],
        "failed": [],
        "total_bytes_removed": 900,
        "fresh_log": "logs/panic_cleanup.log",
    })

    assert "Конфигурация (.env) сохранена" in report
    assert "Конфигурация и API-ключи (.env)" not in report
    assert "Архив ежедневных отчётов:</b> удалена" in report
    assert "Временные медиафайлы:</b> удалена" in report
    assert "Журналы:</b> удалена" in report
    assert "отзови их у соответствующих провайдеров" in report


def test_telegram_report_uses_inherited_environment_after_env_file_is_removed(monkeypatch, tmp_path):
    import core.panic_cleanup as panic_cleanup

    monkeypatch.setenv("CONTROL_BOT_TOKEN", "inherited-token")
    monkeypatch.setenv("ADMIN_CHAT_ID", "123")
    monkeypatch.setattr(panic_cleanup, "dotenv_values", lambda _path: {})
    monkeypatch.setattr(panic_cleanup.truststore, "SSLContext", lambda _protocol: object())

    class Response:
        status = 200
        def read(self):
            return b'{"ok": true}'
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False

    captured = {}
    def capture_request(request, *, timeout, context):
        captured["url"] = request.full_url
        return Response()

    monkeypatch.setattr(panic_cleanup.urllib.request, "urlopen", capture_request)

    assert panic_cleanup._send_telegram_report(tmp_path, "report") is True
    assert captured["url"].endswith("/botinherited-token/sendMessage")


def test_cleanup_ignores_missing_optional_directories(tmp_path):
    import core.panic_cleanup as panic_cleanup

    failed = []

    targets = panic_cleanup._cleanup_targets(tmp_path, failed)

    assert targets == []
    assert failed == []


def test_cleanup_records_permission_errors_while_walking_existing_directory(
    tmp_path, monkeypatch
):
    import core.panic_cleanup as panic_cleanup

    reports_dir = tmp_path / "storage" / "reports"
    reports_dir.mkdir(parents=True)
    from pathlib import Path

    permission_error = PermissionError(
        13, "access denied", str(reports_dir)
    )
    original_walk = panic_cleanup.os.walk

    def walk_with_permission_error(directory, *args, **kwargs):
        if Path(directory) == reports_dir:
            kwargs["onerror"](permission_error)
            return iter(())
        return original_walk(directory, *args, **kwargs)

    monkeypatch.setattr(panic_cleanup.os, "walk", walk_with_permission_error)
    failed = []

    panic_cleanup._cleanup_targets(tmp_path, failed)

    assert len(failed) == 1
    assert failed[0]["path"] == "storage/reports"
    assert failed[0]["error"].startswith("PermissionError:")



def test_cleanup_targets_never_include_env_and_collects_all_sqlite_files(tmp_path):
    import core.panic_cleanup as panic_cleanup

    env_file = tmp_path / ".env"
    env_file.write_text("TOKEN=keep", encoding="utf-8")
    data_dir = tmp_path / "storage" / "data"
    data_dir.mkdir(parents=True)
    database_files = [
        data_dir / "neurovia.sqlite3",
        data_dir / "music_cache.sqlite3-wal",
        data_dir / "custom.sqlite3.backup",
    ]
    for path in database_files:
        path.write_bytes(b"db")

    targets = panic_cleanup._cleanup_targets(tmp_path, [])

    assert env_file not in targets
    assert set(database_files).issubset(targets)


def test_cleanup_multi_pass_removes_available_files_and_reports_locked_file(
    tmp_path, monkeypatch
):
    import core.panic_cleanup as panic_cleanup

    data_dir = tmp_path / "storage" / "data"
    data_dir.mkdir(parents=True)
    blocked = data_dir / "blocked.sqlite3"
    available = data_dir / "available.sqlite3"
    blocked.write_bytes(b"blocked")
    available.write_bytes(b"available")
    monkeypatch.setattr(panic_cleanup, "_wait_for_process_exit", lambda *_a, **_k: True)
    original_remove = panic_cleanup._shred_and_remove
    attempts = {}

    def flaky_remove(path, callback=None):
        attempts[path] = attempts.get(path, 0) + 1
        if path == blocked and attempts[path] < 4:
            raise OSError("sharing violation")
        return original_remove(path, callback)

    monkeypatch.setattr(panic_cleanup, "_shred_and_remove", flaky_remove)
    sleeps = []
    real_time = panic_cleanup.time
    monkeypatch.setattr(
        panic_cleanup,
        "time",
        SimpleNamespace(
            sleep=lambda delay: sleeps.append(delay),
            perf_counter=real_time.perf_counter,
            monotonic=real_time.monotonic,
        ),
    )

    result = cleanup_after_parent_exit(123, tmp_path)

    assert result["success"] is True, result["failed"]
    assert not blocked.exists() and not available.exists()
    assert attempts[blocked] == 4
    assert sleeps == [0.5, 0.5, 0.5]


def test_cleanup_removes_empty_nested_directories_but_preserves_roots(tmp_path, monkeypatch):
    import core.panic_cleanup as panic_cleanup

    for relative in (
        "storage/reports/2026/12",
        "temp/nested/cache",
        "logs/rotated/old",
    ):
        (tmp_path / relative).mkdir(parents=True)
    monkeypatch.setattr(panic_cleanup, "_wait_for_process_exit", lambda *_a, **_k: True)

    result = cleanup_after_parent_exit(123, tmp_path)

    assert result["success"] is True, result["failed"]
    for relative in ("storage/reports", "temp", "logs"):
        assert (tmp_path / relative).is_dir()
    for relative in (
        "storage/reports/2026",
        "temp/nested",
        "logs/rotated",
    ):
        assert not (tmp_path / relative).exists()


def test_cleanup_clears_read_only_attribute_after_permission_error(tmp_path, monkeypatch):
    import core.panic_cleanup as panic_cleanup

    data_dir = tmp_path / "storage" / "data"
    data_dir.mkdir(parents=True)
    target = data_dir / "readonly.sqlite3"
    target.write_bytes(b"database")
    monkeypatch.setattr(panic_cleanup, "_wait_for_process_exit", lambda *_a, **_k: True)
    original_remove = panic_cleanup._shred_and_remove
    attempts = []

    def permission_once(path, callback=None):
        if not attempts:
            attempts.append(True)
            raise PermissionError("read-only")
        return original_remove(path, callback)

    monkeypatch.setattr(panic_cleanup, "_shred_and_remove", permission_once)
    chmod_calls = []
    original_chmod = panic_cleanup.os.chmod

    def capture_chmod(path, mode):
        chmod_calls.append((path, mode))
        return original_chmod(path, mode)

    monkeypatch.setattr(panic_cleanup.os, "chmod", capture_chmod)

    result = cleanup_after_parent_exit(123, tmp_path)

    assert result["success"] is True, result["failed"]
    assert not target.exists()
    assert chmod_calls and chmod_calls[0][0] == target


def test_orphan_process_cleanup_kills_only_project_processes(tmp_path, monkeypatch):
    import core.panic_cleanup as panic_cleanup

    class Process:
        def __init__(self, pid, name, exe, cmdline):
            self.pid = pid
            self.info = {"pid": pid, "name": name, "exe": exe, "cmdline": cmdline}
            self.killed = False
            self.wait_timeout = None

        def kill(self):
            self.killed = True

        def wait(self, timeout):
            self.wait_timeout = timeout

    owned = Process(
        10, "ffmpeg.exe", str(tmp_path / "bin" / "ffmpeg.exe"), []
    )
    external = Process(
        11, "node.exe", r"C:\\external\\node.exe", [r"C:\\external\\node.exe"]
    )
    monkeypatch.setattr(
        panic_cleanup.psutil,
        "process_iter",
        lambda _attrs: [owned, external],
    )
    failed = []

    terminated = panic_cleanup._terminate_orphaned_project_processes(tmp_path, failed)

    assert terminated == 1
    assert owned.killed is True
    assert owned.wait_timeout == 2.0
    assert external.killed is False
    assert failed == []
