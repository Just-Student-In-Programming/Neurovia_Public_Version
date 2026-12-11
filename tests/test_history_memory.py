import os

import pytest

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from storage.history_repository import HistoryRepository
from storage.sqlite_history_store import SQLiteHistoryStore


def make_store(tmp_path, *, max_messages=30):
    return SQLiteHistoryStore(
        tmp_path / "data" / "neurovia.sqlite3",
        max_messages=max_messages,
    )


def test_memory_is_upserted_without_duplicates_and_isolated_by_scope(tmp_path):
    store = make_store(tmp_path)

    store.upsert_memory(
        "user",
        111,
        "preferred_language",
        "Предпочитает русский язык",
        category="preference",
        importance=4,
        source_message_id=12,
    )
    store.upsert_memory(
        "user",
        111,
        "preferred_language",
        "Предпочитает русский язык и краткие ответы",
        category="preference",
        importance=5,
        source_message_id=18,
    )
    store.upsert_memory(
        "user",
        222,
        "preferred_language",
        "Предпочитает английский язык",
        category="preference",
    )
    store.upsert_memory(
        "chat",
        -100123,
        "project",
        "Группа обсуждает общий проект",
        category="project",
    )

    alice = store.get_memories("user", 111)
    bob = store.get_memories("user", 222)
    group = store.get_memories("chat", -100123)

    assert len(alice) == 1
    assert alice[0]["content"] == "Предпочитает русский язык и краткие ответы"
    assert alice[0]["importance"] == 5
    assert alice[0]["source_message_id"] == 18
    assert len(bob) == 1
    assert bob[0]["content"] == "Предпочитает английский язык"
    assert len(group) == 1
    assert group[0]["scope_type"] == "chat"


def test_memories_are_ordered_by_importance_and_bounded(tmp_path):
    store = make_store(tmp_path)
    store.upsert_memory("user", 111, "low", "Обычный факт", importance=1)
    store.upsert_memory("user", 111, "high", "Важный факт", importance=5)
    store.upsert_memory("user", 111, "medium", "Средний факт", importance=3)

    memories = store.get_memories("user", 111, limit=2)

    assert [item["memory_key"] for item in memories] == ["high", "medium"]


def test_memory_can_be_deleted_only_from_its_own_scope(tmp_path):
    store = make_store(tmp_path)
    store.upsert_memory("user", 111, "goal", "Выучить английский")
    store.upsert_memory("user", 222, "goal", "Выучить математику")

    assert store.delete_memory("user", 111, "goal") is True
    assert store.delete_memory("user", 111, "goal") is False
    assert store.get_memories("user", 111) == []
    assert store.get_memories("user", 222)[0]["content"] == "Выучить математику"


def test_summary_persists_and_rejects_older_checkpoint(tmp_path):
    database_path = tmp_path / "data" / "neurovia.sqlite3"
    store = SQLiteHistoryStore(database_path)

    assert store.save_summary(
        "user",
        111,
        "Первое резюме",
        through_message_id=20,
    ) is True
    assert store.save_summary(
        "user",
        111,
        "Устаревшее резюме",
        through_message_id=15,
    ) is False

    reopened = SQLiteHistoryStore(database_path)
    summary = reopened.get_summary("user", 111)

    assert summary is not None
    assert summary["content"] == "Первое резюме"
    assert summary["through_message_id"] == 20


def test_summary_can_advance_checkpoint_and_be_deleted(tmp_path):
    store = make_store(tmp_path)
    store.save_summary("chat", -100123, "Сводка до 10", through_message_id=10)

    assert store.save_summary(
        "chat",
        -100123,
        "Обновлённая сводка до 25",
        through_message_id=25,
    ) is True
    assert store.get_summary("chat", -100123)["through_message_id"] == 25
    assert store.delete_summary("chat", -100123) is True
    assert store.get_summary("chat", -100123) is None


def test_private_reset_deletes_temporary_archived_and_long_term_context(tmp_path):
    store = make_store(tmp_path, max_messages=2)
    store.add_message(111, "user", "Старая реплика", author_id=111)
    store.add_message(111, "assistant", "Старый ответ", author_id=111)
    store.add_message(111, "user", "Текущая реплика", author_id=111)
    store.add_message(111, "assistant", "Текущий ответ", author_id=111)
    store.upsert_memory("user", 111, "goal", "Подготовиться к экзамену")
    store.save_summary("user", 111, "Пользователь готовится к экзамену")
    store.upsert_memory("user", 222, "goal", "Чужая память")
    store.upsert_memory("chat", -100123, "project", "Общая память группы")

    assert store.get_pending_compaction_messages(111)
    store.clear(111, actor_id=111)

    assert store.get(111) == []
    assert store.get_pending_compaction_messages(111) == []
    assert store.get_memories("user", 111) == []
    assert store.get_summary("user", 111) is None
    assert store.get_memories("user", 222)[0]["content"] == "Чужая память"
    assert store.get_memories("chat", -100123)[0]["content"] == "Общая память группы"


