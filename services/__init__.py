"""Сервисы бизнес-логики Neurovia."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from services.lyrics_service import LyricsService
    from services.music_service import MusicService

__all__ = [
    "LyricsService",
    "MusicService",
]


def __getattr__(name: str):
    """Загружает сервис только при обращении к его публичному имени."""
    if name == "LyricsService":
        from services.lyrics_service import LyricsService

        return LyricsService

    if name == "MusicService":
        from services.music_service import MusicService

        return MusicService

    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
