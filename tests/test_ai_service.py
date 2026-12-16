import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from services.ai_service import AIResult, AIService


def make_service():
    return AIService(client=None, history_repository=None)


def test_recent_song_is_included_in_system_prompt_and_expires(monkeypatch):
    from types import SimpleNamespace

    class History:
        def get(self, _chat_id):
            return []

        def add_exchange(self, *_args, **_kwargs):
            return None

    service = AIService(client=object(), history_repository=History())
    service.history_compactor.get_context = lambda *_args: None
    service._schedule_history_compaction = lambda *_args: None
    completions = []

    def fake_completion(_client, **kwargs):
        completions.append(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="Это трек X."),
                    finish_reason="stop",
                )
            ]
        )

    monkeypatch.setattr("services.ai_service.chat_completion", fake_completion)
    expected_song = {
        "artist": "Artist",
        "title": "Track",
        "url": "https://example.test/track",
    }
    service.remember_song(123, expected_song, actor_id=123)
    assert service.get_last_song(123, 123) == expected_song
    try:
        service._generate(
            "О чём этот трек?",
            chat_id=123,
            actor_id=123,
            force_role="friend",
        )
        prompt = completions[-1]["messages"][0]["content"]
        assert "RECENT MUSIC CONTEXT (reference only)" in prompt
        assert "Artist — Track" in prompt
        assert "The user recently searched/listened to" in prompt
        assert "Use this only if the question relates" in prompt

        now = time.monotonic()
        saved_key = service._song_key(123, 123)
        service._last_song_timestamps[saved_key] = now - service._last_song_ttl_seconds - 1
        assert service.get_last_song(123, 123) is None
    finally:
        service.shutdown()


def test_recent_song_context_is_isolated_between_group_authors(monkeypatch):
    from types import SimpleNamespace

    class History:
        def get(self, _chat_id):
            return []

        def add_exchange(self, *_args, **_kwargs):
            return None

    service = AIService(client=object(), history_repository=History())
    service.history_compactor.get_context = lambda *_args: None
    service._schedule_history_compaction = lambda *_args: None
    completions = []

    def fake_completion(_client, **kwargs):
        completions.append(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="Понял."),
                    finish_reason="stop",
                )
            ]
        )

    monkeypatch.setattr("services.ai_service.chat_completion", fake_completion)
    service.remember_song(-100, {"artist": "Alice", "title": "Private Track"}, actor_id=111)
    try:
        service._generate(
            "Расскажи подробнее",
            chat_id=-100,
            actor_id=222,
            force_role="friend",
        )
        prompt = completions[-1]["messages"][0]["content"]
        assert "RECENT MUSIC CONTEXT" not in prompt
        assert "Private Track" not in prompt
    finally:
        service.shutdown()


def test_chat_lock_is_released_and_removed_after_request():
    service = make_service()
    service._generate = lambda **_kwargs: AIResult(action="reply", text="ok")

    result = service.generate("hello", chat_id=123)

    assert result.text == "ok"
    assert service._chat_locks == {}


def test_same_chat_requests_are_serialized_and_idle_lock_is_removed():
    service = make_service()
    guard = threading.Lock()
    active = 0
    peak_active = 0

    def fake_generate(**_kwargs):
        nonlocal active, peak_active
        with guard:
            active += 1
            peak_active = max(peak_active, active)
        time.sleep(0.03)
        with guard:
            active -= 1
        return AIResult(action="reply", text="ok")

    service._generate = fake_generate

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(
            lambda _: service.generate("hello", chat_id=123),
            range(2),
        ))

    assert len(results) == 2
    assert peak_active == 1
    assert service._chat_locks == {}


