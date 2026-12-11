import os
import threading
import time

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from services.ai_service import AIService
from storage.sqlite_history_store import SQLiteHistoryStore


class _FakeHistory:
    def get_pending_compaction_messages(self, _chat_id, *, limit):
        return [{} for _ in range(limit)]


class _BlockingCompactor:
    MIN_ARCHIVE_MESSAGES = 12

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    @staticmethod
    def _scope_for_compaction(_chat_id, _actor_id):
        return "user", 123

    def compact_if_needed(self, _chat_id, _actor_id):
        self.calls += 1
        self.started.set()
        self.release.wait(timeout=5)
        return True


def test_history_compaction_runs_in_background_and_deduplicates_scope():
    service = AIService(object(), _FakeHistory())
    compactor = _BlockingCompactor()
    service.history_compactor = compactor

    try:
        started_at = time.monotonic()
        service._schedule_history_compaction(123, 123)
        assert time.monotonic() - started_at < 1.0
        assert compactor.started.wait(timeout=1)

        # A second signal for the same privacy scope must join the active job.
        service._schedule_history_compaction(123, 123)
        assert compactor.calls == 1
    finally:
        compactor.release.set()
        service.shutdown()


def test_shutdown_waits_for_active_compaction_and_rejects_new_jobs():
    service = AIService(object(), _FakeHistory())
    compactor = _BlockingCompactor()
    service.history_compactor = compactor

    service._schedule_history_compaction(123, 123)
    assert compactor.started.wait(timeout=1)

    shutdown_finished = threading.Event()

    def shutdown():
        service.shutdown()
        shutdown_finished.set()

    shutdown_thread = threading.Thread(target=shutdown)
    shutdown_thread.start()
    try:
        assert not shutdown_finished.wait(timeout=0.05)
        service._schedule_history_compaction(123, 123)
        assert compactor.calls == 1
    finally:
        compactor.release.set()

    assert shutdown_finished.wait(timeout=2)
    shutdown_thread.join(timeout=1)
    assert not shutdown_thread.is_alive()
    service._schedule_history_compaction(123, 123)
    assert compactor.calls == 1
    service.shutdown()


def test_compaction_checkpoint_keeps_messages_archived_during_job(tmp_path):
    store = SQLiteHistoryStore(tmp_path / "history.sqlite3", max_messages=2)
    chat_id = 123

    store.add_message(chat_id, "user", "old user", author_id=chat_id)
    store.add_message(chat_id, "assistant", "old assistant", author_id=chat_id)
    store.add_message(chat_id, "user", "current user", author_id=chat_id)
    store.add_message(chat_id, "assistant", "current assistant", author_id=chat_id)
    pending_before = store.get_pending_compaction_messages(chat_id)
    checkpoint = pending_before[-1]["id"]

    # These exchanges arrive while the background compactor processes its snapshot.
    store.add_message(chat_id, "user", "new user", author_id=chat_id)
    store.add_message(chat_id, "assistant", "new assistant", author_id=chat_id)

    assert store.complete_compaction(
        "user",
        chat_id,
        chat_id,
        "Summary of the earlier archived messages.",
        through_message_id=checkpoint,
        memories=[],
        expected_generation=store.get_compaction_generation(chat_id),
    ) is True

    remaining = store.get_pending_compaction_messages(chat_id)
    assert [item["content"] for item in remaining] == [
        "current user",
        "current assistant",
    ]


def test_reset_checkpoint_prevents_stale_compaction_commit(tmp_path):
    store = SQLiteHistoryStore(tmp_path / "history.sqlite3", max_messages=2)

    chat_id = -100123
    for index in range(14):
        role = "user" if index % 2 == 0 else "assistant"
        author_id = 123 if index % 2 == 0 else 456
        store.add_message(chat_id, role, f"message-{index}", author_id=author_id)

    pending = store.get_pending_compaction_messages(chat_id, limit=12)
    assert len(pending) == 12
    # The final checkpoint belongs to another group member and survives reset.
    stale_checkpoint = pending[-1]["id"]
    assert store.get_compaction_generation(chat_id) == 0

    store.clear(chat_id, actor_id=123)

    assert store.get_compaction_generation(chat_id) == 1
    assert any(
        item["id"] == stale_checkpoint
        for item in store.get_pending_compaction_messages(chat_id, limit=100)
    )
    committed = store.complete_compaction(
        "chat",
        chat_id,
        chat_id,
        "Stale summary must not be restored.",
        through_message_id=stale_checkpoint,
        memories=[],
        expected_generation=0,
    )

    assert committed is False
    assert store.get_summary("chat", chat_id) is None
