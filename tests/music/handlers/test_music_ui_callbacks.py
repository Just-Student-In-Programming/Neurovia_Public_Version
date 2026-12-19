import hashlib
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from handlers import music_handlers
from handlers.keyboards import MUSIC_BUTTON_ALIASES, SYSTEM_REPLY_BUTTONS
from services.mode_manager import ModeManager


class FakeBot:
    def __init__(self):
        self.message_handlers = []
        self.callback_handlers = []
        self.sent = []
        self.deleted = []
        self.answered = []
        self.answered_details = []
        self.edited = []
        self.edited_markup = []
        self._message_id = 100
        self.sent_event = threading.Event()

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
        self._message_id += 1
        message = SimpleNamespace(message_id=self._message_id)
        self.sent.append((chat_id, text, kwargs, message))
        self.sent_event.set()
        return message

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    def edit_message_text(self, text, *, chat_id, message_id, **kwargs):
        self.edited.append((chat_id, message_id, text, kwargs))

    def edit_message_reply_markup(self, *, chat_id, message_id, reply_markup=None):
        self.edited_markup.append((chat_id, message_id, reply_markup))

    def reply_to(self, message, text, **kwargs):
        self.sent.append((message.chat.id, text, kwargs, None))

    def answer_callback_query(self, callback_id, **kwargs):
        self.answered.append(callback_id)
        self.answered_details.append((callback_id, kwargs))


def make_environment(cancel_popular_search=None):
    bot = FakeBot()
    pending = ModeManager()
    lyrics_service = MagicMock()
    ai_service = MagicMock()
    register_music = music_handlers.register_music_handlers(
        bot,
        ai_service=ai_service,
        music_service=MagicMock(),
        lyrics_service=lyrics_service,
        music_pending=pending,
        cancel_popular_search=cancel_popular_search,
    )
    bot.lyrics_service = lyrics_service
    bot.ai_service = ai_service
    show_menu = next(
        function
        for options, function in bot.message_handlers
        if options.get("func") is not None
        and options["func"](SimpleNamespace(
            text="Поиск музыки",
            chat=SimpleNamespace(id=-100123),
            from_user=SimpleNamespace(id=111),
        ))
    )
    handle_music_callback = next(
        function
        for options, function in bot.callback_handlers
        if options.get("func") is not None
        and options["func"](SimpleNamespace(data="music_continue"))
    )
    return bot, pending, show_menu, handle_music_callback, register_music


def make_message(chat_id, user_id):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(
            id=user_id,
            first_name=f"User {user_id}",
            last_name=None,
            username=None,
        ),
        text="Поиск музыки",
    )


def make_callback(chat_id, user_id, message_id, action, callback_id):
    return SimpleNamespace(
        id=callback_id,
        data=f"music_{action}",
        message=SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            message_id=message_id,
        ),
        from_user=SimpleNamespace(id=user_id),
    )


def test_genius_lyrics_record_id_is_compact_and_deterministic():
    url = "https://genius.com/artist-track-lyrics"
    first = music_handlers._genius_lyrics_record_id("Artist", "Track", url)
    second = music_handlers._genius_lyrics_record_id(" ARTIST ", "TRACK", url)
    normalized_artist, normalized_title = music_handlers._normalise_track_identity(
        "Artist", "Track"
    )
    expected = "g" + hashlib.sha256(
        f"{normalized_artist}\0{normalized_title}\0{url}".encode("utf-8")
    ).hexdigest()[:20]

    assert first == second == expected
    assert first.startswith("g")
    assert len(first) == 21
    assert len(f"music_lyrics_page_{first}_1_123456789".encode("utf-8")) <= 64


def test_long_audio_refinement_detects_english_and_russian_variants():
    session = music_handlers.MusicSearchSession(
        session_id=321,
        cancel_event=threading.Event(),
        owner_id=111,
        phase="audio_candidates",
        clues=["Artist Track"],
    )

    assert music_handlers._detect_session_music_variant(
        session, "найди эту песню в speed up"
    ) == "speed up"
    assert music_handlers._detect_session_music_variant(
        session, "найди эту песню в ускоренной версии"
    ) == "speed up"
    assert not music_handlers._should_ignore_long_audio_refinement(
        session, "найди эту песню в speed up"
    )
    assert not music_handlers._should_ignore_long_audio_refinement(
        session, "найди эту песню в ускоренной версии"
    )
    assert music_handlers._should_ignore_long_audio_refinement(
        session, "пожалуйста, расскажи мне подробнее"
    )


def test_music_menu_accepts_current_and_legacy_reply_button_labels():
    bot = FakeBot()
    music_handlers.register_music_handlers(
        bot,
        ai_service=MagicMock(),
        music_service=MagicMock(),
        lyrics_service=MagicMock(),
        music_pending=ModeManager(),
    )
    predicate = next(
        options["func"]
        for options, _handler in bot.message_handlers
        if options.get("func") is not None
        and options["func"](SimpleNamespace(text="Поиск музыки"))
    )

    for label in MUSIC_BUTTON_ALIASES:
        assert predicate(SimpleNamespace(text=label)) is True
        assert label in SYSTEM_REPLY_BUTTONS


def test_music_reject_markup_is_omitted_without_a_valid_session_owner():
    for owner_id in (None, 0, -1, True):
        session = music_handlers.MusicSearchSession(
            session_id=123,
            cancel_event=threading.Event(),
            owner_id=owner_id,
        )
        assert music_handlers._build_music_reject_markup(session) is None

    session = music_handlers.MusicSearchSession(
        session_id=123,
        cancel_event=threading.Event(),
        owner_id=456,
    )
    markup = music_handlers._build_music_reject_markup(session)
    callback_data = markup.keyboard[0][0].callback_data
    assert callback_data == "music_reject_123_456"
    assert "None" not in callback_data


def test_anonymous_group_sender_gets_single_message_music_guidance():
    bot, _pending, show_menu, _handle_callback, _register_music = make_environment()
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=SimpleNamespace(id=1087968824, username="GroupAnonymousBot"),
        sender_chat=SimpleNamespace(id=-100123),
        text="Поиск музыки",
    )

    show_menu(message)

    assert len(bot.sent) == 1
    assert "Отправь запрос целиком одним сообщением" in bot.sent[0][1]
    assert bot.sent[0][2].get("reply_markup") is None


