"""Typed contract for unranked audio-provider search results."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


_RAW_METADATA_FIELDS = (
    "id", "channel", "channel_id", "uploader_id", "view_count", "like_count",
    "upload_date", "release_date", "release_timestamp", "timestamp", "live_status",
)


@dataclass(frozen=True, slots=True)
class RawTrackCandidate:
    """Provider result before relevance scoring or candidate filtering.

    The uploader identifies the publishing account, not necessarily the artist.
    """

    title: str
    uploader: str | None
    artist: str | None
    url: str
    duration: float | None
    source: str
    raw_metadata: dict[str, Any]
    is_flat: bool = True

    @classmethod
    def from_provider_entry(
        cls,
        entry: dict[str, Any],
        *,
        source: str,
        url: str,
        duration: float | None,
    ) -> RawTrackCandidate:
        """Build a safe raw candidate from a yt-dlp search entry."""
        metadata = {
            key: entry[key]
            for key in _RAW_METADATA_FIELDS
            if key in entry
            and isinstance(entry[key], (str, int, float, bool, type(None)))
        }
        uploader = str(entry.get("uploader") or "").strip() or None
        artist_value = entry.get("artist")
        artist = str(artist_value).strip() if artist_value else None
        try:
            parsed_duration = (
                float(duration) if duration not in (None, "", 0, 0.0) else None
            )
        except (TypeError, ValueError):
            parsed_duration = None
        return cls(
            title=str(entry.get("title") or "Без названия").strip(),
            uploader=uploader,
            artist=artist or None,
            url=url,
            duration=parsed_duration,
            source=source,
            raw_metadata=metadata,
            is_flat=True,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the provider contract for existing service consumers."""
        result = dict(self.raw_metadata)
        result.update(
            {
                "title": self.title,
                "uploader": self.uploader,
                "artist": self.artist,
                "url": self.url,
                "duration": self.duration,
                "source": self.source,
                "track_id": self.raw_metadata.get("id"),
                "channel": self.raw_metadata.get("channel") or self.uploader,
                "channel_id": (
                    self.raw_metadata.get("channel_id")
                    or self.raw_metadata.get("uploader_id")
                ),
                "is_flat": self.is_flat,
                "raw_metadata": dict(self.raw_metadata),
            }
        )
        return result
