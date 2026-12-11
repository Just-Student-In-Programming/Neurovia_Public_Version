from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import services.groq_usage as groq_usage
from services.runtime_metrics import reset_current_user, set_current_user


class FakeQuotaManager:
    def __init__(self, max_estimated_tokens=None):
        self.max_estimated_tokens = max_estimated_tokens
        self.attempted_reservations = []
        self.reservations = []
        self.finalized_chat = []
        self.finalized_whisper = []
        self.rate_limited = []
        self.uncertain = []
        self.headers = []

    def reserve_chat(self, model, estimated_tokens):
        self.attempted_reservations.append(("chat", model, estimated_tokens))
        if (
            self.max_estimated_tokens is not None
            and estimated_tokens > self.max_estimated_tokens
        ):
            raise groq_usage.GroqQuotaExceeded(
                model,
                "tokens_per_minute",
                60,
            )
        self.reservations.append(("chat", model, estimated_tokens))
        return "chat-reservation"

    def reserve_whisper(self, model, audio_seconds):
        self.reservations.append(("whisper", model, audio_seconds))
        return "whisper-reservation"

    def mark_dispatched(self, reservation_id):
        self.dispatched = getattr(self, "dispatched", [])
        self.dispatched.append(reservation_id)

    def finalize_chat(self, reservation_id, actual_tokens):
        self.finalized_chat.append((reservation_id, actual_tokens))

    def finalize_whisper(self, reservation_id, audio_seconds):
        self.finalized_whisper.append((reservation_id, audio_seconds))

    def mark_rate_limited(self, model, reservation_id, retry_after):
        self.rate_limited.append((model, reservation_id, retry_after))

    def mark_uncertain(self, reservation_id):
        self.uncertain.append(reservation_id)

    def observe_headers(self, model, headers, reservation_id=None):
        self.headers.append((model, headers, reservation_id))


def install_quota_manager(monkeypatch, max_estimated_tokens=None):
    quota = FakeQuotaManager(max_estimated_tokens=max_estimated_tokens)
    monkeypatch.setattr(groq_usage, "get_quota_manager", lambda: quota)
    return quota


def test_short_message_with_long_history_adapts_completion_to_remaining_budget(monkeypatch):
    kwargs = {
        "model": "model-x",
        "messages": [
            {"role": "system", "content": "x" * 3000},
            {"role": "user", "content": "hi"},
        ],
        "max_completion_tokens": 4000,
    }
    allowed_estimate = groq_usage.estimate_chat_tokens(
        kwargs,
        completion_tokens=928,
    )
    quota = install_quota_manager(
        monkeypatch,
        max_estimated_tokens=allowed_estimate,
    )
    client = Mock()
    response = SimpleNamespace(usage=SimpleNamespace(total_tokens=900))
    client.chat.completions.create.return_value = response
    monkeypatch.setattr(groq_usage, "get_runtime_metrics", lambda: Mock())

    result = groq_usage.chat_completion(client, **kwargs)

    assert result is response
    assert quota.reservations == [("chat", "model-x", allowed_estimate)]
    assert quota.attempted_reservations[0][2] > allowed_estimate
    assert quota.attempted_reservations[-1][2] == allowed_estimate
    client.chat.completions.create.assert_called_once_with(
        model="model-x",
        messages=kwargs["messages"],
        max_completion_tokens=928,
    )
    assert quota.finalized_chat == [("chat-reservation", 900)]


def test_chat_completion_records_usage_and_latency_for_current_telegram_user(monkeypatch):
    quota = install_quota_manager(monkeypatch)
    response = SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=12, completion_tokens=8, total_tokens=20)
    )
    client = Mock()
    client.chat.completions.create.return_value = response
    metrics = Mock()
    monkeypatch.setattr(groq_usage, "get_runtime_metrics", lambda: metrics)
    token = set_current_user(987654)
    try:
        result = groq_usage.chat_completion(client, model="model-x", messages=[])
    finally:
        reset_current_user(token)

    assert result is response
    client.chat.completions.create.assert_called_once_with(
        model="model-x",
        messages=[],
        max_completion_tokens=1024,
    )
    assert quota.reservations[0][0:2] == ("chat", "model-x")
    assert quota.finalized_chat == [("chat-reservation", 20)]
    assert quota.dispatched == ["chat-reservation"]
    metrics.record_llm_response.assert_called_once()
    metrics.record_llm_latency.assert_called_once()
    metrics.record_llm_error.assert_not_called()
    metrics.record_usage.assert_called_once_with("model-x", response.usage, 987654, usage_type="text")


