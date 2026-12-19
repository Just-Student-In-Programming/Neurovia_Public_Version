import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from handlers.music_handlers import register_music_handlers
from security.request_guard import RequestGuard


class FakeBot:
    def __init__(self):
        self.sent = []
        self._next_message_id = 1

    def message_handler(self, **kwargs):
        return lambda function: function

    def callback_query_handler(self, **kwargs):
        return lambda function: function

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))
        message = SimpleNamespace(message_id=self._next_message_id)
        self._next_message_id += 1
        return message

    def reply_to(self, message, text, **kwargs):
        self.sent.append((message.chat.id, text))


class MusicRequestGuardTests(unittest.TestCase):
    def test_active_music_worker_queues_second_music_request_for_same_user(self):
        bot = FakeBot()
        guard = RequestGuard(
            min_interval_seconds=0,
            max_concurrent_per_user=1,
            max_concurrent_global=4,
        )
        first_started = threading.Event()
        second_started = threading.Event()
        allow_worker_finish = threading.Event()
        calls = []

        def blocking_lyrics_search(query, context="", cancel_event=None):
            calls.append(query)
            if len(calls) == 1:
                first_started.set()
                allow_worker_finish.wait(timeout=3)
            else:
                second_started.set()
            return {"candidates": [{"artist": "Artist", "title": "Song"}]}

        lyrics_service = MagicMock()
        lyrics_service.search.side_effect = blocking_lyrics_search
        execute_search, _, cancel_search = register_music_handlers(
            bot=bot,
            ai_service=MagicMock(),
            music_service=MagicMock(),
            lyrics_service=lyrics_service,
            music_pending={},
            request_guard=guard,
        )

        execute_search(900, "first song clue", actor_id=12345)
        self.assertTrue(first_started.wait(timeout=2))

        # A second request is rate-checked but waits in the bounded music
        # queue while the user's first worker still owns the active slot.
        execute_search(900, "second song clue", actor_id=12345)
        self.assertFalse(any("слишком много запросов" in text.lower() for _, text in bot.sent))
        self.assertEqual(len(calls), 1)

        allow_worker_finish.set()
        self.assertTrue(second_started.wait(timeout=2))
        cancel_search(shutdown=True, wait_timeout=2)


    def test_cancelled_music_worker_does_not_occupy_general_concurrency_slot(self):
        bot = FakeBot()
        guard = RequestGuard(
            min_interval_seconds=0,
            max_concurrent_per_user=1,
            max_concurrent_global=4,
        )
        worker_started = threading.Event()
        allow_worker_finish = threading.Event()

        def blocking_lyrics_search(query, context="", cancel_event=None):
            worker_started.set()
            allow_worker_finish.wait(timeout=3)
            return None

        lyrics_service = MagicMock()
        lyrics_service.search.side_effect = blocking_lyrics_search
        execute_search, _, cancel_search = register_music_handlers(
            bot=bot,
            ai_service=MagicMock(),
            music_service=MagicMock(),
            lyrics_service=lyrics_service,
            music_pending={},
            request_guard=guard,
        )

        execute_search(900, "first song clue", actor_id=12345)
        self.assertTrue(worker_started.wait(timeout=2))

        cancel_search(900, actor_id=12345)

        # Music has its own bounded worker pool. Even while a synchronous
        # provider call is still running after cancellation, ordinary work
        # can use the independent general RequestGuard capacity.
        available = guard.try_acquire(12345, count_request=False)
        self.assertTrue(available.allowed)
        guard.release(12345)

        allow_worker_finish.set()
        cancel_search(shutdown=True, wait_timeout=2)

        available_after_finish = guard.try_acquire(12345, count_request=False)
        self.assertTrue(available_after_finish.allowed)
        guard.release(12345)


    def test_transferred_ai_request_reservation_is_released_before_music_worker(self):
        bot = FakeBot()
        guard = RequestGuard(
            min_interval_seconds=0.75,
            max_concurrent_per_user=1,
            max_concurrent_global=4,
        )
        initial = guard.try_acquire(12345, content_length=len("first song clue"))
        self.assertTrue(initial.allowed)

        worker_started = threading.Event()
        allow_worker_finish = threading.Event()

        def blocking_lyrics_search(query, context="", cancel_event=None):
            worker_started.set()
            allow_worker_finish.wait(timeout=3)
            return None

        lyrics_service = MagicMock()
        lyrics_service.search.side_effect = blocking_lyrics_search
        music_service = MagicMock()
        music_service.search.return_value = []

        execute_search, _, cancel_search = register_music_handlers(
            bot=bot,
            ai_service=MagicMock(),
            music_service=music_service,
            lyrics_service=lyrics_service,
            music_pending={},
            request_guard=guard,
        )

        # This is the reservation already acquired by process_ai_message.
        # The music handler must adopt it, not acquire a second request.
        execute_search(
            900,
            "first song clue",
            actor_id=12345,
            guard_checked=True,
        )
        self.assertTrue(worker_started.wait(timeout=2))

        # The AI handler's reservation is transferred to the music flow,
        # then released because the bounded music queue owns its capacity.
        available = guard.try_acquire(12345, count_request=False)
        self.assertTrue(available.allowed)
        guard.release(12345)

        allow_worker_finish.set()
        cancel_search(shutdown=True, wait_timeout=2)

    def test_direct_music_search_is_rejected_before_worker_starts(self):
        bot = FakeBot()
        guard = MagicMock()
        guard.try_acquire.return_value = SimpleNamespace(
            allowed=False,
            reason="rate_limit",
            retry_after=12.0,
        )
        execute_search, _, _ = register_music_handlers(
            bot=bot,
            ai_service=MagicMock(),
            music_service=MagicMock(),
            lyrics_service=MagicMock(),
            music_pending={},
            request_guard=guard,
        )

        execute_search(900, "Bohemian Rhapsody", actor_id=12345)

        guard.try_acquire.assert_called_once_with(
            12345,
            content_length=len("Bohemian Rhapsody"),
            category="music",
            reserve_concurrency=False,
            chat_id=900,
            defer_limit_warning=True,
        )
        guard.release.assert_not_called()
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("слишком много запросов", bot.sent[0][1].lower())


    def test_transferred_anonymous_reservation_is_released_before_music_worker(self):
        bot = FakeBot()
        guard = RequestGuard(
            min_interval_seconds=0.75,
            max_concurrent_per_user=1,
            max_concurrent_global=4,
        )
        anonymous_guard_id = 100123
        initial = guard.try_acquire(anonymous_guard_id, content_length=16)
        self.assertTrue(initial.allowed)

        worker_started = threading.Event()
        allow_worker_finish = threading.Event()

        def blocking_lyrics_search(query, context="", cancel_event=None):
            worker_started.set()
            allow_worker_finish.wait(timeout=3)
            return None

        lyrics_service = MagicMock()
        lyrics_service.search.side_effect = blocking_lyrics_search
        execute_search, _, cancel_search = register_music_handlers(
            bot=bot,
            ai_service=MagicMock(),
            music_service=MagicMock(),
            lyrics_service=lyrics_service,
            music_pending={},
            request_guard=guard,
        )

        execute_search(
            -100123,
            "anonymous lyric clue",
            actor_id=None,
            guard_checked=True,
        )
        self.assertTrue(worker_started.wait(timeout=2))

        available = guard.try_acquire(anonymous_guard_id, count_request=False)
        self.assertTrue(available.allowed)
        guard.release(anonymous_guard_id)

        allow_worker_finish.set()
        cancel_search(shutdown=True, wait_timeout=2)


