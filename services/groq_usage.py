"""Quota-aware Groq request wrappers with best-effort usage telemetry."""

import logging
import threading
import time
from datetime import datetime
from email.utils import parsedate_to_datetime

import config
from core.timezone_config import BOT_TZ

from services.groq_quota import (
    GroqQuotaExceeded,
    GroqQuotaManager,
    estimate_chat_tokens,
    parse_duration_seconds,
)
from services.runtime_metrics import current_user_id, get_runtime_metrics


logger = logging.getLogger(__name__)
_quota_manager = None

_quota_manager_lock = threading.Lock()
_quota_alert_lock = threading.Lock()
_quota_alert_callback = None
_quota_alerted_windows = {}
_last_quota_rejection = None


def get_last_quota_rejection() -> dict | None:
    with _quota_alert_lock:
        return dict(_last_quota_rejection) if _last_quota_rejection else None


def set_quota_alert_callback(callback) -> None:
    """Install an optional application callback for quota exhaustion events."""
    global _quota_alert_callback
    with _quota_alert_lock:
        _quota_alert_callback = callback


def _notify_quota_exceeded(
    exc: GroqQuotaExceeded,
    *,
    source: str,
    quota_manager=None,
) -> None:
    """Send one best-effort alert per model/limit/window, never per failed request."""
    global _last_quota_rejection
    now = time.time()
    if exc.reason.startswith("provider_"):
        source = "provider"
    daily = exc.reason.endswith("_per_day") or exc.reason == "audio_seconds_per_day"
    with _quota_alert_lock:
        _last_quota_rejection = {
            "model": exc.model,
            "reason": exc.reason,
            "source": source,
            "retry_after": exc.retry_after,
            "timestamp": now,
            "daily": daily,
        }
    if exc.reason == "provider_cooldown":
        return
    period = (
        datetime.fromtimestamp(now, tz=BOT_TZ).date().isoformat()
        if daily else None
    )
    key = (exc.model, exc.reason, source, period)
    with _quota_alert_lock:
        callback = _quota_alert_callback
    if callback is None:
        return

    alert_key = "|".join(str(part) for part in key)
    cooldown_seconds = 24 * 60 * 60 if daily else 60.0
    persistent_claimed = False
    claim_alert = getattr(quota_manager, "claim_alert", None)
    if callable(claim_alert):
        try:
            if not claim_alert(alert_key, now, cooldown_seconds):
                return
            persistent_claimed = True
        except Exception:
            logger.exception("Не удалось сохранить окно уведомления о квоте.")
    with _quota_alert_lock:
        previous = _quota_alerted_windows.get(key)
        if previous is not None and (daily or now - previous < 60):
            return
        _quota_alerted_windows[key] = now
        # Keep this process-local deduplication map bounded.
        cutoff = now - 24 * 60 * 60
        for saved_key, saved_at in list(_quota_alerted_windows.items()):
            if saved_at < cutoff:
                _quota_alerted_windows.pop(saved_key, None)
    event = {
        "model": exc.model,
        "reason": exc.reason,
        "retry_after": exc.retry_after,
        "source": source,
        "daily": daily,
    }

    def deliver() -> None:
        try:
            callback(event)
        except Exception:
            with _quota_alert_lock:
                if _quota_alerted_windows.get(key) == now:
                    _quota_alerted_windows.pop(key, None)
            if persistent_claimed:
                try:
                    quota_manager.release_alert(alert_key, now)
                except Exception:
                    logger.exception("Не удалось освободить окно неотправленного уведомления о квоте.")
            logger.exception("Не удалось отправить уведомление администраторам об исчерпании квоты.")

    try:
        threading.Thread(
            target=deliver,
            name="groq-quota-alert",
            daemon=True,
        ).start()
    except Exception:
        with _quota_alert_lock:
            if _quota_alerted_windows.get(key) == now:
                _quota_alerted_windows.pop(key, None)
        if persistent_claimed:
            try:
                quota_manager.release_alert(alert_key, now)
            except Exception:
                logger.exception("Не удалось освободить окно уведомления о квоте.")
        logger.exception("Не удалось запустить поток уведомления администраторов о квоте.")


