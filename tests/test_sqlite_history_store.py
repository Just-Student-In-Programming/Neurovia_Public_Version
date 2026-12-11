import sqlite3

import pytest

from storage.sqlite_history_store import SQLiteHistoryStore


def make_store(tmp_path, *, max_messages=30):
    return SQLiteHistoryStore(
        tmp_path / "data" / "history.sqlite3",
        max_messages=max_messages,
    )


def test_initialization_creates_database_table_and_indexes(tmp_path):
    store = make_store(tmp_path)

    with sqlite3.connect(store.database_path) as connection:
        table = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'chat_messages'"
        ).fetchone()
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }

    assert table is not None
    assert "idx_chat_messages_chat_id_id" in indexes
    assert "idx_chat_messages_chat_author_id_id" in indexes


def test_add_exchange_is_stored_in_order_with_author_metadata(tmp_path):
    store = make_store(tmp_path)

    store.add_exchange(
        -100123,
        "Привет",
        "Здорово",
        author_id=111,
        author_name=" Alice ",
    )

    assert store.get(-100123) == [
        {
            "role": "user",
            "content": "Привет",
            "author_id": 111,
            "author_name": "Alice",
        },
        {
            "role": "assistant",
            "content": "Здорово",
            "author_id": 111,
        },
    ]


def test_group_clear_removes_only_requesting_users_messages(tmp_path):
    store = make_store(tmp_path)
    store.add_exchange(-100123, "A", "Ответ A", author_id=111)
    store.add_exchange(-100123, "B", "Ответ B", author_id=222)

    store.clear(-100123, actor_id=111)

    assert [item["content"] for item in store.get(-100123)] == ["B", "Ответ B"]


def test_group_clear_without_actor_id_does_not_delete_shared_history(tmp_path):
    store = make_store(tmp_path)
    store.add_exchange(-100123, "A", "Ответ A", author_id=111)

    store.clear(-100123)

    assert len(store.get(-100123)) == 2


def test_private_clear_removes_all_messages_in_private_chat(tmp_path):
    store = make_store(tmp_path)
    store.add_exchange(123, "A", "Ответ A", author_id=123)

    store.clear(123, actor_id=123)

    assert store.get(123) == []


def test_history_limit_keeps_newest_messages(tmp_path):
    store = make_store(tmp_path, max_messages=3)
    store.add_message(123, "user", "one")
    store.add_message(123, "assistant", "two")
    store.add_message(123, "user", "three")
    store.add_message(123, "assistant", "four")

    assert [item["content"] for item in store.get(123)] == ["two", "three", "four"]


def test_invalid_role_is_rejected_without_writing(tmp_path):
    store = make_store(tmp_path)

    with pytest.raises(ValueError, match="role"):
        store.add_message(123, "system", "not allowed")

    assert store.get(123) == []


def test_boolean_author_id_is_not_saved_as_user_one(tmp_path):
    store = make_store(tmp_path)
    store.add_message(-100123, "user", "anonymous", author_id=True)

    assert store.get(-100123) == [{"role": "user", "content": "anonymous"}]


def test_delete_reports_whether_chat_had_messages(tmp_path):
    store = make_store(tmp_path)
    store.add_message(123, "user", "hello")

    assert store.delete(123) is True
    assert store.delete(123) is False


def test_exchange_rolls_back_both_messages_if_second_insert_fails(tmp_path):
    store = make_store(tmp_path)

    with pytest.raises(TypeError, match="content"):
        store.add_exchange(
            123,
            "Пользовательское сообщение",
            None,
            author_id=123,
        )

    assert store.get(123) == []