def test_group_user_cannot_activate_mode_from_another_users_music_menu(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id = -100123
    alice_id = 111
    bob_id = 222
    bot, pending, show_menu, handle_callback, _ = make_environment()

    show_menu(make_message(chat_id, alice_id))
    alice_screen = bot.sent[-1][3]
    alice_continue = make_callback(
        chat_id,
        bob_id,
        alice_screen.message_id,
        "continue",
        "bob-foreign-click",
    )

    handle_callback(alice_continue)

    assert pending.get((chat_id, alice_id)) is None
    assert pending.get((chat_id, bob_id)) is None
    assert len(bot.sent) == 1
    assert bot.answered == ["bob-foreign-click"]


def test_stale_music_menu_callback_cannot_change_users_active_mode(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id = -100123
    alice_id = 111
    bot, pending, show_menu, handle_callback, _ = make_environment()

    show_menu(make_message(chat_id, alice_id))
    old_screen = bot.sent[-1][3]

    handle_callback(make_callback(
        chat_id,
        alice_id,
        old_screen.message_id,
        "search",
        "alice-search",
    ))
    assert pending.get((chat_id, alice_id)) == "search"
    current_message_count = len(bot.sent)
    current_session_id = pending.get_session_id((chat_id, alice_id))

    # Replaying an old menu button must not replace the active search mode.
    handle_callback(make_callback(
        chat_id,
        alice_id,
        old_screen.message_id,
        "continue",
        "alice-stale-continue",
    ))

    assert pending.get((chat_id, alice_id)) == "search"
    assert pending.get_session_id((chat_id, alice_id)) == current_session_id
    assert len(bot.sent) == current_message_count
    assert bot.answered == ["alice-search", "alice-stale-continue"]

def test_callback_without_telegram_user_id_cannot_activate_anonymous_music_scope(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id = -100123
    alice_id = 111
    bot, pending, show_menu, handle_callback, _ = make_environment()

    show_menu(make_message(chat_id, alice_id))
    alice_screen = bot.sent[-1][3]
    anonymous_callback = SimpleNamespace(
        id="anonymous-callback",
        data="music_continue",
        message=SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            message_id=alice_screen.message_id,
        ),
        from_user=None,
    )

    handle_callback(anonymous_callback)

    assert pending.get((chat_id, alice_id)) is None
    assert pending.get((chat_id, 0)) is None
    assert len(bot.sent) == 1
    assert bot.answered == ["anonymous-callback"]

def test_music_callback_filters_ignore_updates_without_callback_data():
    bot, _pending, _show_menu, _handle_callback, _handlers = make_environment()

    for options, _handler in bot.callback_handlers:
        predicate = options.get("func")
        if predicate is not None:
            assert predicate(SimpleNamespace(data=None)) is False

def test_opening_music_menu_cancels_users_pending_top10_prompt(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    cancel_popular_search = MagicMock()
    bot, _pending, show_menu, _handle_callback, _ = make_environment(
        cancel_popular_search=cancel_popular_search,
    )
    chat_id = -100123
    user_id = 111

    show_menu(make_message(chat_id, user_id))

    cancel_popular_search.assert_called_once_with(
        chat_id=chat_id,
        actor_id=user_id,
    )


def test_cancel_command_clears_users_pending_top10_prompt():
    cancel_popular_search = MagicMock()
    bot, _pending, _show_menu, _handle_callback, _ = make_environment(
        cancel_popular_search=cancel_popular_search,
    )
    cancel_handler = next(
        function
        for options, function in bot.message_handlers
        if options.get("commands") == ["cancel"]
    )
    message = make_message(-100123, 111)
    message.message_id = 88
    message.date = None
    message.caption = None
    message.text = "/cancel"

    cancel_handler(message)

    cancel_popular_search.assert_called_once_with(
        chat_id=-100123,
        actor_id=111,
    )


def test_music_menu_has_exactly_three_requested_actions(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    bot, _pending, show_menu, _handle_callback, _ = make_environment()
    show_menu(make_message(-100123, 111))
    markup = bot.sent[-1][2]["reply_markup"]
    labels = [button.text for row in markup.keyboard for button in row]
    callbacks = [button.callback_data for row in markup.keyboard for button in row]
    assert labels == ["Найти и скачать песню", "Получить весь текст песни", "Продолжить песню"]
    assert callbacks == ["music_search", "music_lyrics", "music_continue"]


def test_lyrics_pages_prefer_paragraph_and_line_boundaries():
    text = ("Куплет первая строка.\nКуплет вторая строка.\n\n"
            "Припев первая строка.\nПрипев вторая строка.")
    pages = music_handlers.split_lyrics_pages(text, max_chars=48)
    assert pages == [
        "Куплет первая строка.\nКуплет вторая строка.",
        "Припев первая строка.\nПрипев вторая строка.",
    ]


def test_lyrics_pages_split_oversized_lines_without_losing_words():
    text = " ".join(f"слово{index}" for index in range(80))
    pages = music_handlers.split_lyrics_pages(text, max_chars=40)
    assert len(pages) > 1
    assert all(len(page) <= 40 for page in pages)
    assert " ".join(pages).replace("\n\n", " ").split() == text.split()


def test_lyrics_pages_include_page_counter():
    pages = music_handlers.split_lyrics_pages("Первый куплет.\n\nПрипев.", max_chars=12)
    assert music_handlers.format_lyrics_page(pages, 0).startswith(
        f"Текст · Страница 1/{len(pages)}"
    )


def test_lrclib_text_is_paginated_and_navigation_edits_the_same_message(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id, user_id = -100123, 111
    bot, pending, show_menu, handle_callback, _ = make_environment()
    show_menu(make_message(chat_id, user_id))
    menu_message = bot.sent[-1][3]

    handle_callback(make_callback(
        chat_id, user_id, menu_message.message_id, "lyrics", "open-lyrics"
    ))
    assert pending.get((chat_id, user_id)) == "lyrics"

    text = ("Куплет " + "слово " * 600 + "\n\n"
            "Припев " + "припев " * 600)
    bot.lyrics_service.find_lyrics_record.return_value = {
        "id": 777,
        "trackName": "Тестовая песня",
        "artistName": "Тестовый исполнитель",
        "plainLyrics": text,
        "syncedLyrics": None,
        "_query_terms": {"lyric_fragment": None},
    }
    bot.lyrics_service._plain_lyrics.side_effect = lambda record: record["plainLyrics"]

    receive_text = next(
        function for _options, function in bot.message_handlers
        if function.__name__ == "receive_user_lyrics"
    )
    receive_text(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=user_id),
        text="Тестовый исполнитель Тестовая песня",
    ))
    # Input mode is consumed synchronously; the worker remains independent.
    assert pending.get((chat_id, user_id)) is None

    # The worker appends the outgoing message before show_music_screen()
    # stores its ID/state. Wait for the success log emitted after that state
    # transition, not merely for FakeBot.send_message() to be called.
    deadline = time.monotonic() + 3
    success_marker = "action=lyrics_lookup status=success"
    while success_marker not in caplog.text and time.monotonic() < deadline:
        time.sleep(0.01)

    assert success_marker in caplog.text, "LRCLIB lookup worker did not finish successfully"
    bot.ai_service.remember_song.assert_called_once_with(
        chat_id,
        {
            "artist": "Тестовый исполнитель",
            "title": "Тестовая песня",
            "url": "",
        },
        actor_id=user_id,
    )
    page_entry = next(
        (item for item in reversed(bot.sent) if "Страница 1/" in item[1]),
        None,
    )
    assert page_entry is not None
    page_message = page_entry[3]
    markup = page_entry[2]["reply_markup"]
    next_callback = next(
        button.callback_data
        for row in markup.keyboard
        for button in row
        if "lyrics_page_" in button.callback_data
    )
    assert next_callback == "music_lyrics_page_777_1_111"

    handle_callback(make_callback(
        chat_id, user_id, page_message.message_id,
        next_callback.removeprefix("music_"), "next-page"
    ))

    assert len(bot.edited) == 1
    assert bot.edited[0][0:2] == (chat_id, page_message.message_id)
    assert "Страница 2/" in bot.edited[0][2]

    # A subsequent text-based continuation must start after the page selected
    # with inline navigation, not from the previously stored page zero.
    pending.set((chat_id, user_id), "continue")
    receive_text(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=user_id),
        text="дальше",
    ))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if any("Страница 3/" in item[1] for item in bot.sent):
            break
        time.sleep(0.01)
    assert any("Страница 3/" in item[1] for item in bot.sent)
    assert pending.get((chat_id, user_id)) == "continue"
    assert "action=lyrics_page" in caplog.text
    assert "status=success" in caplog.text


def test_lrclib_failed_lookup_is_logged_for_user_and_technical_logs(monkeypatch, caplog):
    import logging

    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    caplog.set_level(logging.INFO)
    chat_id, user_id = -100123, 111
    bot, pending, show_menu, handle_callback, _ = make_environment()
    show_menu(make_message(chat_id, user_id))
    menu_message = bot.sent[-1][3]
    handle_callback(make_callback(
        chat_id, user_id, menu_message.message_id, "lyrics", "open-lyrics-fail"
    ))
    bot.lyrics_service.find_lyrics_record.return_value = None
    receiver = next(
        function for _options, function in bot.message_handlers
        if function.__name__ == "receive_user_lyrics"
    )
    receiver(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=user_id),
        text="Несуществующая песня Neurovia",
    ))
    assert pending.get((chat_id, user_id)) is None

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if any("Не удалось найти текст песни" in item[1] for item in bot.sent):
            break
        time.sleep(0.02)

    assert any("Не удалось найти текст песни" in item[1] for item in bot.sent)
    assert "action=запрос текста песни" in caplog.text
    assert "action=lyrics_lookup" in caplog.text
    assert "status=not_found" in caplog.text
    assert "reason=no_confident_lyrics_match" in caplog.text
    assert "[MUSIC][LYRICS]" in caplog.text


