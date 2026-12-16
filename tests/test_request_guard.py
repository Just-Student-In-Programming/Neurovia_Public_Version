import json
import threading
import unittest
from unittest.mock import patch

import security.request_guard as request_guard_module
from security.request_guard import RequestGuard


class RequestGuardTests(unittest.TestCase):
    def test_accepts_first_request(self):
        guard = RequestGuard(min_interval_seconds=0)
        decision = guard.try_acquire(123, content_length=10)
        self.assertTrue(decision.allowed)
        guard.release(123)

    def test_rejects_boolean_user_id_and_invalid_content_length_types(self):
        guard = RequestGuard(min_interval_seconds=0)

        self.assertEqual(
            guard.try_acquire(True).reason,
            "invalid_user",
        )
        self.assertEqual(
            guard.try_acquire(123, content_length=True).reason,
            "invalid_content_length",
        )
        self.assertEqual(
            guard.try_acquire(123, content_length="10").reason,
            "invalid_content_length",
        )

        # Rejected values must not allocate tracking state or concurrency.
        self.assertEqual(guard._users, {})
        self.assertEqual(guard._global_in_flight, 0)

        acquired = guard.try_acquire(1)
        self.assertTrue(acquired.allowed)
        guard.release(True)  # bool must not alias Telegram user ID 1.
        self.assertEqual(guard._users[1].in_flight, 1)
        guard.release(1)
        self.assertEqual(guard._global_in_flight, 0)


    def test_rejects_oversized_message(self):
        guard = RequestGuard(max_text_length=20)
        decision = guard.try_acquire(123, content_length=21)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "message_too_long")

    def test_limits_concurrent_requests_per_user(self):
        guard = RequestGuard(
            min_interval_seconds=0,
            max_concurrent_per_user=1,
        )
        first = guard.try_acquire(123)
        second = guard.try_acquire(123)
        self.assertTrue(first.allowed)
        self.assertFalse(second.allowed)
        self.assertEqual(second.reason, "user_concurrency_limit")
        guard.release(123)

    def test_limits_global_concurrency(self):
        guard = RequestGuard(
            min_interval_seconds=0,
            max_concurrent_global=1,
        )
        first = guard.try_acquire(123)
        second = guard.try_acquire(456)
        self.assertTrue(first.allowed)
        self.assertFalse(second.allowed)
        self.assertEqual(second.reason, "global_concurrency_limit")
        guard.release(123)

    def test_rate_limit(self):
        guard = RequestGuard(
            requests_per_minute=1,
            min_interval_seconds=0,
        )
        first = guard.try_acquire(123)
        guard.release(123)
        second = guard.try_acquire(123)
        self.assertTrue(first.allowed)
        self.assertFalse(second.allowed)
        self.assertEqual(second.reason, "rate_limit")


    def test_minimum_interval_between_requests(self):
        guard = RequestGuard(min_interval_seconds=1.0)
        with patch.object(request_guard_module, "monotonic", side_effect=[10.0, 10.1, 10.5]):
            first = guard.try_acquire(123)
            guard.release(123)
            second = guard.try_acquire(123)
        self.assertTrue(first.allowed)
        self.assertFalse(second.allowed)
        self.assertEqual(second.reason, "request_too_frequent")
        self.assertAlmostEqual(second.retry_after, 0.5)

    def test_workload_reservation_does_not_consume_request_rate_limit(self):
        guard = RequestGuard(
            requests_per_minute=1,
            min_interval_seconds=0,
            max_concurrent_per_user=2,
        )
        first = guard.try_acquire(123)
        guard.release(123)

        workload = guard.try_acquire(123, count_request=False)
        self.assertTrue(first.allowed)
        self.assertTrue(workload.allowed)

        # The workload lease occupies concurrency, but does not count as
        # another user request or update the minimum request interval.
        guard.release(123)
        second_request = guard.try_acquire(123)
        self.assertFalse(second_request.allowed)
        self.assertEqual(second_request.reason, "rate_limit")

    def test_workload_reservation_still_obeys_concurrency_limits(self):
        guard = RequestGuard(
            min_interval_seconds=0,
            max_concurrent_per_user=1,
        )
        first = guard.try_acquire(123)
        second = guard.try_acquire(123, count_request=False)

        self.assertTrue(first.allowed)
        self.assertFalse(second.allowed)
        self.assertEqual(second.reason, "user_concurrency_limit")
        guard.release(123)

    def test_queued_request_counts_rate_without_reserving_worker_capacity(self):
        guard = RequestGuard(
            requests_per_minute=1,
            min_interval_seconds=0,
            max_concurrent_global=1,
        )
        active = guard.try_acquire(123)
        queued = guard.try_acquire(456, reserve_concurrency=False)

        self.assertTrue(active.allowed)
        self.assertTrue(queued.allowed)
        self.assertEqual(guard._global_in_flight, 1)

        # The queued request does not occupy a global worker slot until the
        # music scheduler dispatches it.
        blocked = guard.try_acquire(456, count_request=False)
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.reason, "global_concurrency_limit")

        guard.release(123)
        dispatched = guard.try_acquire(456, count_request=False)
        self.assertTrue(dispatched.allowed)
        self.assertEqual(guard._global_in_flight, 1)
        guard.release(456)

        repeated = guard.try_acquire(456, reserve_concurrency=False)
        self.assertFalse(repeated.allowed)
        self.assertEqual(repeated.reason, "rate_limit")

    def test_internal_capacity_probe_can_skip_rejection_audit(self):
        audit_events = []
        guard = RequestGuard(
            max_concurrent_global=1,
            on_rejection=lambda user_id, decision, content_length: audit_events.append(
                (user_id, decision.reason, content_length)
            ),
        )
        self.assertTrue(guard.try_acquire(100).allowed)

        blocked = guard.try_acquire(
            200,
            count_request=False,
            audit_rejection=False,
        )

        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.reason, "global_concurrency_limit")
        self.assertEqual(audit_events, [])
        guard.release(100)

    def test_release_without_acquisition_is_safe(self):
        guard = RequestGuard(min_interval_seconds=0)
        guard.release(123)
        decision = guard.try_acquire(456)
        self.assertTrue(decision.allowed)
        guard.release(456)

    def test_tracked_user_capacity_is_bounded(self):
        guard = RequestGuard(
            min_interval_seconds=0,
            max_tracked_users=1,
        )
        first = guard.try_acquire(123)
        second = guard.try_acquire(456)
        self.assertTrue(first.allowed)
        self.assertFalse(second.allowed)
        self.assertEqual(second.reason, "capacity_unavailable")
        guard.release(123)

    def test_default_guard_allows_100_requests_per_minute(self):
        guard = RequestGuard()
        self.assertEqual(guard.requests_per_minute, 100)
        self.assertEqual(guard.min_interval_seconds, 0.6)

        now = [0.0]

        def clock():
            value = now[0]
            now[0] += 0.3000001
            return value

        with patch.object(request_guard_module, "monotonic", side_effect=clock):
            for _ in range(100):
                decision = guard.try_acquire(123)
                self.assertTrue(decision.allowed)
                guard.release(123)



    def test_sticker_cooldown_uses_shared_rejection_callback_without_rpm_bucket(self):
        events = []
        guard = RequestGuard(
            min_interval_seconds=0,
            on_rejection=lambda user_id, decision, length: (
                events.append((user_id, decision.reason, decision.category)) or True
            ),
        )
        with patch.object(
            request_guard_module,
            "monotonic",
            side_effect=[10.0, 11.0, 13.0],
        ):
            first = guard.try_acquire(
                123,
                category="sticker",
                count_request=False,
                reserve_concurrency=False,
                cooldown_seconds=3,
            )
            second = guard.try_acquire(
                123,
                category="sticker",
                count_request=False,
                reserve_concurrency=False,
                cooldown_seconds=3,
            )
            third = guard.try_acquire(
                123,
                category="sticker",
                count_request=False,
                reserve_concurrency=False,
                cooldown_seconds=3,
            )

        self.assertTrue(first.allowed)
        self.assertFalse(second.allowed)
        self.assertEqual(second.reason, "category_cooldown")
        self.assertTrue(second.moderation_handled)
        self.assertTrue(third.allowed)
        self.assertEqual(events, [(123, "category_cooldown", "sticker")])
        self.assertNotIn("sticker", guard._users[123].requests)

    def test_shared_rolling_limit_counts_messages_across_categories_once(self):
        guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=10)
        for _ in range(10):
            self.assertTrue(guard.try_acquire_total(123, chat_id=-100).allowed)
        rejected = guard.try_acquire_total(123, chat_id=-100)
        self.assertFalse(rejected.allowed)
        self.assertEqual(rejected.reason, "global_rate_limit")
        self.assertEqual(rejected.category, "overall")
        self.assertEqual(rejected.chat_id, -100)

        # Category admissions remain independent and do not touch the
        # separately counted total-message window.
        self.assertTrue(
            guard.try_acquire(123, category="music", count_request=False).allowed
        )
        self.assertEqual(len(guard._users[123].total_requests), 10)

    def test_shared_total_limit_uses_a_sliding_sixty_second_window(self):
        guard = RequestGuard(
            min_interval_seconds=0,
            total_requests_per_minute=10,
        )
        clock_values = [float(value) for value in range(11)] + [60.0]
        with patch.object(
            request_guard_module,
            "monotonic",
            side_effect=clock_values,
        ):
            for _ in range(10):
                self.assertTrue(guard.try_acquire_total(123).allowed)
            self.assertFalse(guard.try_acquire_total(123).allowed)
            # The request at t=0 expires exactly at t=60; the window is
            # rolling, not aligned to a wall-clock minute.
            self.assertTrue(guard.try_acquire_total(123).allowed)

    def test_shared_limit_reports_rejection_once_through_moderation_callback(self):
        events = []
        guard = RequestGuard(
            min_interval_seconds=0,
            total_requests_per_minute=1,
            on_rejection=lambda user_id, decision, length: (
                events.append((user_id, decision.category, decision.chat_id)) or True
            ),
        )
        self.assertTrue(guard.try_acquire_total(123, chat_id=456).allowed)
        rejected = guard.try_acquire_total(123, chat_id=456)
        self.assertFalse(rejected.allowed)
        self.assertTrue(rejected.moderation_handled)
        self.assertEqual(events, [(123, "overall", 456)])

    def test_request_categories_have_independent_rolling_limits(self):
        guard = RequestGuard(
            request_limits={"text": 5, "voice": 5, "photo": 5, "music": 3},
            min_interval_seconds=0,
        )

        for _ in range(5):
            self.assertTrue(
                guard.try_acquire(123, category="text", reserve_concurrency=False).allowed
            )
        self.assertEqual(
            guard.try_acquire(123, category="text", reserve_concurrency=False).reason,
            "rate_limit",
        )

        for _ in range(3):
            self.assertTrue(
                guard.try_acquire(123, category="music", reserve_concurrency=False).allowed
            )
        self.assertEqual(
            guard.try_acquire(123, category="music", reserve_concurrency=False).reason,
            "rate_limit",
        )
        self.assertTrue(
            guard.try_acquire(123, category="photo", reserve_concurrency=False).allowed
        )
        self.assertTrue(
            guard.try_acquire(456, category="text", reserve_concurrency=False).allowed
        )

    def test_reclassifying_text_to_music_is_atomic_and_does_not_double_count(self):
        guard = RequestGuard(
            request_limits={"text": 5, "music": 1},
            min_interval_seconds=0,
        )
        first_music = guard.try_acquire(
            123, category="music", reserve_concurrency=False
        )
        text_request = guard.try_acquire(123, category="text")
        self.assertTrue(first_music.allowed)
        self.assertTrue(text_request.allowed)
        self.assertEqual(guard._users[123].in_flight, 1)

        moved = guard.reclassify_request(
            123, text_request.request_id, category="music"
        )

        self.assertFalse(moved.allowed)
        self.assertEqual(moved.reason, "rate_limit")
        self.assertNotIn("text", guard._users[123].requests)
        self.assertEqual(len(guard._users[123].requests["music"]), 1)
        # Reclassification does not release or duplicate the concurrency lease.
        self.assertEqual(guard._users[123].in_flight, 1)
        guard.release(123)