def test_chat_completion_persists_safe_api_error_metadata_and_reraises(monkeypatch):
    quota = install_quota_manager(monkeypatch)
    error = RuntimeError("request payload must not be stored")
    client = Mock()
    client.chat.completions.create.side_effect = error
    metrics = Mock()
    monkeypatch.setattr(groq_usage, "get_runtime_metrics", lambda: metrics)

    with pytest.raises(RuntimeError, match="request payload"):
        groq_usage.chat_completion(client, model="model-y", messages=[])

    assert quota.uncertain == ["chat-reservation"]
    metrics.record_llm_error.assert_called_once_with("model-y", error)
    metrics.record_llm_latency.assert_not_called()


def test_chat_completion_can_exclude_classifier_from_latency(monkeypatch):
    quota = install_quota_manager(monkeypatch)
    client = Mock()
    client.chat.completions.create.return_value = SimpleNamespace(usage=None)
    metrics = Mock()
    monkeypatch.setattr(groq_usage, "get_runtime_metrics", lambda: metrics)

    groq_usage.chat_completion(
        client,
        model="classifier-model",
        messages=[],
        track_latency=False,
    )

    client.chat.completions.create.assert_called_once_with(
        model="classifier-model",
        messages=[],
        max_completion_tokens=1024,
    )
    assert quota.finalized_chat == [("chat-reservation", None)]
    metrics.record_llm_response.assert_called_once()
    metrics.record_llm_latency.assert_not_called()
    metrics.record_llm_error.assert_not_called()


def test_successful_groq_response_is_returned_when_telemetry_writes_fail(monkeypatch):
    quota = install_quota_manager(monkeypatch)
    response = SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=12, completion_tokens=8, total_tokens=20)
    )
    client = Mock()
    client.chat.completions.create.return_value = response
    metrics = Mock()
    metrics.record_llm_response.side_effect = OSError("metrics disk full")
    metrics.record_llm_latency.side_effect = OSError("metrics disk full")
    metrics.record_rate_limits.side_effect = OSError("metrics disk full")
    metrics.record_usage.side_effect = OSError("metrics disk full")
    monkeypatch.setattr(groq_usage, "get_runtime_metrics", lambda: metrics)

    result = groq_usage.chat_completion(client, model="model-x", messages=[])

    assert result is response
    assert quota.finalized_chat == [("chat-reservation", 20)]
    client.chat.completions.create.assert_called_once_with(
        model="model-x",
        messages=[],
        max_completion_tokens=1024,
    )
    metrics.record_llm_response.assert_called_once()
    metrics.record_llm_latency.assert_called_once()
    metrics.record_usage.assert_called_once()


def test_successful_groq_response_survives_metrics_store_initialization_failure(monkeypatch):
    quota = install_quota_manager(monkeypatch)
    response = SimpleNamespace(usage=None)
    client = Mock()
    client.chat.completions.create.return_value = response
    monkeypatch.setattr(
        groq_usage,
        "get_runtime_metrics",
        Mock(side_effect=OSError("metrics store unavailable")),
    )

    result = groq_usage.chat_completion(client, model="model-x", messages=[])

    assert result is response
    assert quota.finalized_chat == [("chat-reservation", None)]


def test_token_request_larger_than_minute_quota_has_no_retry_estimate(tmp_path):
    from storage.sqlite_groq_quota import GroqQuotaExceeded, SQLiteGroqQuotaStore

    store = SQLiteGroqQuotaStore(tmp_path / "quota.sqlite3")
    limits = {"rpm": 100, "rpd": 100, "tpm": 100, "tpd": 1000}

    with pytest.raises(GroqQuotaExceeded) as caught:
        store.reserve(
            model="model-x",
            kind="chat",
            now=1000.0,
            limits=limits,
            safety_margin=1.0,
            estimated_tokens=101,
        )

    assert caught.value.reason == "tokens_per_minute"
    assert caught.value.retry_after is None


def test_missing_provider_retry_after_is_unknown(monkeypatch):
    error = RuntimeError("rate limited")
    error.response = SimpleNamespace(headers={})

    assert groq_usage._retry_after(error) is None


def test_provider_reset_headers_supply_retry_seconds_without_retry_after():
    error = RuntimeError("rate limited")
    error.response = SimpleNamespace(
        headers={
            "x-ratelimit-remaining-requests": "0",
            "x-ratelimit-reset-requests": "12s",
            "x-ratelimit-remaining-tokens": "0",
            "x-ratelimit-reset-tokens": "25s",
        }
    )

    assert groq_usage._retry_after(error) == 25.0


def test_provider_reset_uses_only_exhausted_resource_when_known():
    error = RuntimeError("rate limited")
    error.response = SimpleNamespace(
        headers={
            "x-ratelimit-remaining-requests": "0",
            "x-ratelimit-reset-requests": "12s",
            "x-ratelimit-remaining-tokens": "500",
            "x-ratelimit-reset-tokens": "25s",
        }
    )

    assert groq_usage._retry_after(error) == 12.0


