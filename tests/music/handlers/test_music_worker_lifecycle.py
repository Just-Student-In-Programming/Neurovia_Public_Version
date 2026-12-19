import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import config

from handlers.music_handlers import register_music_handlers


class FakeBot:
    def __init__(self):
        self.sent = []
        self.result_messages = []
        self.callback_handlers = []
        self.message_handlers = []
        self.edited_messages = []

    def message_handler(self, **kwargs):
        def register(function):
            self.message_handlers.append((kwargs, function))
            return function
        return register

    def callback_query_handler(self, **kwargs):
        def register(function):
            self.callback_handlers.append((kwargs, function))
            return function
        return register

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        message_id = len(self.sent)
        if text.startswith("Выбери подходящую песню"):
            self.result_messages.append((kwargs.get("reply_markup"), message_id))
        return SimpleNamespace(message_id=message_id)

    def result_message_id(self, title=None):
        for markup, message_id in reversed(self.result_messages):
            if title is None or (
                markup
                and markup.keyboard
                and title in markup.keyboard[0][0].text
            ):
                return message_id
        raise AssertionError("No matching music result message")

    def reply_to(self, message, text, **kwargs):
        self.sent.append((message.chat.id, text, kwargs))

    def answer_callback_query(self, *_args, **_kwargs):
        return None

    def edit_message_text(self, *args, **kwargs):
        self.edited_messages.append((args, kwargs))
        return None

    def send_chat_action(self, *_args, **_kwargs):
        return None

    def send_audio(self, *_args, **_kwargs):
        return SimpleNamespace(message_id=999)

    def delete_message(self, *_args, **_kwargs):
        return None


def make_handlers(lyrics_service, music_service=None):
    bot = FakeBot()
    handlers = register_music_handlers(
        bot=bot,
        ai_service=MagicMock(),
        music_service=music_service or MagicMock(),
        lyrics_service=lyrics_service,
        music_pending={},
    )
    return bot, handlers




def test_cancel_chat_supports_legacy_dict_mode_storage():
    from handlers.music_handlers import register_music_handlers

    bot = FakeBot()
    music_pending = {
        900: "continue",
        (900, 111): "search",
        (900, 222): "continue",
        (901, 111): "search",
    }
    _, _, cancel_search = register_music_handlers(
        bot=bot,
        ai_service=MagicMock(),
        music_service=MagicMock(),
        lyrics_service=MagicMock(),
        music_pending=music_pending,
    )

    cancel_search(900)

    assert music_pending == {(901, 111): "search"}


def test_cancel_command_restores_main_keyboard():
    from telebot import types

    from handlers.keyboards import (
        HELP_BUTTON,
        JOKE_BUTTON,
        MUSIC_BUTTON,
        POPULAR_BUTTON,
        RESET_HISTORY_BUTTON,
    )

    bot = FakeBot()
    ai_service = MagicMock()
    register_music_handlers(
        bot=bot,
        ai_service=ai_service,
        music_service=MagicMock(),
        lyrics_service=MagicMock(),
        music_pending={},
    )
    cancel_handler = next(
        function
        for options, function in bot.message_handlers
        if options.get("commands") == ["cancel"]
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=900),
        from_user=SimpleNamespace(
            id=123,
            first_name="Test",
            last_name=None,
            username="tester",
        ),
        message_id=77,
        date=None,
        caption=None,
        text="/cancel",
    )

    cancel_handler(message)

    _chat_id, response, kwargs = bot.sent[-1]
    assert "музыкальная операция отменена" in response.lower()
    markup = kwargs["reply_markup"]
    assert isinstance(markup, types.ReplyKeyboardMarkup)
    button_texts = {
        button["text"]
        for row in markup.keyboard
        for button in row
    }
    assert {
        MUSIC_BUTTON,
        POPULAR_BUTTON,
        HELP_BUTTON,
        JOKE_BUTTON,
        RESET_HISTORY_BUTTON,
    } <= button_texts
    ai_service.clear_session.assert_called_once_with(900, 123)


def test_shutdown_cancels_and_waits_for_active_music_worker():
    started = threading.Event()
    finished = threading.Event()
    lyrics_service = MagicMock()

    def blocking_search(query, context="", cancel_event=None):
        started.set()
        assert cancel_event is not None
        cancel_event.wait(timeout=2)
        finished.set()
        return None

    lyrics_service.search.side_effect = blocking_search
    _, (execute_search, _, shutdown_music) = make_handlers(lyrics_service)

    execute_search(900, "несколько слов из песни")
    assert started.wait(timeout=1)

    shutdown_music(shutdown=True, wait_timeout=1.5)

    assert finished.is_set()


def test_shutdown_rejects_new_music_searches():
    lyrics_service = MagicMock()
    _, (execute_search, _, shutdown_music) = make_handlers(lyrics_service)

    shutdown_music(shutdown=True, wait_timeout=0)
    execute_search(900, "несколько слов из другой песни")

    lyrics_service.search.assert_not_called()


