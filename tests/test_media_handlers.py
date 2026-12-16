import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import config
import handlers.media_handlers as media_handlers

import services.groq_usage as groq_usage


class _FakeQuotaManager:
    def reserve_chat(self, *_args):
        return "chat"

    def reserve_whisper(self, *_args):
        return "whisper"

    def finalize_chat(self, *_args):
        return None

    def finalize_whisper(self, *_args):
        return None

    def mark_dispatched(self, *_args, **_kwargs):
        return None

    def mark_rate_limited(self, *_args):
        return None

    def mark_uncertain(self, *_args):
        return None

    def observe_headers(self, *_args, **_kwargs):
        return None


@pytest.fixture(autouse=True)
def use_fake_groq_quota_manager(monkeypatch):
    monkeypatch.setattr(
        groq_usage,
        "get_quota_manager",
        lambda: _FakeQuotaManager(),
    )



class FakeBot:
    def __init__(self, download=None, file_size=4):
        self.handlers = {}
        self.download = download if download is not None else b"audio"
        self.file_size = file_size
        self.replies = []
        self.sent = []
        self.actions = []

    def message_handler(self, content_types=None, **_kwargs):
        def register(function):
            for content_type in content_types or []:
                self.handlers[content_type] = function
            return function
        return register

    def get_file(self, _file_id):
        return SimpleNamespace(file_path="remote/file", file_size=self.file_size)

    def download_file(self, _file_path):
        if isinstance(self.download, Exception):
            raise self.download
        return self.download

    def send_chat_action(self, chat_id, action, **_kwargs):
        self.actions.append((chat_id, action))
        return None

    def reply_to(self, message, text, **_kwargs):
        self.replies.append((message.chat.id, text))

    def send_message(self, chat_id, text, **_kwargs):
        self.sent.append((chat_id, text))


def make_voice_message():
    return SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", last_name=None, username="tester"),
        message_id=1,
        date=None,
        caption=None,
        voice=SimpleNamespace(duration=5, file_id="same-file", file_unique_id="same-file"),
    )


def register(
    bot,
    music_service=None,
    request_guard=None,
    cancel_music_search=None,
    cancel_popular_search=None,
    ai_service=None,
):
    media_handlers.register_media_handlers(
        bot=bot,
        ai_service=ai_service or MagicMock(),
        groq_client=MagicMock(),
        music_service=music_service or MagicMock(),
        request_guard=request_guard,
        cancel_music_search=cancel_music_search,
        cancel_popular_search=cancel_popular_search,
    )