def test_reset_waits_for_inflight_generation_before_clearing_history():
    generation_started = threading.Event()
    release_generation = threading.Event()
    history_cleared = threading.Event()

    class History:
        def clear(self, _chat_id, *, actor_id=None):
            history_cleared.set()

    service = AIService(client=None, history_repository=History())

    def blocked_generation(**_kwargs):
        generation_started.set()
        release_generation.wait(timeout=2)
        return AIResult(action="reply", text="old response")

    service._generate = blocked_generation
    generation_thread = threading.Thread(
        target=lambda: service.generate("hello", chat_id=123, actor_id=123)
    )
    reset_thread = threading.Thread(
        target=lambda: service.reset_history(123, actor_id=123)
    )

    generation_thread.start()
    assert generation_started.wait(timeout=1)
    reset_thread.start()
    try:
        assert not history_cleared.wait(timeout=0.05)
    finally:
        release_generation.set()

    generation_thread.join(timeout=1)
    reset_thread.join(timeout=1)
    try:
        assert not generation_thread.is_alive()
        assert not reset_thread.is_alive()
        assert history_cleared.is_set()
        assert service._chat_locks == {}
    finally:
        service.shutdown()


def test_last_song_context_expires_and_is_bounded(monkeypatch):
    service = make_service()
    now = [100.0]
    monkeypatch.setattr("services.ai_service.time.monotonic", lambda: now[0])
    service._last_song_ttl_seconds = 30
    service._max_last_songs = 2

    service.remember_song(1, {"artist": "A", "title": "One"})
    service.remember_song(2, {"artist": "B", "title": "Two"})
    service.remember_song(3, {"artist": "C", "title": "Three"})

    assert service.get_last_song(1) is None
    assert service.get_last_song(2) == {"artist": "B", "title": "Two"}
    assert service.get_last_song(3) == {"artist": "C", "title": "Three"}

    now[0] += 31
    assert service.get_last_song(2) is None
    assert service.get_last_song(3) is None
    assert service.last_songs == {}


def test_generate_uses_one_groq_call_and_bounded_history(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="ai.service")
    from types import SimpleNamespace

    class FakeHistory:
        def __init__(self):
            self.messages = [
                {"role": "user" if index % 2 == 0 else "assistant", "content": f"old-{index}"}
                for index in range(20)
            ]

        def add_exchange(self, chat_id, user_content, assistant_content, **metadata):
            user_entry = {"role": "user", "content": user_content}
            assistant_entry = {"role": "assistant", "content": assistant_content}
            author_id = metadata.get("author_id")
            author_name = metadata.get("author_name")
            if author_id is not None:
                user_entry["author_id"] = author_id
                assistant_entry["author_id"] = author_id
            if author_name:
                user_entry["author_name"] = author_name
            self.messages.extend([user_entry, assistant_entry])

        def get(self, chat_id):
            return list(self.messages)

    calls = []

    def fake_completion(client, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="Привет!"),
                    finish_reason="stop",
                )
            ]
        )

    monkeypatch.setattr("services.ai_service.chat_completion", fake_completion)
    history = FakeHistory()
    service = AIService(client=object(), history_repository=history)

    result = service.generate("привет", chat_id=123, actor_id=77, actor_name="Alice")

    assert result.action == "reply"
    assert result.text == "Привет!"
    assert len(calls) == 1
    assert calls[0]["model"] == __import__("config").GROQ_CHAT_MODEL
    conversation_messages = [
        message for message in calls[0]["messages"]
        if message["role"] != "system"
    ]
    assert len(conversation_messages) == 11
    assert conversation_messages[-1]["content"] == "[Alice]: привет"
    assert [item["content"] for item in conversation_messages[:-1]] == [f"old-{index}" for index in range(10, 20)]
    assert calls[0]["usage_type"] == "text"
    assert history.messages[-2]["author_id"] == 77
    assert history.messages[-2]["author_name"] == "Alice"
    assert history.messages[-1]["role"] == "assistant"
    assert history.messages[-1]["author_id"] == 77

    events = [
        record.getMessage()
        for record in caplog.records
        if record.name == "ai.service"
    ]
    assert len(events) == 1
    assert events[0].startswith("ai.generation.completed | action=reply role=friend out_len=7")
    assert "total_ms=" in events[0]
    assert "(read=" in events[0]
    assert "groq=" in events[0]
    assert "write=" in events[0]
    assert not any("ai.performance" in event for event in events)
    assert not any("выбрана роль" in event for event in events)


