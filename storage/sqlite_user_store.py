"""SQLite-хранилище статистики запусков и активности пользователей."""

import sqlite3

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, TypedDict, TypeVar

from storage.sqlite_connection import connect_database


class UserStats(TypedDict):
    """Структура статистики запусков пользователя."""

    first_seen: str
    last_seen: str
    start_count: int


_ResultT = TypeVar("_ResultT")


class SQLiteUserStore:
    """Низкоуровневое SQLite-хранилище статистики пользователей."""

    def __init__(
        self,
        database_path: str | Path,
        *,
        timeout: float = 5.0,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout должен быть положительным числом.")

        self.database_path = Path(database_path)
        self.timeout = float(timeout)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = connect_database(
            self.database_path,
            timeout=self.timeout,
            isolation_level="DEFERRED",
            row_factory=sqlite3.Row,
        )
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    start_count INTEGER NOT NULL CHECK (start_count >= 1),
                    first_source TEXT,
                    last_source TEXT
                )
                """
            )
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(users)").fetchall()
            }
            if "first_source" not in columns:
                connection.execute("ALTER TABLE users ADD COLUMN first_source TEXT")
            if "last_source" not in columns:
                connection.execute("ALTER TABLE users ADD COLUMN last_source TEXT")

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> UserStats:
        return {
            "first_seen": row["first_seen"],
            "last_seen": row["last_seen"],
            "start_count": row["start_count"],
        }

    @staticmethod
    def _validate_user(user: Any) -> None:
        if not isinstance(user, dict):
            raise TypeError("Запись пользователя должна быть словарём.")

        if (
            not isinstance(user.get("first_seen"), str)
            or not isinstance(user.get("last_seen"), str)
        ):
            raise ValueError("Даты пользователя должны быть строками.")

        start_count = user.get("start_count")
        if (
            not isinstance(start_count, int)
            or isinstance(start_count, bool)
            or start_count < 1
        ):
            raise ValueError("start_count должен быть положительным целым числом.")

    def get_all(self) -> dict[str, UserStats]:
        """Возвращает статистику всех пользователей, индексированную по ID."""
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT user_id, first_seen, last_seen, start_count
                FROM users
                ORDER BY user_id
                """
            ).fetchall()
        return {
            row["user_id"]: self._row_to_user(row)
            for row in rows
        }

    def get(self, user_id: int | str) -> UserStats | None:
        """Возвращает статистику пользователя или None, если запись отсутствует."""
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT first_seen, last_seen, start_count
                FROM users
                WHERE user_id = ?
                """,
                (str(user_id),),
            ).fetchone()
        return self._row_to_user(row) if row is not None else None

    def update(
        self,
        user_id: int | str,
        mutator: Callable[[UserStats | None], tuple[UserStats, _ResultT]],
        *,
        source: str | None = None,
    ) -> _ResultT:
        """Атомарно изменяет одну запись пользователя в транзакции."""
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT first_seen, last_seen, start_count
                FROM users
                WHERE user_id = ?
                """,
                (str(user_id),),
            ).fetchone()

            current = self._row_to_user(row) if row is not None else None
            updated, result = mutator(current)
            self._validate_user(updated)
            first_source = source if current is None else None

            connection.execute(
                """
                INSERT INTO users (
                    user_id, first_seen, last_seen, start_count, first_source, last_source
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    first_seen = excluded.first_seen,
                    last_seen = excluded.last_seen,
                    start_count = excluded.start_count,
                    first_source = COALESCE(users.first_source, excluded.first_source),
                    last_source = COALESCE(excluded.last_source, users.last_source)
                """,
                (
                    str(user_id),
                    updated["first_seen"],
                    updated["last_seen"],
                    updated["start_count"],
                    first_source,
                    source,
                ),
            )
            return result

    def delete(self, user_id: int | str) -> bool:
        """Удаляет статистику пользователя и сообщает, была ли запись найдена."""
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM users WHERE user_id = ?",
                (str(user_id),),
            )
            return cursor.rowcount > 0
