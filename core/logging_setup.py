"""Настраивает консольное и файловое логирование с контекстом запросов и маскировкой данных."""

import logging
import os
import re
import sys
import time

import config
from core.request_context import RequestContextFilter
from core.privacy import sanitize_sensitive_text
from core.time_utils import format_log_timestamp, now_local


LOG_RETENTION_DAYS = 30
MAX_LOG_FILE_BYTES = 5 * 1024 * 1024
MAX_LOG_RECORD_BYTES = 64 * 1024
LOG_BACKUP_COUNT = 2
LOG_LEVEL = logging.INFO


class ConsoleOutputFilter(logging.Filter):
    """Показывает в консоли важные события приложения, предупреждения и ошибки."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Оставляет в консоли предупреждения, ошибки и события локальной консоли."""
        is_console_event = record.name.startswith("neurovia.console")
        return record.levelno >= logging.WARNING or is_console_event


class ContextualFormatter(logging.Formatter):
    """Добавляет к записи только доступные идентификаторы текущего запроса."""

    context_fields = (
        ("trace_id", "trace"),
        ("chat_id", "chat"),
        ("user_id", "user"),
        ("session_id", "session"),
    )

    def formatTime(self, record: logging.LogRecord, datefmt=None) -> str:
        """Форматирует время записи в настроенном часовом поясе приложения."""
        return format_log_timestamp(record.created)

    @staticmethod
    def _message_contains_context(message: str, attribute: str, value: str) -> bool:
        """Не дублирует идентификатор, если он уже указан в тексте события."""
        labels = {
            "chat_id": r"(?:chat(?:_id)?|Чат)",
            "user_id": r"(?:user(?:_id)?|пользователь)",
            "session_id": r"(?:session(?:_id)?|сессия|поиск)",
            "trace_id": r"trace(?:_id)?",
        }
        label = labels.get(attribute)
        if not label:
            return False
        return re.search(
            rf"(?<![\w]){label}\s*[=:]\s*{re.escape(str(value))}(?![\w])",
            message,
            flags=re.IGNORECASE,
        ) is not None

    @staticmethod
    def _normalize_message_fields(message: str) -> str:
        """Приводит устаревшие обозначения идентификаторов к единому формату."""
        import re

        message = re.sub(
            r"\[\s*message_id\s*:\s*([A-Za-z0-9_-]+)\s*\]",
            r"msg=\1",
            message,
            flags=re.IGNORECASE,
        )
        message = re.sub(
            r"\bmessage_id\s*[:=]\s*([A-Za-z0-9_-]+)",
            r"msg=\1",
            message,
            flags=re.IGNORECASE,
        )
        message = re.sub(
            r"\bchat_id\s*[:=]\s*(-?\d+)",
            r"chat=\1",
            message,
            flags=re.IGNORECASE,
        )
        message = re.sub(
            r"\bЧат\s*:\s*(-?\d+)",
            r"chat=\1",
            message,
            flags=re.IGNORECASE,
        )
        return message

    def format(self, record: logging.LogRecord) -> str:
        """Формирует запись с нормализованными полями и контекстом запроса."""
        message = self._normalize_message_fields(record.getMessage())
        context = []
        chat_id = getattr(record, "chat_id", "-")
        user_id = getattr(record, "user_id", "-")
        for attribute, label in self.context_fields:
            value = getattr(record, attribute, "-")
            if value in (None, "", "-"):
                continue
            if attribute == "user_id" and chat_id not in (None, "", "-") and user_id == chat_id:
                continue
            if self._message_contains_context(message, attribute, str(value)):
                continue
            context.append(f"{label}={value}")

        record.message = message
        if self.usesTime():
            record.asctime = self.formatTime(record, self.datefmt)
        prefix = self.formatMessage(record)
        if message and prefix.endswith(message):
            prefix = prefix[:-len(message)].rstrip()

        fields = [prefix] if prefix else []
        fields.extend(context)
        if message:
            fields.append(message)
        rendered = " | ".join(fields)
        if record.exc_info:
            rendered += "\\n" + self.formatException(record.exc_info)
        if record.stack_info:
            rendered += "\\n" + self.formatStack(record.stack_info)
        rendered = sanitize_sensitive_text(rendered)
        return (
            rendered.replace(chr(13) + chr(10), "\\n")
            .replace(chr(10), "\\n")
            .replace(chr(13), "\\r")
        )


