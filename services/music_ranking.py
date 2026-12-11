"""Deterministic relevance and version scoring for music search results."""

from __future__ import annotations

import math
import re
from difflib import SequenceMatcher


_VERSION_MARKERS = (
    ("karaoke", ("karaoke", "караоке")),
    ("instrumental", ("instrumental", "инструментал", "минус")),
    ("cover", ("cover version", "cover by", "acoustic cover", "covered by", "кавер")),
    ("parody", ("parody", "пародия", "пародийная")),
    ("remix", ("remix", "ремикс", "rework", "bootleg")),
    ("nightcore", ("nightcore",)),
    ("slowed_reverb", ("slowed reverb", "slowed + reverb", "slowed and reverb")),
    ("slowed", ("slowed", "slow version")),
    ("speed_up", ("speed up", "sped up", "speedup")),
    ("live", ("concert", "концерт", "live version", "live performance", "live at", "live from")),
    ("acoustic", ("acoustic", "акустическая", "акустика")),
    ("mashup", ("mashup", "мэшап")),
)

_OFFICIAL_MARKERS = ("official", "topic", "vevo", "records", "recordings")


def _normalize(value: object) -> str:
    text = str(value or "").casefold().replace("ё", "е")
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    return " ".join(text.split())


def _tokens(value: object) -> set[str]:
    return {
        token
        for token in _normalize(value).split()
        if len(token) > 1
    }


def _similarity(expected: object, actual: object) -> float:
    expected_text = _normalize(expected)
    actual_text = _normalize(actual)
    if not expected_text or not actual_text:
        return 0.0
    expected_tokens = _tokens(expected_text)
    actual_tokens = _tokens(actual_text)
    overlap = (
        len(expected_tokens & actual_tokens) / len(expected_tokens)
        if expected_tokens else 0.0
    )
    sequence = SequenceMatcher(None, expected_text, actual_text).ratio()
    return max(overlap, sequence)


def classify_music_version(title: object) -> str:
    """Return a descriptive version label, or 'original_or_unspecified'."""
    normalized = _normalize(title)
    for version, markers in _VERSION_MARKERS:
        for marker in markers:
            normalized_marker = _normalize(marker)
            if normalized_marker and re.search(
                rf"(?<!\w){re.escape(normalized_marker)}(?!\w)",
                normalized,
            ):
                return version
    # A trailing standalone "live" is a common upload label. Avoid treating
    # song titles such as "Live and Let Die" or "Alive" as concert recordings.
    if normalized.endswith(" live"):
        return "live"
    if normalized.endswith((" cover", " кавер")):
        return "cover"
    return "original_or_unspecified"


def _requested_version(query: object) -> str | None:
    return classify_music_version(query) if classify_music_version(query) != "original_or_unspecified" else None