def test_lrclib_continue_button_logs_attempt_and_success(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id, user_id = -100123, 111
    bot, pending, show_menu, handle_callback, _ = make_environment()
    show_menu(make_message(chat_id, user_id))
    menu_message = bot.sent[-1][3]
    handle_callback(make_callback(
        chat_id, user_id, menu_message.message_id, "continue", "open-continue"
    ))

    text = "Куплет " + "слово " * 260
    bot.lyrics_service.find_lyrics_record.return_value = {
        "id": 778,
        "trackName": "Песня для продолжения",
        "artistName": "Исполнитель",
        "plainLyrics": text,
        "_query_terms": {"lyric_fragment": None},
    }
    bot.lyrics_service._plain_lyrics.side_effect = lambda record: record["plainLyrics"]
    receiver = next(
        function for _options, function in bot.message_handlers
        if function.__name__ == "receive_user_lyrics"
    )
    receiver(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=user_id),
        text="Исполнитель Песня для продолжения",
    ))

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if any("Страница 1/" in item[1] for item in bot.sent):
            break
        time.sleep(0.02)

    page_item = next(item for item in reversed(bot.sent) if "Страница 1/" in item[1])
    continue_callback = next(
        button.callback_data
        for row in page_item[2]["reply_markup"].keyboard
        for button in row
        if "lyrics_continue_" in button.callback_data
    )
    handle_callback(make_callback(
        chat_id, user_id, page_item[3].message_id,
        continue_callback.removeprefix("music_"), "continue-page",
    ))

    assert len(bot.edited) == 1
    assert "Страница 2/" in bot.edited[0][2]
    assert "action=lyrics_continue_lookup" in caplog.text
    assert "action=lyrics_continue" in caplog.text
    assert "status=success" in caplog.text


def test_lyrics_input_handler_does_not_capture_commands_or_reply_buttons(monkeypatch):
    bot, pending, show_menu, _handle_callback, _ = make_environment()
    show_menu(make_message(-100123, 111))
    pending.set((-100123, 111), "lyrics")
    receiver = next(
        function for _options, function in bot.message_handlers
        if function.__name__ == "receive_user_lyrics"
    )
    predicate = next(
        options["func"] for options, function in bot.message_handlers
        if function is receiver
    )
    chat = SimpleNamespace(id=-100123)
    actor = SimpleNamespace(id=111)

    for text in {"/cancel", "/start", "/help", "/reset", "/music"} | SYSTEM_REPLY_BUTTONS:
        assert predicate(SimpleNamespace(chat=chat, from_user=actor, text=text)) is False

    assert predicate(SimpleNamespace(
        chat=chat, from_user=actor, text="Ищу эту песню"
    )) is True


def test_lyrics_mode_is_scoped_to_the_requesting_group_member(monkeypatch):
    bot, pending, show_menu, _handle_callback, _ = make_environment()
    chat_id, alice_id, bob_id = -100123, 111, 222
    pending.set((chat_id, alice_id), "lyrics")
    pending.set((chat_id, bob_id), "lyrics")
    bot.lyrics_service.find_lyrics_record.return_value = None
    receiver = next(
        function for _options, function in bot.message_handlers
        if function.__name__ == "receive_user_lyrics"
    )

    receiver(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=alice_id),
        text="Несуществующая песня",
    ))

    assert pending.get((chat_id, alice_id)) is None
    assert pending.get((chat_id, bob_id)) == "lyrics"


def _deliver_test_lyrics(bot, pending, show_menu, handle_callback, chat_id, user_id):
    show_menu(make_message(chat_id, user_id))
    menu_message = bot.sent[-1][3]
    handle_callback(make_callback(
        chat_id, user_id, menu_message.message_id, "lyrics", "open-lyrics-ux"
    ))
    text = "Куплет " + "слово " * 220 + "\\n\\nПрипев " + "припев " * 220
    bot.lyrics_service.find_lyrics_record.return_value = {
        "id": 777,
        "trackName": "Тестовая песня",
        "artistName": "Тестовый исполнитель",
        "plainLyrics": text,
        "_query_terms": {"lyric_fragment": None},
    }
    bot.lyrics_service._plain_lyrics.side_effect = lambda record: record["plainLyrics"]
    receiver = next(
        function for _options, function in bot.message_handlers
        if function.__name__ == "receive_user_lyrics"
    )
    receiver(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=user_id),
        text="Тестовый исполнитель Тестовая песня",
    ))
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not any(
        "Страница 1/" in item[1] for item in bot.sent
    ):
        time.sleep(0.01)
    return next(item for item in reversed(bot.sent) if "Страница 1/" in item[1])


