from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch
import sqlite3

from handlers.common import log_incoming, record_user_callback
from services.runtime_metrics import RuntimeMetrics


def test_runtime_metrics_tracks_incoming_requests_outcomes_and_per_user_tokens(tmp_path):
    metrics = RuntimeMetrics(tmp_path / "metrics.sqlite3")
    metrics.record_user_request(123)
    metrics.record_request("success", 123)
    metrics.record_user_request(456)
    metrics.record_request("failed", 456)
    metrics.record_usage("model-a", {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}, 123, usage_type="text")
    metrics.record_usage("model-a", {"prompt_tokens": 20, "completion_tokens": 7, "total_tokens": 27}, 456, usage_type="voice")

    snapshot = metrics.snapshot()
    assert snapshot["last_24h"]["requests"] == 2
    assert snapshot["last_24h"]["success"] == 1
    assert snapshot["last_24h"]["errors"] == 1
    assert snapshot["today"]["requests"] == 2
    assert snapshot["today"]["success"] == 1
    assert snapshot["today"]["errors"] == 1
    assert snapshot["users_month"]["123"]["requests"] == 1
    assert snapshot["users_month"]["456"]["requests"] == 1
    assert snapshot["today"]["tokens"] == 42
    assert snapshot["users_month"]["123"]["tokens"] == 15
    assert snapshot["users_month"]["456"]["prompt_tokens"] == 20
    assert snapshot["models_month"]["model-a"] == 42
    assert snapshot["users_month"]["123"]["models"]["model-a"] == 15
    assert snapshot["usage_types_today"]["text"]["tokens"] == 15
    assert snapshot["usage_types_today"]["voice"]["tokens"] == 27
    assert snapshot["usage_types_month"]["voice"]["prompt_tokens"] == 20


