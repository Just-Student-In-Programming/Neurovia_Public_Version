"""Canonical unranked audio result shared across provider adapters."""
from dataclasses import dataclass, field
import math
from typing import Mapping

_SAFE_METADATA_FIELDS = frozenset({
    "id", "track_id", "title", "artist", "uploader", "channel", "channel_id",
    "source", "duration", "view_count", "like_count", "upload_date",
    "published_timestamp", "live_status", "is_live", "is_flat",
    "release_year", "album", "genre",
})


@dataclass(frozen=True, slots=True)
class AudioCandidate:
    """Provider result; uploader/channel identity is not assumed to be artist."""
    title: str
    url: str
    provider: str
    uploader: str | None = None
    artist: str | None = None
    duration_seconds: float | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    is_flat: bool = True

    @classmethod
    def from_legacy_dict(cls, value: dict, *, provider: str) -> "AudioCandidate | None":
        """Adapt a provider dictionary without dropping its metadata."""
        title, url = str(value.get("title") or "").strip(), str(value.get("url") or "").strip()
        if not title or not url:
            return None
        try:
            duration_value = value.get("duration")
            duration = (
                float(duration_value)
                if duration_value is not None and not isinstance(duration_value, bool)
                else None
            )
            if duration is not None and (not math.isfinite(duration) or duration <= 0):
                duration = None
        except (TypeError, ValueError):
            duration = None
        # Provider payloads can grow to include request headers, cookies, and
        # signed extraction URLs. An allowlist keeps only scalar catalogue
        # metadata needed by ranking; transport internals never cross Domain.
        safe_metadata = {
            key: item for key, item in value.items()
            if key in _SAFE_METADATA_FIELDS
            and isinstance(item, (str, int, float, bool, type(None)))
        }
        if duration is None:
            safe_metadata.pop("duration", None)
        else:
            safe_metadata["duration"] = duration
        return cls(title, url, str(value.get("source") or provider),
                   str(value.get("uploader") or "").strip() or None,
                   str(value.get("artist") or "").strip() or None,
                   duration, safe_metadata, bool(value.get("is_flat", True)))

    def to_legacy_dict(self) -> dict:
        """Restore the provider dictionary shape expected by legacy ranking."""
        result = dict(self.metadata)
        result.update({"title": self.title, "url": self.url, "source": self.provider,
                       "is_flat": self.is_flat})
        if self.uploader is not None:
            result["uploader"] = self.uploader
        if self.artist is not None:
            result["artist"] = self.artist
        if self.duration_seconds is not None:
            result["duration"] = self.duration_seconds
        return result
