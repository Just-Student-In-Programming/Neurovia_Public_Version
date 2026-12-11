"""Общие функции Neurovia для работы с датой и временем с учётом часового пояса."""
from __future__ import annotations
from datetime import datetime, timezone
from typing import Union
import logging
from core.timezone_config import BOT_TZ, BOT_TIMEZONE_LABEL, BOT_TIMEZONE_NAME
from core.privacy import sanitize_sensitive_text

DateTimeInput = Union[datetime, str, int, float, None]


class TimezoneFormatter(logging.Formatter):
    """Форматтер логов, который всегда выводит время в часовом поясе бота."""

    def formatTime(self, record: logging.LogRecord, datefmt=None) -> str:
        """Форматирует временную метку записи в часовом поясе бота."""
        return format_log_timestamp(record.created)

    def format(self, record: logging.LogRecord) -> str:
        """Формирует запись лога и маскирует чувствительные данные."""
        return sanitize_sensitive_text(super().format(record))



def now_local() -> datetime:
    """Возвращает текущую дату и время с часовым поясом бота."""
    return datetime.now(tz=BOT_TZ)


def to_local_datetime(value: DateTimeInput = None) -> datetime:
    """Преобразует datetime, ISO-строку или Unix-время в зону бота; naive-значения трактует как UTC."""
    if value is None:
        return now_local()
    if isinstance(value, bool):
        raise TypeError("Boolean values are not valid timestamps")
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=BOT_TZ)
    if isinstance(value, str):
        normalized = value.strip()
        if not normalized:
            raise ValueError("Timestamp must not be empty")
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise TypeError("Unsupported timestamp type")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(BOT_TZ)


def _timezone_label(target: datetime) -> str:
    if BOT_TIMEZONE_LABEL:
        return BOT_TIMEZONE_LABEL
    if BOT_TIMEZONE_NAME == "Europe/Moscow":
        return "МСК"
    return target.tzname() or BOT_TIMEZONE_NAME


def format_tg_datetime(value: DateTimeInput = None) -> str:
    """Форматирует дату и время для отображения в Telegram."""
    target = to_local_datetime(value)
    return f"{target:%d.%m.%Y %H:%M:%S} {_timezone_label(target)}"


def format_clock(value: DateTimeInput = None) -> str:
    """Форматирует локальное время без даты."""
    target = to_local_datetime(value)
    return f"{target:%H:%M} {_timezone_label(target)}"


def format_log_short(value: DateTimeInput = None) -> str:
    """Форматирует краткую временную метку для логов."""
    return to_local_datetime(value).strftime("%H:%M %d.%m")


def format_log_timestamp(unix_timestamp: float) -> str:
    """Форматирует время записи лога с миллисекундами и смещением UTC."""
    target = datetime.fromtimestamp(unix_timestamp, tz=BOT_TZ)
    offset = target.strftime("%z")
    offset = f"{offset[:3]}:{offset[3:]}" if len(offset) == 5 else offset
    return f"{target:%Y-%m-%d %H:%M:%S}.{target.microsecond // 1000:03d} {offset}"