def test_shazam_recognition_remembers_song_for_the_message_author(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    music_service = MagicMock()
    music_service.recognize.return_value = {
        "artist": "Shazam Artist",
        "title": "Recognized Track",
    }
    ai_service = MagicMock()

    register(bot, music_service=music_service, ai_service=ai_service)
    bot.handlers["voice"](make_voice_message())

    ai_service.remember_song.assert_called_once_with(
        100,
        {"artist": "Shazam Artist", "title": "Recognized Track"},
        actor_id=200,
    )
    assert bot.replies[-1][1].endswith("Shazam Artist — Recognized Track")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("media_type", ["voice", "photo", "sticker", "video"])
def test_media_message_cancels_popular_artist_mode(media_type, monkeypatch):
    bot = FakeBot()
    cancelled = []
    cancel_popular_search = MagicMock(
        side_effect=lambda **kwargs: cancelled.append(kwargs)
    )
    monkeypatch.setattr(media_handlers, "_download_file_bytes", lambda *_args, **_kwargs: b"image")
    monkeypatch.setattr(media_handlers, "_describe_image", lambda *_args, **_kwargs: "описание")
    monkeypatch.setattr(media_handlers, "process_ai_message", MagicMock())
    register(bot, cancel_popular_search=cancel_popular_search)

    message = make_voice_message()
    if media_type == "voice":
        message.voice.duration = config.MAX_VOICE_DURATION + 1
    elif media_type == "photo":
        message.photo = [SimpleNamespace(file_id="photo")]
    elif media_type == "sticker":
        message.sticker = SimpleNamespace(
            file_id="sticker",
            thumbnail=None,
            emoji="",
        )
    else:
        message.video = SimpleNamespace(file_id="video")

    bot.handlers[media_type](message)

    assert cancelled == [{"chat_id": 100, "actor_id": 200}]


def test_voice_permission_denied_returns_provider_notice_without_traceback(
    tmp_path,
    monkeypatch,
    caplog,
):
    class FakePermissionDeniedError(Exception):
        pass

    monkeypatch.setattr(media_handlers, "PermissionDeniedError", FakePermissionDeniedError)
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    music_service = MagicMock()
    music_service.recognize.return_value = None
    monkeypatch.setattr(
        media_handlers,
        "audio_transcription",
        MagicMock(side_effect=FakePermissionDeniedError("provider forbidden")),
    )
    register(bot, music_service=music_service)

    bot.handlers["voice"](make_voice_message())

    assert bot.replies[-1][1] == (
        "Голосовой сервис ИИ временно недоступен со стороны провайдера. "
        "Попробуй написать текстом."
    )
    assert "PROVIDER_FORBIDDEN" in caplog.text
    assert "Traceback" not in caplog.text
    assert list(tmp_path.iterdir()) == []


def test_voice_partial_download_failure_still_removes_temp_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot(download=OSError("network interrupted"))
    register(bot)

    bot.handlers["voice"](make_voice_message())

    assert list(tmp_path.iterdir()) == []
    assert bot.replies
    assert "Не получилось распознать" in bot.replies[-1][1]


def test_voice_uses_distinct_temp_files_for_same_telegram_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    entered = threading.Barrier(2)
    observed_paths = []
    observed_lock = threading.Lock()

    class BlockingRecognizer:
        def recognize(self, path):
            path = Path(path)
            with observed_lock:
                observed_paths.append(path)
            assert path.is_file()
            entered.wait(timeout=2)
            return {"artist": "Artist", "title": "Track"}

    bot = FakeBot()
    register(bot, music_service=BlockingRecognizer())
    handler = bot.handlers["voice"]

    threads = [
        threading.Thread(target=handler, args=(make_voice_message(),))
        for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)

    assert all(not thread.is_alive() for thread in threads)
    assert len(observed_paths) == 2
    assert observed_paths[0] != observed_paths[1]
    assert list(tmp_path.iterdir()) == []


def test_download_rejects_advertised_oversized_file_before_transfer():
    bot = FakeBot(download=b"ignored", file_size=media_handlers.MAX_MEDIA_DOWNLOAD_BYTES + 1)

    with pytest.raises(ValueError, match="Размер медиафайла"):
        media_handlers._download_file_bytes(bot, "file-id")

    assert bot.download == b"ignored"


def test_download_rejects_actual_oversized_payload():
    bot = FakeBot(
        download=b"x" * (media_handlers.MAX_MEDIA_DOWNLOAD_BYTES + 1),
        file_size=1,
    )

    with pytest.raises(ValueError, match="Размер загруженного"):
        media_handlers._download_file_bytes(bot, "file-id")


def test_image_pixel_limit_is_checked_before_groq_call(monkeypatch):
    class FakeImage:
        size = (5001, 5001)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    monkeypatch.setattr(media_handlers.Image, "open", lambda *_args, **_kwargs: FakeImage())
    groq_client = MagicMock()

    with pytest.raises(ValueError, match="разрешение"):
        media_handlers._describe_image(groq_client, b"image", "describe")

    groq_client.chat.completions.create.assert_not_called()


def test_media_guard_is_released_when_handler_raises(monkeypatch):
    class Guard:
        released = []

        def try_acquire(self, *_args, **_kwargs):
            return SimpleNamespace(allowed=True)

        def release(self, user_id):
            self.released.append(user_id)

    guard = Guard()
    bot = FakeBot()
    register(bot, request_guard=guard)
    monkeypatch.setattr(
        media_handlers,
        "process_ai_message",
        MagicMock(side_effect=RuntimeError("simulated AI failure")),
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", last_name=None, username="tester"),
        message_id=2,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )

    with pytest.raises(RuntimeError, match="simulated AI failure"):
        bot.handlers["photo"](message)

    assert guard.released == [200]


def test_media_groq_requests_disable_retries_and_use_bounded_timeout():
    groq_client = MagicMock()

    media_handlers._media_groq_client(groq_client)

    groq_client.with_options.assert_called_once_with(
        timeout=media_handlers.MEDIA_AI_TIMEOUT_SECONDS,
        max_retries=0,
    )


def test_voice_falls_back_to_whisper_and_cleans_temp_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    music_service = MagicMock()
    music_service.recognize.return_value = None
    groq_client = MagicMock()
    media_client = MagicMock()
    media_client.audio.transcriptions.create.return_value = "Распознанная речь"
    groq_client.with_options.return_value = media_client
    incoming_events = []
    event_order = []
    register_ai = MagicMock(
        side_effect=lambda *_args, **_kwargs: event_order.append("OUT")
    )
    monkeypatch.setattr(media_handlers, "process_ai_message", register_ai)

    def record_incoming(event, *_args, **_kwargs):
        incoming_events.append(event)
        event_order.append("IN")

    monkeypatch.setattr(media_handlers.user_logger, "info", record_incoming)

    media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=groq_client,
        music_service=music_service,
    )

    bot.handlers["voice"](make_voice_message())

    music_service.recognize.assert_called_once()
    groq_client.with_options.assert_called_once_with(
        timeout=media_handlers.MEDIA_AI_TIMEOUT_SECONDS,
        max_retries=0,
    )
    media_client.audio.transcriptions.create.assert_called_once()
    assert register_ai.call_args.args[3] == "Распознанная речь"
    assert len(incoming_events) == 1
    assert incoming_events[0] == (
        'IN | chat=100 | user_id=200 | msg=1 | type=voice | '
        'text="Распознанная речь"'
    )
    assert "tester" not in incoming_events[0]
    assert event_order == ["IN", "OUT"]
    assert list(tmp_path.iterdir()) == []


