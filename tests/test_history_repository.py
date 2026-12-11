import json
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from storage.history_repository import HistoryRepository
from storage.user_repository import UserRepository
from services.runtime_metrics import RuntimeMetrics


def make_repository(tmp_path):
    return HistoryRepository(database_path=tmp_path / "neurovia.sqlite3")


def test_add_exchange_persists_user_and_assistant_as_one_turn(tmp_path):
    repository = make_repository(tmp_path)

    repository.add_exchange(
        -100123,
        "Привет",
        "Здорово",
        author_id=111,
        author_name="Alice",
    )

    history = repository.get(-100123)
    assert [item["role"] for item in history] == ["user", "assistant"]
    assert [item["author_id"] for item in history] == [111, 111]
    assert history[0]["author_name"] == "Alice"


def test_group_reset_removes_only_the_requesting_users_turns(tmp_path):
    repository = make_repository(tmp_path)
    repository.add_exchange(-100123, "Сообщение A", "Ответ A", author_id=111, author_name="Alice")
    repository.add_exchange(-100123, "Сообщение B", "Ответ B", author_id=222, author_name="Bob")

    repository.clear(-100123, actor_id=111)

    history = repository.get(-100123)
    assert len(history) == 2
    assert all(item["author_id"] == 222 for item in history)
    assert [item["content"] for item in history] == ["Сообщение B", "Ответ B"]


def test_group_reset_preserves_messages_without_author_metadata(tmp_path):
    repository = make_repository(tmp_path)
    repository.store.add_message(-100123, "user", "Сообщение без автора")
    repository.add_exchange(-100123, "Новое сообщение", "Новый ответ", author_id=111)

    repository.clear(-100123, actor_id=111)

    assert [item["content"] for item in repository.get(-100123)] == [
        "Сообщение без автора",
    ]


def test_group_reset_without_actor_id_does_not_clear_shared_history(tmp_path):
    repository = make_repository(tmp_path)
    repository.add_exchange(-100123, "Сообщение A", "Ответ A", author_id=111)
    repository.add_exchange(-100123, "Сообщение B", "Ответ B", author_id=222)

    repository.clear(-100123, actor_id=None)

    assert [item["content"] for item in repository.get(-100123)] == [
        "Сообщение A",
        "Ответ A",
        "Сообщение B",
        "Ответ B",
    ]


def test_private_reset_clears_all_messages_in_chat(tmp_path):
    repository = make_repository(tmp_path)
    repository.store.add_message(123, "user", "Сообщение без метаданных")
    repository.add_exchange(123, "Новое сообщение", "Новый ответ", author_id=123)

    repository.clear(123, actor_id=123)

    assert repository.get(123) == []


def test_group_reset_does_not_alias_boolean_author_id_to_user_one(tmp_path):
    repository = make_repository(tmp_path)
    repository.store.add_message(-100123, "user", "Некорректная метка", author_id=True)
    repository.store.add_message(-100123, "user", "История пользователя 1", author_id=1)

    repository.clear(-100123, actor_id=1)

    remaining = repository.get(-100123)
    assert [item["content"] for item in remaining] == ["Некорректная метка"]
    assert "author_id" not in remaining[0]


def test_delete_reports_whether_chat_had_messages(tmp_path):
    repository = make_repository(tmp_path)
    repository.add_message(123, "user", "Привет")

    assert repository.delete(123) is True
    assert repository.get(123) == []
    assert repository.delete(123) is False


def test_invalid_message_role_is_rejected_without_writing(tmp_path):
    repository = make_repository(tmp_path)

    with pytest.raises(ValueError):
        repository.add_message(123, "system", "Неожиданная роль")

    assert repository.get(123) == []


def test_non_string_message_content_is_rejected_without_writing(tmp_path):
    repository = make_repository(tmp_path)

    with pytest.raises(TypeError):
        repository.add_message(123, "user", 123)

    assert repository.get(123) == []


