import logging
import re
from contextvars import Context
import threading
from types import SimpleNamespace

from core.request_context import (
    RequestContextFilter,
    chat_id_var,
    request_started_var,
    request_context,
    set_session_id,
    session_id_var,
    start_context_thread,
    trace_id_var,
    user_id_var,
    wrap_bot_handler_registration,
    set_update_admission_handler,
    set_update_pre_admission_handler,
    mark_request_rejected,
)


def make_message(text="/status", content_type="text"):
    return SimpleNamespace(
        chat=SimpleNamespace(id=123),
        from_user=SimpleNamespace(id=456),
        text=text,
        content_type=content_type,
    )


def test_request_context_sets_and_resets_identifiers():
    with request_context(make_message()):
        assert re.fullmatch(r"[0-9a-f]{8}", trace_id_var.get())
        assert chat_id_var.get() == "123"
        assert user_id_var.get() == "456"
        assert isinstance(request_started_var.get(), float)
    assert request_started_var.get() is None
    assert trace_id_var.get() == "-"
    assert chat_id_var.get() == "-"
    assert user_id_var.get() == "-"


def test_logging_filter_adds_default_context():
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "hello", (), None)
    Context().run(RequestContextFilter().filter, record)
    assert record.trace_id == "-"
    assert record.chat_id == "-"
    assert record.user_id == "-"
    assert record.session_id == "-"


def test_bot_handler_wrapper_creates_context_inside_callback():
    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)
    observed = []

    @bot.message_handler()
    def handle(message):
        observed.append((trace_id_var.get(), chat_id_var.get()))

    bot.registered_callback(make_message())
    assert re.fullmatch(r"[0-9a-f]{8}", observed[0][0])
    assert observed[0][1] == "123"
    assert trace_id_var.get() == "-"



def test_update_admission_hook_can_stop_handler_before_processing():
    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)
    called = []
    set_update_admission_handler(lambda update: False)
    try:
        @bot.message_handler()
        def handle(_message):
            called.append(True)

        assert bot.registered_callback(make_message()) is None
        assert called == []
    finally:
        set_update_admission_handler(None)


def test_stacked_handler_decorators_run_admission_only_once():
    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)
    admission_calls = []
    handled = []
    set_update_admission_handler(lambda update: admission_calls.append(update) or True)
    try:
        @bot.message_handler()
        @bot.message_handler()
        def handle(_message):
            handled.append(True)

        handle(make_message())
    finally:
        set_update_admission_handler(None)

    assert len(admission_calls) == 1
    assert handled == [True]


def test_rejected_request_is_logged_as_received_but_not_dispatched(caplog):
    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)
    set_update_admission_handler(lambda update: True)
    try:
        @bot.message_handler()
        def handle(_message):
            mark_request_rejected()

        with caplog.at_level(logging.INFO, logger="telegram.in"):
            bot.registered_callback(make_message())
    finally:
        set_update_admission_handler(None)

    messages = [record.getMessage() for record in caplog.records if record.name == "telegram.in"]
    assert any("update.received" in message for message in messages)
    assert any("handler.started" in message for message in messages)
    assert not any("update.dispatched" in message for message in messages)
    assert not any("handler.completed" in message for message in messages)


def test_accepted_request_logs_dispatch_after_handler_returns(caplog):
    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)

    @bot.message_handler()
    def handle(_message):
        return None

    with caplog.at_level(logging.INFO, logger="telegram.in"):
        bot.registered_callback(make_message())

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "telegram.in"
    ]
    started_index = next(i for i, message in enumerate(messages) if "handler.started" in message)
    dispatched_index = next(i for i, message in enumerate(messages) if "update.dispatched" in message)
    completed_index = next(i for i, message in enumerate(messages) if "handler.completed" in message)
    assert started_index < dispatched_index < completed_index


def test_context_is_copied_to_background_thread():
    observed = []
    finished = threading.Event()

    with request_context(make_message()):
        expected_trace = trace_id_var.get()
        set_session_id("music-42")

        def worker():
            observed.append((trace_id_var.get(), chat_id_var.get(), user_id_var.get(), session_id_var.get()))
            finished.set()

        start_context_thread(worker, name="request-context-test")
        assert finished.wait(timeout=2)

    assert observed == [(expected_trace, "123", "456", "music-42")]
    assert trace_id_var.get() == "-"

def test_update_preview_never_logs_message_body(caplog):
    from core.request_context import _get_update_preview

    message = make_message("my private message body")
    assert _get_update_preview(message) == "content_type=text"
    message.text = "/security_status private-argument"
    assert _get_update_preview(message) == "/security_status"


def test_update_received_log_includes_input_length_without_message_body(caplog):
    from core.request_context import wrap_bot_handler_registration

    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)

    @bot.message_handler()
    def handle(_message):
        return None

    message = make_message("private body")
    with caplog.at_level(logging.INFO, logger="telegram.in"):
        bot.registered_callback(message)

    event = next(record.getMessage() for record in caplog.records if record.name == "telegram.in")
    assert "update.received | type=SimpleNamespace content_type=text input_len=12" in event
    assert "private body" not in event