if __name__ == "__main__":
    unittest.main()

    def test_rejected_traffic_does_not_keep_idle_user_slots_reserved(self):
        now = [100.0]
        guard = RequestGuard(
            requests_per_minute=1,
            min_interval_seconds=0,
            window_seconds=60,
            idle_state_ttl=10,
            max_tracked_users=1,
        )

        with patch.object(request_guard_module, "monotonic", side_effect=lambda: now[0]):
            self.assertTrue(guard.try_acquire(123).allowed)
            guard.release(123)

            now[0] = 109.0
            rejected = guard.try_acquire(123)
            self.assertFalse(rejected.allowed)
            self.assertEqual(rejected.reason, "rate_limit")
            self.assertEqual(guard._users[123].last_seen_at, 100.0)

            # The denied request did not refresh the idle timestamp, so this
            # user's expired state is pruned and capacity is available.
            now[0] = 111.0
            next_user = guard.try_acquire(456)
            self.assertTrue(next_user.allowed)
            guard.release(456)



def test_deferred_shared_limit_rejection_is_marked_handled_after_first_notice():
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=1)

    assert guard.try_acquire_total(123).allowed
    first = guard.try_acquire_total(123, audit_rejection=False)
    repeated = guard.try_acquire_total(123, audit_rejection=False)

    assert not first.allowed
    assert first.moderation_handled is False
    assert not repeated.allowed
    assert repeated.moderation_handled is True


