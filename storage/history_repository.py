"""Интерфейс доступа сервисов к истории диалогов и долговременной памяти."""

from pathlib import Path

from config import DATABASE_PATH, MAX_HISTORY_MESSAGES
from storage.sqlite_history_store import SQLiteHistoryStore


class HistoryRepository:
    """Предоставляет сервисам интерфейс для истории и долговременного контекста."""

    def __init__(self, database_path: str | Path | None = None):
        self.store = SQLiteHistoryStore(
            database_path or DATABASE_PATH,
            max_messages=MAX_HISTORY_MESSAGES,
        )

    def get(self, chat_id: int | str) -> list[dict]:
        """Возвращает сохранённые сообщения чата."""
        return self.store.get(chat_id)

    def add_message(
        self,
        chat_id: int | str,
        role: str,
        content: str,
        author_id: int | None = None,
        author_name: str | None = None,
    ) -> None:
        """Сохраняет одно сообщение с необязательными данными автора."""
        self.store.add_message(
            chat_id,
            role,
            content,
            author_id=author_id,
            author_name=author_name,
        )

    def add_exchange(
        self,
        chat_id: int | str,
        user_content: str,
        assistant_content: str,
        *,
        author_id: int | None = None,
        author_name: str | None = None,
    ) -> None:
        """Сохраняет пользовательское сообщение и ответ одним обменом."""
        self.store.add_exchange(
            chat_id,
            user_content,
            assistant_content,
            author_id=author_id,
            author_name=author_name,
        )

    def get_compaction_generation(self, chat_id: int | str) -> int:
        """Возвращает поколение компактизации истории чата."""
        return self.store.get_compaction_generation(chat_id)

    def get_pending_compaction_messages(
        self,
        chat_id: int | str,
        *,
        limit: int = 100,
    ) -> list[dict]:
        """Возвращает сообщения, ожидающие компактизации, с ограничением выборки."""
        return self.store.get_pending_compaction_messages(chat_id, limit=limit)

    def get_memories(
        self,
        scope_type: str,
        scope_id: int | str,
        *,
        limit: int = 50,
    ) -> list[dict]:
        """Возвращает долговременные записи памяти в указанной области."""
        return self.store.get_memories(scope_type, scope_id, limit=limit)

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
        self.store.upsert_memory(
            scope_type,
            scope_id,
            memory_key,
            content,
            category=category,
            importance=importance,
            source_message_id=source_message_id,
        )

    def delete_memory(
        self,
        scope_type: str,
        scope_id: int | str,
        memory_key: str,
    ) -> bool:
        """Удаляет запись памяти по ключу и возвращает результат операции."""
        return self.store.delete_memory(scope_type, scope_id, memory_key)

    def get_summary(self, scope_type: str, scope_id: int | str) -> dict | None:
        """Возвращает сохранённую сводку указанной области или None."""
        return self.store.get_summary(scope_type, scope_id)

    def save_summary(
        self,
        scope_type: str,
        scope_id: int | str,
        content: str,
        *,
        through_message_id: int | None = None,
    ) -> bool:
        """Сохраняет сводку с границей обработанных сообщений."""
        return self.store.save_summary(
            scope_type,
            scope_id,
            content,
            through_message_id=through_message_id,
        )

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
        """Атомарно завершает компактизацию и сохраняет связанные данные памяти."""
        return self.store.complete_compaction(
            scope_type,
            scope_id,
            chat_id,
            content,
            through_message_id=through_message_id,
            memories=memories,
            expected_generation=expected_generation,
        )

    def delete_summary(self, scope_type: str, scope_id: int | str) -> bool:
        """Удаляет сводку указанной области и возвращает результат операции."""
        return self.store.delete_summary(scope_type, scope_id)

    def clear(self, chat_id: int | str, actor_id: int | None = None) -> None:
        """Очищает историю чата с необязательной фиксацией инициатора."""
        self.store.clear(chat_id, actor_id=actor_id)

    def delete(self, chat_id: int | str) -> bool:
        """Удаляет историю чата и возвращает признак наличия удалённых данных."""
        return self.store.delete(chat_id)
