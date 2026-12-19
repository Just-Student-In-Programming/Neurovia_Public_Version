from services.music_search_utils import (
    clean_music_clue,
    detect_music_variant,
    extract_artist_search_query,
    format_music_clues_context,
    is_artist_hint,
    is_music_feedback_only,
    is_music_refinement,
    is_music_status_question,
)


def test_clean_full_music_download_command_keeps_lyric_words():
    assert clean_music_clue(
        "кинь песню убей меня выкинь тело"
    ) == "убей меня выкинь тело"


def test_clean_follow_up_keeps_new_lyric_fragment():
    assert clean_music_clue(
        "не та там еще поется убивая красивых людей как мне остановиться"
    ) == "убивая красивых людей как мне остановиться"


def test_clean_artist_hint_keeps_name():
    assert clean_music_clue("не та там Wyntella") == "Wyntella"


def test_trailing_download_command_is_removed():
    assert clean_music_clue(
        "беги оставляя следы на песке скинь"
    ) == "беги оставляя следы на песке"


def test_detects_music_corrections_and_plain_rejection():
    assert is_music_refinement("не та там винтелла")
    assert is_music_refinement("там еще поется другая строчка")
    assert is_music_feedback_only("не та")


def test_formats_previous_clues_for_lyrics_search():
    assert format_music_clues_context(
        ["первая строчка", "вторая строчка"]
    ) == "user: первая строчка\nuser: вторая строчка"


def test_does_not_strip_a_song_title_starting_with_ne_ta():
    assert clean_music_clue("Не та песня") == "Не та песня"


def test_preserves_words_that_may_be_part_of_the_lyrics():
    assert clean_music_clue("Ищи меня") == "Ищи меня"
    assert clean_music_clue("Убивая красивых людей как мне остановиться") == (
        "Убивая красивых людей как мне остановиться"
    )


def test_removes_optional_availability_wording_from_download_request():
    assert clean_music_clue(
        "скинь она доступна убей меня"
    ) == "убей меня"


def test_cleans_command_with_demonstrative_before_song_noun():
    assert clean_music_clue(
        "найди эту песню беги оставляя следы"
    ) == "беги оставляя следы"


def test_cleans_follow_up_that_names_an_artist():
    assert clean_music_clue(
        "не та там поется про винтеллу"
    ) == "винтеллу"


def test_cleans_spoken_song_request_with_typo_and_correction_word():
    assert clean_music_clue(
        "спой песенеку убей меня выкинь тело точнее"
    ) == "убей меня выкинь тело"



def test_detects_feedback_phrases_from_real_conversation():
    assert is_music_feedback_only("нет моей песни...")
    assert is_music_feedback_only("это другая")
    assert is_music_refinement("нет там поется про виндела")


def test_clean_artist_hint_after_correction_prefix():
    assert clean_music_clue("нет там поется про виндела") == "виндела"
    assert clean_music_clue("это другая, там поется про Wyntella") == "Wyntella"



def test_recognizes_short_music_rejections_without_new_clues():
    for phrase in (
        "это другая",
        "не та",
        "нет",
        "не то",
        "мимо",
        "нет, не та",
        "не та песня",
        "не тот трек",
        "это не то",
    ):
        assert is_music_feedback_only(phrase), phrase



def test_removes_greeting_and_music_request_prefix():
    assert clean_music_clue(
        "привет скинь песню убей меня выкинь тело винтела"
    ) == "убей меня выкинь тело винтела"



def test_detects_explicit_artist_clarifications():
    assert is_artist_hint("Кишлак поёт")
    assert is_artist_hint("нет, Кишлак поет")
    assert not is_artist_hint("сегодня хорошая погода")
    assert not is_artist_hint("да")



def test_recognizes_stretched_and_slightly_mistyped_rejections():
    for phrase in (
        "нету",
        "неееет",
        "нетууу",
        "неееетау",
        "НЕЕЕЕТУ!!!",
        "неее, это не та песня",
    ):
        assert is_music_feedback_only(phrase), phrase


def test_does_not_treat_a_new_lyric_or_artist_as_feedback_only():
    assert not is_music_feedback_only("нет, там поётся про виндела")
    assert not is_music_feedback_only("нету, исполнитель Wyntella")


def test_recognizes_stretched_music_correction_with_new_clue():
    assert is_music_refinement("нееее та, там ещё поётся про виндела")


def test_detects_generic_music_status_questions():
    for phrase in ("где песня", "ну где песня", "ГДЕ ПЕЕЕЕСНЯ???", "а где трек"):
        assert is_music_status_question(phrase), phrase


def test_accepts_short_artist_and_lyric_clues_while_waiting_for_refinement():
    from services.music_search_utils import is_short_music_clue

    assert is_short_music_clue("Пошлая Молли")
    assert is_short_music_clue("буду твоим песиком")
    assert not is_short_music_clue("спасибо большое")
    assert not is_short_music_clue("окей")



def test_detects_english_music_version_modifiers():
    assert detect_music_variant("в speed up") == "speed up"
    assert detect_music_variant("sped up version") == "speed up"
    assert detect_music_variant("slowed reverb") == "slowed reverb"
    assert detect_music_variant("nightcore") == "nightcore"
    assert detect_music_variant("обычная версия") is None



def test_extracts_artist_from_any_song_requests():
    assert extract_artist_search_query("lil pipe любая песня") == "Lil Peep"
    assert extract_artist_search_query("lil pip любая песня") == "Lil Peep"
    assert extract_artist_search_query("какие песни lil pip знаешь") == "Lil Peep"
    assert extract_artist_search_query("какие песни лил пипа знаешь") == "лил пипа"
    assert extract_artist_search_query("любую песню Lil Peep") == "Lil Peep"
    assert extract_artist_search_query("треки Lil Peep посоветуешь") == "Lil Peep"


def test_does_not_mistake_lyric_fragments_for_artist_requests():
    assert extract_artist_search_query("знай что ангелы не спят") is None
    assert extract_artist_search_query("буду твоим песиком") is None



def test_clean_music_clue_removes_correction_and_artist_author_markers():
    assert clean_music_clue(
        "не то время и стекло исполняет"
    ) == "время и стекло"



def test_clean_music_clue_removes_bot_found_prefix():
    assert clean_music_clue(
        "🎵 Нашёл: Exile, STOPBAN & DILBLIN — MiMiMaMaMu"
    ) == "Exile, STOPBAN & DILBLIN — MiMiMaMaMu"
    assert clean_music_clue(
        "Нашел: Exile, STOPBAN & DILBLIN — MiMiMaMaMu"
    ) == "Exile, STOPBAN & DILBLIN — MiMiMaMaMu"


def test_detects_russian_music_version_modifiers():
    for phrase in (
        "ускоренная версия",
        "ускоренный вариант",
        "ускоренное звучание",
        "ускоренные биты",
        "сделай ускоренную",
    ):
        assert detect_music_variant(phrase) == "speed up"

    for phrase in (
        "замедленная версия",
        "замедленный вариант",
        "замедленное звучание",
        "замедленные биты",
        "сделай замедленную",
    ):
        assert detect_music_variant(phrase) == "slowed"