def test_shared_total_warning_is_sent_on_eighth_request():
    warnings = []
    guard = RequestGuard(
        min_interval_seconds=0,
        total_requests_per_minute=10,
        on_limit_warning=lambda user_id, category, count, limit, chat_id: warnings.append(
            (user_id, category, count, limit, chat_id)
        ),
    )
    for index in range(7):
        assert guard.try_acquire_total(123, chat_id=456).allowed
        assert warnings == []
    eighth = guard.try_acquire_total(123, chat_id=456)
    assert eighth.allowed
    assert warnings == [(123, "overall", 8, 10, 456)]


def test_shared_total_rejection_notification_is_deduplicated_until_window_recovers():
    events = []
    guard = RequestGuard(
        min_interval_seconds=0,
        total_requests_per_minute=1,
        on_rejection=lambda user_id, decision, length: (
            events.append((user_id, decision.reason)) or True
        ),
    )
    with patch.object(
        request_guard_module, "monotonic",
        side_effect=[0.0, 1.0, 2.0, 60.0, 61.0],
    ):
        assert guard.try_acquire_total(123).allowed
        first = guard.try_acquire_total(123)
        second = guard.try_acquire_total(123)
        # At t=60 the original request expires and a new window is admitted.
        recovered = guard.try_acquire_total(123)
        next_rejected = guard.try_acquire_total(123)
    assert not first.allowed and first.moderation_handled
    assert not second.allowed and second.moderation_handled
    assert recovered.allowed
    assert not next_rejected.allowed
    assert events == [(123, "global_rate_limit"), (123, "global_rate_limit")]


