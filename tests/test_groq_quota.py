from services.groq_quota import (
    GroqQuotaExceeded,
    GroqQuotaManager,
    estimate_chat_prompt_tokens,
    estimate_chat_tokens,
    parse_duration_seconds,
)
from storage.sqlite_groq_quota import SQLiteGroqQuotaStore


def make_manager(tmp_path, now, limits, safety_margin=1.0):
    store = SQLiteGroqQuotaStore(tmp_path / "neurovia.sqlite3")
    return GroqQuotaManager(
        store,
        limits,
        safety_margin=safety_margin,
        clock=lambda: now[0],
    )


def text_limits(*, rpm=30, rpd=1000, tpm=8000, tpd=200000):
    return {"rpm": rpm, "rpd": rpd, "tpm": tpm, "tpd": tpd}


def whisper_limits(*, rpm=20, rpd=2000, audio_hour=7200, audio_day=28800):
    return {
        "rpm": rpm,
        "rpd": rpd,
        "audio_hour": audio_hour,
        "audio_day": audio_day,
    }


def test_request_and_token_budgets_are_isolated_per_model(tmp_path):
    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {
            "model-a": text_limits(rpm=2, tpm=100),
            "model-b": text_limits(rpm=1, tpm=50),
        },
    )

    manager.reserve_chat("model-a", 10)
    manager.reserve_chat("model-a", 10)
    try:
        manager.reserve_chat("model-a", 1)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "requests_per_minute"
    else:
        raise AssertionError("model-a should have reached its RPM limit")

    # Exhausting one model does not consume another model's independent budget.
    manager.reserve_chat("model-b", 20)


def test_token_reservation_is_reconciled_with_actual_usage(tmp_path):
    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {"model-a": text_limits(tpm=100, tpd=1000)},
    )

    reservation = manager.reserve_chat("model-a", 70)
    manager.finalize_chat(reservation, 20)
    manager.reserve_chat("model-a", 80)

    try:
        manager.reserve_chat("model-a", 1)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "tokens_per_minute"
    else:
        raise AssertionError("The reconciled token budget should be exhausted")


def test_daily_request_limit_uses_utc_calendar_day(tmp_path):
    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {"model-a": text_limits(rpm=30, rpd=1)},
    )
    manager.reserve_chat("model-a", 10)

    try:
        manager.reserve_chat("model-a", 10)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "requests_per_day"
        assert exc.retry_after > 0
    else:
        raise AssertionError("The daily request budget should be exhausted")


def test_whisper_reserves_audio_seconds_for_hour_and_day_windows(tmp_path):
    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {"whisper-large-v3": whisper_limits(audio_hour=100, audio_day=150)},
    )

    manager.reserve_whisper("whisper-large-v3", 80)
    try:
        manager.reserve_whisper("whisper-large-v3", 30)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "audio_seconds_per_hour"
    else:
        raise AssertionError("The hourly audio budget should be exhausted")


def test_reservations_survive_manager_recreation(tmp_path):
    now = [1_800_000_000.0]
    path = tmp_path / "neurovia.sqlite3"
    limits = {"model-a": text_limits(rpm=1)}
    first = GroqQuotaManager(
        SQLiteGroqQuotaStore(path),
        limits,
        safety_margin=1.0,
        clock=lambda: now[0],
    )
    first.reserve_chat("model-a", 10)

    second = GroqQuotaManager(
        SQLiteGroqQuotaStore(path),
        limits,
        safety_margin=1.0,
        clock=lambda: now[0],
    )
    try:
        second.reserve_chat("model-a", 10)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "requests_per_minute"
    else:
        raise AssertionError("A new manager must see the persisted reservation")


def test_provider_remaining_headers_are_applied_until_reset(tmp_path):
    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {"model-a": text_limits(rpm=30)},
    )
    manager.observe_headers(
        "model-a",
        {
            "x-ratelimit-limit-requests": "30",
            "x-ratelimit-remaining-requests": "0",
            "x-ratelimit-reset-requests": "5s",
        },
    )

    try:
        manager.reserve_chat("model-a", 1)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "provider_requests_remaining"
    else:
        raise AssertionError("Provider remaining headers should block the request")

    now[0] += 6
    manager.reserve_chat("model-a", 1)


def test_429_cooldown_blocks_until_retry_after_expires(tmp_path):
    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {"model-a": text_limits()},
    )
    reservation = manager.reserve_chat("model-a", 10)
    manager.mark_rate_limited("model-a", reservation, 8)

    try:
        manager.reserve_chat("model-a", 10)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "provider_cooldown"
    else:
        raise AssertionError("The 429 cooldown should block new requests")

    now[0] += 9
    manager.reserve_chat("model-a", 10)