def test_photo_success_sends_vision_description_and_caption_to_ai(monkeypatch):
    import io
    from PIL import Image

    image_buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(image_buffer, format="PNG")
    bot = FakeBot(download=image_buffer.getvalue())

    groq_client = MagicMock()
    media_client = MagicMock()
    media_client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Белый квадрат"))]
    )
    groq_client.with_options.return_value = media_client
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)

    media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=groq_client,
        music_service=MagicMock(),
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", last_name=None, username="tester"),
        message_id=3,
        date=None,
        caption="Что на изображении?",
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)

    prompt = process_ai.call_args.args[3]
    assert "Белый квадрат" in prompt
    assert "Что на изображении?" in prompt
    groq_client.with_options.assert_called_once_with(
        timeout=media_handlers.MEDIA_AI_TIMEOUT_SECONDS,
        max_retries=0,
    )


def test_voice_rejects_transcription_over_request_guard_limit(tmp_path, monkeypatch):
    from security.request_guard import RequestGuard

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    music_service = MagicMock()
    music_service.recognize.return_value = None
    groq_client = MagicMock()
    media_client = MagicMock()
    media_client.audio.transcriptions.create.return_value = "очень длинный распознанный текст"
    groq_client.with_options.return_value = media_client
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    incoming_events = []
    monkeypatch.setattr(
        media_handlers.user_logger,
        "info",
        lambda event, *_args, **_kwargs: incoming_events.append(event),
    )

    guard = RequestGuard(min_interval_seconds=0, max_text_length=10)
    media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=groq_client,
        music_service=music_service,
        request_guard=guard,
    )

    bot.handlers["voice"](make_voice_message())

    process_ai.assert_not_called()
    assert any("слишком длинный" in reply.lower() for _, reply in bot.replies)
    assert len(incoming_events) == 1
    assert incoming_events[0] == (
        'IN | chat=100 | user_id=200 | msg=1 | type=voice | '
        'text="очень длинный распознанный текст"'
    )
    assert list(tmp_path.iterdir()) == []



def test_anonymous_video_sender_cannot_cancel_other_group_users_music_search():
    bot = FakeBot()
    cancel_music_search = MagicMock()
    register(bot, cancel_music_search=cancel_music_search)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=None,
        message_id=10,
        date=None,
        text=None,
    )

    bot.handlers["video"](message)

    cancel_music_search.assert_not_called()
    assert bot.replies

