import os
from types import SimpleNamespace

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from handlers import common
from security.request_guard import RequestGuard


class FakeBot:
    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))


class FakeThread:
    def join(self, timeout=None):
        return None


def test_anonymous_telegram_senders_have_no_human_actor_id():
    anonymous_bot = SimpleNamespace(
        id=1087968824,
        username="GroupAnonymousBot",
    )
    assert common.get_message_actor_id(SimpleNamespace(from_user=anonymous_bot)) is None

    sender_chat_message = SimpleNamespace(
        from_user=SimpleNamespace(id=123, username="real_admin"),
        sender_chat=SimpleNamespace(id=-100123),
    )
    assert common.get_message_actor_id(sender_chat_message) is None

    assert common.get_message_actor_id(
        SimpleNamespace(from_user=SimpleNamespace(id=456, username="alice"))
    ) == 456


def test_music_search_transfers_existing_request_guard_reservation(monkeypatch):
    guard = RequestGuard(
        requests_per_minute=2,
        min_interval_seconds=0,
        max_concurrent_per_user=1,
        max_concurrent_global=2,
    )
    callback_args = {}

    class FakeAIService:
        def generate(self, **kwargs):
            return SimpleNamespace(
                action="music_search",
                query="song clue",
                role="music_downloader",
                text=None,
            )

    class FakeMetrics:
        def record_request(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(
        common,
        "start_context_thread",
        lambda *_args, **_kwargs: FakeThread(),
    )
    monkeypatch.setattr(common, "set_current_user", lambda *_args: object())
    monkeypatch.setattr(common, "reset_current_user", lambda *_args: None)
    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())

    def start_music_search(
        chat_id,
        query,
        *,
        actor_id=None,
        guard_checked=False,
    ):
        callback_args.update(
            chat_id=chat_id,
            query=query,
            actor_id=actor_id,
            guard_checked=guard_checked,
        )
        # The common handler must transfer the still-active lease, not release
        # it and make the music handler acquire/count the same request again.
        state = guard._users[actor_id]
        assert state.in_flight == 1
        assert guard_checked is True
        assert "text" not in state.requests
        assert len(state.requests["music"]) == 1
        guard.release(actor_id)

    bot = FakeBot()
    common.process_ai_message(
        bot,
        FakeAIService(),
        chat_id=-100123,
        user_text="найди песню по словам",
        on_music_search=start_music_search,
        request_guard=guard,
        actor_id=12345,
        actor_name="Alice",
    )

    assert callback_args == {
        "chat_id": -100123,
        "query": "song clue",
        "actor_id": 12345,
        "guard_checked": True,
    }

    # Only one Telegram message was counted. A second request is still within
    # the configured two-requests-per-minute allowance.
    next_decision = guard.try_acquire(12345, content_length=1)
    assert next_decision.allowed
    guard.release(12345)
    assert bot.sent == []

def test_anonymous_music_search_keeps_anonymous_owner_and_uses_chat_guard_key(monkeypatch):
    guard = RequestGuard(
        requests_per_minute=2,
        min_interval_seconds=0,
        max_concurrent_per_user=1,
        max_concurrent_global=2,
    )
    callback_args = {}

    class FakeAIService:
        def generate(self, **kwargs):
            assert kwargs["actor_id"] is None
            return SimpleNamespace(
                action="music_search",
                query="anonymous song",
                role="music_downloader",
                text=None,
            )

    class FakeMetrics:
        def record_request(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(
        common,
        "start_context_thread",
        lambda *_args, **_kwargs: FakeThread(),
    )
    monkeypatch.setattr(common, "set_current_user", lambda *_args: object())
    monkeypatch.setattr(common, "reset_current_user", lambda *_args: None)
    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())

    def start_music_search(
        chat_id,
        query,
        *,
        actor_id=None,
        guard_checked=False,
    ):
        callback_args.update(
            chat_id=chat_id,
            query=query,
            actor_id=actor_id,
            guard_checked=guard_checked,
        )
        state = guard._users[abs(chat_id)]
        assert state.in_flight == 1
        assert guard_checked is True

    common.process_ai_message(
        FakeBot(),
        FakeAIService(),
        chat_id=-100123,
        user_text="найди песню",
        on_music_search=start_music_search,
        request_guard=guard,
        actor_id=None,
    )

    assert callback_args == {
        "chat_id": -100123,
        "query": "anonymous song",
        "actor_id": None,
        "guard_checked": True,
    }
    assert guard._users[100123].in_flight == 1
    guard.release(100123)
    assert guard._users[100123].in_flight == 0


