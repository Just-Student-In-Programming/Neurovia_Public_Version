"""Music identification through Genius and LRCLIB metadata providers.

LRCLIB lyric payloads are cached by track ID in the shared music search cache.
"""

import hashlib
from email.utils import parsedate_to_datetime
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from difflib import SequenceMatcher
from typing import Any

import lyricsgenius
import requests

import config
from services.music_search_utils import clean_music_clue
from services.groq_usage import chat_completion


logger = logging.getLogger(__name__)

LYRIC_CANDIDATE_VERIFY_LIMIT = 5
LYRIC_SEARCH_CLUE_LIMIT = 2
LYRICS_SEARCH_TIMEOUT_SECONDS = 30.0



_LYRIC_IGNORED_WORDS = {
    "это", "там", "как", "что", "или", "для", "мне", "меня",
    "тебя", "тебе", "его", "ее", "её", "она", "они", "все",
    "всё", "мой", "моя", "мое", "моё", "твой", "твоя", "так",
    "еще", "ещё", "уже", "просто", "очень", "если", "когда",
    "песня", "песню", "трек", "скинь", "найди", "привет",
}


def _significant_lyric_words(value: str) -> list[str]:
    """Return normalized words useful for matching a remembered lyric clue."""
    return [
        word for word in _normalise(value).split()
        if len(word) > 2 and word not in _LYRIC_IGNORED_WORDS
    ]


def _find_contiguous_lyric_match(
    query_words: list[str],
    lyric_words: list[str],
) -> tuple[int, int] | None:
    """Find an ordered phrase without skipping words inside the lyric text."""
    minimum_match_size = (
        len(query_words) - 1 if len(query_words) > 3 else len(query_words)
    )
    if len(query_words) < 3 or len(lyric_words) < minimum_match_size:
        return None

    variants = [query_words]
    if len(query_words) > 3:
        variants.extend(
            query_words[:index] + query_words[index + 1:]
            for index in range(len(query_words))
        )

    for variant in variants:
        for offset in range(len(lyric_words)):
            cursor = offset
            matched_end = offset - 1
            matched = True
            for expected in variant:
                best_index = None
                best_ratio = 0.0
                # Allow a small inserted word or ASR artifact between heard
                # words, but keep the phrase ordered and locally contiguous.
                for index in range(cursor, min(len(lyric_words), cursor + 3)):
                    ratio = SequenceMatcher(
                        None, expected, lyric_words[index]
                    ).ratio()
                    if ratio > best_ratio:
                        best_ratio = ratio
                        best_index = index
                threshold = (
                    0.75
                    if best_index is not None
                    and min(len(expected), len(lyric_words[best_index])) >= 5
                    else 0.78
                )
                if best_index is None or best_ratio < threshold:
                    matched = False
                    break
                matched_end = best_index
                cursor = best_index + 1
            if matched:
                return offset, matched_end
    return None


def _normalise(value: str) -> str:
    """Нормализует строку для сравнения названий и исполнителей."""
    value = (value or "").lower().replace("ё", "е")
    value = re.sub(r"[^\w\s]", " ", value)
    return " ".join(value.split())