if __name__ == "__main__":
    unittest.main()

def test_anonymous_sessions_in_different_chats_do_not_share_queue_owner():
    bot = FakeBot()
    first_started = threading.Event()
    second_started = threading.Event()
    release_first = threading.Event()
    calls = []

    def blocking_lyrics_search(query, context="", cancel_event=None):
        calls.append(query)
        if len(calls) == 1:
            first_started.set()
            release_first.wait(timeout=3)
        else:
            second_started.set()
        return None

    lyrics_service = MagicMock()
    lyrics_service.search.side_effect = blocking_lyrics_search
    execute_search, _handle_refinement, cancel_search = register_music_handlers(
        bot=bot,
        ai_service=MagicMock(),
        music_service=MagicMock(),
        lyrics_service=lyrics_service,
        music_pending={},
    )

    try:
        execute_search(-900, "first anonymous clue", actor_id=None)
        assert first_started.wait(timeout=2)

        # abs(chat_id) collides, but anonymous queue ownership is per session.
        execute_search(900, "second anonymous clue", actor_id=None)
        assert not any("уже есть музыкальный запрос" in text for _, text in bot.sent)

        release_first.set()
        assert second_started.wait(timeout=2)
    finally:
        release_first.set()
        cancel_search(shutdown=True, wait_timeout=2)

