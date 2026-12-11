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
