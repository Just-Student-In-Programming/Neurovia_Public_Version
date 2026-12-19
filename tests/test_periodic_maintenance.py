import threading

import pytest

from core.maintenance import PeriodicMaintenanceWorker


def test_periodic_maintenance_worker_runs_callback_until_stopped():
    calls = threading.Event()
    worker = PeriodicMaintenanceWorker(
        calls.set,
        interval_seconds=0.01,
        name="test-maintenance",
    )

    assert worker.start() is True
    assert calls.wait(1.0)
    assert worker.stop(timeout=1.0) is True


def test_periodic_maintenance_worker_start_is_idempotent():
    calls = threading.Event()
    worker = PeriodicMaintenanceWorker(
        lambda: calls.set(),
        interval_seconds=0.01,
    )

    assert worker.start() is True
    assert worker.start() is False
    assert calls.wait(1.0)
    assert worker.stop(timeout=1.0) is True


def test_periodic_maintenance_worker_reports_blocked_callback_on_stop():
    entered = threading.Event()
    release = threading.Event()
    worker = PeriodicMaintenanceWorker(
        lambda: (entered.set(), release.wait(1.0)),
        interval_seconds=0.01,
    )

    assert worker.start() is True
    assert entered.wait(1.0)
    assert worker.stop(timeout=0.01) is False
    release.set()
    assert worker.stop(timeout=1.0) is True


@pytest.mark.parametrize("interval", [0, -1, -0.1, float("nan"), float("inf"), True])
def test_periodic_maintenance_worker_rejects_invalid_interval(interval):
    with pytest.raises(ValueError, match="interval_seconds"):
        PeriodicMaintenanceWorker(lambda: None, interval_seconds=interval)


def test_periodic_maintenance_worker_continues_after_callback_exception(caplog):
    calls = []
    completed = threading.Event()

    def callback():
        calls.append(None)
        if len(calls) == 1:
            raise RuntimeError("transient failure")
        completed.set()

    worker = PeriodicMaintenanceWorker(callback, interval_seconds=0.01)

    assert worker.start() is True
    assert completed.wait(1.0)
    assert worker.stop(timeout=1.0) is True
    assert "maintenance.worker_failed" in caplog.text
