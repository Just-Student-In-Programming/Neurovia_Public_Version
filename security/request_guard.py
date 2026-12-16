"""Ограничивает частоту и ресурсоёмкость входящих запросов Telegram.

Лимитер не анализирует смысл сообщения. Окна частоты независимы по категориям,
а ограничения параллельной обработки общие для пользователя.
"""

import inspect
import logging
from collections import deque
from dataclasses import dataclass, field, replace
from threading import Lock
from time import monotonic
from typing import Callable


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GuardDecision:
    """Результат попытки зарезервировать ресурсы для одного запроса."""

    allowed: bool
    reason: str | None = None
    retry_after: float = 0.0
    request_id: int | None = None
    category: str | None = None
    chat_id: int | None = None
    moderation_handled: bool = False
    limit_warning: bool = False
    limit_count: int | None = None
    limit_value: int | None = None
    mute_until: str | None = None
    mute_seconds: int | None = None
    escalated: bool = False


@dataclass
class _UserState:
    requests: dict[str, deque] = field(default_factory=dict)
    total_requests: deque = field(default_factory=deque)
    total_limit_notified: bool = False
    category_last_request_at: dict[str, float] = field(default_factory=dict)
    last_request_at: float | None = None
    in_flight: int = 0
    last_seen_at: float = 0.0
    activity_lock: Lock = field(default_factory=Lock, repr=False, compare=False)
    activity_in_progress: int = 0
    activity_timestamps: dict[int, str] = field(default_factory=dict)


