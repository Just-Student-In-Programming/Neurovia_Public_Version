"""Единая политика открытия соединений SQLite для хранилищ Neurovia."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Literal

DEFAULT_SQLITE_TIMEOUT_SECONDS = 5.0


def connect_database(
    database_path: str | Path,
    *,
    timeout: float = DEFAULT_SQLITE_TIMEOUT_SECONDS,
    isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None = "DEFERRED",
    row_factory: Any = None,
) -> sqlite3.Connection:
    """Открывает отдельное соединение с набором PRAGMA, принятым в проекте."""
    if timeout <= 0:
        raise ValueError("timeout must be positive")

    connection = sqlite3.connect(
        database_path,
        timeout=timeout,
        isolation_level=isolation_level,
    )
    try:
        connection.row_factory = row_factory
        connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.execute("PRAGMA temp_store = MEMORY")
        return connection
    except Exception:
        connection.close()
        raise
