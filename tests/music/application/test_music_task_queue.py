import threading
import time
from types import SimpleNamespace

from services.music_task_queue import MusicTaskQueue


def make_session():
    return SimpleNamespace(cancel_event=threading.Event())


def test_music_queue_bounds_waiting_tasks_and_runs_them():
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    queue = MusicTaskQueue(max_workers=1, max_pending=1)

    def first_task():
        first_started.set()
        release_first.wait(timeout=2)

    accepted, reason, _ = queue.submit(
        1, make_session(), first_task, name="music-first"
    )
    assert accepted and reason == "queued"
    assert first_started.wait(timeout=1)

    accepted, reason, position = queue.submit(
        2, make_session(), second_started.set, name="music-second"
    )
    assert accepted and reason == "queued"
    assert position == 1

    accepted, reason, _ = queue.submit(
        3, make_session(), lambda: None, name="music-third"
    )
    assert not accepted
    assert reason == "queue_full"
    assert queue.pending_count == 1
    assert queue.active_count == 1

    release_first.set()
    assert second_started.wait(timeout=1)
    queue.shutdown(wait_timeout=1)


def test_music_queue_allows_only_one_waiting_task_per_user():
    started = threading.Event()
    release = threading.Event()
    queue = MusicTaskQueue(max_workers=1, max_pending=5)

    queue.submit(
        1,
        make_session(),
        lambda: (started.set(), release.wait(timeout=2)),
        name="music-active",
    )
    assert started.wait(timeout=1)

    accepted, reason, _ = queue.submit(
        2, make_session(), lambda: None, name="music-user-two"
    )
    assert accepted and reason == "queued"

    accepted, reason, _ = queue.submit(
        2, make_session(), lambda: None, name="music-user-two-duplicate"
    )
    assert not accepted
    assert reason == "user_pending"

    release.set()
    queue.shutdown(wait_timeout=1)


def test_music_queue_skips_cancelled_waiting_session():
    started = threading.Event()
    release = threading.Event()
    cancelled_session = make_session()
    ran_cancelled_task = threading.Event()
    queue = MusicTaskQueue(max_workers=1, max_pending=5)

    queue.submit(
        1,
        make_session(),
        lambda: (started.set(), release.wait(timeout=2)),
        name="music-blocking",
    )
    assert started.wait(timeout=1)

    queue.submit(
        2,
        cancelled_session,
        ran_cancelled_task.set,
        name="music-cancelled",
    )
    cancelled_session.cancel_event.set()
    assert queue.cancel_session(cancelled_session) == 1

    release.set()
    time.sleep(0.1)
    assert not ran_cancelled_task.is_set()
    queue.shutdown(wait_timeout=1)


def test_music_queue_skips_user_without_guard_capacity_for_another_user():
    first_started = threading.Event()
    release_first = threading.Event()
    other_user_started = threading.Event()

    def acquire_slot(owner_id):
        return owner_id != 1

    queue = MusicTaskQueue(
        max_workers=1,
        max_pending=5,
        acquire_slot=acquire_slot,
        release_slot=lambda _owner_id: None,
    )
    blocked_session = make_session()

    try:
        queue.submit(
            99,
            make_session(),
            lambda: (first_started.set(), release_first.wait(timeout=2)),
            name="music-capacity-blocker",
        )
        assert first_started.wait(timeout=1)

        queue.submit(
            1,
            blocked_session,
            lambda: None,
            name="music-user-without-capacity",
        )
        queue.submit(
            2,
            make_session(),
            other_user_started.set,
            name="music-user-with-capacity",
        )

        release_first.set()
        assert other_user_started.wait(timeout=1)
    finally:
        blocked_session.cancel_event.set()
        queue.cancel_session(blocked_session)
        release_first.set()
        queue.shutdown(wait_timeout=1)


def test_music_queue_round_robins_users_after_active_task():
    first_started = threading.Event()
    release_first = threading.Event()
    second_user_started = threading.Event()
    release_second_user = threading.Event()
    same_user_followup_started = threading.Event()
    queue = MusicTaskQueue(max_workers=1, max_pending=5)

    queue.submit(
        1,
        make_session(),
        lambda: (first_started.set(), release_first.wait(timeout=2)),
        name="music-user-one-first",
    )
    assert first_started.wait(timeout=1)

    queue.submit(
        1,
        make_session(),
        same_user_followup_started.set,
        name="music-user-one-followup",
    )
    queue.submit(
        2,
        make_session(),
        lambda: (
            second_user_started.set(),
            release_second_user.wait(timeout=2),
        ),
        name="music-user-two",
    )

    release_first.set()
    assert second_user_started.wait(timeout=1)
    assert not same_user_followup_started.is_set()

    release_second_user.set()
    assert same_user_followup_started.wait(timeout=1)
    queue.shutdown(wait_timeout=1)



