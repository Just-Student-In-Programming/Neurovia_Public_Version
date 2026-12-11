import logging
import os

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from core.logging_setup import ConsoleFormatter, ContextualFormatter, UserEventFormatter, _structured_formatter


def make_record(name="core.bootstrap", message="startup complete"):
    return logging.LogRecord(name, logging.INFO, __file__, 1, message, (), None)


def test_console_startup_log_does_not_show_empty_request_context():
    record = make_record("neurovia.console.startup")
    output = ConsoleFormatter("[%(levelname)s] [%(name)s] %(message)s").format(record)
    assert output == "[STARTUP] [neurovia.console.startup] | startup complete"
    assert "trace=" not in output
    assert "chat=" not in output


def test_console_formatter_adds_ansi_colors_only_when_enabled():
    record = make_record("telegram.in", "update.received")
    record.trace_id = "a1b2c3d4"
    record.chat_id = "123"

    plain = ConsoleFormatter(
        "%(asctime)s | %(levelname)-5s | %(name)s",
        use_colors=False,
    ).format(record)
    colored = ConsoleFormatter(
        "%(asctime)s | %(levelname)-5s | %(name)s",
        use_colors=True,
    ).format(record)

    assert "\x1b[" not in plain
    assert "\x1b[32m" in colored
    assert "\x1b[36m" in colored
    assert "\x1b[2m" in colored
    assert colored.endswith("update.received")


def test_console_formatter_uses_distinct_warning_error_and_debug_colors():
    formatter = ConsoleFormatter(
        "%(asctime)s | %(levelname)-5s | %(name)s",
        use_colors=True,
    )

    warning = make_record("worker", "warning")
    warning.levelno = logging.WARNING
    warning.levelname = "WARNING"
    error = make_record("worker", "error")
    error.levelno = logging.ERROR
    error.levelname = "ERROR"
    debug = make_record("worker", "debug")
    debug.levelno = logging.DEBUG
    debug.levelname = "DEBUG"

    assert "\x1b[33m" in formatter.format(warning)
    assert "\x1b[31m" in formatter.format(error)
    assert "\x1b[2m\x1b[36m" in formatter.format(debug)


def test_developer_log_adds_context_only_when_present():
    formatter = _structured_formatter()
    record = make_record()
    assert "\\x1b[" not in formatter.format(record)
    record = make_record()
    assert "trace=" not in formatter.format(record)
    record.trace_id = "a1b2c3d4"
    record.chat_id = "123"
    record.user_id = "456"
    record.session_id = "music-7"
    output = formatter.format(record)
    assert " | trace=a1b2c3d4 | chat=123 | user=456 | session=music-7 | " in output


def test_user_log_uses_event_label_and_request_context():
    record = make_record(message="Пользователь запросил поиск музыки")
    record.trace_id = "a1b2c3d4"
    record.chat_id = "123"
    record.user_id = "456"
    record.session_id = "-"
    output = UserEventFormatter("[%(levelname)s] %(message)s").format(record)
    assert " | EVENT | trace=a1b2c3d4 | Пользователь запросил поиск музыки" in output
    assert "session=" not in output


def test_console_request_context_shows_only_trace_and_chat():
    record = make_record("telegram.in", "update.received")
    record.trace_id = "a1b2c3d4"
    record.chat_id = "123"
    record.user_id = "456"
    record.session_id = "music-7"
    output = ConsoleFormatter("%(message)s").format(record)
    assert output == "trace=a1b2c3d4 | chat=123 | update.received"
    assert "user=" not in output
    assert "session=" not in output


def test_personal_chat_does_not_repeat_user_id():
    record = make_record()
    record.trace_id = "a1b2c3d4"
    record.chat_id = "123"
    record.user_id = "123"
    record.session_id = "music-7"
    output = _structured_formatter().format(record)
    assert " | trace=a1b2c3d4 | chat=123 | session=music-7 | " in output


def test_group_chat_keeps_distinct_user_id():
    record = make_record()
    record.trace_id = "a1b2c3d4"
    record.chat_id = "-100987"
    record.user_id = "456"
    record.session_id = "music-7"
    output = _structured_formatter().format(record)
    assert " | trace=a1b2c3d4 | chat=-100987 | user=456 | session=music-7 | " in output




def test_developer_formatter_does_not_repeat_chat_id_already_in_message():
    record = make_record(message="guard.rejected | Чат: 123, причина: rate_limit")
    record.trace_id = "a1b2c3d4"
    record.chat_id = "123"

    output = _structured_formatter().format(record)

    assert output.count("123") == 1
    assert "trace=a1b2c3d4" in output
    assert "chat=123" in output


def test_developer_formatter_normalizes_legacy_message_and_chat_fields():
    record = make_record(
        message="[message_id: 416] message_id: 417 Чат: 123"
    )
    record.chat_id = "123"

    output = _structured_formatter().format(record)

    assert "msg=416" in output
    assert "msg=417" in output
    assert "chat=123" in output
    assert output.count("chat=123") == 1
    assert "message_id" not in output
    assert "[message_id" not in output


def test_user_formatter_places_trace_before_incoming_fields():
    record = make_record(
        message='IN | chat=123 | user=@alice | msg=42 | type=text | text="Привет"'
    )
    record.trace_id = "a1b2c3d4"

    output = UserEventFormatter("%(asctime)s").format(record)

    assert " | IN | trace=a1b2c3d4 | chat=123 | user=@alice | msg=42 | type=text" in output

