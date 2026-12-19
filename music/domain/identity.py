"""Provider-independent music identity helpers.

These helpers are kept free of Telegram and service dependencies so both
presentation and application code can share stable track identities.
"""

import hashlib
import re


def _normalise_track_identity(artist: object, title: object) -> tuple[str, str]:
    """Build a provider-independent identity for a rejected song."""

    def normalize(value: object) -> str:
        text = str(value or "").casefold().replace("ё", "е")
        return " ".join(re.sub(r"[^\w\s]", " ", text).split())

    return normalize(artist), normalize(title)


def _genius_lyrics_record_id(artist: object, title: object, url: object) -> str:
    """Build a compact stable ID suitable for Telegram callback data."""
    normalized_artist, normalized_title = _normalise_track_identity(artist, title)
    identity_source = (
        f"{normalized_artist}\0{normalized_title}\0{str(url or '')}"
    )
    return "g" + hashlib.sha256(
        identity_source.encode("utf-8")
    ).hexdigest()[:20]


def parse_provider_track_title(title: object) -> tuple[str | None, str]:
    """Split explicit provider artist/title wrappers without losing versions."""
    raw = re.sub(r"\s+", " ", str(title or "").strip())
    if not raw:
        return None, ""

    quoted = re.match(
        r"""^(?P<artist>.+?)\s+[«„“"'](?P<title>.+?)[»“”"']$""",
        raw,
    )
    if quoted:
        artist = quoted.group("artist").strip(" -—|")
        track_title = quoted.group("title").strip()
        if artist and track_title:
            return artist, track_title

    separated = re.match(r"^(?P<artist>.+?)\s+[-—–|]\s+(?P<title>.+)$", raw)
    if separated:
        artist = separated.group("artist").strip()
        track_title = separated.group("title").strip()
        if artist and track_title:
            return artist, track_title

    # Some provider titles omit spaces around a hyphen inside the artist name,
    # then separate the final one-word track title with whitespace.
    joined_artist = re.match(
        r"^(?P<artist>.+[-—–][^\s]+)\s+(?P<title>[^\s]+)$",
        raw,
    )
    if joined_artist:
        artist = joined_artist.group("artist").strip()
        track_title = joined_artist.group("title").strip()
        if artist and track_title:
            return artist, track_title

    # Strip upload wrappers only; Remix/Live/Slowed are meaningful identity data.
    cleaned = re.sub(
        r"\s*[\[(](?:official\s+(?:audio|video)|lyrics?|visuali[sz]er)[\])]\s*$",
        "", raw, flags=re.IGNORECASE,
    ).strip()
    return None, cleaned or raw