def test_group_history_clear_does_not_touch_user_or_group_memory(tmp_path):
    store = make_store(tmp_path)
    store.add_exchange(-100123, "Сообщение Alice", "Ответ", author_id=111)
    store.add_exchange(-100123, "Сообщение Bob", "Ответ", author_id=222)
    store.upsert_memory("user", 111, "private_fact", "Личный факт Alice")
    store.upsert_memory("chat", -100123, "shared_topic", "Общая тема группы")
    store.save_summary("chat", -100123, "Общая сводка группы")

    store.clear(-100123, actor_id=111)

    assert [item["content"] for item in store.get(-100123)] == [
        "Сообщение Bob",
        "Ответ",
    ]
    assert store.get_memories("user", 111)[0]["content"] == "Личный факт Alice"
    assert store.get_memories("chat", -100123)[0]["content"] == "Общая тема группы"
    assert store.get_summary("chat", -100123)["content"] == "Общая сводка группы"


def test_invalid_memory_scope_and_values_are_rejected(tmp_path):
    store = make_store(tmp_path)

    with pytest.raises(ValueError, match="scope_type"):
        store.get_memories("message", 111)
    with pytest.raises(ValueError, match="положительный"):
        store.upsert_memory("user", -111, "key", "content")
    with pytest.raises(ValueError, match="importance"):
        store.upsert_memory("user", 111, "key", "content", importance=6)
    with pytest.raises(ValueError, match="content"):
        store.upsert_memory("user", 111, "key", "   ")


def test_history_repository_exposes_memory_and_summary_operations(tmp_path):
    repository = HistoryRepository(database_path=tmp_path / "neurovia.sqlite3")

    repository.upsert_memory(
        "user",
        111,
        "role",
        "Изучает Python",
        category="learning",
    )
    assert repository.get_memories("user", 111)[0]["content"] == "Изучает Python"

    assert repository.save_summary(
        "user",
        111,
        "Изучает Python и пишет Telegram-бота",
        through_message_id=7,
    ) is True
    assert repository.get_summary("user", 111)["through_message_id"] == 7

    assert repository.delete_memory("user", 111, "role") is True
    assert repository.delete_summary("user", 111) is True


def test_overflow_is_archived_until_summary_is_committed(tmp_path):
    database_path = tmp_path / "data" / "neurovia.sqlite3"
    store = SQLiteHistoryStore(database_path, max_messages=3)
    store.add_message(111, "user", "one")
    store.add_message(111, "assistant", "two")
    store.add_message(111, "user", "three")
    store.add_message(111, "assistant", "four")
    store.add_message(111, "user", "five")

    assert [item["content"] for item in store.get(111)] == ["three", "four", "five"]

    reopened = SQLiteHistoryStore(database_path, max_messages=3)
    pending = reopened.get_pending_compaction_messages(111)

    assert [item["content"] for item in pending] == ["one", "two"]
    assert all("id" in item for item in pending)

    assert reopened.complete_compaction(
        "user",
        111,
        111,
        "Сжатие первой архивной реплики",
        through_message_id=pending[0]["id"],
    ) is True
    assert [item["content"] for item in reopened.get_pending_compaction_messages(111)] == ["two"]


def test_clear_removes_pending_archive_for_only_the_requesting_group_member(tmp_path):
    store = make_store(tmp_path, max_messages=2)
    store.add_exchange(-100123, "A1", "A2", author_id=111)
    store.add_exchange(-100123, "B1", "B2", author_id=222)

    pending_before = store.get_pending_compaction_messages(-100123)
    assert {item["author_id"] for item in pending_before} == {111}

    store.clear(-100123, actor_id=111)

    assert store.get_pending_compaction_messages(-100123) == []
    assert [item["content"] for item in store.get(-100123)] == ["B1", "B2"]