def test_anonymous_sender_cannot_refine_or_cancel_another_users_music_search():
    started = threading.Event()
    finish_search = threading.Event()
    cancel_events = []
    lyrics_service = MagicMock()

    def blocking_search(query, context="", cancel_event=None):
        cancel_events.append(cancel_event)
        started.set()
        finish_search.wait(timeout=2)
        return None

    lyrics_service.search.side_effect = blocking_search
    bot = FakeBot()
    ai_service = MagicMock()
    music_pending = {}
    execute_search, handle_refinement, cancel_search = register_music_handlers(
        bot=bot,
        ai_service=ai_service,
        music_service=MagicMock(),
        lyrics_service=lyrics_service,
        music_pending=music_pending,
    )

    chat_id = -100123
    execute_search(chat_id, "строка из песни другого участника", actor_id=111)
    assert started.wait(timeout=1)

    try:
        # Missing sender identity must look only in the anonymous scope (0),
        # never fall back to the sole known user's active session.
        assert handle_refinement(chat_id, "отмена", actor_id=None) is False
        assert not cancel_events[0].is_set()

        cancel_handler = next(
            function
            for options, function in bot.message_handlers
            if options.get("commands") == ["cancel"]
        )
        anonymous_message = SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            from_user=None,
            message_id=88,
            date=None,
            caption=None,
            text="/cancel",
        )
        cancel_handler(anonymous_message)

        assert not cancel_events[0].is_set()
        ai_service.clear_session.assert_called_once_with(chat_id, 0)
    finally:
        cancel_search(chat_id, actor_id=111)
        finish_search.set()
        cancel_search(shutdown=True, wait_timeout=1)


def test_cancelled_download_removes_partial_temporary_files(tmp_path, monkeypatch):
    started = threading.Event()
    finish_download = threading.Event()
    lyrics_service = MagicMock()
    lyrics_service.search.return_value = None

    class BlockingMusicService:
        def search(self, query, cancel_event=None):
            return [{
                "title": "Test track",
                "artist": "Test artist",
                "url": "https://example.com/track",
                "duration": 120,
                "source": "Test",
            }]

        def download(self, url, output_path, cancel_event=None):
            partial = Path(output_path + ".part")
            media = Path(output_path + ".webm")
            partial.write_bytes(b"partial")
            media.write_bytes(b"media")
            started.set()
            finish_download.wait(timeout=2)
            return None

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot, (execute_search, _, cancel_search) = make_handlers(
        lyrics_service,
        BlockingMusicService(),
    )

    execute_search(900, "несколько слов из песни", actor_id=900)

    deadline = time.monotonic() + 2
    download_data = None
    while time.monotonic() < deadline and download_data is None:
        for _chat_id, message_text, kwargs in bot.sent:
            if message_text.startswith("Выбери подходящую песню"):
                markup = kwargs.get("reply_markup")
                if markup and markup.keyboard:
                    download_data = markup.keyboard[0][0].callback_data
                    break
        time.sleep(0.01)

    assert download_data is not None
    callback_handler = next(
        function
        for options, function in bot.callback_handlers
        if options.get("func")
        and options["func"](SimpleNamespace(data=download_data))
    )
    callback_handler(SimpleNamespace(
        id="callback-1",
        data=download_data,
        message=SimpleNamespace(
            chat=SimpleNamespace(id=900),
            message_id=bot.result_message_id(),
        ),
        from_user=SimpleNamespace(id=900),
    ))

    assert started.wait(timeout=1)
    cancel_search(900, actor_id=900)
    finish_download.set()

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and list(tmp_path.iterdir()):
        time.sleep(0.01)

    assert list(tmp_path.iterdir()) == []


def test_successful_audio_upload_remembers_track_for_session_owner(tmp_path, monkeypatch):
    from services.ai_service import AIService

    ai_service = AIService(client=None, history_repository=None)

    class MusicService:
        def search_candidates(self, candidates, max_results=5, cancel_event=None):
            song = candidates[0]
            return [{
                "title": song["title"],
                "artist": song["artist"],
                "url": "https://example.com/context-track",
                "duration": 60,
                "source": "Test",
            }]

        def download(self, url, output_path, cancel_event=None):
            Path(f"{output_path}.mp3").write_bytes(b"audio")
            return output_path

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    execute_search, _, cancel_search = register_music_handlers(
        bot=bot,
        ai_service=ai_service,
        music_service=MusicService(),
        lyrics_service=MagicMock(),
        music_pending={},
    )
    execute_search(
        901,
        "Context track",
        actor_id=901,
        direct_track={"artist": "Context Artist", "title": "Context Track"},
    )

    deadline = time.monotonic() + 2
    callback_data = None
    while time.monotonic() < deadline and callback_data is None:
        for _chat_id, message_text, kwargs in bot.sent:
            if message_text.startswith("Выбери подходящую песню"):
                markup = kwargs.get("reply_markup")
                if markup and markup.keyboard:
                    callback_data = markup.keyboard[0][0].callback_data
                    break
        time.sleep(0.01)
    assert callback_data is not None

    download_handler = next(
        function
        for options, function in bot.callback_handlers
        if options.get("func")
        and options["func"](SimpleNamespace(data=callback_data))
    )
    download_handler(SimpleNamespace(
        id="remember-audio",
        data=callback_data,
        message=SimpleNamespace(
            chat=SimpleNamespace(id=901),
            message_id=bot.result_message_id(),
        ),
        from_user=SimpleNamespace(id=901),
    ))

    try:
        deadline = time.monotonic() + 2
        saved_song = None
        while time.monotonic() < deadline and saved_song is None:
            saved_song = ai_service.get_last_song(901, 901)
            if saved_song is None:
                time.sleep(0.01)
        assert saved_song == {
            "artist": "Context Artist",
            "title": "Context Track",
            "url": "https://example.com/context-track",
        }
    finally:
        cancel_search(shutdown=True, wait_timeout=2)
        ai_service.shutdown()


