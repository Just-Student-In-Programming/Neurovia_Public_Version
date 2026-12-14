"""Репозиторий статистики пользователей поверх SQLite-хранилища."""

import logging

from datetime import datetime
from pathlib import Path
from typing import Literal

from config import DATABASE_PATH
from core.time_utils import now_local
from core.timezone_config import BOT_TZ
from storage.sqlite_user_store import SQLiteUserStore, UserStats


logger = logging.getLogger(__name__)

RegistrationStatus = Literal["new", "recent", "returning"]


class UserRepository:
    """Управляет статистикой пользователей через SQLite."""

    def __init__(self, database_path: str | Path | None = None) -> None:
        self.store = SQLiteUserStore(database_path or DATABASE_PATH)

    def get_all(self) -> dict[str, UserStats]:
        """Возвращает статистику всех зарегистрированных пользователей."""
        return self.store.get_all()

    def get(self, user_id: int | str) -> UserStats | None:
        """Возвращает статистику пользователя или None, если он не зарегистрирован."""
        return self.store.get(user_id)

    def register_start(
        self,
        user_id: int | str,
        now: datetime | None = None,
        *,
        source: str | None = None,
    ) -> tuple[RegistrationStatus, UserStats]:
        """Атомарно обновляет статистику при команде /start."""
        user_key = str(user_id)
        now = now_local() if now is None else now
        if now.tzinfo is not None:
            now = now.astimezone(BOT_TZ).replace(tzinfo=None)
        timestamp = now.strftime("%Y-%m-%d %H:%M:%S")

        def update_user(
            user: UserStats | None,
        ) -> tuple[UserStats, tuple[RegistrationStatus, UserStats]]:
            if user is None:
                new_user: UserStats = {
                    "first_seen": timestamp,
                    "last_seen": timestamp,
                    "start_count": 1,
                }
                return new_user, ("new", new_user.copy())

            try:
                last_seen = datetime.strptime(
                    user.get("last_seen", "2000-01-01 00:00:00"),
                    "%Y-%m-%d %H:%M:%S",
                )
            except (TypeError, ValueError):
                logger.warning(
                    "Некорректная дата last_seen пользователя %s. "
                    "Исправляем статистику.",
                    user_key,
                )
                last_seen = datetime.min

            try:
                start_count = max(1, int(user.get("start_count", 1)))
            except (TypeError, ValueError, OverflowError):
                logger.warning(
                    "Некорректный start_count пользователя %s. Сбрасываем счётчик.",
                    user_key,
                )
                start_count = 1

            first_seen = user.get("first_seen")
            if not isinstance(first_seen, str) or not first_seen.strip():
                first_seen = timestamp

            user["first_seen"] = first_seen
            user["start_count"] = start_count

            if (now - last_seen).total_seconds() < 300:
                status: RegistrationStatus = "recent"
            else:
                user["last_seen"] = timestamp
                user["start_count"] = start_count + 1
                status = "returning"

            return user, (status, user.copy())

        if source is None:
            result = self.store.update(user_key, update_user)
        else:
            result = self.store.update(user_key, update_user, source=source)

        logger.info("Обновлена статистика пользователя %s", user_key)
        return result

    def delete(self, user_id: int | str) -> bool:
        """Удаляет статистику пользователя и возвращает признак удаления."""
        deleted = self.store.delete(user_id)
        if deleted:
            logger.info("Удалена статистика пользователя %s", user_id)
        return deleted