def test_music_reclassification_warning_is_sent_once_after_handler_start(monkeypatch):
    events = []

    class FakeAIService:
        def generate(self, **_kwargs):
            return SimpleNamespace(
                action="music_search",
                query="song clue",
                role="music_downloader",
                text=None,
            )

    class FakeMetrics:
        def record_request(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(common, "start_context_thread", lambda *_args, **_kwargs: FakeThread())
    monkeypatch.setattr(common, "set_current_user", lambda *_args: object())
    monkeypatch.setattr(common, "reset_current_user", lambda *_args: None)
    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())

    guard = RequestGuard(
        request_limits={"text": 5, "music": 3},
        warning_thresholds={"text": 5, "music": 1},
        min_interval_seconds=0,
        on_limit_warning=lambda _user, category, *_args: events.append(
            ("warning", category)
        ),
    )

    def start_music_search(
        _chat_id,
        _query,
        *,
        actor_id=None,
        guard_checked=False,
    ):
        assert actor_id == 123
        assert guard_checked is True
        events.append(("handler_started", None))
        guard.release(123)

    common.process_ai_message(
        FakeBot(),
        FakeAIService(),
        chat_id=456,
        user_text="найди песню",
        on_music_search=start_music_search,
        request_guard=guard,
        actor_id=123,
    )

    assert events == [
        ("handler_started", None),
        ("warning", "music"),
    ]


def test_request_guard_is_released_when_typing_thread_cannot_start(monkeypatch):
    guard = RequestGuard(min_interval_seconds=0)
    bot = FakeBot()

    class FakeMetrics:
        def record_request(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(
        common,
        "start_context_thread",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("thread creation failed")
        ),
    )
    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())

    class UnusedAIService:
        def generate(self, **_kwargs):
            raise AssertionError("AI generation must not start")

    common.process_ai_message(
        bot,
        UnusedAIService(),
        chat_id=123,
        user_text="Привет",
        request_guard=guard,
        actor_id=123,
    )

    assert guard._users[123].in_flight == 0
    assert guard._global_in_flight == 0
    assert bot.sent
    assert bot.sent[-1][1] == "Не получилось обработать запрос. Попробуй немного позже."

def test_transferred_music_lease_is_not_released_twice_after_callback_error(monkeypatch):
    guard = RequestGuard(
        min_interval_seconds=0,
        max_concurrent_per_user=2,
        max_concurrent_global=3,
    )
    background = guard.try_acquire(123, count_request=False)
    assert background.allowed

    class FakeAIService:
        def generate(self, **_kwargs):
            return SimpleNamespace(
                action="music_search",
                query="song clue",
                role="music_downloader",
                text=None,
            )

    class FakeMetrics:
        def record_request(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(
        common,
        "start_context_thread",
        lambda *_args, **_kwargs: FakeThread(),
    )
    monkeypatch.setattr(common, "set_current_user", lambda *_args: object())
    monkeypatch.setattr(common, "reset_current_user", lambda *_args: None)
    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())

    def music_handler(_chat_id, _query, *, actor_id=None, guard_checked=False):
        assert guard_checked is True
        assert actor_id == 123
        # The receiving handler releases its transferred reservation before
        # raising. The caller must not release the same lease a second time.
        guard.release(123)
        raise RuntimeError("music setup failed after lease release")

    common.process_ai_message(
        FakeBot(),
        FakeAIService(),
        chat_id=123,
        user_text="найди песню",
        on_music_search=music_handler,
        request_guard=guard,
        actor_id=123,
    )

    assert guard._users[123].in_flight == 1
    guard.release(123)
    assert guard._global_in_flight == 0




def test_log_incoming_includes_text_and_keeps_multiline_message_on_one_log_line(monkeypatch):
    recorded_users = []

    class FakeMetrics:
        def record_user_request(self, user_id):
            recorded_users.append(user_id)

    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())
    message = SimpleNamespace(
        from_user=SimpleNamespace(
            id=123,
            first_name="Alice",
            last_name=None,
            username="alice",
        ),
        message_id=42,
        date=None,
        text="Привет, Neurovia!\nКак дела?",
        caption=None,
        sticker=None,
    )

    event = common.log_incoming(message)

    assert event.startswith('IN | chat=unknown | user_id=123 | msg=42 | type=text | text="Привет, Neurovia!')
    assert "@alice" not in event
    assert "\\nКак дела?\"" in event
    assert chr(10) not in event
    assert recorded_users == [123]