def get_quota_manager() -> GroqQuotaManager:
    """Create one persistent quota manager for the shared application database."""
    global _quota_manager
    with _quota_manager_lock:
        if _quota_manager is None:
            _quota_manager = GroqQuotaManager.from_config()
        return _quota_manager


def _status_code(exc: Exception) -> int | None:
    value = getattr(exc, "status_code", None)
    if value is None:
        value = getattr(getattr(exc, "response", None), "status_code", None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _is_definite_pre_inference_failure(
    exc: Exception,
    *,
    allow_local_validation: bool = True,
) -> bool:
    """Return whether an error proves the provider did not run an inference."""
    status_code = _status_code(exc)
    if status_code is not None:
        # 408/425 can have an ambiguous processing outcome; 429 has its own
        # cooldown path. Server errors are deliberately kept as unknown.
        return 400 <= status_code < 500 and status_code not in {408, 425, 429, 499}
    # Non-raw SDK calls can fail while validating/serializing arguments.
    # Raw-response parsing happens after HTTP success, so local-looking parse
    # errors must remain charged as an unknown provider outcome.
    return allow_local_validation and isinstance(exc, (TypeError, ValueError))


def _release_failed_reservation(
    quota_manager: GroqQuotaManager,
    reservation_id: str,
) -> None:
    try:
        quota_manager.release_reservation(reservation_id)
    except Exception:
        logger.exception("Не удалось освободить резерв Groq после подтверждённого отказа.")


def _retry_after(exc: Exception) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None)
    try:
        value = headers.get("retry-after") if headers is not None else None
    except Exception:
        value = None
    parsed = parse_duration_seconds(value)
    if parsed is not None:
        return parsed
    if value:
        try:
            retry_at = parsedate_to_datetime(str(value)).timestamp()
            return max(0.0, retry_at - time.time())
        except (TypeError, ValueError, OverflowError):
            pass

    if headers is not None:
        reset_delays = []
        for remaining_name, reset_name in (
            (
                "x-ratelimit-remaining-requests",
                "x-ratelimit-reset-requests",
            ),
            (
                "x-ratelimit-remaining-tokens",
                "x-ratelimit-reset-tokens",
            ),
        ):
            try:
                remaining = headers.get(remaining_name)
                reset_value = headers.get(reset_name)
            except Exception:
                remaining = None
                reset_value = None
            reset_seconds = parse_duration_seconds(reset_value)
            if reset_seconds is not None and str(remaining).strip() == "0":
                reset_delays.append(reset_seconds)
        if not reset_delays:
            for reset_name in (
                "x-ratelimit-reset-requests",
                "x-ratelimit-reset-tokens",
            ):
                try:
                    reset_value = headers.get(reset_name)
                except Exception:
                    reset_value = None
                reset_seconds = parse_duration_seconds(reset_value)
                if reset_seconds is not None:
                    reset_delays.append(reset_seconds)
        if reset_delays:
            return max(reset_delays)
    return None


def _record_error(model: str | None, exc: Exception) -> None:
    try:
        get_runtime_metrics().record_llm_error(model, exc)
    except Exception:
        logger.exception("Не удалось сохранить метаданные ошибки Groq.")


def _record_response(
    *,
    latency_ms: float,
    track_latency: bool,
    model: str,
    response,
    headers,
    quota_manager: GroqQuotaManager,
    reservation_id: str,
    usage_type: str = "unknown",
) -> None:
    try:
        quota_manager.observe_headers(
            model,
            headers,
            reservation_id=reservation_id,
        )
    except Exception:
        logger.warning("Не удалось обновить локальное состояние лимитов Groq из заголовков.", exc_info=True)

    try:
        metrics = get_runtime_metrics()
    except Exception:
        logger.exception("Не удалось инициализировать метрики ответа Groq.")
        return

    try:
        metrics.record_llm_response(latency_ms)
    except Exception:
        logger.exception("Не удалось сохранить время последнего ответа Groq.")

    if track_latency:
        try:
            metrics.record_llm_latency(latency_ms)
        except Exception:
            logger.exception("Не удалось сохранить задержку Groq.")

    if headers is not None:
        try:
            metrics.record_rate_limits(headers)
        except Exception:
            logger.exception("Не удалось сохранить лимиты API Groq.")

    try:
        metrics.record_usage(
            model,
            getattr(response, "usage", None),
            current_user_id(),
            usage_type=usage_type,
        )
    except Exception:
        logger.exception("Не удалось сохранить расход токенов Groq.")