def test_music_trace_id_is_preserved_across_search_download_and_upload(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO", logger="neurovia.user")
    caplog.set_level("INFO", logger="music.search")
    from core.request_context import (
        chat_id_var,
        session_id_var,
        trace_id_var,
        user_id_var,
    )

    traces = []
    upload_started = threading.Event()

    class TracingBot(FakeBot):
        def send_audio(self, *_args, **_kwargs):
            traces.append(("upload", trace_id_var.get()))
            upload_started.set()
            return SimpleNamespace(message_id=777)

    class MusicService:
        def search_candidates(self, candidates, max_results=5, cancel_event=None):
            traces.append(("search", trace_id_var.get()))
            song = candidates[0]
            return [{
                "title": song["title"],
                "artist": song["artist"],
                "url": "https://example.com/trace-track",
                "duration": 60,
                "source": "Test",
            }]

        def download(self, url, output_path, cancel_event=None):
            traces.append(("download", trace_id_var.get()))
            Path(f"{output_path}.mp3").write_bytes(b"audio")
            return output_path

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = TracingBot()
    execute_search, _, cancel_search = register_music_handlers(
        bot=bot,
        ai_service=MagicMock(),
        music_service=MusicService(),
        lyrics_service=MagicMock(),
        music_pending={},
    )

    origin_tokens = (
        trace_id_var.set("origin-trace"),
        chat_id_var.set("902"),
        user_id_var.set("902"),
        session_id_var.set("-"),
    )
    try:
        execute_search(
            902,
            "Trace track",
            actor_id=902,
            direct_track={"artist": "Trace artist", "title": "Trace track"},
        )
    finally:
        for variable, token in zip(
            (session_id_var, user_id_var, chat_id_var, trace_id_var),
            reversed(origin_tokens),
        ):
            variable.reset(token)

    deadline = time.monotonic() + 2
    callback_data = None
    while time.monotonic() < deadline and callback_data is None:
        for _chat_id, message_text, kwargs in bot.sent:
            if message_text.startswith("Выбери подходящую песню"):
                markup = kwargs.get("reply_markup")
                if markup and markup.keyboard:
                    callback_data = markup.keyboard[0][0].callback_data
                    break
        time.sleep(0.01)
    assert callback_data is not None

    callback_handler = next(
        function
        for options, function in bot.callback_handlers
        if options.get("func")
        and options["func"](SimpleNamespace(data=callback_data))
    )
    callback_tokens = (
        trace_id_var.set("callback-trace"),
        chat_id_var.set("902"),
        user_id_var.set("902"),
        session_id_var.set("-"),
    )
    try:
        callback_handler(SimpleNamespace(
            id="trace-callback",
            data=callback_data,
            message=SimpleNamespace(
                chat=SimpleNamespace(id=902),
                message_id=bot.result_message_id(),
            ),
            from_user=SimpleNamespace(id=902),
        ))
    finally:
        for variable, token in zip(
            (session_id_var, user_id_var, chat_id_var, trace_id_var),
            reversed(callback_tokens),
        ):
            variable.reset(token)

    try:
        assert upload_started.wait(timeout=2)
        assert {stage for stage, _trace in traces} == {
            "search", "download", "upload",
        }
        assert all(trace == "origin-trace" for _stage, trace in traces)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and "action=music_upload" not in caplog.text:
            time.sleep(0.01)
        assert "action=music_upload" in caplog.text
        assert "status=success" in caplog.text
        assert "chat=902" in caplog.text
        assert 'title="Trace track"' in caplog.text
        assert "size_bytes=5" in caplog.text
        assert "msg=777" in caplog.text
        assert "attempt=1" in caplog.text
        assert "[MUSIC][DOWNLOAD][SUCCESS]" in caplog.text
        assert "[MUSIC][UPLOAD][START]" in caplog.text
    finally:
        cancel_search(shutdown=True, wait_timeout=2)


def test_duplicate_download_callbacks_do_not_download_or_send_twice(tmp_path, monkeypatch):
    download_started = threading.Event()
    finish_download = threading.Event()
    download_calls = []

    class MusicService:
        def search_candidates(self, candidates, max_results=5, cancel_event=None):
            song = candidates[0]
            return [{
                "title": song["title"],
                "artist": song["artist"],
                "url": "https://example.com/one-track",
                "duration": 60,
                "source": "Test",
            }]

        def download(self, url, output_path, cancel_event=None):
            download_calls.append(url)
            download_started.set()
            finish_download.wait(timeout=2)
            Path(f"{output_path}.mp3").write_bytes(b"audio")
            return output_path

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot, (execute_search, _, cancel_search) = make_handlers(
        MagicMock(),
        MusicService(),
    )
    execute_search(
        900,
        "Test track",
        actor_id=900,
        direct_track={"artist": "Test artist", "title": "Test track"},
    )

    deadline = time.monotonic() + 2
    callback_data = None
    while time.monotonic() < deadline and callback_data is None:
        for _chat_id, text, kwargs in bot.sent:
            if text.startswith("Выбери подходящую песню"):
                callback_data = kwargs["reply_markup"].keyboard[0][0].callback_data
                break
        time.sleep(0.01)
    assert callback_data is not None

    callback_handler = next(
        function
        for options, function in bot.callback_handlers
        if options.get("func")
        and options["func"](SimpleNamespace(data=callback_data))
    )
    callback = SimpleNamespace(
        id="duplicate",
        data=callback_data,
        message=SimpleNamespace(
            chat=SimpleNamespace(id=900),
            message_id=bot.result_message_id("Test track"),
        ),
        from_user=SimpleNamespace(id=900),
    )

    try:
        callback_handler(callback)
        assert download_started.wait(timeout=1)
        assert bot.edited_messages[0][1].get("reply_markup") is None
        callback_handler(callback)
        time.sleep(0.05)
        assert len(download_calls) == 1
    finally:
        finish_download.set()
        cancel_search(shutdown=True, wait_timeout=2)

def test_anonymous_group_searches_have_independent_sessions_and_queue_owners():
    chat_id = -100123
    lyrics_service = MagicMock()
    started = {
        "anonymous_one": threading.Event(),
        "anonymous_two": threading.Event(),
        "known_user": threading.Event(),
    }
    cancel_events = {}

    def blocking_search(query, context="", cancel_event=None):
        owner = (
            "anonymous_one" if "anonymous one" in query
            else "anonymous_two" if "anonymous two" in query
            else "known_user"
        )
        cancel_events[owner] = cancel_event
        started[owner].set()
        cancel_event.wait(timeout=3)
        return None

    lyrics_service.search.side_effect = blocking_search
    _bot, (execute_search, _handle_refinement, cancel_search) = make_handlers(lyrics_service)

    execute_search(chat_id, "строка anonymous one из песни", actor_id=None)
    execute_search(chat_id, "строка anonymous two из песни", actor_id=0)
    execute_search(chat_id, "строка known user из песни 111", actor_id=111)

    try:
        assert all(event.wait(timeout=1) for event in started.values())

        # Anonymous cancellation is chat-scoped because Telegram does not
        # disclose which administrator sent the command. It must not touch
        # sessions that have a real Telegram user ID.
        cancel_search(chat_id, actor_id=0)

        assert cancel_events["anonymous_one"].is_set()
        assert cancel_events["anonymous_two"].is_set()
        assert not cancel_events["known_user"].is_set()

        cancel_search(chat_id, actor_id=111)
        assert cancel_events["known_user"].is_set()
    finally:
        cancel_search(chat_id, actor_id=0)
        cancel_search(chat_id, actor_id=111)
        cancel_search(shutdown=True, wait_timeout=2)


def test_group_users_have_independent_music_search_sessions():
    lyrics_service = MagicMock()
    started = {
        "alice": threading.Event(),
        "bob": threading.Event(),
    }
    cancel_events = {}

    def blocking_search(query, context="", cancel_event=None):
        owner = "alice" if "111" in query else "bob"
        cancel_events[owner] = cancel_event
        started[owner].set()
        cancel_event.wait(timeout=2)
        return None

    lyrics_service.search.side_effect = blocking_search
    bot, (execute_search, _, cancel_search) = make_handlers(lyrics_service)
    chat_id = -100123

    execute_search(chat_id, "Первая длинная строка про туманный фонарь 111", actor_id=111)
    execute_search(chat_id, "Вторая длинная строка про летний вокзал 222", actor_id=222)

    try:
        assert started["alice"].wait(timeout=1)
        assert started["bob"].wait(timeout=1)

        cancel_search(chat_id, actor_id=111)

        assert cancel_events["alice"].is_set()
        assert not cancel_events["bob"].is_set()

        cancel_search(chat_id, actor_id=222)
        assert cancel_events["bob"].is_set()
    finally:
        cancel_search(chat_id, actor_id=111)
        cancel_search(chat_id, actor_id=222)
        cancel_search(shutdown=True, wait_timeout=1)


def test_slow_upload_does_not_block_cancelling_another_users_session(tmp_path, monkeypatch):
    upload_started = threading.Event()
    finish_upload = threading.Event()
    cancel_finished = threading.Event()
    slow_chat_id = -100123

    class BlockingUploadBot(FakeBot):
        def send_audio(self, chat_id, *_args, **_kwargs):
            if chat_id == slow_chat_id:
                upload_started.set()
                finish_upload.wait(timeout=3)
            return SimpleNamespace(message_id=999)

    class MusicService:
        def search_candidates(self, candidates, max_results=5, cancel_event=None):
            song = candidates[0]
            return [{
                "title": song["title"],
                "artist": song["artist"],
                "url": "https://example.com/audio",
                "duration": 60,
                "source": "Test",
            }]

        def download(self, url, output_path, cancel_event=None):
            Path(f"{output_path}.mp3").write_bytes(b"audio")
            return output_path

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = BlockingUploadBot()
    execute_search, _, cancel_search = register_music_handlers(
        bot=bot,
        ai_service=MagicMock(),
        music_service=MusicService(),
        lyrics_service=MagicMock(),
        music_pending={},
    )

    execute_search(
        slow_chat_id,
        "First track",
        actor_id=111,
        direct_track={"artist": "Artist", "title": "First track"},
    )
    execute_search(
        slow_chat_id,
        "Second track",
        actor_id=222,
        direct_track={"artist": "Artist", "title": "Second track"},
    )

    deadline = time.monotonic() + 2
    result_messages = []
    while time.monotonic() < deadline and len(result_messages) < 2:
        result_messages = [
            kwargs["reply_markup"]
            for _chat_id, text, kwargs in bot.sent
            if text.startswith("Выбери подходящую песню") and kwargs.get("reply_markup")
        ]
        time.sleep(0.01)

    assert len(result_messages) == 2

    def callback_data_for(session_owner):
        expected_title = "First track" if session_owner == 111 else "Second track"
        for markup in result_messages:
            button = markup.keyboard[0][0]
            if expected_title in button.text:
                return button.callback_data
        raise AssertionError(f"No result button for {expected_title}")

    download_handler = next(
        function
        for options, function in bot.callback_handlers
        if options.get("func")
        and options["func"](SimpleNamespace(data="ytdl_1_0"))
    )

    first_callback = SimpleNamespace(
        id="first",
        data=callback_data_for(111),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=slow_chat_id),
            message_id=bot.result_message_id("First track"),
        ),
        from_user=SimpleNamespace(id=111),
    )
    download_handler(first_callback)
    assert upload_started.wait(timeout=2)

    try:
        cancel_thread = threading.Thread(
            target=lambda: (
                cancel_search(slow_chat_id, actor_id=222),
                cancel_finished.set(),
            ),
            daemon=True,
        )
        cancel_thread.start()
        assert cancel_finished.wait(timeout=0.5), (
            "Cancelling a different user's session waited for the slow upload"
        )
    finally:
        finish_upload.set()
        cancel_search(shutdown=True, wait_timeout=2)

