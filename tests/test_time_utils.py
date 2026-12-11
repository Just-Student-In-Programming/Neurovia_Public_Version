from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import core.time_utils as time_utils
from core.time_utils import (
    format_clock,
    format_log_short,
    format_log_timestamp,
    format_tg_datetime,
    now_local,
    to_local_datetime,
)


def use_moscow_timezone(monkeypatch):
    monkeypatch.setattr(time_utils, "BOT_TZ", ZoneInfo("Europe/Moscow"))
    monkeypatch.setattr(time_utils, "BOT_TIMEZONE_NAME", "Europe/Moscow")
    monkeypatch.setattr(time_utils, "BOT_TIMEZONE_LABEL", "МСК")


def test_utc_datetime_is_converted_to_configured_timezone(monkeypatch):
    use_moscow_timezone(monkeypatch)
    value = datetime(2026, 11, 25, 23, 8, 14, 312000, tzinfo=timezone.utc)
    assert format_tg_datetime(value) == "26.11.2026 02:08:14 МСК"
    assert format_clock(value) == "02:08 МСК"
    assert format_log_short(value) == "02:08 26.11"


def test_log_timestamp_has_single_iso_like_offset_format(monkeypatch):
    use_moscow_timezone(monkeypatch)
    value = datetime(2026, 11, 25, 23, 8, 14, 312000, tzinfo=timezone.utc).timestamp()
    assert format_log_timestamp(value) == "2026-11-26 02:08:14.312 +03:00"


def test_naive_iso_timestamp_is_treated_as_utc(monkeypatch):
    use_moscow_timezone(monkeypatch)
    parsed = to_local_datetime("2026-11-25T23:08:14")
    assert parsed.strftime("%Y-%m-%d %H:%M:%S %z") == "2026-11-26 02:08:14 +0300"


def test_timezone_label_tracks_selected_region_when_no_override(monkeypatch):
    monkeypatch.setattr(time_utils, "BOT_TZ", ZoneInfo("Europe/Berlin"))
    monkeypatch.setattr(time_utils, "BOT_TIMEZONE_NAME", "Europe/Berlin")
    monkeypatch.setattr(time_utils, "BOT_TIMEZONE_LABEL", "")
    value = datetime(2026, 11, 25, 23, 8, 14, tzinfo=timezone.utc)
    assert time_utils.format_clock(value) == "00:08 CET"


def test_now_local_is_timezone_aware(monkeypatch):
    use_moscow_timezone(monkeypatch)
    assert now_local().tzinfo is not None



def test_timezone_formatter_redacts_sensitive_log_values():
    import logging
    from core.time_utils import TimezoneFormatter

    record = logging.LogRecord(
        "control_manager", logging.INFO, __file__, 1,
        r"remote=8.8.8.8 token=abc123 path=C:\Users\Alice\Neurovia",
        (), None,
    )

    rendered = TimezoneFormatter("%(message)s").format(record)

    assert "8.8.8.8" not in rendered
    assert "abc123" not in rendered
    assert "Alice" not in rendered
    assert "[PUBLIC_IPV4_MASKED]" in rendered
    assert "[REDACTED]" in rendered
    assert "[USER_PATH_REDACTED]" in rendered
