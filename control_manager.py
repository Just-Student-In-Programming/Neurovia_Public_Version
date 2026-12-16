"""Independent Telegram controller for starting and stopping the Neurovia bot."""

import logging
from logging.handlers import RotatingFileHandler
import os
import html
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import tempfile
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv
from telebot import TeleBot, types

from core.process_supervisor import ProcessSupervisor
from core.single_instance import SingleInstanceLock
from presentation.telegram_delivery import install_message_safety
from core.command_cleanup import CommandMessageCleaner, format_actor_html
from core.system_monitor import collect_resource_lines, format_uptime
from core.telegram_identity import initialize_bot_identity
from core.telegram_connection import _TelegramPollingConnectionMonitor
from core.time_utils import TimezoneFormatter
from core.diagnostic_formatters import render_diagnostic_report
from services.runtime_metrics import RuntimeMetrics
from security.admin.command_registry import CONTROL_COMMANDS as CONTROL_COMMAND_DEFINITIONS

BASE_DIR = Path(__file__).resolve().parent
logger = logging.getLogger("neurovia.control_manager")
_started_at = time.monotonic()

CONTROL_COMMANDS = tuple(
    types.BotCommand(command.name, command.description[:256])
    for command in CONTROL_COMMAND_DEFINITIONS
)


@dataclass(frozen=True)
class ControlSettings:
    """Settings required by the standalone Telegram process controller."""

    token: str
    admin_chat_id: int
    admin_ids: frozenset[int]
    python_executable: Path
    owner_id: int = 0
    auto_delete_commands: bool = False


def _parse_admin_ids() -> frozenset[int]:
    values = set()
    for item in os.getenv("ADMIN_IDS", "").split(","):
        item = item.strip()
        if item:
            try:
                values.add(int(item))
            except ValueError as exc:
                raise ValueError("ADMIN_IDS должен содержать числовые Telegram ID через запятую.") from exc
    legacy_id = os.getenv("ADMIN_ID", "").strip()
    if legacy_id:
        try:
            parsed_legacy_id = int(legacy_id)
        except ValueError as exc:
            raise ValueError("ADMIN_ID должен быть числовым Telegram ID.") from exc
        if parsed_legacy_id:
            values.add(parsed_legacy_id)
    return frozenset(values)