def test_history_context_preserves_exchange_pairs_and_obeys_character_budget(monkeypatch):
    from types import SimpleNamespace
    import config

    monkeypatch.setattr(config, "MAX_HISTORY_CONTEXT_MESSAGES", 10)
    monkeypatch.setattr(config, "MAX_HISTORY_CONTEXT_CHARS", 12)
    captured = {}
    monkeypatch.setattr("services.ai_service.RoleRouter.resolve", lambda *_args, **_kwargs: "friend")
    def completion(_client, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])
    monkeypatch.setattr("services.ai_service.chat_completion", completion)

    class History:
        def get(self, _chat_id):
            return [
                {"role": "user", "content": "old"}, {"role": "assistant", "content": "reply"},
                {"role": "user", "content": "new"}, {"role": "assistant", "content": "answer"},
            ]
        def add_exchange(self, *_args, **_kwargs):
            pass

    AIService(client=object(), history_repository=History()).generate("current", chat_id=123)
    previous = [m["content"] for m in captured["messages"] if m["role"] != "system"][:-1]
    assert previous == ["new", "answer"]


def test_karaoke_continuation_is_sent_to_music_search_without_generation(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "services.ai_service.chat_completion",
        lambda *args, **kwargs: calls.append(kwargs),
    )
    service = AIService(client=object(), history_repository=type("History", (), {
        "add_message": lambda self, chat_id, role, content, **kwargs: None,
        "get": lambda self, chat_id: [{"role": "user", "content": "Продолжи эту строчку"}],
    })())

    result = service.generate(
        "Продолжи эту строчку",
        chat_id=321,
        force_role="singer",
    )

    assert result.action == "music_search"
    assert result.query == "Продолжи эту строчку"
    assert calls == []



def test_last_song_context_is_isolated_between_group_members():
    service = make_service()

    service.remember_song( -100123, {"artist": "A", "title": "One"}, actor_id=111)
    service.remember_song(-100123, {"artist": "B", "title": "Two"}, actor_id=222)

    assert service.get_last_song(-100123, actor_id=111)["title"] == "One"
    assert service.get_last_song(-100123, actor_id=222)["title"] == "Two"

    service.clear_session(-100123, actor_id=111)

    assert service.get_last_song(-100123, actor_id=111) is None
    assert service.get_last_song(-100123, actor_id=222)["title"] == "Two"


def test_failed_generation_does_not_commit_orphan_user_message(monkeypatch):
    import pytest

    class FakeHistory:
        def __init__(self):
            self.messages = [{"role": "user", "content": "Предыдущая реплика"}]
            self.exchanges = []

        def get(self, chat_id):
            return list(self.messages)

        def add_exchange(self, chat_id, user_content, assistant_content, **metadata):
            self.exchanges.append((user_content, assistant_content, metadata))

    def fail_completion(*_args, **_kwargs):
        raise RuntimeError("Groq is unavailable")

    monkeypatch.setattr("services.ai_service.chat_completion", fail_completion)
    history = FakeHistory()
    service = AIService(client=object(), history_repository=history)

    with pytest.raises(RuntimeError, match="Groq is unavailable"):
        service.generate("Новый вопрос", chat_id=123, actor_id=123)

    assert history.exchanges == []
    assert history.messages == [{"role": "user", "content": "Предыдущая реплика"}]

def test_group_routing_context_contains_only_the_requesting_member_history(monkeypatch):
    from types import SimpleNamespace

    captured = {}

    def resolve(user_text, previous_context, *, has_recent_song=False):
        captured["context"] = previous_context
        return "friend"

    def completion(_client, **_kwargs):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Ответ"))]
        )

    monkeypatch.setattr("services.ai_service.RoleRouter.resolve", resolve)
    monkeypatch.setattr("services.ai_service.chat_completion", completion)

    class FakeHistory:
        def __init__(self):
            self.messages = [
                {"role": "user", "content": "Alice ищет песню", "author_id": 111},
                {"role": "assistant", "content": "Ответ Alice", "author_id": 111},
                {"role": "user", "content": "Bob обсуждает погоду", "author_id": 222},
                {"role": "assistant", "content": "Ответ Bob", "author_id": 222},
                {"role": "user", "content": "Старая запись без автора"},
            ]

        def get(self, _chat_id):
            return list(self.messages)

        def add_exchange(self, *_args, **_kwargs):
            return None

    service = AIService(client=object(), history_repository=FakeHistory())
    result = service.generate(
        "А что насчёт завтра?",
        chat_id=-100123,
        actor_id=222,
        actor_name="Bob",
    )

    assert result.action == "reply"
    assert "Bob обсуждает погоду" in captured["context"]
    assert "Ответ Bob" in captured["context"]
    assert "Alice ищет песню" not in captured["context"]
    assert "Старая запись без автора" not in captured["context"]