class ConsoleFormatter(ContextualFormatter):
    """Сохраняет компактный вывод и добавляет ANSI-цвета только для терминала."""

    context_fields = (
        ("trace_id", "trace"),
        ("chat_id", "chat"),
    )

    RESET = "\x1b[0m"
    DIM = "\x1b[2m"
    BOLD = "\x1b[1m"
    COLORS = {
        "cyan": "\x1b[36m",
        "green": "\x1b[32m",
        "yellow": "\x1b[33m",
        "red": "\x1b[31m",
        "white_on_red": "\x1b[37;41m",
    }

    def __init__(self, fmt: str, datefmt: str | None = None, *, use_colors: bool = False):
        super().__init__(fmt=fmt, datefmt=datefmt)
        self.use_colors = use_colors

    @classmethod
    def _paint(cls, value: str, *styles: str) -> str:
        return "".join(styles) + value + cls.RESET

    def _colorize(self, rendered: str, record: logging.LogRecord) -> str:
        if not self.use_colors:
            return rendered

        parts = rendered.split(" | ")
        if len(parts) < 3:
            return rendered

        # Временная метка, уровень и имя логгера занимают фиксированные позиции.
        parts[0] = self._paint(parts[0], self.DIM)

        level_styles = {
            logging.DEBUG: (self.DIM, self.COLORS["cyan"]),
            logging.INFO: (self.BOLD, self.COLORS["green"]),
            logging.WARNING: (self.BOLD, self.COLORS["yellow"]),
            logging.ERROR: (self.BOLD, self.COLORS["red"]),
            logging.CRITICAL: (self.BOLD, self.COLORS["white_on_red"]),
        }
        styles = level_styles.get(record.levelno)
        if styles:
            parts[1] = self._paint(parts[1], *styles)

        parts[2] = self._paint(parts[2], self.COLORS["cyan"])

        # Подсвечиваем только метаданные запроса, оставляя текст события нейтральным.
        for index in range(3, len(parts)):
            if re.match(r"^(?:trace|chat)=", parts[index]):
                parts[index] = self._paint(parts[index], self.DIM, self.COLORS["cyan"])

        return " | ".join(parts)

    def format(self, record: logging.LogRecord) -> str:
        """Формирует цветную запись для терминала, не меняя исходный уровень лога."""
        original_levelname = record.levelname
        try:
            if record.levelno == logging.INFO:
                if record.name == "neurovia.console.startup":
                    record.levelname = "STARTUP"
                elif record.name == "neurovia.console.shutdown":
                    record.levelname = "SHUTDOWN"
            rendered = super().format(record)
            return self._colorize(rendered, record)
        finally:
            record.levelname = original_levelname


class UserEventFormatter(ContextualFormatter):
    """Форматирует краткие события IN/OUT в едином порядке полей."""

    context_fields = (("trace_id", "trace"),)

    def format(self, record: logging.LogRecord) -> str:
        """Формирует краткую запись пользовательского события с контекстом запроса."""
        message = record.getMessage()
        event = "EVENT"
        if message.startswith("IN |"):
            event, message = "IN", message[4:].lstrip()
        elif message.startswith("OUT |"):
            event, message = "OUT", message[5:].lstrip()
        elif message.startswith("ERROR |"):
            event, message = "ERROR", message[7:].lstrip()

        timestamp = self.formatTime(record)
        trace_id = getattr(record, "trace_id", "-")
        parts = [timestamp, event]
        if trace_id not in (None, "", "-"):
            parts.append(f"trace={trace_id}")
        if message:
            parts.append(message)

        rendered = sanitize_sensitive_text(" | ".join(parts))
        return (
            rendered.replace(chr(13) + chr(10), "\\n")
            .replace(chr(10), "\\n")
            .replace(chr(13), "\\r")
        )


def _remove_expired_logs() -> None:
    """Удаляет файлы логов разработчика и пользователя старше срока хранения."""
    cutoff = time.time() - LOG_RETENTION_DAYS * 24 * 60 * 60
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)

    for pattern in ("user-*.log", "developer-*.log"):
        for path in config.LOG_DIR.glob(pattern):
            if not path.is_file():
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                logging.getLogger(__name__).warning(
                    "Не удалось удалить просроченный лог: %s",
                    path,
                )


