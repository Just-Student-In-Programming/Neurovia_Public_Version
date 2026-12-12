"""Управляет запуском, Telegram polling и штатным завершением приложения."""

import logging
import threading
import time

import config
from telebot import TeleBot
from groq import Groq

from core.bot import configure_bot_commands
from core.lifecycle_client import LifecycleClient
from core.maintenance import set_maintenance_mode
from core.telegram_identity import initialize_bot_identity
from core.telegram_connection import (
    _TelegramPollingConnectionMonitor as _TelegramPollingConnectionMonitor,
    _TelegramPollingNetworkError as _TelegramPollingNetworkError,
)


logger = logging.getLogger(__name__)
console_logger = logging.getLogger("neurovia.console")

# Telegram может сохранять ранее заданный фильтр allowed_updates.
# Запрашиваем все типы обновлений, которые обрабатывают зарегистрированные хендлеры.
POLLING_ALLOWED_UPDATES = ["message", "callback_query", "my_chat_member"]
# Учитываем 180-секундный лимит yt-dlp и время на постобработку и отправку файла.
MUSIC_WORKER_SHUTDOWN_TIMEOUT_SECONDS = 210.0
PENDING_UPDATE_MAX_AGE_SECONDS = 12 * 60 * 60
PENDING_UPDATE_MAX_PAGES = 100
PENDING_UPDATE_PAGE_SIZE = 100
PENDING_UPDATE_NOTIFICATION = (
    "🟢 Neurovia снова в сети!\n\n"
    "Сообщение, отправленное во время перерыва, не обрабатывалось. "
    "Если твой вопрос ещё актуален — отправь его ещё раз.\n"
)


