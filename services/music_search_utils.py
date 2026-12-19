"""Helpers for keeping short music-search follow-ups in context."""

from __future__ import annotations

import re


_MUSIC_CORRECTION_MARKERS = (
    "не та",
    "не тот",
    "не то",
    "не она",
    "не подходит",
    "мимо",
    "нет не та",
    "это не то",
    "не та песня",
    "не тот трек",
    "это другая",
    "это не та",
    "нет моей песни",
    "нет моей песенки",
    "другая песня",
    "другой трек",
    "там еще",
    "там ещё",
    "там поется",
    "там поётся",
    "еще поется",
    "ещё поётся",
    "еще поет",
    "ещё поёт",
    "ищи по этим словам",
    "по этим словам",
    "в ней еще",
    "в ней ещё",
)

_MUSIC_FEEDBACK_ONLY = {
    "не та",
    "не тот",
    "не то",
    "не она",
    "не подходит",
    "мимо",
    "нет не та",
    "это не то",
    "не та песня",
    "не тот трек",
    "это другая",
    "это не та",
    "нет моей песни",
    "нет моей песенки",
    "другая",
    "другой",
    "неа",
    "нет",
    "неправильно",
}


def normalize_music_text(text: str) -> str:
    """Normalize punctuation and spacing while preserving words."""
    text = (text or "").lower().replace("ё", "е")
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    return " ".join(text.split())


