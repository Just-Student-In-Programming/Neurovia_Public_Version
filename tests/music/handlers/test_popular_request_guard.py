from types import SimpleNamespace
from unittest.mock import MagicMock

from handlers.keyboards import POPULAR_BUTTON
from handlers.popular_handlers import register_popular_handlers


class FakeBot:
    def __init__(self):
        self.message_handlers = []
        self.callback_handlers = []
        self.sent = []
        self.on_next_send = None

    def message_handler(self, **kwargs):
        def decorator(function):
            self.message_handlers.append(function)
            return function
        return decorator

    def callback_query_handler(self, **kwargs):
        def decorator(function):
            self.callback_handlers.append(function)
            return function
        return decorator

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))
        callback = self.on_next_send
        self.on_next_send = None
        if callback is not None:
            callback()
        return SimpleNamespace(message_id=len(self.sent))

    def reply_to(self, message, text, **kwargs):
        self.sent.append((message.chat.id, text))


def test_artist_top10_search_is_rejected_by_request_guard():
    bot = FakeBot()
    guard = MagicMock()
    guard.try_acquire.return_value = SimpleNamespace(
        allowed=False,
        reason="rate_limit",
        retry_after=10.0,
    )
    artist_service = MagicMock()

    register_popular_handlers(
        bot,
        MagicMock(),
        artist_service=artist_service,
        request_guard=guard,
    )

    user = SimpleNamespace(id=12345, first_name="Test", last_name=None, username=None)
    chat = SimpleNamespace(id=900)
    open_message = SimpleNamespace(
        chat=chat,
        from_user=user,
        text=POPULAR_BUTTON,
        date=None,
        message_id=1,
    )
    bot.message_handlers[0](open_message)

    artist_message = SimpleNamespace(
        chat=chat,
        from_user=user,
        text="Radiohead",
        date=None,
        message_id=2,
    )
    bot.message_handlers[1](artist_message)

    guard.try_acquire.assert_called_once_with(
        12345,
        content_length=len("Radiohead"),
        category="music",
        reserve_concurrency=False,
        defer_limit_warning=True,
    )
    guard.release.assert_not_called()
    artist_service.get_popular_tracks.assert_not_called()
    rejection_notice = bot.sent[-1][1].lower()
    assert "лимит запросов top-10 исчерпан" in rejection_notice
    assert "60-секундного периода" in rejection_notice


def test_top10_startup_failure_releases_only_its_own_guard_lease():
    from security.request_guard import RequestGuard

    bot = FakeBot()
    guard = RequestGuard(
        min_interval_seconds=0,
        max_concurrent_per_user=2,
        max_concurrent_global=4,
    )
    existing_work = guard.try_acquire(12345, count_request=False)
    assert existing_work.allowed

    stop_workers = register_popular_handlers(
        bot,
        MagicMock(),
        artist_service=MagicMock(),
        request_guard=guard,
    )
    user = SimpleNamespace(
        id=12345,
        first_name="Test",
        last_name=None,
        username="tester",
    )
    chat = SimpleNamespace(id=-100123)
    open_message = SimpleNamespace(
        chat=chat,
        from_user=user,
        text=POPULAR_BUTTON,
        date=None,
        message_id=1,
    )
    bot.message_handlers[0](open_message)

    def stop_before_worker_start():
        stop_workers(wait_timeout=0)

    bot.on_next_send = stop_before_worker_start

    def fail_edit(*_args, **_kwargs):
        raise RuntimeError("Telegram edit failed")

    bot.edit_message_text = fail_edit
    artist_message = SimpleNamespace(
        chat=chat,
        from_user=user,
        text="Radiohead",
        date=None,
        message_id=2,
    )

    import pytest
    with pytest.raises(RuntimeError, match="Telegram edit failed"):
        bot.message_handlers[1](artist_message)

    # Only the Top-10 reservation is released. The unrelated active
    # reservation owned by this same user must remain counted.
    assert guard._users[12345].in_flight == 1
    guard.release(12345)
    assert guard._global_in_flight == 0


def test_top10_warning_is_sent_after_search_acknowledgement():
    bot = FakeBot()
    guard = MagicMock()
    decision = SimpleNamespace(
        allowed=True,
        limit_warning=True,
        limit_count=5,
        limit_value=9,
    )
    guard.try_acquire.return_value = decision
    artist_service = MagicMock()
    register_popular_handlers(
        bot,
        MagicMock(),
        artist_service=artist_service,
        request_guard=guard,
    )

    user = SimpleNamespace(id=12345, first_name="Test", last_name=None, username=None)
    chat = SimpleNamespace(id=900)
    bot.message_handlers[0](SimpleNamespace(
        chat=chat, from_user=user, text=POPULAR_BUTTON, date=None, message_id=1
    ))

    bot.on_next_send = guard.notify_limit_warning.assert_not_called
    bot.message_handlers[1](SimpleNamespace(
        chat=chat, from_user=user, text="Radiohead", date=None, message_id=2
    ))

    guard.notify_limit_warning.assert_called_once_with(12345, decision)