class Application:
    """Главный объект Telegram-приложения Neurovia."""

    def __init__(
        self,
        bot: TeleBot,
        groq_client: Groq,
        music_service,
        cancel_music_search=None,
        lifecycle_credentials=None,
        terminal_console=None,
        ai_service=None,
        sqlite_maintenance=None,
        is_user_blocked=None,
    ):
        self.bot = bot
        self.groq_client = groq_client
        self.music_service = music_service
        self.ai_service = ai_service
        self.sqlite_maintenance = sqlite_maintenance
        self.is_user_blocked = is_user_blocked
        self.cancel_music_search = cancel_music_search
        self.terminal_console = terminal_console

        self._shutdown_event = threading.Event()
        self._shutdown_reason = None
        self._maintenance_state = set_maintenance_mode(False)
        self._lifecycle_credentials = lifecycle_credentials
        self._lifecycle_client = LifecycleClient(
            shutdown_callback=lambda: self.request_shutdown("Control Manager"),
            maintenance_callback=self.set_maintenance,
        )

    def set_maintenance(self, enabled: bool) -> None:
        """Приостанавливает пользовательские обработчики, не отключая бота и контроллер."""
        self._maintenance_state = set_maintenance_mode(enabled)
        if enabled and self.cancel_music_search is not None:
            try:
                self.cancel_music_search(None, wait_timeout=5.0)
            except Exception:
                logger.exception(
                    "Не удалось отменить активные музыкальные операции при включении техработ."
                )
        console_logger.warning(
            "Режим технических работ %s.",
            "включён" if enabled else "выключен",
        )

    def request_shutdown(self, reason: str = "application request") -> None:
        """Запрашивает штатное завершение по команде контроллера или локальному сигналу."""
        if not self._shutdown_event.is_set():
            self._shutdown_reason = reason
            logger.warning(
                "Graceful application shutdown requested | source=%s",
                reason,
            )
        self._shutdown_event.set()
        try:
            self.bot.stop_polling()
        except Exception:
            logger.exception("Не удалось отправить Telegram polling сигнал остановки.")

    @staticmethod
    def _shutdown_component(title: str, callback):
        """Выполняет этап остановки, не прерывая последующие действия очистки."""
        console_logger.info("Остановка: %s — начато.", title)
        try:
            result = callback()
        except Exception:
            logger.exception("Не удалось завершить компонент: %s.", title)
            console_logger.error("Остановка: %s — завершилась с ошибкой.", title)
            return False
        else:
            if result is False:
                console_logger.error("Остановка: %s — не подтверждена.", title)
            else:
                console_logger.info("Остановка: %s — успешно.", title)
            return result

    def _startup_cancelled(self) -> bool:
        """Проверяет, была ли запрошена остановка приложения во время запуска."""
        if not self._shutdown_event.is_set():
            return False
        logger.info("Startup cancelled because application shutdown was requested.")
        return True

    @staticmethod
    def _is_command_for_another_bot(message, bot_username: str | None) -> bool:
        """Определяет команды, адресованные другому Telegram-боту."""
        text = getattr(message, "text", None) or ""
        command = text.split(maxsplit=1)[0] if text else ""
        if not command.startswith("/") or "@" not in command:
            return False
        target_username = command.split("@", 1)[1].strip().lower()
        if not target_username:
            return False
        return not bot_username or target_username != bot_username.lower()

    def _flush_pending_updates(self, bot_username: str | None) -> None:
        """Подтверждает накопленные updates и уведомляет подходящие чаты один раз."""
        cutoff_ts = time.time() - PENDING_UPDATE_MAX_AGE_SECONDS
        next_offset = None
        scanned_updates = 0
        skipped_updates = 0
        chat_recipients = {}

        queue_drained = False
        read_failed = False
        flush_started_at = time.perf_counter()
        page_durations_ms = []

        for page_number in range(1, PENDING_UPDATE_MAX_PAGES + 1):
            page_started_at = time.perf_counter()
            try:
                try:
                    updates = self.bot.get_updates(
                        offset=next_offset,
                        limit=PENDING_UPDATE_PAGE_SIZE,
                        timeout=10,
                        long_polling_timeout=1,
                    )
                finally:
                    page_duration_ms = round(
                        (time.perf_counter() - page_started_at) * 1000
                    )
                    page_durations_ms.append(page_duration_ms)
                    if page_duration_ms >= 1000:
                        logger.warning(
                            "startup.pending_updates_page_slow | page=%s duration_ms=%s",
                            page_number,
                            page_duration_ms,
                        )
            except Exception:
                logger.exception("startup.pending_updates_read_failed")
                read_failed = True
                break

            if not updates:
                queue_drained = True
                break

            scanned_updates += len(updates)
            for update in updates:
                message = getattr(update, "message", None)
                if message is None:
                    skipped_updates += 1
                    continue

                chat_id = getattr(getattr(message, "chat", None), "id", None)
                sender = getattr(message, "from_user", None)
                message_date = getattr(message, "date", None)
                if (
                    chat_id is None
                    or chat_id in config.SILENT_CHAT_IDS
                    or sender is None
                    or getattr(sender, "is_bot", False)
                    or not isinstance(message_date, (int, float))
                    or isinstance(message_date, bool)
                    or message_date < cutoff_ts
                    or self._is_command_for_another_bot(message, bot_username)
                ):
                    skipped_updates += 1
                    continue

                if chat_id in chat_recipients:
                    skipped_updates += 1
                    continue

                if self.is_user_blocked is not None:
                    try:
                        if self.is_user_blocked(sender.id):
                            skipped_updates += 1
                            continue
                    except Exception:
                        logger.exception(
                            "startup.pending_update_moderation_check_failed | user=%s",
                            getattr(sender, "id", None),
                        )
                        skipped_updates += 1
                        continue

                chat_recipients[chat_id] = None

            if isinstance(getattr(updates[-1], "update_id", None), int):
                next_offset = updates[-1].update_id + 1

        if not queue_drained and not read_failed:
            # A final empty read confirms that page 100 was the end of the queue.
            # If it is non-empty, the safety cap was genuinely exceeded.
            try:
                overflow_started_at = time.perf_counter()
                overflow_updates = self.bot.get_updates(
                    offset=next_offset,
                    limit=PENDING_UPDATE_PAGE_SIZE,
                    timeout=10,
                    long_polling_timeout=1,
                )
                overflow_duration_ms = round(
                    (time.perf_counter() - overflow_started_at) * 1000
                )
                page_durations_ms.append(overflow_duration_ms)
                if overflow_duration_ms >= 1000:
                    logger.warning(
                        "startup.pending_updates_probe_slow | duration_ms=%s",
                        overflow_duration_ms,
                    )
            except Exception:
                logger.exception("startup.pending_updates_final_probe_failed")
                read_failed = True
            else:
                if not overflow_updates:
                    queue_drained = True

        if not queue_drained:
            # Either the safety limit was reached or Telegram failed mid-read.
            # Do not let any unprocessed backlog reach the normal message handlers.
            try:
                self.bot.delete_webhook(drop_pending_updates=True)
            except Exception:
                logger.exception(
                    "startup.pending_updates_drop_failed | pages=%s read_failed=%s",
                    PENDING_UPDATE_MAX_PAGES,
                    read_failed,
                )
                raise RuntimeError(
                    "Pending Telegram updates could not be drained or safely discarded."
                )
            logger.warning(
                "startup.pending_updates_dropped | pages=%s scanned_updates=%s read_failed=%s",
                PENDING_UPDATE_MAX_PAGES,
                scanned_updates,
                read_failed,
            )

        notified_chats = 0
        for chat_id in chat_recipients:
            try:
                self.bot.send_message(chat_id, PENDING_UPDATE_NOTIFICATION)
            except Exception as error:
                if getattr(error, "error_code", None) == 403 or getattr(
                    getattr(error, "result", None), "status_code", None
                ) == 403:
                    logger.info(
                        "startup.pending_update_notification_forbidden | chat=%s",
                        chat_id,
                    )
                else:
                    logger.exception(
                        "startup.pending_update_notification_failed | chat=%s",
                        chat_id,
                    )
                continue
            notified_chats += 1
            time.sleep(0.05)

        logger.info(
            "startup.pending_updates_flushed | scanned_updates=%s "
            "skipped_updates=%s notified_chats=%s queue_drained=%s "
            "duration_ms=%s max_page_duration_ms=%s",
            scanned_updates,
            skipped_updates,
            notified_chats,
            queue_drained,
            round((time.perf_counter() - flush_started_at) * 1000),
            max(page_durations_ms, default=0),
        )

    def start(self) -> None:
        """Запускает Telegram polling и повторяет попытки после временных ошибок API."""
        logger.info("Запуск Telegram polling...")
        startup_announced = False
        commands_registered = False
        lifecycle_credentials = self._lifecycle_credentials
        self._lifecycle_credentials = None
        polling_monitor = None
        pending_updates_flushed = False

        try:
            self._lifecycle_client.start(credentials=lifecycle_credentials)
            if self._startup_cancelled():
                return

            polling_monitor = _TelegramPollingConnectionMonitor(self.bot)
            polling_monitor.install()

            while not self._shutdown_event.is_set():
                try:
                    if not startup_announced:
                        bot_identity = initialize_bot_identity(self.bot)
                        if self._startup_cancelled():
                            break
                        if not commands_registered:
                            configure_bot_commands(self.bot)
                            commands_registered = True
                        if self._startup_cancelled():
                            break

                        if not pending_updates_flushed:
                            self._flush_pending_updates(bot_identity.username)
                            pending_updates_flushed = True
                        if self._startup_cancelled():
                            break

                        bot_username = (
                            f"@{bot_identity.username}"
                            if bot_identity.username
                            else f"ID {bot_identity.bot_id}"
                        )
                        console_logger.info(
                            "Telegram API доступен. Бот: %s.",
                            bot_username,
                        )
                        startup_announced = True

                    if self._startup_cancelled():
                        break
                    if polling_monitor is not None:
                        polling_monitor.mark_polling_started()
                    console_logger.info("Long polling запускается.")
                    self.bot.infinity_polling(
                        skip_pending=False,
                        timeout=10,
                        long_polling_timeout=5,
                        allowed_updates=list(POLLING_ALLOWED_UPDATES),
                    )

                except KeyboardInterrupt:
                    console_logger.info(
                        "Получен Ctrl+C. Выполняется штатное завершение Neurovia."
                    )
                    self.request_shutdown("KeyboardInterrupt")
                    break

                except Exception as error:
                    if self._shutdown_event.is_set():
                        break
                    logger.error("Ошибка Telegram polling: %s", error)
                    self._shutdown_event.wait(5)

                else:
                    if self._shutdown_event.is_set():
                        break
                    logger.warning(
                        "Polling неожиданно завершился. Повторный запуск через 5 секунд."
                    )
                    self._shutdown_event.wait(5)

        finally:
            if polling_monitor is not None:
                polling_monitor.close()
            self._shutdown_component("Lifecycle IPC", self._lifecycle_client.stop)
            if self.terminal_console is not None:
                self._shutdown_component("Локальная консоль", self.terminal_console.stop)

            if self._shutdown_reason:
                logger.warning(
                    "Application shutdown path entered | source=%s",
                    self._shutdown_reason,
                )

            console_logger.info("Начато штатное завершение Neurovia.")

            stop_bot = getattr(self.bot, "stop_bot", None)
            if callable(stop_bot):
                telegram_shutdown_result = self._shutdown_component(
                    "Telegram bot and worker pool",
                    stop_bot,
                )
            else:
                telegram_shutdown_result = self._shutdown_component(
                    "Telegram polling",
                    self.bot.stop_polling,
                )
            telegram_workers_stopped = telegram_shutdown_result is not False

            music_workers_stopped = True
            if self.cancel_music_search is not None:
                shutdown_result = self._shutdown_component(
                    "Музыкальные задачи и Top-10 workers",
                    lambda: self.cancel_music_search(
                        shutdown=True,
                        wait_timeout=MUSIC_WORKER_SHUTDOWN_TIMEOUT_SECONDS,
                    ),
                )
                music_workers_stopped = shutdown_result is not False

            if not telegram_workers_stopped or not music_workers_stopped:
                logger.critical(
                    "Telegram or background music workers did not stop cleanly; "
                    "dependent services and clients will remain open to avoid use-after-close."
                )
                console_logger.error(
                    "Остановка зависимостей отложена: фоновые музыкальные задачи ещё работают."
                )
            dependencies_stopped = telegram_workers_stopped and music_workers_stopped

            if dependencies_stopped and self.ai_service is not None:
                ai_shutdown_result = self._shutdown_component(
                    "AIService history compaction",
                    self.ai_service.shutdown,
                )
                dependencies_stopped = ai_shutdown_result is not False

            if dependencies_stopped:
                music_shutdown_result = self._shutdown_component(
                    "MusicService",
                    self.music_service.shutdown,
                )
                dependencies_stopped = music_shutdown_result is not False

            if dependencies_stopped:
                close_client = getattr(self.groq_client, "close", None)
                if callable(close_client):
                    groq_shutdown_result = self._shutdown_component(
                        "Клиент Groq",
                        close_client,
                    )
                    dependencies_stopped = groq_shutdown_result is not False
                else:
                    console_logger.info(
                        "Закрытие клиента Groq пропущено: метод close() отсутствует."
                    )

            if dependencies_stopped and self.sqlite_maintenance is not None:
                maintenance_result = self._shutdown_component(
                    "SQLite maintenance",
                    self.sqlite_maintenance,
                )
                if maintenance_result is False:
                    logger.error(
                        "SQLite maintenance завершилось не полностью; "
                        "данные сохранены, обслуживание WAL будет повторено при следующем запуске."
                    )

            if dependencies_stopped:
                console_logger.info("Neurovia остановлена.")
            else:
                logger.critical(
                    "Graceful shutdown не подтверждён; зависимые сервисы и SQLite maintenance "
                    "оставлены незавершёнными во избежание use-after-close."
                )
                console_logger.warning(
                    "Завершение Neurovia не подтверждено: один или несколько workers/services ещё работают."
                )
