from security.request_guard import GuardDecision, RequestGuard


def test_rejected_request_is_reported_without_message_content():
    events = []
    guard = RequestGuard(
        max_text_length=10,
        on_rejection=lambda actor_id, decision, length: events.append(
            (actor_id, decision.reason, length)
        ),
    )

    decision = guard.try_acquire(123, content_length=11)

    assert decision == GuardDecision(False, "message_too_long", category="text")
    assert events == [(123, "message_too_long", 11)]


def test_invalid_values_are_reported_as_safe_metadata_only():
    events = []
    guard = RequestGuard(
        on_rejection=lambda actor_id, decision, length: events.append(
            (actor_id, decision.reason, length)
        ),
    )

    guard.try_acquire(True, content_length=5)
    guard.try_acquire(123, content_length=True)

    assert events == [
        (None, "invalid_user", None),
        (123, "invalid_content_length", None),
    ]


def test_rejection_callback_runs_outside_guard_lock():
    guard = None
    lock_was_available = []

    def callback(_actor_id, _decision, _length):
        acquired = guard._lock.acquire(blocking=False)
        lock_was_available.append(acquired)
        if acquired:
            guard._lock.release()

    guard = RequestGuard(max_text_length=1, on_rejection=callback)
    guard.try_acquire(123, content_length=2)

    assert lock_was_available == [True]


def test_rejection_callback_failure_does_not_change_guard_decision():
    def broken_callback(_actor_id, _decision, _length):
        raise OSError("audit storage unavailable")

    guard = RequestGuard(max_text_length=1, on_rejection=broken_callback)
    decision = guard.try_acquire(123, content_length=2)

    assert decision == GuardDecision(False, "message_too_long", category="text")
    assert guard._global_in_flight == 0


def test_allowed_request_does_not_emit_rejection_event():
    events = []
    guard = RequestGuard(
        min_interval_seconds=0,
        on_rejection=lambda *args: events.append(args),
    )

    decision = guard.try_acquire(123, content_length=5)
    guard.release(123)

    assert decision.allowed
    assert events == []



def test_total_rejection_can_be_counted_without_duplicate_moderation_callback():
    events = []
    guard = RequestGuard(
        min_interval_seconds=0,
        total_requests_per_minute=1,
        on_rejection=lambda user_id, decision, length: events.append(
            (user_id, decision.reason)
        ),
    )
    assert guard.try_acquire_total(123).allowed
    rejected = guard.try_acquire_total(123, audit_rejection=False)
    assert not rejected.allowed
    assert rejected.reason == "global_rate_limit"
    assert events == []



def test_category_half_limit_warning_is_emitted_once_without_rejection():
    warnings = []
    guard = RequestGuard(
        request_limits={"text": 5},
        min_interval_seconds=0,
        on_limit_warning=lambda *args: warnings.append(args),
    )
    for _ in range(3):
        decision = guard.try_acquire(123, category="text")
        assert decision.allowed
        guard.release(123)

    assert warnings == [(123, "text", 3, 5, None)]


def test_text_half_limit_warning_can_be_deferred_until_music_reclassification():
    warnings = []
    guard = RequestGuard(
        request_limits={"text": 5, "music": 3},
        min_interval_seconds=0,
        on_limit_warning=lambda *args: warnings.append(args),
    )
    first = guard.try_acquire(123, category="text", defer_limit_warning=True)
    assert first.allowed
    assert not warnings
    first_reclassified = guard.reclassify_request(
        123, first.request_id, category="music"
    )
    assert first_reclassified.allowed
    assert first_reclassified.limit_warning is False
    guard.release(123)

    second = guard.try_acquire(123, category="text", defer_limit_warning=True)
    assert second.allowed
    assert second.limit_warning is False
    second_reclassified = guard.reclassify_request(
        123, second.request_id, category="music"
    )
    assert second_reclassified.allowed
    assert second_reclassified.limit_warning is True
    assert warnings == []

    # The caller sends the warning only after the reclassified operation
    # has been accepted successfully.
    guard.notify_limit_warning(123, second_reclassified)
    guard.release(123)

    assert warnings == [(123, "music", 2, 3, None)]



def test_overall_warning_is_emitted_at_eight_of_ten_messages():
    warnings = []
    guard = RequestGuard(
        total_requests_per_minute=10,
        on_limit_warning=lambda *args: warnings.append(args),
    )
    for _ in range(8):
        assert guard.try_acquire_total(123, chat_id=456).allowed

    assert warnings == [(123, "overall", 8, 10, 456)]

def test_variadic_limit_warning_callback_keeps_legacy_five_argument_contract():
    warnings = []
    guard = RequestGuard(
        warning_thresholds={"text": 1},
        min_interval_seconds=0,
        on_limit_warning=lambda *args: warnings.append(args),
    )

    decision = guard.try_acquire(123, category="text", chat_id=456)

    assert decision.allowed
    assert warnings == [(123, "text", 1, 100, 456)]

