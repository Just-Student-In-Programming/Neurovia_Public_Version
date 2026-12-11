"""Настраивает часовой пояс, общий для Neurovia и независимого контроллера."""
from __future__ import annotations
import os
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parents[1]
load_dotenv(BASE_DIR / ".env")

BOT_TIMEZONE_NAME = os.getenv("BOT_TIMEZONE", "Europe/Moscow").strip() or "Europe/Moscow"
try:
    BOT_TZ = ZoneInfo(BOT_TIMEZONE_NAME)
except ZoneInfoNotFoundError as exc:
    raise ValueError(
        f"Неизвестный часовой пояс BOT_TIMEZONE={BOT_TIMEZONE_NAME!r}. "
        "Укажи IANA-имя, например Europe/Moscow или Europe/Berlin, "
        "и установи зависимости из requirements.txt."
    ) from exc
BOT_TIMEZONE_LABEL = os.getenv("BOT_TIMEZONE_LABEL", "").strip()
