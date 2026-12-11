"""Удаляет успешно обработанные команды Telegram, если у бота есть необходимые права."""

import html
import logging
import threading
import time

from telebot.apihelper import ApiTelegramException

logger = logging.getLogger("neurovia.command_cleanup")


def format_actor_html(user) -> str:
    """Возвращает безопасное HTML-представление пользователя, вызвавшего команду."""
    if user is None:
        return "<code>unknown</code>"

    username = getattr(user, "username", None)
    if isinstance(username, str) and username:
        return f"@{html.escape(username, quote=True)}"

    user_id = getattr(user, "id", None)
    raw_name = (getattr(user, "first_name", None) or "").strip()
    if not raw_name and isinstance(user_id, int) and not isinstance(user_id, bool):
        raw_name = f"User {user_id}"
    if not raw_name:
        raw_name = "Admin"

    safe_name = html.escape(raw_name[:64], quote=True)
    if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0:
        return f'<a href="tg://user?id={user_id}">{safe_name}</a>'
    return safe_name


class CommandMessageCleaner:
    """Удаляет обработанную команду только после успешной отправки ответа."""

    def __init__(self, bot, admin_chat_id: int, rights_cache_ttl: float = 60.0):
        if rights_cache_ttl <= 0:
            raise ValueError("rights_cache_ttl must be positive")
        self.bot = bot
        self.admin_chat_id = admin_chat_id
        self._cache_ttl = float(rights_cache_ttl)
        self._failure_cache_ttl = min(self._cache_ttl, 5.0)
        self._lock = threading.RLock()
        self._rights_check_lock = threading.Lock()
        self._bot_id = None
        # chat_id -> (can_delete, expires_at)
        self._rights_cache: dict[int, tuple[bool, float]] = {}

    def _get_bot_id(self) -> int:
        with self._lock:
            if self._bot_id is None:
                self._bot_id = self.bot.get_me().id
            return self._bot_id

    def can_delete_in_chat(self, chat_id: int, chat_type: str) -> bool:
        """Проверяет и кэширует право бота удалять команды в административном чате."""
        if chat_id != self.admin_chat_id or chat_type not in {"group", "supergroup"}:
            return False

        # Сериализуем промахи кэша: параллельные обработчики выполнят один запрос
        # проверки прав вместо отдельного запроса из каждого потока.
        with self._rights_check_lock:
            now = time.monotonic()
            with self._lock:
                cached = self._rights_cache.get(chat_id)
                if cached is not None:
                    can_delete, expires_at = cached
                    if expires_at > now:
                        return can_delete
                    self._rights_cache.pop(chat_id, None)

            try:
                member = self.bot.get_chat_member(chat_id, self._get_bot_id())
                status = getattr(member, "status", None)
                can_delete = (
                    status == "creator"
                    or (
                        status == "administrator"
                        and bool(getattr(member, "can_delete_messages", False))
                    )
                )
            except ApiTelegramException as exc:
                logger.debug(
                    "Could not verify controller bot delete rights | chat_id=%s: %s",
                    chat_id,
                    exc,
                )
                with self._lock:
                    self._rights_cache[chat_id] = (False, now + self._failure_cache_ttl)
                return False
            except Exception:
                logger.exception(
                    "Unexpected error while checking controller bot delete rights | chat_id=%s",
                    chat_id,
                )
                with self._lock:
                    self._rights_cache[chat_id] = (False, now + self._failure_cache_ttl)
                return False

            with self._lock:
                self._rights_cache[chat_id] = (can_delete, now + self._cache_ttl)
            return can_delete

    def cleanup_after_success(self, message) -> bool:
        """Удаляет команду после успешного ответа; возвращает результат удаления."""
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
        chat_type = getattr(chat, "type", None)
        message_id = getattr(message, "message_id", None)
        if not isinstance(chat_id, int) or not isinstance(message_id, int):
            return False
        if not self.can_delete_in_chat(chat_id, chat_type):
            return False

        try:
            self.bot.delete_message(chat_id=chat_id, message_id=message_id)
            logger.debug(
                "Deleted processed controller command | chat_id=%s | message_id=%s | actor_id=%s",
                chat_id,
                message_id,
                getattr(getattr(message, "from_user", None), "id", None),
            )
            return True
        except ApiTelegramException as exc:
            logger.debug(
                "Telegram rejected controller command deletion | chat_id=%s | message_id=%s: %s",
                chat_id,
                message_id,
                exc,
            )
            with self._lock:
                self._rights_cache.pop(chat_id, None)
            return False
        except Exception:
            logger.exception(
                "Unexpected error deleting controller command | chat_id=%s | message_id=%s",
                chat_id,
                message_id,
            )
            return False
