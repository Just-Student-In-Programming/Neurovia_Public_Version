"""Model-specific, persistent quota reservations for Groq chat and Whisper."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from storage.sqlite_groq_quota import (
    GroqQuotaExceeded,
    QuotaSnapshot,
    QuotaSnapshotValue,
    SQLiteGroqQuotaStore,
)


class GroqQuotaManager:
    """Apply per-model request/token and Whisper audio-duration quotas."""

    def __init__(
        self,
        store: SQLiteGroqQuotaStore,
        limits_by_model: dict[str, dict[str, int]],
        *,
        safety_margin: float = 0.9,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not 0 < safety_margin <= 1:
            raise ValueError("safety_margin must be in the interval (0, 1]")
        if not limits_by_model:
            raise ValueError("At least one Groq model quota must be configured")
        for model, limits in limits_by_model.items():
            required = {"rpm", "rpd"}
            required |= {"audio_hour", "audio_day"} if "audio_hour" in limits else {"tpm", "tpd"}
            if not model or any(
                not isinstance(limits.get(key), int)
                or isinstance(limits.get(key), bool)
                or limits[key] < 1
                for key in required
            ):
                raise ValueError(f"Invalid Groq quota configuration for model {model!r}")
        self.store = store
        self.limits_by_model = {
            model: dict(limits) for model, limits in limits_by_model.items()
        }
        self.safety_margin = safety_margin
        self._clock = clock

    @classmethod
    def from_config(
        cls,
        database_path: str | Path | None = None,
    ) -> "GroqQuotaManager":
        """Build a quota manager using the active application configuration."""
        import config

        if database_path is None:
            database_path = config.DATABASE_PATH
        limits = {
            config.GROQ_CHAT_MODEL: {
                "rpm": config.GROQ_CHAT_RPM,
                "rpd": config.GROQ_CHAT_RPD,
                "tpm": config.GROQ_CHAT_TPM,
                "tpd": config.GROQ_CHAT_TPD,
            },
            config.GROQ_CLASSIFIER_MODEL: {
                "rpm": config.GROQ_CLASSIFIER_RPM,
                "rpd": config.GROQ_CLASSIFIER_RPD,
                "tpm": config.GROQ_CLASSIFIER_TPM,
                "tpd": config.GROQ_CLASSIFIER_TPD,
            },
            config.GROQ_VISION_MODEL: {
                "rpm": config.GROQ_VISION_RPM,
                "rpd": config.GROQ_VISION_RPD,
                "tpm": config.GROQ_VISION_TPM,
                "tpd": config.GROQ_VISION_TPD,
            },
            config.GROQ_WHISPER_MODEL: {
                "rpm": config.GROQ_WHISPER_RPM,
                "rpd": config.GROQ_WHISPER_RPD,
                "audio_hour": config.GROQ_WHISPER_AUDIO_SECONDS_PER_HOUR,
                "audio_day": config.GROQ_WHISPER_AUDIO_SECONDS_PER_DAY,
            },
        }
        return cls(
            SQLiteGroqQuotaStore(database_path),
            limits,
            safety_margin=config.GROQ_QUOTA_SAFETY_MARGIN,
        )

    def reserve_chat(self, model: str, estimated_tokens: int) -> str:
        """Reserve request and estimated-token capacity before a Groq chat call."""
        limits = self._limits_for(model, kind="chat")
        return self.store.reserve(
            model=model,
            kind="chat",
            now=self._clock(),
            limits=limits,
            safety_margin=self.safety_margin,
            estimated_tokens=max(1, int(estimated_tokens)),
        )

    def reserve_whisper(self, model: str, audio_seconds: float) -> str:
        """Reserve request and audio-duration capacity before a Whisper call."""
        limits = self._limits_for(model, kind="whisper")
        seconds = float(audio_seconds)
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("audio_seconds must be a positive finite number")
        return self.store.reserve(
            model=model,
            kind="whisper",
            now=self._clock(),
            limits=limits,
            safety_margin=self.safety_margin,
            audio_seconds=seconds,
        )

    def claim_alert(self, alert_key: str, now: float, cooldown_seconds: float) -> bool:
        """Atomically claim an alert key for the requested cooldown window."""
        return self.store.claim_alert(alert_key, now, cooldown_seconds)

    def release_alert(self, alert_key: str, claimed_at: float) -> None:
        """Release a previously claimed alert key after failed delivery."""
        self.store.release_alert(alert_key, claimed_at)

    @staticmethod
    def _effective_limit(value: int, safety_margin: float) -> int:
        return SQLiteGroqQuotaStore._effective_limit(value, safety_margin)

    def usage_snapshot(self) -> QuotaSnapshot:
        """Expose local quota usage and effective limits for admin diagnostics."""
        usage = self.store.usage_snapshot(self.limits_by_model, self._clock())
        result: QuotaSnapshot = {}
        for model, values in usage.items():
            limits = self.limits_by_model[model]
            snapshot: dict[str, QuotaSnapshotValue] = dict(values)
            snapshot["model"] = model
            if values["kind"] == "whisper":
                snapshot["limits"] = {
                    "rpm": self._effective_limit(limits["rpm"], self.safety_margin),
                    "rpd": self._effective_limit(limits["rpd"], self.safety_margin),
                    "audio_hour": self._effective_limit(limits["audio_hour"], self.safety_margin),
                    "audio_day": self._effective_limit(limits["audio_day"], self.safety_margin),
                }
            else:
                snapshot["limits"] = {
                    key: self._effective_limit(limits[key], self.safety_margin)
                    for key in ("rpm", "rpd", "tpm", "tpd")
                }
            result[model] = snapshot
        return result

    def mark_dispatched(self, reservation_id: str) -> int:
        """Record the request's provider dispatch order before network I/O."""
        return self.store.mark_dispatched(reservation_id)

    def finalize_chat(self, reservation_id: str, actual_tokens: int | None) -> None:
        """Reconcile a chat reservation with actual token usage after the provider call."""
        self.store.finalize(
            reservation_id,
            actual_tokens=(
                max(0, int(actual_tokens))
                if isinstance(actual_tokens, (int, float)) and not isinstance(actual_tokens, bool)
                else None
            ),
        )

    def finalize_whisper(self, reservation_id: str, audio_seconds: float) -> None:
        """Reconcile a Whisper reservation with the processed audio duration."""
        self.store.finalize(
            reservation_id,
            audio_seconds=max(0.0, float(audio_seconds)),
        )

    def mark_rate_limited(
        self,
        model: str,
        reservation_id: str,
        retry_after: float | None,
    ) -> None:
        """Record provider throttling and its reset window for subsequent reservations."""
        self.store.set_cooldown(
            model,
            retry_after,
            self._clock(),
            reservation_id,
        )

    def mark_uncertain(self, reservation_id: str) -> None:
        """Keep a reservation charged when the provider outcome or usage is unknown."""
        # Keep the estimate reserved: a transport failure can happen after the
        # provider accepted the request, so releasing it could oversubscribe.
        self.store.finalize(reservation_id, status="unknown")

    def release_reservation(self, reservation_id: str) -> None:
        """Release quota when dispatch or provider validation proves no inference occurred."""
        self.store.release_reservation(reservation_id)

    def observe_headers(
        self,
        model: str,
        headers: Mapping[str, str],
        reservation_id: str | None = None,
    ) -> None:
        """Update persisted quota windows from rate-limit headers returned by Groq."""
        if not headers:
            return

        def read_int(name: str) -> int | None:
            try:
                value = headers.get(name)
                if value is None:
                    return None
                parsed = int(value)
                return parsed if parsed >= 0 else None
            except (AttributeError, TypeError, ValueError):
                return None

        now = self._clock()
        values = {
            "limit_requests": read_int("x-ratelimit-limit-requests"),
            "remaining_requests": read_int("x-ratelimit-remaining-requests"),
            "reset_requests_at": self._reset_at(headers, "x-ratelimit-reset-requests", now),
            "limit_tokens": read_int("x-ratelimit-limit-tokens"),
            "remaining_tokens": read_int("x-ratelimit-remaining-tokens"),
            "reset_tokens_at": self._reset_at(headers, "x-ratelimit-reset-tokens", now),
        }
        if any(value is not None for value in values.values()):
            self.store.observe_headers(
                model,
                values,
                now,
                reservation_id=reservation_id,
            )

    def _limits_for(self, model: str, *, kind: str) -> dict[str, int]:
        limits = self.limits_by_model.get(model)
        if limits is None:
            raise ValueError(f"No Groq quota configuration for model {model!r}")
        is_whisper = "audio_hour" in limits
        if (kind == "whisper") != is_whisper:
            raise ValueError(f"Quota type does not match configured model {model!r}")
        return limits

    @staticmethod
    def _reset_at(
        headers: Mapping[str, str],
        name: str,
        now: float,
    ) -> float | None:
        try:
            raw = headers.get(name)
        except Exception:
            return None
        seconds = parse_duration_seconds(raw)
        return now + seconds if seconds is not None else None