def test_old_lyrics_pagination_survives_menu_and_new_search(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id, user_id = -100123, 111
    bot, pending, show_menu, handle_callback, _ = make_environment()
    page_entry = _deliver_test_lyrics(
        bot, pending, show_menu, handle_callback, chat_id, user_id
    )
    source_message = page_entry[3]
    next_callback = next(
        button.callback_data
        for row in page_entry[2]["reply_markup"].keyboard
        for button in row
        if "lyrics_page_" in button.callback_data and button.callback_data.endswith("_1_111")
    )

    handle_callback(make_callback(
        chat_id, user_id, source_message.message_id, "menu_111", "lyrics-menu"
    ))
    assert (chat_id, source_message.message_id) not in bot.deleted
    assert pending.get((chat_id, user_id)) is None

    current_menu = bot.sent[-1][3]
    handle_callback(make_callback(
        chat_id, user_id, current_menu.message_id, "search", "start-new-search"
    ))
    assert pending.get((chat_id, user_id)) == "search"
    active_prompt = bot.sent[-1][1]

    handle_callback(make_callback(
        chat_id, user_id, source_message.message_id,
        next_callback.removeprefix("music_"), "old-message-next",
    ))

    assert bot.edited[-1][0:2] == (chat_id, source_message.message_id)
    assert "Страница 2/" in bot.edited[-1][2]
    assert pending.get((chat_id, user_id)) == "search"
    assert bot.sent[-1][1] == active_prompt
    assert (chat_id, source_message.message_id) not in bot.deleted


def test_lyrics_pagination_restores_record_from_persistent_cache(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id, user_id = -100123, 111
    bot, _pending, _show_menu, handle_callback, _ = make_environment()
    text = "Куплет " + "слово " * 220 + "\\n\\nПрипев " + "припев " * 220
    record = {
        "id": 777,
        "trackName": "Песня из кэша",
        "artistName": "Исполнитель из кэша",
        "plainLyrics": text,
    }
    bot.lyrics_service.get_lyrics_record.return_value = record
    bot.lyrics_service._plain_lyrics.side_effect = lambda item: item["plainLyrics"]
    source_message_id = 900
    handle_callback(make_callback(
        chat_id, user_id, source_message_id,
        "lyrics_page_777_1_111", "restore-from-cache",
    ))

    bot.lyrics_service.get_lyrics_record.assert_called_once_with("777")
    assert bot.edited[-1][0:2] == (chat_id, source_message_id)
    assert "Песня из кэша" in bot.edited[-1][2]
    assert "Страница 2/" in bot.edited[-1][2]


def test_stale_lyrics_pagination_removes_keyboard_without_deleting_text(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id, user_id = -100123, 111
    bot, _pending, _show_menu, handle_callback, _ = make_environment()
    source_message_id = 901
    handle_callback(make_callback(
        chat_id, user_id, source_message_id,
        "lyrics_page_999_1_111", "stale-lyrics",
    ))

    assert bot.answered_details[-1] == (
        "stale-lyrics",
        {"text": "Текст устарел, повторите поиск", "show_alert": False},
    )
    assert bot.edited_markup == [(chat_id, source_message_id, None)]
    assert bot.edited == []
    assert bot.deleted == []

def test_music_screen_state_is_safe_under_concurrent_show_and_delete():
    from concurrent.futures import ThreadPoolExecutor

    chat_id, user_id = -100123, 111
    bot, _pending, show_menu, _handle_callback, handlers = make_environment()
    _execute_search, _refine, cancel_search = handlers

    def show(_index):
        show_menu(make_message(chat_id, user_id))

    def delete(_index):
        cancel_search(chat_id, actor_id=user_id)

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [
            executor.submit(show if index % 2 == 0 else delete, index)
            for index in range(40)
        ]
        for future in futures:
            future.result(timeout=5)

    cancel_search(chat_id, actor_id=user_id)


def test_ambiguous_lyrics_candidates_are_selectable_and_open_the_selected_text(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id, user_id = -100123, 111
    bot, pending, show_menu, handle_callback, _ = make_environment()
    show_menu(make_message(chat_id, user_id))
    menu_message = bot.sent[-1][3]
    handle_callback(make_callback(
        chat_id, user_id, menu_message.message_id, "lyrics", "open-lyrics-ambiguous"
    ))

    first_record = {
        "id": 401,
        "trackName": "mimimamamu",
        "artistName": "Artist A",
        "plainLyrics": "Lyrics for Artist A.",
    }
    second_record = {
        "id": 402,
        "trackName": "mimimamamu",
        "artistName": "Artist B",
        "plainLyrics": "Lyrics for Artist B.",
    }
    bot.lyrics_service.find_lyrics_record.return_value = None
    bot.lyrics_service.find_lyrics_candidates.return_value = [
        ("Artist A", "mimimamamu", "LRCLIB", first_record),
        ("Artist B", "mimimamamu", "LRCLIB", second_record),
    ]
    bot.lyrics_service._plain_lyrics.side_effect = lambda record: record["plainLyrics"]

    receiver = next(
        function for _options, function in bot.message_handlers
        if function.__name__ == "receive_user_lyrics"
    )
    receiver(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=user_id),
        text="mimimamamu",
    ))

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if any("Выбери нужного исполнителя" in item[1] for item in bot.sent):
            break
        time.sleep(0.01)

    choice_message = next(
        item for item in reversed(bot.sent)
        if "Выбери нужного исполнителя" in item[1]
    )
    buttons = choice_message[2]["reply_markup"].keyboard
    assert [button.text for row in buttons for button in row] == [
        "Artist A — mimimamamu",
        "Artist B — mimimamamu",
    ]
    callback_data = buttons[0][0].callback_data
    handle_callback(make_callback(
        chat_id,
        user_id,
        choice_message[3].message_id,
        callback_data.removeprefix("music_"),
        "choose-artist-a",
    ))

    assert len(bot.edited) == 1
    assert bot.edited[0][0:2] == (chat_id, choice_message[3].message_id)
    assert "Artist A — mimimamamu" in bot.edited[0][2]
    assert "Lyrics for Artist A." in bot.edited[0][2]
    assert pending.get((chat_id, user_id)) is None

    # The same candidate callback cannot display the text twice.
    handle_callback(make_callback(
        chat_id,
        user_id,
        choice_message[3].message_id,
        callback_data.removeprefix("music_"),
        "choose-artist-a-again",
    ))
    assert len(bot.edited) == 1



def test_genius_lyrics_candidates_use_compact_ids_and_persistent_cache(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    bot, _pending, show_menu, handle_callback, _register_music = make_environment()
    cache = MagicMock()
    bot.lyrics_service.cache = cache
    bot.lyrics_service.find_lyrics_record.return_value = None
    bot.lyrics_service.find_lyrics_candidates.return_value = []
    lyrics_text = "Куплет " + "слово " * 900
    bot.lyrics_service.search.return_value = {
        "candidates": [{
            "artist": "Artist",
            "title": "Track",
            "url": "https://genius.com/artist-track-lyrics",
            "_match_score": 0.95,
            "_verified_lyrics": lyrics_text,
        }]
    }
    bot.lyrics_service._plain_lyrics.side_effect = lambda record: record["plainLyrics"]

    chat_id, user_id = -100123, 111
    show_menu(make_message(chat_id, user_id))
    menu_message = bot.sent[-1][3]
    handle_callback(make_callback(
        chat_id, user_id, menu_message.message_id, "lyrics", "genius-lyrics-mode"
    ))
    receiver = next(
        function for _options, function in bot.message_handlers
        if function.__name__ == "receive_user_lyrics"
    )
    receiver(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=user_id),
        text="узнаваемая строка из этой песни",
    ))

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        page_markup = next(
            (
                item[2].get("reply_markup")
                for item in reversed(bot.sent)
                if item[2].get("reply_markup") is not None
            ),
            None,
        )
        if page_markup and any(
            button.callback_data.startswith("music_lyrics_page_")
            for row in page_markup.keyboard for button in row
        ):
            break
        time.sleep(0.01)

    cache.set_lyrics_record.assert_called_once()
    record_id, stored_record = cache.set_lyrics_record.call_args.args
    assert record_id == stored_record["id"]
    assert record_id.startswith("g") and len(record_id) == 21
    callback_data = next(
        button.callback_data
        for row in page_markup.keyboard for button in row
        if button.callback_data.startswith("music_lyrics_page_")
    )
    assert len(callback_data.encode("utf-8")) <= 64


def test_lyrics_refinement_stays_in_lyrics_lookup_and_never_searches_audio(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    bot = FakeBot()
    pending = ModeManager()
    lyrics_service = MagicMock()
    music_service = MagicMock()
    first_record = {
        "id": 901,
        "trackName": "Первая песня",
        "artistName": "Первый исполнитель",
        "plainLyrics": "Первый текст песни.",
        "_query_terms": {"lyric_fragment": None},
    }
    refined_record = {
        "id": 902,
        "trackName": "Другая песня",
        "artistName": "Другой исполнитель",
        "plainLyrics": "Найденный после уточнения текст.",
        "_query_terms": {"lyric_fragment": None},
    }
    lyrics_service.find_lyrics_record.side_effect = [first_record, refined_record]
    lyrics_service._plain_lyrics.side_effect = lambda record: record["plainLyrics"]
    _execute, handle_refinement, _cancel = music_handlers.register_music_handlers(
        bot,
        ai_service=MagicMock(),
        music_service=music_service,
        lyrics_service=lyrics_service,
        music_pending=pending,
    )
    show_menu = next(
        function
        for options, function in bot.message_handlers
        if options.get("func") is not None
        and options["func"](SimpleNamespace(
            text="Поиск музыки",
            chat=SimpleNamespace(id=-100123),
            from_user=SimpleNamespace(id=111),
        ))
    )
    handle_callback = next(
        function
        for options, function in bot.callback_handlers
        if options.get("func") is not None
        and options["func"](SimpleNamespace(data="music_continue"))
    )
    chat_id, user_id = -100123, 111
    show_menu(make_message(chat_id, user_id))
    menu_message = bot.sent[-1][3]
    handle_callback(make_callback(
        chat_id, user_id, menu_message.message_id, "lyrics", "lyrics-mode"
    ))

    receive_text = next(
        function for _options, function in bot.message_handlers
        if function.__name__ == "receive_user_lyrics"
    )
    receive_text(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=user_id),
        text="Первая песня",
    ))

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if any("Первый текст песни." in item[1] for item in bot.sent):
            break
        time.sleep(0.01)
    assert any("Первый текст песни." in item[1] for item in bot.sent)

    assert handle_refinement(chat_id, "не та песня", actor_id=user_id) is True
    assert handle_refinement(
        chat_id,
        "Это совершенно другая строчка из нужной песни",
        actor_id=user_id,
    ) is True

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if lyrics_service.find_lyrics_record.call_count >= 2 and any(
            "Найденный после уточнения текст." in item[1] for item in bot.sent
        ):
            break
        time.sleep(0.01)

    assert lyrics_service.find_lyrics_record.call_count == 2
    assert lyrics_service.find_lyrics_record.call_args.args[0] == (
        "Первая песня Это совершенно другая строчка из нужной песни"
    )
    assert any("Найденный после уточнения текст." in item[1] for item in bot.sent)
    music_service.search.assert_not_called()
    music_service.search_tracks.assert_not_called()