def test_log_incoming_uses_media_caption_and_sticker_emoji(monkeypatch):
    class FakeMetrics:
        def record_user_request(self, _user_id):
            return None

    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())
    user = SimpleNamespace(id=456, first_name="Bob", last_name=None, username=None)

    photo_message = SimpleNamespace(
        from_user=user,
        message_id=43,
        date=None,
        text=None,
        caption="Что изображено?",
        sticker=None,
    )
    sticker_message = SimpleNamespace(
        from_user=user,
        message_id=44,
        date=None,
        text=None,
        caption=None,
        sticker=SimpleNamespace(emoji="😀"),
    )

    assert 'type=photo | text="Что изображено?"' in common.log_incoming(photo_message, "фото")
    assert 'type=sticker | text="😀"' in common.log_incoming(sticker_message, "стикер")


def test_process_ai_message_logs_full_ai_reply_to_user_log(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="ai.flow")
    user_log_records = []

    class FakeAIService:
        def generate(self, **_kwargs):
            return SimpleNamespace(
                action="reply",
                query=None,
                role="friend",
                text="Полный ответ Neurovia.",
            )

    class FakeMetrics:
        def record_request(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(
        common,
        "start_context_thread",
        lambda *_args, **_kwargs: FakeThread(),
    )
    monkeypatch.setattr(common, "set_current_user", lambda *_args: object())
    monkeypatch.setattr(common, "reset_current_user", lambda *_args: None)
    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())
    monkeypatch.setattr(
        common,
        "_send_ai_text",
        lambda *_args, **_kwargs: [SimpleNamespace(message_id=321)],
    )
    monkeypatch.setattr(
        common.user_logger,
        "info",
        lambda *args, **_kwargs: user_log_records.append(args),
    )

    common.process_ai_message(
        FakeBot(),
        FakeAIService(),
        chat_id=123,
        user_text="Привет",
        actor_id=123,
        actor_name="Alice",
    )

    assert len(user_log_records) == 1
    event = user_log_records[0]
    assert event[0] == (
        "OUT | chat=%s | user_id=%s | role=%s | msg=%s | parts=%s | latency_ms=%s | text=%s"
    )
    assert event[1:6] == (123, 123, "friend", "321", 1)
    assert isinstance(event[6], int) and event[6] >= 0
    assert event[7] == '"Полный ответ Neurovia."'

    completed = [
        record for record in caplog.records
        if record.name == "ai.flow" and record.getMessage().startswith("request.completed")
    ]
    assert len(completed) == 1
    assert completed[0].levelname == "INFO"
    assert "status=success" in completed[0].getMessage()



def test_log_incoming_can_override_voice_text_without_using_username(monkeypatch):
    class FakeMetrics:
        def record_user_request(self, _user_id):
            return None

    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=987, username="private_username"),
        chat=SimpleNamespace(id=123),
        message_id=456,
        date=None,
        text=None,
        caption=None,
        voice=SimpleNamespace(duration=4),
    )

    event = common.log_incoming(
        message,
        "голосовое сообщение",
        message_content_override="Распознанная речь",
    )

    assert event == (
        'IN | chat=123 | user_id=987 | msg=456 | type=voice | '
        'text="Распознанная речь"'
    )
    assert "private_username" not in event


def test_log_incoming_uses_unknown_for_missing_or_invalid_user_id(monkeypatch):
    class FakeMetrics:
        def record_user_request(self, *_args):
            raise AssertionError("invalid sender must not be counted")

    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=None, username="must_not_be_logged"),
        chat=SimpleNamespace(id=123),
        message_id=457,
        date=None,
        text="hello",
    )

    event = common.log_incoming(message)

    assert "user_id=unknown" in event
    assert "must_not_be_logged" not in event



