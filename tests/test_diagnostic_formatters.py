from datetime import datetime, timezone

from core.diagnostic_formatters import (
    build_ai_diagnostics_lines,
    format_reset_duration,
    latency_indicator,
    render_diagnostic_report,
)


def test_latency_indicator_uses_shared_thresholds():
    assert latency_indicator(499) == "OK"
    assert latency_indicator(500) == "WARNING"
    assert latency_indicator(1000) == "WARNING"
    assert latency_indicator(1001) == "CRITICAL"
    assert latency_indicator(float("nan")) == "UNKNOWN"


def test_reset_durations_are_normalized():
    assert format_reset_duration("2m52.8s") == "2м 53с"
    assert format_reset_duration("9.5s") == "9.5с"
    assert format_reset_duration("1h2m") == "1ч 2м 0с"
    assert format_reset_duration(
        "2m52.8s", "2026-11-26T12:00:00+00:00",
        now=datetime(2026, 11, 26, 12, 1, 0, tzinfo=timezone.utc),
    ) == "1м 53с"
    assert format_reset_duration(
        "9.5s", "2026-11-26T12:00:00+00:00",
        now=datetime(2026, 11, 26, 12, 1, 0, tzinfo=timezone.utc),
    ) is None


def test_expired_rate_limit_timers_show_restored_quota():
    lines = build_ai_diagnostics_lines({
        "today": {"tokens": 100},
        "rate_limits": {
            "x-ratelimit-limit-requests": "1000",
            "x-ratelimit-remaining-requests": "900",
            "x-ratelimit-reset-requests": "2m52s",
            "x-ratelimit-limit-tokens": "8000",
            "x-ratelimit-remaining-tokens": "7000",
            "x-ratelimit-reset-tokens": "9.5s",
            "observed_at": "2000-01-01T00:00:00+00:00",
        },
    }, now=datetime(2026, 11, 26, 12, 5, 0, tzinfo=timezone.utc))
    rendered = "\n".join(lines)
    assert "Запросы (RPD): <code>0 / 1 000</code>" in rendered
    assert "Токены (TPM): <code>0 / 8 000</code>" in rendered
    assert rendered.count("квота восстановлена") == 2
    assert "сброс через 0с" not in rendered



def test_ai_diagnostics_shows_latest_response_time_and_duration(monkeypatch):
    from zoneinfo import ZoneInfo
    import core.diagnostic_formatters as diagnostic_formatters

    monkeypatch.setattr(diagnostic_formatters, "BOT_TZ", ZoneInfo("Europe/Moscow"))
    lines = build_ai_diagnostics_lines({
        "today": {"tokens": 250},
        "llm_latency": {
            "last_response_at": "2026-11-26T16:17:18+00:00",
            "last_response_latency_ms": 524.6,
        },
    })
    rendered = "\n".join(lines)
    assert "Последний ответ Groq: <code>19:17:18</code>" in rendered
    assert "время выполнения: <code>525 мс</code>" in rendered


def test_ai_diagnostics_explains_admin_token_accounting_scope():
    lines = build_ai_diagnostics_lines({
        "today": {"tokens": 100},
        "user_stats_exclude_admins": True,
    })

    assert any(
        "Общий расход включает администраторов" in line
        and "пользовательская разбивка исключает их" in line
        for line in lines
    )


def test_diagnostic_report_uses_consistent_blockquotes():
    rendered = render_diagnostic_report(
        "TEST REPORT",
        [("API", ["OK Telegram: <code>120 мс</code>"])],
        footer="Read only",
    )
    assert rendered.startswith("<b>TEST REPORT</b>")
    assert "<b>API</b>\n<blockquote>" in rendered
    assert "</blockquote>" in rendered
    assert "<i>Read only</i>" in rendered


def test_ai_diagnostics_formatter_excludes_request_counters_and_latency_samples():
    lines = build_ai_diagnostics_lines({
        "today": {"requests": 5, "errors": 2, "tokens": 11087},
        "last_24h": {"requests": 9, "errors": 3},
        "rate_limits": {
            "x-ratelimit-limit-requests": "1000",
            "x-ratelimit-remaining-requests": "998",
            "x-ratelimit-limit-tokens": "8000",
            "x-ratelimit-remaining-tokens": "1262",
            "x-ratelimit-reset-requests": "2m52.8s",
            "x-ratelimit-reset-tokens": "9.5s",
            "observed_at": "2026-11-26T12:00:00+00:00",
        },
        "llm_latency": {
            "avg_ms": 420,
            "p95_ms": 1100,
            "sample_count": 25,
            "last_error": {"error_type": "RuntimeError"},
        },
    }, now=datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc))
    rendered = "\n".join(lines)
    assert "Токены за сегодня: <code>11 087</code>" in rendered
    assert "Запросы (RPD): <code>2 / 1 000</code>" in rendered
    assert "Токены (TPM): <code>6 738 / 8 000</code>" in rendered
    assert "сброс через" in rendered
    assert "Последняя ошибка: <code>RuntimeError</code>" in rendered
    assert "запросов" not in rendered
    assert "P95" not in rendered
