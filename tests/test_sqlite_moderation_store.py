from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from storage.sqlite_moderation_store import SQLiteModerationStore

def make_store(tmp_path):
    return SQLiteModerationStore(tmp_path / "moderation.sqlite3")

def test_rejections_are_diagnostic_only_and_never_create_sanctions(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    results = [
        store.record_rejection(
            123,
            category="text" if index == 0 else "photo",
            reason="rate_limit",
            username="tester",
            now=now,
        )
        for index in range(10)
    ]

    assert results[0]["status"] == "warning"
    assert results[0]["warning"] is True
    assert all(item["status"] == "aggregated" for item in results[1:])
    assert results[-1]["recent_rejection_count"] == 10
    assert results[-1]["category_counts"] == {"text": 1, "photo": 9}
    summary = store.get_user_summary(123, now=now)
    assert summary["mute_count_24h"] == 0
    assert summary["rejected_messages_24h"] == 10


def test_rejection_diagnostics_use_a_rolling_sixty_second_window(tmp_path):
    store = make_store(tmp_path)
    start = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    results = [
        store.record_rejection(
            123,
            category="text",
            reason="rate_limit",
            now=start + timedelta(seconds=seconds),
        )
        for seconds in (0, 59, 118, 177, 236, 295)
    ]

    assert results[0]["status"] == "warning"
    assert results[1]["escalation_warning"] is True
    assert all(item["status"] == "aggregated" for item in results[2:])
    assert store.get_user_summary(
        123, now=start + timedelta(seconds=295)
    )["mute_count_24h"] == 0


def test_new_rejection_episode_starts_after_sixty_seconds(tmp_path):
    store = make_store(tmp_path)
    start = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    for _ in range(5):
        store.record_rejection(
            777, category="text", reason="rate_limit", now=start
        )

    next_episode = store.record_rejection(
        777,
        category="help",
        reason="action_rate_limit",
        now=start + timedelta(seconds=60),
    )
    assert next_episode["status"] == "warning"
    assert next_episode["rejected_count"] == 1


def test_concurrent_rejections_only_update_diagnostics(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    with ThreadPoolExecutor(max_workers=10) as executor:
        results = list(
            executor.map(
                lambda _: store.record_rejection(
                    123,
                    category="sticker",
                    reason="category_cooldown",
                    now=now,
                ),
                range(10),
            )
        )

    assert sum(item["status"] == "warning" for item in results) == 1
    assert sum(item["status"] == "aggregated" for item in results) == 9
    with store._connection() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM moderation_mutes WHERE user_id = ?",
            (123,),
        ).fetchone()[0] == 0


def test_permanent_block_and_unblock_are_persistent(tmp_path):
    path = tmp_path / "moderation.sqlite3"
    store = SQLiteModerationStore(path)
    store.set_blocked(123, True, admin_id=999)

    reopened = SQLiteModerationStore(path)
    assert reopened.check_access(123)["status"] == "blocked"

    reopened.set_blocked(123, False, admin_id=999)
    assert reopened.check_access(123)["status"] == "allowed"


def test_reset_clears_mute_escalation_count_without_deleting_mute_history(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    for index in range(11):
        store.record_incoming_attempt(
            654, attempt_key=f"reset:{index}", now=now + timedelta(seconds=index)
        )

    before = store.get_user_summary(654, now=now + timedelta(seconds=10))
    assert before["mute_count_24h"] == 1

    store.reset_escalation_counter(654, now=now + timedelta(minutes=6))
    after = store.get_user_summary(654, now=now + timedelta(minutes=6))

    assert after["mute_count_24h"] == 0
    assert after["rejected_messages_24h"] == 0
    with store._connection() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM moderation_mutes WHERE user_id = ?",
            (654,),
        ).fetchone()[0] == 2


def test_action_activity_uses_rolling_limit_and_keeps_24h_aggregate(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    first = store.record_activity(
        321, action="help", limit=5, username="helper",
        first_name="Test", last_name="Person", now=now,
    )
    second = [
        store.record_activity(321, action="help", limit=5, now=now + timedelta(seconds=i))
        for i in range(1, 6)
    ]

    assert first["allowed"] is True
    assert first["warning"] is False
    assert second[1]["warning"] is True
    assert second[-1]["allowed"] is False
    summary = store.get_user_summary(321, now=now + timedelta(seconds=5))
    assert summary["username"] == "helper"
    assert summary["first_name"] == "Test"
    assert summary["last_name"] == "Person"
    assert summary["activity_24h"]["help"] == 6


def test_admin_can_unmute_without_clearing_permanent_block(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    for index in range(11):
        store.record_incoming_attempt(
            654, attempt_key=f"unmute:{index}", now=now + timedelta(seconds=index)
        )
    store.set_blocked(654, True, admin_id=999, now=now)

    assert store.unmute_user(654, admin_id=999, now=now + timedelta(seconds=1)) is True
    assert store.check_access(654, now=now + timedelta(seconds=2))["status"] == "blocked"
    actions = store.get_user_summary(654, now=now + timedelta(seconds=2))["admin_actions_24h"]
    assert [item["action"] for item in actions] == ["unmute", "block"]



def test_rejection_at_exactly_sixty_seconds_starts_a_new_episode(tmp_path):
    store = make_store(tmp_path)
    start = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    for _ in range(5):
        store.record_rejection(
            777, category="text", reason="rate_limit", now=start
        )

    next_episode = store.record_rejection(
        777, category="help", reason="action_rate_limit",
        now=start + timedelta(seconds=60),
    )
    assert next_episode["status"] == "warning"
    assert next_episode["rejected_count"] == 1


def test_incoming_attempts_warn_on_eight_and_mute_on_eleven_survive_restart(tmp_path):
    path = tmp_path / "moderation.sqlite3"
    store = SQLiteModerationStore(path)
    start = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    results = [
        store.record_incoming_attempt(888, attempt_key=f"m:{i}", now=start + timedelta(seconds=i))
        for i in range(1, 12)
    ]
    assert all(item["status"] == "allowed" for item in results[:7])
    assert results[7]["status"] == "warn_8"
    assert results[8]["status"] == "allowed"
    assert results[9]["status"] == "short_muted"
    assert results[9]["mute_seconds"] == 60
    assert results[10]["status"] == "long_muted"
    assert results[10]["mute_seconds"] == 300
    assert results[10]["mute_until"] == (start + timedelta(seconds=311)).isoformat(timespec="microseconds")

    reopened = SQLiteModerationStore(path)
    later = reopened.record_incoming_attempt(
        888, attempt_key="m:12", now=start + timedelta(seconds=12)
    )
    assert later["status"] == "muted"
    assert later["mute_until"] == results[10]["mute_until"]


def test_incoming_attempt_duplicate_key_does_not_advance_window(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    first = store.record_incoming_attempt(889, attempt_key="message:1", now=now)
    duplicate = store.record_incoming_attempt(
        889, attempt_key="message:1", now=now + timedelta(seconds=1)
    )

    assert first["count_60s"] == 1
    assert duplicate["status"] == "duplicate"
    assert duplicate["count_60s"] == 1


def test_only_eleven_total_attempts_create_a_five_minute_mute(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    for i in range(11):
        store.record_incoming_attempt(
            890, attempt_key=f"short:{i}", now=now + timedelta(seconds=i)
        )

    summary = store.get_user_summary(890, now=now + timedelta(seconds=10))
    assert summary["mute_count_24h"] == 1


def test_list_blocked_users_is_paginated_and_returns_profile_fields(tmp_path):
    store = make_store(tmp_path)
    store.set_blocked(101, True, admin_id=900)
    store.set_blocked(102, True, admin_id=900)
    store.set_blocked(103, False, admin_id=900)

    first_page = store.list_blocked_users(limit=1, offset=0)
    second_page = store.list_blocked_users(limit=1, offset=1)

    assert len(first_page) == len(second_page) == 1
    assert first_page[0]["user_id"] != second_page[0]["user_id"]
    assert first_page[0]["blocked_by"] == 900
    assert all(item["user_id"] != 103 for item in first_page + second_page)


def test_block_timestamp_and_actor_are_exposed_in_user_summary(tmp_path):
    store = make_store(tmp_path)
    blocked_at = datetime(2026, 12, 1, 10, 30, tzinfo=timezone.utc)
    store.set_blocked(123, True, admin_id=900, now=blocked_at)

    summary = store.get_user_summary(123, now=blocked_at)

    assert summary["is_blocked"] is True
    assert summary["blocked_at"] == blocked_at.isoformat(timespec="microseconds")
    assert summary["blocked_by"] == 900


def test_recent_users_count_and_offset_preserve_priority_order(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 12, 1, 10, 30, tzinfo=timezone.utc)
    for user_id in (101, 102, 103):
        store.record_activity(
            user_id, action="help", limit=10, first_name=f"User{user_id}", now=now
        )

    assert store.count_recent_users(now=now) == 3
    page = store.list_recent_users(limit=2, offset=1, now=now)
    assert len(page) == 2
    assert {item["user_id"] for item in page}.issubset({101, 102, 103})

def test_active_five_minute_mute_suppresses_later_thresholds_and_preserves_expiry(tmp_path):
    store = make_store(tmp_path)
    start = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    results = [
        store.record_incoming_attempt(
            891,
            attempt_key=f"initial:{i}",
            now=start + timedelta(seconds=i),
        )
        for i in range(1, 12)
    ]
    assert results[7]["status"] == "warn_8"
    assert results[10]["status"] == "long_muted"
    original_mute_until = results[10]["mute_until"]

    later_attempts = [
        store.record_incoming_attempt(
            891,
            attempt_key=f"during-long-mute:{i}",
            now=start + timedelta(seconds=70 + i),
        )
        for i in range(1, 7)
    ]

    assert all(item["status"] == "muted" for item in later_attempts)
    assert all(item["mute_until"] == original_mute_until for item in later_attempts)

    with store._connection() as connection:
        mutes = connection.execute(
            "SELECT mute_seconds, mute_until FROM moderation_mutes "
            "WHERE user_id = ? ORDER BY id",
            (891,),
        ).fetchall()
    assert [(row["mute_seconds"], row["mute_until"]) for row in mutes] == [
        (60, results[9]["mute_until"]),
        (300, original_mute_until),
    ]


def test_action_limit_creates_short_mute_then_escalates_on_next_attempt(tmp_path):
    path = tmp_path / "moderation.sqlite3"
    store = make_store(tmp_path)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    for index in range(3):
        result = store.record_activity(
            4321, action="help", limit=3, warning_at=2,
            enforce_mute=True, now=now + timedelta(seconds=index),
        )
        assert result["allowed"] is True

    warning = store.record_activity(
        4321, action="help", limit=3, warning_at=2,
        enforce_mute=True, now=now + timedelta(seconds=3),
    )
    assert warning["status"] == "short_muted"
    assert warning["mute_seconds"] == 60

    escalated = store.record_activity(
        4321, action="help", limit=3, warning_at=2,
        enforce_mute=True, now=now + timedelta(seconds=4),
    )
    assert escalated["status"] == "long_muted"
    assert escalated["mute_seconds"] == 300

    reopened = SQLiteModerationStore(path)
    assert reopened.check_access(4321, now=now + timedelta(seconds=5))["status"] == "muted"



def test_concurrent_muted_access_checks_preserve_every_rejection_counter(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    for index in range(11):
        result = store.record_incoming_attempt(
            992, attempt_key=f"mute-seed:{index}", now=now
        )
    assert result["status"] == "long_muted"

    with ThreadPoolExecutor(max_workers=12) as executor:
        results = list(
            executor.map(
                lambda _: store.check_access(
                    992, now=now + timedelta(seconds=1)
                ),
                range(48),
            )
        )

    assert all(item["status"] == "muted" for item in results)
    with store._connection() as connection:
        rejected = connection.execute(
            "SELECT rejected_during_mute FROM moderation_mutes "
            "WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (992,),
        ).fetchone()[0]
    assert rejected == 48


def test_first_seen_registration_is_atomic_under_concurrency(tmp_path):
    store = make_store(tmp_path)

    with ThreadPoolExecutor(max_workers=12) as executor:
        results = list(executor.map(
            lambda _: store.register_user_if_new(
                7654321,
                username="new_user",
                first_name="New",
                last_name="User",
            ),
            range(48),
        ))

    assert sum(results) == 1
    summary = store.get_user_summary(7654321)
    assert summary["username"] == "new_user"
    assert summary["first_name"] == "New"
    assert summary["last_name"] == "User"


def test_monthly_users_registry_counts_events_and_filters_by_last_seen(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

    store.record_user_event(101, event_key="recent-1", now=now - timedelta(days=10))
    store.record_user_event(101, event_key="recent-2", now=now - timedelta(days=9))
    store.record_user_event(102, event_key="old", now=now - timedelta(days=35))

    monthly = store.list_monthly_users(days=30, now=now)
    assert [item["user_id"] for item in monthly] == [101]
    assert monthly[0]["total_messages"] == 2
    assert monthly[0]["first_seen_at"] is not None
    assert monthly[0]["last_seen_at"] == (now - timedelta(days=9)).isoformat(timespec="microseconds")
    assert store.count_monthly_users(days=30, now=now) == 1
    assert store.list_recent_users(now=now) == []


def test_username_lookup_ignores_at_prefix_and_case(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    store.register_user_if_new(12345, username="TestUser")
    store.record_user_event(12345, event_key="lookup", now=now)

    assert store.find_user_id_by_username("@testuser") == 12345
    assert store.find_user_id_by_username("TESTUSER") == 12345
    assert store.find_user_id_by_username("@missing") is None


def test_username_lookup_expression_index_is_created_and_used(tmp_path):
    store = make_store(tmp_path)
    with store._connection() as connection:
        indexes = {
            row["name"]
            for row in connection.execute("PRAGMA index_list(moderation_users)")
        }
        assert "idx_moderation_users_username_lower" in indexes
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT user_id FROM moderation_users "
            "WHERE username IS NOT NULL AND LOWER(username) = LOWER(?) "
            "ORDER BY last_activity_at DESC, user_id DESC LIMIT 1",
            ("testuser",),
        ).fetchall()
    assert any(
        "idx_moderation_users_username_lower" in row["detail"]
        for row in plan
    )


def test_retention_prunes_old_operational_rows_but_preserves_audit_history(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

    store.record_user_event(
        101,
        event_key="event-100d",
        now=now - timedelta(days=100),
    )
    store.record_user_event(
        101,
        event_key="event-45d",
        now=now - timedelta(days=45),
    )
    store.record_incoming_attempt(
        101,
        attempt_key="attempt-old",
        now=now - timedelta(days=2),
    )
    store.record_incoming_attempt(
        101,
        attempt_key="attempt-recent",
        now=now - timedelta(minutes=1),
    )
    store.record_rejection(
        101,
        category="text",
        reason="rate_limit",
        now=now - timedelta(days=100),
    )
    # Simulate stale operational data belonging to an inactive user. The
    # per-user cleanup in record_incoming_attempt cannot remove this row.
    with store._connection() as connection:
        connection.execute(
            """
            INSERT INTO moderation_attempts(user_id, attempt_key, attempted_at)
            VALUES (?, ?, ?)
            """,
            (
                202,
                "inactive-attempt-old",
                (now - timedelta(days=2)).isoformat(timespec="microseconds"),
            ),
        )

    deleted = store.prune_retention(now=now)

    assert deleted == {"user_events": 1, "attempts": 1, "daily_stats": 1}
    with store._connection() as connection:
        events = connection.execute(
            "SELECT event_key FROM moderation_user_events WHERE user_id = ?",
            (101,),
        ).fetchall()
        attempts = connection.execute(
            "SELECT attempt_key FROM moderation_attempts WHERE user_id = ?",
            (101,),
        ).fetchall()
        inactive_attempts = connection.execute(
            "SELECT attempt_key FROM moderation_attempts WHERE user_id = ?",
            (202,),
        ).fetchall()
        episodes = connection.execute(
            "SELECT COUNT(*) FROM moderation_episodes WHERE user_id = ?",
            (101,),
        ).fetchone()[0]
        event_indexes = {
            row["name"]
            for row in connection.execute("PRAGMA index_list(moderation_user_events)")
        }
        attempt_indexes = {
            row["name"]
            for row in connection.execute("PRAGMA index_list(moderation_attempts)")
        }

    event_keys = {row["event_key"] for row in events}
    assert "event-100d" not in event_keys
    assert {"event-45d", "attempt-old", "attempt-recent"}.issubset(event_keys)
    assert [row["attempt_key"] for row in attempts] == ["attempt-recent"]
    assert inactive_attempts == []
    assert episodes == 1
    assert "idx_moderation_user_events_time" in event_indexes
    assert "idx_moderation_attempts_time" in attempt_indexes


def test_daily_moderation_counters_record_mutes_blocks_and_rejections(tmp_path):
    """Daily moderation counters reflect real state changes and rejection events."""
    store = make_store(tmp_path)
    now = datetime(2026, 12, 12, 20, 30, tzinfo=timezone.utc)

    for index in range(10):
        result = store.record_incoming_attempt(
            321,
            attempt_key=f"message:{index}",
            now=now,
        )
    assert result["status"] == "short_muted"

    store.record_rejection(
        654,
        category="text",
        reason="rate_limit",
        now=now,
    )
    store.set_blocked(987, True, admin_id=1, now=now)
    store.set_blocked(987, True, admin_id=1, now=now)

    with store._connection() as connection:
        row = connection.execute(
            """
            SELECT mutes, blocks, spam_rejections
            FROM moderation_daily_stats WHERE day = ?
            """,
            ("2026-12-12",),
        ).fetchone()
    assert dict(row) == {
        "mutes": 1,
        "blocks": 1,
        "spam_rejections": 1,
    }


def test_monthly_admin_filter_includes_ids_without_activity_or_profile(tmp_path):
    store = make_store(tmp_path)
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    store.record_user_event(101, event_key="admin-active", now=now)

    admins = store.list_monthly_users(
        limit=10,
        days=30,
        now=now,
        only_user_ids={101, 202, 303},
    )

    assert {item["user_id"] for item in admins} == {101, 202, 303}
    inactive = next(item for item in admins if item["user_id"] == 202)
    assert inactive["last_seen_at"] is None
    assert inactive["total_messages"] == 0
    assert store.count_monthly_users(
        days=30, now=now, only_user_ids={101, 202, 303}
    ) == 3
    assert store.list_monthly_users(
        days=30, now=now, exclude_user_ids={101}
    ) == []


def test_record_activity_returns_retry_after_before_limit_is_exceeded(tmp_path):
    store = make_store(tmp_path)
    start = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

    first = store.record_activity(
        700, action="text", limit=5, warning_at=2, now=start,
    )
    warning = store.record_activity(
        700, action="text", limit=5, warning_at=2,
        now=start + timedelta(seconds=18),
    )

    assert first["retry_after"] == 60.0
    assert warning["allowed"] is True
    assert warning["warning"] is True
    assert warning["retry_after"] == 42.0


def test_reclassify_activity_returns_retry_after_from_oldest_target_slot(tmp_path):
    store = make_store(tmp_path)
    start = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    store.record_activity(701, action="music", limit=5, now=start)
    source = store.record_activity(
        701, action="text", limit=5, now=start + timedelta(seconds=18),
    )

    result = store.reclassify_activity(
        701,
        source_action="text",
        action="music",
        timestamp=source["timestamp"],
        limit=5,
        warning_at=2,
        now=start + timedelta(seconds=18),
    )

    assert result["allowed"] is True
    assert result["retry_after"] == 42.0


def test_eighth_incoming_attempt_returns_retry_after_from_oldest_attempt(tmp_path):
    store = make_store(tmp_path)
    start = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

    results = [
        store.record_incoming_attempt(
            702,
            attempt_key=f"attempt:{index}",
            now=start + timedelta(seconds=index),
        )
        for index in range(8)
    ]

    assert results[-1]["status"] == "warn_8"
    assert results[-1]["retry_after"] == 53.0
