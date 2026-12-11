"""SQLite-хранилище истории диалогов, сводок и долговременной памяти."""

import logging
import sqlite3

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from storage.sqlite_connection import connect_database


logger = logging.getLogger(__name__)


class SQLiteHistoryStore:
    """Низкоуровневое SQLite-хранилище истории и долговременного контекста.

    Каждый публичный метод открывает собственное соединение. Это безопаснее
    для фоновых потоков Telegram-бота, чем разделять один connection между ними.
    """

    MEMORY_SCOPES = {"user", "chat"}
    MAX_MEMORIES_PER_SCOPE = 100

    def __init__(
        self,
        database_path: str | Path,
        *,
        max_messages: int = 30,
        timeout: float = 5.0,
    ) -> None:
        if not isinstance(max_messages, int) or isinstance(max_messages, bool) or max_messages < 1:
            raise ValueError("max_messages должен быть положительным целым числом.")
        if timeout <= 0:
            raise ValueError("timeout должен быть положительным числом.")

        self.database_path = Path(database_path)
        self.max_messages = max_messages
        self.timeout = float(timeout)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return connect_database(
            self.database_path,
            timeout=self.timeout,
            isolation_level="DEFERRED",
            row_factory=sqlite3.Row,
        )

    @contextmanager
    def _connection(self):
        """Открывает соединение и гарантированно закрывает его после операции."""
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        """Создаёт отсутствующие таблицы, не изменяя существующие записи."""
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                    content TEXT NOT NULL,
                    author_id INTEGER,
                    author_name TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_chat_messages_chat_id_id
                ON chat_messages (chat_id, id)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_chat_messages_chat_author_id_id
                ON chat_messages (chat_id, author_id, id)
                """
            )
            # Overflow is retained until the AI layer commits a durable summary.
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS archived_chat_messages (
                    id INTEGER PRIMARY KEY,
                    chat_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                    content TEXT NOT NULL,
                    author_id INTEGER,
                    author_name TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_archived_chat_messages_chat_id_id
                ON archived_chat_messages (chat_id, id)
                """
            )
            # Additive schema migration: existing chat_messages rows are untouched.
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_type TEXT NOT NULL CHECK (scope_type IN ('user', 'chat')),
                    scope_id TEXT NOT NULL,
                    memory_key TEXT NOT NULL,
                    category TEXT NOT NULL,
                    content TEXT NOT NULL,
                    importance INTEGER NOT NULL CHECK (importance BETWEEN 1 AND 5),
                    source_message_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (scope_type, scope_id, memory_key)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_conversation_memories_scope
                ON conversation_memories (scope_type, scope_id, importance DESC, updated_at DESC)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_summaries (
                    scope_type TEXT NOT NULL CHECK (scope_type IN ('user', 'chat')),
                    scope_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    through_message_id INTEGER,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (scope_type, scope_id)
                )
                """
            )
            # Version each chat history so /reset invalidates in-flight compaction.
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS history_compaction_generations (
                    chat_id TEXT PRIMARY KEY,
                    generation INTEGER NOT NULL
                )
                """
            )

    @staticmethod
    def _valid_actor_id(actor_id: Any) -> bool:
        return (
            isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
        )

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds")

    @classmethod
    def _validate_scope(cls, scope_type: str, scope_id: int | str) -> tuple[str, str]:
        if not isinstance(scope_type, str) or scope_type not in cls.MEMORY_SCOPES:
            raise ValueError("scope_type должен быть 'user' или 'chat'.")
        if isinstance(scope_id, bool) or not isinstance(scope_id, (int, str)):
            raise TypeError("scope_id должен быть целым числом или строкой.")
        normalized_id = str(scope_id).strip()
        if not normalized_id:
            raise ValueError("scope_id не должен быть пустым.")
        if scope_type == "user":
            try:
                valid = int(normalized_id) > 0
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("Для пользовательской памяти нужен положительный Telegram ID.")
        return scope_type, normalized_id

    @staticmethod
    def _validate_memory(
        memory_key: str,
        category: str,
        content: str,
        importance: int,
        source_message_id: int | None,
    ) -> None:
        if not isinstance(memory_key, str) or not memory_key.strip() or len(memory_key) > 120:
            raise ValueError("memory_key должен содержать от 1 до 120 символов.")
        if not isinstance(category, str) or not category.strip() or len(category) > 64:
            raise ValueError("category должен содержать от 1 до 64 символов.")
        if not isinstance(content, str) or not content.strip() or len(content) > 4000:
            raise ValueError("content должен содержать от 1 до 4000 символов.")
        if (
            not isinstance(importance, int)
            or isinstance(importance, bool)
            or not 1 <= importance <= 5
        ):
            raise ValueError("importance должен быть целым числом от 1 до 5.")
        if source_message_id is not None and (
            not isinstance(source_message_id, int)
            or isinstance(source_message_id, bool)
            or source_message_id < 1
        ):
            raise ValueError("source_message_id должен быть положительным целым числом.")

    @staticmethod
    def _row_to_memory(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "scope_type": row["scope_type"],
            "scope_id": row["scope_id"],
            "memory_key": row["memory_key"],
            "category": row["category"],
            "content": row["content"],
            "importance": row["importance"],
            "source_message_id": row["source_message_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_summary(row: sqlite3.Row) -> dict:
        return {
            "scope_type": row["scope_type"],
            "scope_id": row["scope_id"],
            "content": row["content"],
            "through_message_id": row["through_message_id"],
            "updated_at": row["updated_at"],
        }

    def _insert_message(
        self,
        connection: sqlite3.Connection,
        chat_id: int | str,
        role: str,
        content: str,
        author_id: int | None,
        author_name: str | None,
    ) -> None:
        if not isinstance(role, str) or role not in {"user", "assistant"}:
            raise ValueError("role должен быть 'user' или 'assistant'.")
        if not isinstance(content, str):
            raise TypeError("content должен быть строкой.")

        valid_author_id = author_id if self._valid_actor_id(author_id) else None
        valid_author_name = (
            author_name.strip()[:64]
            if role == "user" and isinstance(author_name, str) and author_name.strip()
            else None
        )
        connection.execute(
            """
            INSERT INTO chat_messages
                (chat_id, role, content, author_id, author_name, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                str(chat_id),
                role,
                content,
                valid_author_id,
                valid_author_name,
                self._timestamp(),
            ),
        )

    def _trim_chat(self, connection: sqlite3.Connection, chat_id: int | str) -> None:
        # Move overflow to a durable queue before removing it from the live window.
        # Both statements run in the caller's transaction.
        connection.execute(
            """
            INSERT OR IGNORE INTO archived_chat_messages (
                id, chat_id, role, content, author_id, author_name, created_at
            )
            SELECT id, chat_id, role, content, author_id, author_name, created_at
            FROM chat_messages
            WHERE chat_id = ?
              AND id NOT IN (
                  SELECT id
                  FROM chat_messages
                  WHERE chat_id = ?
                  ORDER BY id DESC
                  LIMIT ?
              )
            """,
            (str(chat_id), str(chat_id), self.max_messages),
        )
        connection.execute(
            """
            DELETE FROM chat_messages
            WHERE chat_id = ?
              AND id NOT IN (
                  SELECT id
                  FROM chat_messages
                  WHERE chat_id = ?
                  ORDER BY id DESC
                  LIMIT ?
              )
            """,
            (str(chat_id), str(chat_id), self.max_messages),
        )

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict:
        message = {
            "role": row["role"],
            "content": row["content"],
        }
        if row["author_id"] is not None:
            message["author_id"] = row["author_id"]
        if row["author_name"] is not None:
            message["author_name"] = row["author_name"]
        return message

    def get(self, chat_id: int | str) -> list[dict]:
        """Возвращает сообщения чата в порядке их сохранения."""
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT role, content, author_id, author_name
                FROM chat_messages
                WHERE chat_id = ?
                ORDER BY id ASC
                """,
                (str(chat_id),),
            ).fetchall()
        return [self._row_to_message(row) for row in rows]

    def add_message(
        self,
        chat_id: int | str,
        role: str,
        content: str,
        author_id: int | None = None,
        author_name: str | None = None,
    ) -> None:
        """Добавляет сообщение в историю и ограничивает её размер."""
        with self._connection() as connection:
            self._insert_message(
                connection, chat_id, role, content, author_id, author_name
            )
            self._trim_chat(connection, chat_id)

    def add_exchange(
        self,
        chat_id: int | str,
        user_content: str,
        assistant_content: str,
        *,
        author_id: int | None = None,
        author_name: str | None = None,
    ) -> None:
        """Записывает реплику пользователя и ответ модели одной транзакцией."""
        with self._connection() as connection:
            self._insert_message(
                connection, chat_id, "user", user_content, author_id, author_name
            )
            self._insert_message(
                connection, chat_id, "assistant", assistant_content, author_id, None
            )
            self._trim_chat(connection, chat_id)

    def get_compaction_generation(self, chat_id: int | str) -> int:
        """Возвращает сохранённое поколение сброса истории чата."""
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT generation
                FROM history_compaction_generations
                WHERE chat_id = ?
                """,
                (str(chat_id),),
            ).fetchone()
        return int(row["generation"]) if row is not None else 0

    def get_pending_compaction_messages(
        self,
        chat_id: int | str,
        *,
        limit: int = 100,
    ) -> list[dict]:
        """Возвращает архивные сообщения, ожидающие компактизации."""
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit должен быть положительным целым числом.")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, role, content, author_id, author_name, created_at
                FROM archived_chat_messages
                WHERE chat_id = ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (str(chat_id), limit),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "role": row["role"],
                "content": row["content"],
                **({"author_id": row["author_id"]} if row["author_id"] is not None else {}),
                **({"author_name": row["author_name"]} if row["author_name"] is not None else {}),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def get_memories(
        self,
        scope_type: str,
        scope_id: int | str,
        *,
        limit: int = 50,
    ) -> list[dict]:
        """Возвращает записи долговременной памяти для указанной области."""
        scope_type, scope_id = self._validate_scope(scope_type, scope_id)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit должен быть положительным целым числом.")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM conversation_memories
                WHERE scope_type = ? AND scope_id = ?
                ORDER BY importance DESC, updated_at DESC, id DESC
                LIMIT ?
                """,
                (scope_type, scope_id, limit),
            ).fetchall()
        return [self._row_to_memory(row) for row in rows]

    def upsert_memory(
        self,
        scope_type: str,
        scope_id: int | str,
        memory_key: str,
        content: str,
        *,
        category: str = "general",
        importance: int = 3,
        source_message_id: int | None = None,
    ) -> None:
        """Создаёт или обновляет запись долговременной памяти."""
        scope_type, scope_id = self._validate_scope(scope_type, scope_id)
        self._validate_memory(
            memory_key, category, content, importance, source_message_id
        )
        timestamp = self._timestamp()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO conversation_memories (
                    scope_type, scope_id, memory_key, category, content,
                    importance, source_message_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_type, scope_id, memory_key) DO UPDATE SET
                    category = excluded.category,
                    content = excluded.content,
                    importance = excluded.importance,
                    source_message_id = excluded.source_message_id,
                    updated_at = excluded.updated_at
                """,
                (
                    scope_type,
                    scope_id,
                    memory_key.strip(),
                    category.strip(),
                    content.strip(),
                    importance,
                    source_message_id,
                    timestamp,
                    timestamp,
                ),
            )
            # Keep long-term memory bounded even if extraction creates new keys.
            connection.execute(
                """
                DELETE FROM conversation_memories
                WHERE scope_type = ? AND scope_id = ?
                  AND id NOT IN (
                      SELECT id
                      FROM conversation_memories
                      WHERE scope_type = ? AND scope_id = ?
                      ORDER BY importance DESC, updated_at DESC, id DESC
                      LIMIT ?
                  )
                """,
                (
                    scope_type,
                    scope_id,
                    scope_type,
                    scope_id,
                    self.MAX_MEMORIES_PER_SCOPE,
                ),
            )

    def delete_memory(
        self,
        scope_type: str,
        scope_id: int | str,
        memory_key: str,
    ) -> bool:
        """Удаляет запись памяти по ключу и возвращает признак удаления."""
        scope_type, scope_id = self._validate_scope(scope_type, scope_id)
        if not isinstance(memory_key, str) or not memory_key.strip():
            raise ValueError("memory_key не должен быть пустым.")
        with self._connection() as connection:
            cursor = connection.execute(
                """
                DELETE FROM conversation_memories
                WHERE scope_type = ? AND scope_id = ? AND memory_key = ?
                """,
                (scope_type, scope_id, memory_key.strip()),
            )
            return cursor.rowcount > 0

    def get_summary(
        self,
        scope_type: str,
        scope_id: int | str,
    ) -> dict | None:
        """Возвращает сводку указанной области или None, если её нет."""
        scope_type, scope_id = self._validate_scope(scope_type, scope_id)
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT scope_type, scope_id, content, through_message_id, updated_at
                FROM conversation_summaries
                WHERE scope_type = ? AND scope_id = ?
                """,
                (scope_type, scope_id),
            ).fetchone()
        return self._row_to_summary(row) if row is not None else None

    def save_summary(
        self,
        scope_type: str,
        scope_id: int | str,
        content: str,
        *,
        through_message_id: int | None = None,
    ) -> bool:
        """Сохраняет сводку и границу обработанных сообщений."""
        scope_type, scope_id = self._validate_scope(scope_type, scope_id)
        if not isinstance(content, str) or not content.strip() or len(content) > 12000:
            raise ValueError("content резюме должен содержать от 1 до 12000 символов.")
        if through_message_id is not None and (
            not isinstance(through_message_id, int)
            or isinstance(through_message_id, bool)
            or through_message_id < 1
        ):
            raise ValueError("through_message_id должен быть положительным целым числом.")
        timestamp = self._timestamp()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                INSERT INTO conversation_summaries (
                    scope_type, scope_id, content, through_message_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(scope_type, scope_id) DO UPDATE SET
                    content = excluded.content,
                    through_message_id = excluded.through_message_id,
                    updated_at = excluded.updated_at
                WHERE
                    (
                        excluded.through_message_id IS NOT NULL
                        AND (
                            conversation_summaries.through_message_id IS NULL
                            OR excluded.through_message_id >= conversation_summaries.through_message_id
                        )
                    )
                    OR (
                        excluded.through_message_id IS NULL
                        AND conversation_summaries.through_message_id IS NULL
                    )
                """,
                (scope_type, scope_id, content.strip(), through_message_id, timestamp),
            )
            return cursor.rowcount > 0

    def complete_compaction(
        self,
        scope_type: str,
        scope_id: int | str,
        chat_id: int | str,
        content: str,
        *,
        through_message_id: int,
        memories: list[dict] | None = None,
        expected_generation: int | None = None,
    ) -> bool:
        """Атомарно сохраняет резюме/память и удаляет покрытый архив."""
        scope_type, scope_id = self._validate_scope(scope_type, scope_id)
        normalized_chat_id = str(chat_id).strip()
        if normalized_chat_id != scope_id:
            raise ValueError(
                "Область сжатия должна совпадать с чатом: личная память "
                "допустима только в личном чате владельца."
            )
        if not isinstance(content, str) or not content.strip() or len(content) > 12000:
            raise ValueError("content резюме должен содержать от 1 до 12000 символов.")
        if (
            not isinstance(through_message_id, int)
            or isinstance(through_message_id, bool)
            or through_message_id < 1
        ):
            raise ValueError("through_message_id должен быть положительным целым числом.")
        if expected_generation is not None and (
            not isinstance(expected_generation, int)
            or isinstance(expected_generation, bool)
            or expected_generation < 0
        ):
            raise ValueError("expected_generation должен быть неотрицательным целым числом.")
        normalized_memories = []
        for item in memories or []:
            if not isinstance(item, dict):
                raise ValueError("Каждая запись памяти должна быть словарём.")
            memory_key = item.get("key")
            category = item.get("category", "general")
            memory_content = item.get("content")
            importance = item.get("importance", 3)
            self._validate_memory(
                memory_key, category, memory_content, importance, through_message_id
            )
            normalized_memories.append(
                (memory_key.strip(), category.strip(), memory_content.strip(), importance)
            )

        timestamp = self._timestamp()
        with self._connection() as connection:
            # Acquire the writer reservation before reading generation/checkpoint.
            # /reset and compaction are now serialized across independent connections.
            connection.execute("BEGIN IMMEDIATE")
            if expected_generation is not None:
                generation_row = connection.execute(
                    """
                    SELECT generation
                    FROM history_compaction_generations
                    WHERE chat_id = ?
                    """,
                    (normalized_chat_id,),
                ).fetchone()
                current_generation = (
                    int(generation_row["generation"]) if generation_row is not None else 0
                )
                if current_generation != expected_generation:
                    return False

            # /reset removes the archived checkpoint. A worker that started
            # before reset must not commit a summary from its stale snapshot.
            checkpoint = connection.execute(
                """
                SELECT 1
                FROM archived_chat_messages
                WHERE chat_id = ? AND id = ?
                """,
                (normalized_chat_id, through_message_id),
            ).fetchone()
            if checkpoint is None:
                return False

            cursor = connection.execute(
                """
                INSERT INTO conversation_summaries (
                    scope_type, scope_id, content, through_message_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(scope_type, scope_id) DO UPDATE SET
                    content = excluded.content,
                    through_message_id = excluded.through_message_id,
                    updated_at = excluded.updated_at
                WHERE
                    conversation_summaries.through_message_id IS NULL
                    OR excluded.through_message_id >= conversation_summaries.through_message_id
                """,
                (scope_type, scope_id, content.strip(), through_message_id, timestamp),
            )
            if cursor.rowcount <= 0:
                return False
            for memory_key, category, memory_content, importance in normalized_memories:
                connection.execute(
                    """
                    INSERT INTO conversation_memories (
                        scope_type, scope_id, memory_key, category, content,
                        importance, source_message_id, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(scope_type, scope_id, memory_key) DO UPDATE SET
                        category = excluded.category,
                        content = excluded.content,
                        importance = excluded.importance,
                        source_message_id = excluded.source_message_id,
                        updated_at = excluded.updated_at
                    """,
                    (
                        scope_type, scope_id, memory_key, category, memory_content,
                        importance, through_message_id, timestamp, timestamp,
                    ),
                )
            if normalized_memories:
                connection.execute(
                    """
                    DELETE FROM conversation_memories
                    WHERE scope_type = ? AND scope_id = ?
                      AND id NOT IN (
                          SELECT id FROM conversation_memories
                          WHERE scope_type = ? AND scope_id = ?
                          ORDER BY importance DESC, updated_at DESC, id DESC
                          LIMIT ?
                      )
                    """,
                    (
                        scope_type, scope_id, scope_type, scope_id,
                        self.MAX_MEMORIES_PER_SCOPE,
                    ),
                )
            connection.execute(
                """
                DELETE FROM archived_chat_messages
                WHERE chat_id = ? AND id <= ?
                """,
                (normalized_chat_id, through_message_id),
            )
            return True

    def delete_summary(self, scope_type: str, scope_id: int | str) -> bool:
        """Удаляет сводку указанной области."""
        scope_type, scope_id = self._validate_scope(scope_type, scope_id)
        with self._connection() as connection:
            cursor = connection.execute(
                """
                DELETE FROM conversation_summaries
                WHERE scope_type = ? AND scope_id = ?
                """,
                (scope_type, scope_id),
            )
            return cursor.rowcount > 0

    def clear(self, chat_id: int | str, actor_id: int | None = None) -> None:
        """Полностью очищает личную память или только сообщения участника группы."""
        valid_actor = self._valid_actor_id(actor_id)
        normalized_chat_id = str(chat_id)
        try:
            is_group_chat = int(chat_id) < 0
        except (TypeError, ValueError):
            is_group_chat = False

        if is_group_chat and not valid_actor:
            logger.warning(
                "История группы не очищена: Telegram не передал ID пользователя. Чат: %s.",
                chat_id,
            )
            return

        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO history_compaction_generations (chat_id, generation)
                VALUES (?, 1)
                ON CONFLICT(chat_id) DO UPDATE SET
                    generation = history_compaction_generations.generation + 1
                """,
                (normalized_chat_id,),
            )
            connection.execute(
                "DELETE FROM chat_messages WHERE chat_id = ?"
                + (" AND author_id = ?" if is_group_chat else ""),
                (normalized_chat_id, actor_id) if is_group_chat else (normalized_chat_id,),
            )
            connection.execute(
                "DELETE FROM archived_chat_messages WHERE chat_id = ?"
                + (" AND author_id = ?" if is_group_chat else ""),
                (normalized_chat_id, actor_id) if is_group_chat else (normalized_chat_id,),
            )

            # Group summaries and memories are shared by design. A group reset
            # removes only the caller's messages and leaves that shared context intact.
            if not is_group_chat:
                scope_id = normalized_chat_id
                connection.execute(
                    """
                    DELETE FROM conversation_summaries
                    WHERE scope_type = 'user' AND scope_id = ?
                    """,
                    (scope_id,),
                )
                connection.execute(
                    """
                    DELETE FROM conversation_memories
                    WHERE scope_type = 'user' AND scope_id = ?
                    """,
                    (scope_id,),
                )

    def delete(self, chat_id: int | str) -> bool:
        """Удаляет текущие и архивные сообщения чата."""
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM chat_messages WHERE chat_id = ?",
                (str(chat_id),),
            )
            archived_cursor = connection.execute(
                "DELETE FROM archived_chat_messages WHERE chat_id = ?",
                (str(chat_id),),
            )
            return cursor.rowcount > 0 or archived_cursor.rowcount > 0
