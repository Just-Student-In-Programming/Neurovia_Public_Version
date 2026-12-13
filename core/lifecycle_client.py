"""Клиент аутентифицированного IPC для связи Neurovia с родительским контроллером."""

import logging
import os
import platform
import threading
import time
from multiprocessing.connection import Client

logger = logging.getLogger("neurovia.lifecycle")

STOP_JOIN_TIMEOUT = 2.0

_PIPE_ENV = "NEUROVIA_LIFECYCLE_PIPE"
_AUTH_ENV = "NEUROVIA_LIFECYCLE_AUTHKEY"


def extract_lifecycle_credentials() -> tuple[str, str] | None:
    """Извлекает одноразовые IPC-реквизиты до запуска дочерних процессов."""
    address = os.environ.pop(_PIPE_ENV, None)
    authkey_hex = os.environ.pop(_AUTH_ENV, None)
    if not address or not authkey_hex:
        if address or authkey_hex:
            logger.warning("Incomplete lifecycle IPC credentials were discarded.")
        return None
    return address, authkey_hex


class LifecycleClient:
    """Принимает разрешённые команды управления жизненным циклом от локального контроллера."""

    def __init__(self, shutdown_callback, maintenance_callback=None, connect_timeout: float = 20.0) -> None:
        self._shutdown_callback = shutdown_callback
        self._maintenance_callback = maintenance_callback
        self._connect_timeout = connect_timeout
        self._stop_event = threading.Event()
        self._thread = None
        self._connection = None

    def start(self, credentials: tuple[str, str] | None = None) -> bool:
        """Запускает IPC-поток, используя переданные или извлечённые из среды реквизиты."""
        # Всегда очищаем переменные окружения. Bootstrap мог извлечь реквизиты заранее
        # и передать их напрямую, чтобы они не попали во внешние процессы проверки версии.
        environment_address = os.environ.pop(_PIPE_ENV, None)
        environment_authkey = os.environ.pop(_AUTH_ENV, None)
        if credentials is None:
            address, authkey_hex = environment_address, environment_authkey
        else:
            address, authkey_hex = credentials
        if not address or not authkey_hex:
            return False
        if platform.system() != "Windows":
            logger.error("Lifecycle IPC is available only on Windows.")
            return False
        if self._thread is not None and self._thread.is_alive():
            return False

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            args=(address, authkey_hex),
            name="NeuroviaLifecycleClient",
            daemon=True,
        )
        self._thread.start()
        return True

    def _run(self, address: str, authkey_hex: str) -> None:
        connection = None
        try:
            try:
                authkey = bytes.fromhex(authkey_hex)
            except ValueError:
                logger.error("Invalid lifecycle IPC authentication key.")
                if not self._stop_event.is_set():
                    self._request_shutdown()
                return
            if len(authkey) != 32:
                logger.error("Invalid lifecycle IPC authentication key length.")
                if not self._stop_event.is_set():
                    self._request_shutdown()
                return

            deadline = time.monotonic() + self._connect_timeout
            while not self._stop_event.is_set() and time.monotonic() < deadline:
                try:
                    connection = Client(address, family="AF_PIPE", authkey=authkey)
                    break
                except (OSError, EOFError):
                    self._stop_event.wait(0.25)

            if connection is None:
                if not self._stop_event.is_set():
                    logger.error("Could not connect to the Neurovia process manager.")
                    self._request_shutdown()
                return

            self._connection = connection
            connection.send({"type": "ready", "pid": os.getpid()})
            while not self._stop_event.is_set():
                try:
                    request = connection.recv()
                except (EOFError, OSError):
                    if not self._stop_event.is_set():
                        logger.warning("Process manager connection was lost; shutting down Neurovia.")
                        self._request_shutdown()
                    return

                if not isinstance(request, dict):
                    logger.warning("Ignored malformed lifecycle IPC request.")
                    continue
                if request.get("action") == "maintenance":
                    callback = self._maintenance_callback
                    enabled = bool(request.get("enabled"))
                    succeeded = False
                    try:
                        if callback is not None:
                            callback(enabled)
                            succeeded = True
                    except Exception:
                        logger.exception("Could not change Neurovia maintenance mode.")
                    try:
                        connection.send({
                            "type": "maintenance_ack",
                            "request_id": request.get("request_id"),
                            "enabled": enabled,
                            "success": succeeded,
                        })
                    except (EOFError, OSError):
                        logger.warning("Could not acknowledge maintenance mode change.")
                        return
                    continue
                if request.get("action") == "shutdown":
                    logger.info("Graceful shutdown requested by the process manager.")
                    self._request_shutdown()
                    return
                logger.warning("Ignored unsupported lifecycle IPC action.")
        except (EOFError, OSError):
            if not self._stop_event.is_set():
                logger.exception("Lifecycle IPC connection failed.")
                self._request_shutdown()
        except Exception:
            logger.exception("Unexpected lifecycle IPC client failure.")
            if not self._stop_event.is_set():
                self._request_shutdown()
        finally:
            self._connection = None
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass

    def _request_shutdown(self) -> None:
        try:
            self._shutdown_callback()
        except Exception:
            logger.exception("Could not request graceful Neurovia shutdown.")

    def stop(self, timeout: float = STOP_JOIN_TIMEOUT) -> bool:
        """Останавливает IPC-клиент и ограниченное время ожидает завершения его потока."""
        self._stop_event.set()
        connection = self._connection
        if connection is not None:
            try:
                connection.close()
            except OSError:
                logger.debug("Lifecycle IPC connection was already closed.")

        thread = self._thread
        if thread is None or thread is threading.current_thread():
            return True

        thread.join(timeout=max(0.0, float(timeout)))
        stopped = not thread.is_alive()
        if not stopped:
            logger.warning(
                "Lifecycle IPC thread did not stop within %.1f seconds.",
                max(0.0, float(timeout)),
            )
        return stopped


__all__ = ["LifecycleClient"]
