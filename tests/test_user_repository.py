import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from storage import user_repository as user_repository_module
from storage.user_repository import UserRepository


def make_repository(tmp_path, monkeypatch=None):
    database_path = tmp_path / "neurovia.sqlite3"
    if monkeypatch is not None:
        monkeypatch.setattr(user_repository_module, "DATABASE_PATH", database_path)
        return UserRepository()
    return UserRepository(database_path=database_path)


def test_register_start_creates_a_new_user_record(tmp_path):
    repository = make_repository(tmp_path)

    status, user = repository.register_start(
        123,
        now=datetime(2026, 11, 22, 12, 0, 0),
    )

    assert status == "new"
    assert user == {
        "first_seen": "2026-11-22 12:00:00",
        "last_seen": "2026-11-22 12:00:00",
        "start_count": 1,
    }
    assert repository.get(123) == user


def test_register_start_returns_recent_without_incrementing_count(tmp_path):
    repository = make_repository(tmp_path)
    repository.register_start(123, now=datetime(2026, 11, 22, 12, 0, 0))

    status, user = repository.register_start(
        123,
        now=datetime(2026, 11, 22, 12, 4, 59),
    )

    assert status == "recent"
    assert user["start_count"] == 1
    assert user["last_seen"] == "2026-11-22 12:00:00"


def test_register_start_increments_count_after_five_minutes(tmp_path):
    repository = make_repository(tmp_path)
    repository.register_start(123, now=datetime(2026, 11, 22, 12, 0, 0))

    status, user = repository.register_start(
        123,
        now=datetime(2026, 11, 22, 12, 5, 0),
    )

    assert status == "returning"
    assert user["last_seen"] == "2026-11-22 12:05:00"
    assert user["start_count"] == 2


def test_register_start_recovers_from_invalid_last_seen(tmp_path):
    repository = make_repository(tmp_path)

    repository.store.update(
        "123",
        lambda _current: (
            {
                "first_seen": "2026-01-01 00:00:00",
                "last_seen": "not-a-date",
                "start_count": 2,
            },
            None,
        ),
    )

    status, user = repository.register_start(
        123,
        now=datetime(2026, 11, 22, 12, 0, 0),
    )

    assert status == "returning"
    assert user["last_seen"] == "2026-11-22 12:00:00"
    assert user["start_count"] == 3


def test_register_start_normalizes_aware_now_to_bot_timezone(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(user_repository_module, "BOT_TZ", ZoneInfo("Europe/Moscow"))
    repository = make_repository(tmp_path)

    status, user = repository.register_start(
        456,
        now=datetime(2026, 11, 25, 23, 8, 14, tzinfo=timezone.utc),
    )

    assert status == "new"
    assert user["first_seen"] == "2026-11-26 02:08:14"
    assert user["last_seen"] == "2026-11-26 02:08:14"


def test_get_all_returns_all_user_records(tmp_path):
    repository = make_repository(tmp_path)
    repository.register_start(123, now=datetime(2026, 11, 22, 12, 0, 0))
    repository.register_start(456, now=datetime(2026, 11, 22, 13, 0, 0))

    users = repository.get_all()

    assert set(users) == {"123", "456"}
    assert users["123"]["start_count"] == 1
    assert users["456"]["start_count"] == 1


def test_delete_reports_whether_user_existed(tmp_path):
    repository = make_repository(tmp_path)
    repository.register_start(123, now=datetime(2026, 11, 22, 12, 0, 0))

    assert repository.delete(123) is True
    assert repository.get(123) is None
    assert repository.delete(123) is False


def test_register_start_updates_are_serialized_for_the_same_user(tmp_path):
    repository = make_repository(tmp_path)
    moment = datetime(2026, 11, 22, 12, 0, 0)

    with ThreadPoolExecutor(max_workers=6) as executor:
        results = list(executor.map(
            lambda _: repository.register_start(123, now=moment),
            range(12),
        ))

    assert repository.get(123)["start_count"] == 1
    assert sum(status == "new" for status, _ in results) == 1
    assert sum(status == "recent" for status, _ in results) == 11