def test_token_per_minute_retry_uses_oldest_reservation_expiry(tmp_path):
    from storage.sqlite_groq_quota import GroqQuotaExceeded, SQLiteGroqQuotaStore

    store = SQLiteGroqQuotaStore(tmp_path / "quota.sqlite3")
    limits = {"rpm": 100, "rpd": 100, "tpm": 100, "tpd": 1000}

    store.reserve(
        model="model-x",
        kind="chat",
        now=1000.0,
        limits=limits,
        safety_margin=1.0,
        estimated_tokens=80,
    )

    with pytest.raises(GroqQuotaExceeded) as caught:
        store.reserve(
            model="model-x",
            kind="chat",
            now=1025.0,
            limits=limits,
            safety_margin=1.0,
            estimated_tokens=50,
        )

    assert caught.value.reason == "tokens_per_minute"
    assert caught.value.retry_after == 35.0


def test_provider_rate_limit_without_retry_after_releases_local_reservation(monkeypatch):
    quota = install_quota_manager(monkeypatch)
    error = RuntimeError("rate limited")
    error.status_code = 429
    error.response = SimpleNamespace(headers={})
    client = Mock()
    client.chat.completions.create.side_effect = error
    monkeypatch.setattr(groq_usage, "get_runtime_metrics", lambda: Mock())

    with pytest.raises(RuntimeError, match="rate limited"):
        groq_usage.chat_completion(client, model="model-x", messages=[])

    assert quota.rate_limited == [("model-x", "chat-reservation", None)]


def test_rate_limit_error_uses_retry_after_and_provider_headers(monkeypatch):
    quota = install_quota_manager(monkeypatch)
    error = RuntimeError("rate limited")
    error.status_code = 429
    error.response = SimpleNamespace(
        headers={
            "retry-after": "2s",
            "x-ratelimit-remaining-requests": "0",
        }
    )
    client = Mock()
    client.chat.completions.create.side_effect = error
    monkeypatch.setattr(groq_usage, "get_runtime_metrics", lambda: Mock())

    with pytest.raises(RuntimeError, match="rate limited"):
        groq_usage.chat_completion(client, model="model-x", messages=[])

    assert quota.rate_limited == [("model-x", "chat-reservation", 2.0)]
    assert quota.headers == [
        ("model-x", error.response.headers, "chat-reservation")
    ]


def test_audio_transcription_reserves_and_reconciles_whisper_seconds(monkeypatch):
    quota = install_quota_manager(monkeypatch)
    client = Mock()
    client.audio.transcriptions.create.return_value = "recognized words"
    metrics = Mock()
    monkeypatch.setattr(groq_usage, "get_runtime_metrics", lambda: metrics)

    result = groq_usage.audio_transcription(
        client,
        audio_seconds=42,
        file=Mock(),
        model="whisper-large-v3",
        response_format="text",
        usage_type="voice",
    )

    assert result == "recognized words"
    assert quota.reservations == [("whisper", "whisper-large-v3", 42)]
    assert quota.finalized_whisper == [("whisper-reservation", 42)]
    assert quota.dispatched == ["whisper-reservation"]
    client.audio.transcriptions.create.assert_called_once()
    metrics.record_llm_response.assert_called_once()
    metrics.record_usage.assert_called_once_with(
        "whisper-large-v3",
        None,
        None,
        usage_type="voice",
    )



def test_quota_admin_alert_is_deduplicated_per_model_reason_and_minute(monkeypatch):
    from threading import Event

    events = []
    delivered = Event()

    def callback(event):
        events.append(event)
        delivered.set()

    monkeypatch.setattr(groq_usage, "_quota_alert_callback", callback)
    monkeypatch.setattr(groq_usage.time, "time", lambda: 1_800_000_001.0)
    error = groq_usage.GroqQuotaExceeded("model-x", "tokens_per_minute", 60)

    groq_usage._notify_quota_exceeded(error, source="local")
    groq_usage._notify_quota_exceeded(error, source="local")

    assert delivered.wait(timeout=2)
    assert len(events) == 1
    assert events[0] == {
        "model": "model-x",
        "reason": "tokens_per_minute",
        "retry_after": 60.0,
        "source": "local",
        "daily": False,
    }


def test_daily_quota_admin_alert_uses_day_window(monkeypatch):
    from threading import Event

    events = []
    delivered = Event()

    def callback(event):
        events.append(event)
        delivered.set()

    monkeypatch.setattr(groq_usage, "_quota_alert_callback", callback)
    monkeypatch.setattr(groq_usage.time, "time", lambda: 1_800_000_001.0)
    error = groq_usage.GroqQuotaExceeded("whisper", "audio_seconds_per_day", 3600)

    groq_usage._notify_quota_exceeded(error, source="local")
    groq_usage._notify_quota_exceeded(error, source="local")

    assert delivered.wait(timeout=2)
    assert len(events) == 1
    assert events[0]["daily"] is True
