"""Отслеживает состояние сетевого соединения Telegram long polling."""

import logging

import requests


logger = logging.getLogger("neurovia.telegram_connection")


class _TelegramPollingNetworkError(Exception):
    """Обозначает сетевую ошибку, уже зарегистрированную монитором соединения."""

    def __init__(self, original_error: Exception):
        self.original_error = original_error
        super().__init__(
            f"[neurovia-network-retry] "
            f"{type(original_error).__name__}: {original_error}"
        )


class _TelegramPollingNetworkLogFilter(logging.Filter):
    """Подавляет только повторные логи TeleBot о сетевых сбоях монитора."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "TeleBot":
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True
        return not message.startswith(
            "Infinity polling exception: [neurovia-network-retry]"
        )


def _find_network_error(error: Exception) -> Exception | None:
    """Находит транспортную ошибку, вложенную в ApiException библиотеки pyTelegramBotAPI."""
    pending = [error]
    visited = set()

    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))

        if isinstance(current, (requests.exceptions.RequestException, OSError, TimeoutError)):
            return current

        for attribute in ("__cause__", "__context__", "original_error", "error", "result"):
            nested = getattr(current, attribute, None)
            if isinstance(nested, BaseException):
                pending.append(nested)

    return None


class _TelegramPollingConnectionMonitor:
    """Отслеживает getUpdates этого бота, не создавая дополнительный poller."""

    _REMINDER_INTERVAL = 12
    _MAX_REMEMBERED_ERRORS = 32

    def __init__(self, bot):
        self.bot = bot
        self._original_get_updates = None
        self._telebot_logger = logging.getLogger("TeleBot")
        self._log_filter = _TelegramPollingNetworkLogFilter()
        self._connection_lost = False
        self._failure_count = 0
        self._seen_errors: dict[tuple[str, str], None] = {}
        self._polling_started = False
        self._polling_connected = False

    def install(self) -> bool:
        """Оборачивает get_updates конкретного экземпляра бота."""
        if self._original_get_updates is not None:
            return True

        original_get_updates = getattr(self.bot, "get_updates", None)
        if not callable(original_get_updates):
            return False

        self._original_get_updates = original_get_updates

        def monitored_get_updates(*args, **kwargs):
            try:
                updates = original_get_updates(*args, **kwargs)
            except Exception as error:
                network_error = _find_network_error(error)
                if network_error is None:
                    raise
                self._record_failure(network_error)
                # Преобразуем ApiException библиотеки pyTelegramBotAPI в обычное исключение,
                # чтобы её ветка повторных попыток не скрыла сбой до регистрации
                # потери соединения монитором.
                raise _TelegramPollingNetworkError(network_error) from error
            self._record_success()
            return updates

        self.bot.get_updates = monitored_get_updates
        self._telebot_logger.addFilter(self._log_filter)
        return True

    def mark_polling_started(self) -> None:
        """Разрешает readiness-событие только после начала штатного long polling."""
        self._polling_started = True

    def close(self) -> None:
        """Восстанавливает метод бота и удаляет временный фильтр логов."""
        if self._original_get_updates is None:
            return
        self.bot.get_updates = self._original_get_updates
        self._original_get_updates = None
        self._telebot_logger.removeFilter(self._log_filter)

    def _record_failure(self, error: Exception) -> None:
        was_lost = self._connection_lost
        self._connection_lost = True
        self._failure_count += 1

        error_key = (type(error).__name__, str(error))
        if error_key not in self._seen_errors:
            self._seen_errors[error_key] = None
            if len(self._seen_errors) > self._MAX_REMEMBERED_ERRORS:
                self._seen_errors.pop(next(iter(self._seen_errors)))

            if was_lost:
                logger.warning(
                    "Telegram polling retry failed with a different network error: %s",
                    error,
                )
            else:
                logger.error(
                    "Telegram connection lost. Polling will retry. Error: %s",
                    error,
                )

        if self._failure_count % self._REMINDER_INTERVAL == 0:
            logger.warning(
                "Telegram connection is still unavailable. Retry attempts: %s",
                self._failure_count,
            )

    def _record_success(self) -> None:
        if not self._polling_started:
            return

        if not self._polling_connected:
            logger.info("telegram.polling.connected | get_updates_succeeded=true")
            self._polling_connected = True

        if not self._connection_lost:
            return

        logger.info("Telegram connection restored. Polling resumed.")
        self._connection_lost = False
        self._failure_count = 0
        self._seen_errors.clear()