def test_safety_margin_is_applied_to_configured_limits(tmp_path):
    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {"model-a": text_limits(tpm=10)},
        safety_margin=0.9,
    )
    manager.reserve_chat("model-a", 9)

    try:
        manager.reserve_chat("model-a", 1)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "tokens_per_minute"
    else:
        raise AssertionError("The configured safety margin should reserve headroom")


def test_token_estimator_and_retry_header_duration_parser():
    estimated = estimate_chat_tokens({
        "messages": [{"role": "user", "content": "hello world"}],
        "max_completion_tokens": 20,
    })
    assert estimated >= 23
    assert parse_duration_seconds("1m30s") == 90
    assert parse_duration_seconds("1.5s") == 1.5
    assert parse_duration_seconds("250ms") == 0.25
    assert parse_duration_seconds("invalid") is None


def test_prompt_estimator_does_not_reserve_the_requested_completion_limit():
    kwargs = {
        "messages": [
            {"role": "system", "content": "x" * 3000},
            {"role": "user", "content": "hi"},
        ],
        "max_completion_tokens": 4000,
    }

    prompt_tokens = estimate_chat_prompt_tokens(kwargs)
    assert prompt_tokens > 900
    assert estimate_chat_tokens(kwargs, completion_tokens=256) == prompt_tokens + 256
    assert estimate_chat_tokens(kwargs) == prompt_tokens + 4000


def test_parallel_chat_reservations_share_one_atomic_model_token_budget(tmp_path):
    from threading import Barrier, Thread

    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {"model-a": text_limits(rpm=30, tpm=100, tpd=1000)},
    )
    barrier = Barrier(4)
    accepted = []
    rejected = []
    unexpected = []

    def reserve_for_user(user_id):
        try:
            barrier.wait(timeout=5)
            accepted.append(manager.reserve_chat("model-a", 40))
        except GroqQuotaExceeded as exc:
            rejected.append((user_id, exc.reason))
        except BaseException as exc:
            unexpected.append(exc)

    workers = [
        Thread(target=reserve_for_user, args=(user_id,))
        for user_id in range(4)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=5)

    assert all(not worker.is_alive() for worker in workers)
    assert not unexpected
    assert len(accepted) == 2
    assert len(rejected) == 2
    assert all(reason == "tokens_per_minute" for _, reason in rejected)



def test_provider_remaining_header_uses_reservation_sequence_not_wall_clock(tmp_path):
    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {"model-a": text_limits(rpm=30)},
    )
    reservation = manager.reserve_chat("model-a", 1)
    manager.mark_dispatched(reservation)
    manager.finalize_chat(reservation, 1)
    manager.observe_headers(
        "model-a",
        {
            "x-ratelimit-limit-requests": "30",
            "x-ratelimit-remaining-requests": "1",
            "x-ratelimit-reset-requests": "5s",
        },
        reservation_id=reservation,
    )

    # The request whose response supplied the header is already reflected in
    # remaining=1; it must not be subtracted a second time, even with a fixed
    # clock whose timestamp is identical to the reservation timestamp.
    manager.reserve_chat("model-a", 1)
    try:
        manager.reserve_chat("model-a", 1)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "provider_requests_remaining"
    else:
        raise AssertionError("Only one request remained in provider headers")