def test_media_music_search_transfers_existing_request_guard_lease(monkeypatch):
    from security.request_guard import RequestGuard

    guard = RequestGuard(
        requests_per_minute=2,
        min_interval_seconds=60,
        max_concurrent_per_user=1,
    )
    bot = FakeBot()
    monkeypatch.setattr(
        media_handlers,
        "_download_file_bytes",
        lambda *_args, **_kwargs: b"image-bytes",
    )
    monkeypatch.setattr(
        media_handlers,
        "_describe_image",
        lambda *_args, **_kwargs: "Описание изображения",
    )

    reservation_state = {}

    def start_music_search(chat_id, query, *, actor_id=None, guard_checked=False):
        reservation_state.update(
            chat_id=chat_id,
            query=query,
            actor_id=actor_id,
            guard_checked=guard_checked,
            in_flight=guard._users[actor_id].in_flight,
            requests=sum(len(items) for items in guard._users[actor_id].requests.values()),
        )
        # Leave the reservation active to model ownership by the music worker.

    def process_ai(
        _bot,
        _ai_service,
        chat_id,
        user_text,
        *,
        on_music_search=None,
        **_kwargs,
    ):
        assert user_text.startswith("[Фото:")
        on_music_search(
            chat_id,
            "найденная песня",
            actor_id=200,
        )

    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
        music_service=MagicMock(),
        on_music_search=start_music_search,
        request_guard=guard,
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=SimpleNamespace(
            id=200,
            first_name="Test",
            last_name=None,
            username="tester",
        ),
        message_id=90,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)

    assert reservation_state == {
        "chat_id": -100123,
        "query": "найденная песня",
        "actor_id": 200,
        "guard_checked": True,
        "in_flight": 1,
        "requests": 1,
    }
    # The outer media handler must not release a slot owned by the worker.
    assert guard._users[200].in_flight == 1

    guard.release(200)
    assert guard._users[200].in_flight == 0

def test_anonymous_media_music_search_keeps_session_anonymous_and_guard_chat_scoped(monkeypatch):
    from security.request_guard import RequestGuard

    chat_id = -100123
    guard_id = abs(chat_id)
    guard = RequestGuard(
        requests_per_minute=2,
        min_interval_seconds=60,
        max_concurrent_per_user=1,
    )
    bot = FakeBot()
    monkeypatch.setattr(
        media_handlers,
        "_download_file_bytes",
        lambda *_args, **_kwargs: b"image-bytes",
    )
    monkeypatch.setattr(
        media_handlers,
        "_describe_image",
        lambda *_args, **_kwargs: "Описание изображения",
    )

    received = {}

    def start_music_search(
        received_chat_id,
        query,
        *,
        actor_id=None,
        guard_checked=False,
    ):
        received.update(
            chat_id=received_chat_id,
            query=query,
            actor_id=actor_id,
            guard_checked=guard_checked,
        )

    def process_ai(
        _bot,
        _ai_service,
        chat,
        _user_text,
        *,
        on_music_search=None,
        **_kwargs,
    ):
        on_music_search(chat, "анонимная песня", actor_id=None)

    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
        music_service=MagicMock(),
        on_music_search=start_music_search,
        request_guard=guard,
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=None,
        message_id=91,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)

    assert received == {
        "chat_id": chat_id,
        "query": "анонимная песня",
        "actor_id": None,
        "guard_checked": True,
    }
    assert guard._users[guard_id].in_flight == 1
    assert sum(len(items) for items in guard._users[guard_id].requests.values()) == 1

    guard.release(guard_id)
    assert guard._users[guard_id].in_flight == 0




def test_photo_rate_limit_rejects_before_download_or_vision(monkeypatch):
    from security.request_guard import RequestGuard

    bot = FakeBot()
    downloads = []
    monkeypatch.setattr(
        media_handlers,
        "_download_file_bytes",
        lambda *_args, **_kwargs: downloads.append("download") or b"image",
    )
    monkeypatch.setattr(media_handlers, "_describe_image", lambda *_args, **_kwargs: "описание")
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    guard = RequestGuard(
        request_limits={"photo": 1},
        min_interval_seconds=0,
    )
    register(bot, request_guard=guard)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", username="tester"),
        message_id=22,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)
    bot.handlers["photo"](message)

    assert downloads == ["download"]
    assert process_ai.call_count == 1
    assert "фотографий" in bot.sent[-1][1].lower()
    assert "через" in bot.sent[-1][1].lower()