def test_log_incoming_normalizes_empty_voice_override_to_missing_text(monkeypatch):
    class FakeMetrics:
        def record_user_request(self, _user_id):
            return None

    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=987, username="private_username"),
        chat=SimpleNamespace(id=123),
        message_id=458,
        date=None,
        text=None,
        voice=SimpleNamespace(duration=4),
    )

    event = common.log_incoming(
        message,
        "голосовое сообщение",
        message_content_override="",
    )

    assert event == "IN | chat=123 | user_id=987 | msg=458 | type=voice | text=-"



def test_process_ai_message_does_not_send_duplicate_fallback_after_delivery_failure(monkeypatch):
    from presentation.telegram_delivery import TelegramDeliveryError

    statuses = []

    class FakeAIService:
        def generate(self, **_kwargs):
            return SimpleNamespace(
                action="reply",
                query=None,
                role="friend",
                text="Длинный ответ",
            )

    class FakeMetrics:
        def record_request(self, status, *_args, **_kwargs):
            statuses.append(status)

    monkeypatch.setattr(
        common,
        "start_context_thread",
        lambda *_args, **_kwargs: FakeThread(),
    )
    monkeypatch.setattr(common, "set_current_user", lambda *_args: object())
    monkeypatch.setattr(common, "reset_current_user", lambda *_args: None)
    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())
    monkeypatch.setattr(
        common,
        "_send_ai_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            TelegramDeliveryError("delivery failed")
        ),
    )

    bot = FakeBot()
    common.process_ai_message(
        bot,
        FakeAIService(),
        chat_id=123,
        user_text="Привет",
        actor_id=123,
    )

    assert bot.sent == []
    assert statuses == ["delivery_failed"]


def test_groq_chat_quota_failure_uses_neutral_reply_and_user_error_log(monkeypatch):
    from storage.sqlite_groq_quota import GroqQuotaExceeded

    user_errors = []
    monkeypatch.setattr(common, "start_context_thread", lambda *_args, **_kwargs: FakeThread())
    monkeypatch.setattr(common, "set_current_user", lambda *_args: object())
    monkeypatch.setattr(common, "reset_current_user", lambda *_args: None)

    class FakeMetrics:
        def record_request(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())
    monkeypatch.setattr(
        common.user_logger,
        "error",
        lambda event, *args: user_errors.append(event % args if args else event),
    )

    class QuotaAIService:
        def generate(self, **_kwargs):
            raise GroqQuotaExceeded("openai/gpt-oss-120b", "tokens_per_minute", 60)

    bot = FakeBot()
    common.process_ai_message(
        bot,
        QuotaAIService(),
        chat_id=321,
        user_text="продолжи",
        actor_id=654,
    )

    assert bot.sent[-1][1].startswith("Нейросеть временно перегружена.")
    assert "через 60 сек." in bot.sent[-1][1]
    assert "tokens_per_minute" not in bot.sent[-1][1]
    assert user_errors == [
        "ERROR | chat=321 | user_id=654 | reason=ai_quota_exceeded"
    ]


def test_ai_processing_failure_records_neutral_user_error(monkeypatch):
    user_errors = []
    monkeypatch.setattr(common, "start_context_thread", lambda *_args, **_kwargs: FakeThread())
    monkeypatch.setattr(common, "set_current_user", lambda *_args: object())
    monkeypatch.setattr(common, "reset_current_user", lambda *_args: None)

    class FakeMetrics:
        def record_request(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())
    monkeypatch.setattr(
        common.user_logger,
        "error",
        lambda event, *args: user_errors.append(event % args if args else event),
    )

    class BrokenAIService:
        def generate(self, **_kwargs):
            raise RuntimeError("private provider detail")

    bot = FakeBot()
    common.process_ai_message(
        bot,
        BrokenAIService(),
        chat_id=777,
        user_text="hello",
        actor_id=888,
    )

    assert bot.sent[-1][1] == "Не получилось обработать запрос. Попробуй немного позже."
    assert "private provider detail" not in bot.sent[-1][1]
    assert user_errors == [
        "ERROR | chat=777 | user_id=888 | reason=ai_processing_failed"
    ]