def test_rejected_track_identity_ignores_punctuation_and_case():
    """Normalize track identity consistently across provider results."""
    from handlers.music_handlers import _normalise_track_identity

    assert _normalise_track_identity("Artist A", "Mimi-MamaMu") == (
        "artist a",
        "mimi mamamu",
    )
    assert _normalise_track_identity("ARTIST A", "Mimi-MamaMu") == (
        "artist a",
        "mimi mamamu",
    )


def test_completed_lyrics_session_ignores_ordinary_text_until_explicit_rejection(monkeypatch):
    """A delivered lyrics result is passive until the user rejects it explicitly."""
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id, user_id = -100123, 111
    bot, pending, show_menu, handle_callback, register_music = make_environment()
    page_entry = _deliver_test_lyrics(
        bot, pending, show_menu, handle_callback, chat_id, user_id
    )
    handle_refinement = register_music[1]

    assert handle_refinement(
        chat_id, "Привет, как дела?", actor_id=user_id
    ) is False
    assert handle_refinement(
        chat_id, "нет", actor_id=user_id
    ) is False
    assert handle_refinement(
        chat_id, "не та песня", actor_id=user_id
    ) is True
    assert any(
        "Окно уточнения действует 3 минуты" in item[1]
        for item in bot.sent
    )
    buttons = page_entry[2]["reply_markup"].keyboard
    assert any(
        button.text == "Не та песня?"
        for row in buttons
        for button in row
    )


def test_awaiting_clue_expires_after_three_minutes(monkeypatch):
    """An expired correction window no longer captures a later ordinary clue."""
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id, user_id = -100123, 111
    bot, pending, show_menu, handle_callback, register_music = make_environment()
    _deliver_test_lyrics(
        bot, pending, show_menu, handle_callback, chat_id, user_id
    )
    handle_refinement = register_music[1]

    assert handle_refinement(
        chat_id, "не та песня", actor_id=user_id
    ) is True
    expired_at = time.monotonic() + music_handlers.AWAITING_CLUE_TTL_SECONDS + 1
    monkeypatch.setattr(music_handlers.time, "monotonic", lambda: expired_at)

    assert handle_refinement(
        chat_id, "Пошлая Молли", actor_id=user_id
    ) is False


def test_explicit_non_music_request_closes_awaiting_clue_window(monkeypatch):
    """An explicit non-music request closes the pending correction window."""
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id, user_id = -100123, 111
    bot, pending, show_menu, handle_callback, register_music = make_environment()
    _deliver_test_lyrics(
        bot, pending, show_menu, handle_callback, chat_id, user_id
    )
    handle_refinement = register_music[1]

    assert handle_refinement(
        chat_id, "не та песня", actor_id=user_id
    ) is True
    assert handle_refinement(
        chat_id, "расскажи анекдот", actor_id=user_id
    ) is False
    assert handle_refinement(
        chat_id, "Пошлая Молли", actor_id=user_id
    ) is False


def test_lyrics_reject_button_opens_bounded_refinement_window(monkeypatch):
    """The inline rejection control opens the same guarded clue window as text feedback."""
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id, user_id = -100123, 111
    bot, pending, show_menu, handle_callback, _register_music = make_environment()
    page_entry = _deliver_test_lyrics(
        bot, pending, show_menu, handle_callback, chat_id, user_id
    )
    reject_button = next(
        button
        for row in page_entry[2]["reply_markup"].keyboard
        for button in row
        if button.text == "Не та песня?"
    )

    handle_callback(make_callback(
        chat_id,
        user_id,
        page_entry[3].message_id,
        reject_button.callback_data.removeprefix("music_"),
        "reject-lyrics-button",
    ))

    assert any(
        "Окно уточнения действует 3 минуты" in item[1]
        for item in bot.sent
    )
    assert bot.edited_markup[-1] == (
        chat_id, page_entry[3].message_id, None
    )