def load_settings() -> ControlSettings:
    """Load only controller settings; the main bot's Groq token is not required."""
    load_dotenv(BASE_DIR / ".env")
    token = os.getenv("CONTROL_BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("Не задан CONTROL_BOT_TOKEN в .env (токен отдельного управляющего бота).")

    try:
        admin_chat_id = int(os.getenv("ADMIN_CHAT_ID", "0"))
    except ValueError as exc:
        raise ValueError("ADMIN_CHAT_ID должен быть числовым ID Telegram-группы.") from exc
    if not admin_chat_id:
        raise ValueError("Не задан ADMIN_CHAT_ID в .env.")

    admin_ids = _parse_admin_ids()
    if not admin_ids:
        raise ValueError("Не задан ADMIN_IDS в .env.")
    try:
        owner_id = int(os.getenv("ADMIN_ID", "0"))
    except ValueError as exc:
        raise ValueError("ADMIN_ID должен быть числовым Telegram ID владельца.") from exc
    if owner_id < 0:
        raise ValueError("ADMIN_ID владельца не может быть отрицательным.")
    if owner_id and owner_id not in admin_ids:
        raise ValueError("ADMIN_ID владельца должен входить в ADMIN_IDS.")

    auto_delete_commands = os.getenv(
        "CONTROL_BOT_AUTO_DELETE_COMMANDS", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}

    configured_python = os.getenv("NEUROVIA_PYTHON", "").strip()
    if configured_python:
        candidate = Path(configured_python).expanduser()
        if not candidate.is_absolute() and not candidate.exists():
            resolved = shutil.which(configured_python)
            candidate = Path(resolved) if resolved else candidate
        python_executable = candidate.resolve()
        # The Windows Python Launcher (py.exe) creates a second process.
        # Popen would then track the launcher PID while Neurovia reports the
        # actual interpreter PID, correctly failing the authenticated handshake.
        if python_executable.name.lower() in {"py.exe", "py"}:
            try:
                resolved = subprocess.run(
                    [
                        str(python_executable),
                        "-c",
                        "import sys; print(sys.executable)",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                interpreter = Path(resolved.stdout.strip()).expanduser().resolve()
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                raise ValueError(
                    "Не удалось определить настоящий Python через NEUROVIA_PYTHON. "
                    "Укажи путь непосредственно к python.exe из .venv."
                ) from exc
            if interpreter.name.lower() not in {"python.exe", "pythonw.exe"} or not interpreter.is_file():
                raise ValueError(
                    "NEUROVIA_PYTHON должен разрешаться в настоящий python.exe/pythonw.exe."
                )
            python_executable = interpreter
        elif python_executable.name.lower() not in {"python.exe", "pythonw.exe"}:
            raise ValueError(
                "NEUROVIA_PYTHON должен указывать непосредственно на python.exe "
                "или pythonw.exe, а не на загрузчик/обёртку."
            )
    else:
        # The controller may run under pythonw.exe to stay detached from a console.
        # Start the main application with the matching console-capable interpreter
        # so its normal logging/diagnostics behavior is preserved.
        controller_python = Path(sys.executable).resolve()
        if controller_python.name.lower() == "pythonw.exe":
            console_python = controller_python.with_name("python.exe")
            python_executable = console_python if console_python.is_file() else controller_python
        else:
            python_executable = controller_python

    if not python_executable.is_file():
        raise FileNotFoundError(f"Python для запуска Neurovia не найден: {python_executable}")

    return ControlSettings(
        token=token,
        admin_chat_id=admin_chat_id,
        admin_ids=admin_ids,
        python_executable=python_executable,
        owner_id=owner_id,
        auto_delete_commands=auto_delete_commands,
    )


class ControlManager:
    """Allow-listed Telegram commands backed by one fixed local process supervisor."""

    def __init__(self, bot: TeleBot, settings: ControlSettings, supervisor: ProcessSupervisor):
        self.bot = bot
        self.settings = settings
        self.supervisor = supervisor
        self.command_cleaner = (
            CommandMessageCleaner(bot, settings.admin_chat_id)
            if settings.auto_delete_commands
            else None
        )
        self._pending_confirmations = {}
        self._confirmation_lock = threading.RLock()
        self._operation_lock = threading.RLock()
        self._active_operation = None
        self._wipe_confirmation = None
        self._wipe_lock = threading.Lock()
        self._wipe_in_progress = False
        self.shutdown_event = threading.Event()
        self.bot.register_message_handler(
            self.request_wipe, commands=["wipe"]
        )
        self.bot.register_message_handler(
            self.confirm_wipe, commands=["wipe_confirm"]
        )
        self.bot.register_callback_query_handler(
            self.handle_callback,
            func=lambda call: bool(
                getattr(call, "data", "")
                and (
                    call.data.startswith("nvctl:")
                    or call.data.startswith("nvctl2:")
                )
            ),
        )
        self.bot.register_message_handler(
            self.handle_command,
            commands=["start", "pause", "stop", "shutdown", "restart", "status", "diagnostics"],
        )

    def _is_owner(self, message) -> bool:
        return (
            getattr(getattr(message, "from_user", None), "id", None)
            == self.settings.owner_id
            and getattr(getattr(message, "chat", None), "id", None)
            == self.settings.admin_chat_id
        )

    def _reset_wipe_state(self) -> None:
        """Release lifecycle and wipe guards after a failed or cancelled launch."""
        with self._operation_lock:
            if self._active_operation == "wipe":
                self._active_operation = None
            with self._wipe_lock:
                self._wipe_in_progress = False

    def request_wipe(self, message) -> None:
        """Start the owner's time-limited confirmation flow for emergency data cleanup."""
        if not self._is_owner(message):
            self.bot.reply_to(message, "Нет доступа.")
            return
        with self._operation_lock:
            active_operation = self._active_operation
            with self._wipe_lock:
                already_in_progress = self._wipe_in_progress
                if not already_in_progress and active_operation is None:
                    token = secrets.token_hex(4)
                    self._wipe_confirmation = (token, time.monotonic() + 30.0)
                else:
                    token = None
        if already_in_progress:
            self.bot.reply_to(message, "⏳ Очистка уже выполняется.")
            return
        if active_operation is not None:
            self.bot.reply_to(
                message,
                "⏳ Выполняется операция управления. Дождись её завершения и повтори /wipe.",
            )
            return
        self.bot.reply_to(
            message,
            "☢️ <b>NEUROVIA · PROTOCOL ZERO</b>\n"
            "⚠️ <b>ПОДТВЕРЖДЕНИЕ ЭКСТРЕННОЙ ОЧИСТКИ</b>\n\n"
            "<b>Будут безвозвратно удалены:</b>\n"
            "• базы данных Neurovia и SQLite-кэши со служебными файлами;\n"
            "• архив ежедневных JSON-отчётов в <code>storage/reports</code>;\n"
            "• временные медиафайлы в <code>temp</code>;\n"
            "• все файлы журналов в каталоге <code>logs</code>.\n\n"
            "<b>Порядок выполнения:</b>\n"
            "1. Штатная остановка Neurovia и Control Manager.\n"
            "2. Перезапись и удаление выбранных runtime-файлов.\n"
            "3. Создание нового журнала и отправка итогового отчёта.\n\n"
            "Файл конфигурации .env сохраняется. Операция необратима; основной бот автоматически не запустится.\n"
            "Системные переменные окружения, резервные копии и внешние хранилища не затрагиваются.\n\n"
            f"Код действует 30 секунд. Для подтверждения отправь:\n"
            f"<code>/wipe_confirm {token}</code>",
            parse_mode="HTML",
        )

    def confirm_wipe(self, message) -> None:
        """Validate the owner's confirmation token and start the emergency cleanup."""
        if not self._is_owner(message):
            self.bot.reply_to(message, "Нет доступа.")
            return
        parts = (getattr(message, "text", "") or "").split()
        with self._operation_lock:
            active_operation = self._active_operation
            if active_operation is None:
                with self._wipe_lock:
                    pending = self._wipe_confirmation
                    valid = bool(
                        pending
                        and len(parts) == 2
                        and secrets.compare_digest(parts[1], pending[0])
                        and time.monotonic() <= pending[1]
                    )
                    if valid:
                        self._wipe_confirmation = None
                        self._wipe_in_progress = True
                        self._active_operation = "wipe"
                    elif pending and time.monotonic() > pending[1]:
                        self._wipe_confirmation = None
            else:
                valid = False
        if active_operation is not None:
            self.bot.reply_to(
                message,
                "⏳ Выполняется операция управления. Подтверждение не использовано; "
                "повтори его после завершения операции.",
            )
            return
        if not valid:
            self.bot.reply_to(message, "❌ Неверный или устаревший код подтверждения.")
            return

        # Process shutdown can take up to the supervisor timeout. Keep the
        # Telegram polling handler responsive and perform lifecycle work off-thread.
        try:
            self.bot.reply_to(
                message,
                "☢️ <b>PROTOCOL ZERO · ПОДТВЕРЖДЕНО</b>\n\n"
                "⏳ Подготавливаю очистку. Neurovia будет остановлена штатно; "
                "после этого откроется отдельная консоль процесса удаления. "
                "До завершения остановки файлы не затрагиваются.",
                parse_mode="HTML",
            )
            worker = threading.Thread(
                target=self._run_wipe_shutdown,
                args=(message,),
                name="NeuroviaWipeLauncher",
                daemon=True,
            )
            worker.start()
        except Exception:
            self._reset_wipe_state()
            logger.exception("Could not start asynchronous wipe launcher.")
            try:
                self.bot.reply_to(message, "❌ Не удалось запустить подготовку очистки.")
            except Exception:
                logger.exception("Could not report wipe launcher startup failure.")

    def _run_wipe_shutdown(self, message) -> None:
        operation_started = time.perf_counter()
        cancel_file = Path(tempfile.gettempdir()) / (
            f"neurovia-wipe-cancel-{os.getpid()}-{secrets.token_hex(8)}.flag"
        )
        try:
            state = self.supervisor.status()
            main_pid = state.get("pid")
            main_pid = int(main_pid) if main_pid else 0
            flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            cleanup_process = subprocess.Popen(
                [
                    str(self.settings.python_executable),
                    "-m",
                    "core.panic_cleanup",
                    "--parent-pid",
                    str(os.getpid()),
                    "--main-pid",
                    str(main_pid),
                    "--cancel-file",
                    str(cancel_file),
                    "--started-at",
                    str(operation_started),
                    "--project-dir",
                    str(BASE_DIR),
                ],
                cwd=str(BASE_DIR),
                stdin=None,
                stdout=None,
                stderr=None,
                close_fds=True,
                creationflags=flags,
            )
        except Exception:
            logger.exception("Could not start the detached panic-cleanup console.")
            self._reset_wipe_state()
            try:
                self.bot.reply_to(
                    message,
                    "❌ <b>PROTOCOL ZERO · НЕ ЗАПУЩЕН</b>\n\n"
                "Не удалось открыть процесс очистки. Neurovia продолжает работу. "
                "Удаление данных не начиналось.",
                    parse_mode="HTML",
                )
            except Exception:
                logger.exception("Could not report cleanup console launch failure.")
            return

        try:
            self.bot.reply_to(
                message,
                "☢️ <b>PROTOCOL ZERO · ЗАПУЩЕН</b>\n\n"
                "🧨 Консоль очистки открыта. Выполняется штатная остановка Neurovia. "
                "Удаление начнётся только после завершения Neurovia и Control Manager.",
                parse_mode="HTML",
            )
        except Exception:
            logger.exception("Could not send wipe-started notice; continuing shutdown.")

        try:
            stopped = self.supervisor.stop()
        except Exception:
            logger.exception("Could not stop Neurovia for emergency cleanup.")
            stopped = False

        if not stopped:
            try:
                cancel_file.write_text("cancelled", encoding="utf-8")
            except OSError:
                logger.exception(
                    "Could not signal cleanup worker cancellation; terminating worker."
                )
                try:
                    cleanup_process.terminate()
                except Exception:
                    logger.exception("Could not terminate cleanup worker; trying wait/kill.")
                try:
                    cleanup_process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        cleanup_process.kill()
                    except Exception:
                        logger.exception("Could not kill cleanup worker.")
                    try:
                        cleanup_process.wait(timeout=5)
                    except Exception:
                        logger.critical(
                            "Cleanup worker may still be alive after cancellation failure.",
                            exc_info=True,
                        )
                except Exception:
                    logger.exception("Could not confirm cleanup worker termination.")
                    try:
                        cleanup_process.kill()
                        cleanup_process.wait(timeout=5)
                    except Exception:
                        logger.critical(
                            "Cleanup worker may still be alive after cancellation failure.",
                            exc_info=True,
                        )
            self._reset_wipe_state()
            try:
                self.bot.reply_to(
                    message,
                    "❌ <b>PROTOCOL ZERO · ОТМЕНЁН</b>\n\n"
                    "Не удалось штатно остановить Neurovia. Очистка отменена; "
                    "базы данных и журналы не удалялись.",
                    parse_mode="HTML",
                )
            except Exception:
                logger.exception("Could not report wipe shutdown failure to Telegram.")
            return

        try:
            self.bot.reply_to(
                message,
                "✅ <b>NEUROVIA ОСТАНОВЛЕНА</b>\n\n"
                "Ожидается завершение Control Manager. После этого будут обработаны "
                "базы данных, служебные файлы SQLite и журналы. Оба процесса "
                "останутся остановленными.",
                parse_mode="HTML",
            )
        except Exception:
            logger.exception("Could not send wipe completion notice; continuing shutdown.")
        finally:
            self.shutdown_event.set()
            self.bot.stop_polling()

    def configure_commands(self) -> None:
        """Expose controller commands only to configured admins in the admin group."""
        try:
            for scope in (
                types.BotCommandScopeDefault(),
                types.BotCommandScopeAllPrivateChats(),
                types.BotCommandScopeAllGroupChats(),
            ):
                self.bot.set_my_commands([], scope=scope)
            self.bot.set_my_commands(
                [],
                scope=types.BotCommandScopeChat(chat_id=self.settings.admin_chat_id),
            )
            for admin_id in sorted(self.settings.admin_ids):
                commands = CONTROL_COMMANDS
                if admin_id != self.settings.owner_id:
                    commands = tuple(
                        command for command in CONTROL_COMMANDS
                        if command.command != "wipe"
                    )
                self.bot.set_my_commands(
                    commands,
                    scope=types.BotCommandScopeChatMember(
                        chat_id=self.settings.admin_chat_id,
                        user_id=admin_id,
                    ),
                )
            logger.info("Control bot command menu registered for %s admin(s).", len(self.settings.admin_ids))
        except Exception:
            logger.exception("Could not configure Telegram controller command menu.")

    def _is_authorized(self, message) -> bool:
        user = getattr(message, "from_user", None)
        chat = getattr(message, "chat", None) or getattr(getattr(message, "message", None), "chat", None)
        actor_id = getattr(user, "id", None)
        chat_id = getattr(chat, "id", None)
        allowed = chat_id == self.settings.admin_chat_id and actor_id in self.settings.admin_ids
        if not allowed:
            logger.warning(
                "Rejected controller command | chat_id=%s | actor_id=%s",
                chat_id,
                actor_id,
            )
        return allowed

    def _control_markup(self, refresh_action):
        """Expose only lifecycle actions supported by the current process state."""
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton(
                "🔄 Обновить",
                callback_data=f"nvctl2:{refresh_action}",
            )
        )
        state = self.supervisor.status()
        state = state if isinstance(state, dict) else {}
        with self._operation_lock:
            operation_in_progress = self._active_operation is not None

        if (
            operation_in_progress
            or not state.get("running")
            or not state.get("managed")
            or not state.get("connected")
            or state.get("starting")
        ):
            if not state.get("running") and not operation_in_progress:
                markup.add(
                    types.InlineKeyboardButton(
                        "▶️ Запустить",
                        callback_data="nvctl2:start",
                    )
                )
            return markup

        if state.get("maintenance"):
            markup.add(
                types.InlineKeyboardButton(
                    "▶️ Возобновить",
                    callback_data="nvctl2:start",
                )
            )
        else:
            markup.add(
                types.InlineKeyboardButton(
                    "⏸ Пауза запросов",
                    callback_data="nvctl2:pause",
                )
            )
        markup.row(
            types.InlineKeyboardButton("🛑 Остановить", callback_data="nvctl2:stop"),
            types.InlineKeyboardButton("♻️ Рестарт", callback_data="nvctl2:restart"),
        )
        return markup

    def _status_markup(self):
        return self._control_markup("refresh")

    def _diagnostics_markup(self):
        return self._control_markup("refresh_diagnostics")

    def _confirmation_markup(self, token):
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("✅ Подтвердить", callback_data=f"nvctl2:confirm:{token}"),
            types.InlineKeyboardButton("❌ Отмена", callback_data=f"nvctl2:cancel:{token}"),
        )
        return markup

    @staticmethod
    def _metric_html(value):
        escaped = html.escape(str(value))
        return re.sub(r"(?<![\w])(\d+(?:\.\d+)?(?:%| МБ| ГБ)?)", r"<code>\1</code>", escaped)

    def _status_text(self) -> str:
        """Compact one-glance health summary; detailed checks belong to diagnostics."""
        state = self.supervisor.status()
        state = state if isinstance(state, dict) else {}

        expected_running = bool(state.get("expected_running", state.get("running", False)))
        startup_pending = bool(state.get("starting"))
        if not state.get("running"):
            if expected_running:
                neurovia_status = "🔴 Неожиданно остановлен"
            else:
                neurovia_status = "⚪ Остановлен"
        elif state.get("maintenance"):
            neurovia_status = "⏸ На паузе"
        elif not state.get("managed", True):
            neurovia_status = "🟠 Запущен вне менеджера"
        elif state.get("connected"):
            neurovia_status = "🟢 Работает"
        elif startup_pending:
            neurovia_status = "🟡 Запускается"
        else:
            neurovia_status = "🔴 Нет связи с процессом"

        manager_uptime = format_uptime(time.monotonic() - _started_at)
        if (
            state.get("running")
            and state.get("managed", True)
            and not state.get("connected")
        ):
            # Before the authenticated IPC handshake, the reported PID may
            # still be the launcher rather than the actual Neurovia process.
            neurovia_uptime = "определяется"
        else:
            neurovia_uptime = (
                format_uptime(state["uptime_seconds"])
                if isinstance(state.get("uptime_seconds"), (int, float))
                and not isinstance(state.get("uptime_seconds"), bool)
                and state["uptime_seconds"] >= 0
                else "н/д"
            )

        host_lines, _process_lines, resource_warnings = collect_resource_lines([])
        try:
            snapshot = RuntimeMetrics(
                BASE_DIR / "storage" / "data" / "neurovia.sqlite3"
            ).snapshot()
            today = snapshot.get("today", {}) if isinstance(snapshot, dict) else {}
            requests = int(today.get("requests", 0) or 0)
            admin_requests = int(today.get("admin_requests", 0) or 0)
            errors = int(today.get("errors", 0) or 0)
            admin_suffix = f" (+{admin_requests} админ)" if admin_requests else ""
            activity = (
                f"Обращения: <code>{requests}</code>{admin_suffix} | "
                f"Ошибки AI: <code>{errors}</code>"
            )
        except Exception:
            logger.exception("Could not read daily request metrics for status.")
            activity = "Запросы за сегодня: <code>нет данных</code>"

        lines = [
            "<b>🎛️ СОСТОЯНИЕ СИСТЕМЫ</b>",
            f"<b>Control Manager:</b> 🟢 Работает · Uptime <code>{manager_uptime}</code>",
            f"<b>Neurovia:</b> {neurovia_status} · Uptime <code>{neurovia_uptime}</code>",
            "",
            "<b>💻 НАГРУЗКА СЕРВЕРА</b>",
            *[self._metric_html(line) for line in host_lines],
            "",
            "<b>📊 СЕГОДНЯ</b>",
            activity,
        ]
        if resource_warnings:
            lines.extend([
                "",
                "<b>⚠️ Нагрузка требует внимания</b>",
                *[f"• {html.escape(item.split(': ', 1)[-1])}" for item in resource_warnings[:4]],
            ])
        return "\n".join(lines)

    def _status_check_markup(self):
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("📊 Проверить статус", callback_data="nvctl2:refresh"))
        return markup

    def _status_refresh_markup(self):
        """Refresh the compact status message without exposing process controls."""
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("🔄 Обновить", callback_data="nvctl2:refresh_status"))
        return markup

    def _edit_panel(self, call, text=None):
        self.bot.edit_message_text(text or self._status_text(), call.message.chat.id,
                                   call.message.message_id, reply_markup=self._status_markup(), parse_mode="HTML")

    def _schedule_status_refresh(self, chat_id, message_id=None, timeout=30.0, *, operation="start"):
        """Update the initiating message when the process startup result is known."""
        if not isinstance(chat_id, int):
            return

        def publish(text):
            with self._operation_lock:
                if self._active_operation == operation:
                    self._active_operation = None
            try:
                if isinstance(message_id, int):
                    self.bot.edit_message_text(
                        f"{text}\n\n{self._status_text()}",
                        chat_id,
                        message_id,
                        reply_markup=self._status_markup(),
                        parse_mode="HTML",
                    )
                else:
                    self.bot.send_message(chat_id, text, parse_mode="HTML")
            except Exception:
                logger.exception(
                    "Could not publish final Neurovia operation result | operation=%s",
                    operation,
                )

        def wait_for_result():
            deadline = time.monotonic() + timeout
            last_state = {}
            while time.monotonic() < deadline:
                try:
                    state = self.supervisor.status()
                    last_state = state if isinstance(state, dict) else {}
                    if last_state.get("running") and last_state.get("connected"):
                        result = (
                            "🔄 Neurovia перезапущена."
                            if operation == "restart"
                            else "🟢 Neurovia запущена."
                        )
                        publish(result)
                        return
                    if not last_state.get("running") and last_state.get("expected_running"):
                        break
                    if not last_state.get("running") and last_state.get("exit_code") not in (None, 0):
                        break
                except Exception:
                    logger.exception("Could not verify Neurovia operation | operation=%s", operation)
                    publish("❌ Не удалось проверить результат операции. Подробности — в локальном журнале.")
                    return
                time.sleep(0.5)

            exit_code = last_state.get("exit_code")
            verb = "перезапустить" if operation == "restart" else "запустить"
            if exit_code not in (None, 0):
                result = (
                    f"❌ Не удалось {verb}: процесс завершился с ошибкой "
                    f"(код {exit_code}). Подробности — в локальном журнале."
                )
            elif last_state.get("running"):
                result = (
                    f"❌ Не удалось {verb}: Neurovia не подтвердила готовность "
                    "за отведённое время. Подробности — в локальных журналах."
                )
            else:
                result = f"❌ Не удалось {verb}: процесс не запустился. Подробности — в локальном журнале."
            publish(result)

        try:
            threading.Thread(
                target=wait_for_result,
                name=f"NeuroviaControl{operation.title()}Result",
                daemon=True,
            ).start()
        except Exception:
            with self._operation_lock:
                if self._active_operation == operation:
                    self._active_operation = None
            logger.exception(
                "Could not start Neurovia startup result watcher | operation=%s",
                operation,
            )

    def _start_lifecycle_operation(self, chat_id, message_id, operation):
        """Run blocking stop/restart work outside Telegram polling."""
        if not isinstance(chat_id, int) or not isinstance(message_id, int):
            return False
        with self._operation_lock:
            if self._active_operation is not None:
                return False
            self._active_operation = operation

        progress = (
            "⏳ Останавливаю Neurovia штатно. Это может занять до 30 секунд."
            if operation == "stop"
            else "⏳ Перезапускаю Neurovia. Остановка и запуск выполняются в фоне."
        )
        try:
            self.bot.edit_message_text(
                progress,
                chat_id,
                message_id,
                reply_markup=self._status_markup(),
                parse_mode="HTML",
            )
        except Exception:
            logger.exception(
                "Could not publish lifecycle operation progress | operation=%s",
                operation,
            )

        def run():
            result = "❌ Неизвестная операция."
            try:
                result = (
                    self._stop_action()
                    if operation == "stop"
                    else self._restart_action()
                )
                if operation == "restart" and result.startswith("⏳"):
                    deadline = time.monotonic() + 30.0
                    state = {}
                    while time.monotonic() < deadline:
                        state = self.supervisor.status()
                        state = state if isinstance(state, dict) else {}
                        if state.get("running") and state.get("connected"):
                            result = "🔄 Neurovia перезапущена."
                            break
                        if not state.get("running") and state.get("exit_code") not in (None, 0):
                            result = (
                                "❌ Не удалось запустить Neurovia после остановки "
                                f"(код {state.get('exit_code')}). Подробности — в локальном журнале."
                            )
                            break
                        time.sleep(0.5)
                    else:
                        result = "❌ Neurovia не подтвердила готовность после перезапуска за 30 секунд."
            except Exception:
                logger.exception(
                    "Background lifecycle operation failed | operation=%s",
                    operation,
                )
                result = "❌ Не удалось выполнить операцию. Подробности — в локальном журнале."
            finally:
                with self._operation_lock:
                    self._active_operation = None
                try:
                    self.bot.edit_message_text(
                        f"{result}\n\n{self._status_text()}",
                        chat_id,
                        message_id,
                        reply_markup=self._status_markup(),
                        parse_mode="HTML",
                    )
                except Exception:
                    logger.exception(
                        "Could not publish lifecycle operation result | operation=%s",
                        operation,
                    )

        try:
            threading.Thread(
                target=run,
                name=f"NeuroviaControl{operation.title()}",
                daemon=True,
            ).start()
            return True
        except Exception:
            with self._operation_lock:
                self._active_operation = None
            logger.exception("Could not start background lifecycle operation | operation=%s", operation)
            try:
                self.bot.edit_message_text(
                    "❌ Не удалось запустить фоновую операцию управления.",
                    chat_id,
                    message_id,
                    reply_markup=self._status_markup(),
                    parse_mode="HTML",
                )
            except Exception:
                logger.exception("Could not publish background operation startup failure.")
            return False

    def _prune_confirmations(self, now=None) -> None:
        current = time.monotonic() if now is None else now
        with self._confirmation_lock:
            expired = [
                token
                for token, item in self._pending_confirmations.items()
                if current >= item[2]
            ]
        for token in expired:
            self._expire_confirmation(token)

    def _expire_confirmation(self, token):
        """Remove an expired confirmation message and notify the admin chat."""
        with self._confirmation_lock:
            pending = self._pending_confirmations.get(token)
            if pending is None:
                return

            remaining = pending[2] - time.monotonic()
            if remaining > 0:
                timer = threading.Timer(
                    remaining,
                    self._expire_confirmation,
                    args=(token,),
                )
                timer.daemon = True
                timer.start()
                return

            self._pending_confirmations.pop(token, None)
            chat_id, message_id = pending[3], pending[4]

        if not isinstance(chat_id, int) or not isinstance(message_id, int):
            return

        try:
            self.bot.delete_message(chat_id, message_id)
        except Exception:
            logger.exception("Could not delete expired confirmation message | token=%s", token)

        try:
            self.bot.send_message(chat_id, "⌛ Время подтверждения истекло.")
        except Exception:
            logger.exception("Could not send confirmation-expired notice | token=%s", token)

    def _ask_confirmation(self, action, actor_id, call=None, message=None):
        self._prune_confirmations()
        token = secrets.token_hex(4)
        deadline = time.monotonic() + 10
        with self._confirmation_lock:
            if len(self._pending_confirmations) >= 100:
                body = (
                    "⚠️ Слишком много ожидающих подтверждений. "
                    "Заверши или дождись истечения предыдущих действий."
                )
                if call is not None:
                    self.bot.edit_message_text(
                        body,
                        call.message.chat.id,
                        call.message.message_id,
                        reply_markup=self._status_markup(),
                    )
                elif self.command_cleaner is not None:
                    actor = format_actor_html(getattr(message, "from_user", None))
                    self.bot.send_message(
                        message.chat.id,
                        f"{html.escape(body)}\n\n👤 <b>Инициатор:</b> {actor}",
                        reply_markup=self._status_markup(),
                        parse_mode="HTML",
                    )
                else:
                    self.bot.reply_to(message, body, reply_markup=self._status_markup())
                return False
            self._pending_confirmations[token] = (
                action,
                actor_id,
                deadline,
                None,
                None,
            )

        headings = {
            "pause": "ПАУЗЫ ПРИЁМА ЗАПРОСОВ",
            "stop": "ШТАТНОЙ ОСТАНОВКИ NEUROVIA",
            "shutdown": "ШТАТНОЙ ОСТАНОВКИ NEUROVIA",
            "restart": "ПЕРЕЗАПУСКА",
        }
        details = {
            "pause": "Приём запросов будет временно приостановлен.",
            "stop": "Neurovia будет штатно остановлена.",
            "shutdown": "Neurovia будет штатно остановлена.",
            "restart": "Neurovia будет остановлена и запущена заново.",
        }
        heading = headings.get(action, "ДЕЙСТВИЯ")
        detail = details.get(action, "Неизвестное действие.")
        body = (
            f"⚠️ ПОДТВЕРЖДЕНИЕ: {heading}\n\n"
            f"{detail}\n\n"
            "Подтверди действие в течение 10 секунд. Кнопка доступна только инициатору."
        )
        markup = self._confirmation_markup(token)
        try:
            if call is not None:
                self.bot.edit_message_text(
                    body,
                    call.message.chat.id,
                    call.message.message_id,
                    reply_markup=markup,
                )
                confirmation_message = call.message
            elif self.command_cleaner is not None:
                actor = format_actor_html(getattr(message, "from_user", None))
                confirmation_message = self.bot.send_message(
                    message.chat.id,
                    f"{html.escape(body)}\n\n👤 <b>Инициатор:</b> {actor}",
                    reply_markup=markup,
                    parse_mode="HTML",
                )
            else:
                confirmation_message = self.bot.reply_to(
                    message,
                    body,
                    reply_markup=markup,
                )

            chat_id = confirmation_message.chat.id
            message_id = confirmation_message.message_id
            with self._confirmation_lock:
                pending = self._pending_confirmations.get(token)
                if pending is not None:
                    self._pending_confirmations[token] = (
                        pending[0],
                        pending[1],
                        pending[2],
                        chat_id,
                        message_id,
                    )

            timer = threading.Timer(
                max(0, deadline - time.monotonic()),
                self._expire_confirmation,
                args=(token,),
            )
            timer.daemon = True
            timer.start()
            return True
        except Exception:
            with self._confirmation_lock:
                self._pending_confirmations.pop(token, None)
            logger.exception("Could not publish confirmation prompt | action=%s", action)
            raise

    def _start_action(self):
        resume_from_maintenance = False
        with self._operation_lock:
            if self._active_operation is not None:
                return "ℹ️ Уже выполняется операция управления. Дождись её завершения."
            state = self.supervisor.status()
            if state.get("running"):
                if not state.get("managed"):
                    return "⚠️ Neurovia запущена вне Control Manager. Управление процессом недоступно."
                if not state.get("connected"):
                    if state.get("starting"):
                        self._active_operation = "start"
                        return "⏳ Neurovia запускается. Ожидаю готовности."
                    return "❌ Neurovia запущена, но Lifecycle IPC не подключён. Управление недоступно."
                if state.get("maintenance"):
                    self._active_operation = "maintenance"
                    resume_from_maintenance = True
                else:
                    return "ℹ️ Neurovia уже запущена."
            else:
                self._active_operation = "start"

        if resume_from_maintenance:
            try:
                if self.supervisor.set_maintenance(False):
                    return "🟢 Режим технических работ выключен."
                return "❌ Не удалось выключить режим технических работ."
            finally:
                with self._operation_lock:
                    if self._active_operation == "maintenance":
                        self._active_operation = None

        try:
            started = self.supervisor.start()
        except Exception:
            with self._operation_lock:
                if self._active_operation == "start":
                    self._active_operation = None
            raise
        if not started:
            with self._operation_lock:
                if self._active_operation == "start":
                    self._active_operation = None
            return "❌ Не удалось запустить Neurovia: запуск уже выполняется или обнаружен другой экземпляр. Проверь /status."
        return "⏳ Запускаю Neurovia."

    def _pause_action(self):
        with self._operation_lock:
            if self._active_operation is not None:
                return "⏳ Дождись завершения текущей операции управления."
        state = self.supervisor.status()
        if not state.get("running"):
            return "ℹ️ Neurovia не запущена."
        if state.get("maintenance"):
            return "ℹ️ Режим технических работ уже включён."
        return (
            "🛠 Режим технических работ включён."
            if self.supervisor.set_maintenance(True)
            else "❌ Не удалось включить режим технических работ: Neurovia недоступна."
        )

    def _stop_action(self):
        return self._shutdown_action()

    def _shutdown_action(self):
        state = self.supervisor.status()
        if not state.get("running"):
            return "ℹ️ Neurovia уже остановлена."
        if not state.get("managed"):
            return "❌ Не удалось остановить Neurovia: процесс не находится под управлением Control Manager."
        if self.supervisor.stop():
            return "🔴 Neurovia остановлена."

        after = self.supervisor.status()
        if after.get("running"):
            return "❌ Не удалось остановить Neurovia: процесс продолжает работать."
        exit_code = after.get("exit_code")
        if exit_code not in (None, 0):
            return f"❌ Neurovia завершилась с ошибкой (код {exit_code}). Подробности — в локальном журнале."
        return "❌ Не удалось подтвердить остановку Neurovia. Подробности — в локальном журнале."

    def _restart_action(self):
        if self.supervisor.restart():
            return "⏳ Перезапускаю Neurovia."
        return "❌ Не удалось перезапустить Neurovia: старый процесс не остановился. Новый экземпляр не запускался."

    def handle_callback(self, call):
        """Authorize and dispatch controller inline-button actions."""
        if not self._is_authorized(call):
            self.bot.answer_callback_query(call.id, "⛔ Недостаточно прав.", show_alert=True)
            return
        if self._wipe_in_progress:
            self.bot.answer_callback_query(
                call.id,
                "Экстренная очистка уже выполняется.",
                show_alert=True,
            )
            return

        self.bot.answer_callback_query(call.id)
        callback_data = getattr(call, "data", "") or ""
        parts = callback_data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        actor_id = getattr(getattr(call, "from_user", None), "id", None)

        # Old status messages used nvctl:stop for pause and nvctl:shutdown
        # for a real stop. Keep those meanings for already-sent Telegram buttons.
        if callback_data.startswith("nvctl:"):
            if action == "stop":
                action = "pause"
            elif action == "shutdown":
                action = "stop"

        if action == "refresh":
            self._edit_panel(call)
            return
        if action == "refresh_status":
            self.bot.edit_message_text(
                self._status_text(),
                call.message.chat.id,
                call.message.message_id,
                reply_markup=self._status_refresh_markup(),
                parse_mode="HTML",
            )
            return
        if action == "refresh_diagnostics":
            self.bot.edit_message_text(
                self._diagnostics_text(),
                call.message.chat.id,
                call.message.message_id,
                reply_markup=self._diagnostics_markup(),
                parse_mode="HTML",
            )
            return
        if action == "start":
            result = self._start_action()
            if result.startswith("⏳"):
                try:
                    self._edit_panel(
                        call,
                        f"{result}\n\n{self._status_text()}",
                    )
                finally:
                    self._schedule_status_refresh(
                        call.message.chat.id,
                        call.message.message_id,
                        operation="start",
                    )
            else:
                self._edit_panel(
                    call,
                    f"{result}\n\n{self._status_text()}",
                )
            return
        if action == "pause":
            result = self._pause_action()
            self._edit_panel(
                call,
                f"{result}\n\n{self._status_text()}",
            )
            return
        if action in {"stop", "shutdown", "restart"}:
            with self._operation_lock:
                active_operation = self._active_operation
            if active_operation is not None:
                self._edit_panel(
                    call,
                    "⏳ Уже выполняется операция управления. Дождись её завершения.\n\n"
                    + self._status_text(),
                )
                return
            confirmation_action = "stop" if action == "shutdown" else action
            self._ask_confirmation(confirmation_action, actor_id, call=call)
            return

        if action in {"cancel", "confirm"} and len(parts) == 3:
            token = parts[2]
            now = time.monotonic()
            with self._confirmation_lock:
                pending = self._pending_confirmations.get(token)
                expired = pending is not None and now > pending[2]
                valid = (
                    pending is not None
                    and pending[1] == actor_id
                    and not expired
                )
                if valid:
                    self._pending_confirmations.pop(token, None)

            if not valid:
                if expired:
                    self._expire_confirmation(token)
                    self.bot.answer_callback_query(
                        call.id,
                        "⌛ Время подтверждения истекло.",
                        show_alert=True,
                    )
                elif pending is None:
                    self.bot.answer_callback_query(
                        call.id,
                        "Это подтверждение уже недействительно.",
                        show_alert=True,
                    )
                else:
                    self._edit_panel(
                        call,
                        "⌛ Подтверждение уже использовано или создано другим администратором.\n\n"
                        + self._status_text(),
                    )
                return

            if action == "cancel":
                self._edit_panel(call, "❌ Действие отменено.\n\n" + self._status_text())
                return

            operation = pending[0]
            if operation in {"stop", "shutdown", "restart"}:
                lifecycle_operation = "stop" if operation in {"stop", "shutdown"} else "restart"
                if not self._start_lifecycle_operation(
                    call.message.chat.id,
                    call.message.message_id,
                    lifecycle_operation,
                ):
                    self._edit_panel(
                        call,
                        "⏳ Другая операция управления уже выполняется. Дождись её завершения.\n\n"
                        + self._status_text(),
                    )
                return

            result = self._pause_action()
            self._edit_panel(
                call,
                f"{result}\n\n{self._status_text()}",
            )
            return

        self.bot.answer_callback_query(
            call.id,
            "Неизвестное действие панели.",
            show_alert=True,
        )

    def _diagnostics_text(self) -> str:
        """System-only checks for the controller and Neurovia process lifecycle."""
        state = self.supervisor.status()
        state = state if isinstance(state, dict) else {}

        python_path = self.settings.python_executable
        python_exists = python_path.is_file()
        venv_root = python_path.parent.parent
        is_venv = (
            python_path.parent.name.lower() in {"scripts", "bin"}
            and (venv_root / "pyvenv.cfg").is_file()
        )
        main_script = BASE_DIR / "main.py"
        python_version = "не удалось определить"
        if python_exists:
            try:
                version_result = subprocess.run(
                    [str(python_path), "--version"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                    shell=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                detected_version = (version_result.stdout or version_result.stderr or "").strip()
                if version_result.returncode == 0 and detected_version:
                    python_version = detected_version
                else:
                    python_version = "ошибка проверки интерпретатора"
            except (OSError, subprocess.SubprocessError):
                python_version = "не удалось запустить интерпретатор"

        if python_exists and is_venv:
            environment_status = f"🟢 найдено ({html.escape(python_version)})"
        elif python_exists:
            environment_status = f"🟡 Python найден ({html.escape(python_version)}), но venv не распознано"
        else:
            environment_status = "🔴 не найдено"

        environment_lines = [
            f"Control Manager: {'🟢 OK' if os.getpid() > 0 else '🔴 ошибка'}",
            f"Виртуальное окружение (venv): {environment_status}",
            f"Каталог проекта: {'🟢 OK' if BASE_DIR.is_dir() else '🔴 недоступен'}",
            f"main.py: {'🟢 OK' if main_script.is_file() else '🔴 не найден'}",
        ]

        if not state.get("running"):
            process_state = (
                "🔴 неожиданно завершён"
                if state.get("expected_running")
                else "⚪ остановлен"
            )
        elif state.get("connected"):
            process_state = "🟢 запущен, IPC подключён"
        elif state.get("starting"):
            process_state = "🟡 запускается, IPC handshake ожидается"
        else:
            process_state = "🔴 запущен, но IPC не подключён"

        lifecycle_lines = [
            f"Neurovia: {process_state}",
            f"Управление: {'🟢 Process Manager' if state.get('managed') else '🟡 внешний процесс' if state.get('running') else '⚪ не активно'}",
            f"Lifecycle IPC: {'🟢 подключён' if state.get('connected') else '⚪ не подключён'}",
            f"PID приложения: <code>{state.get('pid') if state.get('pid') is not None else '—'}</code>",
            f"PID загрузчика: <code>{state.get('launcher_pid') if state.get('launcher_pid') is not None else '—'}</code>",
            f"RAM процесса: <code>{state['memory_mb']:.1f} МБ</code>" if isinstance(state.get("memory_mb"), (int, float)) and not isinstance(state.get("memory_mb"), bool) and state["memory_mb"] >= 0 else "RAM процесса: <code>н/д</code>",
            f"Режим технических работ: {'🟢 включён' if state.get('maintenance') else '⚪ выключен'}",
        ]
        exit_code = state.get("exit_code")
        if exit_code not in (None, 0):
            lifecycle_lines.append(
                f"Код последнего завершения: <code>{exit_code}</code>"
            )

        return render_diagnostic_report(
            "🛠 CONTROL MANAGER · СИСТЕМНАЯ ДИАГНОСТИКА",
            [
                ("ОКРУЖЕНИЕ", environment_lines),
                ("ПРОЦЕСС И IPC", lifecycle_lines),
            ],
            footer="Отчёт содержит только окружение и состояние межпроцессного управления.",
        )

    def _send_command_message(self, message, text, *, reply_markup=None, contains_html=False):
        body = text if contains_html else html.escape(str(text))
        if self.command_cleaner is None:
            return self.bot.reply_to(
                message,
                body,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )

        actor = format_actor_html(getattr(message, "from_user", None))
        body = f"{body}\n\n👤 <b>Инициатор:</b> {actor}"
        return self.bot.send_message(
            message.chat.id,
            body,
            reply_markup=reply_markup,
            parse_mode="HTML",
        )

    def handle_command(self, message) -> None:
        """Authorize and dispatch the supported controller bot commands."""
        if not self._is_authorized(message):
            return
        if self._wipe_in_progress:
            self.bot.reply_to(message, "⏳ Выполняется экстренная очистка. Команды временно недоступны.")
            return

        text = (getattr(message, "text", "") or "").strip()
        token = text.split(maxsplit=1)[0] if text else ""
        command = token.split("@", 1)[0].lstrip("/").lower()
        cleanup_allowed = False

        if command in {"start", "pause", "stop", "shutdown", "restart"}:
            with self._operation_lock:
                active_operation = self._active_operation
            if active_operation is not None:
                self._send_command_message(
                    message,
                    "⏳ Уже выполняется операция управления. Дождись её завершения.",
                    reply_markup=self._status_markup(),
                )
                return

        try:
            if command == "start":
                action_text = self._start_action()
                sent = self._send_command_message(
                    message,
                    action_text,
                    reply_markup=self._status_markup(),
                )
                cleanup_allowed = not action_text.startswith("❌")
                if action_text.startswith("⏳"):
                    self._schedule_status_refresh(
                        message.chat.id,
                        getattr(sent, "message_id", None),
                        operation="start",
                    )
            elif command == "pause":
                action_text = self._pause_action()
                self._send_command_message(
                    message,
                    action_text,
                    reply_markup=self._status_markup(),
                )
                cleanup_allowed = not action_text.startswith("❌")
            elif command in {"stop", "shutdown", "restart"}:
                confirmation_command = "stop" if command == "shutdown" else command
                if not self.supervisor.status().get("running"):
                    self._send_command_message(
                        message,
                        "ℹ️ Neurovia уже остановлена.",
                        reply_markup=self._status_markup(),
                    )
                    cleanup_allowed = True
                else:
                    cleanup_allowed = bool(
                        self._ask_confirmation(
                            confirmation_command,
                            getattr(message.from_user, "id", None),
                            message=message,
                        )
                    )
            elif command == "status":
                self._send_command_message(
                    message,
                    self._status_text(),
                    reply_markup=self._status_refresh_markup(),
                    contains_html=True,
                )
                cleanup_allowed = True
            elif command == "diagnostics":
                self._send_command_message(
                    message,
                    self._diagnostics_text(),
                    reply_markup=self._diagnostics_markup(),
                    contains_html=True,
                )
                cleanup_allowed = True
        except Exception:
            if command == "start":
                with self._operation_lock:
                    if self._active_operation == "start":
                        self._active_operation = None
            logger.exception("Controller command failed | command=%s", command)
            try:
                self._send_command_message(
                    message,
                    "Не удалось выполнить команду управления. Подробности записаны в локальный журнал.",
                )
            except Exception:
                logger.exception("Could not send controller command failure notice | command=%s", command)
            return

        if cleanup_allowed:
            logger.info(
                "Controller command completed | command=%s | chat_id=%s | actor_id=%s",
                command,
                getattr(getattr(message, "chat", None), "id", None),
                getattr(getattr(message, "from_user", None), "id", None),
            )
            if self.command_cleaner is not None:
                self.command_cleaner.cleanup_after_success(message)


class _TelegramRetryLogState:
    """Track failures within one Telegram outage without flooding the log."""

    def __init__(self) -> None:
        self.failures = 0
        self.logged_errors = set()


def _safe_telegram_error_message(error: Exception) -> str:
    """Return a stable, secret-free error description suitable for persistent logs."""
    description = str(error)
    # Telegram Bot API URLs embed the bot token in the path.
    description = re.sub(
        r"(?i)(/bot)[^/\s?#]+",
        r"\1[REDACTED]",
        description,
    )
    description = re.sub(
        r"(?i)\bbot\d{6,}:[A-Za-z0-9_-]{20,}\b",
        "bot[REDACTED]",
        description,
    )
    # urllib3 includes connection object addresses in exception strings. They
    # change on every attempt and must not make identical outages look unique.
    return re.sub(r"0x[0-9a-fA-F]+", "0x<address>", description)


def _log_telegram_retry_failure(
    state: _TelegramRetryLogState,
    message: str,
    retry_delay: float,
    error: Exception,
) -> None:
    """Log each distinct sanitized error once and emit a reminder every 12 retries."""
    state.failures += 1
    safe_error = _safe_telegram_error_message(error)
    signature = (type(error), safe_error)
    if signature not in state.logged_errors:
        state.logged_errors.add(signature)
        # Do not attach exc_info: third-party tracebacks may contain the bot
        # token in Telegram API request URLs.
        logger.error(
            "%s; %s: %s; retrying in %.1f seconds.",
            message,
            type(error).__name__,
            safe_error,
            retry_delay,
        )
    elif state.failures % 12 == 0:
        logger.warning(
            "%s Telegram is still unavailable after %s failed attempts; "
            "retries continue in %.1f seconds.",
            message,
            state.failures,
            retry_delay,
        )


def _log_telegram_retry_recovery(
    state: _TelegramRetryLogState, service: str
) -> None:
    if state.failures:
        logger.info(
            "Control Manager %s connection recovered after %s failed attempt(s).",
            service,
            state.failures,
        )
        state.failures = 0
        state.logged_errors.clear()


def _initialize_control_bot(bot, retry_delay: float = 5.0):
    """Retry the initial Telegram getMe call instead of aborting the controller."""
    retry_log_state = _TelegramRetryLogState()
    while True:
        try:
            identity = initialize_bot_identity(bot)
            _log_telegram_retry_recovery(retry_log_state, "startup")
            return identity
        except KeyboardInterrupt:
            logger.info("Control Manager startup interrupted.")
            raise
        except Exception as exc:
            _log_telegram_retry_failure(
                retry_log_state,
                "Control Manager could not reach Telegram during startup",
                retry_delay,
                exc,
            )
            time.sleep(max(0.0, retry_delay))


def _run_control_polling(
    bot, retry_delay: float = 5.0, shutdown_event: threading.Event | None = None
) -> None:
    """Keep the independent controller alive and monitor its own Telegram connection."""
    retry_log_state = _TelegramRetryLogState()
    connection_monitor = _TelegramPollingConnectionMonitor(bot)
    connection_monitor.install()
    connection_monitor.mark_polling_started()
    try:
        while shutdown_event is None or not shutdown_event.is_set():
            try:
                bot.infinity_polling(
                    skip_pending=True,
                    timeout=10,
                    long_polling_timeout=5,
                )
            except KeyboardInterrupt:
                logger.info("Control Manager shutdown requested.")
                return
            except Exception as exc:
                _log_telegram_retry_failure(
                    retry_log_state,
                    "Control Manager Telegram polling failed",
                    retry_delay,
                    exc,
                )
            else:
                if shutdown_event is not None and shutdown_event.is_set():
                    return
                _log_telegram_retry_recovery(retry_log_state, "polling")
                logger.warning(
                    "Control Manager Telegram polling returned unexpectedly; "
                    "retrying in %.1f seconds.",
                    retry_delay,
                )
            if shutdown_event is not None and shutdown_event.is_set():
                return
            time.sleep(max(0.0, retry_delay))
    finally:
        connection_monitor.close()


def _control_manager_singleton(method):
    """Allow only one Control Manager process for this project directory."""
    def wrapper(*args, **kwargs):
        lock = SingleInstanceLock(BASE_DIR / "logs" / ".control-manager.lock")
        with lock as acquired:
            if not acquired:
                logger.warning("Could not acquire the Control Manager singleton lock; another instance may be running.")
                return
            return method(*args, **kwargs)
    return wrapper


@_control_manager_singleton
def main() -> None:
    """Run the independent controller; it remains available while Neurovia is stopped."""
    (BASE_DIR / "logs").mkdir(parents=True, exist_ok=True)
    log_handler = RotatingFileHandler(
        BASE_DIR / "logs" / "control_manager.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    log_handler.setFormatter(
        TimezoneFormatter("[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s")
    )
    logging.basicConfig(level=logging.INFO, handlers=[log_handler])

    supervisor = None
    try:
        settings = load_settings()
        bot = TeleBot(settings.token)
        install_message_safety(bot)
        supervisor = ProcessSupervisor(
            python_executable=settings.python_executable,
            project_dir=BASE_DIR,
        )
        controller = ControlManager(bot, settings, supervisor)

        bot_identity = _initialize_control_bot(bot)
        controller.configure_commands()
        identity_label = f"@{bot_identity.username}" if bot_identity.username else f"ID {bot_identity.bot_id}"
        logger.info("Neurovia Control Manager connected as %s.", identity_label)
        _run_control_polling(bot, shutdown_event=controller.shutdown_event)
    except Exception:
        logger.exception("Neurovia Control Manager failed.")
        raise
    finally:
        if supervisor is not None:
            supervisor.close()


if __name__ == "__main__":
    main()