def test_quota_store_migrates_legacy_reservations_without_losing_usage(tmp_path):
    import sqlite3

    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE groq_quota_reservations (
                reservation_id TEXT PRIMARY KEY,
                model TEXT NOT NULL,
                kind TEXT NOT NULL,
                created_at REAL NOT NULL,
                reserved_tokens INTEGER NOT NULL DEFAULT 0,
                actual_tokens INTEGER,
                audio_seconds REAL NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'reserved'
            );
            CREATE TABLE groq_quota_model_state (
                model TEXT PRIMARY KEY,
                blocked_until REAL,
                observed_at REAL,
                header_limit_requests INTEGER,
                header_remaining_requests INTEGER,
                header_reset_requests_at REAL,
                header_limit_tokens INTEGER,
                header_remaining_tokens INTEGER,
                header_reset_tokens_at REAL
            );
            INSERT INTO groq_quota_reservations (
                reservation_id, model, kind, created_at, reserved_tokens
            ) VALUES ('one', 'model-a', 'chat', 100, 12);
            INSERT INTO groq_quota_reservations (
                reservation_id, model, kind, created_at, reserved_tokens
            ) VALUES ('two', 'model-a', 'chat', 101, 13);
            INSERT INTO groq_quota_model_state (
                model, observed_at, header_remaining_requests,
                header_reset_requests_at
            ) VALUES ('model-a', 101, 1, 200);
            """
        )

    store = SQLiteGroqQuotaStore(path)
    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            """
            SELECT reservation_id, reserved_tokens
            FROM groq_quota_reservations
            ORDER BY event_id
            """
        ).fetchall()
        cursor = connection.execute(
            "SELECT observed_event_id FROM groq_quota_model_state WHERE model='model-a'"
        ).fetchone()[0]

    assert rows == [("one", 12), ("two", 13)]
    assert cursor == 2


def test_quota_event_ids_do_not_reuse_after_old_reservations_are_pruned(tmp_path):
    import sqlite3

    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {"model-a": text_limits(rpm=30)},
    )
    manager.reserve_chat("model-a", 1)
    manager.observe_headers(
        "model-a",
        {
            "x-ratelimit-limit-requests": "30",
            "x-ratelimit-remaining-requests": "1",
            "x-ratelimit-reset-requests": "20s",
        },
    )

    with sqlite3.connect(tmp_path / "neurovia.sqlite3") as connection:
        connection.execute("DELETE FROM groq_quota_reservations")
        connection.commit()

    manager.reserve_chat("model-a", 1)
    try:
        manager.reserve_chat("model-a", 1)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "provider_requests_remaining"
    else:
        raise AssertionError("New event IDs must remain above the saved header cursor")



def test_provider_headers_subtract_parallel_reservations_not_yet_dispatched(tmp_path):
    from threading import Barrier, Event, Thread

    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {"model-a": text_limits(rpm=30, tpm=1000)},
    )

    response_reservation = manager.reserve_chat("model-a", 10)
    manager.mark_dispatched(response_reservation)
    reservation_ready = Barrier(2)
    allow_dispatch = Event()
    pending_reservations = []
    thread_errors = []

    def reserve_then_dispatch():
        try:
            pending = manager.reserve_chat("model-a", 10)
            pending_reservations.append(pending)
            reservation_ready.wait(timeout=5)
            if not allow_dispatch.wait(timeout=5):
                raise AssertionError("Timed out waiting to dispatch the second request")
            manager.mark_dispatched(pending)
            manager.finalize_chat(pending, 10)
        except BaseException as exc:
            thread_errors.append(exc)

    worker = Thread(target=reserve_then_dispatch)
    worker.start()
    reservation_ready.wait(timeout=5)
    pending_reservation = pending_reservations[0]

    manager.finalize_chat(response_reservation, 10)
    manager.observe_headers(
        "model-a",
        {
            "x-ratelimit-limit-requests": "30",
            "x-ratelimit-remaining-requests": "1",
            "x-ratelimit-reset-requests": "10s",
            "x-ratelimit-limit-tokens": "1000",
            "x-ratelimit-remaining-tokens": "20",
            "x-ratelimit-reset-tokens": "10s",
        },
        reservation_id=response_reservation,
    )

    # The second request was reserved concurrently before this snapshot but
    # has not reached the provider. It must still consume local headroom.
    try:
        manager.reserve_chat("model-a", 1)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "provider_requests_remaining"
    else:
        raise AssertionError("An undispatched reservation must consume headroom")

    allow_dispatch.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert not thread_errors
    assert pending_reservation

    try:
        manager.reserve_chat("model-a", 1)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "provider_requests_remaining"
    else:
        raise AssertionError("A later dispatched request must remain deducted")


def test_out_of_order_provider_headers_cannot_restore_remaining_budget(tmp_path):
    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {"model-a": text_limits(rpm=30, tpm=1000)},
    )

    older = manager.reserve_chat("model-a", 10)
    manager.mark_dispatched(older)
    newer = manager.reserve_chat("model-a", 10)
    manager.mark_dispatched(newer)

    manager.finalize_chat(newer, 10)
    manager.observe_headers(
        "model-a",
        {
            "x-ratelimit-limit-requests": "30",
            "x-ratelimit-remaining-requests": "10",
            "x-ratelimit-reset-requests": "10s",
            "x-ratelimit-limit-tokens": "1000",
            "x-ratelimit-remaining-tokens": "50",
            "x-ratelimit-reset-tokens": "10s",
        },
        reservation_id=newer,
    )

    # The older request responds later with a more permissive snapshot.
    manager.finalize_chat(older, 10)
    manager.observe_headers(
        "model-a",
        {
            "x-ratelimit-limit-requests": "30",
            "x-ratelimit-remaining-requests": "20",
            "x-ratelimit-reset-requests": "10s",
            "x-ratelimit-limit-tokens": "1000",
            "x-ratelimit-remaining-tokens": "900",
            "x-ratelimit-reset-tokens": "10s",
        },
        reservation_id=older,
    )

    manager.reserve_chat("model-a", 40)
    try:
        manager.reserve_chat("model-a", 11)
    except GroqQuotaExceeded as exc:
        assert exc.reason == "provider_tokens_remaining"
    else:
        raise AssertionError("An out-of-order stale header must not restore budget")


def test_existing_event_id_schema_migrates_to_dispatch_tracking(tmp_path):
    import sqlite3

    path = tmp_path / "existing.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE groq_quota_reservations (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                reservation_id TEXT NOT NULL UNIQUE,
                model TEXT NOT NULL,
                kind TEXT NOT NULL,
                created_at REAL NOT NULL,
                reserved_tokens INTEGER NOT NULL DEFAULT 0,
                actual_tokens INTEGER,
                audio_seconds REAL NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'reserved'
            );
            CREATE TABLE groq_quota_model_state (
                model TEXT PRIMARY KEY,
                blocked_until REAL,
                observed_at REAL,
                observed_event_id INTEGER,
                header_limit_requests INTEGER,
                header_remaining_requests INTEGER,
                header_reset_requests_at REAL,
                header_limit_tokens INTEGER,
                header_remaining_tokens INTEGER,
                header_reset_tokens_at REAL
            );
            INSERT INTO groq_quota_reservations (
                event_id, reservation_id, model, kind, created_at,
                reserved_tokens, actual_tokens, status
            ) VALUES (7, 'existing', 'model-a', 'chat', 100, 12, 12, 'success');
            INSERT INTO groq_quota_model_state (
                model, observed_at, observed_event_id,
                header_remaining_requests, header_reset_requests_at
            ) VALUES ('model-a', 100, 7, 1, 200);
            """
        )

    store = SQLiteGroqQuotaStore(path)
    with sqlite3.connect(path) as connection:
        reservation_columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(groq_quota_reservations)"
            ).fetchall()
        }
        state_columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(groq_quota_model_state)"
            ).fetchall()
        }
        row = connection.execute(
            """
            SELECT observed_event_id, observed_dispatch_order, last_dispatch_order
            FROM groq_quota_model_state WHERE model = 'model-a'
            """
        ).fetchone()
        preserved = connection.execute(
            """
            SELECT reservation_id, reserved_tokens, actual_tokens, status
            FROM groq_quota_reservations WHERE event_id = 7
            """
        ).fetchone()

    assert "dispatch_order" in reservation_columns
    assert {"observed_dispatch_order", "last_dispatch_order"} <= state_columns
    assert row == (7, None, 0)
    assert preserved == ("existing", 12, 12, "success")

    reservation_id = store.reserve(
        model="model-a",
        kind="chat",
        now=101,
        limits=text_limits(),
        safety_margin=1.0,
        estimated_tokens=1,
    )
    assert store.mark_dispatched(reservation_id) == 1



