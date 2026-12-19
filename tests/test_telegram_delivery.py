from types import SimpleNamespace

from presentation import telegram_delivery
from presentation.telegram_delivery import (
    DELIVERY_FALLBACK,
    install_message_safety,
    safe_answer_callback_query,
)


class FakeBot:
    def __init__(self, *, fail_send_at=None):
        self.calls = []
        self.edits = []
        self.fail_send_at = fail_send_at

    def send_message(self, chat_id, text, *args, **kwargs):
        if self.fail_send_at == len(self.calls) + 1:
            self.calls.append((chat_id, text, kwargs))
            raise RuntimeError("simulated Telegram failure")
        message = SimpleNamespace(message_id=len(self.calls) + 1)
        self.calls.append((chat_id, text, kwargs))
        return message

    def reply_to(self, message, text, **kwargs):
        return self.send_message(message.chat.id, text, **kwargs)

    def edit_message_text(self, text, *args, **kwargs):
        self.edits.append((text, args, kwargs))
        return True


def test_send_message_keeps_exact_telegram_limit_in_one_message():
    bot = FakeBot()
    install_message_safety(bot)

    sent = bot.send_message(123, "x" * 4096)

    assert sent.message_id == 1
    assert len(bot.calls) == 1
    assert len(bot.calls[0][1]) == 4096


def test_send_message_splits_4097_characters_and_keeps_keyboard_on_last_part():
    bot = FakeBot()
    install_message_safety(bot)
    keyboard = object()

    first = bot.send_message(
        123,
        "x" * 4097,
        reply_markup=keyboard,
    )

    assert first.message_id == 1
    assert len(bot.calls) == 2
    assert all(len(call[1]) <= 4096 for call in bot.calls)
    assert bot.calls[0][2]["reply_markup"] is None
    assert bot.calls[1][2]["reply_markup"] is keyboard
    assert "".join(call[1] for call in bot.calls) == "x" * 4097


def test_split_does_not_break_emoji_zwj_sequence():
    bot = FakeBot()
    install_message_safety(bot)
    text = "x" * 4095 + "👩‍💻" + "y"

    bot.send_message(123, text)

    assert len(bot.calls) == 2
    assert bot.calls[0][1] == "x" * 4095
    assert bot.calls[1][1] == "👩‍💻y"


def test_html_chunks_have_balanced_tags_and_respect_visible_length():
    bot = FakeBot()
    install_message_safety(bot)
    text = "<b>" + ("слово " * 900) + "</b>"

    bot.send_message(123, text, parse_mode="HTML")

    assert len(bot.calls) > 1
    for _chat_id, chunk, _kwargs in bot.calls:
        assert chunk.startswith("<b>")
        assert chunk.endswith("</b>")
        visible = chunk.removeprefix("<b>").removesuffix("</b>")
        assert len(visible.encode("utf-16-le")) // 2 <= 4096


def test_edit_message_text_edits_first_part_and_sends_remainder_with_keyboard():
    bot = FakeBot()
    install_message_safety(bot)
    keyboard = object()

    result = bot.edit_message_text(
        "x" * 4097,
        chat_id=123,
        message_id=456,
        reply_markup=keyboard,
    )

    assert result is True
    assert len(bot.edits) == 1
    assert len(bot.edits[0][0]) == 4096
    assert bot.edits[0][2]["reply_markup"] is None
    assert len(bot.calls) == 1
    assert bot.calls[0][1] == "x"
    assert bot.calls[0][2]["reply_markup"] is keyboard


def test_failed_delivery_sends_neutral_fallback_and_records_neutral_user_error(caplog, monkeypatch):
    bot = FakeBot(fail_send_at=1)
    install_message_safety(bot)

    user_events = []
    monkeypatch.setattr(
        telegram_delivery.user_logger,
        "error",
        lambda *args: user_events.append(args),
    )
    fallback = bot.send_message(123, "Ответ")

    assert len(bot.calls) == 2
    assert bot.calls[1][1] == DELIVERY_FALLBACK
    assert fallback._neurovia_delivery_failed is True
    assert "simulated Telegram failure" not in bot.calls[1][1]
    assert any(
        record.name == "telegram.out"
        and "telegram.delivery.send_failed" in record.getMessage()
        for record in caplog.records
    )
    assert user_events == [
        (
            "ERROR | chat=%s | user_id=%s | event=outgoing_delivery_failed",
            123,
            "-",
        )
    ]