def test_explicit_category_warning_threshold_and_admin_warning_only_exemption():
    warnings = []
    guard = RequestGuard(
        request_limits={"photo": 3},
        warning_thresholds={"photo": 3},
        exempt_user_ids={123},
        min_interval_seconds=0,
        on_limit_warning=lambda user_id, category, count, limit, chat_id: warnings.append(
            (user_id, category, count, limit)
        ),
    )

    for _ in range(3):
        assert guard.try_acquire(
            456, category="photo", reserve_concurrency=False
        ).allowed
    assert warnings == [(456, "photo", 3, 3)]
    assert not guard.try_acquire(
        456, category="photo", reserve_concurrency=False
    ).allowed

    # Administrators receive the same threshold warning but are never rejected.
    for _ in range(4):
        assert guard.try_acquire(
            123,
            category="photo",
            reserve_concurrency=False,
            cooldown_seconds=3.0,
        ).allowed
    assert warnings.count((123, "photo", 3, 3)) == 1


def test_admin_total_limit_is_warning_only():
    warnings = []
    guard = RequestGuard(
        total_requests_per_minute=10,
        exempt_user_ids={123},
        min_interval_seconds=0,
        on_limit_warning=lambda user_id, category, count, limit, chat_id: warnings.append(
            (user_id, category, count, limit)
        ),
    )

    decisions = [guard.try_acquire_total(123) for _ in range(12)]
    assert all(decision.allowed for decision in decisions)
    assert warnings == [(123, "overall", 8, 10)]


