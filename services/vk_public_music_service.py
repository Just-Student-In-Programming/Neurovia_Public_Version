"""Experimental search of publicly indexed VK wall posts, without authentication."""

from __future__ import annotations

import logging
import re
import threading
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote_plus, unquote, urlparse
from urllib.request import Request, urlopen

import yt_dlp

logger = logging.getLogger("music.provider.vk")

SEARCH_TIMEOUT = 7
EXTRACT_TIMEOUT = 7
MAX_POSTS_TO_CHECK = 3


class _SearchResultParser(HTMLParser):
    """Collect DuckDuckGo HTML result links and their visible titles."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict[str, str]] = []
        self._current: dict[str, str] | None = None
        self._in_title = False

    def handle_starttag(self, tag: str, attrs) -> None:
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())

        if tag == "a" and "result__a" in classes:
            self._current = {"href": attributes.get("href", ""), "title": ""}
            self._in_title = True

    def handle_data(self, data: str) -> None:
        if self._current is not None and self._in_title:
            self._current["title"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._current is not None:
            self._in_title = False
            href = self._current["href"]
            if href:
                self.results.append(self._current)
            self._current = None


class VKPublicMusicService:
    """Find playable audio attached to publicly indexed VK wall posts.

    This service does not log in, use cookies, request credentials, or call
    VK's private audio API. Search coverage depends on external indexing.
    """

    @staticmethod
    def _unwrap_search_url(url: str) -> str | None:
        if not url:
            return None

        parsed = urlparse(url)
        if parsed.hostname and parsed.hostname.endswith("duckduckgo.com"):
            target = parse_qs(parsed.query).get("uddg", [None])[0]
            url = unquote(target) if target else ""

        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if host not in {"vk.com", "www.vk.com", "vk.ru", "www.vk.ru"}:
            return None

        # yt-dlp's VK wall-post extractor currently recognizes vk.com URLs.
        # Canonicalize public VK domains before passing the post to it.
        parsed = parsed._replace(scheme="https", netloc="vk.com")

        # Only public wall posts are relevant; do not follow profiles,
        # messages, login pages, or unrelated VK destinations.
        if not (
            re.search(r"/wall-?\d+_\d+", parsed.path)
            or re.search(r"(?:^|[?&])w=wall-?\d+_\d+", parsed.query)
        ):
            return None

        return parsed.geturl()

    @staticmethod
    def _tokens(value: str) -> set[str]:
        normalized = (value or "").casefold().replace("ё", "е")
        normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
        ignored = {"official", "audio", "video", "music", "песня", "трек"}
        return {
            token for token in normalized.split()
            if len(token) > 1 and token not in ignored
        }

    @classmethod
    def _matches_track(cls, info: dict, artist: str, title: str) -> bool:
        expected_title = cls._tokens(title)
        expected_artist = cls._tokens(artist)
        actual = cls._tokens(
            f"{info.get('title') or ''} {info.get('track') or ''} "
            f"{info.get('artist') or ''} {info.get('uploader') or ''} "
            f"{info.get('channel') or ''}"
        )

        if not expected_title or not expected_artist or not actual:
            return False

        title_match = len(expected_title & actual) / len(expected_title) >= (
            1.0 if len(expected_title) == 1 else 0.6
        )
        artist_match = len(expected_artist & actual) / len(expected_artist) >= 0.75
        return title_match and artist_match

    @staticmethod
    def _has_audio(info: dict) -> bool:
        formats = info.get("formats") or []
        if any(
            item.get("acodec") not in (None, "none")
            for item in formats
        ):
            return True
        return info.get("acodec") not in (None, "none")

    def _search_public_posts(
        self,
        artist: str,
        title: str,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, str]]:
        """Search indexed public VK wall posts and stop early when cancellation is requested."""
        if cancel_event is not None and cancel_event.is_set():
            return []

        query = quote_plus(f'site:vk.com/wall "{artist}" "{title}"')
        request = Request(
            f"https://html.duckduckgo.com/html/?q={query}",
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 Chrome/126.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml",
            },
        )

        with urlopen(request, timeout=SEARCH_TIMEOUT) as response:
            if response.status != 200:
                return []
            html = response.read(1_500_000).decode("utf-8", errors="replace")

        if cancel_event is not None and cancel_event.is_set():
            return []

        parser = _SearchResultParser()
        parser.feed(html)

        posts = []
        seen = set()
        for result in parser.results:
            if cancel_event is not None and cancel_event.is_set():
                break
            url = self._unwrap_search_url(result["href"])
            if not url or url in seen:
                continue
            seen.add(url)
            posts.append({"url": url, "search_title": result["title"]})
            if len(posts) >= MAX_POSTS_TO_CHECK:
                break
        return posts

    def search_track(
        self,
        artist: str,
        title: str,
        max_results: int = 2,
        cancel_event: threading.Event | None = None,
    ) -> list[dict] | None:
        """Resolve matching playable audio from public VK posts without authentication."""
        artist = (artist or "").strip()
        title = (title or "").strip()
        if (
            not artist
            or not title
            or (cancel_event is not None and cancel_event.is_set())
        ):
            return None

        logger.info(
            "[MUSIC][SOURCE][VK_PUBLIC][START] artist=%r title=%r",
            artist,
            title,
        )

        try:
            posts = self._search_public_posts(
                artist,
                title,
                cancel_event=cancel_event,
            )
        except Exception as exc:
            logger.warning(
                "[MUSIC][SOURCE][VK_PUBLIC][SEARCH_ERROR] type=%s",
                type(exc).__name__,
            )
            return None

        if cancel_event is not None and cancel_event.is_set():
            return None

        results = []
        for post in posts:
            if cancel_event is not None and cancel_event.is_set():
                return results or None

            options = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": False,
                "skip_download": True,
                "socket_timeout": EXTRACT_TIMEOUT,
                "retries": 0,
                "extractor_retries": 0,
            }
            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(post["url"], download=False)
            except Exception as exc:
                logger.debug(
                    "[MUSIC][SOURCE][VK_PUBLIC][POST_UNAVAILABLE] type=%s",
                    type(exc).__name__,
                )
                continue

            if cancel_event is not None and cancel_event.is_set():
                return results or None
            if not info:
                continue

            # VK wall posts are playlists in yt-dlp: each audio attachment
            # appears as a separate entry. A single-post result is also
            # accepted for compatibility with other extractor versions.
            entries = info.get("entries") or [info]
            for entry in entries:
                if cancel_event is not None and cancel_event.is_set():
                    return results or None
                if not entry or not self._has_audio(entry):
                    continue
                if not self._matches_track(entry, artist, title):
                    continue

                results.append(
                    {
                        "title": (
                            entry.get("track")
                            or entry.get("title")
                            or title
                        ),
                        "artist": (
                            entry.get("artist")
                            or entry.get("uploader")
                            or artist
                        ),
                        # Keep the public post URL: yt-dlp resolves the media
                        # again at download time instead of storing expiring URLs.
                        "url": (
                            entry.get("webpage_url")
                            or entry.get("url")
                            or post["url"]
                        ),
                        "duration": entry.get("duration") or 0,
                        "source": "VK",
                    }
                )
                if len(results) >= max_results:
                    break
            if len(results) >= max_results:
                break

        logger.info(
            "[MUSIC][SOURCE][VK_PUBLIC][%s] artist=%r title=%r results=%s",
            "SUCCESS" if results else "NO_RESULTS",
            artist,
            title,
            len(results),
        )
        return results or None