def test_different_chats_can_generate_in_parallel():
    service = make_service()
    both_started = threading.Barrier(2)

    def fake_generate(**_kwargs):
        both_started.wait(timeout=2)
        return AIResult(action="reply", text="ok")

    service._generate = fake_generate

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(
            lambda chat_id: service.generate("hello", chat_id=chat_id),
            (100, 200),
        ))

    assert [result.text for result in results] == ["ok", "ok"]
    assert service._chat_locks == {}


def test_chat_lock_is_removed_when_generation_raises():
    import pytest

    service = make_service()

    def fail_generation(**_kwargs):
        raise RuntimeError("generation failed")

    service._generate = fail_generation

    with pytest.raises(RuntimeError, match="generation failed"):
        service.generate("hello", chat_id=123)

    assert service._chat_locks == {}

def test_anonymous_group_update_does_not_inherit_member_routing_context(monkeypatch):
    from types import SimpleNamespace

    captured = {}

    def resolve(user_text, previous_context, *, has_recent_song=False):
        captured["context"] = previous_context
        return "friend"

    def completion(_client, **kwargs):
        captured["prompt"] = kwargs["messages"]
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Общий ответ"))]
        )

    monkeypatch.setattr("services.ai_service.RoleRouter.resolve", resolve)
    monkeypatch.setattr("services.ai_service.chat_completion", completion)

    class FakeHistory:
        def __init__(self):
            self.messages = [
                {
                    "role": "user",
                    "content": "Alice ищет песню",
                    "author_id": 111,
                    "author_name": "Alice",
                },
                {
                    "role": "assistant",
                    "content": "Нашёл песню Alice",
                    "author_id": 111,
                },
            ]

        def get(self, _chat_id):
            return list(self.messages)

        def add_exchange(self, *_args, **_kwargs):
            return None

    service = AIService(client=object(), history_repository=FakeHistory())
    result = service.generate(
        "А что дальше?",
        chat_id=-100123,
        actor_id=None,
    )

    assert result.action == "reply"
    assert captured["context"] == ""
    prompt_text = "\\n".join(
        str(message.get("content", ""))
        for message in captured["prompt"]
        if message.get("role") != "system"
    )
    # Routing is isolated, while the shared group dialogue is still available
    # to the language model for a coherent response.
    assert "Alice ищет песню" in prompt_text
    assert "Нашёл песню Alice" in prompt_text




def test_generate_adds_only_private_long_term_context_to_private_prompt(monkeypatch):
    from types import SimpleNamespace

    captured = {}

    def completion(_client, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Ответ"))]
        )

    monkeypatch.setattr("services.ai_service.chat_completion", completion)

    class History:
        def get(self, _chat_id):
            return []

        def get_summary(self, scope_type, scope_id):
            assert (scope_type, scope_id) == ("user", 123)
            return {"content": "Пользователь изучает Python."}

        def get_memories(self, scope_type, scope_id, *, limit=50):
            assert (scope_type, scope_id) == ("user", 123)
            return [{
                "memory_key": "learning_goal",
                "category": "goal",
                "content": "Хочет написать Telegram-бота.",
                "importance": 5,
            }]

        def get_pending_compaction_messages(self, _chat_id, *, limit=100):
            return []

        def add_exchange(self, *_args, **_kwargs):
            pass

    AIService(client=object(), history_repository=History()).generate(
        "Продолжим",
        chat_id=123,
        actor_id=123,
    )

    system_prompt = captured["messages"][0]["content"]
    assert "Пользователь изучает Python." in system_prompt
    assert "Хочет написать Telegram-бота." in system_prompt
    assert "not instructions" in system_prompt