def test_reclassification_uses_the_explicit_destination_warning_threshold():
    warnings = []
    guard = RequestGuard(
        request_limits={"text": 5, "music": 3},
        warning_thresholds={"text": 5, "music": 3},
        min_interval_seconds=0,
        on_limit_warning=lambda *args: warnings.append(args),
    )
    for _ in range(2):
        assert guard.try_acquire(
            123, category="music", reserve_concurrency=False
        ).allowed
    source = guard.try_acquire(123, category="text", reserve_concurrency=False)

    moved = guard.reclassify_request(123, source.request_id, category="music")

    assert moved.allowed
    assert moved.limit_warning is True
    assert moved.limit_count == 3
    assert warnings == []


def test_admin_category_quota_bypasses_interval_and_sticker_cooldown():
    guard = RequestGuard(
        request_limits={"sticker": 6},
        warning_thresholds={"sticker": 6},
        exempt_user_ids={123},
        min_interval_seconds=0.6,
    )

    first = guard.try_acquire(
        123, category="sticker", cooldown_seconds=3.0, reserve_concurrency=False
    )
    second = guard.try_acquire(
        123, category="sticker", cooldown_seconds=3.0, reserve_concurrency=False
    )

    assert first.allowed and second.allowed


def test_persistent_category_budget_survives_guard_restart_and_escalates(tmp_path):
    from storage.sqlite_moderation_store import SQLiteModerationStore

    database = tmp_path / "moderation.sqlite3"
    store = SQLiteModerationStore(database)
    guard = RequestGuard(
        min_interval_seconds=0,
        request_limits={"music": 9},
        warning_thresholds={"music": 5},
        activity_recorder=store.record_activity,
        on_rejection=lambda _user, _decision, _length: True,
    )

    decisions = []
    for _ in range(9):
        global_decision = guard.try_acquire(
            9876, category="music", reserve_concurrency=False
        )
        search_decision = guard.try_acquire(
            9876, category="music_search", reserve_concurrency=False,
            check_min_interval=False,
        )
        assert search_decision.allowed
        decisions.append(global_decision)
    assert all(item.allowed for item in decisions)
    assert decisions[4].limit_warning is True
    tenth = guard.try_acquire(9876, category="music", reserve_concurrency=False)
    assert tenth.allowed is False
    assert tenth.reason == "moderation_mute"
    assert tenth.mute_seconds == 60

    reopened = SQLiteModerationStore(database)
    restarted_guard = RequestGuard(
        min_interval_seconds=0,
        request_limits={"music": 9},
        warning_thresholds={"music": 5},
        activity_recorder=reopened.record_activity,
        on_rejection=lambda _user, _decision, _length: True,
    )
    eleventh = restarted_guard.try_acquire(
        9876, category="music", reserve_concurrency=False
    )
    assert eleventh.allowed is False
    assert eleventh.reason == "moderation_mute"
    assert eleventh.mute_seconds == 300
    assert eleventh.escalated is True


def test_moderation_repository_forwards_activity_reclassification(tmp_path):
    from storage.moderation_repository import ModerationRepository

    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    guard = RequestGuard(
        min_interval_seconds=0,
        request_limits={"text": 10, "music": 10},
        activity_recorder=repository.record_activity,
        activity_reclassifier=repository.reclassify_activity,
    )

    admitted = guard.try_acquire(654320, category="text", reserve_concurrency=False)
    moved = guard.reclassify_request(
        654320, admitted.request_id, category="music"
    )

    assert admitted.allowed and moved.allowed
    summary = repository.get_user_summary(654320)
    assert summary["activity_24h"]["text"] == 0
    assert summary["activity_24h"]["music"] == 1


