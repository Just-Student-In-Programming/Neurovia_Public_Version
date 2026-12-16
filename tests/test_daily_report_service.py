"""Regression tests for persistent daily report generation and delivery."""

import json
import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from core.timezone_config import BOT_TZ
from services.daily_report_service import DailyReportService
from storage.sqlite_metrics_store import SQLiteRuntimeMetricsStore
from storage.sqlite_user_store import SQLiteUserStore
from storage.sqlite_moderation_store import SQLiteModerationStore


class FakeBot:
    """Capture Telegram report sends and optionally fail document delivery."""

    def __init__(self, fail_document=False):
        self.messages = []
        self.documents = []
        self.fail_document = fail_document

    def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text, kwargs))
        return SimpleNamespace(text=text)

    def send_document(self, chat_id, document, **kwargs):
        if self.fail_document:
            raise OSError("network unavailable")
        self.documents.append((chat_id, document.read(), kwargs))
        return object()


def test_daily_report_store_migrates_existing_queue_schema(tmp_path):
    """Existing report queues gain the summary checkpoint without losing rows."""
    database = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE runtime_daily_reports (
                report_day TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'sending', 'sent')),
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                next_retry_at TEXT,
                sent_at TEXT,
                last_error TEXT
            )
            """
        )
        connection.execute(
            """
            INSERT INTO runtime_daily_reports (report_day, attempts)
            VALUES ('2026-12-12', 2)
            """
        )

    service = DailyReportService(
        bot=FakeBot(),
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
    )

    with service.store._connection() as connection:
        row = connection.execute(
            """
            SELECT report_day, attempts, summary_sent
            FROM runtime_daily_reports
            """
        ).fetchone()
    assert row["report_day"] == "2026-12-12"
    assert row["attempts"] == 2
    assert row["summary_sent"] == 0


def test_daily_report_excludes_zero_token_user_usage_and_models(tmp_path):
    database = tmp_path / "metrics.sqlite3"
    metrics = SQLiteRuntimeMetricsStore(database, daily_retention_days=90)
    metrics.record_usage(
        model="admin-model",
        prompt_tokens=60,
        completion_tokens=40,
        total_tokens=100,
        user_id=None,
        now=datetime(2026, 12, 12, 10, tzinfo=BOT_TZ),
        usage_type="admin_task",
        is_admin=True,
    )
    from storage.daily_report_store import SQLiteDailyReportStore

    report = SQLiteDailyReportStore(database, tmp_path / "reports").build_report("2026-12-12")

    assert report["groq"]["by_usage_type"] == {}
    assert report["groq"]["by_model"] == {}


def test_daily_report_sends_summary_and_json_document(tmp_path):
    """The report summary and the matching JSON document are both delivered."""
    database = tmp_path / "neurovia.sqlite3"
    metrics = SQLiteRuntimeMetricsStore(database, daily_retention_days=90)
    users = SQLiteUserStore(database)
    users.update(
        "123",
        lambda current: (
            {
                "first_seen": "2026-12-12 10:00:00",
                "last_seen": "2026-12-12 10:00:00",
                "start_count": 1,
            },
            None,
        ),
        source="tiktok",
    )
    metrics.record_user_request(123, datetime(2026, 12, 12, 10, tzinfo=BOT_TZ))
    metrics.record_request(
        is_error=False,
        user_id=123,
        now=datetime(2026, 12, 12, 10, tzinfo=BOT_TZ),
        feature="chat",
    )
    bot = FakeBot()
    service = DailyReportService(
        bot=bot,
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: datetime(2026, 12, 13, 0, 0, tzinfo=BOT_TZ),
    )

    assert service.run_pending() == 1
    assert len(bot.messages) == 1
    assert len(bot.documents) == 1
    payload = json.loads(bot.documents[0][1].decode("utf-8"))
    assert payload["date"] == "2026-12-12"
    assert payload["activity"]["requests"] == 1
    assert payload["activity"]["ai_requests"] == 1
    assert payload["activity"]["success"] == 1
    assert payload["activity"]["delegated"] == 0
    assert payload["acquisition"]["new_users_by_first_source"] == {"tiktok": 1}
    assert payload["product"]["ai_feature_usage"]["chat"] == {
        "requests": 1,
        "success": 1,
        "errors": 0,
        "unique_users": 1,
    }
    assert (tmp_path / "reports" / "daily-2026-12-12.json").is_file()


def test_daily_report_does_not_resend_summary_when_document_retry_succeeds(
    tmp_path,
):
    """A confirmed summary is not duplicated when only document delivery retries."""
    database = tmp_path / "neurovia.sqlite3"
    SQLiteRuntimeMetricsStore(database, daily_retention_days=90)
    bot = FakeBot(fail_document=True)
    now = [datetime(2026, 12, 13, 0, 0, tzinfo=BOT_TZ)]
    service = DailyReportService(
        bot=bot,
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: now[0],
    )

    assert service.run_pending() == 0
    assert len(bot.messages) == 1
    assert service.store.summary_sent("2026-12-12") is True

    bot.fail_document = False
    now[0] += timedelta(minutes=5)
    assert service.run_pending() == 1

    assert len(bot.messages) == 1
    assert len(bot.documents) == 1


def test_daily_report_preserves_summary_delivery_state_after_restart(tmp_path):
    """The summary checkpoint survives service recreation and process restart."""
    database = tmp_path / "neurovia.sqlite3"
    SQLiteRuntimeMetricsStore(database, daily_retention_days=90)
    bot = FakeBot(fail_document=True)
    now = [datetime(2026, 12, 13, 0, 0, tzinfo=BOT_TZ)]
    service = DailyReportService(
        bot=bot,
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: now[0],
    )

    assert service.run_pending() == 0
    assert service.store.summary_sent("2026-12-12") is True

    restarted = DailyReportService(
        bot=bot,
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: now[0],
    )
    bot.fail_document = False
    now[0] += timedelta(minutes=5)
    assert restarted.run_pending() == 1
    assert len(bot.messages) == 1
    assert len(bot.documents) == 1


def test_daily_report_retries_pair_after_document_failure(tmp_path):
    """A failed document keeps the day pending and schedules a five-minute retry."""
    database = tmp_path / "neurovia.sqlite3"
    SQLiteRuntimeMetricsStore(database, daily_retention_days=90)
    bot = FakeBot(fail_document=True)
    now = datetime(2026, 12, 13, 0, 0, tzinfo=BOT_TZ)
    service = DailyReportService(
        bot=bot,
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: now,
    )

    assert service.run_pending() == 0
    assert len(bot.messages) == 1
    assert not bot.documents
    with service.store._connection() as connection:
        row = connection.execute(
            "SELECT status, attempts, next_retry_at FROM runtime_daily_reports"
        ).fetchone()
    assert row["status"] == "pending"
    assert row["attempts"] == 1
    assert row["next_retry_at"] is not None
    assert (tmp_path / "reports" / "daily-2026-12-12.json").is_file()


def test_daily_report_with_ai_activity_and_no_incoming_requests_is_not_empty():
    """An accepted AI request must produce the full report even without request rows."""
    report = {
        "date": "2026-12-12",
        "activity": {
            "requests": 0,
            "ai_requests": 1,
            "unique_users": 0,
            "new_users": 0,
            "success": 1,
            "errors": 0,
            "delegated": 0,
        },
        "groq": {
            "tokens": 4,
            "prompt_tokens": 2,
            "completion_tokens": 2,
            "by_usage_type": {},
            "by_model": {},
        },
        "product": {"ai_feature_usage": {}, "feature_usage": {}},
        "acquisition": {"new_users_by_first_source": {}},
        "moderation": {
            "available": False,
            "mutes": 0,
            "blocks": 0,
            "spam_rejections": 0,
        },
        "admin": {},
    }

    message = DailyReportService._format_message(report)

    assert "За сутки обращений не было" not in message
    assert "Принято AI-запросов: <code>1</code>" in message


def test_empty_day_has_compact_no_activity_summary():
    """An empty day is represented by the required concise notification."""
    report = {
        "date": "2026-12-12",
        "activity": {
            "requests": 0,
            "unique_users": 0,
            "new_users": 0,
            "success": 0,
            "errors": 0,
        },
        "groq": {
            "tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "by_usage_type": {},
            "by_model": {},
        },
    }
    assert "За сутки обращений не было" in DailyReportService._format_message(report)


def test_first_source_is_not_backfilled_for_existing_users(tmp_path):
    """A later campaign start must not overwrite an unknown historical first touch."""
    database = tmp_path / "users.sqlite3"
    users = SQLiteUserStore(database)
    user = {
        "first_seen": "2026-12-10 10:00:00",
        "last_seen": "2026-12-10 10:00:00",
        "start_count": 1,
    }
    users.update("123", lambda current: (user, None))
    users.update("123", lambda current: (current, None), source="tiktok")

    with users._connection() as connection:
        row = connection.execute(
            "SELECT first_source, last_source FROM users WHERE user_id = ?",
            ("123",),
        ).fetchone()
    assert row["first_source"] is None
    assert row["last_source"] == "tiktok"


def test_daily_report_initializes_metrics_schema_before_first_user_request(tmp_path):
    """A fresh database can produce a zero-activity report during startup."""
    database = tmp_path / "fresh.sqlite3"
    bot = FakeBot()
    service = DailyReportService(
        bot=bot,
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: datetime(2026, 12, 13, 0, 0, tzinfo=BOT_TZ),
    )

    assert service.run_pending() == 1
    assert len(bot.messages) == 1
    assert len(bot.documents) == 1
    with service.store._connection() as connection:
        row = connection.execute(
            "SELECT requests FROM runtime_daily_stats WHERE day = ?",
            ("2026-12-12",),
        ).fetchone()
    assert row is None


def test_retry_reuses_persisted_snapshot_after_metric_retention_prunes_day(tmp_path):
    """Retries must not rebuild a pending report from already-pruned aggregates."""
    database = tmp_path / "neurovia.sqlite3"
    metrics = SQLiteRuntimeMetricsStore(database, daily_retention_days=90)
    metrics.record_user_request(123, datetime(2026, 12, 12, 10, tzinfo=BOT_TZ))
    metrics.record_request(
        is_error=False,
        user_id=123,
        now=datetime(2026, 12, 12, 10, tzinfo=BOT_TZ),
        feature="chat",
    )
    now = [datetime(2026, 12, 13, 0, 0, tzinfo=BOT_TZ)]
    bot = FakeBot(fail_document=True)
    service = DailyReportService(
        bot=bot,
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: now[0],
    )

    assert service.run_pending() == 0
    with service.store._connection(write=True) as connection:
        connection.execute(
            "DELETE FROM runtime_daily_stats WHERE day = ?",
            ("2026-12-12",),
        )

    bot.fail_document = False
    now[0] += timedelta(minutes=5)
    assert service.run_pending() == 1
    payload = json.loads(bot.documents[0][1].decode("utf-8"))
    assert payload["activity"]["requests"] == 1
    assert payload["product"]["ai_feature_usage"]["chat"]["success"] == 1


def test_metric_retention_preserves_days_with_pending_daily_reports(tmp_path):
    """Pending report days retain their source aggregates beyond normal retention."""
    database = tmp_path / "neurovia.sqlite3"
    metrics = SQLiteRuntimeMetricsStore(database, daily_retention_days=90)
    old_day = datetime(2026, 1, 1, 10, tzinfo=BOT_TZ)
    metrics.record_user_request(123, old_day)
    service = DailyReportService(
        bot=FakeBot(),
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: datetime(2026, 4, 15, 0, 0, tzinfo=BOT_TZ),
    )
    with service.store._connection(write=True) as connection:
        connection.execute(
            """
            INSERT INTO runtime_daily_reports (report_day, status)
            VALUES (?, 'pending')
            """,
            ("2026-01-01",),
        )

    metrics.record_user_request(
        456,
        datetime(2026, 4, 15, 1, tzinfo=BOT_TZ),
    )
    with service.store._connection() as connection:
        row = connection.execute(
            "SELECT requests FROM runtime_daily_stats WHERE day = ?",
            ("2026-01-01",),
        ).fetchone()
    assert row["requests"] == 1


def test_daily_report_includes_exact_moderation_counters(tmp_path):
    """The JSON snapshot exposes persisted daily moderation totals."""
    database = tmp_path / "neurovia.sqlite3"
    SQLiteRuntimeMetricsStore(database, daily_retention_days=90)
    moderation = SQLiteModerationStore(database)
    now = datetime(2026, 12, 12, 20, 30, tzinfo=BOT_TZ)
    for index in range(10):
        result = moderation.record_incoming_attempt(
            321,
            attempt_key=f"message:{index}",
            now=now,
        )
    assert result["status"] == "short_muted"
    moderation.record_rejection(
        654,
        category="text",
        reason="rate_limit",
        now=now,
    )
    moderation.set_blocked(987, True, admin_id=1, now=now)

    service = DailyReportService(
        bot=FakeBot(),
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: datetime(2026, 12, 13, 0, 0, tzinfo=BOT_TZ),
    )
    report, _ = service.store.load_or_create_report("2026-12-12")
    assert report["moderation"] == {
        "available": True,
        "mutes": 1,
        "blocks": 1,
        "spam_rejections": 1,
    }

def test_moderation_retention_preserves_pending_report_day(tmp_path):
    """Moderation aggregates survive 90-day pruning while delivery is pending."""
    database = tmp_path / "neurovia.sqlite3"
    moderation = SQLiteModerationStore(database)
    old_day = datetime(2026, 1, 1, 12, 0, tzinfo=BOT_TZ)
    moderation.set_blocked(987, True, admin_id=1, now=old_day)
    service = DailyReportService(
        bot=FakeBot(),
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: datetime(2026, 4, 15, 0, 0, tzinfo=BOT_TZ),
    )
    with service.store._connection(write=True) as connection:
        connection.execute(
            """
            INSERT INTO runtime_daily_reports (report_day, status)
            VALUES (?, 'pending')
            """,
            ("2026-01-01",),
        )

    moderation.prune_retention(
        now=datetime(2026, 4, 15, 0, 0, tzinfo=BOT_TZ)
    )
    with service.store._connection() as connection:
        row = connection.execute(
            "SELECT blocks FROM moderation_daily_stats WHERE day = ?",
            ("2026-01-01",),
        ).fetchone()
    assert row["blocks"] == 1


def test_backlog_starts_from_moderation_only_activity_day(tmp_path):
    """Moderation-only days are not skipped when the report worker was offline."""
    database = tmp_path / "neurovia.sqlite3"
    moderation = SQLiteModerationStore(database)
    moderation.set_blocked(
        987,
        True,
        admin_id=1,
        now=datetime(2026, 12, 10, 12, 0, tzinfo=BOT_TZ),
    )
    service = DailyReportService(
        bot=FakeBot(),
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: datetime(2026, 12, 13, 0, 0, tzinfo=BOT_TZ),
    )

    service.store.ensure_backlog(date(2026, 12, 13))
    with service.store._connection() as connection:
        days = [
            row["report_day"]
            for row in connection.execute(
                "SELECT report_day FROM runtime_daily_reports ORDER BY report_day"
            )
        ]
    assert days == ["2026-12-10", "2026-12-11", "2026-12-12"]


def test_daily_report_does_not_mark_none_document_response_as_sent(tmp_path):
    """A missing Telegram document confirmation keeps the report pending."""
    database = tmp_path / "neurovia.sqlite3"
    SQLiteRuntimeMetricsStore(database, daily_retention_days=90)
    bot = FakeBot()
    bot.send_document = lambda *_args, **_kwargs: None
    service = DailyReportService(
        bot=bot,
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: datetime(2026, 12, 13, 0, 0, tzinfo=BOT_TZ),
    )

    assert service.run_pending() == 0
    with service.store._connection() as connection:
        row = connection.execute(
            "SELECT status, attempts FROM runtime_daily_reports"
        ).fetchone()
    assert row["status"] == "pending"
    assert row["attempts"] == 1


def test_daily_report_formats_token_counts_with_spaces():
    """Token counts use Russian thousands separators in every report section."""
    report = {
        "date": "2026-12-12",
        "activity": {
            "requests": 1,
            "ai_requests": 1,
            "unique_users": 1,
            "new_users": 1,
            "success": 1,
            "errors": 0,
            "delegated": 0,
        },
        "groq": {
            "tokens": 39688,
            "prompt_tokens": 12345,
            "completion_tokens": 27343,
            "by_usage_type": {"chat": {"tokens": 39688}},
            "by_model": {"llama": 39688},
        },
        "product": {"ai_feature_usage": {}},
        "acquisition": {"new_users_by_first_source": {}},
        "moderation": {
            "available": True,
            "mutes": 0,
            "blocks": 0,
            "spam_rejections": 0,
        },
    }

    message = DailyReportService._format_message(report)

    assert "39 688" in message
    assert "12 345" in message
    assert "27 343" in message
    assert "39,688" not in message
    assert "12,345" not in message
    assert "27,343" not in message
    assert "Пользовательская активность" in message
    assert "Принято AI-запросов: <code>1</code>" in message


def test_daily_report_worker_waits_fifteen_seconds_past_midnight(tmp_path):
    """The worker leaves a short grace period for end-of-day DB transactions."""

    class StopAfterWait:
        def __init__(self):
            self.wait_seconds = None
            self.stopped = False

        def is_set(self):
            return self.stopped

        def wait(self, seconds):
            self.wait_seconds = seconds
            self.stopped = True

    now = datetime(2026, 12, 12, 23, 59, 59, tzinfo=BOT_TZ)
    service = DailyReportService(
        bot=FakeBot(),
        database_path=tmp_path / "unused.sqlite3",
        admin_chat_id=-100123,
        clock=lambda: now,
    )
    stop_event = StopAfterWait()
    service._stop_event = stop_event
    service.run_pending = lambda: 0

    service._run()

    assert stop_event.wait_seconds == 16.0


def test_daily_report_worker_honors_grace_after_five_minute_wait(tmp_path):
    """A capped retry wait must not trigger the report exactly at midnight."""

    class AdvancingStopEvent:
        def __init__(self, clock):
            self.clock = clock
            self.waits = []
            self.stopped = False

        def is_set(self):
            return self.stopped

        def wait(self, seconds):
            self.waits.append(seconds)
            self.clock[0] += timedelta(seconds=seconds)
            if len(self.waits) == 3:
                self.stopped = True

    clock = [datetime(2026, 12, 12, 23, 55, tzinfo=BOT_TZ)]
    service = DailyReportService(
        bot=FakeBot(),
        database_path=tmp_path / "unused.sqlite3",
        admin_chat_id=-100123,
        clock=lambda: clock[0],
    )
    stop_event = AdvancingStopEvent(clock)
    service._stop_event = stop_event
    pending_runs = []
    service.run_pending = lambda: pending_runs.append(clock[0])

    service._run()

    assert stop_event.waits == [300.0, 15.0, 300.0]
    assert len(pending_runs) == 2
    assert pending_runs[0] == datetime(2026, 12, 12, 23, 55, tzinfo=BOT_TZ)
    assert pending_runs[1] == datetime(2026, 12, 13, 0, 0, 15, tzinfo=BOT_TZ)



def test_daily_report_separates_admin_metrics_and_product_features(tmp_path, monkeypatch):
    import config
    from services.runtime_metrics import RuntimeMetrics

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({456}))
    monkeypatch.setattr(
        RuntimeMetrics, "_now",
        staticmethod(lambda: datetime(2026, 12, 12, 12, 0, tzinfo=BOT_TZ)),
    )
    database = tmp_path / "report-admin.sqlite3"
    metrics = RuntimeMetrics(database)
    moderation = SQLiteModerationStore(database)
    moderation.register_user_if_new(123)
    moderation.register_user_if_new(456)
    metrics.record_user_request(456)
    metrics.record_request("success", 456, feature="chat")
    metrics.record_feature_event("music_search", is_error=False, user_id=456)
    metrics.record_usage(
        "admin-model",
        {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        456,
        usage_type="text",
    )
    metrics.record_user_request(123)
    metrics.record_request("success", 123, feature="chat")
    metrics.record_feature_event("music_search", is_error=False, user_id=123)
    metrics.record_usage(
        "user-model",
        {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        123,
        usage_type="text",
    )

    with metrics.store._connection(write=True) as connection:
        connection.executemany(
            "INSERT INTO runtime_user_daily_stats (day, user_id) VALUES (?, ?)",
            [("2026-12-12", "456"), ("2026-12-12", "unknown")],
        )
    service = DailyReportService(
        bot=FakeBot(),
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
        clock=lambda: datetime(2026, 12, 13, 0, 0, tzinfo=BOT_TZ),
    )
    report, _ = service.store.load_or_create_report("2026-12-12")

    assert report["activity"]["unique_users"] == 1
    assert report["activity"]["requests"] == 1
    assert report["activity"]["ai_requests"] == 1
    assert report["groq"]["tokens"] == 4
    assert report["admin"]["requests"] == 1
    assert report["admin"]["ai_requests"] == 1
    assert report["admin"]["tokens"] == 7
    assert set(report["admin"]["feature_usage"]) == {"chat", "music_search"}
    assert set(report["product"]["ai_feature_usage"]) == {"chat"}
    assert set(report["product"]["feature_usage"]) == {"music_search"}
    message = service._format_message(report)
    assert "Активность администраторов" in message
    assert "Музыкальные и сервисные функции" in message


def test_monthly_user_queries_exclude_admins_before_pagination(tmp_path):
    from storage.sqlite_moderation_store import SQLiteModerationStore

    store = SQLiteModerationStore(tmp_path / "moderation.sqlite3")
    now = datetime(2026, 12, 12, 12, 0, tzinfo=BOT_TZ)
    for user_id in (101, 202, 303):
        store.register_user_if_new(user_id)
        store.record_user_event(user_id, now=now)

    assert store.count_monthly_users(
        days=30, now=now, exclude_user_ids={202}
    ) == 2
    users = store.list_monthly_users(
        limit=1, offset=0, days=30, now=now, exclude_user_ids={202}
    )
    assert len(users) == 1
    assert users[0]["user_id"] != 202


def test_daily_report_separates_admin_group_and_product_feature_metrics(
    tmp_path, monkeypatch,
):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({456}))
    database = tmp_path / "metrics.sqlite3"
    metrics = SQLiteRuntimeMetricsStore(database)
    now = datetime(2026, 12, 12, 12, 0, tzinfo=BOT_TZ)

    metrics.record_user_request(123, now)
    metrics.record_request(
        is_error=False, user_id=123, now=now, feature="chat",
    )
    metrics.record_feature_event(
        feature="lyrics", is_error=False, user_id=123, now=now,
    )
    metrics.record_feature_event(
        feature="music_recognize", is_error=False, user_id=123, now=now,
    )

    metrics.record_user_request(456, now, is_admin=True)
    metrics.record_request(
        is_error=False, user_id=456, now=now, feature="chat", is_admin=True,
    )
    metrics.record_feature_event(
        feature="lyrics", is_error=False, user_id=456, now=now, is_admin=True,
    )
    metrics.record_usage(
        model="model-a", prompt_tokens=5, completion_tokens=3, total_tokens=8,
        user_id=456, now=now, is_admin=True,
    )

    # Group requests remain in aggregate counters but have no synthetic user ID.
    metrics.record_user_request(None, now)
    metrics.record_usage(
        model="model-a", prompt_tokens=2, completion_tokens=1, total_tokens=3,
        user_id=None, now=now,
    )

    # Legacy releases could have written administrator IDs to user aggregates.
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO runtime_user_daily_stats (day, user_id) VALUES (?, ?)",
            ("2026-12-12", "456"),
        )

    service = DailyReportService(
        bot=FakeBot(),
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
    )
    report = service.store.build_report("2026-12-12")

    assert report["activity"]["requests"] == 2
    assert report["activity"]["unique_users"] == 1
    assert report["activity"]["tokens"] == 3
    assert report["admin"]["requests"] == 1
    assert report["admin"]["ai_requests"] == 1
    assert report["admin"]["tokens"] == 8
    assert report["product"]["ai_feature_usage"]["chat"]["unique_users"] == 1
    assert "lyrics" not in report["product"]["ai_feature_usage"]
    assert "music_recognize" not in report["product"]["ai_feature_usage"]
    assert report["product"]["feature_usage"]["lyrics"]["requests"] == 1
    assert report["product"]["feature_usage"]["music_recognize"]["requests"] == 1
    assert report["admin"]["feature_usage"]["lyrics"]["requests"] == 1

    message = DailyReportService._format_message(report)
    assert "Активность администраторов" in message
    assert "Запросов и действий: <code>1</code>" in message
    assert "Токенов Groq: <code>8</code>" in message


def test_admin_only_token_usage_is_excluded_from_user_report_sections(
    tmp_path, monkeypatch
):
    """Admin-only token activity leaves user usage/model sections empty."""
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({999}))
    database = tmp_path / "admin-only.sqlite3"
    metrics = SQLiteRuntimeMetricsStore(database, daily_retention_days=90)
    metrics.record_usage(
        model="admin-model",
        prompt_tokens=12,
        completion_tokens=8,
        total_tokens=20,
        user_id=999,
        now=datetime(2026, 12, 12, 10, tzinfo=BOT_TZ),
        usage_type="chat",
        include_user_stats=False,
        is_admin=True,
    )
    service = DailyReportService(
        bot=FakeBot(),
        database_path=database,
        admin_chat_id=-100123,
        reports_dir=tmp_path / "reports",
    )

    report = service.store.build_report("2026-12-12")
    message = service._format_message(report)

    assert report["groq"]["by_usage_type"] == {}
    assert report["groq"]["by_model"] == {}
    assert "<b>Типы операций · токены</b>\n• Нет данных" in message
    assert "<b>Модели · токены</b>\n• Нет данных" in message
    assert ": 0" not in message