def test_process_ai_message_reuses_media_typing_status_without_starting_another_worker(monkeypatch):
    class FakeAIService:
        def generate(self, **_kwargs):
            return SimpleNamespace(action="reply", query=None, role="friend", text="Готово")

    class FakeMetrics:
        def record_request(self, *_args, **_kwargs):
            return None

    typing_status = object()
    monkeypatch.setattr(
        common,
        "start_context_thread",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("a second typing worker must not be started")
        ),
    )
    monkeypatch.setattr(common, "set_current_user", lambda *_args: object())
    monkeypatch.setattr(common, "reset_current_user", lambda *_args: None)
    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())
    monkeypatch.setattr(
        common,
        "_send_ai_text",
        lambda *_args, **_kwargs: [SimpleNamespace(message_id=1)],
    )

    common.process_ai_message(
        FakeBot(),
        FakeAIService(),
        chat_id=123,
        user_text="Что на фото?",
        actor_id=456,
        typing_status=typing_status,
    )



def test_quota_notice_rounds_retry_seconds_up():
    from storage.sqlite_groq_quota import GroqQuotaExceeded

    bot = FakeBot()
    common.send_quota_notice(
        bot,
        457,
        GroqQuotaExceeded("chat-model", "tokens_per_minute", 2.1),
    )

    assert bot.sent[0][1] == (
        "Нейросеть временно перегружена. Попробуй ещё раз через 3 сек."
    )


def test_quota_notice_does_not_invent_retry_delay_when_unknown():
    from storage.sqlite_groq_quota import GroqQuotaExceeded

    bot = FakeBot()
    common.send_quota_notice(
        bot,
        456,
        GroqQuotaExceeded("chat-model", "provider_rate_limit", None),
    )

    assert len(bot.sent) == 1
    assert bot.sent[0][1] == (
        "Нейросеть временно перегружена. Попробуй ещё раз немного позже."
    )
    assert "через" not in bot.sent[0][1]


def test_daily_chat_quota_notice_explains_temporary_bot_unavailability(monkeypatch):
    from storage.sqlite_groq_quota import GroqQuotaExceeded

    monkeypatch.setattr(common, "_quota_notice_times", {})
    bot = FakeBot()
    common.send_quota_notice(
        bot,
        456,
        GroqQuotaExceeded("chat-model", "tokens_per_day", 3600),
    )

    assert len(bot.sent) == 1
    assert "Neurovia временно недоступна" in bot.sent[0][1]
    assert "дневная квота ИИ исчерпана" in bot.sent[0][1]


def test_quota_user_notice_is_throttled_per_chat_and_feature(monkeypatch):
    from storage.sqlite_groq_quota import GroqQuotaExceeded

    bot = FakeBot()
    error = GroqQuotaExceeded("whisper", "audio_seconds_per_day", 3600)
    common.send_quota_notice(bot, 789, error, feature="voice")
    common.send_quota_notice(bot, 789, error, feature="voice")
    common.send_quota_notice(bot, 789, error, feature="photo")

    assert len(bot.sent) == 2
    assert "голосовых" in bot.sent[0][1]
    assert "фотографий" in bot.sent[1][1]



def test_quota_notice_throttle_isolated_between_group_members():
    from storage.sqlite_groq_quota import GroqQuotaExceeded

    bot = FakeBot()
    error = GroqQuotaExceeded("chat-model", "tokens_per_day", 3600)
    common.send_quota_notice(bot, -100500, error, actor_id=101)
    common.send_quota_notice(bot, -100500, error, actor_id=202)

    assert len(bot.sent) == 2


def test_text_limit_warning_is_sent_only_after_successful_ai_delivery(monkeypatch):
    events = []

    class OrderedBot(FakeBot):
        def send_message(self, chat_id, text, **kwargs):
            events.append(("message", text))
            super().send_message(chat_id, text, **kwargs)
            return SimpleNamespace(message_id=len(self.sent))

    class FakeMetrics:
        def record_request(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(common, "start_context_thread", lambda *_args, **_kwargs: FakeThread())
    monkeypatch.setattr(common, "set_current_user", lambda *_args: object())
    monkeypatch.setattr(common, "reset_current_user", lambda *_args: None)
    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())

    guard = RequestGuard(
        request_limits={"text": 1},
        warning_thresholds={"text": 1},
        min_interval_seconds=0,
        on_limit_warning=lambda *_args: events.append(("warning", "limit")),
    )
    bot = OrderedBot()

    common.process_ai_message(
        bot,
        SimpleNamespace(generate=lambda **_kwargs: SimpleNamespace(
            action="reply", text="Готовый ответ", role="assistant"
        )),
        chat_id=456,
        user_text="Привет",
        request_guard=guard,
        actor_id=123,
    )

    assert events[0] == ("message", "Готовый ответ")
    assert events[1] == ("warning", "limit")