def _clean_genius_metadata(value: str) -> str:
    """Remove Genius release/credit tags before querying LRCLIB metadata."""
    cleaned = str(value or "").strip()
    # Square-bracketed fragments are almost always annotations, production
    # credits, release tags, or version labels rather than the canonical name.
    cleaned = re.sub(r"\s*\[[^\]]*\]", " ", cleaned)
    # Keep meaningful parenthetical title text, but remove common credits and
    # release/version annotations appended by Genius.
    cleaned = re.sub(
        r"\s*\((?=[^)]*(?:feat(?:uring)?\.?|ft\.?|prod\.?|produced by|"
        r"remix|remaster(?:ed)?|official|version|edit|live|acoustic|instrumental))"
        r"[^)]*\)",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\s*[-|–—]\s*(?:official(?: music)? video|official audio|lyrics video|"
        r"lyrics|prod\.?\s+by\b).*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -|–—")
    return cleaned.strip()


class LyricsService:
    """Ищет песни по названию, исполнителю и фрагментам текста."""

    def __init__(self, client=None, cache=None):
        self.client = client
        self.cache = cache
        self._result_cache: OrderedDict[str, tuple[float, dict, int]] = OrderedDict()
        self._result_cache_size = 0
        self._result_cache_max_bytes = 2 * 1024 * 1024
        self._result_cache_max_entries = 128
        self._result_cache_lock = threading.Lock()
        self._genius_semaphore = threading.BoundedSemaphore(3)
        # LRCLIB has a separate single-request lane and shared backoff window.
        self._lrclib_semaphore = threading.BoundedSemaphore(1)
        self._lrclib_rate_lock = threading.Lock()
        self._lrclib_next_request_at = 0.0
        self._lrclib_retry_at = 0.0


    @staticmethod
    def _close_genius_session(genius) -> None:
        """Close the requests session owned by one short-lived Genius client."""
        session = getattr(genius, "_session", None)
        close = getattr(session, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                logger.warning("Could not close Genius HTTP session.", exc_info=True)

    @staticmethod
    def _plain_lyrics(record: dict[str, Any]) -> str:
        """Extract readable lyrics from an LRCLIB record."""
        plain = record.get("plainLyrics")
        if isinstance(plain, str) and plain.strip():
            return plain.strip()

        synced = record.get("syncedLyrics")
        if not isinstance(synced, str) or not synced.strip():
            return ""

        lines = []
        for line in synced.splitlines():
            cleaned = line.strip()
            if cleaned.startswith("[") and "]" in cleaned:
                cleaned = cleaned.split("]", 1)[1].strip()
            if cleaned:
                lines.append(cleaned)
        return "\n".join(lines)

    def _parse_song_query(self, query: str) -> dict[str, str | None]:
        """Separate explicit title, artist and user-supplied lyric wording."""
        fallback = {
            "track_name": None,
            "artist_name": None,
            "lyric_fragment": None,
        }
        raw = " ".join((query or "").split())

        def fallback_terms() -> dict[str, str | None]:
            terms = dict(fallback)
            raw_words = raw.split()
            looks_like_short_title = (
                len(raw_words) <= 2
                or (
                    len(raw_words) == 3
                    and raw_words[1].casefold() in {"и", "а", "но", "или"}
                )
            )
            if len(raw_words) >= 3 and not looks_like_short_title:
                terms["lyric_fragment"] = raw
            elif raw:
                terms["track_name"] = raw
            return terms

        if not raw:
            return fallback
        if not self.client:
            return fallback_terms()

        try:
            response = chat_completion(
                self.client,
                model=config.GROQ_CLASSIFIER_MODEL,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Разбери запрос пользователя для поиска одной песни. "
                            "Извлеки только явно названные название песни, исполнителя "
                            "и фрагмент текста песни. Пользователь может указать любые "
                            "из этих полей в любой комбинации. Не додумывай отсутствующие "
                            "данные и не превращай слова из текста песни в название или "
                            "исполнителя. Верни строго JSON с ключами track_name, "
                            "artist_name, lyric_fragment; неизвестные поля — null. "
                            "Сохраняй исходное написание, не добавляй пояснений."
                        ),
                    },
                    {"role": "user", "content": raw},
                ],
                temperature=0,
                max_completion_tokens=120,
                reasoning_effort="low",
                timeout=8.0,
            )
            content = (response.choices[0].message.content or "").strip()
            if content.startswith("```"):
                content = content.split("\n", 1)[-1].strip()
            if content.lower().startswith("json"):
                content = content[4:].strip()
            content = content.rstrip("`").strip()
            parsed = json.loads(content)
            if not isinstance(parsed, dict):
                return fallback_terms()

            result = {}
            for key in fallback:
                value = parsed.get(key)
                result[key] = (
                    " ".join(value.split())
                    if isinstance(value, str) and value.strip()
                    else None
                )

            if any(result.values()):
                return result

            # A valid JSON response with three null fields is not a useful
            # classification. Preserve the same heuristic fallback used when
            # Groq is unavailable: long input is a lyric clue, short input is
            # more likely a title/artist query. This ensures find_lyrics_record
            # enters the same Genius discovery pipeline as music search.
            return fallback_terms()
        except Exception:
            logger.debug(
                "Не удалось разобрать поля музыкального запроса; использую исходную фразу.",
                exc_info=True,
            )
            return fallback_terms()

    def _lrclib_search(
        self,
        params: dict[str, str],
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        """Search LRCLIB with bounded concurrency, pacing and provider backoff."""
        if cancel_event is not None and cancel_event.is_set():
            return []

        acquire_deadline = time.monotonic() + 3.0
        acquired = False
        while not acquired:
            if cancel_event is not None and cancel_event.is_set():
                return []
            remaining = acquire_deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("LRCLIB concurrency limit reached.")
                return []
            acquired = self._lrclib_semaphore.acquire(
                timeout=min(0.2, remaining)
            )

        try:
            with self._lrclib_rate_lock:
                now = time.monotonic()
                if now < self._lrclib_retry_at:
                    logger.info("LRCLIB request deferred until Retry-After expires.")
                    return []

                wait_seconds = max(0.0, self._lrclib_next_request_at - now)
                if wait_seconds and cancel_event is not None:
                    if cancel_event.wait(wait_seconds):
                        return []
                elif wait_seconds:
                    time.sleep(wait_seconds)

                if cancel_event is not None and cancel_event.is_set():
                    return []
                self._lrclib_next_request_at = time.monotonic() + 0.7

            response = requests.get(
                "https://lrclib.net/api/search",
                params=params,
                headers={
                    "User-Agent": (
                        "Neurovia/1.0 "
                        "(https://github.com/Just-Student-In-Programming/Neurovia)"
                    )
                },
                timeout=(3.0, 8.0),
            )

            if response.status_code in {429, 503}:
                retry_after = (getattr(response, "headers", {}) or {}).get(
                    "Retry-After", "1"
                )
                try:
                    retry_delay = max(1.0, float(retry_after))
                except (TypeError, ValueError):
                    try:
                        retry_date = parsedate_to_datetime(retry_after)
                        retry_delay = max(
                            1.0, retry_date.timestamp() - time.time()
                        )
                    except (TypeError, ValueError, OverflowError):
                        retry_delay = 1.0

                with self._lrclib_rate_lock:
                    self._lrclib_retry_at = max(
                        self._lrclib_retry_at,
                        time.monotonic() + retry_delay,
                    )
                logger.warning(
                    "LRCLIB temporarily throttled the request. "
                    "status=%s retry_after=%s",
                    response.status_code,
                    retry_after,
                )
                return []

            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list):
                logger.warning("LRCLIB returned an unexpected search payload.")
                return []
            return [
                item for item in payload[:20]
                if isinstance(item, dict)
            ]
        except requests.RequestException:
            logger.warning("LRCLIB request failed.", exc_info=True)
            return []
        except (TypeError, ValueError):
            logger.warning("LRCLIB returned invalid JSON.", exc_info=True)
            return []
        finally:
            self._lrclib_semaphore.release()

    def find_lyrics_record(
        self,
        query: str,
        *,
        cancel_event: threading.Event | None = None,
        require_lyrics: bool = False,
        genius_result: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve a song, cache its provider payload, and return metadata plus lyrics."""
        if cancel_event is not None and cancel_event.is_set():
            return None

        terms = self._parse_song_query(query)
        track_name = terms.get("track_name")
        artist_name = terms.get("artist_name")
        lyric_fragment = terms.get("lyric_fragment")
        logger.info(
            "[LRCLIB][LOOKUP][START] query_fields=%s require_lyrics=%s",
            ",".join(key for key, value in terms.items() if value),
            require_lyrics,
        )

        records: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        resolved_genius: dict[str, Any] | None = None

        def verified_genius_record() -> dict[str, Any] | None:
            if not require_lyrics or not lyric_fragment or not resolved_genius:
                return None

            for candidate in resolved_genius.get("candidates", [])[:3]:
                lyrics = candidate.get("_verified_lyrics")
                title = _clean_genius_metadata(candidate.get("title") or "")
                artist = _clean_genius_metadata(candidate.get("artist") or "")
                if (
                    not isinstance(lyrics, str)
                    or not lyrics.strip()
                    or not title
                    or not artist
                    or not self._has_lyric_match(lyric_fragment, lyrics)
                ):
                    continue

                source_url = str(candidate.get("url") or "").strip()
                identity_source = (
                    f"{_normalise(artist)}\\0{_normalise(title)}\\0{source_url}"
                )
                record_id = "g" + hashlib.sha256(
                    identity_source.encode("utf-8")
                ).hexdigest()[:20]
                record = {
                    "id": record_id,
                    "trackName": title,
                    "artistName": artist,
                    "albumName": "",
                    "duration": None,
                    "instrumental": False,
                    "plainLyrics": lyrics.strip(),
                    "syncedLyrics": None,
                    "provider": "GENIUS",
                    "source_url": source_url,
                    "_query_terms": terms,
                }
                cache_status = "disabled"
                if self.cache is not None:
                    try:
                        self.cache.set_lyrics_record(record_id, record)
                        cache_status = "stored"
                    except Exception:
                        cache_status = "write_failed"
                        logger.warning(
                            "Genius lyric cache write failed.", exc_info=True
                        )
                logger.info(
                    "[LYRICS][GENIUS_FALLBACK] track_id=%s title=%r artist=%r "
                    "cache=%s lyrics_chars=%s",
                    record_id, title, artist, cache_status, len(lyrics),
                )
                return record
            return None

        def genius_title_record() -> dict[str, Any] | None:
            """Use Genius only as a verified fallback for an explicit track title."""
            if not require_lyrics or not track_name or not config.GENIUS_TOKEN:
                return None
            if cancel_event is not None and cancel_event.is_set():
                return None

            genius = None
            try:
                genius_result_for_title = self.search(
                    track_name,
                    cancel_event=cancel_event,
                )
                candidates = (
                    genius_result_for_title.get("candidates", [])
                    if isinstance(genius_result_for_title, dict)
                    else []
                )
                ranked_candidates: list[tuple[float, dict[str, str]]] = []
                for candidate in candidates[:10]:
                    title = _clean_genius_metadata(candidate.get("title") or "")
                    artist = _clean_genius_metadata(candidate.get("artist") or "")
                    if not title or not artist:
                        continue
                    title_score = SequenceMatcher(
                        None, _normalise(track_name), _normalise(title)
                    ).ratio()
                    artist_score = (
                        SequenceMatcher(
                            None, _normalise(artist_name), _normalise(artist)
                        ).ratio()
                        if artist_name else 1.0
                    )
                    if title_score < 0.80 or (
                        artist_name and artist_score < 0.80
                    ):
                        continue
                    score = (
                        (title_score + artist_score) / 2
                        if artist_name else title_score
                    )
                    ranked_candidates.append((score, {
                        **candidate,
                        "title": title,
                        "artist": artist,
                    }))

                ranked_candidates.sort(key=lambda item: item[0], reverse=True)
                if not ranked_candidates:
                    return None
                if (
                    len(ranked_candidates) > 1
                    and ranked_candidates[0][0] - ranked_candidates[1][0] < 0.08
                    and (
                        _normalise(ranked_candidates[0][1]["title"])
                        != _normalise(ranked_candidates[1][1]["title"])
                        or _normalise(ranked_candidates[0][1]["artist"])
                        != _normalise(ranked_candidates[1][1]["artist"])
                    )
                ):
                    logger.info(
                        "[LYRICS][GENIUS_FALLBACK][AMBIGUOUS] "
                        "title=%r candidates=%s top_score=%.4f second_score=%.4f",
                        track_name, len(ranked_candidates),
                        ranked_candidates[0][0], ranked_candidates[1][0],
                    )
                    return None

                if cancel_event is not None and cancel_event.is_set():
                    return None
                genius = lyricsgenius.Genius(
                    config.GENIUS_TOKEN,
                    remove_section_headers=True,
                    timeout=6,
                )
                candidate = ranked_candidates[0][1]
                song = self._call_genius(
                    genius.search_song,
                    candidate["title"],
                    candidate["artist"],
                    cancel_event=cancel_event,
                    deadline=time.monotonic() + LYRICS_SEARCH_TIMEOUT_SECONDS,
                )
                lyrics = getattr(song, "lyrics", "") if song else ""
                if not isinstance(lyrics, str) or not lyrics.strip():
                    return None

                source_url = str(candidate.get("url") or "").strip()
                identity_source = (
                    f"{_normalise(candidate['artist'])}\\0"
                    f"{_normalise(candidate['title'])}\\0{source_url}"
                )
                record_id = "g" + hashlib.sha256(
                    identity_source.encode("utf-8")
                ).hexdigest()[:20]
                record = {
                    "id": record_id,
                    "trackName": candidate["title"],
                    "artistName": candidate["artist"],
                    "albumName": "",
                    "duration": None,
                    "instrumental": False,
                    "plainLyrics": lyrics.strip(),
                    "syncedLyrics": None,
                    "provider": "GENIUS",
                    "source_url": source_url,
                    "_query_terms": terms,
                }
                cache_status = "disabled"
                if self.cache is not None:
                    try:
                        self.cache.set_lyrics_record(record_id, record)
                        cache_status = "stored"
                    except Exception:
                        cache_status = "write_failed"
                        logger.warning(
                            "Genius title fallback cache write failed.",
                            exc_info=True,
                        )
                logger.info(
                    "[LYRICS][GENIUS_FALLBACK] track_id=%s title=%r artist=%r "
                    "cache=%s lyrics_chars=%s",
                    record_id, candidate["title"], candidate["artist"],
                    cache_status, len(lyrics),
                )
                return record
            except Exception:
                logger.warning(
                    "Genius title fallback failed for query=%r.",
                    query,
                    exc_info=True,
                )
                return None
            finally:
                self._close_genius_session(genius)

        def add_records(items: list[dict[str, Any]]) -> None:
            for item in items:
                key = (
                    str(item.get("id") or ""),
                    _normalise(str(item.get("artistName") or "")),
                    _normalise(str(item.get("trackName") or "")),
                )
                if key not in seen:
                    seen.add(key)
                    records.append(item)

        if track_name and artist_name:
            add_records(self._lrclib_search(
                {"track_name": track_name, "artist_name": artist_name},
                cancel_event=cancel_event,
            ))
        elif track_name:
            add_records(self._lrclib_search(
                {"track_name": track_name},
                cancel_event=cancel_event,
            ))
        elif artist_name:
            add_records(self._lrclib_search(
                {"q": artist_name},
                cancel_event=cancel_event,
            ))

        # Genius is the lyric-clue discovery provider; LRCLIB then confirms
        # the same candidate against its own transient lyric payload.
        if lyric_fragment and config.GENIUS_TOKEN:
            resolved_genius = (
                genius_result
                if genius_result is not None
                else self.search(
                    lyric_fragment,
                    cancel_event=cancel_event,
                    force_lyric_search=True,
                )
            )
            if cancel_event is not None and cancel_event.is_set():
                return None
            for candidate in (resolved_genius or {}).get("candidates", [])[:3]:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                title = _clean_genius_metadata(candidate.get("title") or "")
                artist = _clean_genius_metadata(candidate.get("artist") or "")
                if not title or not artist:
                    logger.info(
                        "[LRCLIB][LOOKUP][GENIUS_CANDIDATE_SKIPPED] "
                        "reason=empty_clean_metadata title_present=%s artist_present=%s",
                        bool(title), bool(artist),
                    )
                    continue

                candidate_queries = (
                    {"track_name": title, "artist_name": artist},
                    {"track_name": title},
                    {"q": f"{title} {artist}"},
                )
                for params in candidate_queries:
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    candidate_records = self._lrclib_search(
                        params,
                        cancel_event=cancel_event,
                    )
                    add_records(candidate_records)
                    query_words = _significant_lyric_words(lyric_fragment)
                    if any(
                        (not require_lyrics or (
                            self._plain_lyrics(item)
                            and not item.get("instrumental")
                        ))
                        and _find_contiguous_lyric_match(
                            query_words,
                            _significant_lyric_words(self._plain_lyrics(item)),
                        ) is not None
                        for item in candidate_records
                    ):
                        break

        if not records:
            fallback_query = (
                " ".join(part for part in (track_name, artist_name) if part)
                or query
            )
            add_records(self._lrclib_search(
                {"q": fallback_query},
                cancel_event=cancel_event,
            ))

        if cancel_event is not None and cancel_event.is_set():
            return None

        ranked: list[tuple[float, dict[str, Any]]] = []
        query_words = _significant_lyric_words(lyric_fragment or "")
        for record in records:
            lyrics = self._plain_lyrics(record)
            if require_lyrics and (not lyrics or record.get("instrumental")):
                continue

            lyric_match = False
            if lyric_fragment:
                lyric_match = _find_contiguous_lyric_match(
                    query_words,
                    _significant_lyric_words(lyrics),
                ) is not None
                if not lyric_match:
                    continue

            actual_title = str(
                record.get("trackName") or record.get("name") or ""
            ).strip()
            actual_artist = str(record.get("artistName") or "").strip()
            title_score = (
                SequenceMatcher(
                    None, _normalise(track_name), _normalise(actual_title)
                ).ratio()
                if track_name else 1.0
            )
            artist_score = (
                SequenceMatcher(
                    None, _normalise(artist_name), _normalise(actual_artist)
                ).ratio()
                if artist_name else 1.0
            )
            if track_name and title_score < 0.72:
                continue
            if artist_name and artist_score < 0.72:
                continue

            if track_name or artist_name:
                score_parts = []
                if track_name:
                    score_parts.append(title_score)
                if artist_name:
                    score_parts.append(artist_score)
                metadata_score = sum(score_parts) / len(score_parts)
            else:
                normalized_query = _normalise(query)
                metadata_score = max(
                    SequenceMatcher(
                        None,
                        normalized_query,
                        _normalise(f"{actual_title} {actual_artist}"),
                    ).ratio(),
                    SequenceMatcher(
                        None,
                        normalized_query,
                        _normalise(f"{actual_artist} {actual_title}"),
                    ).ratio(),
                )
                if not lyric_match and metadata_score < 0.72:
                    continue

            ranked.append((metadata_score + (1.0 if lyric_match else 0.0), record))

        if not ranked:
            genius_record = verified_genius_record() or genius_title_record()
            if genius_record is not None:
                return genius_record
            if not records:
                reason = "no_search_results"
            elif require_lyrics and all(
                not self._plain_lyrics(item) or item.get("instrumental")
                for item in records
            ):
                reason = "no_lyrics_available"
            elif lyric_fragment:
                reason = "lyric_fragment_not_matched"
            else:
                reason = "metadata_below_confidence_threshold"
            logger.info(
                "[LRCLIB][LOOKUP][NO_MATCH] reason=%s records=%s require_lyrics=%s "
                "track_query=%s artist_query=%s lyric_fragment=%s",
                reason, len(records), require_lyrics,
                bool(track_name), bool(artist_name), bool(lyric_fragment),
            )
            return None

        ranked.sort(key=lambda item: item[0], reverse=True)
        if (
            len(ranked) > 1
            and ranked[0][0] - ranked[1][0] < 0.035
            and (
                _normalise(str(ranked[0][1].get("trackName") or ""))
                != _normalise(str(ranked[1][1].get("trackName") or ""))
                or _normalise(str(ranked[0][1].get("artistName") or ""))
                != _normalise(str(ranked[1][1].get("artistName") or ""))
            )
        ):
            logger.info(
                "[LRCLIB][LOOKUP][AMBIGUOUS] candidates=%s top_score=%.4f "
                "second_score=%.4f top_track_id=%s second_track_id=%s",
                len(ranked), ranked[0][0], ranked[1][0],
                ranked[0][1].get("id") or "-",
                ranked[1][1].get("id") or "-",
            )
            return verified_genius_record() or genius_title_record()

        record = ranked[0][1]
        record_id = record.get("id")
        if record_id is None:
            logger.info(
                "[LRCLIB][LOOKUP][REJECTED] reason=selected_record_missing_id "
                "candidate_count=%s",
                len(ranked),
            )
            return None

        lyrics_record = {
            "id": record_id,
            "trackName": str(record.get("trackName") or record.get("name") or ""),
            "artistName": str(record.get("artistName") or ""),
            "albumName": str(record.get("albumName") or ""),
            "duration": record.get("duration"),
            "instrumental": bool(record.get("instrumental")),
            "plainLyrics": record.get("plainLyrics"),
            "syncedLyrics": record.get("syncedLyrics"),
            "provider": "LRCLIB",
            "source_url": f"https://lrclib.net/api/get/{record_id}",
            "_query_terms": terms,
        }
        cache_status = "disabled"
        if self.cache is not None and self._plain_lyrics(lyrics_record):
            try:
                self.cache.set_lyrics_record(record_id, lyrics_record)
                cache_status = "stored"
            except Exception:
                cache_status = "write_failed"
                logger.warning("LRCLIB lyric cache write failed.", exc_info=True)
        logger.info(
            "[LRCLIB][LOOKUP][MATCH] track_id=%s title=%r artist=%r "
            "candidate_count=%s cache=%s lyrics_chars=%s",
            record_id, lyrics_record["trackName"], lyrics_record["artistName"],
            len(ranked), cache_status, len(self._plain_lyrics(lyrics_record)),
        )
        return lyrics_record

    def get_lyrics_record(
        self,
        track_id: str | int,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any] | None:
        """Return full provider lyrics by ID, preferring the TTL-backed shared cache."""
        identity = str(track_id or "").strip()
        if not identity or cancel_event is not None and cancel_event.is_set():
            return None
        if self.cache is not None:
            try:
                cached = self.cache.get_lyrics_record(identity)
                if cached is not None:
                    return cached
            except Exception:
                logger.warning("Lyrics cache read failed.", exc_info=True)

        # Genius IDs are Neurovia-local cache keys, never LRCLIB API IDs.
        if identity.startswith("g"):
            return None

        try:
            response = requests.get(
                f"https://lrclib.net/api/get/{identity}",
                headers={
                    "User-Agent": (
                        "Neurovia/1.0 "
                        "(https://github.com/Just-Student-In-Programming/Neurovia)"
                    )
                },
                timeout=(3.0, 8.0),
            )
            response.raise_for_status()
            record = response.json()
            if not isinstance(record, dict) or not self._plain_lyrics(record):
                return None
            record = {
                "id": record.get("id", identity),
                "trackName": str(record.get("trackName") or ""),
                "artistName": str(record.get("artistName") or ""),
                "albumName": str(record.get("albumName") or ""),
                "duration": record.get("duration"),
                "instrumental": bool(record.get("instrumental")),
                "plainLyrics": record.get("plainLyrics"),
                "syncedLyrics": record.get("syncedLyrics"),
                "provider": "LRCLIB",
                "source_url": f"https://lrclib.net/api/get/{identity}",
            }
            if self.cache is not None:
                self.cache.set_lyrics_record(identity, record)
            return record
        except (requests.RequestException, ValueError, TypeError):
            logger.warning("LRCLIB lyric payload lookup failed.", exc_info=True)
            return None

    def _call_genius(
        self,
        method,
        *args,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        **kwargs,
    ):
        acquire_deadline = time.monotonic() + 2.0
        if deadline is not None:
            acquire_deadline = min(acquire_deadline, deadline)
        acquired = False
        while not acquired:
            if cancel_event is not None and cancel_event.is_set():
                return None
            remaining = acquire_deadline - time.monotonic()
            if remaining <= 0:
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                raise TimeoutError("Genius concurrency limit reached")
            acquired = self._genius_semaphore.acquire(
                timeout=min(0.25, remaining)
            )

        try:
            if cancel_event is not None and cancel_event.is_set():
                return None
            if deadline is not None and time.monotonic() >= deadline:
                return None
            return method(*args, **kwargs)
        finally:
            self._genius_semaphore.release()

    @staticmethod
    def _result_cache_key(query: str, context: str | None) -> str:
        raw = f"{_normalise(query)}\\0{_normalise(context or '')}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _get_cached_result(self, key: str) -> dict | None:
        now = time.monotonic()
        with self._result_cache_lock:
            cached = self._result_cache.get(key)
            if cached is None:
                return None
            expires_at, result, size = cached
            if expires_at <= now:
                self._result_cache.pop(key, None)
                self._result_cache_size -= size
                return None
            self._result_cache.move_to_end(key)
            return json.loads(json.dumps(result, ensure_ascii=False))

    def _store_cached_result(self, key: str, result: dict) -> None:
        payload = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        size = len(payload.encode("utf-8"))
        if size > self._result_cache_max_bytes:
            return
        safe_result = json.loads(payload)
        with self._result_cache_lock:
            previous = self._result_cache.pop(key, None)
            if previous is not None:
                self._result_cache_size -= previous[2]
            self._result_cache[key] = (
                time.monotonic() + 15 * 60,
                safe_result,
                size,
            )
            self._result_cache_size += size
            while (
                self._result_cache_size > self._result_cache_max_bytes
                or len(self._result_cache) > self._result_cache_max_entries
            ):
                _old_key, (_expiry, _value, old_size) = self._result_cache.popitem(last=False)
                self._result_cache_size -= old_size

    def _extract_lyric_queries(self, raw_query: str) -> list[str]:
        """Use the language model to isolate lyric fragments from casual speech."""
        # Keep the complete user phrase for the fallback. The older clue
        # cleaner removes conversational words, but without an AI response
        # we must not guess which words are lyrics and which are filler.
        fallback = re.sub(r"[^\w\s]", " ", raw_query or "", flags=re.UNICODE)
        fallback = " ".join(fallback.split())
        if not self.client or not fallback:
            return [fallback] if fallback else []

        normalized = _normalise(raw_query)
        is_artist_hint = bool(
            re.fullmatch(r"(?:нет )?.+ поет", normalized)
        )
        conversational_markers = (
            "найди", "скинь", "спой", "пожалуйста", "короче",
            "что то такое", "чета такое", "я помню", "песня", "трек",
        )
        needs_cleanup = (
            len(fallback.split()) > 8
            or any(marker in normalized for marker in conversational_markers)
        )
        if is_artist_hint or not needs_cleanup:
            logger.debug("Lyrics query planner skipped for an already concise clue.")
            return [fallback]

        try:
            response = chat_completion(self.client,
                model=config.GROQ_CLASSIFIER_MODEL,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Ты подготавливаешь запрос для поиска песни по словам, "
                            "которые человек приблизительно вспомнил или надиктовал. "
                            "Извлеки из сообщения только наиболее информативные фрагменты "
                            "предполагаемого текста песни. Самостоятельно отличай слова "
                            "песни от разговорной воды, вводных слов, просьб и комментариев. "
                            "Не используй фиксированный список стоп-слов: решай по контексту. "
                            "Сохраняй реальные слова пользователя и их порядок; можно "
                            "исправить очевидную опечатку или ошибку распознавания речи, "
                            "но нельзя сочинять новые слова, строки, название или исполнителя. "
                            "Верни от 1 до 3 разных поисковых фрагментов, каждый с новой строки, "
                            "без нумерации и пояснений. Первый — самый точный и полезный. "
                            "Если текст песни невозможно выделить, верни исходную фразу."
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"Сообщение пользователя:\n{raw_query}",
                    },
                ],
                temperature=0.1,
                max_completion_tokens=160,
                reasoning_effort="low",
                timeout=10.0,
            )
            raw_result = response.choices[0].message.content or ""
            queries = []
            for line in raw_result.splitlines():
                cleaned = re.sub(
                    r"[^\w\s]", " ", line.strip().lstrip("-•0123456789. )"),
                    flags=re.UNICODE,
                )
                cleaned = " ".join(cleaned.split())
                if len(cleaned.split()) >= 3 and cleaned not in queries:
                    queries.append(cleaned)
            return queries[:3] or ([fallback] if fallback else [])
        except Exception:
            logger.warning(
                "Не удалось подготовить поисковые фрагменты через ИИ; использую исходный текст.",
                exc_info=True,
            )
            return [fallback] if fallback else []

    def _clean_query(self, query: str) -> str:
        """Remove request wording but preserve every word inside the lyric clue."""
        query = clean_music_clue(query)
        query = re.sub(r"[^\w\s]", " ", query, flags=re.UNICODE)
        return " ".join(query.split()[:20])

    @staticmethod
    def _candidate(result: dict[str, Any]) -> dict[str, str] | None:
        """Преобразует результат Genius в безопасные метаданные."""
        artist_data = result.get("primary_artist") or {}
        artist = artist_data.get("name") or result.get("artist")
        title = result.get("title")
        url = result.get("url")

        if not artist or not title:
            return None

        return {
            "artist": str(artist),
            "title": str(title),
            "url": str(url or ""),
        }

    @classmethod
    def _collect_hits(cls, response: dict[str, Any] | None) -> list[dict[str, str]]:
        candidates: list[dict[str, str]] = []
        if not isinstance(response, dict):
            return candidates

        # search_lyrics/search_all могут возвращать hits внутри sections.
        for section in response.get("sections", []):
            for hit in section.get("hits", []):
                candidate = cls._candidate(hit.get("result") or {})
                if candidate:
                    candidates.append(candidate)

        # search_songs/search иногда возвращают hits прямо на верхнем уровне.
        for hit in response.get("hits", []):
            candidate = cls._candidate(hit.get("result") or {})
            if candidate:
                candidates.append(candidate)

        return candidates

    @staticmethod
    def _deduplicate(
        candidates: list[dict[str, str]],
        limit: int = 12,
    ) -> list[dict[str, str]]:
        seen = set()
        result = []

        for item in candidates:
            key = (
                _normalise(item["artist"]),
                _normalise(item["title"]),
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(item)
            if len(result) >= limit:
                break

        return result

    @staticmethod
    def _has_lyric_match(query: str, lyrics: str) -> bool:
        """Require a contiguous, ordered phrase with strong word coverage."""
        ignored = {
            "это", "там", "как", "что", "или", "для", "мне", "меня",
            "тебя", "тебе", "его", "ее", "её", "она", "они", "все",
            "всё", "мой", "моя", "мое", "моё", "твой", "твоя", "так",
            "еще", "ещё", "уже", "просто", "очень", "если", "когда",
            "песня", "песню", "трек", "скинь", "найди", "привет",
        }
        query_words = [
            word for word in _normalise(query).split()
            if len(word) > 2 and word not in ignored
        ]
        lyric_words = [
            word for word in _normalise(lyrics).split()
            if len(word) > 2 and word not in ignored
        ]

        # A two-word clue is accepted only as an exact adjacent phrase.
        if len(query_words) == 2:
            return any(
                lyric_words[index:index + 2] == query_words
                for index in range(len(lyric_words) - 1)
            )
        if len(query_words) < 3 or len(lyric_words) < 3:
            return False

        # Longer clues may contain one extra spoken/artist word outside the lyric.

        required = len(query_words) if len(query_words) <= 3 else len(query_words) - 1
        query_variants = [query_words]
        if len(query_words) > 3:
            query_variants.extend(
                query_words[:index] + query_words[index + 1:]
                for index in range(len(query_words))
            )

        for variant in query_variants:
            if len(variant) < required:
                continue
            for window_size in range(len(variant), len(variant) * 3):
                if window_size > len(lyric_words):
                    break
                for offset in range(len(lyric_words) - window_size + 1):
                    window = lyric_words[offset:offset + window_size]
                    cursor = 0
                    matched = True
                    for query_word in variant:
                        best_index = None
                        best_ratio = 0.0
                        for index in range(cursor, min(len(window), cursor + 3)):
                            ratio = SequenceMatcher(
                                None, query_word, window[index]
                            ).ratio()
                            if ratio > best_ratio:
                                best_ratio = ratio
                                best_index = index
                        if best_index is None or best_ratio < 0.78:
                            matched = False
                            break
                        cursor = best_index + 1
                    if matched:
                        return True
        return False

    def _ai_verify_lyrics(self, clues: list[str], lyrics: str) -> bool:
        """Ask Groq whether the remembered wording occurs in the fetched lyrics."""
        if not self.client:
            return any(self._has_lyric_match(clue, lyrics) for clue in clues)

        if not lyrics:
            return False

        response = chat_completion(self.client,
            model=config.GROQ_CLASSIFIER_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Ты проверяешь, действительно ли фраза пользователя встречается "
                        "в тексте песни. Сравнивай слова и порядок слов. Допускай небольшие "
                        "ошибки распознавания речи, опечатки и фонетически близкие варианты. "
                        "Не считай совпадением просто похожую тему, настроение или смысл. "
                        "Если в тексте нет достаточно близкой строки, отвечай НЕТ. "
                        "Верни строго одно слово: ДА или НЕТ."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        "Возможные фрагменты, которые вспомнил пользователь:\n"
                        + "\n".join(f"- {clue}" for clue in clues[:3])
                        + "\n\nПолный текст найденной песни:\n"
                        + lyrics[:14000]
                    ),
                },
            ],
            temperature=0,
            max_completion_tokens=8,
            reasoning_effort="low",
        )
        answer = (response.choices[0].message.content or "").strip().upper()
        return answer.startswith("ДА") or answer.startswith("YES")

    @staticmethod
    def _candidate_lyric_excerpt(clues: list[str], lyrics: str, limit: int = 1100) -> str:
        """Return a compact lyric excerpt around the strongest clue-word overlap."""
        words = _normalise(lyrics).split()
        clue_words = {
            word
            for clue in clues
            for word in _normalise(clue).split()
            if len(word) > 2
        }
        positions = [
            index
            for index, word in enumerate(words)
            if word in clue_words
        ]
        if positions:
            center = positions[0]
            start = max(0, center - 45)
            excerpt_words = words[start:start + 180]
            excerpt = " ".join(excerpt_words)
        else:
            excerpt = " ".join(words[:180])
        return excerpt[:limit]

    def _batch_ai_verify_lyrics(
        self,
        clues: list[str],
        candidates: list[tuple[int, dict[str, str], str]],
    ) -> set[int]:
        """Verify uncertain Genius candidates in one compact model request."""
        if not self.client or not candidates:
            return set()

        candidate_blocks = []
        for number, candidate, excerpt in candidates:
            candidate_blocks.append(
                f"{number}. {candidate['artist']} — {candidate['title']}\n"
                f"Фрагмент текста: {excerpt}"
            )

        try:
            response = chat_completion(self.client,
                model=config.GROQ_CLASSIFIER_MODEL,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Ты проверяешь, в какой из предложенных песен действительно "
                            "есть строка, которую приблизительно вспомнил пользователь. "
                            "Сравнивай слова и их порядок, допускай небольшие ошибки "
                            "распознавания речи и фонетически близкие формы. Не считай "
                            "совпадением только общую тему или похожий смысл. "
                            "Верни ТОЛЬКО номера подходящих песен через запятую. "
                            "Если ни одна не подходит, верни NONE."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            "Фрагменты, которые вспомнил пользователь:\n"
                            + "\n".join(f"- {clue}" for clue in clues[:3])
                            + "\n\nКандидаты:\n"
                            + "\n\n".join(candidate_blocks)
                        ),
                    },
                ],
                temperature=0,
                max_completion_tokens=48,
                reasoning_effort="low",
            )
            answer = (response.choices[0].message.content or "").strip()
            if answer.upper() == "NONE":
                return set()
            allowed = {number for number, _, _ in candidates}
            selected = {
                int(value)
                for value in re.findall(r"\b\d+\b", answer)
                if int(value) in allowed
            }
            return selected
        except Exception:
            logger.warning(
                "Пакетная проверка текстов через ИИ не удалась; сохраняю только локальные совпадения.",
                exc_info=True,
            )
            return set()

    def _verify_lyric_candidates(
        self,
        genius: lyricsgenius.Genius,
        candidates: list[dict[str, str]],
        clues: list[str],
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> list[dict[str, str]]:
        """Accept only candidates with a phrase-level match in their lyrics."""
        verified_scores: dict[int, int] = {}
        verified_lyrics: dict[int, str] = {}
        verified_clues: dict[int, list[str]] = {}

        for position, candidate in enumerate(
            candidates[:LYRIC_CANDIDATE_VERIFY_LIMIT],
            start=1,
        ):
            if (
                (cancel_event is not None and cancel_event.is_set())
                or (deadline is not None and time.monotonic() >= deadline)
            ):
                break
            try:
                song = self._call_genius(
                    genius.search_song,
                    candidate["title"],
                    candidate["artist"],
                    cancel_event=cancel_event,
                    deadline=deadline,
                )
                lyrics = getattr(song, "lyrics", "") if song else ""
                if not lyrics:
                    logger.debug(
                        "Genius candidate rejected: lyrics unavailable (%s — %s).",
                        candidate["artist"],
                        candidate["title"],
                    )
                    continue

                matched_clue_list = [
                    clue for clue in clues
                    if self._has_lyric_match(clue, lyrics)
                ]
                matched_clues = len(matched_clue_list)
                if matched_clues:
                    verified_scores[position] = matched_clues
                    verified_lyrics[position] = lyrics
                    verified_clues[position] = matched_clue_list
                    if matched_clues >= len(clues):
                        logger.debug(
                            "Genius verification stopped early after a candidate matched all clues."
                        )
                        break
                else:
                    logger.debug(
                        "Genius candidate rejected: no phrase-level lyric match (%s — %s).",
                        candidate["artist"],
                        candidate["title"],
                    )
            except TimeoutError:
                logger.debug(
                    "Genius candidate verification deferred by the provider concurrency limit."
                )
            except Exception:
                logger.warning(
                    "Could not fetch lyrics for Genius candidate (%s — %s).",
                    candidate["artist"],
                    candidate["title"],
                    exc_info=True,
                )

        ranked_positions = sorted(
            verified_scores,
            key=lambda position: (-verified_scores[position], position),
        )
        verified_candidates = []
        for position in ranked_positions:
            if not 1 <= position <= min(len(candidates), LYRIC_CANDIDATE_VERIFY_LIMIT):
                continue
            candidate = dict(candidates[position - 1])
            candidate["_verified_lyrics"] = verified_lyrics[position]
            candidate["_verified_clues"] = verified_clues[position]
            verified_candidates.append(candidate)
        return verified_candidates

    def _search_lyric_fragment(
        self,
        genius: lyricsgenius.Genius,
        query: str,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> list[dict[str, str]]:
        """Ищет именно по фрагменту текста, а не трактует его как название."""
        if len(query.split()) < 2:
            return []
        if deadline is not None and time.monotonic() >= deadline:
            return []

        try:
            response = self._call_genius(
                genius.search_lyrics,
                query,
                per_page=10,
                cancel_event=cancel_event,
                deadline=deadline,
            )
            return self._collect_hits(response) if response else []
        except Exception:
            logger.debug(
                "Genius lyric search не сработал. query_len=%s",
                len(query),
                exc_info=True,
            )
            return []

    def _search_artist_tracks(
        self,
        genius: lyricsgenius.Genius,
        query: str,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> tuple[str | None, list[dict[str, str]]]:
        """Если пользователь назвал исполнителя, получает его популярные треки."""
        try:
            response = self._call_genius(
                genius.search_all,
                query,
                per_page=5,
                cancel_event=cancel_event,
                deadline=deadline,
            )
            if response is None:
                return None, []
        except Exception:
            logger.debug(
                "Genius artist lookup не сработал. query_len=%s",
                len(query),
                exc_info=True,
            )
            return None, []

        exact_artist = None
        query_norm = _normalise(query)

        for section in response.get("sections", []):
            if section.get("type") != "artist":
                continue

            for hit in section.get("hits", []):
                artist_data = hit.get("result") or {}
                name = artist_data.get("name")
                artist_id = artist_data.get("id")

                if not name or not artist_id:
                    continue

                name_norm = _normalise(name)
                similarity = SequenceMatcher(
                    None,
                    query_norm,
                    name_norm,
                ).ratio()

                if name_norm == query_norm or similarity >= 0.88:
                    exact_artist = (str(name), artist_id)
                    break

            if exact_artist:
                break

        if not exact_artist:
            return None, []

        artist_name, artist_id = exact_artist

        try:
            tracks_response = self._call_genius(
                genius.artist_songs,
                artist_id=artist_id,
                sort="popularity",
                per_page=10,
                page=1,
                cancel_event=cancel_event,
                deadline=deadline,
            )
            if tracks_response is None:
                return artist_name, []
            tracks = [
                candidate
                for raw in tracks_response.get("songs", [])
                if (candidate := self._candidate(raw))
            ]
            return artist_name, tracks
        except Exception:
            logger.debug(
                "Не удалось получить каталог исполнителя %s.",
                artist_name,
                exc_info=True,
            )
            return artist_name, []

    def search(
        self,
        query: str,
        context: str | None = None,
        cancel_event: threading.Event | None = None,
        force_lyric_search: bool = False,
    ) -> dict | None:
        """Ищет кандидатов по текущей подсказке и предыдущим репликам.

        Возвращает метаданные и список кандидатов. Не считает первый
        результат Genius автоматически правильным.
        """
        # lyricsgenius uses synchronous HTTP calls. Cancellation is therefore
        # cooperative: stop before starting and between provider operations;
        # an in-flight request is bounded by the configured Genius timeout.
        if cancel_event is not None and cancel_event.is_set():
            return None

        cache_key = self._result_cache_key(query, context)
        if force_lyric_search:
            cache_key += "\\0lyric-fragment"
        cached_result = self._get_cached_result(cache_key)
        if cached_result is not None:
            logger.info("[MUSIC][LYRICS][CACHE_HIT] candidates=%s", len(cached_result.get("candidates", [])))
            return cached_result

        if not config.GENIUS_TOKEN:
            logger.warning(
                "Genius API не настроен: отсутствует GENIUS_TOKEN."
            )
            return None

        clean_query = self._clean_query(query)
        if not clean_query:
            return None

        # Bound the complete Genius lookup, including clue planning and
        # candidate verification. In-flight HTTP requests retain their own
        # six-second timeout; no new request starts after this deadline.
        deadline = time.monotonic() + LYRICS_SEARCH_TIMEOUT_SECONDS
        planned_queries = self._extract_lyric_queries(query)
        if (
            (cancel_event is not None and cancel_event.is_set())
            or time.monotonic() >= deadline
        ):
            return None
        if not planned_queries:
            planned_queries = [clean_query]

        # "Нет, Кишлак поёт" is an artist hint, not a lyric fragment.
        # Strip the conversational rejection and search that artist's catalog.
        raw_artist_query = re.sub(
            r"[^\w\s]",
            " ",
            query or "",
            flags=re.UNICODE,
        )
        raw_artist_query = " ".join(raw_artist_query.split())
        artist_hint_match = re.fullmatch(
            r"(?:нет\s+)?(.+?)\s+по[её]т",
            raw_artist_query,
            flags=re.IGNORECASE,
        )
        artist_hint = (
            artist_hint_match.group(1).strip()
            if artist_hint_match
            else None
        )
        # Short follow-ups may name an artist while previous lyric clues remain
        # in context. Search the artist catalog exactly, but keep lyric matching
        # active so a three-word lyric fragment is not mistaken for a title.
        context_artist_hint = (
            clean_query
            if not artist_hint and context and 2 <= len(clean_query.split()) <= 3
            else None
        )
        lookup_query = artist_hint or context_artist_hint or clean_query

        genius = None
        try:
            genius = lyricsgenius.Genius(
                config.GENIUS_TOKEN,
                remove_section_headers=True,
                timeout=6,
            )

            title_candidates: list[dict[str, str]] = []
            matched_artist = None
            lyric_queries = [] if artist_hint else planned_queries

            # Предыдущие пользовательские реплики сохраняют дополнительные
            # строчки, которые помогают отличить похожие песни.
            if context:
                for line in context.splitlines():
                    role, separator, content = line.partition(":")
                    if separator and role.strip().lower() == "user":
                        # Keep previous lyric wording intact. The command
                        # cleaner removes common words that can be meaningful
                        # in a remembered line (for example, "буду твоим").
                        clue = re.sub(
                            r"[^\w\s]",
                            " ",
                            content,
                            flags=re.UNICODE,
                        )
                        clue = " ".join(clue.split()[:20])
                        if clue and clue not in lyric_queries:
                            lyric_queries.append(clue)

            # Голосуем совпадениями по нескольким независимым подсказкам:
            # трек, найденный по двум строкам, получает приоритет над
            # случайным совпадением только по одной.
            lyric_scores: dict[tuple[str, str], dict[str, Any]] = {}
            first_seen = 0

            # Keep two independent clues at most. For a long phrase,
            # make one additional tail query instead of three overlapping
            # requests; this bounds Genius latency without discarding the
            # original wording.
            for clue in lyric_queries[-LYRIC_SEARCH_CLUE_LIMIT:]:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                if time.monotonic() >= deadline:
                    break
                variants = [clue]
                words = clue.split()
                if len(words) > 7:
                    variants.append(" ".join(words[-7:]))

                clue_seen: set[tuple[str, str]] = set()
                for variant in dict.fromkeys(variants):
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    if time.monotonic() >= deadline:
                        break
                    hits = self._search_lyric_fragment(
                        genius,
                        variant,
                        cancel_event=cancel_event,
                        deadline=deadline,
                    )
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    for rank, candidate in enumerate(hits):
                        key = (
                            _normalise(candidate["artist"]),
                            _normalise(candidate["title"]),
                        )
                        if key in clue_seen:
                            continue
                        clue_seen.add(key)

                        if key not in lyric_scores:
                            lyric_scores[key] = {
                                "candidate": candidate,
                                "matches": 0,
                                "rank_total": 0,
                                "first_seen": first_seen,
                            }
                            first_seen += 1

                        score = lyric_scores[key]
                        score["matches"] += 1
                        score["rank_total"] += rank

            lyric_candidates = [
                item["candidate"]
                for item in sorted(
                    lyric_scores.values(),
                    key=lambda item: (
                        -item["matches"],
                        item["rank_total"],
                        item["first_seen"],
                    ),
                )
            ]

            # Поиск по названию и каталогу исполнителя допустим только
            # для коротких запросов без контекста. Длинная фраза — это
            # почти наверняка фрагмент текста, и search_songs может вернуть
            # случайные совпадения по отдельным словам.
            is_short_lookup = (
                bool(artist_hint)
                or (
                    not force_lyric_search
                    and len(clean_query.split()) <= 2
                    and not context
                )
            )
            should_search_artist_catalog = bool(
                artist_hint
                or context_artist_hint
                or (
                    not force_lyric_search
                    and len(clean_query.split()) <= 2
                    and not context
                )
            )

            if is_short_lookup:
                try:
                    song_response = self._call_genius(
                        genius.search_songs,
                        clean_query,
                        per_page=5,
                        cancel_event=cancel_event,
                        deadline=deadline,
                    )
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    if song_response:
                        title_candidates.extend(self._collect_hits(song_response))
                except Exception:
                    logger.debug(
                        "Genius title search не сработал: %s",
                        clean_query,
                        exc_info=True,
                    )

            if should_search_artist_catalog:
                matched_artist, artist_tracks = self._search_artist_tracks(
                    genius,
                    lookup_query,
                    cancel_event=cancel_event,
                    deadline=deadline,
                )
            # Если подсказка по строке нашла треки именно этого исполнителя,
            # ставим такие совпадения выше каталога популярных песен.
            same_artist_lyrics = [
                item for item in lyric_candidates
                if matched_artist
                and _normalise(item["artist"]) == _normalise(matched_artist)
            ]
            other_lyrics = [
                item for item in lyric_candidates
                if item not in same_artist_lyrics
            ]

            if matched_artist:
                candidates = (
                    same_artist_lyrics
                    + artist_tracks
                    + other_lyrics
                    + title_candidates
                )
            elif is_short_lookup:
                candidates = lyric_candidates + title_candidates
            else:
                # Для текстовой подсказки показываем только результаты
                # поиска по тексту. Не подмешиваем выдачу по названию.
                candidates = lyric_candidates

            candidates = self._deduplicate(candidates)

            # Search hits are not proof that a lyric fragment matches.
            # Fetch candidate lyrics and verify distinctive words before showing.
            if cancel_event is not None and cancel_event.is_set():
                return None

            if not is_short_lookup and candidates:
                candidates = self._verify_lyric_candidates(
                    genius,
                    candidates[:LYRIC_CANDIDATE_VERIFY_LIMIT],
                    lyric_queries[-LYRIC_SEARCH_CLUE_LIMIT:],
                    cancel_event=cancel_event,
                    deadline=deadline,
                )
                if cancel_event is not None and cancel_event.is_set():
                    return None
                same_artist_lyrics = [
                    item for item in candidates
                    if matched_artist
                    and _normalise(item["artist"]) == _normalise(matched_artist)
                ]

            if not candidates and not matched_artist:
                logger.info(
                    "Genius не нашёл кандидатов по запросу."
                )
                return None

            # Для запроса, состоящего только из имени исполнителя,
            # не объявляем случайный трек правильным.
            if matched_artist and not same_artist_lyrics:
                # Не назначаем случайный популярный трек ответом,
                # если пользователь назвал только исполнителя.
                primary = {
                    "artist": matched_artist,
                    "title": "",
                    "url": "",
                }
                is_artist_query = True
            elif matched_artist:
                primary = same_artist_lyrics[0]
                is_artist_query = False
            else:
                primary = candidates[0]
                is_artist_query = False

            logger.info(
                "Genius вернул %s кандидатов для запроса: %s",
                len(candidates),
                clean_query,
            )

            result = {
                "artist": primary["artist"],
                "title": primary["title"],
                "url": primary["url"],
                "is_artist_query": is_artist_query,
                "candidates": candidates[:10],
            }
            self._store_cached_result(cache_key, result)
            return result

        except Exception:
            logger.exception(
                "Не удалось выполнить поиск через Genius: %s",
                query,
            )
            return None
        finally:
            self._close_genius_session(genius)