def parse_duration_seconds(value: Any) -> float | None:
    """Parse Groq reset headers such as '1.5s', '2m30s' or numeric seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, float(value))
    raw = str(value).strip().lower()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass

    matches = re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", raw)
    if not matches or "".join(number + unit for number, unit in matches) != raw.replace(" ", ""):
        return None
    factors = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
    return sum(float(number) * factors[unit] for number, unit in matches)


def estimate_chat_prompt_tokens(kwargs: dict[str, Any]) -> int:
    """Estimate only the input side of a chat request."""
    def estimate(value: Any) -> int:
        if isinstance(value, str):
            return math.ceil(len(value.encode("utf-8")) / 3)
        if isinstance(value, dict):
            if value.get("type") == "image_url":
                # Images are resized to at most 1024x1024 before reaching Groq.
                return 1600
            return sum(estimate(item) for key, item in value.items() if key != "url")
        if isinstance(value, (list, tuple)):
            return sum(estimate(item) for item in value)
        return 0

    return max(1, estimate(kwargs.get("messages") or []))


def estimate_chat_tokens(
    kwargs: dict[str, Any],
    completion_tokens: int | None = None,
) -> int:
    """Estimate prompt plus the output budget that will actually be sent."""
    if completion_tokens is None:
        completion_limit = kwargs.get("max_completion_tokens")
        if completion_limit is None:
            completion_limit = kwargs.get("max_tokens", 1024)
        try:
            completion_tokens = max(1, int(completion_limit))
        except (TypeError, ValueError):
            completion_tokens = 1024
    else:
        completion_tokens = max(1, int(completion_tokens))
    return estimate_chat_prompt_tokens(kwargs) + completion_tokens


__all__ = [
    "GroqQuotaExceeded",
    "GroqQuotaManager",
    "estimate_chat_prompt_tokens",
    "estimate_chat_tokens",
    "parse_duration_seconds",
]