def test_usage_snapshot_reports_local_minute_and_daily_counters(tmp_path):
    now = [1_800_000_000.0]
    manager = make_manager(
        tmp_path,
        now,
        {
            "model-a": text_limits(rpm=10, rpd=100, tpm=1000, tpd=10000),
            "whisper": whisper_limits(rpm=5, rpd=50, audio_hour=1000, audio_day=5000),
        },
        safety_margin=0.9,
    )
    chat_reservation = manager.reserve_chat("model-a", 120)
    manager.finalize_chat(chat_reservation, 80)
    manager.reserve_whisper("whisper", 45)

    snapshot = manager.usage_snapshot()

    assert snapshot["model-a"]["requests_minute"] == 1
    assert snapshot["model-a"]["requests_day"] == 1
    assert snapshot["model-a"]["tokens_minute"] == 80
    assert snapshot["model-a"]["tokens_day"] == 80
    assert snapshot["model-a"]["limits"] == {
        "rpm": 9, "rpd": 90, "tpm": 900, "tpd": 9000,
    }
    assert snapshot["whisper"]["requests_minute"] == 1
    assert snapshot["whisper"]["requests_day"] == 1
    assert snapshot["whisper"]["audio_seconds_hour"] == 45
    assert snapshot["whisper"]["audio_seconds_day"] == 45



def test_quota_alert_claim_is_atomic_and_persistent_across_store_instances(tmp_path):
    path = tmp_path / "neurovia.sqlite3"
    first = SQLiteGroqQuotaStore(path)
    second = SQLiteGroqQuotaStore(path)
    now = 1_800_000_000.0

    assert first.claim_alert("chat|tokens_per_day|local|2027-01-15", now, 86400)
    assert not second.claim_alert("chat|tokens_per_day|local|2027-01-15", now + 1, 86400)
    assert first.claim_alert("chat|tokens_per_minute|local", now, 60)
    assert not second.claim_alert("chat|tokens_per_minute|local", now + 30, 60)
    assert second.claim_alert("chat|tokens_per_minute|local", now + 61, 60)