def test_reply_to_uses_the_same_shared_splitter():
    bot = FakeBot()
    install_message_safety(bot)
    message = SimpleNamespace(chat=SimpleNamespace(id=456))

    bot.reply_to(message, "x" * 4097)

    assert len(bot.calls) == 2
    assert bot.calls[0][0] == 456
    assert bot.calls[1][0] == 456



def test_html_split_reopens_nested_formatting_and_link_entities():
    bot = FakeBot()
    install_message_safety(bot)
    opening = '<b><a href="https://example.com">'
    closing = "</a></b>"

    bot.send_message(123, opening + ("слово " * 900) + closing, parse_mode="HTML")

    assert len(bot.calls) > 1
    for _chat_id, chunk, _kwargs in bot.calls:
        assert chunk.startswith(opening)
        assert chunk.endswith(closing)


def test_partial_delivery_failure_sends_one_fallback_and_stops_remaining_parts():
    bot = FakeBot(fail_send_at=2)
    install_message_safety(bot)

    fallback = bot.send_message(123, "x" * 8193)

    assert len(bot.calls) == 3
    assert len(bot.calls[0][1]) == 4096
    assert len(bot.calls[1][1]) == 4096
    assert bot.calls[2][1] == DELIVERY_FALLBACK
    assert fallback._neurovia_delivery_failed is True



def test_failed_edit_returns_fallback_message_for_chat_edit():
    class FailedEditBot(FakeBot):
        def edit_message_text(self, text, *args, **kwargs):
            self.edits.append((text, args, kwargs))
            raise RuntimeError("simulated edit failure")

    bot = FailedEditBot()
    install_message_safety(bot)

    result = bot.edit_message_text(
        "Updated status",
        chat_id=123,
        message_id=456,
    )

    assert result._neurovia_delivery_failed is True
    assert bot.calls[0][1] == DELIVERY_FALLBACK



def test_unchanged_edit_is_a_benign_noop_without_fallback():
    class UnchangedEditBot(FakeBot):
        def edit_message_text(self, text, *args, **kwargs):
            raise RuntimeError("Bad Request: message is not modified")

    bot = UnchangedEditBot()
    install_message_safety(bot)

    result = bot.edit_message_text(
        "Same status",
        chat_id=123,
        message_id=456,
    )

    assert result is False
    assert bot.calls == []

def test_send_message_corrects_current_update_message_id_used_as_chat_id():
    from core.request_context import request_context

    bot = FakeBot()
    install_message_safety(bot)
    update = SimpleNamespace(
        chat=SimpleNamespace(id=2021352821),
        from_user=SimpleNamespace(id=2021352821),
        message_id=2471,
    )

    with request_context(update):
        bot.send_message(2471, "Lyrics prompt")

    assert len(bot.calls) == 1
    assert bot.calls[0][0] == 2021352821
    assert bot.calls[0][1] == "Lyrics prompt"


def test_split_messages_are_spaced_by_a_short_delay(monkeypatch):
    sleeps = []
    monkeypatch.setattr(telegram_delivery.time, "sleep", sleeps.append)
    bot = FakeBot()
    install_message_safety(bot)

    bot.send_message(123, "x" * 8193)

    assert len(bot.calls) == 3
    assert sleeps == [telegram_delivery.TELEGRAM_CHUNK_DELAY_SECONDS] * 2


def test_split_delivery_retries_429_on_a_later_chunk(monkeypatch):
    sleeps = []
    monkeypatch.setattr(telegram_delivery.time, "sleep", sleeps.append)

    class RateLimitedSecondChunkBot(FakeBot):
        def __init__(self):
            super().__init__()
            self.attempts = 0

        def send_message(self, chat_id, text, *args, **kwargs):
            self.attempts += 1
            if self.attempts == 2:
                error = RuntimeError("Too Many Requests")
                error.error_code = 429
                error.result_json = {"parameters": {"retry_after": 2}}
                raise error
            return super().send_message(chat_id, text, *args, **kwargs)

    bot = RateLimitedSecondChunkBot()
    install_message_safety(bot)

    bot.send_message(123, "x" * 8193)

    assert bot.attempts == 4
    assert len(bot.calls) == 3
    assert [len(call[1]) for call in bot.calls] == [4096, 4096, 1]
    assert all(call[1] != DELIVERY_FALLBACK for call in bot.calls)
    assert sleeps == [0.15, 2.0, 0.15]


