"""Управляет запуском, Telegram polling и штатным завершением приложения."""

import logging
import threading

from telebot import TeleBot
from groq import Groq

from core.bot import configure_bot_commands
from core.lifecycle_client import LifecycleClient
from core.maintenance import set_maintenance_mode
from core.telegram_identity import initialize_bot_identity
from core.telegram_connection import (
    _TelegramPollingConnectionMonitor,
    _TelegramPollingNetworkError,
)


logger = logging.getLogger(__name__)
console_logger = logging.getLogger("neurovia.console")

# Telegram может сохранять ранее заданный фильтр allowed_updates.
# Запрашиваем все типы обновлений, которые обрабатывают зарегистрированные хендлеры.
POLLING_ALLOWED_UPDATES = ["message", "callback_query", "my_chat_member"]
# Учитываем 180-секундный лимит yt-dlp и время на постобработку и отправку файла.
MUSIC_WORKER_SHUTDOWN_TIMEOUT_SECONDS = 210.0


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
    ):
        self.bot = bot
        self.groq_client = groq_client
        self.music_service = music_service
        self.ai_service = ai_service
        self.sqlite_maintenance = sqlite_maintenance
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

    def start(self) -> None:
        """Запускает Telegram polling и повторяет попытки после временных ошибок API."""
        logger.info("Запуск Telegram polling...")
        startup_announced = False
        commands_registered = False
        lifecycle_credentials = self._lifecycle_credentials
        self._lifecycle_credentials = None
        polling_monitor = None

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

                        bot_username = (
                            f"@{bot_identity.username}"
                            if bot_identity.username
                            else f"ID {bot_identity.bot_id}"
                        )
                        console_logger.info(
                            "Подключение к Telegram успешно. Бот: %s.",
                            bot_username,
                        )
                        startup_announced = True

                    if self._startup_cancelled():
                        break
                    console_logger.info("Long polling запущен. Ожидание сообщений.")
                    self.bot.infinity_polling(
                        skip_pending=True,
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