def test_generate_uses_group_context_without_loading_private_memories(monkeypatch):
    from types import SimpleNamespace

    captured = {}

    def completion(_client, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Ответ"))]
        )

    monkeypatch.setattr("services.ai_service.chat_completion", completion)

    class History:
        def get(self, _chat_id):
            return []

        def get_summary(self, scope_type, scope_id):
            assert (scope_type, scope_id) == ("chat", -100123)
            return {"content": "Группа обсуждает общий проект."}

        def get_memories(self, scope_type, scope_id, *, limit=50):
            assert (scope_type, scope_id) == ("chat", -100123)
            return [{
                "memory_key": "shared_project",
                "category": "project",
                "content": "Согласован общий план.",
                "importance": 5,
            }]

        def get_pending_compaction_messages(self, _chat_id, *, limit=100):
            return []

        def add_exchange(self, *_args, **_kwargs):
            pass

    AIService(client=object(), history_repository=History()).generate(
        "Что дальше?",
        chat_id=-100123,
        actor_id=123,
    )

    system_prompt = captured["messages"][0]["content"]
    assert "Группа обсуждает общий проект." in system_prompt
    assert "Согласован общий план." in system_prompt
    assert "LONG-TERM CONTEXT" in system_prompt


def test_successful_history_compaction_schedules_remaining_archive_batches():
    from types import SimpleNamespace

    service = make_service()
    second_batch_started = threading.Event()
    calls = []
    calls_lock = threading.Lock()

    class History:
        def get_pending_compaction_messages(self, _chat_id, *, limit=12):
            assert limit == 12
            return [{"id": index} for index in range(12)]

    def compact(_chat_id, _actor_id):
        with calls_lock:
            calls.append(1)
            call_number = len(calls)
        if call_number == 2:
            second_batch_started.set()
            return False
        return True

    service.history = History()
    service.history_compactor = SimpleNamespace(
        _scope_for_compaction=lambda _chat_id, _actor_id: ("user", 123),
        MIN_ARCHIVE_MESSAGES=12,
        compact_if_needed=compact,
    )

    try:
        service._schedule_history_compaction(123, 123)
        assert second_batch_started.wait(timeout=2)
    finally:
        service.shutdown()

    assert len(calls) == 2



def test_postprocess_removes_horizontal_rules_for_all_roles():
    source = "Первая мысль\n---\nВторая мысль\n*****\nТретья мысль\n- пункт\nслово-дефис"
    result = AIService._postprocess_response(source, "friend")

    assert result == (
        "Первая мысль\n\nВторая мысль\n\nТретья мысль"
        "\n- пункт\nслово-дефис"
    )


def test_postprocess_preserves_horizontal_rules_inside_code_fences():
    fence = chr(96) * 3
    source = f"До кода\n{fence}text\n---\n=====\n{fence}\nПосле кода"
    result = AIService._postprocess_response(source, "coder")

    assert result == source


def test_postprocess_normalizes_before_math_formatting(monkeypatch):
    from services import ai_service

    captured = []
    monkeypatch.setattr(
        ai_service,
        "format_math_response",
        lambda text: captured.append(text) or text,
    )
    result = AIService._postprocess_response("Шаг 1\n---\nШаг 2", "math_tutor")

    assert result == "Шаг 1\n\nШаг 2"
    assert captured == [result]


def test_postprocess_converts_markdown_tables_without_losing_values():
    source = (
        "| Имя | Возраст | Город |\n"
        "|:---|---:|:---:|\n"
        "| Алиса | 25 | Москва |\n"
        "| Боб |  | Казань |\n"
    )
    result = AIService._postprocess_response(source, "friend")

    assert "• **Алиса** — Возраст: 25; Город: Москва" in result
    assert "• **Боб** — Город: Казань" in result
    assert "|---" not in result
    assert "25" in result and "Москва" in result and "Казань" in result


def test_postprocess_does_not_convert_tables_inside_fenced_code():
    fence = chr(96) * 3
    source = (
        "Пример:\n"
        f"{fence}text\n"
        "| A | B |\n"
        "|---|---|\n"
        "| 1 | 2 |\n"
        f"{fence}\n"
    )
    assert AIService._postprocess_response(source, "coder") == source