def test_sticker_uses_its_own_six_per_minute_bucket(monkeypatch):
    from security.request_guard import RequestGuard

    bot = FakeBot()
    downloads = []
    monkeypatch.setattr(
        media_handlers,
        "_download_file_bytes",
        lambda *_args, **_kwargs: downloads.append("download") or b"image",
    )
    monkeypatch.setattr(media_handlers, "_describe_image", lambda *_args, **_kwargs: "эмоция")
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    guard = RequestGuard(
        request_limits={"sticker": 6},
        min_interval_seconds=0,
    )
    register(bot, request_guard=guard)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", username="tester"),
        message_id=23,
        date=None,
        caption=None,
        sticker=SimpleNamespace(
            file_id="sticker",
            thumbnail=None,
            emoji="",
        ),
    )

    for _ in range(7):
        bot.handlers["sticker"](message)

    assert downloads == ["download"] * 6
    assert process_ai.call_count == 6
    assert bot.sent
    assert "стикеров" in bot.sent[-1][1]


@pytest.mark.parametrize(
    ("recognition_result", "recognition_error", "expected_error"),
    [
        (None, None, None),
        ({"artist": "Artist", "title": "Track"}, None, False),
        (None, RuntimeError("Shazam unavailable"), True),
    ],
)
def test_voice_music_recognition_metrics_ignore_no_match_but_record_provider_errors(
    tmp_path, monkeypatch, recognition_result, recognition_error, expected_error
):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    music_service = MagicMock()

    def recognize(*_args, **_kwargs):
        if recognition_error is not None:
            raise recognition_error
        return recognition_result

    music_service.recognize.side_effect = recognize
    recorded = []
    monkeypatch.setattr(
        media_handlers,
        "_record_media_feature",
        lambda feature, *, is_error, user_id: recorded.append(
            (feature, is_error, user_id)
        ),
    )
    monkeypatch.setattr(
        media_handlers,
        "audio_transcription",
        lambda *_args, **_kwargs: "обычная речь",
    )
    media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
        music_service=music_service,
    )

    bot.handlers["voice"](make_voice_message())

    if expected_error is None:
        assert recorded == []
    else:
        assert recorded == [("music_recognition", expected_error, 200)]


@pytest.mark.parametrize(
    ("transcription_result", "transcription_error"),
    [
        ("", None),
        (None, None),
        (None, RuntimeError("Whisper unavailable")),
    ],
)
def test_voice_logs_one_in_event_when_transcription_is_empty_or_fails(
    tmp_path,
    monkeypatch,
    transcription_result,
    transcription_error,
):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    music_service = MagicMock()
    music_service.recognize.return_value = None
    incoming_events = []
    monkeypatch.setattr(
        media_handlers.user_logger,
        "info",
        lambda event, *_args, **_kwargs: incoming_events.append(event),
    )

    def transcribe(*_args, **_kwargs):
        if transcription_error is not None:
            raise transcription_error
        return transcription_result

    monkeypatch.setattr(media_handlers, "audio_transcription", transcribe)
    media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
        music_service=music_service,
    )

    bot.handlers["voice"](make_voice_message())

    assert len(incoming_events) == 1
    assert incoming_events[0] == (
        "IN | chat=100 | user_id=200 | msg=1 | type=voice | text=-"
    )
    assert list(tmp_path.iterdir()) == []


def test_rejected_voice_request_is_omitted_from_ingress_log(monkeypatch):
    bot = FakeBot()
    incoming_events = []
    monkeypatch.setattr(
        media_handlers.user_logger,
        "info",
        lambda event, *_args, **_kwargs: incoming_events.append(event),
    )

    class RejectingGuard:
        max_text_length = 100

        def try_acquire(self, *_args, **_kwargs):
            return SimpleNamespace(allowed=False, reason="busy")

    register(bot, request_guard=RejectingGuard())
    bot.handlers["voice"](make_voice_message())

    assert incoming_events == []


