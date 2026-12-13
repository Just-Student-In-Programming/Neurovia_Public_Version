"""Проверяет членство в обязательном канале и кэширует результат с ограниченным TTL.

Модуль содержит бизнес-логику; взаимодействие с Telegram выполняют обработчики.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from time import monotonic
from typing import Callable

import config

logger = logging.getLogger("neurovia.subscription")

_CACHE_TTL_SECONDS = 300
_MAX_CACHE_ENTRIES = 10_000
_MAX_CONCURRENT_CHECKS = 4
_UNAVAILABLE_RETRY_SECONDS = 5.0
_MAX_RETRY_ENTRIES = 10_000


class SubscriptionService:
    """Проверяет членство в настроенном канале и кэширует определённый результат."""

    def __init__(
        self,
        member_checker: Callable,
        *,
        channel_id=None,
        channel_url=None,
        ttl_seconds: float = _CACHE_TTL_SECONDS,
        max_concurrent_checks: int = _MAX_CONCURRENT_CHECKS,
    ) -> None:
        self.member_checker = member_checker
        self.channel_id = channel_id if channel_id is not None else config.REQUIRED_CHANNEL_ID
        self.channel_url = channel_url if channel_url is not None else config.REQUIRED_CHANNEL_URL
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if (
            not isinstance(max_concurrent_checks, int)
            or isinstance(max_concurrent_checks, bool)
            or max_concurrent_checks < 1
        ):
            raise ValueError("max_concurrent_checks must be a positive integer")
        self.ttl_seconds = float(ttl_seconds)
        self._lock = threading.Lock()
        self._cache: OrderedDict[int, tuple[float, bool]] = OrderedDict()
        self._inflight: dict[int, tuple[threading.Event, list[str]]] = {}
        self._retry_after: OrderedDict[int, float] = OrderedDict()
        self._check_slots = threading.BoundedSemaphore(max_concurrent_checks)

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
        """Возвращает subscribed, not_subscribed, checking или unavailable.

        Одновременные проверки одного пользователя объединяются. Число запросов
        к Telegram API ограничено; перегрузка не открывает доступ и не блокирует
        поток TeleBot ожиданием свободного слота.
        """
        if not self.enabled:
            return "subscribed"

        with self._lock:
            flight = self._inflight.get(user_id)
            is_owner = flight is None
            if is_owner:
                now = monotonic()
                if not force:
                    cached = self._cache.get(user_id)
                    if cached is not None:
                        expires_at, is_member = cached
                        if now < expires_at:
                            self._cache.move_to_end(user_id)
                            return "subscribed" if is_member else "not_subscribed"
                        self._cache.pop(user_id, None)

                    retry_at = self._retry_after.get(user_id)
                    if retry_at is not None:
                        if now < retry_at:
                            return "checking"
                        self._retry_after.pop(user_id, None)

                flight = (threading.Event(), [])
                self._inflight[user_id] = flight

        event, result_box = flight
        if not is_owner:
            if event.wait(timeout=0.1) and result_box:
                return result_box[0]
            return "checking"

        result = "unavailable"
        acquired = self._check_slots.acquire(blocking=False)
        if not acquired:
            logger.debug(
                "subscription.check_capacity_reached | channel_id=%s user_id=%s",
                self.channel_id,
                user_id,
            )
            with self._lock:
                self._retry_after[user_id] = monotonic() + _UNAVAILABLE_RETRY_SECONDS
                self._retry_after.move_to_end(user_id)
                while len(self._retry_after) > _MAX_RETRY_ENTRIES:
                    self._retry_after.popitem(last=False)
        else:
            try:
                member = self.member_checker(self.channel_id, user_id)
                is_member = self._is_member(member)
                result = "subscribed" if is_member else "not_subscribed"
                with self._lock:
                    self._cache[user_id] = (
                        monotonic() + self.ttl_seconds,
                        is_member,
                    )
                    self._cache.move_to_end(user_id)
                    self._retry_after.pop(user_id, None)
                    while len(self._cache) > _MAX_CACHE_ENTRIES:
                        self._cache.popitem(last=False)
            except Exception as exc:
                with self._lock:
                    self._retry_after[user_id] = (
                        monotonic() + _UNAVAILABLE_RETRY_SECONDS
                    )
                    self._retry_after.move_to_end(user_id)
                    while len(self._retry_after) > _MAX_RETRY_ENTRIES:
                        self._retry_after.popitem(last=False)
                logger.exception(
                    "subscription.check_unavailable | channel_id=%s user_id=%s error_type=%s",
                    self.channel_id,
                    user_id,
                    type(exc).__name__,
                )
            finally:
                self._check_slots.release()

        with self._lock:
            result_box.append(result)
            if self._inflight.get(user_id) is flight:
                self._inflight.pop(user_id, None)
            event.set()
        return result


__all__ = ["SubscriptionService"]
