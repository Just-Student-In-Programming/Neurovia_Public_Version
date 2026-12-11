"""Runtime identity of the Telegram bot authenticated by this process.

The main Neurovia bot and Control Manager run as separate processes and each
initializes this module from its own authenticated TeleBot instance.
"""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class BotIdentity:
    """Публичная идентичность бота, полученная от Telegram через getMe."""

    bot_id: int
    username: str | None
    first_name: str | None


BOT_INFO: Any | None = None
BOT_ID: int | None = None
BOT_USERNAME: str | None = None


def initialize_bot_identity(bot) -> BotIdentity:
    """Получает и сохраняет идентичность переданного Telegram-бота."""
    global BOT_INFO, BOT_ID, BOT_USERNAME

    info = bot.get_me()
    bot_id = getattr(info, "id", None)
    if not isinstance(bot_id, int):
        raise RuntimeError("Telegram API не вернул числовой ID текущего бота.")

    identity = BotIdentity(
        bot_id=bot_id,
        username=getattr(info, "username", None),
        first_name=getattr(info, "first_name", None),
    )
    BOT_INFO = info
    BOT_ID = identity.bot_id
    BOT_USERNAME = identity.username
    return identity


def get_bot_identity() -> BotIdentity | None:
    """Возвращает идентичность, ранее инициализированную в этом процессе."""
    if BOT_ID is None:
        return None
    return BotIdentity(
        bot_id=BOT_ID,
        username=BOT_USERNAME,
        first_name=getattr(BOT_INFO, "first_name", None),
    )
