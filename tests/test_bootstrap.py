import os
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
    ), patch.object(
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
