"""Restricted Windows process supervisor for the Neurovia Telegram controller."""

import logging
import os
import platform
import secrets
import subprocess
import threading
import time
import uuid
from functools import wraps
from multiprocessing.connection import Listener
from pathlib import Path

import psutil

from core.single_instance import SingleInstanceLock

logger = logging.getLogger("neurovia.process_supervisor")


def _serialize_start_across_processes(method):
    """Сериализует поиск процесса и вызов Popen между независимыми контроллерами."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        lock = SingleInstanceLock(
            self.project_dir / "logs" / ".neurovia-main-start.lock"
        )
        with lock as acquired:
            if not acquired:
                logger.info("Could not acquire the Neurovia start lock; another start may be in progress.")
                return False
            return method(self, *args, **kwargs)
    return wrapper


def _serialize_lifecycle(method):
    """Предотвращает одновременное выполнение операций запуска, остановки и обслуживания."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lifecycle_lock:
            return method(self, *args, **kwargs)
    return wrapper

_PIPE_ENV = "NEUROVIA_LIFECYCLE_PIPE"
_AUTH_ENV = "NEUROVIA_LIFECYCLE_AUTHKEY"


class ProcessSupervisor:
    """Управляет единственным процессом Neurovia через аутентифицированный IPC-канал."""

    def __init__(
        self,
        python_executable: str | Path,
        project_dir: str | Path,
        startup_timeout: float = 20.0,
        shutdown_timeout: float = 30.0,
        listener_factory=None,
        popen_factory=None,
        platform_name=None,
    ) -> None:
        self.python_executable = Path(python_executable).expanduser().resolve()
        self.project_dir = Path(project_dir).expanduser().resolve()
        self.main_script = self.project_dir / "main.py"
        self.startup_timeout = startup_timeout
        self.shutdown_timeout = shutdown_timeout
        self._listener_factory = listener_factory or Listener
        self._popen_factory = popen_factory or subprocess.Popen
        self._platform_name = platform_name or platform.system
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._process = None
        self._listener = None
        self._connection = None
        self._accept_thread = None
        self._connected = threading.Event()
        self._last_exit_code = None
        self._maintenance_mode = False
        # Дочерний процесс необязателен: он запускается только по явному запросу.
        # После создания контроллер остаётся в состоянии ожидания.
        self._expected_running = False
        self._startup_started_at = None
        # PID фиксируется только после аутентифицированного IPC-handshake,
        # подтвердившего PID от Popen; это исключает подключение к чужому процессу.
        self._child_pid: int | None = None

    @_serialize_start_across_processes
    @_serialize_lifecycle
    def start(self) -> bool:
        """Запускает Neurovia и ожидает подключения аутентифицированного IPC-канала."""
        if self._platform_name() != "Windows":
            raise RuntimeError("Удалённое управление процессом поддерживается только на Windows.")
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                return False
            self._cleanup_channel_locked()
            external_pid = self._find_external_process()
            if external_pid is not None:
                logger.warning("Neurovia is already running outside the controller | pid=%s", external_pid)
                return False
            if not self.python_executable.is_file():
                raise FileNotFoundError(f"Python не найден: {self.python_executable}")
            if not self.main_script.is_file():
                raise FileNotFoundError(f"Точка входа Neurovia не найдена: {self.main_script}")

            address = rf"\\.\pipe\NeuroviaLifecycle-{uuid.uuid4().hex}"
            authkey = secrets.token_bytes(32)
            listener = self._listener_factory(address, family="AF_PIPE", authkey=authkey)
            self._listener = listener
            self._connected.clear()
            self._connection = None
            self._accept_thread = threading.Thread(
                target=self._accept_child,
                args=(listener,),
                name="NeuroviaLifecyclePipe",
                daemon=True,
            )
            environment = os.environ.copy()
            environment[_PIPE_ENV] = address
            environment[_AUTH_ENV] = authkey.hex()
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                self._process = self._popen_factory(
                    [str(self.python_executable), str(self.main_script)],
                    cwd=str(self.project_dir),
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    shell=False,
                    creationflags=creationflags,
                )
            except Exception:
                logger.exception("Не удалось запустить процесс Neurovia.")
                self._cleanup_channel_locked()
                raise

            self._last_exit_code = None
            self._maintenance_mode = False
            self._expected_running = True
            self._startup_started_at = time.monotonic()
            # Начинаем принимать подключения только после получения PID от Popen.
            self._accept_thread.start()
            logger.info("Neurovia process started | pid=%s", self._process.pid)
            return True

    def _is_expected_launcher_child(self, child_pid: int, launcher_pid: int) -> bool:
        """Проверяет, что другой PID принадлежит Python-процессу, запущенному через venv shim."""
        try:
            child = psutil.Process(child_pid)
            if child.name().lower() not in {"python.exe", "pythonw.exe"}:
                return False

            parent = child.parent()
            if parent is None or int(parent.pid) != int(launcher_pid):
                return False

            expected_script = os.path.normcase(os.path.abspath(str(self.main_script)))
            for argument in child.cmdline()[1:]:
                if not isinstance(argument, (str, os.PathLike)):
                    continue
                raw_argument = os.path.expandvars(
                    os.path.expanduser(os.fspath(argument).strip().strip('"'))
                )
                if not raw_argument:
                    continue
                try:
                    candidate = os.path.normcase(os.path.abspath(raw_argument))
                except (OSError, TypeError, ValueError):
                    continue
                if candidate == expected_script:
                    return True
        except (
            psutil.AccessDenied,
            psutil.NoSuchProcess,
            psutil.ZombieProcess,
            OSError,
            TypeError,
            ValueError,
        ):
            return False
        return False

    def _accept_child(self, listener) -> None:
        connection = None
        try:
            connection = listener.accept()
            handshake = connection.recv()
            child_pid = handshake.get("pid") if isinstance(handshake, dict) else None
            if (
                not isinstance(handshake, dict)
                or handshake.get("type") != "ready"
                or isinstance(child_pid, bool)
                or not isinstance(child_pid, int)
                or child_pid <= 0
            ):
                logger.warning("Rejected invalid lifecycle IPC handshake.")
                connection.close()
                return
            with self._lock:
                if self._process is None or self._process.poll() is not None:
                    connection.close()
                    return
                launcher_pid = int(self._process.pid)
                if (
                    child_pid != launcher_pid
                    and not self._is_expected_launcher_child(child_pid, launcher_pid)
                ):
                    logger.warning(
                        "Rejected lifecycle IPC handshake with unexpected PID | "
                        "reported_pid=%s expected_launcher_pid=%s",
                        child_pid,
                        launcher_pid,
                    )
                    connection.close()
                    return
                self._connection = connection
                self._child_pid = child_pid
                self._connected.set()
            logger.info(
                "Neurovia lifecycle channel connected | child_pid=%s launcher_pid=%s",
                child_pid,
                self._process.pid,
            )
            connection = None
        except (EOFError, OSError, ValueError):
            logger.warning("Neurovia lifecycle IPC connection was not established.")
        except Exception:
            logger.exception("Lifecycle IPC accept failed.")
        finally:
            if connection is not None:
                try:
                    connection.close()
                except (OSError, ValueError):
                    pass
            try:
                listener.close()
            except (OSError, ValueError):
                pass
            with self._lock:
                if self._listener is listener:
                    self._listener = None

    def status(self) -> dict:
        """Возвращает состояние процесса, IPC-подключения и режима обслуживания."""
        with self._lock:
            process = self._process
            running = bool(process is not None and process.poll() is None)
            if process is not None and not running:
                self._last_exit_code = process.returncode
                self._maintenance_mode = False
                self._startup_started_at = None
                self._cleanup_channel_locked()
            if running:
                launcher_pid = int(process.pid)
                managed = True
                connected = self._connected.is_set()
                child_pid = self._child_pid if connected else None
                # Пока IPC-handshake не завершён, временно показываем PID launcher.
                # После подключения возвращаем PID самого приложения.
                pid = child_pid or launcher_pid
                startup_pending = bool(
                    not connected
                    and self._startup_started_at is not None
                    and time.monotonic() - self._startup_started_at < self.startup_timeout
                )
            else:
                pid = self._find_external_process()
                launcher_pid = None
                child_pid = pid
                managed = False
                connected = False
                startup_pending = False
                running = pid is not None
            uptime_seconds = None
            memory_mb = None
            if running and pid is not None:
                try:
                    app_process = psutil.Process(int(pid))
                    uptime_seconds = max(
                        0.0,
                        time.time() - app_process.create_time(),
                    )
                    memory_mb = app_process.memory_info().rss / (1024 * 1024)
                except (psutil.Error, OSError, TypeError, ValueError):
                    uptime_seconds = None
                    memory_mb = None
            return {
                "running": running,
                "uptime_seconds": uptime_seconds,
                "memory_mb": memory_mb,
                "pid": pid,
                "child_pid": child_pid,
                "launcher_pid": launcher_pid,
                "managed": managed,
                "connected": bool(running and connected),
                "expected_running": self._expected_running,
                "starting": bool(running and managed and startup_pending),
                "exit_code": self._last_exit_code,
                "maintenance": self._maintenance_mode,
                "python": str(self.python_executable),
                "project_dir": str(self.project_dir),
            }

    @_serialize_lifecycle
    def stop(self, timeout: float | None = None) -> bool:
        """Останавливает дочерний процесс через IPC и проверяет код завершения."""
        wait_timeout = self.shutdown_timeout if timeout is None else timeout
        with self._lock:
            process = self._process
            if process is None:
                return self._find_external_process() is None
            if process.poll() is not None:
                exit_code = process.returncode
                self._last_exit_code = exit_code
                self._maintenance_mode = False
                self._cleanup_channel_locked()
                external_pid = self._find_external_process()
                if exit_code != 0:
                    logger.error(
                        "Neurovia had already exited with a non-zero code | exit_code=%s",
                        exit_code,
                    )
                    return False
                self._expected_running = False
                self._startup_started_at = None
                return external_pid is None

        startup_deadline = time.monotonic() + min(
            self.startup_timeout,
            max(0.0, float(wait_timeout)),
        )
        while not self._connected.is_set() and time.monotonic() < startup_deadline:
            if process.poll() is not None:
                exit_code = process.returncode
                with self._lock:
                    self._last_exit_code = exit_code
                    self._maintenance_mode = False
                    self._cleanup_channel_locked()
                if exit_code == 0:
                    with self._lock:
                        self._expected_running = False
                        self._startup_started_at = None
                    logger.info(
                        "Neurovia exited before lifecycle IPC connected | exit_code=%s",
                        exit_code,
                    )
                    return True
                logger.error(
                    "Neurovia exited before lifecycle IPC connected with a non-zero code | exit_code=%s",
                    exit_code,
                )
                return False
            remaining = max(0.0, startup_deadline - time.monotonic())
            self._connected.wait(min(0.25, remaining))

        if not self._connected.is_set():
            logger.error("Neurovia is running but its authenticated lifecycle channel is not connected.")
            return False

        with self._lock:
            connection = self._connection
        if connection is None:
            return False
        try:
            connection.send({"action": "shutdown"})
        except (EOFError, OSError, ValueError):
            # Дочерний процесс может закрыть IPC-канал в ходе собственной остановки.
            # Считаем это успехом только после подтверждения штатного завершения.
            try:
                exit_code = process.wait(timeout=wait_timeout)
            except subprocess.TimeoutExpired:
                logger.warning(
                    "Lifecycle channel closed before shutdown was acknowledged; "
                    "Neurovia is still running."
                )
                return False
            with self._lock:
                self._last_exit_code = process.returncode
                self._cleanup_channel_locked()
            if exit_code == 0:
                with self._lock:
                    self._expected_running = False
                    self._startup_started_at = None
                logger.info(
                    "Neurovia exited cleanly after lifecycle channel closed | exit_code=%s",
                    exit_code,
                )
                return True
            logger.error(
                "Lifecycle channel closed and Neurovia exited with code %s.",
                exit_code,
            )
            return False

        try:
            exit_code = process.wait(timeout=wait_timeout)
        except subprocess.TimeoutExpired:
            logger.error("Neurovia did not stop within %.1f seconds.", wait_timeout)
            return False

        with self._lock:
            self._last_exit_code = process.returncode
            self._cleanup_channel_locked()
        if exit_code != 0:
            logger.error("Neurovia stopped with a non-zero exit code | exit_code=%s", exit_code)
            return False
        with self._lock:
            self._expected_running = False
            self._startup_started_at = None
        logger.info("Neurovia stopped gracefully | exit_code=%s", exit_code)
        return True

    @_serialize_lifecycle
    def set_maintenance(self, enabled: bool) -> bool:
        """Включает или отключает техобслуживание, не останавливая процесс и polling."""
        with self._lock:
            process = self._process
            if process is None or process.poll() is not None or not self._connected.is_set():
                return False
            connection = self._connection
            if connection is None:
                return False
            self._maintenance_ack = None

        # Ответ IPC может занять до десяти секунд. Не удерживаем блокировку состояния
        # во время ожидания, иначе status() и очистка соединения будут заблокированы.
        # Correlate acknowledgements so a response arriving after a previous timeout
        # cannot be mistaken for the response to this request.
        request_id = uuid.uuid4().hex
        deadline = time.monotonic() + 10.0
        try:
            connection.send({
                "action": "maintenance",
                "request_id": request_id,
                "enabled": bool(enabled),
            })
            acknowledgement = None
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not hasattr(connection, "poll") or not connection.poll(remaining):
                    logger.warning("Neurovia did not acknowledge the maintenance mode change.")
                    return False
                candidate = connection.recv()
                if (
                    isinstance(candidate, dict)
                    and candidate.get("type") == "maintenance_ack"
                    and candidate.get("request_id") == request_id
                ):
                    acknowledgement = candidate
                    break
                logger.debug("Ignored stale or unrelated lifecycle IPC acknowledgement.")
        except (EOFError, OSError, ValueError):
            logger.exception("Could not confirm maintenance mode request to Neurovia.")
            return False

        if (
            not isinstance(acknowledgement, dict)
            or acknowledgement.get("type") != "maintenance_ack"
            or not acknowledgement.get("success")
            or acknowledgement.get("enabled") is not bool(enabled)
        ):
            logger.error("Neurovia rejected or returned an invalid maintenance mode acknowledgement.")
            return False

        with self._lock:
            if (
                self._process is not process
                or process.poll() is not None
                or self._connection is not connection
                or not self._connected.is_set()
            ):
                logger.warning("Neurovia state changed before maintenance acknowledgement was applied.")
                return False
            self._maintenance_mode = bool(enabled)
            return True

    @_serialize_lifecycle
    def restart(self) -> bool:
        """Перезапускает Neurovia, только если предыдущая остановка прошла успешно."""
        if not self.stop():
            return False
        return self.start()

    def _find_external_process(self) -> int | None:
        """Находит вручную запущенный main.py, чтобы контроллер не создал второй процесс."""
        expected_script = os.path.normcase(os.path.abspath(str(self.main_script)))
        try:
            for process in psutil.process_iter(["pid", "cmdline"]):
                try:
                    process_pid = int(process.pid)
                    if process_pid == os.getpid():
                        continue
                    process_info = process.info
                    command_line = process_info.get("cmdline") or []
                except (
                    psutil.AccessDenied,
                    psutil.NoSuchProcess,
                    psutil.ZombieProcess,
                    AttributeError,
                    TypeError,
                    ValueError,
                ):
                    continue

                # В командной строке Windows путь может быть заключён в кавычки или содержать
                # переменные окружения. Нормализуем его без повторного разрешения пути
                # через файловую систему.
                for argument in command_line[1:]:
                    if not isinstance(argument, (str, os.PathLike)):
                        continue
                    raw_argument = os.path.expandvars(
                        os.path.expanduser(os.fspath(argument).strip().strip('"'))
                    )
                    if not raw_argument:
                        continue
                    try:
                        candidate = os.path.normcase(os.path.abspath(raw_argument))
                    except (OSError, TypeError, ValueError):
                        continue
                    if candidate == expected_script:
                        return process_pid
        except psutil.Error:
            logger.exception("Could not inspect running processes for an existing Neurovia instance.")
        return None

    def _cleanup_channel_locked(self) -> None:
        connection = self._connection
        listener = self._listener
        self._connection = None
        self._listener = None
        self._child_pid = None
        self._connected.clear()
        for resource in (connection, listener):
            if resource is not None:
                try:
                    resource.close()
                except (OSError, ValueError):
                    pass

    def close(self) -> bool:
        """Штатно останавливает дочерний процесс перед завершением контроллера."""
        return self.stop()


__all__ = ["ProcessSupervisor"]