def test_admin_activity_is_excluded_from_user_metrics_but_ai_usage_stays_aggregated(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({456}))
    database_path = tmp_path / "metrics.sqlite3"
    metrics = RuntimeMetrics(database_path)

    metrics.record_user_request(456)
    metrics.record_request("success", 456)
    metrics.record_usage(
        "model-a",
        {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        456,
    )

    metrics.record_user_request(123)
    metrics.record_request("success", 123)
    metrics.record_usage(
        "model-a",
        {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        123,
    )

    snapshot = metrics.snapshot()
    assert snapshot["today"]["requests"] == 1
    assert snapshot["today"]["success"] == 1
    assert snapshot["today"]["tokens"] == 20
    assert "456" not in snapshot["users_month"]
    assert snapshot["users_month"]["123"]["requests"] == 1
    assert snapshot["users_month"]["123"]["tokens"] == 5
    assert snapshot["user_stats_exclude_admins"] is True

    with sqlite3.connect(database_path) as connection:
        user_ids = {
            row[0]
            for row in connection.execute(
                "SELECT user_id FROM runtime_request_events WHERE user_id IS NOT NULL"
            )
        }
        daily_user_ids = {
            row[0]
            for row in connection.execute(
                "SELECT user_id FROM runtime_user_daily_stats"
            )
        }
    assert user_ids == {"123"}
    assert daily_user_ids == {"123"}


def test_runtime_metrics_counts_incoming_requests_without_ai_completion(tmp_path):
    metrics = RuntimeMetrics(tmp_path / "metrics.sqlite3")
    metrics.record_user_request(123)
    metrics.record_user_request(123)

    snapshot = metrics.snapshot()
    assert snapshot["today"]["requests"] == 2
    assert snapshot["last_24h"]["requests"] == 2
    assert snapshot["today"]["success"] == 0
    assert snapshot["today"]["errors"] == 0
    assert snapshot["users_month"]["123"]["requests"] == 2


def test_ai_outcomes_are_separate_from_user_activity_and_delegation(tmp_path):
    metrics = RuntimeMetrics(tmp_path / "metrics.sqlite3")
    metrics.record_user_request(123)
    metrics.record_request("success", 123, feature="chat")
    metrics.record_user_request(123)
    metrics.record_request("music_search_started", 123, feature="chat")
    metrics.record_user_request(123)
    metrics.record_request("unexpected_status", 123, feature="chat")

    with sqlite3.connect(metrics.store.database_path) as connection:
        row = connection.execute(
            "SELECT requests, ai_requests, success, errors, delegated "
            "FROM runtime_daily_stats"
        ).fetchone()
        feature = connection.execute(
            "SELECT requests, success, errors FROM runtime_feature_daily_stats "
            "WHERE feature = 'chat'"
        ).fetchone()

    assert row == (3, 3, 1, 1, 1)
    assert feature == (2, 1, 1)


def test_runtime_metrics_migrates_existing_daily_stats_schema(tmp_path):
    database = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE runtime_daily_stats (
                day TEXT PRIMARY KEY,
                requests INTEGER NOT NULL DEFAULT 0,
                success INTEGER NOT NULL DEFAULT 0,
                errors INTEGER NOT NULL DEFAULT 0,
                tokens INTEGER NOT NULL DEFAULT 0,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0
            )
            """
        )

    RuntimeMetrics(database)

    with sqlite3.connect(database) as connection:
        columns = {
            row[1] for row in connection.execute(
                "PRAGMA table_info(runtime_daily_stats)"
            )
        }
    assert {
        "ai_requests", "delegated", "admin_requests", "admin_ai_requests",
        "admin_tokens", "admin_prompt_tokens", "admin_completion_tokens",
    }.issubset(columns)


def test_log_incoming_records_user_request_once_at_shared_entry_point():
    metrics = Mock()
    message = SimpleNamespace(
        from_user=SimpleNamespace(
            id=123,
            first_name="Test",
            last_name=None,
            username="tester",
        ),
        message_id=10,
        date=None,
    )

    with patch("handlers.common.get_runtime_metrics", return_value=metrics):
        log_incoming(message, "текст")

    metrics.record_user_request.assert_called_once_with(123)


def test_record_user_callback_uses_the_shared_activity_counter():
    metrics = Mock()
    call = SimpleNamespace(from_user=SimpleNamespace(id=456))

    with patch("handlers.common.get_runtime_metrics", return_value=metrics):
        record_user_callback(call)

    metrics.record_user_request.assert_called_once_with(456)


def test_runtime_metrics_supports_legacy_path_keyword(tmp_path):
    metrics = RuntimeMetrics(path=tmp_path / "legacy-argument.sqlite3")
    metrics.record_user_request(123)

    assert metrics.snapshot()["today"]["requests"] == 1


def test_runtime_metrics_rejects_two_database_path_arguments(tmp_path):
    import pytest

    with pytest.raises(ValueError, match="только один параметр"):
        RuntimeMetrics(
            database_path=tmp_path / "one.sqlite3",
            path=tmp_path / "two.sqlite3",
        )


def test_runtime_metrics_keeps_latest_groq_rate_limit_headers(tmp_path):
    metrics = RuntimeMetrics(tmp_path / "metrics.sqlite3")
    metrics.record_rate_limits({
        "x-ratelimit-remaining-requests": "900",
        "x-ratelimit-remaining-tokens": "12000",
        "authorization": "must-not-be-stored",
    })
    limits = metrics.snapshot()["rate_limits"]
    assert limits["x-ratelimit-remaining-requests"] == "900"
    assert limits["x-ratelimit-remaining-tokens"] == "12000"
    assert "authorization" not in limits


def test_runtime_metrics_persists_bounded_llm_latency_and_safe_error_metadata(tmp_path):
    metrics = RuntimeMetrics(tmp_path / "metrics.sqlite3")
    for value in range(1, 61):
        metrics.record_llm_latency(value * 100)

    class RateLimitError(Exception):
        status_code = 429

    metrics.record_llm_error("model-z", RateLimitError("private response body"))

    latency = metrics.snapshot()["llm_latency"]
    assert latency["sample_count"] == 50
    assert latency["avg_ms"] == 3550
    assert latency["p95_ms"] == 5800
    assert latency["last_error"]["model"] == "model-z"
    assert latency["last_error"]["error_type"] == "RateLimitError"
    assert latency["last_error"]["status_code"] == 429
    assert "private response body" not in str(latency)


def test_runtime_metrics_persists_latest_response_timestamp_and_duration(tmp_path):
    metrics = RuntimeMetrics(tmp_path / "metrics.sqlite3")
    metrics.record_llm_response(524.6)

    latency = metrics.snapshot()["llm_latency"]
    assert latency["last_response_at"]
    assert latency["last_response_latency_ms"] == 524.6


def test_runtime_metrics_starts_clean_without_reading_legacy_json(tmp_path):
    legacy_path = tmp_path / "runtime_metrics.json"
    legacy_content = '{"days":{"2026-11-27":{"requests":900}}}'
    legacy_path.write_text(legacy_content, encoding="utf-8")

    metrics = RuntimeMetrics(tmp_path / "metrics.sqlite3")
    metrics.record_user_request(123)

    assert metrics.snapshot()["today"]["requests"] == 1
    assert legacy_path.read_text(encoding="utf-8") == legacy_content


def test_runtime_metrics_uses_relational_sqlite_tables(tmp_path):
    database_path = tmp_path / "metrics.sqlite3"
    metrics = RuntimeMetrics(database_path)
    metrics.record_user_request(123)
    metrics.record_usage(
        "model-a",
        {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        123,
    )

    with sqlite3.connect(database_path) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }

    assert {
        "runtime_daily_stats",
        "runtime_user_daily_stats",
        "runtime_model_daily_stats",
        "runtime_user_model_daily_stats",
        "runtime_request_events",
        "runtime_usage_type_daily_stats",
    }.issubset(tables)


def test_runtime_metrics_updates_are_safe_across_instances_and_threads(tmp_path):
    database_path = tmp_path / "metrics.sqlite3"
    metrics_a = RuntimeMetrics(database_path)
    metrics_b = RuntimeMetrics(database_path)

    def record(index):
        (metrics_a if index % 2 else metrics_b).record_user_request(123)

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(record, range(40)))

    snapshot = metrics_a.snapshot()
    assert snapshot["today"]["requests"] == 40
    assert snapshot["users_month"]["123"]["requests"] == 40
    assert snapshot["last_24h"]["requests"] == 40


def test_boolean_user_identity_is_not_recorded_as_telegram_user_one(tmp_path):
    from services.runtime_metrics import current_user_id, reset_current_user, set_current_user

    token = set_current_user(True)
    try:
        assert current_user_id() is None
    finally:
        reset_current_user(token)

    metrics = RuntimeMetrics(tmp_path / "metrics.sqlite3")
    metrics.record_usage(
        "model-a",
        {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        True,
    )

    snapshot = metrics.snapshot()
    assert "1" not in snapshot["users_month"]
    assert "unknown" not in snapshot["users_month"]
    assert snapshot["today"]["tokens"] == 5


def test_runtime_metric_calendar_day_uses_configured_timezone(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    import storage.sqlite_metrics_store as metrics_store_module

    monkeypatch.setattr(metrics_store_module, "BOT_TZ", ZoneInfo("Europe/Moscow"))
    store = metrics_store_module.SQLiteRuntimeMetricsStore(tmp_path / "metrics.sqlite3")
    instant = datetime(2026, 12, 2, 22, 30, tzinfo=timezone.utc)

    store.record_user_request(123, instant)
    snapshot = store.snapshot(instant)

    # 22:30 UTC is 01:30 on the next day in the default Europe/Moscow zone.
    assert snapshot["today"]["requests"] == 1


def test_runtime_metrics_records_product_feature_outcomes_separately(tmp_path):
    """Music outcomes are tracked without double-counting global AI requests."""
    metrics = RuntimeMetrics(tmp_path / "metrics.sqlite3")
    metrics.record_feature_event(
        "music_download",
        is_error=False,
        user_id=123,
    )
    metrics.record_feature_event(
        "music_download",
        is_error=True,
        user_id=123,
    )

    with sqlite3.connect(metrics.store.database_path) as connection:
        overall = connection.execute(
            "SELECT requests FROM runtime_daily_stats"
        ).fetchone()[0]
        feature = connection.execute(
            """
            SELECT requests, success, errors FROM runtime_feature_daily_stats
            WHERE feature = ?
            """,
            ("music_download",),
        ).fetchone()
        unique_users = connection.execute(
            """
            SELECT COUNT(*) FROM runtime_feature_user_daily_stats
            WHERE feature = ?
            """,
            ("music_download",),
        ).fetchone()[0]
    assert overall == 0
    assert feature == (2, 1, 1)
    assert unique_users == 1



def test_admin_metrics_are_separated_and_do_not_create_user_rows(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({456}))
    metrics = RuntimeMetrics(tmp_path / "admin-metrics.sqlite3")
    metrics.record_user_request(456)
    metrics.record_request("success", 456, feature="chat")
    metrics.record_feature_event("music_search", is_error=False, user_id=456)
    metrics.record_usage(
        "model-admin",
        {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        456,
        usage_type="text",
    )

    with sqlite3.connect(metrics.store.database_path) as connection:
        daily = connection.execute(
            "SELECT requests, ai_requests, tokens, admin_requests, "
            "admin_ai_requests, admin_tokens FROM runtime_daily_stats"
        ).fetchone()
        users = connection.execute(
            "SELECT COUNT(*) FROM runtime_user_daily_stats"
        ).fetchone()[0]
        features = connection.execute(
            "SELECT feature, requests, admin_requests FROM runtime_feature_daily_stats "
            "ORDER BY feature"
        ).fetchall()

    assert daily == (0, 0, 0, 1, 1, 10)
    snapshot = metrics.snapshot()
    assert snapshot["today"]["admin_requests"] == 1
    assert snapshot["month"]["admin_requests"] == 1
    assert users == 0
    assert features == [("chat", 0, 1), ("music_search", 0, 1)]


def test_anonymous_metrics_do_not_create_synthetic_user_rows(tmp_path):
    metrics = RuntimeMetrics(tmp_path / "anonymous-metrics.sqlite3")
    metrics.record_user_request(None)
    metrics.record_request("success", None, feature="chat")
    metrics.record_usage(
        "model-a",
        {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
        None,
    )

    with sqlite3.connect(metrics.store.database_path) as connection:
        daily = connection.execute(
            "SELECT requests, ai_requests, tokens FROM runtime_daily_stats"
        ).fetchone()
        users = connection.execute(
            "SELECT COUNT(*) FROM runtime_user_daily_stats"
        ).fetchone()[0]
        feature_users = connection.execute(
            "SELECT COUNT(*) FROM runtime_feature_user_daily_stats"
        ).fetchone()[0]

    assert daily == (1, 1, 6)
    assert users == 0
    assert feature_users == 0


def test_admin_feature_actions_and_anonymous_group_usage_stay_out_of_user_tables(
    tmp_path, monkeypatch,
):
    import config
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({456}))
    database = tmp_path / "metrics.sqlite3"
    metrics = RuntimeMetrics(database)
    metrics.record_user_request(456)
    metrics.record_feature_event("lyrics", is_error=False, user_id=456)
    metrics.record_user_request(None)
    metrics.record_usage(
        "model-a",
        {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
        None,
    )

    with sqlite3.connect(database) as connection:
        daily = connection.execute(
            "SELECT requests, admin_requests, tokens, admin_tokens FROM runtime_daily_stats"
        ).fetchone()
        user_rows = connection.execute(
            "SELECT user_id FROM runtime_user_daily_stats"
        ).fetchall()
        feature_users = connection.execute(
            "SELECT user_id FROM runtime_feature_user_daily_stats"
        ).fetchall()
        feature = connection.execute(
            "SELECT requests, admin_requests FROM runtime_feature_daily_stats "
            "WHERE feature = 'lyrics'"
        ).fetchone()

    assert daily == (1, 1, 7, 0)
    assert user_rows == []
    assert feature_users == []
    assert feature == (0, 1)
