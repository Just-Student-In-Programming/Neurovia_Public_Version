"""Telegram lyrics pagination state and text presentation helpers."""

import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

LYRICS_PAGE_MAX_CHARS = 1100


class LyricsUIState:
    """Bounded, thread-safe in-memory state for paginated lyric messages."""

    def __init__(
        self,
        *,
        max_tracks: int = 128,
        ttl_seconds: float = 30 * 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_tracks < 1 or ttl_seconds <= 0:
            raise ValueError("Lyrics state limits must be positive")
        self.max_tracks = max_tracks
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._lock = threading.RLock()
        self.pages: OrderedDict[tuple[tuple[int, int], str], list[str]] = OrderedDict()
        self.access: dict[tuple[tuple[int, int], str], float] = {}
        self.titles: dict[tuple[tuple[int, int], str], str] = {}
        self.modes: dict[tuple[tuple[int, int], str], str] = {}
        self.active_tracks: dict[tuple[int, int], str] = {}
        self.last_pages: dict[tuple[tuple[int, int], str], int] = {}

    @staticmethod
    def key(scope_key: tuple[int, int], track_id: str):
        """Build the cache key for one track within a user/chat scope."""
        return scope_key, str(track_id)

    def _remove(self, cache_key) -> None:
        self.pages.pop(cache_key, None)
        self.access.pop(cache_key, None)
        self.titles.pop(cache_key, None)
        self.modes.pop(cache_key, None)
        self.last_pages.pop(cache_key, None)
        scope_key, track_id = cache_key
        if self.active_tracks.get(scope_key) == track_id:
            self.active_tracks.pop(scope_key, None)

    def prune(self, now: float | None = None) -> None:
        """Remove expired entries and enforce the configured track limit."""
        current = self._clock() if now is None else now
        with self._lock:
            expired = [
                cache_key for cache_key, last_access in self.access.items()
                if current - last_access >= self.ttl_seconds
            ]
            for cache_key in expired:
                self._remove(cache_key)
            while len(self.pages) > self.max_tracks:
                self._remove(next(iter(self.pages)))

    def _touch(self, cache_key) -> None:
        self.pages.move_to_end(cache_key)
        self.access[cache_key] = self._clock()

    def get_pages(self, scope_key, track_id):
        """Return cached lyric pages and refresh their access time."""
        cache_key = self.key(scope_key, track_id)
        with self._lock:
            self.prune()
            pages = self.pages.get(cache_key)
            if pages is not None:
                self._touch(cache_key)
            return pages

    def get_active_track(self, scope_key):
        """Return the most recently active cached track for a scope."""
        with self._lock:
            self.prune()
            track_id = self.active_tracks.get(scope_key)
            if track_id is None:
                return None
            cache_key = self.key(scope_key, track_id)
            if cache_key not in self.pages:
                self.active_tracks.pop(scope_key, None)
                return None
            self._touch(cache_key)
            return track_id

    def get_title(self, scope_key, track_id: str) -> str | None:
        """Return the cached display title for a track."""
        cache_key = self.key(scope_key, track_id)
        with self._lock:
            self.prune()
            if cache_key in self.pages:
                self._touch(cache_key)
            return self.titles.get(cache_key)

    def get_mode(self, cache_key) -> str | None:
        """Return the cached lyrics interaction mode."""
        with self._lock:
            self.prune()
            if cache_key in self.pages:
                self._touch(cache_key)
            return self.modes.get(cache_key)

    def get_last_page(self, cache_key) -> int:
        """Return the last displayed page index, defaulting to the first page."""
        with self._lock:
            self.prune()
            return int(self.last_pages.get(cache_key, 0))

    def set_last_page(self, cache_key, page_index: int) -> None:
        """Store the last displayed page index for a cached track."""
        with self._lock:
            self.prune()
            if cache_key in self.pages:
                self.last_pages[cache_key] = page_index
                self._touch(cache_key)

    def store(
        self,
        scope_key,
        track_id: str,
        pages: list[str],
        title: str,
        mode: str,
        *,
        last_page: int = 0,
        make_active: bool = True,
    ) -> None:
        """Store lyric pages and their display metadata in the bounded cache."""
        cache_key = self.key(scope_key, track_id)
        with self._lock:
            self.prune()
            self.pages[cache_key] = pages
            self._touch(cache_key)
            self.titles[cache_key] = title
            self.modes[cache_key] = mode
            self.last_pages[cache_key] = last_page
            if make_active:
                self.active_tracks[scope_key] = str(track_id)
            self.prune()

def split_lyrics_pages(text: str, max_chars: int = LYRICS_PAGE_MAX_CHARS) -> list[str]:
    """Split supplied text at paragraph/line/word boundaries."""
    if not isinstance(text, str) or max_chars <= 0:
        return []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []
    pages: list[str] = []
    current = ""

    def add_piece(piece: str, separator: str = "\n\n") -> None:
        nonlocal current
        piece = piece.strip()
        if not piece:
            return
        candidate = f"{current}{separator}{piece}" if current else piece
        if len(candidate) <= max_chars:
            current = candidate
            return
        if current:
            pages.append(current)
            current = ""
        if len(piece) <= max_chars:
            current = piece
            return
        sentences = [
            sentence.strip()
            for sentence in re.split(r"(?<=[.!?…])\s+", piece)
            if sentence.strip()
        ]
        if len(sentences) > 1 and all(len(sentence) <= max_chars for sentence in sentences):
            for sentence in sentences:
                add_piece(sentence, separator=" ")
            return
        fragment = ""
        for word in piece.split():
            if len(word) > max_chars:
                if fragment:
                    pages.append(fragment)
                    fragment = ""
                for offset in range(0, len(word), max_chars):
                    part = word[offset:offset + max_chars]
                    if len(part) == max_chars:
                        pages.append(part)
                    else:
                        fragment = part
                continue
            candidate_word = f"{fragment} {word}" if fragment else word
            if len(candidate_word) <= max_chars:
                fragment = candidate_word
            else:
                if fragment:
                    pages.append(fragment)
                fragment = word
        current = fragment

    for paragraph in normalized.split("\n\n"):
        lines = [line.strip() for line in paragraph.splitlines() if line.strip()]
        if not lines:
            continue
        block = "\n".join(lines)
        if len(block) <= max_chars:
            add_piece(block)
        else:
            for line_index, line in enumerate(lines):
                add_piece(line, separator="\n" if line_index else "\n\n")
    if current:
        pages.append(current)
    return pages


def format_lyrics_page(pages: list[str], page_index: int) -> str:
    """Render a page with its position in the supplied text."""
    return f"Текст · Страница {page_index + 1}/{len(pages)}\n\n{pages[page_index]}"