def test_system_reply_button_closes_awaiting_clue_window(monkeypatch):
    """Reply-keyboard actions clear pending music refinement before routing elsewhere."""
    from handlers.message_handlers import register_message_handlers

    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    chat_id, user_id = -100123, 111
    bot, pending, show_menu, handle_callback, register_music = make_environment()
    _deliver_test_lyrics(
        bot, pending, show_menu, handle_callback, chat_id, user_id
    )
    handle_refinement = register_music[1]
    assert handle_refinement(
        chat_id, "не та песня", actor_id=user_id
    ) is True

    register_message_handlers(
        bot,
        ai_service=MagicMock(),
        music_pending=pending,
        execute_music_search=MagicMock(),
        handle_music_refinement=handle_refinement,
    )
    text_handler = bot.message_handlers[-1][1]
    text_handler(SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=user_id),
        text="Расскажи шутку",
    ))

    assert handle_refinement(
        chat_id, "Пошлая Молли", actor_id=user_id
    ) is False



def test_music_ui_screen_expires_after_inactivity(monkeypatch):
    chat_id = -100123
    clock = {"now": 100.0}
    monkeypatch.setattr(music_handlers.time, "monotonic", lambda: clock["now"])
    bot, _pending, show_menu, _handle_callback, _register_music = make_environment()

    show_menu(make_message(chat_id, 111))
    expired_message_id = bot.sent[-1][3].message_id

    clock["now"] += music_handlers.MUSIC_UI_TTL_SECONDS + 1
    show_menu(make_message(chat_id, 222))

    assert (chat_id, expired_message_id) in bot.deleted


def test_music_ui_screen_cache_evicts_oldest_entry_when_full(monkeypatch):
    monkeypatch.setattr(music_handlers, "MAX_MUSIC_UI_SCREENS", 2)
    bot, _pending, show_menu, _handle_callback, _register_music = make_environment()

    show_menu(make_message(-100123, 111))
    oldest_message_id = bot.sent[-1][3].message_id
    show_menu(make_message(-100123, 222))
    show_menu(make_message(-100123, 333))

    assert (-100123, oldest_message_id) in bot.deleted



def test_explicit_artist_title_query_uses_direct_audio_search(monkeypatch):
    bot = FakeBot()
    pending = ModeManager()
    lyrics_service = MagicMock()
    music_service = MagicMock()
    music_service._split_artist_title.side_effect = lambda query: (
        {"artist": "miyagi", "title": "kosandra"}
        if query == "miyagi - kosandra" else None
    )
    started = threading.Event()
    music_service.search.side_effect = lambda query, **kwargs: (
        started.set() or []
    )
    execute_search, _refine, _cancel = music_handlers.register_music_handlers(
        bot,
        ai_service=MagicMock(),
        music_service=music_service,
        lyrics_service=lyrics_service,
        music_pending=pending,
    )

    execute_search(-100123, "miyagi - kosandra", actor_id=111)

    status_text = next(
        item[1] for item in bot.sent if "Ищу аудио:" in item[1]
    )
    assert "\n\n" in status_text
    assert "\\n\\n" not in status_text
    assert started.wait(2)
    lyrics_service.search.assert_not_called()
    music_service.search.assert_called_once()
    args, kwargs = music_service.search.call_args
    assert args == ("miyagi kosandra",)
    assert kwargs["expected"] == {"artist": "miyagi", "title": "kosandra"}
    assert kwargs["cancel_event"] is not None