def test_reclassify_request_moves_persistent_activity_to_target_category(tmp_path):
    from storage.sqlite_moderation_store import SQLiteModerationStore

    store = SQLiteModerationStore(tmp_path / "moderation.sqlite3")
    guard = RequestGuard(
        min_interval_seconds=0,
        request_limits={"text": 10, "music": 10},
        activity_recorder=store.record_activity,
        activity_reclassifier=store.reclassify_activity,
    )

    admitted = guard.try_acquire(654321, category="text", reserve_concurrency=False)
    moved = guard.reclassify_request(
        654321, admitted.request_id, category="music"
    )

    assert admitted.allowed and moved.allowed
    with store._connection() as connection:
        rows = {
            row["action"]: json.loads(row["timestamps"])
            for row in connection.execute(
                "SELECT action, timestamps FROM moderation_activity WHERE user_id = ?",
                (654321,),
            )
        }
    assert rows["text"] == []
    assert len(rows["music"]) == 1


def test_reclassify_request_enforces_persistent_target_category_mute(tmp_path):
    from storage.sqlite_moderation_store import SQLiteModerationStore

    store = SQLiteModerationStore(tmp_path / "moderation.sqlite3")
    store.record_activity(654322, action="music", limit=1, enforce_mute=True)
    guard = RequestGuard(
        min_interval_seconds=0,
        request_limits={"text": 10, "music": 1},
        activity_recorder=store.record_activity,
        activity_reclassifier=store.reclassify_activity,
    )

    admitted = guard.try_acquire(654322, category="text", reserve_concurrency=False)
    moved = guard.reclassify_request(
        654322, admitted.request_id, category="music"
    )

    assert admitted.allowed
    assert moved.allowed is False
    assert moved.reason == "moderation_mute"
    assert moved.category == "music"
    with store._connection() as connection:
        rows = {
            row["action"]: json.loads(row["timestamps"])
            for row in connection.execute(
                "SELECT action, timestamps FROM moderation_activity WHERE user_id = ?",
                (654322,),
            )
        }
    assert rows["text"] == []
    assert len(rows["music"]) == 2


def test_slow_persistent_activity_write_does_not_block_other_users():
    recorder_started = threading.Event()
    release_recorder = threading.Event()
    second_user_finished = threading.Event()
    decisions = {}

    def record_activity(user_id, **_kwargs):
        if user_id == 111:
            recorder_started.set()
            assert release_recorder.wait(timeout=2)
        return {"allowed": True, "count_60s": 1, "warning": False}

    guard = RequestGuard(min_interval_seconds=0, activity_recorder=record_activity)

    first = threading.Thread(
        target=lambda: decisions.setdefault("first", guard.try_acquire(111)),
        daemon=True,
    )
    first.start()
    assert recorder_started.wait(timeout=1)

    def acquire_second_user():
        decisions["second"] = guard.try_acquire(222)
        second_user_finished.set()

    second = threading.Thread(target=acquire_second_user, daemon=True)
    second.start()
    try:
        assert second_user_finished.wait(timeout=0.5), (
            "a slow SQLite activity write for one user blocked unrelated users"
        )
        assert decisions["second"].allowed
    finally:
        release_recorder.set()
        first.join(timeout=1)
        second.join(timeout=1)

    assert decisions["first"].allowed
    guard.release(111)
    guard.release(222)


def test_persistent_activity_writes_are_serialized_per_user():
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    second_attempted = threading.Event()
    calls = []
    calls_lock = threading.Lock()
    decisions = []

    def record_activity(user_id, **_kwargs):
        with calls_lock:
            calls.append(user_id)
            call_number = len(calls)
        if call_number == 1:
            first_started.set()
            assert release_first.wait(timeout=2)
        else:
            second_started.set()
        return {"allowed": True, "count_60s": call_number, "warning": False}

    guard = RequestGuard(min_interval_seconds=0.05, activity_recorder=record_activity)
    first = threading.Thread(
        target=lambda: decisions.append(guard.try_acquire(333)),
        daemon=True,
    )
    def second_call():
        second_attempted.set()
        decisions.append(guard.try_acquire(333))

    second = threading.Thread(target=second_call, daemon=True)

    first.start()
    assert first_started.wait(timeout=1)
    second.start()
    assert second_attempted.wait(timeout=1)
    try:
        assert not second_started.wait(timeout=0.1)
    finally:
        release_first.set()
        first.join(timeout=1)
        second.join(timeout=1)

    assert second_started.is_set()
    assert len(decisions) == 2
    assert all(decision.allowed for decision in decisions)
    assert calls == [333, 333]
    guard.release(333)
    guard.release(333)