def test_user_formatter_formats_outgoing_reply_once():
    record = make_record(
        message='OUT | chat=123 | role=friend | msg=419 | parts=1 | latency_ms=1540 | text="Жиза. 😂"'
    )
    record.trace_id = "25f4fed6"

    output = UserEventFormatter("%(asctime)s").format(record)

    assert " | OUT | trace=25f4fed6 | chat=123 | role=friend | msg=419" in output
    assert output.count("chat=123") == 1
    assert output.count("Жиза. 😂") == 1


def test_developer_formatter_keeps_exception_without_repeating_message():
    import sys

    record = make_record(message="request.failed | Чат: 123")
    record.trace_id = "25f4fed6"
    record.chat_id = "123"
    try:
        raise ValueError("provider unavailable")
    except ValueError:
        record.exc_info = sys.exc_info()

    output = _structured_formatter().format(record)

    assert output.count("request.failed") == 1
    assert output.count("chat=123") == 1
    assert "Чат: 123" not in output
    assert "Traceback" in output
    assert "ValueError: provider unavailable" in output


def test_formatter_uses_configured_timezone_timestamp_format(monkeypatch):
    from zoneinfo import ZoneInfo
    import core.time_utils as time_utils
    from core.logging_setup import ContextualFormatter

    monkeypatch.setattr(time_utils, "BOT_TZ", ZoneInfo("Europe/Moscow"))
    record = make_record()
    record.created = 1795648094.312
    output = ContextualFormatter("%(asctime)s %(message)s").format(record)
    assert output.startswith("2026-11-26 02:08:14.312 +03:00 | startup complete")


def test_formatter_escapes_multiline_messages():
    record = make_record(message="first line" + chr(10) + "second line")
    output = _structured_formatter().format(record)
    escaped_newline = chr(92) + "n"
    assert escaped_newline in output
    assert output.count(escaped_newline) == 1



def test_file_formatter_redacts_public_ips_credentials_and_user_paths():
    record = make_record(
        message=r"remote=8.8.8.8 token=abc123 path=C:\Users\Alice\Neurovia"
    )

    output = ContextualFormatter("%(message)s").format(record)

    assert "8.8.8.8" not in output
    assert "abc123" not in output
    assert "Alice" not in output
    assert "[PUBLIC_IPV4_MASKED]" in output
    assert "[REDACTED]" in output
    assert "[USER_PATH_REDACTED]" in output



def test_daily_file_handler_rotates_at_size_limit(tmp_path, monkeypatch):
    from datetime import datetime
    import core.logging_setup as logging_setup

    monkeypatch.setattr(logging_setup.config, "LOG_DIR", tmp_path)
    monkeypatch.setattr(logging_setup, "MAX_LOG_FILE_BYTES", 100)
    monkeypatch.setattr(logging_setup, "MAX_LOG_RECORD_BYTES", 80)
    monkeypatch.setattr(logging_setup, "LOG_BACKUP_COUNT", 2)
    monkeypatch.setattr(
        logging_setup,
        "now_local",
        lambda: datetime(2026, 11, 25, 12, 0, 0),
    )

    handler = logging_setup.DateBasedFileHandler("developer")
    handler.setFormatter(logging.Formatter("%(message)s"))
    for index in range(8):
        record = logging.LogRecord(
            "test",
            logging.INFO,
            __file__,
            1,
            f"record-{index}-" + ("x" * 40),
            (),
            None,
        )
        handler.emit(record)
    handler.close()

    files = list(tmp_path.glob("developer-2026-11-25*.log"))
    assert len(files) == 3
    assert all(path.stat().st_size <= 100 for path in files)


def test_daily_file_handler_truncates_oversized_single_record(tmp_path, monkeypatch):
    from datetime import datetime
    import core.logging_setup as logging_setup

    monkeypatch.setattr(logging_setup.config, "LOG_DIR", tmp_path)
    monkeypatch.setattr(logging_setup, "MAX_LOG_FILE_BYTES", 100)
    monkeypatch.setattr(logging_setup, "MAX_LOG_RECORD_BYTES", 80)
    monkeypatch.setattr(
        logging_setup,
        "now_local",
        lambda: datetime(2026, 11, 25, 12, 0, 0),
    )

    handler = logging_setup.DateBasedFileHandler("user")
    handler.setFormatter(logging.Formatter("%(message)s"))
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "x" * 500, (), None)
    handler.emit(record)
    handler.close()

    path = tmp_path / "user-2026-11-25.log"
    assert path.stat().st_size <= 100
    assert "[record truncated]" in path.read_text(encoding="utf-8")



def test_user_formatter_preserves_neutral_error_event_label():
    record = make_record(
        message="ERROR | chat=123 | user_id=456 | event=outgoing_delivery_failed"
    )
    record.levelno = logging.ERROR
    record.levelname = "ERROR"
    record.trace_id = "a1b2c3d4"

    output = UserEventFormatter("%(asctime)s").format(record)

    assert " | ERROR | trace=a1b2c3d4 | chat=123 | user_id=456" in output
    assert "event=outgoing_delivery_failed" in output
    assert "Bad Request" not in output
    assert "message is too long" not in output


def test_formatter_redacts_telegram_token_from_exception_traceback():
    import sys
    import requests

    token = "9237653525:AAGOA3C3mp4ZHQGWkAFfJuCesfBZA74GHc"
    record = make_record(message="telegram.request.failed")
    try:
        raise requests.exceptions.ConnectTimeout(
            f"HTTPSConnectionPool(url='/bot{token}/getMe')"
        )
    except Exception:
        record.exc_info = sys.exc_info()

    output = _structured_formatter().format(record)

    assert token not in output
    assert "bot***:REDACTED" in output
