"""Локальная консоль с аутентификацией; принимает только команды чтения состояния."""
import os
import platform
import secrets
import subprocess
import sys
import threading
import time
import uuid
from multiprocessing.connection import Listener
from pathlib import Path

import config
from core.system_monitor import collect_resource_lines, format_uptime
from security.admin.command_registry import CONSOLE_COMMANDS, render_command_help

_PIPE_ENV = "NEUROVIA_CONSOLE_PIPE"
_AUTH_ENV = "NEUROVIA_CONSOLE_AUTHKEY"


class TerminalConsole:
    """Обслуживает локальную консоль через аутентифицированный именованный канал."""
    def __init__(self):
        self._listener = None
        self._active_connection = None
        self._thread = None
        self._process = None
        self._environment = None
        self._stop = threading.Event()
        self._started = time.monotonic()
        self._lock = threading.RLock()

    def is_external_running(self):
        """Проверяет, запущено ли отдельное окно консоли."""
        return self._process is not None and self._process.poll() is None

    def start_external(self):
        """Создаёт IPC-слушатель и запускает отдельное окно консоли в Windows."""
        if platform.system() != "Windows":
            return False

        failed = False
        with self._lock:
            if self.is_external_running():
                return False
            if self._thread and self._thread.is_alive():
                # Reuse only a live, non-stopping listener. A stopping worker
                # must finish before a fresh pipe and authentication key are created.
                if self._stop.is_set() or self._listener is None:
                    return False
                try:
                    self._process = subprocess.Popen(
                        [sys.executable, "-m", "core.console_client"],
                        env=self._environment, cwd=str(config.BASE_DIR),
                        creationflags=subprocess.CREATE_NEW_CONSOLE, close_fds=True,
                    )
                    return True
                except OSError:
                    return False

            self._stop.clear()
            address = rf"\\.\pipe\NeuroviaConsole-{uuid.uuid4().hex}"
            authkey = secrets.token_bytes(32)
            try:
                listener = Listener(address, family="AF_PIPE", authkey=authkey)
                self._listener = listener
                self._environment = os.environ.copy()
                self._environment[_PIPE_ENV] = address
                self._environment[_AUTH_ENV] = authkey.hex()
                self._thread = threading.Thread(
                    target=self._serve,
                    args=(listener,),
                    name="NeuroviaConsoleIpc",
                    daemon=True,
                )
                self._thread.start()
                self._process = subprocess.Popen(
                    [sys.executable, "-m", "core.console_client"],
                    env=self._environment, cwd=str(config.BASE_DIR),
                    creationflags=subprocess.CREATE_NEW_CONSOLE, close_fds=True,
                )
                return True
            except Exception:
                failed = True

        if failed:
            self.stop()
        return False

    def _serve(self, listener):
        try:
            while not self._stop.is_set():
                try:
                    connection = listener.accept()
                except (OSError, EOFError, ValueError):
                    break

                with self._lock:
                    if self._stop.is_set():
                        try:
                            connection.close()
                        except (OSError, ValueError):
                            pass
                        break
                    self._active_connection = connection

                try:
                    while not self._stop.is_set():
                        try:
                            request = connection.recv()
                        except (EOFError, OSError, ValueError):
                            break
                        command = request.get("command") if isinstance(request, dict) else None
                        if not isinstance(command, str) or len(command) > 128:
                            result = "Некорректная команда."
                        else:
                            result = self.execute(command)
                        try:
                            connection.send({"result": result})
                        except (EOFError, OSError, ValueError):
                            break
                finally:
                    with self._lock:
                        if self._active_connection is connection:
                            self._active_connection = None
                    try:
                        connection.close()
                    except (OSError, ValueError):
                        pass
        finally:
            try:
                listener.close()
            except (OSError, ValueError):
                pass
            with self._lock:
                if self._listener is listener:
                    self._listener = None
                    self._environment = None
                if self._thread is threading.current_thread():
                    self._thread = None

    def stop(self):
        """Останавливает IPC-слушатель и разблокирует ожидающий клиентский поток."""
        with self._lock:
            self._stop.set()
            listener = self._listener
            connection = self._active_connection
            thread = self._thread

        if connection is not None:
            try:
                connection.close()
            except (OSError, ValueError):
                pass
        if listener is not None:
            try:
                listener.close()
            except (OSError, ValueError):
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def execute(self, raw):
        """Обрабатывает разрешённую команду консоли и возвращает текстовый результат."""
        parts = (raw or "").strip().lstrip("/").split(maxsplit=1)
        if not parts:
            return ""
        command = parts[0].lower()
        if command == "help":
            return render_command_help(
                CONSOLE_COMMANDS,
                title="NEUROVIA · ЛОКАЛЬНАЯ КОНСОЛЬ",
            ).replace("<b>", "").replace("</b>", "").replace("<code>", "").replace("</code>", "").replace("<i>", "").replace("</i>", "")
        if command == "status":
            host, proc, warnings = collect_resource_lines([("Neurovia", os.getpid())])
            return "\\n".join([
                "═ NEUROVIA · СОСТОЯНИЕ ═",
                f"PID: {os.getpid()}",
                f"Python: {platform.python_version()}",
                f"Время работы: {format_uptime(time.monotonic() - self._started)}",
                "",
                "СИСТЕМА",
                *host,
                "",
                "ПРОЦЕСС",
                *proc,
                "",
                *warnings,
            ])
        if command == "diagnostics":
            lines = ["═ NEUROVIA · ДИАГНОСТИКА ═"]
            for name, path in (
                ("DATA_DIR", config.DATA_DIR),
                ("TEMP_DIR", config.TEMP_DIR),
                ("LOG_DIR", config.LOG_DIR),
            ):
                target = Path(path)
                available = target.is_dir() and os.access(target, os.R_OK | os.W_OK)
                lines.append(f"{'🟢' if available else '🔴'} {name}: {'доступен' if available else 'недоступен'}")
            return "\\n".join(lines)
        if command == "uptime":
            return f"🟢 Время работы консоли: {format_uptime(time.monotonic() - self._started)}"
        if command == "clear":
            return "__CLEAR__"
        if command in {"exit", "quit"}:
            return "__CLOSE__"
        return "⚠️ Неизвестная команда. Введи help."


__all__ = ["TerminalConsole"]
