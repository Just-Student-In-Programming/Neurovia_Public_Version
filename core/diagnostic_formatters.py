"""Общие функции форматирования диагностических данных Neurovia и Control Manager."""
from __future__ import annotations

import html
import math
import re
from datetime import datetime, timezone

from core.timezone_config import BOT_TZ


def latency_indicator(milliseconds: float) -> str:
    """Возвращает единый индикатор состояния по задержке API."""
    if isinstance(milliseconds, bool) or not isinstance(milliseconds, (int, float)):
        return "UNKNOWN"
    value = float(milliseconds)
    if not math.isfinite(value) or value < 0:
        return "UNKNOWN"
    if value < 500:
        return "OK"
    if value <= 1000:
        return "WARNING"
    return "CRITICAL"


def format_reset_duration(value, observed_at=None, *, now=None) -> str | None:
    """Возвращает время до сброса лимита с учётом возраста заголовков ответа провайдера."""
    if value is None:
        return None
    raw = str(value).strip().lower()
    if not raw:
        return None
    matches = re.findall(r"(\d+(?:\.\d+)?)(h|m|s)", raw)
    if not matches or "".join(number + unit for number, unit in matches) != raw.replace(" ", ""):
        return html.escape(raw[:40])
    total = sum(float(number) * {"h": 3600, "m": 60, "s": 1}[unit] for number, unit in matches)
    if not math.isfinite(total) or total < 0:
        return None

    if observed_at:
        try:
            observed = datetime.fromisoformat(str(observed_at).replace("Z", "+00:00"))
            if observed.tzinfo is None:
                observed = observed.replace(tzinfo=timezone.utc)
            current = now or datetime.now(timezone.utc)
            if current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            total = max(0.0, total - max(0.0, (current - observed).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            pass

    if total <= 0:
        return None

    if total >= 60:
        seconds = int(round(total))
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours}ч {minutes}м {seconds}с"
        return f"{minutes}м {seconds}с"
    if total.is_integer():
        return f"{int(total)}с"
    return f"{total:.1f}с"


def _count_value(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


def _count(value) -> str | None:
    number = _count_value(value)
    return f"{number:,}".replace(",", " ") if number is not None else None


def build_ai_diagnostics_lines(snapshot: dict | None, *, now: datetime | None = None) -> list[str]:
    """Формирует строки с дневным использованием, лимитами, временем сброса и последней ошибкой LLM."""
    data = snapshot if isinstance(snapshot, dict) else {}
    today = data.get("today", {}) if isinstance(data.get("today"), dict) else {}
    quota = data.get("rate_limits", {}) if isinstance(data.get("rate_limits"), dict) else {}
    latency = data.get("llm_latency", {}) if isinstance(data.get("llm_latency"), dict) else {}
    observed_at = quota.get("observed_at")

    tokens_today = _count(today.get("tokens", 0)) or "0"
    lines = [f"Токены за сегодня: <code>{tokens_today}</code>"]
    if data.get("user_stats_exclude_admins") is True:
        lines.append(
            "Общий расход включает администраторов; "
            "пользовательская разбивка исключает их."
        )
    usage_types = data.get("usage_types_today", {})
    if isinstance(usage_types, dict) and usage_types:
        labels = {
            "text": "текст", "voice": "голос", "photo": "фото",
            "sticker": "стикеры", "unknown": "прочее",
        }
        breakdown = [
            f"{html.escape(labels.get(str(kind), str(kind)))}: "
            f"<code>{_count(values.get('tokens', 0)) or '0'}</code>"
            for kind, values in sorted(usage_types.items())
            if isinstance(values, dict)
        ]
        lines.append("По типам: " + " · ".join(breakdown))

    last_response_at = latency.get("last_response_at")
    last_response_duration = latency.get("last_response_latency_ms")
    if last_response_at:
        try:
            response_time = datetime.fromisoformat(
                str(last_response_at).replace("Z", "+00:00")
            ).astimezone(BOT_TZ).strftime("%H:%M:%S")
            duration = (
                f"{float(last_response_duration):.0f} мс"
                if isinstance(last_response_duration, (int, float))
                and not isinstance(last_response_duration, bool)
                and math.isfinite(float(last_response_duration))
                and float(last_response_duration) >= 0
                else "неизвестно"
            )
            lines.append(
                f"Последний ответ Groq: <code>{response_time}</code> "
                f"(время выполнения: <code>{duration}</code>)"
            )
        except (TypeError, ValueError, OverflowError):
            pass

    quota_pairs = (
        ("x-ratelimit-remaining-requests", "x-ratelimit-limit-requests", "Запросы (RPD)", "x-ratelimit-reset-requests"),
        ("x-ratelimit-remaining-tokens", "x-ratelimit-limit-tokens", "Токены (TPM)", "x-ratelimit-reset-tokens"),
    )
    for remaining_key, limit_key, label, reset_key in quota_pairs:
        remaining = _count_value(quota.get(remaining_key))
        limit = _count_value(quota.get(limit_key))
        usage_line = None
        if remaining is not None and limit is not None and remaining <= limit:
            used = _count(limit - remaining)
            usage_line = f"{label}: <code>{used} / {_count(limit)}</code>"
        reset_value = quota.get(reset_key)
        reset = format_reset_duration(reset_value, observed_at, now=now)
        if reset:
            suffix = f" <i>(сброс через {reset})</i>"
            if usage_line:
                usage_line += suffix
            else:
                usage_line = f"{label}: сброс через {reset}"
        elif reset_value is not None:
            # Период сброса провайдера завершился: прежнее значение остатка квоты устарело
            # и не должно отображаться как текущее использование.
            if limit is not None:
                usage_line = (
                    f"{label}: <code>0 / {_count(limit)}</code> "
                    "<i>(квота восстановлена)</i>"
                )
            else:
                usage_line = f"{label}: квота восстановлена"
        if usage_line:
            lines.append(usage_line)

    if not quota:
        lines.append("Лимиты: появятся после первого ответа API с rate-limit заголовками.")

    last_error = latency.get("last_error")
    if isinstance(last_error, dict):
        error_type = html.escape(str(last_error.get("error_type", "APIError"))[:48])
        status_code = last_error.get("status_code")
        suffix = (
            f" · HTTP <code>{status_code}</code>"
            if isinstance(status_code, int) and not isinstance(status_code, bool)
            else ""
        )
        lines.append(f"Последняя ошибка: <code>{error_type}</code>{suffix}")
    else:
        lines.append("Последняя ошибка: нет зарегистрированных ошибок.")

    return lines


def render_diagnostic_report(title: str, sections: list[tuple[str, list[str]]], footer: str | None = None) -> str:
    """Формирует компактный HTML-отчёт Telegram с единообразными блоками разделов."""
    lines = [f"<b>{html.escape(title)}</b>"]
    for section_title, content in sections:
        if not content:
            continue
        lines.extend(["", f"<b>{html.escape(section_title)}</b>", "<blockquote>"])
        lines.extend(content)
        lines.append("</blockquote>")
    if footer:
        lines.extend(["", f"<i>{html.escape(footer)}</i>"])
    return "\n".join(lines)


__all__ = [
    "build_ai_diagnostics_lines",
    "format_reset_duration",
    "latency_indicator",
    "render_diagnostic_report",
]