def test_telegram_audio_uploads_are_limited_to_two_concurrent_sessions(tmp_path, monkeypatch):
    import threading

    started = [threading.Event() for _ in range(3)]
    release = [threading.Event() for _ in range(3)]
    lock = threading.Lock()
    upload_count = 0
    active_uploads = 0
    maximum_active_uploads = 0

    class UploadLimitedBot(FakeBot):
        def send_audio(self, chat_id, *_args, **_kwargs):
            nonlocal upload_count, active_uploads, maximum_active_uploads
            with lock:
                index = upload_count
                upload_count += 1
                active_uploads += 1
                maximum_active_uploads = max(
                    maximum_active_uploads,
                    active_uploads,
                )
            started[index].set()
            release[index].wait(timeout=3)
            with lock:
                active_uploads -= 1
            return SimpleNamespace(message_id=1000 + index)

    class MusicService:
        def search_candidates(self, candidates, max_results=5, cancel_event=None):
            song = candidates[0]
            return [{
                "title": song["title"],
                "artist": song["artist"],
                "url": f"https://example.com/{song['title']}",
                "duration": 60,
                "source": "Test",
            }]

        def download(self, url, output_path, cancel_event=None):
            Path(f"{output_path}.mp3").write_bytes(b"audio")
            return output_path

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = UploadLimitedBot()
    execute_search, _, cancel_search = register_music_handlers(
        bot=bot,
        ai_service=MagicMock(),
        music_service=MusicService(),
        lyrics_service=MagicMock(),
        music_pending={},
    )
    chat_id = -100123
    owners = (111, 222, 333)

    for owner_id in owners:
        execute_search(
            chat_id,
            f"Track {owner_id}",
            actor_id=owner_id,
            direct_track={
                "artist": f"Artist {owner_id}",
                "title": f"Track {owner_id}",
            },
        )

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        result_messages = [
            kwargs["reply_markup"]
            for _chat, message_text, kwargs in bot.sent
            if message_text.startswith("Выбери подходящую песню") and kwargs.get("reply_markup")
        ]
        if len(result_messages) == 3:
            break
        time.sleep(0.01)
    assert len(result_messages) == 3

    def callback_data_for(owner_id):
        expected = f"Track {owner_id}"
        for markup in result_messages:
            button = markup.keyboard[0][0]
            if expected in button.text:
                return button.callback_data
        raise AssertionError(f"Missing audio choice for {owner_id}")

    download_handler = next(
        function
        for options, function in bot.callback_handlers
        if options.get("func")
        and options["func"](SimpleNamespace(data="ytdl_1_0"))
    )

    try:
        for owner_id in owners:
            data = callback_data_for(owner_id)
            download_handler(SimpleNamespace(
                id=f"upload-{owner_id}",
                data=data,
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=chat_id),
                    message_id=bot.result_message_id(f"Track {owner_id}"),
                ),
                from_user=SimpleNamespace(id=owner_id),
            ))

        assert started[0].wait(timeout=2)
        assert started[1].wait(timeout=2)
        assert not started[2].wait(timeout=0.1)
        assert maximum_active_uploads == 2

        release[0].set()
        assert started[2].wait(timeout=2)
        assert maximum_active_uploads <= 2
    finally:
        for event in release:
            event.set()
        cancel_search(shutdown=True, wait_timeout=3)


