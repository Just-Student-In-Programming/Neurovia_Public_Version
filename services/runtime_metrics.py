"""Persistent, privacy-preserving runtime and Groq usage counters."""

from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timezone
import math
from threading import RLock
from typing import Any

from core.timezone_config import BOT_TZ
from storage.sqlite_metrics_store import SQLiteRuntimeMetricsStore


_current_user_id: ContextVar[int | None] = ContextVar("neurovia_user_id", default=None)
_instance = None
_instance_lock = RLock()


def set_current_user(user_id: int | None):
    """Set the context-local user ID, normalizing invalid IDs to None."""
    valid_user = (
        isinstance(user_id, int)
        and not isinstance(user_id, bool)
        and user_id > 0
    )
    return _current_user_id.set(user_id if valid_user else None)


def reset_current_user(token) -> None:
    """Restore the context-local user ID from a saved token."""
    _current_user_id.reset(token)


def current_user_id() -> int | None:
    """Return the user ID associated with the current execution context."""
    return _current_user_id.get()


class RuntimeMetrics:
    """Stores aggregate counters only; never stores prompts, replies, or API secrets."""

    def __init__(self, database_path=None, *, path=None):
        # Keep the former `path=` keyword available while standardizing on
        # `database_path=` across all repositories.
        if database_path is not None and path is not None:
            raise ValueError("Укажи только один параметр: database_path или path.")
        if database_path is None:
            database_path = path
        if database_path is None:
            from config import DATABASE_PATH
            database_path = DATABASE_PATH
        self.store = SQLiteRuntimeMetricsStore(database_path)

    @staticmethod
    def _now():
        return datetime.now(timezone.utc)

    @classmethod
    def _day(cls):
        return cls._now().astimezone(BOT_TZ).date().isoformat()

    @staticmethod
    def _valid_user_id(user_id: int | None) -> bool:
        return (
            isinstance(user_id, int)
            and not isinstance(user_id, bool)
            and user_id > 0
        )

    @classmethod
    def _is_admin_user(cls, user_id: int | None) -> bool:
        if not cls._valid_user_id(user_id):
            return False
        from config import ADMIN_IDS
        return user_id in ADMIN_IDS

    def record_user_request(self, user_id: int | None = None) -> None:
        """Count one incoming non-admin user message or inline-button action."""
        if self._is_admin_user(user_id):
            return
        normalized_user_id = user_id if self._valid_user_id(user_id) else None
        self.store.record_user_request(normalized_user_id, self._now())

    def record_request(
        self,
        status: str,
        user_id: int | None = None,
        *,
        feature: str | None = None,
    ) -> None:
        """Record the outcome of an already-counted non-admin request."""
        if self._is_admin_user(user_id):
            return
        delegated = status == "music_search_started"
        is_error = status not in {"success", "music_search_started"}
        normalized_user_id = user_id if self._valid_user_id(user_id) else None
        self.store.record_request(
            is_error=is_error,
            is_delegated=delegated,
            user_id=normalized_user_id,
            now=self._now(),
            feature=feature,
        )

    def record_feature_event(
        self,
        feature: str,
        *,
        is_error: bool,
        user_id: int | None = None,
    ) -> None:
        """Record a non-AI product feature outcome for daily reporting."""
        if self._is_admin_user(user_id):
            return
        normalized_user_id = (
            user_id if self._valid_user_id(user_id) else None
        )
        self.store.record_feature_event(
            feature=feature,
            is_error=is_error,
            user_id=normalized_user_id,
            now=self._now(),
        )

    def record_usage(self, model: str | None, usage: Any, user_id: int | None = None, usage_type: str = "unknown") -> None:
        """Persist aggregate token usage while excluding admin requests from user statistics."""
        if usage is None:
            return

        def read(name):
            value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return 0
            try:
                return max(0, int(value))
            except (TypeError, ValueError, OverflowError):
                return 0

        prompt = read("prompt_tokens")
        completion = read("completion_tokens")
        total = read("total_tokens") or prompt + completion
        if not (prompt or completion or total):
            return

        is_admin = self._is_admin_user(user_id)
        normalized_user_id = (
            None if is_admin else
            user_id if self._valid_user_id(user_id) else None
        )
        self.store.record_usage(
            model=model,
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
            user_id=normalized_user_id,
            now=self._now(),
            usage_type=usage_type,
            include_user_stats=not is_admin,
        )

    def record_llm_latency(self, latency_ms: float) -> None:
        """Record a valid finite, non-negative LLM latency sample."""
        if isinstance(latency_ms, bool):
            return
        try:
            sample = float(latency_ms)
        except (TypeError, ValueError, OverflowError):
            return
        if not math.isfinite(sample) or sample < 0:
            return
        self.store.record_latency_sample(sample, self._now())

    def record_llm_response(self, latency_ms: float) -> None:
        """Record a valid finite, non-negative LLM response duration."""
        if isinstance(latency_ms, bool):
            return
        try:
            duration = float(latency_ms)
        except (TypeError, ValueError, OverflowError):
            return
        if not math.isfinite(duration) or duration < 0:
            return
        self.store.record_response(duration, self._now())

    def record_llm_error(self, model: str | None, exc: Exception) -> None:
        """Persist a sanitized summary of an LLM request failure."""
        raw_status = getattr(exc, "status_code", None)
        status_code = (
            raw_status
            if isinstance(raw_status, int) and not isinstance(raw_status, bool)
            else None
        )
        self.store.record_error({
            "at": self._now().isoformat(),
            "model": str(model or "unknown")[:80],
            "error_type": type(exc).__name__[:48],
            "status_code": status_code,
        })

    def record_rate_limits(self, headers) -> None:
        """Persist only the recognized rate-limit response headers, bounded for safe storage."""
        if not headers:
            return

        values = {}
        for key in SQLiteRuntimeMetricsStore._RATE_LIMIT_COLUMNS:
            try:
                value = headers.get(key)
            except Exception:
                value = None
            if value is not None:
                values[key] = str(value)[:80]
        if values:
            self.store.record_rate_limits(values, self._now())

    def snapshot(self) -> dict:
        """Return aggregate metrics with the documented admin-exclusion scope."""
        snapshot = self.store.snapshot(self._now())
        snapshot["user_stats_exclude_admins"] = True
        return snapshot


def get_runtime_metrics() -> RuntimeMetrics:
    """Return the process-wide runtime metrics manager singleton."""
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = RuntimeMetrics()
        return _instance