def test_song_candidate_callback_uses_candidate_aware_audio_search(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    bot = FakeBot()
    pending = ModeManager()
    lyrics_service = MagicMock()
    music_service = MagicMock()
    candidate = {
        "artist": "Artist A",
        "title": "Track A",
        "url": "https://genius.com/track-a",
        "_match_score": 0.95,
    }
    lyrics_service.search.return_value = {
        "candidates": [
            candidate,
            {
                "artist": "Artist B",
                "title": "Track B",
                "url": "https://genius.com/track-b",
                "_match_score": 0.91,
            },
        ]
    }
    search_started = threading.Event()

    def search_candidates(candidates, max_results=5, cancel_event=None):
        search_started.set()
        return [{
            "title": "Track A",
            "artist": "Artist A",
            "url": "https://example.com/track-a.mp3",
            "duration": 120,
            "source": "YouTube",
        }]

    music_service.search_candidates_with_fallback.side_effect = (
        lambda candidates, _query, max_results=5, cancel_event=None:
        search_candidates(candidates, max_results, cancel_event)
    )
    class FakeRequestGuard:
        reject_requests = False

        def try_acquire(self, *_args, **_kwargs):
            return SimpleNamespace(
                allowed=not self.reject_requests,
                reason="test_rejection",
                moderation_handled=True,
                limit_warning=False,
            )

        def notify_limit_warning(self, *_args, **_kwargs):
            pass

        def release(self, *_args, **_kwargs):
            pass

    request_guard = FakeRequestGuard()
    ai_service = MagicMock()
    remember_started = threading.Event()
    release_remember = threading.Event()

    def remember_song(*_args, **_kwargs):
        remember_started.set()
        assert release_remember.wait(timeout=3)

    ai_service.remember_song.side_effect = remember_song
    execute_search, handle_refinement, cancel_search = (
        music_handlers.register_music_handlers(
            bot,
            ai_service=ai_service,
            music_service=music_service,
            lyrics_service=lyrics_service,
            music_pending=pending,
            request_guard=request_guard,
        )
    )
    chat_id, user_id = -100123, 111

    try:
        execute_search(
            chat_id,
            "несколько слов из нужной песни",
            actor_id=user_id,
        )

        deadline = time.monotonic() + 3
        choice_message = None
        while time.monotonic() < deadline:
            choice_message = next(
                (
                    item for item in reversed(bot.sent)
                    if "Выбери нужную песню" in item[1]
                ),
                None,
            )
            if choice_message is not None:
                break
            time.sleep(0.01)
        assert choice_message is not None

        button = choice_message[2]["reply_markup"].keyboard[0][0]
        callback_handler = next(
            function
            for options, function in bot.callback_handlers
            if options.get("func") is not None
            and options["func"](SimpleNamespace(data="song_1_0"))
        )
        callback = SimpleNamespace(
            id="choose-song",
            data=button.callback_data,
            message=SimpleNamespace(
                chat=SimpleNamespace(id=chat_id),
                message_id=choice_message[3].message_id,
            ),
            from_user=SimpleNamespace(id=user_id),
        )

        # A foreign group member cannot reserve another user's candidate.
        foreign_callback = SimpleNamespace(
            id="foreign-song-choice",
            data=button.callback_data,
            message=callback.message,
            from_user=SimpleNamespace(id=user_id + 1),
        )
        callback_handler(foreign_callback)
        music_service.search_candidates_with_fallback.assert_not_called()

        # A rejected RequestGuard admission must release the temporary phase
        # reservation so the owner can retry the same candidate.
        request_guard.reject_requests = True
        callback_handler(callback)
        request_guard.reject_requests = False
        ai_service.remember_song.assert_not_called()

        first_callback = threading.Thread(
            target=callback_handler,
            args=(callback,),
        )
        first_callback.start()
        assert remember_started.wait(timeout=3)

        # Replay the same button while the first worker is processing the
        # selected candidate. The duplicate must not launch another search.
        duplicate_callback = SimpleNamespace(
            id="choose-song-duplicate",
            data=button.callback_data,
            message=callback.message,
            from_user=callback.from_user,
        )
        callback_handler(duplicate_callback)
        release_remember.set()
        first_callback.join(timeout=3)
        assert not first_callback.is_alive()
        ai_service.remember_song.assert_called_once()

        assert search_started.wait(timeout=3)
        music_service.search_candidates_with_fallback.assert_called_once()
        assert music_service.search_candidates_with_fallback.call_args.args[0] == [{
            "artist": "Artist A",
            "title": "Track A",
        }]

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not any(
            "Выбери подходящую песню" in item[1] for item in bot.sent
        ):
            time.sleep(0.01)
        assert any(
            "Выбери подходящую песню" in item[1] for item in bot.sent
        )

        # A fresh four-word-plus message is routed onward, not appended
        # to the already displayed audio candidate session.
        assert handle_refinement(
            chat_id,
            "Незнакомая композиция звучит очень странно сегодня вечером",
            actor_id=user_id,
        ) is False
        music_service.search_candidates_with_fallback.assert_called_once()
    finally:
        release_remember.set()
        cancel_search(shutdown=True, wait_timeout=2)



def test_failed_lyric_audio_candidates_fall_back_to_original_phrase():
    bot = FakeBot()
    pending = ModeManager()
    lyrics_service = MagicMock()
    music_service = MagicMock()
    ai_service = MagicMock()
    lyrics_service.search.return_value = {
        "candidates": [{
            "artist": "Artist",
            "title": "Track",
            "url": "https://genius.com/artist-track-lyrics",
            "_match_score": 0.95,
        }]
    }
    music_service.search_candidates_with_fallback.return_value = [{
        "title": "Exact lyric phrase",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=rawphrase123",
        "duration": 180,
        "source": "YouTube",
    }]

    class FakeRequestGuard:
        def try_acquire(self, *_args, **_kwargs):
            return SimpleNamespace(
                allowed=True,
                reason="",
                moderation_handled=True,
                limit_warning=False,
            )

        def notify_limit_warning(self, *_args, **_kwargs):
            pass

        def release(self, *_args, **_kwargs):
            pass

    execute_search, _handle_refinement, cancel_search = (
        music_handlers.register_music_handlers(
            bot,
            ai_service=ai_service,
            music_service=music_service,
            lyrics_service=lyrics_service,
            music_pending=pending,
            request_guard=FakeRequestGuard(),
        )
    )
    chat_id, user_id = -100123, 111
    # The fallback is valid only when the original input independently names
    # the resolved candidate; a raw lyric fragment must not trigger it.
    query = "Artist Track"

    try:
        execute_search(chat_id, query, actor_id=user_id)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and not any(
            "Выбери подходящую песню" in item[1] for item in bot.sent
        ):
            time.sleep(0.01)

        assert any("Выбери подходящую песню" in item[1] for item in bot.sent)
        music_service.search_candidates_with_fallback.assert_called_once()
        args, kwargs = music_service.search_candidates_with_fallback.call_args
        assert len(args[0]) == 1
        assert args[0][0]["artist"] == "Artist"
        assert args[0][0]["title"] == "Track"
        assert args[0][0]["url"] == "https://genius.com/artist-track-lyrics"
        assert args[0][0]["_match_score"] == 0.95
        assert args[1] == query
        assert kwargs["max_results"] == 5
        # Preserve Genius verification metadata when delegating the candidate.
        # MagicMock exposes no concrete cancel_event parameter to introspection.
        music_service.search.assert_not_called()
    finally:
        cancel_search(shutdown=True, wait_timeout=2)


def test_music_match_marker_is_explicit_for_primary_and_alternative_results():
    assert music_handlers._music_match_marker({"match_confidence": 0.95}) == "✓"
    assert music_handlers._music_match_marker({"match_confidence": 0.65}) == "≈"
    assert music_handlers._music_match_marker({"match_confidence": 0.2}) == "?"
    assert music_handlers._music_match_marker({"identity_status": "alternative"}) == "?"
    assert music_handlers._music_match_marker({
        "identity_status": "alternative",
        "match_confidence": 0.95,
    }) == "?"
    assert music_handlers._music_match_marker({}) == "?"


def test_unavailable_youtube_is_filtered_from_every_later_result_page():
    session = music_handlers.MusicSearchSession(
        session_id=7,
        cancel_event=threading.Event(),
        owner_id=111,
    )
    session.unavailable_sources.add("youtube")
    candidates = [
        {"source": "YouTube", "url": "https://youtube.com/watch?v=dead"},
        {"source": "SoundCloud", "url": "https://soundcloud.com/artist/live"},
    ]

    assert music_handlers._filter_unavailable_audio_results(
        session, candidates
    ) == [candidates[1]]


def test_youtube_bot_check_disables_all_youtube_buttons_and_offers_restart(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)
    monkeypatch.setattr(music_handlers.config, "TEMP_DIR", tmp_path)

    class FakeMusicService:
        def search(self, query, max_results=5, cancel_event=None, expected=None):
            return [
                {
                    "title": "YouTube first",
                    "artist": "Artist",
                    "url": "https://youtube.com/watch?v=first1234567",
                    "duration": 180,
                    "source": "YouTube",
                    "match_confidence": 0.95,
                },
                {
                    "title": "YouTube second",
                    "artist": "Artist",
                    "url": "https://youtube.com/watch?v=second12345",
                    "duration": 181,
                    "source": "YouTube",
                    "match_confidence": 0.8,
                },
                {
                    "title": "SoundCloud live",
                    "artist": "Artist",
                    "url": "https://soundcloud.com/artist/live",
                    "duration": 182,
                    "source": "SoundCloud",
                    "match_confidence": 0.65,
                },
            ]

        def download(
            self,
            url,
            output_path,
            cancel_event=None,
            attempt_id=None,
            on_failure=None,
        ):
            if on_failure is not None:
                on_failure("youtube_bot_check")
            return None

    bot = FakeBot()
    pending = ModeManager()
    lyrics_service = MagicMock()
    lyrics_service.search.return_value = None
    lyrics_service.find_lyrics_record.return_value = None
    execute_search, _refine, cancel_search = music_handlers.register_music_handlers(
        bot,
        ai_service=MagicMock(),
        music_service=FakeMusicService(),
        lyrics_service=lyrics_service,
        music_pending=pending,
    )
    chat_id, user_id = -100123, 111

    try:
        execute_search(chat_id, "some lyric fragment", actor_id=user_id)

        deadline = time.monotonic() + 3
        first_results = None
        while time.monotonic() < deadline:
            first_results = next(
                (
                    item for item in reversed(bot.sent)
                    if item[1].startswith("Выбери подходящую песню")
                ),
                None,
            )
            if first_results is not None:
                break
            time.sleep(0.01)
        assert first_results is not None

        first_button = first_results[2]["reply_markup"].keyboard[0][0]
        download_handler = next(
            function
            for options, function in bot.callback_handlers
            if options.get("func") is not None
            and options["func"](SimpleNamespace(data=first_button.callback_data))
        )
        download_handler(SimpleNamespace(
            id="youtube-download",
            data=first_button.callback_data,
            message=SimpleNamespace(
                chat=SimpleNamespace(id=chat_id),
                message_id=first_results[3].message_id,
            ),
            from_user=SimpleNamespace(id=user_id),
        ))

        deadline = time.monotonic() + 3
        disabled_notice = None
        while time.monotonic() < deadline:
            disabled_notice = next(
                (
                    item for item in reversed(bot.sent)
                    if "YouTube временно требует входа" in item[1]
                ),
                None,
            )
            if disabled_notice is not None:
                break
            time.sleep(0.01)
        assert disabled_notice is not None

        buttons = [
            button
            for row in disabled_notice[2]["reply_markup"].keyboard
            for button in row
        ]
        download_buttons = [
            button for button in buttons
            if button.callback_data.startswith("ytdl_")
        ]
        assert len(download_buttons) == 1
        assert "SoundCloud live" in download_buttons[0].text
        restart_button = next(
            button for button in buttons
            if button.text == "Новый поиск"
        )
        assert (chat_id, first_results[3].message_id) in bot.deleted

        handle_music_callback = next(
            function
            for options, function in bot.callback_handlers
            if function.__name__ == "handle_music_callbacks"
            and options.get("func") is not None
            and options["func"](SimpleNamespace(data="music_restart_1_111"))
        )
        handle_music_callback(SimpleNamespace(
            id="restart-search",
            data=restart_button.callback_data,
            message=SimpleNamespace(
                chat=SimpleNamespace(id=chat_id),
                message_id=disabled_notice[3].message_id,
            ),
            from_user=SimpleNamespace(id=user_id),
        ))

        assert any(
            item[1] == music_handlers.MUSIC_PROMPTS["search"]
            for item in bot.sent
        )
        assert (chat_id, disabled_notice[3].message_id) in bot.deleted

        # The provider is unavailable only in the failed session. A fresh
        # query must still search YouTube and SoundCloud normally.
        execute_search(chat_id, "fresh query", actor_id=user_id)
        deadline = time.monotonic() + 3
        fresh_results = None
        while time.monotonic() < deadline:
            fresh_results = next(
                (
                    item for item in reversed(bot.sent)
                    if item[1].startswith("Выбери подходящую песню")
                    and any(
                        "YouTube first" in button.text
                        for row in item[2]["reply_markup"].keyboard
                        for button in row
                    )
                ),
                None,
            )
            if fresh_results is not None:
                break
            time.sleep(0.01)
        assert fresh_results is not None
    finally:
        cancel_search(shutdown=True, wait_timeout=2)


def test_new_query_deletes_previous_audio_result_list(monkeypatch):
    monkeypatch.setattr(music_handlers, "record_user_callback", lambda _call: None)

    class FakeMusicService:
        def search(self, query, max_results=5, cancel_event=None, expected=None):
            return [{
                "title": f"Track for {query}",
                "artist": "Artist",
                "url": f"https://soundcloud.com/artist/{query.replace(' ', '-')}",
                "duration": 180,
                "source": "SoundCloud",
                "match_confidence": 0.9,
            }]

    bot = FakeBot()
    lyrics_service = MagicMock()
    lyrics_service.search.return_value = None
    lyrics_service.find_lyrics_record.return_value = None
    execute_search, _refine, cancel_search = music_handlers.register_music_handlers(
        bot,
        ai_service=MagicMock(),
        music_service=FakeMusicService(),
        lyrics_service=lyrics_service,
        music_pending=ModeManager(),
    )
    chat_id, user_id = -100123, 111

    try:
        execute_search(chat_id, "first track", actor_id=user_id)
        deadline = time.monotonic() + 3
        first_results = None
        while time.monotonic() < deadline:
            first_results = next(
                (
                    item for item in reversed(bot.sent)
                    if item[1].startswith("Выбери подходящую песню")
                    and any(
                        "Track for first track" in button.text
                        for row in item[2]["reply_markup"].keyboard
                        for button in row
                    )
                ),
                None,
            )
            if first_results is not None:
                break
            time.sleep(0.01)
        assert first_results is not None
        # Let the completed worker release this user's queue slot before the next search.
        time.sleep(0.1)

        execute_search(chat_id, "second track", actor_id=user_id)
        deadline = time.monotonic() + 3
        second_results = None
        while time.monotonic() < deadline:
            second_results = next(
                (
                    item for item in reversed(bot.sent)
                    if item[1].startswith("Выбери подходящую песню")
                    and any(
                        "Track for second track" in button.text
                        for row in item[2]["reply_markup"].keyboard
                        for button in row
                    )
                ),
                None,
            )
            if second_results is not None:
                break
            time.sleep(0.01)
        assert second_results is not None
        assert (chat_id, first_results[3].message_id) in bot.deleted
    finally:
        cancel_search(shutdown=True, wait_timeout=2)


def test_late_old_search_cannot_publish_over_a_new_query():
    first_started = threading.Event()
    release_first = threading.Event()
    first_finished = threading.Event()

    class FakeMusicService:
        def search(self, query, max_results=5, cancel_event=None, expected=None):
            if query == "first track":
                first_started.set()
                release_first.wait(timeout=3)
                try:
                    return [{
                        "title": "Stale first result",
                        "artist": "Artist",
                        "url": "https://soundcloud.com/artist/stale-first",
                        "duration": 180,
                        "source": "SoundCloud",
                        "match_confidence": 0.9,
                    }]
                finally:
                    first_finished.set()
            return [{
                "title": "Current second result",
                "artist": "Artist",
                "url": "https://soundcloud.com/artist/current-second",
                "duration": 180,
                "source": "SoundCloud",
                "match_confidence": 0.9,
            }]

    bot = FakeBot()
    lyrics_service = MagicMock()
    lyrics_service.search.return_value = None
    lyrics_service.find_lyrics_record.return_value = None
    execute_search, _refine, cancel_search = music_handlers.register_music_handlers(
        bot,
        ai_service=MagicMock(),
        music_service=FakeMusicService(),
        lyrics_service=lyrics_service,
        music_pending=ModeManager(),
    )
    chat_id, user_id = -100123, 111

    try:
        execute_search(chat_id, "first track", actor_id=user_id)
        assert first_started.wait(timeout=2)

        # Replacing the session must invalidate the blocked worker immediately.
        # The queue may keep the same user's second task pending until the old
        # worker exits; the stale result must never be published in the meantime.
        execute_search(chat_id, "second track", actor_id=user_id)
        release_first.set()
        assert first_finished.wait(timeout=2)
        time.sleep(0.1)

        stale_buttons = [
            button
            for item in bot.sent
            if item[1].startswith("Выбери подходящую песню")
            for row in item[2]["reply_markup"].keyboard
            for button in row
            if "Stale first result" in button.text
        ]
        assert stale_buttons == []
    finally:
        release_first.set()
        cancel_search(shutdown=True, wait_timeout=2)
