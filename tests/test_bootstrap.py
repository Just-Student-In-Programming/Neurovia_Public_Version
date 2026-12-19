import os
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-api-key")

from core import bootstrap


def test_bootstrap_scrubs_lifecycle_credentials_before_external_program_checks(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(bootstrap.config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(bootstrap.config, "TEMP_DIR", tmp_path / "temp")
    pipe = r"\\.\pipe\bootstrap-lifecycle-test"
    authkey = "ab" * 32
    monkeypatch.setenv("NEUROVIA_LIFECYCLE_PIPE", pipe)
    monkeypatch.setenv("NEUROVIA_LIFECYCLE_AUTHKEY", authkey)

    def check_external_programs():
        assert "NEUROVIA_LIFECYCLE_PIPE" not in os.environ
        assert "NEUROVIA_LIFECYCLE_AUTHKEY" not in os.environ

    with patch.object(
        bootstrap,
        "_check_external_programs",
        side_effect=check_external_programs,
    ), patch.object(bootstrap, "create_bot", return_value=MagicMock()), patch.object(
        bootstrap, "Groq", return_value=MagicMock()
    ), patch.object(bootstrap, "UserRepository"), patch.object(
        bootstrap, "HistoryRepository"
    ), patch.object(bootstrap, "LyricsService"), patch.object(
        bootstrap, "MusicService"
    ) as music_service_class, patch.object(
        bootstrap, "DailyReportService"
    ) as daily_report_class, patch.object(
        bootstrap, "PendingActivityReportService"
    ) as pending_activity_report_class, patch.object(
        bootstrap, "register_handlers", return_value=MagicMock()
    ), patch.object(bootstrap, "AIService") as ai_service_class, patch.object(
        bootstrap, "Application"
    ) as application_class:
        bootstrap.create_application()

    assert application_class.call_args.kwargs["lifecycle_credentials"] == (
        pipe,
        authkey,
    )
    assert (
        application_class.call_args.kwargs["ai_service"]
        is ai_service_class.return_value
    )
    assert (
        application_class.call_args.kwargs["daily_report_service"]
        is daily_report_class.return_value
    )
    assert (
        application_class.call_args.kwargs["pending_activity_report_service"]
        is pending_activity_report_class.return_value
    )

    # Both executor-owning services and Application share one shutdown gate.
    supervisor = application_class.call_args.kwargs["task_supervisor"]
    assert music_service_class.call_args.kwargs["task_supervisor"] is supervisor
    assert ai_service_class.call_args.kwargs["task_supervisor"] is supervisor


def test_create_application_removes_stale_media_temp_files(tmp_path, monkeypatch):
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    stale_voice = temp_dir / "voice_old.ogg"
    stale_download = temp_dir / "dl_old.mp3"
    fresh_voice = temp_dir / "voice_fresh.ogg"
    unrelated = temp_dir / "other.cache"
    for path in (stale_voice, stale_download, fresh_voice, unrelated):
        path.write_bytes(b"test")
    old_timestamp = time.time() - 7200
    os.utime(stale_voice, (old_timestamp, old_timestamp))
    os.utime(stale_download, (old_timestamp, old_timestamp))

    monkeypatch.setattr(bootstrap.config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(bootstrap.config, "TEMP_DIR", temp_dir)

    with patch.object(bootstrap, "_check_external_programs"), patch.object(
        bootstrap, "create_bot", return_value=MagicMock()
    ), patch.object(bootstrap, "Groq", return_value=MagicMock()), patch.object(
        bootstrap, "UserRepository"
    ), patch.object(bootstrap, "HistoryRepository"), patch.object(
        bootstrap, "LyricsService"
    ), patch.object(bootstrap, "MusicService"), patch.object(
        bootstrap, "DailyReportService"
    ), patch.object(bootstrap, "PendingActivityReportService"), patch.object(
        bootstrap, "register_handlers", return_value=MagicMock()
    ), patch.object(bootstrap, "AIService"), patch.object(
        bootstrap, "Application"
    ):
        bootstrap.create_application()

    assert not stale_voice.exists()
    assert not stale_download.exists()
    assert fresh_voice.exists()
    assert unrelated.exists()


def test_temp_cleanup_ignores_files_locked_by_the_operating_system(tmp_path, monkeypatch):
    locked_file = tmp_path / "voice_locked.ogg"
    removable_file = tmp_path / "dl_stale.mp3"
    locked_file.write_bytes(b"locked")
    removable_file.write_bytes(b"stale")
    old_timestamp = time.time() - 7200
    os.utime(locked_file, (old_timestamp, old_timestamp))
    os.utime(removable_file, (old_timestamp, old_timestamp))

    original_unlink = Path.unlink

    def unlink_with_lock(path, *args, **kwargs):
        if path == locked_file:
            raise PermissionError("file is locked")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink_with_lock)

    removed = bootstrap._cleanup_stale_temp_files(tmp_path)

    assert removed == 1
    assert locked_file.exists()
    assert not removable_file.exists()


def test_create_application_closes_partial_services_when_registration_fails(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(bootstrap.config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(bootstrap.config, "TEMP_DIR", tmp_path / "temp")

    groq_client = MagicMock()
    music_service = MagicMock()
    expected_error = RuntimeError("handler registration failed")

    with patch.object(bootstrap, "_check_external_programs"), patch.object(
        bootstrap, "create_bot", return_value=MagicMock()
    ), patch.object(bootstrap, "Groq", return_value=groq_client), patch.object(
        bootstrap, "UserRepository"
    ), patch.object(bootstrap, "HistoryRepository"), patch.object(
        bootstrap, "LyricsService"
    ), patch.object(bootstrap, "MusicService", return_value=music_service), patch.object(
        bootstrap, "DailyReportService"
    ), patch.object(bootstrap, "AIService") as ai_service_class, patch.object(
        bootstrap, "register_handlers", side_effect=expected_error
    ):
        try:
            bootstrap.create_application()
        except RuntimeError as exc:
            assert exc is expected_error
        else:
            raise AssertionError("Expected application construction to fail")

    ai_service_class.return_value.shutdown.assert_called_once_with()
    music_service.shutdown.assert_called_once_with()
    groq_client.close.assert_called_once_with()
    assert (tmp_path / "data").is_dir()
    assert (tmp_path / "temp").is_dir()