class RequestGuard:
    """Потокобезопасный ограничитель частоты и параллельной нагрузки в памяти.

    Успешный допуск получает внутренний request_id. После классификации намерения
    запрос можно атомарно перенести в другую категорию без изменения времени
    регистрации и резерва параллельной обработки.
    """

    def __init__(
        self,
        *,
        requests_per_minute: int = 100,
        total_requests_per_minute: int = 10,
        request_limits: dict[str, int] | None = None,
        warning_thresholds: dict[str, int] | None = None,
        exempt_user_ids: set[int] | frozenset[int] | None = None,
        min_interval_seconds: float = 0.6,
        max_text_length: int = 4000,
        max_concurrent_per_user: int = 2,
        max_concurrent_global: int = 8,
        window_seconds: float = 60.0,
        idle_state_ttl: float = 600.0,
        max_tracked_users: int = 5000,
        on_rejection: Callable[
            [int | None, GuardDecision, int | None], bool | None
        ] | None = None,
        on_limit_warning: Callable[..., None] | None = None,
        activity_recorder: Callable[..., dict] | None = None,
        activity_reclassifier: Callable[..., dict] | None = None,
    ) -> None:
        if requests_per_minute < 1:
            raise ValueError("requests_per_minute must be positive")
        if total_requests_per_minute < 1:
            raise ValueError("total_requests_per_minute must be positive")
        if min_interval_seconds < 0:
            raise ValueError("min_interval_seconds cannot be negative")
        if max_text_length < 1:
            raise ValueError("max_text_length must be positive")
        if max_concurrent_per_user < 1 or max_concurrent_global < 1:
            raise ValueError("concurrency limits must be positive")
        if window_seconds <= 0 or idle_state_ttl <= 0:
            raise ValueError("time windows must be positive")
        if max_tracked_users < 1:
            raise ValueError("max_tracked_users must be positive")
        if on_rejection is not None and not callable(on_rejection):
            raise TypeError("on_rejection must be callable")
        if on_limit_warning is not None and not callable(on_limit_warning):
            raise TypeError("on_limit_warning must be callable")
        if activity_recorder is not None and not callable(activity_recorder):
            raise TypeError("activity_recorder must be callable")
        if activity_reclassifier is not None and not callable(activity_reclassifier):
            raise TypeError("activity_reclassifier must be callable")

        limits = dict(request_limits or {})
        for category, limit in limits.items():
            if not isinstance(category, str) or not category.strip():
                raise ValueError("request limit categories must be non-empty strings")
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                raise ValueError("request category limits must be positive integers")

        self.requests_per_minute = requests_per_minute
        self.total_requests_per_minute = total_requests_per_minute
        self.request_limits = limits
        self._warning_thresholds = dict(warning_thresholds or {})
        self._exempt_user_ids = frozenset(exempt_user_ids or ())
        for category, threshold in self._warning_thresholds.items():
            limit = limits.get(category, requests_per_minute)
            if not isinstance(threshold, int) or isinstance(threshold, bool) or not 1 <= threshold <= limit:
                raise ValueError("warning thresholds must be between 1 and the category limit")
        self.min_interval_seconds = min_interval_seconds
        self.max_text_length = max_text_length
        self.max_concurrent_per_user = max_concurrent_per_user
        self.max_concurrent_global = max_concurrent_global
        self.window_seconds = window_seconds
        self.idle_state_ttl = idle_state_ttl
        self.max_tracked_users = max_tracked_users
        self._on_rejection = on_rejection
        self._on_limit_warning = on_limit_warning
        self._limit_warning_callback_arity = 5
        if on_limit_warning is not None:
            try:
                callback_parameters = inspect.signature(on_limit_warning).parameters.values()
                self._limit_warning_callback_arity = sum(
                    parameter.kind in {
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    }
                    for parameter in callback_parameters
                )
            except (TypeError, ValueError):
                # Opaque callables retain the legacy five-argument contract.
                self._limit_warning_callback_arity = 5
        self._activity_recorder = activity_recorder
        self._activity_reclassifier = activity_reclassifier

        self._users: dict[int, _UserState] = {}
        self._global_in_flight = 0
        self._next_request_id = 1
        self._lock = Lock()

    def _notify_rejection(
        self,
        user_id: int | None,
        decision: GuardDecision,
        content_length: int | None,
    ) -> GuardDecision:
        handled = False
        if self._on_rejection is not None:
            try:
                handled = bool(self._on_rejection(user_id, decision, content_length))
            except Exception:
                logger.exception("RequestGuard rejection audit callback failed.")
        return replace(decision, moderation_handled=handled)

    def notify_limit_warning(self, user_id: int, decision: GuardDecision) -> None:
        """Отправляет предупреждение при достижении настроенного порога категории."""
        if not decision.limit_warning or self._on_limit_warning is None:
            return
        try:
            self._on_limit_warning(
                user_id,
                decision.category or "text",
                decision.limit_count or 0,
                decision.limit_value or 0,
                decision.chat_id,
                *(
                    (decision.retry_after,)
                    if self._limit_warning_callback_arity >= 6
                    else ()
                ),
            )
        except Exception:
            logger.exception(
                "RequestGuard limit warning callback failed | user_id=%s category=%s",
                user_id,
                decision.category,
            )

    def _prune_requests(self, state: _UserState, now: float) -> None:
        while state.total_requests and now - state.total_requests[0] >= self.window_seconds:
            state.total_requests.popleft()
        if len(state.total_requests) < self.total_requests_per_minute:
            state.total_limit_notified = False
        for category, last_request_at in list(state.category_last_request_at.items()):
            if now - last_request_at >= max(self.window_seconds, self.idle_state_ttl):
                state.category_last_request_at.pop(category, None)
        for category, requests in list(state.requests.items()):
            while requests and now - requests[0][1] >= self.window_seconds:
                expired_request_id, _ = requests.popleft()
                state.activity_timestamps.pop(expired_request_id, None)
            if not requests:
                state.requests.pop(category, None)

    def try_acquire(
        self,
        user_id: int,
        *,
        content_length: int = 0,
        category: str = "text",
        count_request: bool = True,
        reserve_concurrency: bool = True,
        audit_rejection: bool = True,
        chat_id: int | None = None,
        cooldown_seconds: float | None = None,
        defer_limit_warning: bool = False,
        check_min_interval: bool = True,
    ) -> GuardDecision:
        """Проверяет лимиты категории, период ожидания и доступную параллельную ёмкость."""
        if (
            not isinstance(user_id, int)
            or isinstance(user_id, bool)
            or user_id <= 0
        ):
            return self._notify_rejection(
                None, GuardDecision(False, "invalid_user"), None
            )
        if (
            not isinstance(content_length, int)
            or isinstance(content_length, bool)
            or content_length < 0
        ):
            return self._notify_rejection(
                user_id, GuardDecision(False, "invalid_content_length"), None
            )
        if not isinstance(category, str) or not category.strip():
            return self._notify_rejection(
                user_id, GuardDecision(False, "invalid_category"), content_length
            )
        if content_length > self.max_text_length:
            return self._notify_rejection(
                user_id,
                GuardDecision(False, "message_too_long", category=category, chat_id=chat_id),
                content_length,
            )
        if cooldown_seconds is not None and (
            isinstance(cooldown_seconds, bool)
            or not isinstance(cooldown_seconds, (int, float))
            or cooldown_seconds < 0
        ):
            return self._notify_rejection(
                user_id,
                GuardDecision(False, "invalid_cooldown", category=category, chat_id=chat_id),
                content_length,
            )

        now = monotonic()
        rejected: GuardDecision | None = None
        request_id = None
        limit_warning = False
        limit_count = None
        limit_value = None
        retry_after = 0.0
        activity_required = (
            count_request
            and user_id not in self._exempt_user_ids
            and self._activity_recorder is not None
        )
        activity_state = None
        activity_lock = None
        activity_capacity_unavailable = False

        # Persistent moderation writes are serialized per user, but never run
        # while the process-wide state lock is held.
        if activity_required:
            with self._lock:
                self._prune(now)
                activity_state = self._users.get(user_id)
                if activity_state is None and len(self._users) < self.max_tracked_users:
                    activity_state = _UserState(last_seen_at=now)
                    self._users[user_id] = activity_state
                if activity_state is not None:
                    activity_state.activity_in_progress += 1
                    activity_lock = activity_state.activity_lock
                else:
                    activity_capacity_unavailable = True
            if activity_lock is not None:
                activity_lock.acquire()
                # Do not evaluate cooldowns using a timestamp captured before
                # waiting behind another request from the same user.
                now = monotonic()

        should_record_activity = False
        activity_timestamp = None
        try:
            with self._lock:
                self._prune(now)
                state = self._users.get(user_id)
                if state is None:
                    if activity_capacity_unavailable or len(self._users) >= self.max_tracked_users:
                        rejected = GuardDecision(
                            False, "capacity_unavailable", 5.0,
                            category=category, chat_id=chat_id,
                        )
                    else:
                        state = _UserState(last_seen_at=now)
                        self._users[user_id] = state

                if rejected is None and state is not None:
                    self._prune_requests(state, now)
                    requests = state.requests.get(category, deque())
                    if reserve_concurrency and state.in_flight >= self.max_concurrent_per_user:
                        rejected = GuardDecision(
                            False, "user_concurrency_limit", 2.0,
                            category=category, chat_id=chat_id,
                        )
                    elif reserve_concurrency and self._global_in_flight >= self.max_concurrent_global:
                        rejected = GuardDecision(
                            False, "global_concurrency_limit", 2.0,
                            category=category, chat_id=chat_id,
                        )
                    elif (
                        check_min_interval
                        and count_request
                        and user_id not in self._exempt_user_ids
                        and state.last_request_at is not None
                    ):
                        elapsed = now - state.last_request_at
                        if elapsed < self.min_interval_seconds:
                            rejected = GuardDecision(
                                False, "request_too_frequent",
                                self.min_interval_seconds - elapsed,
                                category=category, chat_id=chat_id,
                            )

                    if rejected is None and cooldown_seconds is not None and user_id not in self._exempt_user_ids:
                        previous_category_request = state.category_last_request_at.get(category)
                        if previous_category_request is not None:
                            elapsed = now - previous_category_request
                            if elapsed < cooldown_seconds:
                                rejected = GuardDecision(
                                    False, "category_cooldown",
                                    cooldown_seconds - elapsed,
                                    category=category, chat_id=chat_id,
                                )

                    limit = self.request_limits.get(category, self.requests_per_minute)
                    activity_result = None
                    if rejected is None and activity_required:
                        should_record_activity = True
                    elif (
                        rejected is None
                        and count_request
                        and user_id not in self._exempt_user_ids
                        and self._activity_recorder is None
                        and len(requests) >= limit
                    ):
                        retry_after = max(
                            0.0, self.window_seconds - (now - requests[0][1])
                        )
                        rejected = GuardDecision(
                            False, "rate_limit", retry_after,
                            category=category, chat_id=chat_id,
                        )

                    if rejected is None and not should_record_activity:
                        if count_request:
                            next_count = len(requests) + 1
                            limit_warning = next_count == self._warning_thresholds.get(
                                category, (limit + 1) // 2
                            )
                            limit_count = next_count
                            limit_value = limit
                            request_id = self._next_request_id
                            self._next_request_id += 1
                            state.requests.setdefault(category, requests).append(
                                (request_id, now)
                            )
                            retry_after = max(
                                0.0, self.window_seconds - (now - requests[0][1])
                            )
                            state.last_request_at = now
                        if cooldown_seconds is not None:
                            state.category_last_request_at[category] = now
                        state.last_seen_at = now
                        if reserve_concurrency:
                            state.in_flight += 1
                            self._global_in_flight += 1

            if should_record_activity:
                try:
                    activity_result = self._activity_recorder(
                        user_id,
                        action=category,
                        limit=limit,
                        warning_at=self._warning_thresholds.get(
                            category, (limit + 1) // 2
                        ),
                        enforce_mute=True,
                    )
                except Exception:
                    logger.exception(
                        "RequestGuard persistent activity recording failed | user_id=%s category=%s",
                        user_id, category,
                    )
                    rejected = GuardDecision(
                        False, "activity_store_unavailable",
                        category=category, chat_id=chat_id,
                    )

                if rejected is None and activity_result is not None:
                    status = activity_result.get("status")
                    if status in {"short_muted", "long_muted"}:
                        rejected = GuardDecision(
                            False, "moderation_mute",
                            retry_after=float(activity_result.get("mute_seconds") or 60),
                            category=category, chat_id=chat_id,
                            limit_count=activity_result.get("count_60s"),
                            limit_value=limit,
                            mute_until=activity_result.get("mute_until"),
                            mute_seconds=activity_result.get("mute_seconds"),
                            escalated=bool(activity_result.get("escalated")),
                        )
                    elif status == "muted":
                        rejected = GuardDecision(
                            False, "active_mute",
                            category=category, chat_id=chat_id,
                            mute_until=activity_result.get("mute_until"),
                            mute_seconds=activity_result.get("mute_seconds"),
                        )
                    elif not activity_result.get("allowed", True):
                        rejected = GuardDecision(
                            False, "rate_limit",
                            float(activity_result.get("retry_after") or self.window_seconds),
                            category=category, chat_id=chat_id,
                            limit_count=activity_result.get("count_60s"),
                            limit_value=limit,
                        )
                    else:
                        limit_warning = bool(activity_result.get("warning"))
                        limit_count = activity_result.get("count_60s")
                        limit_value = limit
                        activity_timestamp = activity_result.get("timestamp")
                        retry_after = float(activity_result.get("retry_after") or 0.0)

                if rejected is None:
                    with self._lock:
                        state = self._users.get(user_id)
                        if state is None:
                            rejected = GuardDecision(
                                False, "capacity_unavailable", 5.0,
                                category=category, chat_id=chat_id,
                            )
                        elif reserve_concurrency and state.in_flight >= self.max_concurrent_per_user:
                            rejected = GuardDecision(
                                False, "user_concurrency_limit", 2.0,
                                category=category, chat_id=chat_id,
                            )
                        elif reserve_concurrency and self._global_in_flight >= self.max_concurrent_global:
                            rejected = GuardDecision(
                                False, "global_concurrency_limit", 2.0,
                                category=category, chat_id=chat_id,
                            )
                        else:
                            self._prune_requests(state, now)
                            requests = state.requests.get(category, deque())
                            if count_request:
                                if activity_result is None:
                                    next_count = len(requests) + 1
                                    limit_warning = next_count == self._warning_thresholds.get(
                                        category, (limit + 1) // 2
                                    )
                                    limit_count = next_count
                                else:
                                    next_count = int(limit_count or len(requests) + 1)
                                limit_value = limit
                                request_id = self._next_request_id
                                self._next_request_id += 1
                                state.requests.setdefault(category, requests).append(
                                    (request_id, now)
                                )
                                if activity_result is None and requests:
                                    retry_after = max(
                                        0.0, self.window_seconds - (now - requests[0][1])
                                    )
                                if isinstance(activity_timestamp, str):
                                    state.activity_timestamps[request_id] = activity_timestamp
                                state.last_request_at = now
                            if cooldown_seconds is not None:
                                state.category_last_request_at[category] = now
                            state.last_seen_at = now
                            if reserve_concurrency:
                                state.in_flight += 1
                                self._global_in_flight += 1
        finally:
            if activity_lock is not None:
                with self._lock:
                    activity_state.activity_in_progress = max(
                        0, activity_state.activity_in_progress - 1
                    )
                activity_lock.release()

        if rejected is not None:
            if audit_rejection:
                return self._notify_rejection(user_id, rejected, content_length)
            return rejected
        decision = GuardDecision(
            True,
            request_id=request_id,
            category=category,
            chat_id=chat_id,
            limit_warning=limit_warning,
            limit_count=limit_count,
            limit_value=limit_value,
            retry_after=retry_after,
        )
        if limit_warning and not defer_limit_warning:
            self.notify_limit_warning(user_id, decision)
        return decision

    def try_acquire_total(
        self,
        user_id: int,
        *,
        chat_id: int | None = None,
        audit_rejection: bool = True,
        defer_limit_warning: bool = False,
    ) -> GuardDecision:
        """Учитывает входящий апдейт Telegram в общем окне запросов пользователя."""
        if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
            return self._notify_rejection(
                None,
                GuardDecision(False, "invalid_user", category="overall", chat_id=chat_id),
                None,
            )

        now = monotonic()
        rejected = None
        limit_warning = False
        limit_count = None
        retry_after = 0.0
        with self._lock:
            self._prune(now)
            state = self._users.get(user_id)
            if state is None:
                if len(self._users) >= self.max_tracked_users:
                    rejected = GuardDecision(
                        False, "capacity_unavailable", 5.0,
                        category="overall", chat_id=chat_id,
                    )
                else:
                    state = _UserState()
                    self._users[user_id] = state
            if rejected is None and state is not None:
                self._prune_requests(state, now)
                if user_id not in self._exempt_user_ids and len(state.total_requests) >= self.total_requests_per_minute:
                    retry_after = max(
                        0.0, self.window_seconds - (now - state.total_requests[0])
                    )
                    rejected = GuardDecision(
                        False, "global_rate_limit", retry_after,
                        category="overall", chat_id=chat_id,
                    )
                else:
                    limit_count = len(state.total_requests) + 1
                    # The shared warning is deliberately later than category warnings:
                    # with the default limit of 10 it is sent on request 8.
                    limit_warning = limit_count == max(1, self.total_requests_per_minute - 2)
                    state.total_requests.append(now)
                    retry_after = max(
                        0.0, self.window_seconds - (now - state.total_requests[0])
                    )
                    state.last_seen_at = now
        if rejected is not None:
            if rejected.reason != "global_rate_limit":
                if audit_rejection:
                    return self._notify_rejection(user_id, rejected, None)
                return rejected

            notify = False
            with self._lock:
                state = self._users.get(user_id)
                if state is not None and not state.total_limit_notified:
                    state.total_limit_notified = True
                    notify = True
            if audit_rejection and notify:
                return self._notify_rejection(user_id, rejected, None)
            # With deferred auditing, the first rejection remains unhandled
            # for the coordinator; subsequent rejects stay deduplicated.
            return replace(rejected, moderation_handled=not notify)
        decision = GuardDecision(
            True,
            category="overall",
            chat_id=chat_id,
            limit_warning=limit_warning,
            limit_count=limit_count,
            limit_value=self.total_requests_per_minute,
            retry_after=retry_after,
        )
        if limit_warning and not defer_limit_warning:
            self.notify_limit_warning(user_id, decision)
        return decision

    def reclassify_request(
        self,
        user_id: int,
        request_id: int | None,
        *,
        category: str,
        chat_id: int | None = None,
    ) -> GuardDecision:
        """Переносит учтённый запрос в другую категорию без повторного списания."""
        if (
            not isinstance(user_id, int)
            or isinstance(user_id, bool)
            or user_id <= 0
            or not isinstance(request_id, int)
            or isinstance(request_id, bool)
            or request_id <= 0
            or not isinstance(category, str)
            or not category.strip()
        ):
            return GuardDecision(False, "invalid_request_lease")

        with self._lock:
            activity_state = self._users.get(user_id)
            if activity_state is None:
                return GuardDecision(False, "request_lease_not_found")
            activity_state.activity_in_progress += 1
            activity_lock = activity_state.activity_lock
        activity_lock.acquire()
        try:
            now = monotonic()
            with self._lock:
                state = self._users.get(user_id)
                if state is not activity_state:
                    return GuardDecision(False, "request_lease_not_found")
                self._prune_requests(state, now)

                source_category = None
                request_entry = None
                for saved_category, requests in state.requests.items():
                    for entry in requests:
                        if entry[0] == request_id:
                            source_category = saved_category
                            request_entry = entry
                            break
                    if request_entry is not None:
                        break

                if request_entry is None:
                    return GuardDecision(False, "request_lease_not_found")
                if source_category == category:
                    return GuardDecision(
                        True,
                        request_id=request_id,
                        category=category,
                        chat_id=chat_id,
                        retry_after=max(
                            0.0, self.window_seconds - (now - request_entry[1])
                        ),
                    )

                limit = self.request_limits.get(category, self.requests_per_minute)
                activity_timestamp = state.activity_timestamps.get(request_id)

            # The per-user activity lock preserves ordering while SQLite work
            # runs outside the process-wide RequestGuard lock.
            persistent_result = None
            if activity_timestamp and self._activity_reclassifier is not None:
                try:
                    persistent_result = self._activity_reclassifier(
                        user_id,
                        source_action=source_category,
                        action=category,
                        timestamp=activity_timestamp,
                        limit=limit,
                        warning_at=self._warning_thresholds.get(
                            category, (limit + 1) // 2
                        ),
                        enforce_mute=True,
                    )
                except Exception:
                    logger.exception(
                        "RequestGuard persistent activity reclassification failed | user_id=%s source=%s target=%s",
                        user_id, source_category, category,
                    )
                    return GuardDecision(
                        False, "activity_store_unavailable",
                        category=category, chat_id=chat_id,
                    )

            rejected = None
            limit_warning = False
            limit_count = None
            limit_value = None
            retry_after = 0.0
            with self._lock:
                state = self._users.get(user_id)
                if state is not activity_state:
                    return GuardDecision(False, "request_lease_not_found")
                self._prune_requests(state, now)
                request_entry = next(
                    (
                        entry
                        for requests in state.requests.values()
                        for entry in requests
                        if entry[0] == request_id
                    ),
                    None,
                )
                if request_entry is None:
                    if persistent_result is None:
                        return GuardDecision(False, "request_lease_not_found")
                    status = persistent_result.get("status")
                    if status in {"short_muted", "long_muted"}:
                        rejected = GuardDecision(
                            False, "moderation_mute",
                            retry_after=float(persistent_result.get("mute_seconds") or 60),
                            category=category, chat_id=chat_id,
                            limit_count=persistent_result.get("count_60s"),
                            limit_value=limit,
                            mute_until=persistent_result.get("mute_until"),
                            mute_seconds=persistent_result.get("mute_seconds"),
                            escalated=bool(persistent_result.get("escalated")),
                        )
                    elif status == "muted":
                        rejected = GuardDecision(
                            False, "active_mute",
                            category=category, chat_id=chat_id,
                            mute_until=persistent_result.get("mute_until"),
                            mute_seconds=persistent_result.get("mute_seconds"),
                        )
                    elif not persistent_result.get("allowed", True):
                        rejected = GuardDecision(
                            False, "rate_limit",
                            float(persistent_result.get("retry_after") or self.window_seconds),
                            category=category, chat_id=chat_id,
                            limit_count=persistent_result.get("count_60s"),
                            limit_value=limit,
                        )
                    else:
                        return GuardDecision(
                            True,
                            request_id=request_id,
                            category=category,
                            chat_id=chat_id,
                            limit_warning=bool(persistent_result.get("warning")),
                            limit_count=persistent_result.get("count_60s"),
                            limit_value=limit,
                            retry_after=float(persistent_result.get("retry_after") or 0.0),
                        )
                else:
                    source_category = next(
                        saved_category
                        for saved_category, requests in state.requests.items()
                        if request_entry in requests
                    )
                    state.requests[source_category].remove(request_entry)
                    if not state.requests[source_category]:
                        state.requests.pop(source_category, None)
                    state.activity_timestamps.pop(request_id, None)

                    if persistent_result is not None:
                        status = persistent_result.get("status")
                        if status in {"short_muted", "long_muted"}:
                            rejected = GuardDecision(
                                False, "moderation_mute",
                                retry_after=float(persistent_result.get("mute_seconds") or 60),
                                category=category, chat_id=chat_id,
                                limit_count=persistent_result.get("count_60s"),
                                limit_value=limit,
                                mute_until=persistent_result.get("mute_until"),
                                mute_seconds=persistent_result.get("mute_seconds"),
                                escalated=bool(persistent_result.get("escalated")),
                            )
                        elif status == "muted":
                            rejected = GuardDecision(
                                False, "active_mute",
                                category=category, chat_id=chat_id,
                                mute_until=persistent_result.get("mute_until"),
                                mute_seconds=persistent_result.get("mute_seconds"),
                            )
                        elif not persistent_result.get("allowed", True):
                            rejected = GuardDecision(
                                False, "rate_limit",
                                float(persistent_result.get("retry_after") or self.window_seconds),
                                category=category, chat_id=chat_id,
                                limit_count=persistent_result.get("count_60s"),
                                limit_value=limit,
                            )
                        else:
                            limit_warning = bool(persistent_result.get("warning"))
                            limit_count = persistent_result.get("count_60s")
                            limit_value = limit
                            retry_after = float(persistent_result.get("retry_after") or 0.0)

                    target = state.requests.setdefault(category, deque())
                    if (
                        rejected is None
                        and user_id not in self._exempt_user_ids
                        and len(target) >= limit
                    ):
                        retry_after = max(
                            0.0, self.window_seconds - (now - target[0][1])
                        )
                        rejected = GuardDecision(
                            False, "rate_limit", retry_after,
                            category=category, chat_id=chat_id,
                        )
                    elif rejected is None:
                        next_count = len(target) + 1
                        if persistent_result is None:
                            limit_warning = next_count == self._warning_thresholds.get(
                                category, (limit + 1) // 2
                            )
                            limit_count = next_count
                        limit_value = limit
                        target.append(request_entry)
                        if persistent_result is None and target:
                            retry_after = max(
                                0.0, self.window_seconds - (now - target[0][1])
                            )
                        state.last_seen_at = now

            if rejected is not None:
                return self._notify_rejection(user_id, rejected, None)
            return GuardDecision(
                True,
                request_id=request_id,
                category=category,
                chat_id=chat_id,
                limit_warning=limit_warning,
                limit_count=limit_count,
                limit_value=limit_value,
                retry_after=retry_after,
            )
        finally:
            with self._lock:
                activity_state.activity_in_progress = max(
                    0, activity_state.activity_in_progress - 1
                )
            activity_lock.release()

    def release(self, user_id: int) -> None:
        """Освобождает ранее зарезервированный слот параллельной обработки."""
        if (
            not isinstance(user_id, int)
            or isinstance(user_id, bool)
            or user_id <= 0
        ):
            return
        with self._lock:
            state = self._users.get(user_id)
            if state is None or state.in_flight <= 0:
                return
            state.in_flight -= 1
            self._global_in_flight = max(0, self._global_in_flight - 1)
            state.last_seen_at = monotonic()

    def _prune(self, now: float) -> None:
        expired = []
        for user_id, state in self._users.items():
            self._prune_requests(state, now)
            if (
                state.in_flight == 0
                and state.activity_in_progress == 0
                and now - state.last_seen_at >= self.idle_state_ttl
            ):
                expired.append(user_id)
        for user_id in expired:
            del self._users[user_id]
