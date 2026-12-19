import threading
from concurrent.futures import Future, ThreadPoolExecutor

from core.task_supervisor import TaskSupervisor


def test_supervisor_cancels_queued_futures_and_waits_for_running_work():
    started = threading.Event()
    release = threading.Event()
    supervisor = TaskSupervisor()
    executor = ThreadPoolExecutor(max_workers=1)

    def blocking_task():
        started.set()
        release.wait(timeout=2)

    running = supervisor.track(executor.submit(blocking_task))
    assert started.wait(timeout=1)
    queued = supervisor.track(executor.submit(lambda: "must not run"))

    supervisor.begin_shutdown(timeout=1)

    assert queued.cancelled()
    assert not running.done()
    release.set()

    assert supervisor.wait_for_shutdown()
    assert supervisor.pending_count == 0
    executor.shutdown(wait=True)


def test_supervisor_reports_running_work_after_shared_deadline():
    started = threading.Event()
    release = threading.Event()
    supervisor = TaskSupervisor()
    executor = ThreadPoolExecutor(max_workers=1)

    def blocking_task():
        started.set()
        release.wait(timeout=2)

    future = supervisor.track(executor.submit(blocking_task))
    assert started.wait(timeout=1)

    assert not supervisor.shutdown(timeout=0.01)
    assert supervisor.pending_count == 1

    release.set()
    future.result(timeout=1)
    assert supervisor.pending_count == 0
    executor.shutdown(wait=True)


def test_supervisor_is_idempotent_and_cancels_late_submissions():
    supervisor = TaskSupervisor()
    supervisor.begin_shutdown(timeout=1)
    supervisor.begin_shutdown(timeout=10)

    future = supervisor.track(Future())
    assert future.cancelled()
    assert supervisor.wait_for_shutdown()


def test_supervisor_does_not_submit_work_after_shutdown():
    supervisor = TaskSupervisor()
    executor = ThreadPoolExecutor(max_workers=1)
    ran = threading.Event()
    supervisor.begin_shutdown(timeout=1)

    future = supervisor.submit(executor, ran.set)

    assert future.cancelled()
    assert not ran.is_set()
    assert supervisor.wait_for_shutdown()
    executor.shutdown(wait=True)