def _actual_chat_tokens(response) -> int | None:
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    if isinstance(usage, dict):
        value = usage.get("total_tokens")
        if value is None:
            value = (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)
    else:
        value = getattr(usage, "total_tokens", None)
        if value is None:
            value = (
                getattr(usage, "prompt_tokens", 0) or 0
            ) + (
                getattr(usage, "completion_tokens", 0) or 0
            )
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def chat_completion(client, *, track_latency: bool = True, **kwargs):
    """Reserve model quota, call Groq once, then reconcile estimated token use."""
    usage_type = str(kwargs.pop("usage_type", "text"))
    model = str(kwargs.get("model") or "")
    endpoint = client.chat.completions
    raw_endpoint = getattr(endpoint, "with_raw_response", None)
    is_groq_sdk = client.__class__.__module__.startswith("groq")
    quota_manager = get_quota_manager()
    completion_key = (
        "max_completion_tokens"
        if "max_completion_tokens" in kwargs
        else "max_tokens"
        if "max_tokens" in kwargs
        else "max_completion_tokens"
    )
    requested_completion = kwargs.get(completion_key)
    try:
        requested_completion = max(
            1,
            int(
                requested_completion
                if requested_completion is not None
                else 1024
            ),
        )
    except (TypeError, ValueError):
        requested_completion = 1024

    minimum_completion = min(
        requested_completion,
        config.GROQ_MIN_COMPLETION_TOKENS,
    )
    completion_budget = requested_completion
    token_limit_reasons = {
        "tokens_per_minute",
        "tokens_per_day",
        "provider_tokens_remaining",
    }

    # Try the requested output budget first, then reduce it in bounded steps.
    # Every failed reservation is rolled back by SQLite; the first successful
    # reservation is therefore the only one that consumes quota.
    while True:
        try:
            reservation_id = quota_manager.reserve_chat(
                model,
                estimate_chat_tokens(kwargs, completion_budget),
            )
            break
        except GroqQuotaExceeded as exc:
            if (
                exc.reason not in token_limit_reasons
                or completion_budget <= minimum_completion
            ):
                _notify_quota_exceeded(exc, source="local", quota_manager=quota_manager)
                raise
            completion_budget = max(
                minimum_completion,
                completion_budget - 256,
            )

    # Keep the provider's hard generation cap equal to the budget reserved
    # locally, including when the SDK would otherwise apply its own default.
    kwargs[completion_key] = completion_budget
    if completion_budget < requested_completion:
        logger.info(
            "Groq completion budget reduced | model=%s requested=%s reserved=%s",
            model,
            requested_completion,
            completion_budget,
        )
    started_at = time.perf_counter()
    raw_parse_failed = False

    try:
        quota_manager.mark_dispatched(reservation_id)
    except Exception as exc:
        _release_failed_reservation(quota_manager, reservation_id)
        _record_error(model, exc)
        raise

    try:
        if is_groq_sdk and raw_endpoint is not None:
            raw = raw_endpoint.create(**kwargs)
            try:
                response = raw.parse()
            except Exception:
                raw_parse_failed = True
                raise
            headers = getattr(raw, "headers", None)
        else:
            response = endpoint.create(**kwargs)
            headers = None
    except Exception as exc:
        try:
            if _status_code(exc) == 429:
                retry_after = _retry_after(exc)
                _notify_quota_exceeded(
                    GroqQuotaExceeded(model, "provider_rate_limit", retry_after),
                    source="provider",
                    quota_manager=quota_manager,
                )
                quota_manager.mark_rate_limited(
                    model,
                    reservation_id,
                    retry_after,
                )
                quota_manager.observe_headers(
                    model,
                    getattr(getattr(exc, "response", None), "headers", None),
                    reservation_id=reservation_id,
                )
            elif _is_definite_pre_inference_failure(
                exc,
                allow_local_validation=not raw_parse_failed,
            ):
                quota_manager.release_reservation(reservation_id)
            else:
                quota_manager.mark_uncertain(reservation_id)
        except Exception:
            logger.exception("Не удалось сверить квоту после ошибки Groq.")
        _record_error(model, exc)
        raise

    latency_ms = (time.perf_counter() - started_at) * 1000.0
    try:
        quota_manager.finalize_chat(
            reservation_id,
            _actual_chat_tokens(response),
        )
    except Exception:
        logger.exception("Не удалось сверить фактический расход токенов Groq.")

    _record_response(
        latency_ms=latency_ms,
        track_latency=track_latency,
        model=model,
        response=response,
        headers=headers,
        quota_manager=quota_manager,
        reservation_id=reservation_id,
        usage_type=usage_type,
    )
    return response