def test_failed_ai_processing_does_not_send_category_warning(monkeypatch):
    warnings = []

    class FakeMetrics:
        def record_request(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(common, "start_context_thread", lambda *_args, **_kwargs: FakeThread())
    monkeypatch.setattr(common, "set_current_user", lambda *_args: object())
    monkeypatch.setattr(common, "reset_current_user", lambda *_args: None)
    monkeypatch.setattr(common, "get_runtime_metrics", lambda: FakeMetrics())

    guard = RequestGuard(
        request_limits={"text": 1},
        warning_thresholds={"text": 1},
        min_interval_seconds=0,
        on_limit_warning=lambda *_args: warnings.append(True),
    )
    bot = FakeBot()

    def fail_generation(**_kwargs):
        raise RuntimeError("AI unavailable")

    common.process_ai_message(
        bot,
        SimpleNamespace(generate=fail_generation),
        chat_id=456,
        user_text="Привет",
        request_guard=guard,
        actor_id=123,
    )

    assert bot.sent[-1][1] == "Не получилось обработать запрос. Попробуй немного позже."
    assert warnings == []



def test_typing_workers_are_bounded_when_telegram_action_stalls(monkeypatch):
    import threading

    entered = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(common, "_typing_worker_slots", threading.BoundedSemaphore(1))

    class BlockingBot:
        def send_chat_action(self, _chat_id, _action):
            entered.set()
            assert release.wait(timeout=2)

    first_stop = threading.Event()
    first = common._start_typing_worker(BlockingBot(), 123, first_stop)
    assert first is not None
    assert entered.wait(timeout=1)

    second = common._start_typing_worker(BlockingBot(), 456, threading.Event())
    assert second is None

    first_stop.set()
    release.set()
    first.join(timeout=1)
    assert not first.is_alive()

    third_stop = threading.Event()
    third = common._start_typing_worker(BlockingBot(), 789, third_stop)
    assert third is not None
    third_stop.set()
    third.join(timeout=1)
    assert not third.is_alive()


def test_ai_metrics_normalize_chat_and_sticker_feature_names(monkeypatch):
    """Daily product reports use stable public feature categories."""
    recorded = []

    class FakeMetrics:
        def record_request(self, status, user_id, *, feature=None):
            recorded.append((status, user_id, feature))

    class InvalidAIService:
        def generate(self, **_kwargs):
            return SimpleNamespace(action="unsupported", text=None, role=None)

    monkeypatch.setattr(
        common,
        "start_context_thread",
        lambda *_args, **_kwargs: FakeThread(),
    )
    monkeypatch.setattr(common, "set_current_user", lambda *_args: object())
    monkeypatch.setattr(common, "reset_current_user", lambda *_args: None)
    monkeypatch.setattr(
        common,
        "get_runtime_metrics",
        lambda: FakeMetrics(),
    )

    for request_type in ("text", "sticker"):
        common.process_ai_message(
            FakeBot(),
            InvalidAIService(),
            chat_id=123,
            user_text="test",
            actor_id=456,
            request_type=request_type,
        )

    assert [item[2] for item in recorded] == ["chat", "photo"]


def test_send_ai_text_restores_reply_keyboard_only_in_private_chats(monkeypatch):
    private_keyboard = object()
    delivered = []

    class Renderer:
        def __init__(self, _bot):
            pass

        def send(self, chat_id, text, **kwargs):
            delivered.append((chat_id, text, kwargs))
            return []

    monkeypatch.setattr(common, "MessageRenderer", Renderer)
    monkeypatch.setattr(
        common,
        "build_main_keyboard",
        lambda chat_id: private_keyboard if chat_id > 0 else object(),
    )

    common._send_ai_text(object(), 123, "private answer")
    common._send_ai_text(object(), -100123, "group answer")

    assert delivered[0][2]["reply_markup"] is private_keyboard
    assert delivered[1][2]["reply_markup"] is None

    custom_keyboard = object()
    common._send_ai_text(
        object(),
        123,
        "custom keyboard answer",
        reply_markup=custom_keyboard,
    )
    assert delivered[2][2]["reply_markup"] is custom_keyboard