def test_legacy_json_history_is_ignored_and_left_untouched(tmp_path):
    legacy_path = tmp_path / "chat_history.json"
    legacy_data = {"123": [{"role": "user", "content": "Старая история"}]}
    legacy_path.write_text(
        json.dumps(legacy_data, ensure_ascii=False),
        encoding="utf-8",
    )

    repository = HistoryRepository(database_path=tmp_path / "neurovia.sqlite3")

    assert repository.get(123) == []
    assert json.loads(legacy_path.read_text(encoding="utf-8")) == legacy_data


def test_history_and_user_statistics_can_share_the_same_database(tmp_path):
    database_path = tmp_path / "neurovia.sqlite3"
    history_repository = HistoryRepository(database_path=database_path)
    user_repository = UserRepository(database_path=database_path)
    runtime_metrics = RuntimeMetrics(database_path=database_path)

    history_repository.add_message(123, "user", "Привет")
    runtime_metrics.record_user_request(123)
    status, user = user_repository.register_start(
        123,
        now=datetime(2026, 11, 27, 12, 0, 0),
    )

    assert history_repository.get(123)[0]["content"] == "Привет"
    assert runtime_metrics.snapshot()["today"]["requests"] == 1
    assert status == "new"
    assert user["start_count"] == 1


def test_compaction_waits_for_reset_and_rechecks_generation(tmp_path):
    repository = HistoryRepository(database_path=tmp_path / "neurovia.sqlite3")
    repository.store.max_messages = 1
    repository.add_message(123, "user", "Архивное сообщение")
    repository.add_message(123, "assistant", "Текущее сообщение")
    archived = repository.get_pending_compaction_messages(123)
    assert archived
    checkpoint_id = archived[0]["id"]

    reset_connection = sqlite3.connect(
        repository.store.database_path,
        timeout=5.0,
        isolation_level=None,
    )
    reset_connection.execute("BEGIN IMMEDIATE")
    worker_started = threading.Event()
    begin_immediate_seen = threading.Event()
    original_connect = repository.store._connect

    class TracedConnection:
        def __init__(self, connection):
            self._connection = connection

        def execute(self, statement, *args):
            if statement.strip().upper().startswith("BEGIN IMMEDIATE"):
                begin_immediate_seen.set()
            return self._connection.execute(statement, *args)

        def __enter__(self):
            self._connection.__enter__()
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return self._connection.__exit__(exc_type, exc_value, traceback)

        def __getattr__(self, name):
            return getattr(self._connection, name)

    def traced_connect():
        return TracedConnection(original_connect())

    repository.store._connect = traced_connect

    def complete_stale_compaction():
        worker_started.set()
        return repository.complete_compaction(
            "user",
            123,
            123,
            "Устаревшее резюме",
            through_message_id=checkpoint_id,
            expected_generation=0,
        )

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(complete_stale_compaction)
            assert worker_started.wait(timeout=2)
            begin_was_acquired_before_reads = begin_immediate_seen.wait(timeout=2)

            reset_connection.execute(
                """
                INSERT INTO history_compaction_generations (chat_id, generation)
                VALUES ('123', 1)
                ON CONFLICT(chat_id) DO UPDATE SET
                    generation = history_compaction_generations.generation + 1
                """
            )
            reset_connection.execute(
                "DELETE FROM chat_messages WHERE chat_id = '123'"
            )
            reset_connection.execute(
                "DELETE FROM archived_chat_messages WHERE chat_id = '123'"
            )
            reset_connection.execute(
                "DELETE FROM conversation_summaries WHERE scope_type = 'user' AND scope_id = '123'"
            )
            reset_connection.execute(
                "DELETE FROM conversation_memories WHERE scope_type = 'user' AND scope_id = '123'"
            )
            reset_connection.commit()

            assert begin_was_acquired_before_reads is True
            assert future.result(timeout=5) is False
    finally:
        if reset_connection.in_transaction:
            reset_connection.rollback()
        reset_connection.close()

    assert repository.get_summary("user", 123) is None