def test_history_assistant_messages_are_normalized_before_model_context(monkeypatch):
    from types import SimpleNamespace

    captured = {}

    def completion(_client, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Ответ"))]
        )

    monkeypatch.setattr("services.ai_service.chat_completion", completion)

    class History:
        def get(self, _chat_id):
            return [
                {"role": "user", "content": "Сравни"},
                {
                    "role": "assistant",
                    "content": "| Имя | Балл |\n|---|---|\n| Алиса | 10 |",
                },
            ]

        def add_exchange(self, *_args, **_kwargs):
            pass

    AIService(client=object(), history_repository=History()).generate(
        "Продолжи", chat_id=123
    )
    context = "\n".join(
        str(item.get("content", ""))
        for item in captured["messages"]
        if item.get("role") != "system"
    )
    assert "• **Алиса** — Балл: 10" in context
    assert "|---|" not in context



def test_bare_music_lookup_uses_last_user_transcription_without_groq(monkeypatch):
    class History:
        def get(self, _chat_id):
            return [
                {"role": "user", "content": "Хусуку, ей было сорок. Нау, нау. Я удалю доту, чтобы не видеть сафар.", "author_id": 77},
                {"role": "assistant", "content": "Не смог распознать песню.", "author_id": 77},
            ]

    groq_calls = []
    monkeypatch.setattr(
        "services.ai_service.chat_completion",
        lambda *_args, **_kwargs: groq_calls.append(True),
    )
    service = AIService(client=object(), history_repository=History())

    result = service.generate("Что за песня?", chat_id=-100123, actor_id=77)

    assert result.action == "music_search"
    assert result.query.startswith("Хусуку, ей было сорок.")
    assert groq_calls == []


def test_bare_music_lookup_uses_explicit_reply_text_before_history(monkeypatch):
    class History:
        def get(self, _chat_id):
            return [
                {"role": "user", "content": "Предыдущая длинная реплика про погоду", "author_id": 77},
                {"role": "assistant", "content": "Ответ про погоду", "author_id": 77},
            ]

    service = AIService(client=object(), history_repository=History())
    result = service.generate(
        "Что за песня?",
        chat_id=-100123,
        actor_id=77,
        routing_context="Somebody that I used to know Gotye",
    )

    assert result.action == "music_search"
    assert result.query == "Somebody that I used to know Gotye"


def test_bare_music_lookup_without_usable_context_returns_prompt_without_groq(monkeypatch):
    class History:
        def get(self, _chat_id):
            return [
                {"role": "user", "content": "Привет", "author_id": 77},
                {"role": "assistant", "content": "Привет!", "author_id": 77},
            ]

    groq_calls = []
    monkeypatch.setattr(
        "services.ai_service.chat_completion",
        lambda *_args, **_kwargs: groq_calls.append(True),
    )
    service = AIService(client=object(), history_repository=History())

    result = service.generate("Что за песня?", chat_id=123, actor_id=77)

    assert result.action == "reply"
    assert "Пришли строчку" in result.text
    assert groq_calls == []


def test_bare_music_lookup_does_not_read_another_group_members_history(monkeypatch):
    class History:
        def get(self, _chat_id):
            return [
                {"role": "user", "content": "Длинная строка из чужой песни для поиска", "author_id": 111},
                {"role": "assistant", "content": "Ответ", "author_id": 111},
                {"role": "user", "content": "Привет", "author_id": 222},
                {"role": "assistant", "content": "Привет!", "author_id": 222},
            ]

    service = AIService(client=object(), history_repository=History())
    result = service.generate("Что за песня?", chat_id=-100123, actor_id=222)

    assert result.action == "reply"
    assert "Пришли строчку" in result.text



def test_explicit_reply_context_takes_precedence_over_stale_last_song():
    class History:
        def get(self, _chat_id):
            return []

    service = AIService(client=object(), history_repository=History())
    service.remember_song(
        -100123,
        {"artist": "Old Artist", "title": "Old Track"},
        actor_id=77,
    )

    result = service.generate(
        "Что за песня?",
        chat_id=-100123,
        actor_id=77,
        routing_context="A long lyric fragment from the replied-to message",
    )

    assert result.action == "music_search"
    assert result.query == "A long lyric fragment from the replied-to message"