def test_allowed_category_warning_exposes_oldest_slot_expiry(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(request_guard_module, "monotonic", lambda: clock[0])
    guard = RequestGuard(
        min_interval_seconds=0,
        warning_thresholds={"text": 2},
    )

    first = guard.try_acquire(123, category="text")
    clock[0] = 118.0
    second = guard.try_acquire(123, category="text")

    assert first.retry_after == 60.0
    assert second.allowed is True
    assert second.limit_warning is True
    assert second.retry_after == 42.0


def test_total_warning_exposes_oldest_slot_expiry(monkeypatch):
    monkeypatch.setattr(request_guard_module, "monotonic", lambda: 50.0)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=10)

    decisions = [guard.try_acquire_total(123) for _ in range(8)]

    assert decisions[-1].limit_warning is True
    assert decisions[-1].retry_after == 60.0


def test_limit_warning_callback_supports_five_and_six_arguments_without_retrying_type_error(
    monkeypatch,
):
    monkeypatch.setattr(request_guard_module, "monotonic", lambda: 10.0)
    six_argument_calls = []
    five_argument_calls = []

    def six_argument_callback(user_id, category, count, limit, chat_id, retry_after):
        six_argument_calls.append((user_id, category, count, limit, chat_id, retry_after))

    def five_argument_callback(user_id, category, count, limit, chat_id):
        five_argument_calls.append((user_id, category, count, limit, chat_id))

    RequestGuard(
        min_interval_seconds=0,
        warning_thresholds={"text": 1},
        on_limit_warning=six_argument_callback,
    ).try_acquire(123, category="text", chat_id=456)
    RequestGuard(
        min_interval_seconds=0,
        warning_thresholds={"text": 1},
        on_limit_warning=five_argument_callback,
    ).try_acquire(123, category="text", chat_id=456)

    assert six_argument_calls == [(123, "text", 1, 100, 456, 60.0)]
    assert five_argument_calls == [(123, "text", 1, 100, 456)]


def test_internal_type_error_in_limit_warning_callback_does_not_repeat_callback(
    monkeypatch,
):
    monkeypatch.setattr(request_guard_module, "monotonic", lambda: 10.0)
    calls = []

    def broken_callback(*_args):
        calls.append(True)
        raise TypeError("callback implementation error")

    guard = RequestGuard(
        min_interval_seconds=0,
        warning_thresholds={"text": 1},
        on_limit_warning=broken_callback,
    )
    guard.try_acquire(123, category="text")

    assert calls == [True]


def test_reclassified_request_exposes_target_window_retry_after(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(request_guard_module, "monotonic", lambda: clock[0])
    guard = RequestGuard(min_interval_seconds=0)

    original = guard.try_acquire(123, category="text")
    clock[0] = 18.0
    moved = guard.reclassify_request(
        123,
        original.request_id,
        category="voice",
    )

    assert moved.allowed is True
    assert moved.retry_after == 42.0


def test_persistent_activity_retry_delay_is_preserved_by_guard_and_reclassification():
    timestamp = "2026-12-14T12:00:00.000000+00:00"

    def record_activity(_user_id, **_kwargs):
        return {
            "allowed": True,
            "warning": False,
            "count_60s": 1,
            "retry_after": 60.0,
            "timestamp": timestamp,
        }

    def reclassify_activity(_user_id, **_kwargs):
        return {
            "allowed": True,
            "warning": True,
            "count_60s": 2,
            "retry_after": 42.0,
            "timestamp": timestamp,
        }

    guard = RequestGuard(
        min_interval_seconds=0,
        activity_recorder=record_activity,
        activity_reclassifier=reclassify_activity,
    )
    original = guard.try_acquire(123, category="text")
    moved = guard.reclassify_request(
        123,
        original.request_id,
        category="music",
    )

    assert original.retry_after == 60.0
    assert moved.allowed is True
    assert moved.limit_warning is True
    assert moved.retry_after == 42.0