def test_send_message_retries_telegram_429_using_retry_after(monkeypatch):
    sleeps = []
    monkeypatch.setattr(telegram_delivery.time, "sleep", sleeps.append)

    class RateLimitedBot(FakeBot):
        def __init__(self):
            super().__init__()
            self.attempts = 0

        def send_message(self, chat_id, text, *args, **kwargs):
            self.attempts += 1
            if self.attempts < 3:
                error = RuntimeError("Too Many Requests")
                error.error_code = 429
                error.result_json = {"parameters": {"retry_after": 2}}
                raise error
            return super().send_message(chat_id, text, *args, **kwargs)

    bot = RateLimitedBot()
    install_message_safety(bot)

    result = bot.send_message(123, "report chunk")

    assert result.message_id == 1
    assert bot.attempts == 3
    assert sleeps == [2.0, 2.0]
    assert len(bot.calls) == 1


def test_send_message_does_not_retry_ambiguous_transport_errors(monkeypatch):
    sleeps = []
    monkeypatch.setattr(telegram_delivery.time, "sleep", sleeps.append)
    bot = FakeBot(fail_send_at=1)
    install_message_safety(bot)

    result = bot.send_message(123, "message")

    assert result._neurovia_delivery_failed is True
    assert sleeps == []
    assert len(bot.calls) == 2


def test_safe_callback_acknowledgement_swallows_expired_query_only(caplog):
    caplog.set_level("DEBUG", logger="telegram.out")

    class ExpiredCallbackBot:
        def answer_callback_query(self, *_args, **_kwargs):
            raise RuntimeError(
                "Bad Request: query is too old and response timeout expired"
            )

    assert safe_answer_callback_query(ExpiredCallbackBot(), "expired-id") is False
    assert "expired_or_invalid_query" in caplog.text


def test_safe_callback_acknowledgement_logs_unexpected_errors(caplog):
    class BrokenCallbackBot:
        def answer_callback_query(self, *_args, **_kwargs):
            raise RuntimeError("Telegram is temporarily unavailable")

    assert safe_answer_callback_query(BrokenCallbackBot(), "callback-id") is False
    assert "telegram.callback.answer_failed" in caplog.text

def test_renderer_fallback_bypass_does_not_suppress_non_parse_delivery_fallback():
    bot = FakeBot(fail_send_at=1)
    install_message_safety(bot)

    result = bot.send_message(
        123,
        "Markdown text",
        parse_mode="MarkdownV2",
        _neurovia_skip_fallback=True,
    )

    assert result._neurovia_delivery_failed is True
    assert bot.calls[-1][1] == DELIVERY_FALLBACK




def test_transport_timeout_is_logged_without_traceback_or_exception_message(caplog):
    import requests

    class TimeoutBot(FakeBot):
        def send_message(self, chat_id, text, *args, **kwargs):
            if not self.calls:
                self.calls.append((chat_id, text, kwargs))
                raise requests.exceptions.ReadTimeout(
                    "HTTPSConnectionPool(host='api.telegram.org'): "
                    "proxy handshake timed out; sensitive-path-marker"
                )
            return super().send_message(chat_id, text, *args, **kwargs)

    bot = TimeoutBot()
    install_message_safety(bot)

    result = bot.send_message(123, "Ответ")

    assert result._neurovia_delivery_failed is True
    assert "telegram.delivery.send_failed" in caplog.text
    assert "error_type=ReadTimeout" in caplog.text
    assert "error_kind=network_timeout" in caplog.text
    assert "Traceback" not in caplog.text
    assert "sensitive-path-marker" not in caplog.text
    assert "File " not in caplog.text
    assert bot.calls[-1][1] == DELIVERY_FALLBACK


def test_failed_fallback_is_logged_without_traceback(caplog):
    class AlwaysFailBot(FakeBot):
        def send_message(self, chat_id, text, *args, **kwargs):
            self.calls.append((chat_id, text, kwargs))
            raise RuntimeError("private implementation detail")

    bot = AlwaysFailBot()
    install_message_safety(bot)

    result = bot.send_message(123, "Ответ")

    assert result is None
    assert "telegram.delivery.send_failed" in caplog.text
    assert "telegram.delivery.fallback_failed" in caplog.text
    assert "Traceback" not in caplog.text
    assert "private implementation detail" not in caplog.text
