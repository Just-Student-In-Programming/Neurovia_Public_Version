"""Проверяет членство в обязательном канале и кэширует результат с ограниченным TTL.

Модуль содержит бизнес-логику; взаимодействие с Telegram выполняют обработчики.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from threading import Lock
from time import monotonic
from typing import Callable

import config

logger = logging.getLogger("neurovia.subscription")

_CACHE_TTL_SECONDS = 300
_MAX_CACHE_ENTRIES = 10_000


class SubscriptionService:
    """Проверяет членство в настроенном канале и кэширует определённый результат."""

    def __init__(
        self,
        member_checker: Callable,
        *,
        channel_id=None,
        channel_url=None,
        ttl_seconds: float = _CACHE_TTL_SECONDS,
    ) -> None:
        self.member_checker = member_checker
        self.channel_id = channel_id if channel_id is not None else config.REQUIRED_CHANNEL_ID
        self.channel_url = channel_url if channel_url is not None else config.REQUIRED_CHANNEL_URL
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self.ttl_seconds = float(ttl_seconds)
        self._lock = Lock()
        self._cache: OrderedDict[int, tuple[float, bool]] = OrderedDict()

    @property
    def enabled(self) -> bool:
        """Показывает, включена ли проверка обязательной подписки."""
        return bool(self.channel_id)

    def invalidate(self, user_id: int) -> None:
        """Удаляет кэшированный статус подписки пользователя."""
        with self._lock:
            self._cache.pop(user_id, None)

    @staticmethod
    def _is_member(member) -> bool:
        status = getattr(member, "status", None)
        if status in {"creator", "administrator", "member"}:
            return True
        return status == "restricted" and getattr(member, "is_member", False) is True

    def check(self, user_id: int, *, force: bool = False) -> str:
        """Возвращает subscribed, not_subscribed или unavailable.

        Кэширует только определённые ответы; сбой Telegram API не кэшируется.
        """
        if not self.enabled:
            return "subscribed"
        now = monotonic()
        if not force:
            with self._lock:
                cached = self._cache.get(user_id)
                if cached is not None:
                    expires_at, is_member = cached
                    if now < expires_at:
                        self._cache.move_to_end(user_id)
                        return "subscribed" if is_member else "not_subscribed"
                    self._cache.pop(user_id, None)
        try:
            # pyTelegramBotAPI 4.37.1 does not accept timeout in get_chat_member().
            # HTTP timeouts are configured centrally through telebot.apihelper.
            member = self.member_checker(self.channel_id, user_id)
            is_member = self._is_member(member)
        except Exception as exc:
            logger.exception(
                "subscription.check_unavailable | channel_id=%s user_id=%s error_type=%s",
                self.channel_id,
                user_id,
                type(exc).__name__,
            )
            return "unavailable"
        with self._lock:
            self._cache[user_id] = (now + self.ttl_seconds, is_member)
            self._cache.move_to_end(user_id)
            while len(self._cache) > _MAX_CACHE_ENTRIES:
                self._cache.popitem(last=False)
        return "subscribed" if is_member else "not_subscribed"


__all__ = ["SubscriptionService"]
