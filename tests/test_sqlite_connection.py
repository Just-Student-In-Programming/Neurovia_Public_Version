import sqlite3

import pytest

from storage.sqlite_connection import connect_database
from storage.sqlite_history_store import SQLiteHistoryStore
from storage.sqlite_moderation_store import SQLiteModerationStore
from storage.sqlite_metrics_store import SQLiteRuntimeMetricsStore
from storage.sqlite_music_cache import SQLiteMusicCache
from storage.sqlite_groq_quota import SQLiteGroqQuotaStore
from storage.sqlite_user_store import SQLiteUserStore


@pytest.mark.parametrize(
    "store_type",
    [
        "history",
        "music",
        "groq",
        "metrics",
        "moderation",
        "users",
    ],
)
def test_every_store_connection_uses_shared_sqlite_profile(tmp_path, store_type):
    database_path = tmp_path / f"{store_type}.sqlite3"
    manager = None
    if store_type == "history":
        store = SQLiteHistoryStore(database_path)
        connection = store._connect()
    elif store_type == "music":
        store = SQLiteMusicCache(database_path)
        connection = store._connect()
    elif store_type == "groq":
        store = SQLiteGroqQuotaStore(database_path)
        connection = store._connect()
    elif store_type == "metrics":
        store = SQLiteRuntimeMetricsStore(database_path)
        manager = store._connection()
        connection = manager.__enter__()
    elif store_type == "moderation":
        store = SQLiteModerationStore(database_path)
        manager = store._connection()
        connection = manager.__enter__()
    else:
        store = SQLiteUserStore(database_path)
        manager = store._connection()
        connection = manager.__enter__()

    try:
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert connection.execute("PRAGMA temp_store").fetchone()[0] == 2
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        if manager is not None:
            manager.__exit__(None, None, None)
        else:
            connection.close()


def test_connection_factory_rejects_non_positive_timeout(tmp_path):
    with pytest.raises(ValueError, match="timeout"):
        connect_database(tmp_path / "invalid.sqlite3", timeout=0)
