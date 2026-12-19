"""Shared normalization helpers for music metadata matching."""

from __future__ import annotations

import re

_CYRILLIC_TRANSLITERATION = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d",
    "е": "e", "ё": "e", "ж": "zh", "з": "z", "и": "i",
    "й": "y", "к": "k", "л": "l", "м": "m", "н": "n",
    "о": "o", "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ф": "f", "х": "h", "ц": "ts", "ч": "ch",
    "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "",
    "э": "e", "ю": "yu", "я": "ya",
})

# These substitutions are intentionally applied only inside mixed-script
# tokens. Applying them to ordinary Latin text would corrupt artist names.
_MIXED_TOKEN_TRANSLITERATION = str.maketrans({
    "a": "а", "b": "б", "c": "с", "e": "е", "g": "г",
    "d": "д", "h": "х", "i": "и", "k": "к", "l": "л",
    "m": "м", "o": "о", "p": "р", "r": "р", "t": "т",
    "x": "х", "y": "у",
    "@": "а", "$": "с",
})
_LEET_DIGIT_RE = re.compile(r"(?<=[а-яa-z])[43016](?=[а-яa-z])")
_LEET_DIGIT_TRANSLITERATION = {
    "4": "ч",
    "6": "б",
    "3": "з",
    "0": "о",
    "1": "и",
}
_LATIN_LEET_RE = re.compile(r"(?<=[a-z])[013457@$](?=[a-z])")
_LATIN_LEET_TRANSLITERATION: dict[str, str] = {
    "0": "o", "1": "i", "3": "e", "4": "a",
    "5": "s", "7": "t", "@": "a", "$": "s",
}
_CYRILLIC_RE = re.compile(r"[а-яё]")
_LATIN_OR_LEET_RE = re.compile(r"[a-z0-9@$]")


def normalize_text(value: object) -> str:
    """Case-fold text, normalize ё, punctuation and whitespace."""
    text = str(value or "").casefold().replace("ё", "е")
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    return " ".join(text.split())


def deobfuscate_mixed_script_text(value: object) -> str:
    """Convert leet/Latin characters in mixed Cyrillic tokens to Cyrillic.

    Ambiguous substitutions are deliberately conservative and never applied
    to wholly Latin or wholly Cyrillic words.
    """
    raw_text = str(value or "").casefold().replace("ё", "е")
    raw_text = re.sub(r"[^\w\s@$]", " ", raw_text, flags=re.UNICODE)
    normalized = " ".join(raw_text.split())
    converted: list[str] = []
    for token in normalized.split():
        if _CYRILLIC_RE.search(token) and _LATIN_OR_LEET_RE.search(token):
            token = token.translate(_MIXED_TOKEN_TRANSLITERATION)
            token = _LEET_DIGIT_RE.sub(
                lambda match: _LEET_DIGIT_TRANSLITERATION[match.group(0)],
                token,
            )
        elif re.search(r"[a-z]", token):
            token = _LATIN_LEET_RE.sub(
                lambda match: _LATIN_LEET_TRANSLITERATION[match.group(0)],
                token,
            )
        converted.append(token)
    return " ".join(converted)


def normalize_match_text(value: object) -> str:
    """Return a matching form that tolerates mixed-script leet spellings."""
    return deobfuscate_mixed_script_text(value)


def transliterate_words(text: str, *, min_token_length: int = 3) -> str:
    """Transliterate Cyrillic words of at least the configured length."""
    return " ".join(
        token.translate(_CYRILLIC_TRANSLITERATION)
        if len(token) >= min_token_length else token
        for token in normalize_text(text).split()
    )


def deobfuscated_text_variants(value: object) -> list[str]:
    """Return distinct mixed-script and Latin-transliterated query variants."""
    original = " ".join(str(value or "").split())
    cyrillic = deobfuscate_mixed_script_text(original)
    # Plain Cyrillic text must not trigger a transliteration retry: doing so
    # duplicates provider traffic for ordinary lyric-candidate searches.
    if normalize_text(cyrillic) == normalize_text(original):
        return []
    variants: list[str] = []
    for candidate in (cyrillic, transliterate_words(cyrillic)):
        if candidate and normalize_text(candidate) != normalize_text(original):
            if candidate not in variants:
                variants.append(candidate)
    return variants


# Backwards-compatible names retained for existing imports.
def normalize_music_text(value: object) -> str:
    """Return normalized music text using the shared normalization rules."""
    return normalize_text(value)


def transliterate_music_text(value: object, *, min_token_length: int = 3) -> str:
    """Transliterate a music query while preserving short tokens."""
    return transliterate_words(str(value or ""), min_token_length=min_token_length)
