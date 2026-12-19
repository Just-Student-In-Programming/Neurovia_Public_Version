import pytest

from services.text_normalization import (
    deobfuscated_text_variants,
    deobfuscate_mixed_script_text,
    normalize_match_text,
)


def test_deobfuscates_mixed_latin_cyrillic_leet_title():
    assert deobfuscate_mixed_script_text("Gи4иk") == "гичик"
    assert normalize_match_text("Gи4иk") == "гичик"


def test_returns_cyrillic_and_latin_query_variants():
    variants = deobfuscated_text_variants("Gи4иk")
    assert "гичик" in variants
    assert "gichik" in variants


def test_does_not_rewrite_plain_latin_or_cyrillic_words():
    assert deobfuscate_mixed_script_text("gichik") == "gichik"
    assert deobfuscate_mixed_script_text("гичик") == "гичик"


def test_mixed_script_world_does_not_turn_latin_w_into_cyrillic_sh():
    assert deobfuscate_mixed_script_text("wоrld") == "wорлд"
    assert "world" in deobfuscated_text_variants("wоrld")



def test_preserves_at_and_dollar_leet_symbols_in_mixed_tokens():
    assert deobfuscate_mixed_script_text("Gи@иk") == "гиаик"
    assert deobfuscate_mixed_script_text("Cи$т") == "сист"



def test_normalization_preserves_ordinary_latin_and_cyrillic_words():
    assert normalize_match_text("Hello, World!") == "hello world"
    assert normalize_match_text("Группа крови") == "группа крови"


def test_preserves_leet_digits_at_token_edges_and_attached_numbers():
    for value in ("ак47", "30лет", "2024год", "пи100лет"):
        assert deobfuscate_mixed_script_text(value) == value


def test_converts_leet_digits_only_between_letters():
    assert deobfuscate_mixed_script_text("Gи4иk") == "гичик"



@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("M0rgenshtern", "morgenshtern"),
        ("D3ad", "dead"),
        ("N1ghtR1der", "nightrider"),
        ("blink182", "blink182"),
        ("sum41", "sum41"),
    ],
)
def test_deobfuscates_internal_latin_leet_without_touching_edge_numbers(
    source, expected
):
    assert deobfuscate_mixed_script_text(source) == expected



def test_plain_cyrillic_query_does_not_generate_transliteration_retries():
    assert deobfuscated_text_variants(
        "Исполнитель A Ночная Дорога"
    ) == []


def test_mixed_script_query_returns_both_cyrillic_and_latin_variants():
    variants = deobfuscated_text_variants("cuteplugg Gи4иk")
    assert "cuteplugg гичик" in variants
    assert "cuteplugg gichik" in variants