def audio_transcription(
    client,
    *,
    audio_seconds: float,
    **kwargs,
):
    """Reserve Whisper request/audio-second quota around one transcription call."""
    usage_type = str(kwargs.pop("usage_type", "voice"))
    model = str(kwargs.get("model") or "")
    endpoint = client.audio.transcriptions
    raw_endpoint = getattr(endpoint, "with_raw_response", None)
    is_groq_sdk = client.__class__.__module__.startswith("groq")
    quota_manager = get_quota_manager()
    try:
        reservation_id = quota_manager.reserve_whisper(model, audio_seconds)
    except GroqQuotaExceeded as exc:
        _notify_quota_exceeded(exc, source="local", quota_manager=quota_manager)
        raise
    started_at = time.perf_counter()
    raw_parse_failed = False

    try:
        quota_manager.mark_dispatched(reservation_id)
    except Exception as exc:
        _release_failed_reservation(quota_manager, reservation_id)
        _record_error(model, exc)
        raise

    try:
        if is_groq_sdk and raw_endpoint is not None:
            raw = raw_endpoint.create(**kwargs)
            try:
                response = raw.parse()
            except Exception:
                raw_parse_failed = True
                raise
            headers = getattr(raw, "headers", None)
        else:
            response = endpoint.create(**kwargs)
            headers = None
    except Exception as exc:
        try:
            if _status_code(exc) == 429:
                retry_after = _retry_after(exc)
                _notify_quota_exceeded(
                    GroqQuotaExceeded(model, "provider_rate_limit", retry_after),
                    source="provider",
                    quota_manager=quota_manager,
                )
                quota_manager.mark_rate_limited(
                    model,
                    reservation_id,
                    retry_after,
                )
                quota_manager.observe_headers(
                    model,
                    getattr(getattr(exc, "response", None), "headers", None),
                    reservation_id=reservation_id,
                )
            elif _is_definite_pre_inference_failure(
                exc,
                allow_local_validation=not raw_parse_failed,
            ):
                quota_manager.release_reservation(reservation_id)
            else:
                quota_manager.mark_uncertain(reservation_id)
        except Exception:
            logger.exception("Не удалось сверить квоту после ошибки Whisper.")
        _record_error(model, exc)
        raise

    latency_ms = (time.perf_counter() - started_at) * 1000.0
    try:
        quota_manager.finalize_whisper(reservation_id, audio_seconds)
    except Exception:
        logger.exception("Не удалось сверить расход аудиосекунд Whisper.")

    _record_response(
        latency_ms=latency_ms,
        track_latency=True,
        model=model,
        response=response,
        headers=headers,
        quota_manager=quota_manager,
        reservation_id=reservation_id,
        usage_type=usage_type,
    )
    return response


__all__ = [
    "GroqQuotaExceeded",
    "audio_transcription",
    "chat_completion",
    "get_quota_manager",
]
