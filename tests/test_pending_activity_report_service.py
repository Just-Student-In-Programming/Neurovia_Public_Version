from datetime import datetime, timedelta

from core.timezone_config import BOT_TZ
from services import pending_activity_report_service as service_module
from services.pending_activity_report_service import PendingActivityReportService
from storage.pending_activity_report_store import SQLitePendingActivityReportStore


class FakeBot:
    def __init__(self, effects=()):
        self.effects = iter(effects)
        self.sent = []

    def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))
        effect = next(self.effects, None)
        if isinstance(effect, BaseException):
            raise effect
        return object()


def test_pending_report_store_is_idempotent_and_recovers_sending_rows(tmp_path):
    now = datetime(2026, 12, 13, 12, tzinfo=BOT_TZ)
    database = tmp_path / "reports.sqlite3"
    store = SQLitePendingActivityReportStore(database)

    assert store.enqueue("startup-1", ["zero activity"], now)
    assert not store.enqueue("startup-1", ["changed payload"], now)
    assert store.claim_next(now) == ("startup-1", ["zero activity"])

    recovered = SQLitePendingActivityReportStore(database)
    assert recovered.claim_next(now) == ("startup-1", ["zero activity"])


def test_pending_report_retries_after_five_minutes(tmp_path, monkeypatch):
    now = [datetime(2026, 12, 13, 12, tzinfo=BOT_TZ)]
    bot = FakeBot([RuntimeError("Telegram unavailable"), None])
    service = PendingActivityReportService(
        bot=bot,
        database_path=tmp_path / "reports.sqlite3",
        admin_chat_id=-100,
        clock=lambda: now[0],
    )
    monkeypatch.setattr(
        service_module,
        "_send_with_rate_limit_retry",
        lambda callback: callback(),
    )
    assert service.enqueue("startup-2", ["За время простоя обращений не было."])

    assert service.run_pending() == 0
    assert service.store.claim_next(now[0]) is None

    now[0] += timedelta(seconds=300)
    assert service.run_pending() == 1
    assert bot.sent == [
        (-100, "За время простоя обращений не было."),
        (-100, "За время простоя обращений не было."),
    ]
    assert service.store.claim_next(now[0]) is None


def test_pending_report_worker_wakes_immediately_when_report_is_enqueued(
    tmp_path, monkeypatch
):
    bot = FakeBot()
    service = PendingActivityReportService(
        bot=bot,
        database_path=tmp_path / "reports.sqlite3",
        admin_chat_id=-100,
    )
    monkeypatch.setattr(
        service_module,
        "_send_with_rate_limit_retry",
        lambda callback: callback(),
    )
    service.start()
    try:
        assert service.enqueue("startup-3", ["report"])
        # Wait for the worker to observe the queued report and deliver it.
        import time

        deadline = time.monotonic() + 1.0
        while not bot.sent and time.monotonic() < deadline:
            time.sleep(0.01)
        assert bot.sent == [(-100, "report")]
    finally:
        assert service.stop()



def test_pending_report_worker_does_not_lose_stop_signal_during_wake_clear(tmp_path):
    class SequencedStopEvent:
        def __init__(self):
            self.calls = 0

        def is_set(self):
            self.calls += 1
            return self.calls >= 2

    class WakeEvent:
        def __init__(self):
            self.clear_calls = 0
            self.wait_calls = []

        def clear(self):
            self.clear_calls += 1

        def wait(self, timeout):
            self.wait_calls.append(timeout)

    service = PendingActivityReportService(
        bot=FakeBot(),
        database_path=tmp_path / "reports.sqlite3",
        admin_chat_id=-100,
    )
    service._stop_event = SequencedStopEvent()
    service._wake_event = WakeEvent()
    pending_calls = []
    service.run_pending = lambda: pending_calls.append(True)

    service._run()

    assert service._wake_event.clear_calls == 1
    assert service._wake_event.wait_calls == []
    assert pending_calls == []
