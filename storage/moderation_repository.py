"""Интерфейс доступа к сохранённым данным пользовательской модерации."""

from datetime import datetime
from pathlib import Path
from typing import Any

from config import DATABASE_PATH
from storage.sqlite_moderation_store import SQLiteModerationStore


class ModerationRepository:
    """Expose moderation operations without leaking SQLite details to handlers."""

    def __init__(self, database_path: str | Path | None = None) -> None:
        self.store = SQLiteModerationStore(database_path or DATABASE_PATH)

    def register_user_if_new(
        self,
        user_id: int,
        *,
        username: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> bool:
        """Create a moderation profile once and report whether it is new."""
        return self.store.register_user_if_new(
            user_id,
            username=username,
            first_name=first_name,
            last_name=last_name,
        )

    def check_access(
        self,
        user_id: int,
        *,
        username: str | None = None,
        count_muted_attempt: bool = True,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> dict[str, Any]:
        """Проверяет доступ пользователя с учётом текущих ограничений."""
        return self.store.check_access(
            user_id,
            username=username,
            count_muted_attempt=count_muted_attempt,
            first_name=first_name,
            last_name=last_name,
        )

    def record_incoming_attempt(self, user_id: int, **kwargs) -> dict[str, Any]:
        """Регистрирует входящую попытку пользователя и возвращает её результат."""
        return self.store.record_incoming_attempt(user_id, **kwargs)

    def record_rejection(
        self,
        user_id: int,
        *,
        category: str,
        reason: str,
        username: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Фиксирует отклонённое действие с категорией и причиной."""
        return self.store.record_rejection(
            user_id,
            category=category,
            reason=reason,
            username=username,
            now=now,
        )


    def record_activity(
        self,
        user_id: int,
        *,
        action: str,
        limit: int,
        username: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
        warning_at: int | None = None,
        enforce_mute: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Регистрирует активность и при необходимости применяет ограничения."""
        return self.store.record_activity(
            user_id,
            action=action,
            limit=limit,
            username=username,
            first_name=first_name,
            last_name=last_name,
            warning_at=warning_at,
            enforce_mute=enforce_mute,
            now=now,
        )

    def reclassify_activity(
        self,
        user_id: int,
        *,
        source_action: str,
        action: str,
        timestamp: str,
        limit: int,
        warning_at: int | None = None,
        enforce_mute: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Атомарно переносит активность пользователя между категориями."""
        return self.store.reclassify_activity(
            user_id,
            source_action=source_action,
            action=action,
            timestamp=timestamp,
            limit=limit,
            warning_at=warning_at,
            enforce_mute=enforce_mute,
            now=now,
        )

    def list_recent_users(self, *, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
        """Возвращает страницу недавно активных пользователей."""
        return self.store.list_recent_users(limit=limit, offset=offset)

    def count_recent_users(self) -> int:
        """Возвращает количество недавно активных пользователей."""
        return self.store.count_recent_users()

    def list_monthly_users(
        self, limit: int = 10, offset: int = 0, days: int = 30,
        *, exclude_user_ids: set[int] | None = None,
        only_user_ids: set[int] | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает страницу пользователей с опциональной фильтрацией ID."""
        return self.store.list_monthly_users(
            limit=limit, offset=offset, days=days,
            exclude_user_ids=exclude_user_ids,
            only_user_ids=only_user_ids,
        )

    def count_monthly_users(
        self, days: int = 30, *, exclude_user_ids: set[int] | None = None,
        only_user_ids: set[int] | None = None,
    ) -> int:
        """Возвращает число пользователей с опциональной фильтрацией ID."""
        return self.store.count_monthly_users(
            days=days, exclude_user_ids=exclude_user_ids,
            only_user_ids=only_user_ids,
        )

    def find_user_id_by_username(self, username: str) -> int | None:
        """Ищет пользователя по Telegram username."""
        return self.store.find_user_id_by_username(username)

    def record_user_event(self, user_id: int, *, event_key: str | None = None) -> bool:
        """Фиксирует обращение пользователя для месячной статистики."""
        return self.store.record_user_event(user_id, event_key=event_key)

    def is_user_blocked(self, user_id: int) -> bool:
        """Проверяет постоянную блокировку пользователя без изменения его профиля."""
        return self.store.is_user_blocked(user_id)

    def count_blocked_users(self) -> int:
        """Возвращает количество заблокированных пользователей."""
        return self.store.count_blocked_users()

    def unmute_user(self, user_id: int, *, admin_id: int | None = None) -> bool:
        """Снимает мут с пользователя и возвращает результат операции."""
        return self.store.unmute_user(user_id, admin_id=admin_id)

    def set_blocked(self, user_id: int, blocked: bool, *, admin_id: int | None = None) -> None:
        """Устанавливает или снимает блокировку пользователя."""
        self.store.set_blocked(user_id, blocked, admin_id=admin_id)

    def reset_escalation_counter(self, user_id: int, *, admin_id: int | None = None) -> None:
        """Сбрасывает счётчик нарушений пользователя."""
        self.store.reset_escalation_counter(user_id, admin_id=admin_id)

    def list_blocked_users(self, *, limit: int = 10, offset: int = 0) -> list[dict[str, Any]]:
        """Возвращает страницу заблокированных пользователей."""
        return self.store.list_blocked_users(limit=limit, offset=offset)

    def get_user_summary(self, user_id: int) -> dict[str, Any]:
        """Возвращает сводку модерации по пользователю."""
        return self.store.get_user_summary(user_id)
