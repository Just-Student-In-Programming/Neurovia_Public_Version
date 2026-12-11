"""Safe SQLite maintenance for application shutdown."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from storage.sqlite_connection import connect_database

logger = logging.getLogger(__name__)


def maintain_database(database_path: str | Path, *, incremental_vacuum: bool = False) -> None:
    """Optimize one quiescent database and truncate its WAL after all writes."""
    path = Path(database_path)
    if not path.exists():
        return

    connection = connect_database(
        path,
        timeout=5.0,
        isolation_level=None,
    )
    try:
        connection.execute("PRAGMA optimize")
        if incremental_vacuum:
            connection.execute("PRAGMA incremental_vacuum(1000)")
        checkpoint = connection.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)"
        ).fetchone()
        if checkpoint is not None and int(checkpoint[0]) != 0:
            raise RuntimeError(
                f"WAL checkpoint remained busy for {path.name}: {tuple(checkpoint)}"
            )
        logger.info("[SQLITE][MAINTENANCE] completed database=%s", path.name)
    finally:
        connection.close()


def run_default_sqlite_maintenance() -> bool:
    """Maintain both Neurovia databases after all application workers stop."""
    from config import DATABASE_PATH, MUSIC_CACHE_DB_PATH

    success = True
    for path, incremental_vacuum in (
        (DATABASE_PATH, False),
        (MUSIC_CACHE_DB_PATH, True),
    ):
        try:
            maintain_database(path, incremental_vacuum=incremental_vacuum)
        except (OSError, sqlite3.Error, RuntimeError):
            success = False
            logger.exception(
                "[SQLITE][MAINTENANCE] failed database=%s",
                Path(path).name,
            )
    return success
