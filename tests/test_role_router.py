from services.role_router import RoleRouter


def test_explicit_music_lookup_is_routed_to_music_search():
    assert RoleRouter.resolve("Угадай песню по этой строчке") == "music_downloader"
    assert RoleRouter.resolve("Что за трек?") == "music_downloader"
    assert RoleRouter.resolve("Что это за песня?") == "music_downloader"
    assert RoleRouter.is_music_lookup_request("Что это за песня?")
    assert RoleRouter.resolve("Скачай мне эту песню") == "music_downloader"


def test_deictic_music_request_uses_actors_recent_song():
    assert RoleRouter.resolve("Скинь её", has_recent_song=True) == "music_downloader"
    assert RoleRouter.resolve("Пришли его", has_recent_song=True) == "music_downloader"


def test_generic_actions_do_not_use_recent_song_without_a_reference():
    assert RoleRouter.resolve("Дай совет", has_recent_song=True) == "friend"
    assert RoleRouter.resolve("Пришли фото", has_recent_song=True) == "friend"
    assert RoleRouter.resolve("Скинь ссылку", has_recent_song=True) == "friend"


def test_unrelated_music_mention_does_not_start_a_search():
    assert RoleRouter.resolve("Мне нравится эта песня") == "friend"
    assert RoleRouter.resolve("Скинь его") == "friend"


def test_clear_specialist_intents_are_routed_without_an_llm_call():
    assert RoleRouter.resolve("Реши квадратное уравнение") == "math_tutor"
    assert RoleRouter.resolve("Помоги исправить Python-код") == "coder"
    assert RoleRouter.resolve("Переведи это на английский") == "translator"


def test_ambiguous_short_message_uses_conversational_role():
    assert RoleRouter.resolve("ахах") == "friend"
    assert RoleRouter.resolve("кайф") == "friend"


def test_lyric_continuation_is_sent_to_search_not_generated():
    assert RoleRouter.resolve("ЛЮБЛЮ моксву но заебали продолжи") == "music_downloader"
    assert RoleRouter.is_music_lookup_request("Продолжи эту строчку")
    assert not RoleRouter.is_music_lookup_request("Ахах, классная песня")


def test_original_songwriting_uses_singer_role():
    assert RoleRouter.resolve("Сочини оригинальную песню про ночь") == "singer"


def test_non_music_continuation_keeps_its_specialist_route():
    assert RoleRouter.resolve("Продолжи объяснение по математике, пожалуйста") == "math_tutor"
    assert RoleRouter.resolve("Ну и что дальше по сюжету?") == "friend"



def test_bare_music_lookup_recognizes_only_context_free_identification_questions():
    for text in (
        "Что за песня?",
        "Что это за трек?!",
        "Кто поёт",
        "Кто поет?",
        "Угадай песню",
        "Название трека",
        "Как называется песня?",
        "Что за композиция",
    ):
        assert RoleRouter.is_bare_music_lookup(text), text

    for text in (
        "Что за песня: я удалю доту чтобы не видеть сафар",
        "Найди песню по словам из припева",
        "Угадай песню по этой строчке",
        "Мне нравится эта песня",
    ):
        assert not RoleRouter.is_bare_music_lookup(text), text



def test_every_bare_lookup_phrase_is_routed_to_music_downloader():
    for text in (
        "Что за песня?",
        "Что это за трек?!",
        "Кто поёт",
        "Угадай песню",
        "Название трека",
        "Как называется песня?",
        "Что за музыка?",
        "Что сейчас играет?",
    ):
        assert RoleRouter.resolve(text) == "music_downloader", text