def test_compaction_commits_summary_and_archive_cleanup_atomically(tmp_path):
    store = make_store(tmp_path, max_messages=2)
    store.add_message(111, "user", "old one")
    store.add_message(111, "assistant", "old two")
    store.add_message(111, "user", "current one")
    store.add_message(111, "assistant", "current two")
    pending = store.get_pending_compaction_messages(111)
    checkpoint = pending[-1]["id"]

    assert store.complete_compaction(
        "user",
        111,
        111,
        "Сжатая история первых двух реплик",
        through_message_id=checkpoint,
    ) is True
    assert store.get_pending_compaction_messages(111) == []
    assert store.get_summary("user", 111)["through_message_id"] == checkpoint

    store.add_message(111, "user", "next old one")
    store.add_message(111, "assistant", "next old two")
    store.add_message(111, "user", "new current")
    next_pending = store.get_pending_compaction_messages(111)
    assert next_pending

    assert store.complete_compaction(
        "user",
        111,
        111,
        "Устаревшая сводка",
        through_message_id=checkpoint - 1,
    ) is False
    assert store.get_pending_compaction_messages(111) == next_pending
    assert store.get_summary("user", 111)["content"] == "Сжатая история первых двух реплик"


def test_additive_schema_initialization_preserves_existing_messages(tmp_path):
    import sqlite3

    database_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            CREATE TABLE chat_messages (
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
            INSERT INTO chat_messages
                (chat_id, role, content, author_id, author_name, created_at)
            VALUES ('111', 'user', 'Старая запись', 111, 'Alice', '2026-01-01T00:00:00+00:00')
            """
        )

    store = SQLiteHistoryStore(database_path)

    assert store.get(111) == [
        {
            "role": "user",
            "content": "Старая запись",
            "author_id": 111,
            "author_name": "Alice",
        }
    ]
    assert store.get_memories("user", 111) == []
    assert store.get_summary("user", 111) is None


def test_memory_entries_are_bounded_without_evicting_important_facts(tmp_path):
    store = make_store(tmp_path)
    store.upsert_memory(
        "user",
        111,
        "critical",
        "Долгосрочная важная цель",
        importance=5,
    )
    for index in range(101):
        store.upsert_memory(
            "user",
            111,
            f"temporary_{index}",
            f"Факт {index}",
            importance=1,
        )

    memories = store.get_memories("user", 111, limit=200)

    assert len(memories) == store.MAX_MEMORIES_PER_SCOPE
    assert any(item["memory_key"] == "critical" for item in memories)



def test_compaction_rejects_personal_scope_in_group_chat(tmp_path):
    store = make_store(tmp_path, max_messages=2)
    store.add_message(-100123, "user", "old one", author_id=111)
    store.add_message(-100123, "assistant", "old two", author_id=111)
    store.add_message(-100123, "user", "current", author_id=111)
    pending = store.get_pending_compaction_messages(-100123)

    with pytest.raises(ValueError, match="Область сжатия"):
        store.complete_compaction(
            "user",
            111,
            -100123,
            "Личное резюме",
            through_message_id=pending[-1]["id"],
        )

    assert store.get_pending_compaction_messages(-100123) == pending
    assert store.get_summary("user", 111) is None


def test_compaction_atomically_persists_memories_with_summary(tmp_path):
    store = make_store(tmp_path, max_messages=2)
    store.add_message(111, "user", "old one", author_id=111)
    store.add_message(111, "assistant", "old two", author_id=111)
    store.add_message(111, "user", "current", author_id=111)
    pending = store.get_pending_compaction_messages(111)
    checkpoint = pending[-1]["id"]

    assert store.complete_compaction(
        "user",
        111,
        111,
        "Пользователь изучает Python.",
        through_message_id=checkpoint,
        memories=[{
            "key": "learning_goal",
            "category": "goal",
            "content": "Изучать Python и писать проекты.",
            "importance": 5,
        }],
    ) is True

    assert store.get_summary("user", 111)["through_message_id"] == checkpoint
    assert store.get_memories("user", 111)[0]["content"] == "Изучать Python и писать проекты."
    assert store.get_pending_compaction_messages(111) == []


def test_invalid_memory_rolls_back_summary_and_archive_cleanup(tmp_path):
    store = make_store(tmp_path, max_messages=2)
    store.add_message(111, "user", "old one", author_id=111)
    store.add_message(111, "assistant", "old two", author_id=111)
    store.add_message(111, "user", "current", author_id=111)
    pending = store.get_pending_compaction_messages(111)

    with pytest.raises(ValueError, match="importance"):
        store.complete_compaction(
            "user",
            111,
            111,
            "Резюме не должно сохраниться.",
            through_message_id=pending[-1]["id"],
            memories=[{
                "key": "invalid",
                "category": "general",
                "content": "Некорректная важность.",
                "importance": 9,
            }],
        )

    assert store.get_summary("user", 111) is None
    assert store.get_pending_compaction_messages(111) == pending