def test_music_queue_handles_10_20_and_30_users_with_bounded_workers():
    for user_count in (10, 20, 30):
        lock = threading.Lock()
        finished = threading.Event()
        active = 0
        maximum_active = 0
        completed = 0
        queue = MusicTaskQueue(max_workers=8, max_pending=100)

        def task():
            nonlocal active, maximum_active, completed
            with lock:
                active += 1
                maximum_active = max(maximum_active, active)
            time.sleep(0.01)
            with lock:
                active -= 1
                completed += 1
                if completed == user_count:
                    finished.set()

        try:
            for owner_id in range(1, user_count + 1):
                accepted, reason, _ = queue.submit(
                    owner_id,
                    make_session(),
                    task,
                    name=f"music-load-{owner_id}",
                )
                assert accepted, reason

            assert finished.wait(timeout=3)
            assert completed == user_count
            assert maximum_active <= 8
        finally:
            queue.shutdown(wait_timeout=2)


def test_music_queue_accepts_exactly_100_waiting_tasks():
    first_started = threading.Event()
    release_first = threading.Event()
    completed = 0
    completed_lock = threading.Lock()
    all_waiting_finished = threading.Event()
    queue = MusicTaskQueue(max_workers=1, max_pending=100)

    def first_task():
        first_started.set()
        release_first.wait(timeout=3)

    def queued_task():
        nonlocal completed
        with completed_lock:
            completed += 1
            if completed == 100:
                all_waiting_finished.set()

    try:
        accepted, reason, _ = queue.submit(
            10_000,
            make_session(),
            first_task,
            name="music-capacity-blocker",
        )
        assert accepted, reason
        assert first_started.wait(timeout=1)

        for owner_id in range(100):
            accepted, reason, _ = queue.submit(
                20_000 + owner_id,
                make_session(),
                queued_task,
                name=f"music-capacity-{owner_id}",
            )
            assert accepted, reason

        assert queue.pending_count == 100
        accepted, reason, _ = queue.submit(
            30_000,
            make_session(),
            lambda: None,
            name="music-capacity-overflow",
        )
        assert not accepted
        assert reason == "queue_full"

        release_first.set()
        assert all_waiting_finished.wait(timeout=3)
        assert completed == 100
    finally:
        release_first.set()
        queue.shutdown(wait_timeout=2)


def test_music_queue_shutdown_reports_incomplete_workers_and_can_be_joined_later():
    started = threading.Event()
    release = threading.Event()
    queue = MusicTaskQueue(max_workers=1, max_pending=2)

    try:
        accepted, reason, _ = queue.submit(
            777,
            make_session(),
            lambda: (started.set(), release.wait(timeout=3)),
            name="music-shutdown-blocked",
        )
        assert accepted, reason
        assert started.wait(timeout=1)

        assert queue.shutdown(wait_timeout=0.01) is False
        assert queue.active_count == 1
        accepted, reason, _ = queue.submit(
            778, make_session(), lambda: None, name="after-shutdown"
        )
        assert not accepted
        assert reason == "shutdown"

        release.set()
        assert queue.wait_for_shutdown(wait_timeout=1) is True
        assert queue.active_count == 0
        assert queue.pending_count == 0
    finally:
        release.set()
        queue.shutdown(wait_timeout=1)

def test_cancel_after_dispatch_before_worker_body_skips_target():
    queue = MusicTaskQueue(max_workers=1, max_pending=4)
    first_started = threading.Event()
    release_first = threading.Event()
    second_dispatched = threading.Event()
    allow_second_worker = threading.Event()
    second_session = make_session()
    second_ran = threading.Event()
    original_run_task = queue._run_task

    def gated_run_task(task):
        if task.session is second_session:
            second_dispatched.set()
            allow_second_worker.wait(timeout=2)
        original_run_task(task)

    queue._run_task = gated_run_task
    try:
        queue.submit(
            1,
            make_session(),
            lambda: (first_started.set(), release_first.wait(timeout=2)),
            name="first",
        )
        assert first_started.wait(timeout=1)
        queue.submit(
            2,
            second_session,
            second_ran.set,
            name="second",
        )
        release_first.set()
        assert second_dispatched.wait(timeout=1)

        second_session.cancel_event.set()
        assert queue.cancel_session(second_session) == 0
        allow_second_worker.set()
        assert queue.shutdown(wait_timeout=2)
        assert not second_ran.is_set()
    finally:
        release_first.set()
        allow_second_worker.set()
        queue.shutdown(wait_timeout=2)



def test_music_queue_accepts_legacy_session_without_cancel_event():
    queue = MusicTaskQueue(max_workers=1, max_pending=1)
    started = threading.Event()
    legacy_session = SimpleNamespace()

    try:
        accepted, reason, _ = queue.submit(
            901,
            legacy_session,
            started.set,
            name="legacy-session-without-cancel-event",
        )
        assert accepted, reason
        assert started.wait(timeout=1)
    finally:
        queue.shutdown(wait_timeout=1)