def clean_music_clue(text: str) -> str:
    """Remove chat commands and correction wording, keeping the lyric clue."""
    clue = (text or "").strip()
    # Remove a bot-generated Shazam/search label when users copy its result.
    clue = re.sub(
        r"^\s*(?:🎵\s*)?наш[её]л\s*:\s*",
        "",
        clue,
        flags=re.IGNORECASE,
    )

    # Remove conversational correction wording before the actual clue.
    clue = re.sub(
        r"^\s*(?:не\s+(?:та|тот|то|она)|нет|это\s+другая)\s*[,—-]?\s*"
        # Strip a correction only when it explicitly introduces a clue.
        # This preserves legitimate titles such as "Не та песня".
        r"(?=(?:там|еще|ещё|поется|поётся|поет|поёт|про)\b)"
        r"(?:там\s+)?(?:(?:еще|ещё)\s+)?"
        r"(?:(?:поется|поётся|поет|поёт)\s+)?(?:про\s+)?",
        "",
        clue,
        flags=re.IGNORECASE,
    )

    # Keep only the words after an explicit lyric-introduction phrase.
    clue = re.sub(
        r"^.*?\b(?:еще|ещё)\s+(?:поется|поётся|поет|поёт)\b\s*",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    clue = re.sub(
        r"^.*?\bпо\s+этим\s+словам\b\s*",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    clue = re.sub(
        r"^\s*(?:(?:ну|а|да|привет|здравствуй|здравствуйте|слушай|пожалуйста)\s+)*"
        r"(?:спой|кинь|скинь|найди|ищи|скачай|отправь)\s+"
        r"(?:(?:мне|эту|этот|эти|это|этого|новую)\s+)*"
        r"(?:пес\w*|трек\w*|музык\w*)\s+",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    # Some users omit the noun: "скинь, она доступна ...".
    clue = re.sub(
        r"^\s*(?:скинь|кинь|скачай|найди|ищи|отправь)\s+"
        r"(?=(?:она|ее|её|его|эту|этот|это|доступна|доступен)\b)",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    clue = re.sub(
        r"^\s*(?:она|он|это)\s+доступн[аоы]?\s+",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    clue = re.sub(
        r"\s+(?:скинь|кинь|найди|ищи|скачай|отправь|точнее)(?:\s+мне)?[.!?]*$",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    # Remove explicit correction prefixes only when they introduce additional
    # identifying text; a standalone title such as "Не та песня" is preserved.
    clue = re.sub(
        r"^\s*(?:не\s+то|не\s+та|нет|другая\s+песня|другой\s+трек)"
        r"\s*[,—-]?\s*(?!(?:песня|трек)\b)(?=\S)",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    # Author/performer wording is metadata, not part of the artist query.
    clue = re.sub(
        r"^\s*(?:исполняет|по[её]т|автор)\s+",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    clue = re.sub(
        r"\s+(?:исполняет|по[её]т|автор)\s*$",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    return " ".join(clue.split()).strip(" .,!?:;—-")


def _collapse_repeated_letters(text: str) -> str:
    """Reduce expressive repeated letters without changing ordinary spelling."""
    return re.sub(r"(.)\1{2,}", r"\1", text, flags=re.UNICODE)


def _within_one_edit(left: str, right: str) -> bool:
    """Return whether two short tokens differ by at most one edit."""
    if abs(len(left) - len(right)) > 1:
        return False
    previous = list(range(len(right) + 1))
    for index, left_char in enumerate(left, start=1):
        current = [index]
        for column, right_char in enumerate(right, start=1):
            current.append(
                min(
                    current[-1] + 1,
                    previous[column] + 1,
                    previous[column - 1] + (left_char != right_char),
                )
            )
        previous = current
    return previous[-1] <= 1


def is_music_feedback_only(text: str) -> bool:
    """True when the user rejects a result but adds no identifying clue."""
    normalized = _collapse_repeated_letters(normalize_music_text(text))
    if normalized in _MUSIC_FEEDBACK_ONLY:
        return True

    # Accept stretched or slightly mistyped short replies such as
    # "неееетууу" and "неееетау", but never consume a message containing
    # an actual artist name or lyric fragment.
    tokens = normalized.split()
    allowed_context = {
        "не", "нет", "нету", "неа", "это", "другая", "другой",
        "та", "тот", "то", "она", "песня", "песни", "трек", "трека",
        "моя", "моей", "мимо", "неправильно", "подходит",
    }
    has_negative = any(
        _within_one_edit(token, candidate)
        for token in tokens
        for candidate in ("нет", "нету", "неа")
    )
    return bool(
        tokens
        and has_negative
        and all(
            token in allowed_context
            or any(
                _within_one_edit(token, candidate)
                for candidate in ("нет", "нету", "неа")
            )
            for token in tokens
        )
    )


def is_music_status_question(text: str) -> bool:
    """Detect generic status questions that must not start a fresh search."""
    normalized = _collapse_repeated_letters(normalize_music_text(text))
    return normalized in {
        "где песня", "а где песня", "ну где песня", "где она",
        "ну где", "а песня", "где трек", "а где трек",
    }



def extract_artist_search_query(text: str) -> str | None:
    """Extract an artist name from an explicit request for any of their songs."""
    raw = " ".join((text or "").strip().strip(" .,!?:;—-").split())
    patterns = (
        r"^(?:какие\s+)?(?:песни|треки|трек)\s+(.+?)\s+(?:знаешь|посоветуешь|есть)$",
        r"^(.+?)\s+(?:любая|любую|любой|любые)\s+(?:песня|песню|трек|треки)$",
        r"^(?:любая|любую|любой|любые)\s+(?:песня|песню|трек|треки)\s+(.+)$",
        r"^(?:найди|подбери)\s+(?:любую|любая)\s+(?:песню|песня)\s+(.+)$",
    )
    for pattern in patterns:
        match = re.fullmatch(pattern, raw, flags=re.IGNORECASE)
        if match:
            artist = " ".join(match.group(1).split()).strip(" .,!?:;—-")
            if len(artist) >= 2 and len(artist.split()) <= 5:
                normalized_artist = normalize_music_text(artist)
                known_aliases = {
                    "lil pip": "Lil Peep",
                    "lil pipe": "Lil Peep",
                    "lil peep": "Lil Peep",
                }
                return known_aliases.get(normalized_artist, artist)
    return None



def is_artist_hint(text: str) -> bool:
    """Detect an explicit artist clarification such as 'Кишлак поёт'."""
    normalized = normalize_music_text(text)
    return bool(
        re.fullmatch(
            r"(?:нет )?(?:это )?[\w-]+(?: [\w-]+){0,2} поет",
            normalized,
        )
    )


def is_music_refinement(text: str) -> bool:
    """Detect a correction or an additional lyric clue for an active search."""
    normalized = _collapse_repeated_letters(normalize_music_text(text))
    if not normalized:
        return False

    return any(marker in normalized for marker in _MUSIC_CORRECTION_MARKERS)


def format_music_clues_context(clues: list[str]) -> str:
    """Format previous user clues in the shape expected by LyricsService."""
    return "\n".join(f"user: {clue}" for clue in clues if clue.strip())

 

def is_short_music_clue(text: str) -> bool:
    """Accept short artist names or lyric fragments when a search awaits a clue."""
    words = normalize_music_text(text).split()
    if not 2 <= len(words) <= 4:
        return False
    compact = "".join(words)
    return compact not in {
        "спасибобольшое", "доброеутро", "добрыйвечер",
        "хорошийдень", "какдела", "чтонового",
    }

def detect_music_variant(text: str) -> str | None:
    """Extract an explicit version modifier from a music-search follow-up."""
    normalized = normalize_music_text(text)
    variants = (
        ("slowed reverb", ("slowed reverb", "slowed + reverb")),
        ("speed up", (
            "speed up", "sped up", "speedup",
            "ускоренная", "ускоренный", "ускоренное",
            "ускоренные", "ускоренную", "ускоренной",
            "ускоренной версии",
        )),
        ("slowed", (
            "slowed", "slow version",
            "замедленная", "замедленный", "замедленное",
            "замедленные", "замедленную",
        )),
        ("nightcore", ("nightcore",)),
    )
    for canonical, phrases in variants:
        if any(phrase in normalized for phrase in phrases):
            return canonical
    return None