class DateBasedFileHandler(logging.Handler):
    """Записывает ежедневные логи с ограничением размера и числом резервных копий."""

    def __init__(self, prefix: str) -> None:
        super().__init__()
        self.prefix = prefix
        self._current_date: str | None = None
        self._current_path = None
        self._stream = None

    def _backup_path(self, index: int):
        return config.LOG_DIR / f"{self.prefix}-{self._current_date}.{index}.log"

    def _open_current_file(self, mode: str = "a") -> None:
        filename = f"{self.prefix}-{self._current_date}.log"
        self._current_path = config.LOG_DIR / filename
        self._stream = self._current_path.open(mode, encoding="utf-8")

    def _rotate(self) -> None:
        if self._stream is not None:
            self._stream.close()
            self._stream = None

        if LOG_BACKUP_COUNT > 0:
            oldest_backup = self._backup_path(LOG_BACKUP_COUNT)
            if oldest_backup.exists():
                oldest_backup.unlink()

            for index in range(LOG_BACKUP_COUNT - 1, 0, -1):
                source = self._backup_path(index)
                destination = self._backup_path(index + 1)
                if source.exists():
                    os.replace(source, destination)

        if self._current_path is not None and self._current_path.exists():
            if LOG_BACKUP_COUNT > 0:
                os.replace(self._current_path, self._backup_path(1))
            else:
                self._current_path.unlink()

        self._open_current_file("a")

    @staticmethod
    def _bounded_message(message: str) -> str:
        limit = min(MAX_LOG_RECORD_BYTES, MAX_LOG_FILE_BYTES)
        encoded = message.encode("utf-8")
        if len(encoded) <= limit:
            return message

        suffix = " [record truncated]"
        suffix_bytes = suffix.encode("utf-8")
        prefix = encoded[:max(0, limit - len(suffix_bytes))]
        return prefix.decode("utf-8", errors="ignore") + suffix

    def emit(self, record: logging.LogRecord) -> None:
        """Записывает отформатированную запись и выполняет ротацию при превышении лимита."""
        try:
            config.LOG_DIR.mkdir(parents=True, exist_ok=True)
            current_date = now_local().date().isoformat()
            if current_date != self._current_date:
                if self._stream is not None:
                    self._stream.close()
                self._current_date = current_date
                self._open_current_file()

            message = self._bounded_message(self.format(record))
            line = message + chr(10)
            line_size = len(line.encode("utf-8"))
            if (
                self._current_path is not None
                and self._current_path.exists()
                and self._current_path.stat().st_size + line_size > MAX_LOG_FILE_BYTES
            ):
                self._rotate()

            self._stream.write(line)
            self._stream.flush()
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        """Закрывает текущий файловый поток обработчика логов."""
        try:
            if self._stream is not None:
                self._stream.close()
                self._stream = None
        finally:
            super().close()


def _make_file_handler(prefix: str, formatter: logging.Formatter) -> logging.Handler:
    handler = DateBasedFileHandler(prefix)
    handler.setFormatter(formatter)
    handler.addFilter(RequestContextFilter())
    return handler


def _structured_formatter() -> logging.Formatter:
    """Подготавливает подробный лог разработчика со стабильными полями и контекстом запроса."""
    return ContextualFormatter(
        fmt="%(asctime)s | %(levelname)-5s | %(name)s",
        datefmt=None,
    )


def setup_logging() -> None:
    """Настраивает компактный вывод в консоль и отдельные ежедневные логи."""
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    _remove_expired_logs()

    root_logger = logging.getLogger()
    root_logger.setLevel(LOG_LEVEL)

    # Повторная настройка не должна дублировать обработчики вывода.
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)
        handler.close()

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.addFilter(ConsoleOutputFilter())
    console_handler.addFilter(RequestContextFilter())
    console_handler.setFormatter(
        ConsoleFormatter(
            fmt="%(asctime)s | %(levelname)-5s | %(name)s",
            datefmt=None,
            use_colors=sys.stdout.isatty(),
        )
    )

    developer_handler = _make_file_handler(
        "developer",
        _structured_formatter(),
    )
    developer_handler.setLevel(logging.DEBUG)
    root_logger.addHandler(console_handler)
    root_logger.addHandler(developer_handler)

    user_logger = logging.getLogger("neurovia.user")
    user_logger.setLevel(logging.INFO)
    logging.getLogger("ai.flow").setLevel(logging.DEBUG)
    logging.getLogger("telegram.out").setLevel(logging.DEBUG)
    user_logger.propagate = False
    for handler in user_logger.handlers[:]:
        user_logger.removeHandler(handler)
        handler.close()

    user_handler = _make_file_handler(
        "user",
        UserEventFormatter(
            fmt="%(asctime)s",
            datefmt=None
        ),
    )
    user_handler.setLevel(logging.INFO)
    user_logger.addHandler(user_handler)

    # Не выводим избыточные низкоуровневые сообщения сетевого транспорта.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("lyricsgenius").setLevel(logging.WARNING)