def assess_music_candidate(
    track: dict,
    expected: dict | None = None,
    *,
    query: str = "",
) -> dict:
    """Attach relevance, version and non-authoritative originality signals."""
    expected = expected or {}
    expected_title = str(expected.get("title") or query or "")
    expected_artist = str(expected.get("artist") or "")

    actual_title = str(track.get("title") or "")
    actual_artist = str(track.get("artist") or "")
    channel = str(track.get("channel") or track.get("uploader") or actual_artist)

    title_query = expected_title
    if not expected.get("title") and not expected_artist and actual_artist:
        artist_tokens = _tokens(actual_artist)
        remaining_query_tokens = [
            token
            for token in _normalize(expected_title).split()
            if token not in artist_tokens
        ]
        if remaining_query_tokens:
            title_query = " ".join(remaining_query_tokens)

    title_score = _similarity(title_query, actual_title)
    if expected_artist:
        artist_evidence = " ".join(
            value
            for value in (actual_artist, channel)
            if _normalize(value) not in {"youtube", "soundcloud", "vk"}
        ).strip()
        artist_score = (
            _similarity(expected_artist, artist_evidence)
            if artist_evidence else 0.4
        )
    else:
        artist_score = 0.5

    expected_title_tokens = _tokens(title_query)
    actual_tokens = _tokens(actual_title)
    overlap = (
        len(expected_title_tokens & actual_tokens) / len(expected_title_tokens)
        if expected_title_tokens else 0.0
    )
    minimum_overlap = 1.0 if len(expected_title_tokens) == 1 else 0.6
    title_match = bool(expected_title_tokens) and (
        overlap >= minimum_overlap or title_score >= 0.72
    )

    version = classify_music_version(actual_title)
    requested_version = _requested_version(query or expected_title)
    version_penalties = {
        "karaoke": 0.42,
        "instrumental": 0.38,
        "cover": 0.32,
        "parody": 0.42,
        "remix": 0.24,
        "nightcore": 0.22,
        "slowed_reverb": 0.20,
        "slowed": 0.16,
        "speed_up": 0.16,
        "live": 0.12,
        "acoustic": 0.08,
        "mashup": 0.30,
        "original_or_unspecified": 0.0,
    }
    version_penalty = version_penalties[version]
    if requested_version == version:
        version_penalty = 0.0
    elif requested_version and version != "original_or_unspecified":
        version_penalty = min(0.5, version_penalty + 0.12)

    channel_normalized = _normalize(channel)
    artist_normalized = _normalize(expected_artist or actual_artist)
    official_signal = (
        any(
            marker in channel_normalized.split()
            for marker in _OFFICIAL_MARKERS
        )
        or channel_normalized.endswith("vevo")
    )
    artist_channel_match = bool(
        artist_normalized
        and _similarity(artist_normalized, channel_normalized) >= 0.72
    )
    official_bonus = (
        0.10 if official_signal and artist_channel_match
        else 0.04 if official_signal
        else 0.0
    )

    try:
        views = max(0, int(track.get("view_count") or 0))
    except (TypeError, ValueError):
        views = 0
    try:
        likes = max(0, int(track.get("like_count") or 0))
    except (TypeError, ValueError):
        likes = 0

    # Popularity is a small positive tie-breaker. Zero or low views never
    # disqualify a new, niche or long-tail original recording.
    popularity_bonus = min(0.035, math.log1p(views) / 600)
    popularity_bonus += min(0.015, math.log1p(likes) / 600)

    # Absence of a remix/cover marker is not proof of originality. Start from
    # a neutral prior and raise it only for explicit source signals.
    originality_score = max(
        0.0,
        min(1.0, 0.65 - version_penalty + official_bonus),
    )
    ranking_score = (
        title_score * 0.55
        + artist_score * 0.30
        + originality_score * 0.12
        + popularity_bonus * 0.03
    )

    artist_confident = (
        artist_score >= 0.68
        if expected_artist
        else title_score >= 0.92
    )
    if title_score >= 0.84 and artist_confident and version_penalty < 0.20:
        confidence = "high"
    elif title_score >= 0.62:
        confidence = "medium"
    else:
        confidence = "low"

    assessed = dict(track)
    assessed.update(
        {
            "title_match": title_match,
            "match_confidence": confidence,
            "title_match_score": round(title_score, 4),
            "artist_match_score": round(artist_score, 4),
            "originality_score": round(originality_score, 4),
            "ranking_score": round(ranking_score, 4),
            "version_type": version,
            "official_channel_signal": bool(official_signal),
        }
    )
    return assessed


def rank_music_results(
    results: list[dict],
    query: str,
    *,
    expected: dict | None = None,
) -> list[dict]:
    """Score candidates without discarding low-popularity or low-confidence results."""
    ranked = [
        assess_music_candidate(item, expected, query=query)
        for item in results
    ]
    return sorted(
        ranked,
        key=lambda item: (
            item.get("ranking_score", 0.0),
        ),
        reverse=True,
    )