def test_candidate_audio_search_receives_owning_session_cancel_event():
    provider_called = threading.Event()
    received_events = []
    lyrics_service = MagicMock()
    lyrics_service.search.return_value = None

    class CancellableMusicService:
        def search_candidates(self, candidates, max_results=5, cancel_event=None):
            received_events.append(cancel_event)
            provider_called.set()
            return None

    bot, (execute_search, _, cancel_search) = make_handlers(
        lyrics_service,
        CancellableMusicService(),
    )
    chat_id = -100123
    execute_search(
        chat_id,
        "Test Song",
        actor_id=111,
        direct_track={"artist": "Test Artist", "title": "Test Song"},
    )

    assert provider_called.wait(timeout=1)
    assert len(received_events) == 1
    assert received_events[0] is not None
    assert not received_events[0].is_set()

    cancel_search(chat_id, actor_id=111)

    assert received_events[0].is_set()
    cancel_search(shutdown=True, wait_timeout=1)

def test_ambiguous_telegram_upload_timeout_is_not_retried_automatically(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO", logger="neurovia.user")
    upload_attempted = threading.Event()
    lyrics_service = MagicMock()
    lyrics_service.search.return_value = None

    class TimeoutBot(FakeBot):
        def __init__(self):
            super().__init__()
            self.upload_calls = 0

        def send_audio(self, *_args, **_kwargs):
            self.upload_calls += 1
            upload_attempted.set()
            raise TimeoutError("The write operation timed out")

    class MusicService:
        def search(self, query, cancel_event=None):
            return [{
                "title": "Test track",
                "artist": "Test artist",
                "url": "https://youtube.com/watch?v=test-track",
                "duration": 120,
                "source": "YouTube",
                "track_id": "test-track",
            }]

        def download(self, url, output_path, cancel_event=None):
            Path(f"{output_path}.mp3").write_bytes(b"audio")
            return output_path

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = TimeoutBot()
    execute_search, _, cancel_search = register_music_handlers(
        bot=bot,
        ai_service=MagicMock(),
        music_service=MusicService(),
        lyrics_service=lyrics_service,
        music_pending={},
    )

    execute_search(901, "несколько слов из песни", actor_id=901)
    deadline = time.monotonic() + 2
    download_data = None
    while time.monotonic() < deadline and download_data is None:
        for _chat_id, message_text, kwargs in bot.sent:
            if message_text.startswith("Выбери подходящую песню"):
                markup = kwargs.get("reply_markup")
                if markup and markup.keyboard:
                    download_data = markup.keyboard[0][0].callback_data
                    break
        time.sleep(0.01)

    assert download_data is not None
    callback_handler = next(
        function
        for options, function in bot.callback_handlers
        if options.get("func")
        and options["func"](SimpleNamespace(data=download_data))
    )
    callback = SimpleNamespace(
        id="timeout-callback",
        data=download_data,
        message=SimpleNamespace(
            chat=SimpleNamespace(id=901),
            message_id=bot.result_message_id(),
        ),
        from_user=SimpleNamespace(id=901),
    )

    try:
        callback_handler(callback)
        assert upload_attempted.wait(timeout=2)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(
            "не подтвердил результат отправки" in text.lower()
            for _chat_id, text, _kwargs in bot.sent
        ):
            time.sleep(0.01)

        assert any(
            "не подтвердил результат отправки" in text.lower()
            for _chat_id, text, _kwargs in bot.sent
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and "status=unknown" not in caplog.text:
            time.sleep(0.01)
        assert "action=music_upload" in caplog.text
        assert "status=unknown" in caplog.text
        assert "chat=901" in caplog.text
        assert 'title="Test track"' in caplog.text
        assert "error=TimeoutError" in caplog.text

        # The same callback is now stale; an ambiguous network outcome must
        # never trigger a blind second upload that could duplicate delivery.
        callback_handler(callback)
        assert bot.upload_calls == 1
    finally:
        cancel_search(shutdown=True, wait_timeout=2)



def test_old_music_result_keyboard_cannot_select_reindexed_track(tmp_path, monkeypatch, caplog):
    download_calls = []

    class MusicService:
        def search_candidates(self, candidates, max_results=5, cancel_event=None):
            return [
                {
                    "title": "Failed track",
                    "artist": "Artist",
                    "url": "https://example.com/failed",
                    "duration": 60,
                    "source": "Test",
                },
                {
                    "title": "Remaining track",
                    "artist": "Artist",
                    "url": "https://example.com/remaining",
                    "duration": 60,
                    "source": "Test",
                },
            ]

        def download(self, url, output_path, cancel_event=None):
            download_calls.append(url)
            if url.endswith("/failed"):
                return None
            Path(f"{output_path}.mp3").write_bytes(b"audio")
            return output_path

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot, (execute_search, _, cancel_search) = make_handlers(
        MagicMock(),
        MusicService(),
    )
    execute_search(
        900,
        "Artist Song",
        actor_id=900,
        direct_track={"artist": "Artist", "title": "Song"},
    )

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not bot.result_messages:
        time.sleep(0.01)
    assert bot.result_messages
    old_message_id = bot.result_message_id("Failed track")
    old_callback_data = bot.result_messages[0][0].keyboard[0][0].callback_data

    callback_handler = next(
        function
        for options, function in bot.callback_handlers
        if options.get("func")
        and options["func"](SimpleNamespace(data=old_callback_data))
    )
    old_callback = SimpleNamespace(
        id="old-result",
        data=old_callback_data,
        message=SimpleNamespace(
            chat=SimpleNamespace(id=900),
            message_id=old_message_id,
        ),
        from_user=SimpleNamespace(id=900),
    )

    try:
        callback_handler(old_callback)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and len(bot.result_messages) < 2:
            time.sleep(0.01)
        assert len(bot.result_messages) >= 2
        assert bot.result_message_id("Remaining track") != old_message_id

        callback_handler(old_callback)
        time.sleep(0.05)
        assert download_calls == ["https://example.com/failed"]
        assert "[MUSIC][DOWNLOAD][FAILED]" in caplog.text
        assert "attempt=1" in caplog.text
        assert "reason=provider_returned_no_file" in caplog.text
    finally:
        cancel_search(shutdown=True, wait_timeout=2)


def test_cancelling_same_user_during_upload_returns_without_waiting(tmp_path, monkeypatch):
    upload_started = threading.Event()
    finish_upload = threading.Event()

    class BlockingUploadBot(FakeBot):
        def send_audio(self, *_args, **_kwargs):
            upload_started.set()
            finish_upload.wait(timeout=3)
            return SimpleNamespace(message_id=999)

    class MusicService:
        def search_candidates(self, candidates, max_results=5, cancel_event=None):
            song = candidates[0]
            return [{
                "title": song["title"],
                "artist": song["artist"],
                "url": "https://example.com/upload-cancel",
                "duration": 60,
                "source": "Test",
            }]

        def download(self, url, output_path, cancel_event=None):
            Path(f"{output_path}.mp3").write_bytes(b"audio")
            return output_path

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = BlockingUploadBot()
    execute_search, _, cancel_search = register_music_handlers(
        bot=bot,
        ai_service=MagicMock(),
        music_service=MusicService(),
        lyrics_service=MagicMock(),
        music_pending={},
    )
    execute_search(
        900,
        "Artist Song",
        actor_id=900,
        direct_track={"artist": "Artist", "title": "Song"},
    )

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not bot.result_messages:
        time.sleep(0.01)
    assert bot.result_messages
    callback_data = bot.result_messages[0][0].keyboard[0][0].callback_data
    callback_handler = next(
        function
        for options, function in bot.callback_handlers
        if options.get("func")
        and options["func"](SimpleNamespace(data=callback_data))
    )

    try:
        callback_handler(SimpleNamespace(
            id="upload-cancel",
            data=callback_data,
            message=SimpleNamespace(
                chat=SimpleNamespace(id=900),
                message_id=bot.result_message_id(),
            ),
            from_user=SimpleNamespace(id=900),
        ))
        assert upload_started.wait(timeout=2)

        started_at = time.monotonic()
        upload_may_complete = cancel_search(900, actor_id=900)
        elapsed = time.monotonic() - started_at

        assert upload_may_complete is True
        assert elapsed < 0.5
        assert not finish_upload.is_set()
    finally:
        finish_upload.set()
        cancel_search(shutdown=True, wait_timeout=2)



def test_audio_no_results_are_recorded_in_user_log(caplog):
    caplog.set_level("INFO", logger="neurovia.user")
    caplog.set_level("INFO", logger="music.search")

    class EmptyMusicService:
        def search_candidates(self, candidates, max_results=5, cancel_event=None):
            return None

    bot = FakeBot()
    execute_search, _, cancel_search = register_music_handlers(
        bot=bot,
        ai_service=MagicMock(),
        music_service=EmptyMusicService(),
        lyrics_service=MagicMock(),
        music_pending={},
    )

    try:
        execute_search(
            903,
            "Unfindable track",
            actor_id=903,
            direct_track={"artist": "Unknown artist", "title": "Unfindable track"},
        )

        deadline = time.monotonic() + 2
        no_results_message = None
        while time.monotonic() < deadline:
            no_results_message = next(
                (
                    (message_id, message_text)
                    for chat_id, message_text, _kwargs in bot.sent
                    if chat_id == 903 and "Не удалось найти трек" in message_text
                    for message_id in [len(bot.sent)]
                ),
                None,
            )
            if no_results_message is not None and "status=no_results" in caplog.text:
                break
            time.sleep(0.01)

        assert no_results_message is not None
        assert "action=music_search" in caplog.text
        assert "status=no_results" in caplog.text
        assert "chat=903" in caplog.text
        assert "text=" in caplog.text
        assert "[MUSIC][AUDIO][ERROR]" not in caplog.text
        no_results_records = [
            record for record in caplog.records
            if record.name == "music.search"
            and "[MUSIC][SESSION][NO_RESULTS]" in record.message
        ]
        assert len(no_results_records) == 1
        assert no_results_records[0].levelname == "INFO"
    finally:
        cancel_search(shutdown=True, wait_timeout=2)


def test_music_workers_have_independent_capacity_from_general_request_guard():
    started = threading.Event()
    finish = threading.Event()
    lyrics_service = MagicMock()

    def blocking_search(query, context="", cancel_event=None):
        started.set()
        finish.wait(timeout=2)
        return None

    lyrics_service.search.side_effect = blocking_search
    from security.request_guard import RequestGuard

    guard = RequestGuard(
        min_interval_seconds=0,
        max_concurrent_global=1,
    )
    ordinary_request = guard.try_acquire(111)
    assert ordinary_request.allowed

    bot = FakeBot()
    execute_search, _, cancel_search = register_music_handlers(
        bot=bot,
        ai_service=MagicMock(),
        music_service=MagicMock(),
        lyrics_service=lyrics_service,
        music_pending={},
        request_guard=guard,
    )

    try:
        execute_search(900, "ночные огни горят над городом", actor_id=222)
        assert started.wait(timeout=1)
        # The ordinary request retains the only general-purpose slot while
        # the music queue runs independently under its own worker limit.
        assert guard._global_in_flight == 1
        assert guard._users[111].in_flight == 1
    finally:
        finish.set()
        cancel_search(shutdown=True, wait_timeout=2)
        guard.release(111)


def test_music_query_over_500_characters_is_rejected_before_guard_or_provider():
    lyrics_service = MagicMock()
    bot, (execute_search, _, cancel_search) = make_handlers(lyrics_service)

    try:
        execute_search(900, "x" * 501, actor_id=900)
        lyrics_service.search.assert_not_called()
        assert any(
            "500 символов" in message_text
            for _chat_id, message_text, _kwargs in bot.sent
        )
    finally:
        cancel_search(shutdown=True, wait_timeout=1)



def test_lyric_fragment_does_not_fall_back_to_unrelated_direct_audio_search():
    lyrics_service = MagicMock()
    lyrics_service.search.return_value = {
        "candidates": [{
            "artist": "cuteplugg",
            "title": "Gи4иk",
            "_match_score": 1.0,
        }]
    }
    music_service = MagicMock()
    # A missing result value must not turn a lyric fragment into a direct audio query.
    music_service.search_candidates_with_fallback.return_value = None
    music_service.search.return_value = [{
        "title": "Mimimamumu мимимамуму",
        "artist": "1gog",
        "url": "https://example.com/unrelated-track",
        "duration": 120,
        "source": "Test",
    }]
    bot, (execute_search, _, cancel_search) = make_handlers(
        lyrics_service,
        music_service,
    )

    try:
        execute_search(
            901,
            "Я трахал суку ей было 40",
            actor_id=901,
        )

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(
            "Не удалось найти трек" in text
            for _chat_id, text, _kwargs in bot.sent
        ):
            time.sleep(0.01)

        music_service.search_candidates_with_fallback.assert_called_once()
        music_service.search.assert_not_called()
        assert any(
            "Не удалось найти трек" in text
            for _chat_id, text, _kwargs in bot.sent
        )
        assert not any(
            text.startswith("Выбери подходящую песню")
            for _chat_id, text, _kwargs in bot.sent
        )
    finally:
        cancel_search(shutdown=True, wait_timeout=1)


def test_selected_lyrics_candidate_uses_verified_candidate_audio_search():
    lyrics_service = MagicMock()
    selected_song = {
        "artist": "Artist One",
        "title": "Exact Song",
        "url": "https://genius.com/example",
        "_match_score": 0.95,
    }
    lyrics_service.search.return_value = {
        "candidates": [
            selected_song,
            {
                "artist": "Artist Two",
                "title": "Other Song",
                "url": "https://genius.com/other",
                "_match_score": 0.91,
            },
        ]
    }
    music_service = MagicMock()
    music_service.search_candidates_with_fallback.return_value = [{
        "artist": "Artist One",
        "title": "Exact Song",
        "url": "https://audio.example/exact-song",
        "duration": 120,
        "source": "Test",
    }]
    bot, (execute_search, _, cancel_search) = make_handlers(
        lyrics_service,
        music_service,
    )

    try:
        execute_search(902, "some lyric fragment", actor_id=902)

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(
            "Выбери нужную песню" in text
            for _chat_id, text, _kwargs in bot.sent
        ):
            time.sleep(0.01)

        callback = next(
            handler for _options, handler in bot.callback_handlers
            if handler.__name__ == "handle_song_candidate"
        )
        callback(SimpleNamespace(
            id="callback-1",
            message=SimpleNamespace(chat=SimpleNamespace(id=902)),
            from_user=SimpleNamespace(id=902),
            data="song_1_0",
        ))

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not music_service.search_candidates_with_fallback.called:
            time.sleep(0.01)

        assert music_service.search_candidates_with_fallback.called
        args, kwargs = music_service.search_candidates_with_fallback.call_args
        assert args[0] == [{
            "artist": selected_song["artist"],
            "title": selected_song["title"],
        }]
        assert music_service.search.called is False
    finally:
        cancel_search(shutdown=True, wait_timeout=1)


def test_single_candidate_search_delegates_original_query_fallback():
    lyrics_service = MagicMock()
    lyrics_service.search.return_value = {
        "candidates": [{
            "artist": "Exile, STOPBAN & DILBLIN",
            "title": "MiMiMaMaMu",
            "_match_score": 1.0,
        }]
    }
    music_service = MagicMock()
    music_service.search_candidates_with_fallback.return_value = [{
        "title": "MiMiMaMaMu",
        "artist": "Exile, STOPBAN & DILBLIN",
        "url": "https://example.com/mimimamamu",
        "duration": 120,
        "source": "Test",
    }]
    music_service.search.return_value = [{
        "title": "MiMiMaMaMu",
        "artist": "Exile, STOPBAN & DILBLIN",
        "url": "https://example.com/mimimamamu",
        "duration": 120,
        "source": "Test",
    }]
    bot, (execute_search, _, cancel_search) = make_handlers(
        lyrics_service,
        music_service,
    )

    try:
        execute_search(
            900,
            "Exile, STOPBAN & DILBLIN — MiMiMaMaMu",
            actor_id=900,
        )

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(
            text.startswith("Выбери подходящую песню")
            for _chat_id, text, _kwargs in bot.sent
        ):
            time.sleep(0.01)

        music_service.search_candidates_with_fallback.assert_called_once()
        args, kwargs = music_service.search_candidates_with_fallback.call_args
        assert len(args[0]) == 1
        assert args[0][0]["artist"] == "Exile, STOPBAN & DILBLIN"
        assert args[0][0]["title"] == "MiMiMaMaMu"
        assert args[0][0]["_match_score"] == 1.0
        assert args[1] == "Exile, STOPBAN & DILBLIN — MiMiMaMaMu"
        assert kwargs["max_results"] == 5
        # A generic MagicMock has no explicit cancel_event parameter, so the
        # handler intentionally omits it; production signatures are inspected.
        assert "cancel_event" not in kwargs
        assert any(
            text.startswith("Выбери подходящую песню")
            for _chat_id, text, _kwargs in bot.sent
        )
    finally:
        cancel_search(shutdown=True, wait_timeout=1)
