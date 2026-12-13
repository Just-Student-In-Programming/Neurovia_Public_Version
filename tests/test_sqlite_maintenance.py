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



def test_maintenance_falls_back_to_passive_checkpoint_with_active_reader(
    tmp_path,
    monkeypatch,
):
    from storage import sqlite_maintenance

    path = tmp_path / "active-reader.sqlite3"
    setup = sqlite3.connect(path)
    setup.execute("PRAGMA journal_mode=WAL")
    setup.execute("CREATE TABLE sample (value TEXT NOT NULL)")
    setup.execute("INSERT INTO sample(value) VALUES ('before')")
    setup.commit()
    setup.close()

    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    assert reader.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 1
    writer = sqlite3.connect(path)
    writer.execute("INSERT INTO sample(value) VALUES ('after')")
    writer.commit()
    writer.close()

    real_connect = sqlite3.connect

    def fast_connect(database_path, *, timeout=5.0, isolation_level="DEFERRED"):
        return real_connect(database_path, timeout=0.01, isolation_level=isolation_level)
    monkeypatch.setattr(sqlite_maintenance, "connect_database", fast_connect)

    try:
        assert sqlite_maintenance.maintain_database(path) is False
        assert reader.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 1
    finally:
        reader.rollback()
        reader.close()

    assert sqlite_maintenance.maintain_database(path) is True
    verification = sqlite3.connect(path)
    try:
        assert verification.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 2
    finally:
        verification.close()
