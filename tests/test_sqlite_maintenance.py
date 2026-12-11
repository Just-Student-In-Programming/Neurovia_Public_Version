import sqlite3

from storage.sqlite_maintenance import maintain_database


def test_maintenance_optimizes_and_truncates_wal(tmp_path):
    path = tmp_path / "maintenance.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
    connection.executemany(
        "INSERT INTO sample(value) VALUES (?)",
        [(f"row-{index}",) for index in range(100)],
    )
    connection.commit()
    connection.close()

    maintain_database(path, incremental_vacuum=True)

    connection = sqlite3.connect(path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 100
        busy, log_frames, checkpointed_frames = connection.execute(
            "PRAGMA wal_checkpoint(PASSIVE)"
        ).fetchone()
        assert busy == 0
        assert log_frames in (0, -1)
        assert checkpointed_frames in (0, -1)
    finally:
        connection.close()
