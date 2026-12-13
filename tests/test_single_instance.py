import subprocess
import sys
from pathlib import Path

from core.single_instance import SingleInstanceLock


def test_single_instance_lock_rejects_second_owner_and_releases_cleanly(tmp_path):
    path = tmp_path / "logs" / "instance.lock"
    first = SingleInstanceLock(path)
    second = SingleInstanceLock(path)

    assert first.acquire() is True
    assert second.acquire() is False

    first.release()
    assert second.acquire() is True
    second.release()



def test_single_instance_lock_is_exclusive_across_processes(tmp_path):
    path = tmp_path / "logs" / "process.lock"
    lock = SingleInstanceLock(path)
    script = (
        "import sys; "
        "from core.single_instance import SingleInstanceLock; "
        "lock = SingleInstanceLock(sys.argv[1]); "
        "acquired = lock.acquire(); "
        "print(acquired); "
        "lock.release(); "
        "sys.exit(0 if acquired else 7)"
    )
    project_root = Path(__file__).resolve().parents[1]

    assert lock.acquire() is True
    blocked = subprocess.run(
        [sys.executable, "-c", script, str(path)],
        cwd=project_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked.returncode == 7
    lock.release()

    available = subprocess.run(
        [sys.executable, "-c", script, str(path)],
        cwd=project_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert available.returncode == 0



def test_release_suppresses_unlock_oserror_and_releases_local_lock(tmp_path, monkeypatch):
    import os

    path = tmp_path / "logs" / "unlock-error.lock"
    lock = SingleInstanceLock(path)
    assert lock.acquire() is True

    if os.name == "nt":
        import msvcrt

        unlock_operation = msvcrt.LK_UNLCK
        real_lock = msvcrt.locking

        def fail_unlock(fd, operation, count):
            if operation == unlock_operation:
                raise OSError("simulated unlock failure")
            return real_lock(fd, operation, count)

        monkeypatch.setattr(msvcrt, "locking", fail_unlock)
        lock.release()
        monkeypatch.setattr(msvcrt, "locking", real_lock)
    else:
        import fcntl

        unlock_operation = fcntl.LOCK_UN
        real_lock = fcntl.flock

        def fail_unlock(fd, operation):
            if operation == unlock_operation:
                raise OSError("simulated unlock failure")
            return real_lock(fd, operation)

        monkeypatch.setattr(fcntl, "flock", fail_unlock)
        lock.release()
        monkeypatch.setattr(fcntl, "flock", real_lock)

    assert lock.acquire() is True
    lock.release()