def test_parallel_voice_transcriptions_keep_text_and_user_ids_isolated(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    barrier = threading.Barrier(2)
    bot = FakeBot()
    music_service = MagicMock()
    music_service.recognize.return_value = None
    incoming_events = []
    event_lock = threading.Lock()

    def download(_bot, file_id):
        return file_id.encode("utf-8")

    def transcribe(_client, *, file, **_kwargs):
        barrier.wait(timeout=3)
        return file.read().decode("utf-8")

    monkeypatch.setattr(media_handlers, "_download_file_bytes", download)
    monkeypatch.setattr(media_handlers, "audio_transcription", transcribe)

    def record_incoming(event, *_args, **_kwargs):
        with event_lock:
            incoming_events.append(event)

    monkeypatch.setattr(media_handlers.user_logger, "info", record_incoming)
    monkeypatch.setattr(media_handlers, "process_ai_message", MagicMock())

    media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
        music_service=music_service,
    )
    messages = []
    for user_id in (200, 201):
        message = make_voice_message()
        message.from_user.id = user_id
        message.message_id = user_id
        message.voice.file_id = f"recognized-{user_id}"
        messages.append(message)

    threads = [
        threading.Thread(target=bot.handlers["voice"], args=(message,))
        for message in messages
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert len(incoming_events) == 2
    assert any("user_id=200" in event and 'text="recognized-200"' in event for event in incoming_events)
    assert any("user_id=201" in event and 'text="recognized-201"' in event for event in incoming_events)
    assert list(tmp_path.iterdir()) == []


def test_voice_whisper_quota_failure_uses_feature_specific_notice_and_user_error_log(
    tmp_path,
    monkeypatch,
):
    from storage.sqlite_groq_quota import GroqQuotaExceeded

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    music_service = MagicMock()
    music_service.recognize.return_value = None
    user_errors = []
    monkeypatch.setattr(
        media_handlers.user_logger,
        "error",
        lambda event, *args: user_errors.append(event % args if args else event),
    )
    monkeypatch.setattr(
        media_handlers,
        "audio_transcription",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            GroqQuotaExceeded("whisper-large-v3", "requests_per_minute", 30)
        ),
    )
    register(bot, music_service=music_service)

    bot.handlers["voice"](make_voice_message())

    assert bot.sent[-1][1].startswith("Распознавание голосовых временно ограничено.")
    assert "requests_per_minute" not in bot.sent[-1][1]
    assert user_errors == [
        "ERROR | chat=100 | user_id=200 | reason=whisper_quota_exceeded"
    ]
    assert list(tmp_path.iterdir()) == []


def test_voice_processing_failure_records_neutral_user_error(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    music_service = MagicMock()
    music_service.recognize.return_value = None
    user_errors = []
    monkeypatch.setattr(
        media_handlers.user_logger,
        "error",
        lambda event, *args: user_errors.append(event % args if args else event),
    )
    monkeypatch.setattr(
        media_handlers,
        "audio_transcription",
        MagicMock(side_effect=RuntimeError("private transcription detail")),
    )
    register(bot, music_service=music_service)

    bot.handlers["voice"](make_voice_message())

    assert bot.replies[-1][1] == "Не получилось распознать голосовое сообщение."
    assert "private transcription detail" not in bot.replies[-1][1]
    assert user_errors == [
        "ERROR | chat=100 | user_id=200 | reason=voice_processing_failed"
    ]
    assert list(tmp_path.iterdir()) == []



def test_photo_keeps_one_typing_status_through_vision_and_ai(monkeypatch):
    bot = FakeBot()
    lifecycle = {"started": False, "stopped": False}
    typing_status = object()

    class TrackingStatus:
        def __init__(self, _bot, _chat_id):
            pass

        def __enter__(self):
            lifecycle["started"] = True
            return typing_status

        def __exit__(self, *_args):
            lifecycle["stopped"] = True

    monkeypatch.setattr(media_handlers, "TypingStatus", TrackingStatus)
    monkeypatch.setattr(media_handlers, "_download_file_bytes", lambda *_args: b"image")
    monkeypatch.setattr(media_handlers, "_describe_image", lambda *_args: "описание")

    def process_ai(*_args, **kwargs):
        assert lifecycle == {"started": True, "stopped": False}
        assert kwargs["typing_status"] is typing_status

    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
        music_service=MagicMock(),
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", username="tester"),
        message_id=10,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)

    assert lifecycle == {"started": True, "stopped": True}
    assert bot.actions == []