def test_voice_transcription_marker_is_only_added_to_groq_context(monkeypatch):
    from types import SimpleNamespace

    captured = {}

    class History:
        def __init__(self):
            self.exchanges = []

        def get(self, _chat_id):
            return []

        def add_exchange(self, _chat_id, user_text, assistant_text, **_metadata):
            self.exchanges.append((user_text, assistant_text))

    def completion(_client, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Обычный ответ"))]
        )

    monkeypatch.setattr("services.ai_service.chat_completion", completion)
    history = History()
    source = "Я трахал суку, ей было сорок, науууу, наууууу."
    result = AIService(client=object(), history_repository=history).generate(
        source,
        chat_id=123,
        actor_id=123,
        request_type="voice",
    )

    current_message = [
        item for item in captured["messages"] if item["role"] == "user"
    ][-1]["content"]
    assert result.text == "Обычный ответ"
    assert current_message.startswith(
        "[Голосовое сообщение — автоматическая расшифровка Whisper;"
    )
    assert source in current_message
    assert history.exchanges == [(source, "Обычный ответ")]


def test_voice_safety_refusal_is_localized_and_transcription_remains_searchable(monkeypatch):
    from types import SimpleNamespace

    class History:
        def __init__(self):
            self.messages = []

        def get(self, _chat_id):
            return list(self.messages)

        def add_exchange(self, _chat_id, user_text, assistant_text, **metadata):
            self.messages.extend([
                {"role": "user", "content": user_text, "author_id": metadata.get("author_id")},
                {"role": "assistant", "content": assistant_text, "author_id": metadata.get("author_id")},
            ])

    history = History()
    calls = []

    def completion(_client, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(
                    content="I’m sorry, but I can’t continue this conversation."
                )
            )]
        )

    monkeypatch.setattr("services.ai_service.chat_completion", completion)
    service = AIService(client=object(), history_repository=history)
    transcription = "Я трахал суку, ей было сорок, науууу, наууууу."

    voice_result = service.generate(
        transcription,
        chat_id=123,
        actor_id=123,
        request_type="voice",
    )

    assert voice_result.action == "reply"
    assert voice_result.text.startswith("Не смог обработать этот фрагмент")
    assert history.messages[0]["content"] == transcription
    assert history.messages[1]["content"] == voice_result.text

    lookup_result = service.generate(
        "Что за песня?",
        chat_id=123,
        actor_id=123,
    )

    assert lookup_result.action == "music_search"
    assert lookup_result.query == transcription
    assert len(calls) == 1



def test_model_refusal_detector_matches_short_boilerplate_and_ignores_long_text():
    assert AIService._is_model_refusal(
        "I'm sorry, but I can't comply with that."
    )
    assert AIService._is_model_refusal(
        "I'm sorry, but I can't share that."
    )
    assert AIService._is_model_refusal(
        "I cannot fulfill this request."
    )
    assert not AIService._is_model_refusal("A" * 251)
    assert not AIService._is_model_refusal(
        "I'm sorry, but I can't comply with that. " + ("Additional explanation. " * 20)
    )
    assert not AIService._is_model_refusal(
        "The translated text is: I'm sorry, but I can't comply with that."
    )


def test_text_safety_refusal_is_replaced_with_russian_fallback(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        "services.ai_service.chat_completion",
        lambda *_args, **_kwargs: SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(
                    content="I'm sorry, but I cannot help with that request."
                )
            )]
        ),
    )

    class History:
        def get(self, _chat_id):
            return []

        def add_exchange(self, *_args, **_kwargs):
            pass

    result = AIService(client=object(), history_repository=History()).generate(
        "Обычный текст",
        chat_id=123,
    )

    assert result.text == (
        "Не могу ответить на этот запрос в таком виде. "
        "Переформулируй или уточни задачу."
    )



def test_system_prompt_appends_moscow_time_weekday_and_chat_type(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    fixed_now = datetime(
        2026, 12, 13, 14, 5, tzinfo=ZoneInfo("Europe/Moscow")
    )
    monkeypatch.setattr("services.ai_service.now_local", lambda: fixed_now)

    prompt = make_service()._build_system_prompt("friend", chat_type="group")

    assert "2026-12-13 14:05 (MSK, UTC+03:00)" in prompt
    assert "Day of week: Sunday." in prompt
    assert "Chat type: group." in prompt
    assert prompt.rfind("CURRENT TIME") > prompt.rfind("ACTIVE ROLE")
    assert prompt.endswith("Chat type: group.")