def test_incoming_event_log_includes_message_text_and_media_caption():
    from handlers.common import log_incoming

    sender = SimpleNamespace(
        id=456,
        first_name="Test",
        last_name=None,
        username="tester",
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=123),
        from_user=sender,
        message_id=789,
        date=None,
        text="message text for user log",
        caption=None,
        sticker=None,
    )

    rendered_text = log_incoming(message)

    assert "message text for user log" in rendered_text
    assert "msg=789" in rendered_text

    # Telegram media updates carry the caption instead of message.text.
    message.message_id = 790
    message.text = None
    message.caption = "media caption for user log"

    rendered_caption = log_incoming(message, "фото")

    assert "media caption for user log" in rendered_caption
    assert "msg=790" in rendered_caption


def test_deferred_actions_are_discarded_when_handler_raises():
    from core.request_context import defer_until_after_handler

    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)
    delivered = []

    @bot.message_handler()
    def handle(_message):
        defer_until_after_handler(lambda: delivered.append("warning"))
        raise RuntimeError("handler failed")

    try:
        bot.registered_callback(make_message())
    except RuntimeError:
        pass
    else:
        raise AssertionError("handler exception should propagate")

    assert delivered == []


def test_deferred_actions_are_discarded_when_admission_rejects():
    from core.request_context import defer_until_after_handler

    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)
    delivered = []

    def reject_after_queueing(_update):
        defer_until_after_handler(lambda: delivered.append("warning"))
        return False

    set_update_admission_handler(reject_after_queueing)
    try:
        @bot.message_handler()
        def handle(_message):
            raise AssertionError("rejected update must not reach handler")

        assert bot.registered_callback(make_message()) is None
    finally:
        set_update_admission_handler(None)

    assert delivered == []


def test_deferred_actions_are_discarded_after_handler_marks_request_rejected():
    from core.request_context import defer_until_after_handler

    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)
    delivered = []
    set_update_admission_handler(lambda _update: True)
    try:
        @bot.message_handler()
        def handle(_message):
            defer_until_after_handler(lambda: delivered.append("warning"))
            mark_request_rejected()

        bot.registered_callback(make_message())
    finally:
        set_update_admission_handler(None)

    assert delivered == []



def test_rejected_handler_keeps_only_deferred_actions_marked_for_preservation():
    from core.request_context import defer_until_after_handler

    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)
    delivered = []
    set_update_admission_handler(lambda _update: True)
    try:
        @bot.message_handler()
        def handle(_message):
            defer_until_after_handler(
                lambda: delivered.append("overall"),
                preserve_on_rejection=True,
            )
            defer_until_after_handler(lambda: delivered.append("category"))
            mark_request_rejected()

        bot.registered_callback(make_message())
    finally:
        set_update_admission_handler(None)

    assert delivered == ["overall"]


def test_command_for_another_bot_is_rejected_before_admission(monkeypatch):
    import core.request_context as request_context_module

    monkeypatch.setattr(
        request_context_module,
        "get_bot_identity",
        lambda: SimpleNamespace(username="NEUROVIA_bot"),
    )

    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)
    admission_calls = []
    handled = []
    set_update_admission_handler(
        lambda update: admission_calls.append(update) or True
    )
    set_update_pre_admission_handler(None)
    try:
        @bot.message_handler()
        def handle(_message):
            handled.append(True)

        assert bot.registered_callback(make_message("/start@OtherBot")) is None
        assert admission_calls == []
        assert handled == []
    finally:
        set_update_admission_handler(None)
        set_update_pre_admission_handler(None)


def test_command_for_current_bot_passes_case_insensitive_username_check(monkeypatch):
    import core.request_context as request_context_module

    monkeypatch.setattr(
        request_context_module,
        "get_bot_identity",
        lambda: SimpleNamespace(username="NEUROVIA_bot"),
    )

    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)
    admission_calls = []
    handled = []
    set_update_admission_handler(
        lambda update: admission_calls.append(update) or True
    )
    set_update_pre_admission_handler(None)
    try:
        @bot.message_handler()
        def handle(_message):
            handled.append(True)

        bot.registered_callback(make_message("/start@neurovia_BOT"))
    finally:
        set_update_admission_handler(None)
        set_update_pre_admission_handler(None)

    assert len(admission_calls) == 1
    assert handled == [True]


def test_pre_admission_filter_runs_before_subscription_and_moderation():
    class FakeBot:
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback
            return decorator

    bot = FakeBot()
    wrap_bot_handler_registration(bot)
    order = []
    set_update_pre_admission_handler(
        lambda _update: order.append("pre_admission") or False
    )
    set_update_admission_handler(
        lambda _update: order.append("admission") or True
    )
    try:
        @bot.message_handler()
        def handle(_message):
            order.append("handler")

        assert bot.registered_callback(make_message("обычный текст")) is None
    finally:
        set_update_pre_admission_handler(None)
        set_update_admission_handler(None)

    assert order == ["pre_admission"]