def test_voice_keeps_one_typing_status_through_transcription_and_ai(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    lifecycle = {"started": False, "stopped": False}
    typing_status = object()

    class TrackingStatus:
        def __init__(self, _bot, _chat_id):
            pass

        def __enter__(self):
            lifecycle["started"] = True
            return typing_status

        def __exit__(self, *_args):
            lifecycle["stopped"] = True

    music_service = MagicMock()
    music_service.recognize.return_value = None
    monkeypatch.setattr(media_handlers, "TypingStatus", TrackingStatus)
    monkeypatch.setattr(media_handlers, "_download_file_bytes", lambda *_args: b"voice")
    monkeypatch.setattr(media_handlers, "audio_transcription", lambda *_args, **_kwargs: "распознанная речь")

    def process_ai(*_args, **kwargs):
        assert lifecycle == {"started": True, "stopped": False}
        assert kwargs["typing_status"] is typing_status

    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
        music_service=music_service,
    )

    bot.handlers["voice"](make_voice_message())

    assert lifecycle == {"started": True, "stopped": True}
    assert bot.actions == []



def test_daily_whisper_quota_disables_voice_only(tmp_path, monkeypatch):
    from storage.sqlite_groq_quota import GroqQuotaExceeded

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    music_service = MagicMock()
    music_service.recognize.return_value = None
    monkeypatch.setattr(
        media_handlers,
        "audio_transcription",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            GroqQuotaExceeded("whisper-large-v3", "audio_seconds_per_day", 3600)
        ),
    )
    register(bot, music_service=music_service)

    message = make_voice_message()
    message.chat.id = 101
    bot.handlers["voice"](message)

    notice = bot.sent[-1][1]
    assert "дневная квота исчерпана" in notice
    assert "Текстовые сообщения и фотографии по-прежнему работают" in notice
    assert list(tmp_path.iterdir()) == []


def test_daily_vision_quota_rejects_photo_without_falling_back_to_chat(monkeypatch):
    from storage.sqlite_groq_quota import GroqQuotaExceeded

    bot = FakeBot()
    monkeypatch.setattr(
        media_handlers,
        "_download_file_bytes",
        lambda *_args, **_kwargs: b"image",
    )
    monkeypatch.setattr(
        media_handlers,
        "_describe_image",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            GroqQuotaExceeded("vision-model", "tokens_per_day", 3600)
        ),
    )
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    register(bot)

    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", username="tester"),
        message_id=11,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )
    bot.handlers["photo"](message)

    process_ai.assert_not_called()
    assert "Обработка фотографий временно недоступна" in bot.sent[-1][1]
    assert "текстовые сообщения и голосовые сообщения" in bot.sent[-1][1].lower()


def test_photo_request_is_counted_once_across_media_and_ai_handlers(monkeypatch):
    from security.request_guard import RequestGuard

    bot = FakeBot()
    monkeypatch.setattr(media_handlers, "_download_file_bytes", lambda *_args, **_kwargs: b"image")
    monkeypatch.setattr(media_handlers, "_describe_image", lambda *_args, **_kwargs: "описание")
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    guard = RequestGuard(
        request_limits={"photo": 3},
        warning_thresholds={"photo": 3},
        min_interval_seconds=0,
    )
    register(bot, request_guard=guard)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", username="tester"),
        message_id=24,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)

    assert len(guard._users[200].requests["photo"]) == 1
    assert process_ai.call_count == 1
    assert process_ai.call_args.kwargs["guard_checked"] is True
    assert process_ai.call_args.kwargs["guard_decision"].allowed is True



def test_voice_reply_to_text_passes_reply_context_without_redownloading_reply(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    music_service = MagicMock()
    music_service.recognize.return_value = None
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    monkeypatch.setattr(media_handlers, "_download_file_bytes", lambda *_args, **_kwargs: b"voice")
    monkeypatch.setattr(media_handlers, "audio_transcription", lambda *_args, **_kwargs: "Что за песня?")
    message = make_voice_message()
    message.reply_to_message = SimpleNamespace(
        text="A long lyric fragment from the song",
        caption=None,
    )
    register(bot, music_service=music_service)

    bot.handlers["voice"](message)

    assert process_ai.call_args.kwargs["routing_context"] == "A long lyric fragment from the song"
    assert list(tmp_path.iterdir()) == []
