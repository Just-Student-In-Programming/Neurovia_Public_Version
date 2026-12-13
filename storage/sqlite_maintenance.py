"""Безопасное обслуживание баз SQLite при завершении приложения."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from storage.sqlite_connection import connect_database

logger = logging.getLogger(__name__)


def maintain_database(database_path: str | Path, *, incremental_vacuum: bool = False) -> bool:
    """Оптимизирует базу без активных операций и очищает WAL после завершения записей."""
    path = Path(database_path)
    if not path.exists():
        return True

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
            passive_checkpoint = connection.execute(
                "PRAGMA wal_checkpoint(PASSIVE)"
            ).fetchone()
            if passive_checkpoint is None:
                logger.warning(
                    "[SQLITE][MAINTENANCE] passive checkpoint returned no status database=%s",
                    path.name,
                )
                return False
            busy, log_frames, checkpointed_frames = map(int, passive_checkpoint)
            fully_checkpointed = (
                busy == 0
                and (log_frames < 0 or checkpointed_frames >= log_frames)
            )
            logger.warning(
                "[SQLITE][MAINTENANCE] truncate checkpoint busy; "
                "passive checkpoint %s database=%s busy=%s "
                "log_frames=%s checkpointed_frames=%s",
                "completed" if fully_checkpointed else "partial",
                path.name,
                busy,
                log_frames,
                checkpointed_frames,
            )
            return False
        logger.info("[SQLITE][MAINTENANCE] completed database=%s", path.name)
        return True
    finally:
        connection.close()


def run_default_sqlite_maintenance() -> bool:
    """Обслуживает обе базы Neurovia после остановки всех рабочих потоков приложения."""
    from config import DATABASE_PATH, MUSIC_CACHE_DB_PATH

    success = True
    for path, incremental_vacuum in (
        (DATABASE_PATH, False),
        (MUSIC_CACHE_DB_PATH, True),
    ):
        try:
            if maintain_database(path, incremental_vacuum=incremental_vacuum) is False:
                success = False
        except (OSError, sqlite3.Error, RuntimeError):
            success = False
            logger.exception(
                "[SQLITE][MAINTENANCE] failed database=%s",
                Path(path).name,
            )
    return success
