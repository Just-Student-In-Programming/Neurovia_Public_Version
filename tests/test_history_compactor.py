import json
import os
from types import SimpleNamespace

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from services.history_compactor import HistoryCompactor


class FakeHistory:
    def __init__(self, *, pending=None, memories=None, summaries=None):
        self.pending = list(pending or [])
        self.memories = memories or {}
        self.summaries = summaries or {}
        self.completed = []

    def get_pending_compaction_messages(self, chat_id, *, limit=100):
        return list(self.pending[:limit])

    def get_memories(self, scope_type, scope_id, *, limit=50):
        return list(self.memories.get((scope_type, str(scope_id)), []))[:limit]

    def get_summary(self, scope_type, scope_id):
        return self.summaries.get((scope_type, str(scope_id)))

    def complete_compaction(
        self, scope_type, scope_id, chat_id, content, *,
        through_message_id, memories=None,
    ):
        self.completed.append({
            "scope_type": scope_type,
            "scope_id": scope_id,
            "chat_id": chat_id,
            "content": content,
            "through_message_id": through_message_id,
            "memories": memories or [],
        })
        return True


def make_pending(count=12):
    result = []
    for index in range(count):
        result.append({
            "id": index + 1,
            "role": "user" if index % 2 == 0 else "assistant",
            "content": f"message-{index + 1}",
            "author_id": 123,
            "author_name": "Alice",
        })
    return result


def test_private_context_is_visible_only_in_owners_private_chat():
    history = FakeHistory(
        memories={
            ("user", "123"): [{
                "memory_key": "goal",
                "category": "goal",
                "content": "Учить Python",
                "importance": 5,
            }],
            ("chat", "-100123"): [{
                "memory_key": "project",
                "category": "project",
                "content": "Общий проект группы",
                "importance": 4,
            }],
        },
        summaries={
            ("user", "123"): {"content": "Личное резюме"},
            ("chat", "-100123"): {"content": "Резюме группы"},
        },
    )
    compactor = HistoryCompactor(object(), history)

    private_context = compactor.get_context(123, 123)
    group_context = compactor.get_context(-100123, 123)

    assert private_context["summary"] == "Личное резюме"
    assert private_context["memories"][0]["content"] == "Учить Python"
    assert group_context["summary"] == "Резюме группы"
    assert group_context["memories"][0]["content"] == "Общий проект группы"
    assert "Учить Python" not in str(group_context)


def test_unknown_group_actor_gets_only_shared_group_context():
    history = FakeHistory(
        memories={
            ("user", "123"): [{
                "memory_key": "private",
                "content": "Личный факт",
            }],
            ("chat", "-100123"): [{
                "memory_key": "shared",
                "content": "Общая договорённость",
            }],
        }
    )
    context = HistoryCompactor(object(), history).get_context(-100123, None)

    assert [item["content"] for item in context["memories"]] == ["Общая договорённость"]


def test_group_compaction_uses_shared_scope_and_atomic_memories(monkeypatch):
    history = FakeHistory(
        pending=make_pending(),
        summaries={("chat", "-100123"): {"content": "Ранее группа согласовала архитектуру."}},
    )
    captured = {}

    payload = {
        "summary": "Группа ведёт общий проект.",
        "memories": [{
            "key": "shared_project",
            "category": "project",
            "content": "Участники согласовали общий план проекта.",
            "importance": 5,
        }],
    }

    def completion(_client, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
        )

    monkeypatch.setattr("services.history_compactor.chat_completion", completion)
    compactor = HistoryCompactor(object(), history)

    assert compactor.compact_if_needed(-100123, 123) is True

    assert len(history.completed) == 1
    saved = history.completed[0]
    assert saved["scope_type"] == "chat"
    assert saved["scope_id"] == -100123
    assert saved["chat_id"] == -100123
    assert saved["through_message_id"] == 12
    assert saved["memories"][0]["key"] == "shared_project"
    prompt = captured["messages"][1]["content"]
    assert "GROUP conversation" in prompt
    assert "NEVER store personal facts" in prompt
    assert "Ранее группа согласовала архитектуру." in prompt
    assert "Merge the new archive with prior context" in prompt
    assert captured["usage_type"] == "history_compaction"


def test_compaction_uses_classifier_model_and_bounded_token_budget(monkeypatch):
    history = FakeHistory(pending=make_pending())
    captured = {}
    payload = {"summary": "Сжатый контекст.", "memories": []}

    def completion(_client, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
        )

    monkeypatch.setattr("services.history_compactor.chat_completion", completion)

    assert HistoryCompactor(object(), history).compact_if_needed(123, 123) is True
    import config

    assert captured["model"] == config.GROQ_CLASSIFIER_MODEL
    assert captured["max_completion_tokens"] == 600
    assert HistoryCompactor.MAX_TRANSCRIPT_CHARS == 8000


def test_private_compaction_uses_owner_scope(monkeypatch):
    history = FakeHistory(pending=make_pending())
    payload = {"summary": "Пользователь изучает Python.", "memories": []}
    monkeypatch.setattr(
        "services.history_compactor.chat_completion",
        lambda *_args, **_kwargs: SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
        ),
    )

    assert HistoryCompactor(object(), history).compact_if_needed(123, 123) is True
    assert history.completed[0]["scope_type"] == "user"
    assert history.completed[0]["scope_id"] == 123
    assert history.completed[0]["chat_id"] == 123


def test_compaction_waits_until_archive_threshold():
    history = FakeHistory(pending=make_pending(11))
    compactor = HistoryCompactor(object(), history)
    compactor.client = object()

    assert compactor.compact_if_needed(123, 123) is False
    assert history.completed == []


def test_compaction_failure_preserves_archive_and_does_not_commit(monkeypatch):
    history = FakeHistory(pending=make_pending())

    def fail(*_args, **_kwargs):
        raise RuntimeError("temporary Groq failure")

    monkeypatch.setattr("services.history_compactor.chat_completion", fail)

    assert HistoryCompactor(object(), history).compact_if_needed(123, 123) is False
    assert len(history.pending) == 12
    assert history.completed == []


def test_group_compaction_never_creates_user_scope_for_unknown_actor(monkeypatch):
    history = FakeHistory(pending=make_pending())
    calls = []
    monkeypatch.setattr(
        "services.history_compactor.chat_completion",
        lambda *_args, **_kwargs: calls.append(True),
    )

    assert HistoryCompactor(object(), history).compact_if_needed(123, None) is False
    assert calls == []
    assert history.completed == []

def test_oversized_first_archive_message_does_not_block_compaction(monkeypatch):
    pending = make_pending()
    original_content = "x" * (HistoryCompactor.MAX_TRANSCRIPT_CHARS + 5000)
    pending[0]["content"] = original_content
    history = FakeHistory(pending=pending)
    captured = {}
    payload = {"summary": "Архив сжат.", "memories": []}

    def completion(_client, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
        )

    monkeypatch.setattr("services.history_compactor.chat_completion", completion)

    assert HistoryCompactor(object(), history).compact_if_needed(123, 123) is True
    assert history.completed[0]["through_message_id"] == 12
    transcript = captured["messages"][1]["content"]
    assert "…[message truncated]" in transcript
    assert len(transcript) < HistoryCompactor.MAX_TRANSCRIPT_CHARS + 10000
    assert history.pending[0]["content"] == original_content

