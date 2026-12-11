import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from security.audit.security_logger import SecurityLogger


def test_writes_structured_event_and_filters_private_metadata(tmp_path):
    logger = SecurityLogger(tmp_path)
    event_id = logger.record(
        category="REQUEST",
        severity="WARNING",
        source="request_guard",
        description="Request rejected",
        outcome="DENIED",
        actor_id=123,
        metadata={
            "reason": "rate_limit",
            "content_length": 25,
            "message_text": "private user text",
            "api_key": "must-not-be-written",
        },
    )

    files = list((tmp_path / "security").glob("security-*.jsonl"))
    assert len(files) == 1
    serialized = files[0].read_text(encoding="utf-8")
    event = json.loads(serialized)

    assert event["event_id"] == event_id
    assert event["actor_id"] == "123"
    assert event["metadata"] == {
        "reason": "rate_limit",
        "content_length": 25,
    }
    assert "private user text" not in serialized
    assert "must-not-be-written" not in serialized


def test_reads_recent_events_with_category_and_severity_filters(tmp_path):
    logger = SecurityLogger(tmp_path)
    logger.record(
        category="NETWORK",
        severity="INFO",
        source="worker",
        description="New connection",
        outcome="DETECTED",
    )
    logger.record(
        category="FIREWALL",
        severity="WARNING",
        source="worker",
        description="Firewall changed",
        outcome="DETECTED",
    )
    logger.record(
        category="ACCESS",
        severity="ERROR",
        source="admin",
        description="Access denied",
        outcome="DENIED",
    )

    network = logger.read_recent(category="NETWORK")
    warnings = logger.read_recent(minimum_severity="WARNING")
    recent = logger.read_recent(limit=2)

    assert [event["description"] for event in network] == ["New connection"]
    assert {event["category"] for event in warnings} == {"FIREWALL", "ACCESS"}
    assert len(recent) == 2
    assert recent[0]["description"] == "Access denied"


def test_rejects_invalid_filters_and_caps_limit(tmp_path):
    logger = SecurityLogger(tmp_path)

    with pytest.raises(ValueError):
        logger.read_recent(category="NOT_A_CATEGORY")
    with pytest.raises(ValueError):
        logger.read_recent(minimum_severity="DEBUG")
    assert logger.read_recent(limit=1000) == []


def test_retention_removes_only_security_logs_older_than_30_days(tmp_path):
    logger = SecurityLogger(tmp_path)
    folder = tmp_path / "security"
    folder.mkdir()
    old = folder / "security-2020-01-01.jsonl"
    recent = folder / f"security-{(date.today() - timedelta(days=5)).isoformat()}.jsonl"
    unrelated = folder / "other-2020-01-01.jsonl"
    old.write_text("{}\n", encoding="utf-8")
    recent.write_text("{}\n", encoding="utf-8")
    unrelated.write_text("{}\n", encoding="utf-8")

    logger._cleanup_old_logs(date.today())

    assert not old.exists()
    assert recent.exists()
    assert unrelated.exists()


def test_rejects_unknown_event_category(tmp_path):
    logger = SecurityLogger(tmp_path)

    with pytest.raises(ValueError):
        logger.record(
            category="UNKNOWN",
            severity="INFO",
            source="test",
            description="test",
            outcome="COMPLETED",
        )


def test_security_log_filename_uses_configured_timezone(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo
    import security.audit.security_logger as security_logger_module

    monkeypatch.setattr(security_logger_module, "BOT_TZ", ZoneInfo("Europe/Moscow"))

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 2, 22, 30, tzinfo=timezone.utc)

    monkeypatch.setattr(security_logger_module, "datetime", FixedDateTime)
    logger = SecurityLogger(tmp_path)

    logger.record(
        category="SYSTEM",
        severity="INFO",
        source="test",
        description="timezone boundary",
        outcome="COMPLETED",
    )

    assert (tmp_path / "security" / "security-2026-12-03.jsonl").exists()
