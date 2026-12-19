"""Идентифицирует песни через Genius и LRCLIB.

Тексты LRCLIB кэшируются по ID трека в общем кэше музыкального поиска.
"""

import copy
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
from services.provider_outcome import ProviderOutcome, ProviderStatus
from services.text_normalization import normalize_text, transliterate_words
from services.groq_usage import chat_completion


logger = logging.getLogger(__name__)

LYRIC_CANDIDATE_VERIFY_LIMIT = 8
LYRIC_SEARCH_CLUE_LIMIT = 2
LYRICS_SEARCH_TIMEOUT_SECONDS = 30.0

# Process-wide concurrency gates: separate LyricsService instances must share
# the same provider limits. Instance aliases below preserve test integrations.
_GENIUS_SEMAPHORE = threading.BoundedSemaphore(3)
_LRCLIB_SEMAPHORE = threading.BoundedSemaphore(1)
_LRCLIB_RATE_LOCK = threading.Lock()
_LRCLIB_NEXT_REQUEST_AT = 0.0
_LRCLIB_RETRY_AT = 0.0
LYRIC_AI_VERIFY_TIMEOUT_SECONDS = 10.0


_LYRIC_IGNORED_WORDS = {
    "это", "там", "как", "что", "или", "для", "мне", "меня",
    "тебя", "тебе", "его", "ее", "её", "она", "они", "все",
    "всё", "мой", "моя", "мое", "моё", "твой", "твоя", "так",
    "еще", "ещё", "уже", "просто", "очень", "если", "когда",
    "песня", "песню", "трек", "скинь", "найди", "привет",
    "чтобы", "чтоб", "видеть", "который", "которая", "которые",
}


def _significant_lyric_words(value: str) -> list[str]:
    """Возвращает нормализованные значимые слова и числа для сопоставления фрагмента текста."""
    return [
        word for word in _normalise(value).split()
        if (len(word) > 2 or word.isdigit()) and word not in _LYRIC_IGNORED_WORDS
    ]


def _lyric_match_score(query: str, lyrics: str) -> float:
    """Оценивает реальную близость значимых слов, а не только факт fuzzy-совпадения."""
    query_words = transliterate_words(
        " ".join(_significant_lyric_words(query))
    ).split()
    lyric_words = transliterate_words(
        " ".join(_significant_lyric_words(lyrics))
    ).split()
    if not query_words or not lyric_words:
        return 0.0

    available = set(range(len(lyric_words)))
    similarity_total = 0.0
    for expected in sorted(query_words, key=len, reverse=True):
        best_index = None
        best_score = 0.0
        for index in available:
            actual = lyric_words[index]
            lexical_ratio = SequenceMatcher(None, expected, actual).ratio()
            threshold = (
                0.72 if min(len(expected), len(actual)) >= 5 else 0.80
            )
            similarity = lexical_ratio
            if lexical_ratio < threshold:
                expected_consonants = re.sub(r"[aeiouy]", "", expected)
                actual_consonants = re.sub(r"[aeiouy]", "", actual)
                if len(expected_consonants) >= 3 and len(actual_consonants) >= 3:
                    consonant_ratio = SequenceMatcher(
                        None, expected_consonants, actual_consonants
                    ).ratio()
                    if consonant_ratio >= 0.62:
                        # Consonants help recover ASR/transliteration errors, but
                        # are weaker evidence than a close full-word match.
                        similarity = consonant_ratio * 0.95
            if similarity >= 0.60 and similarity > best_score:
                best_score = similarity
                best_index = index
        if best_index is not None:
            similarity_total += best_score
            available.remove(best_index)
    return similarity_total / len(query_words)


def _find_contiguous_lyric_match(
    query_words: list[str],
    lyric_words: list[str],
) -> tuple[int, int] | None:
    """Находит фразу в исходном порядке, допуская только небольшие вставки между словами."""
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
                # Допускаем одно вставленное слово или ошибку распознавания между услышанными
                # словами, сохраняя порядок и непрерывность фразы.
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
    """Нормализует строку через общий music metadata normalizer."""
    return normalize_text(value)


def _lyrics_payload_quality(record: dict[str, Any]) -> tuple[int, int, int]:
    """Ranks duplicate records by the amount of usable lyric text they contain."""
    plain = record.get("plainLyrics")
    verified = record.get("_verified_lyrics")
    lyrics = plain if isinstance(plain, str) and plain.strip() else verified
    lyrics = lyrics if isinstance(lyrics, str) and lyrics.strip() else record.get("lyrics")
    lyrics = lyrics.strip() if isinstance(lyrics, str) else ""
    synced = record.get("syncedLyrics")
    synced_length = len(synced.strip()) if isinstance(synced, str) else 0
    return (bool(lyrics), len(lyrics), synced_length)


def _clean_genius_metadata(value: str) -> str:
    """Удаляет служебные пометки Genius перед поиском метаданных в LRCLIB."""
    cleaned = str(value or "").strip()
    # Фрагменты в квадратных скобках обычно являются аннотациями, производственными
    # пометками, тегами релиза или версиями, а не частью канонического названия.
    cleaned = re.sub(r"\s*\[[^\]]*\]", " ", cleaned)
    # Сохраняем значимые части названия в скобках, но удаляем типовые авторские
    # пометки и обозначения релиза/версии, добавленные Genius.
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
        # SQLiteMusicCache stores complete lyric records by track ID across restarts.
        self.cache = cache
        # This bounded in-memory cache stores Genius search candidates by query/context
        # for 15 minutes; it is separate from the persistent full-lyrics cache above.
        self._result_cache: OrderedDict[str, tuple[float, dict, int]] = OrderedDict()
        self._result_cache_size = 0
        self._result_cache_max_bytes = 2 * 1024 * 1024
        self._result_cache_max_entries = 128
        self._result_cache_lock = threading.Lock()
        # Keep instance aliases for existing patch.object/monkeypatch integrations.
        self._genius_semaphore = _GENIUS_SEMAPHORE
        self._provider_outcome_local = threading.local()
        self._lrclib_semaphore = _LRCLIB_SEMAPHORE
        self._lrclib_rate_lock = _LRCLIB_RATE_LOCK


    @property
    def _lrclib_next_request_at(self) -> float:
        return _LRCLIB_NEXT_REQUEST_AT

    @_lrclib_next_request_at.setter
    def _lrclib_next_request_at(self, value: float) -> None:
        global _LRCLIB_NEXT_REQUEST_AT
        _LRCLIB_NEXT_REQUEST_AT = value

    @property
    def _lrclib_retry_at(self) -> float:
        return _LRCLIB_RETRY_AT

    @_lrclib_retry_at.setter
    def _lrclib_retry_at(self, value: float) -> None:
        global _LRCLIB_RETRY_AT
        _LRCLIB_RETRY_AT = value

    @staticmethod
    def _close_genius_session(genius) -> None:
        """Закрывает HTTP-сессию краткоживущего клиента Genius."""
        session = getattr(genius, "_session", None)
        close = getattr(session, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                logger.warning("Could not close Genius HTTP session.", exc_info=True)

    @staticmethod
    def _plain_lyrics(record: dict[str, Any]) -> str:
        """Извлекает текст песни из записи LRCLIB."""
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

    def _parse_song_query(
        self,
        query: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, str | None]:
        """Разделяет название, исполнителя и фрагмент текста, указанные пользователем."""
        fallback = {
            "track_name": None,
            "artist_name": None,
            "lyric_fragment": None,
        }
        raw = " ".join((query or "").split())

        def explicit_artist_track() -> dict[str, str | None] | None:
            match = re.fullmatch(r"(.+?)\s+[-—–]\s+(.+)", raw)
            if match is None:
                return None
            artist_name, track_name = (
                part.strip() for part in match.groups()
            )
            if not artist_name or not track_name:
                return None
            return {
                "track_name": track_name,
                "artist_name": artist_name,
                "lyric_fragment": None,
            }

        def fallback_terms() -> dict[str, str | None]:
            explicit = explicit_artist_track()
            if explicit is not None:
                return explicit

            terms = dict(fallback)
            raw_words = raw.split()
            if len(raw_words) >= 5:
                terms["lyric_fragment"] = raw
            elif raw:
                # Короткие запросы чаще являются названием/исполнителем;
                # LRCLIB и Genius могут искать исходную строку целиком.
                terms["track_name"] = raw
            return terms

        if not raw:
            return fallback
        if cancel_event is not None and cancel_event.is_set():
            return fallback_terms()

        # Пробелы вокруг дефиса или тире однозначно задают
        # разделитель «исполнитель — название»; не расходуем запрос Groq на дополнительное определение.
        explicit = explicit_artist_track()
        if explicit is not None:
            return explicit

        if not self.client:
            return fallback_terms()

        raw_words = raw.split()
        conversational_markers = re.compile(
            r"(?i)\b(?:по[её]т|по[её]тся|строчк\w*|текст\w*|"
            r"(?:найти|найди|ищу|ищем|подскажи|скинь|вспомни)\s+"
            r"(?:мне\s+)?песн\w*|песн\w*\s+(?:где|со\s+словами))\b"
        )
        # Короткие artist/title запросы сразу идут в LRCLIB/Genius.
        if len(raw_words) < 5 and not conversational_markers.search(raw):
            return fallback_terms()

        if cancel_event is not None and cancel_event.is_set():
            return fallback_terms()

        try:
            response = chat_completion(
                self.client,
                usage_type="music_classifier",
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

            # Корректный JSON с тремя пустыми полями не даёт полезной
            # классификации. Сохраняем эвристический резервный вариант, используемый при
            # недоступности Groq: длинный ввод считаем фрагментом песни, короткий —
            # скорее запросом по названию или исполнителю. Так find_lyrics_record
            # использует тот же сценарий поиска кандидатов Genius, что и музыкальный поиск.
            return fallback_terms()
        except Exception:
            logger.debug(
                "Не удалось разобрать поля музыкального запроса; использую исходную фразу.",
                exc_info=True,
            )
            return fallback_terms()

    def _lrclib_request(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        cancel_event: threading.Event | None = None,
    ):
        """Выполняет LRCLIB HTTP-запрос через общий лимитер и Retry-After cooldown.

        Вызывается фоновыми worker-потоками музыкальной очереди, не polling-потоком
        TeleBot. Ответы 429/503 не запускают sleep/retry: сохраняется cooldown и
        текущий вызов сразу возвращает None. Пауза 0.7 с ограничивает RPS и
        прерывается через cancel_event, если задача отменена.
        """
        global _LRCLIB_NEXT_REQUEST_AT, _LRCLIB_RETRY_AT
        if cancel_event is not None and cancel_event.is_set():
            return None

        acquire_deadline = time.monotonic() + 3.0
        acquired = False
        while not acquired:
            if cancel_event is not None and cancel_event.is_set():
                return None
            remaining = acquire_deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("LRCLIB concurrency limit reached.")
                return None
            acquired = self._lrclib_semaphore.acquire(
                timeout=min(0.2, remaining)
            )

        try:
            with self._lrclib_rate_lock:
                now = time.monotonic()
                if now < _LRCLIB_RETRY_AT:
                    logger.info("LRCLIB request deferred until Retry-After expires.")
                    return None

                scheduled_at = max(now, _LRCLIB_NEXT_REQUEST_AT)
                _LRCLIB_NEXT_REQUEST_AT = scheduled_at + 0.7
                wait_seconds = scheduled_at - now

            if wait_seconds:
                if cancel_event is not None:
                    if cancel_event.wait(wait_seconds):
                        return None
                else:
                    time.sleep(wait_seconds)

            if cancel_event is not None and cancel_event.is_set():
                return None
            with self._lrclib_rate_lock:
                if time.monotonic() < _LRCLIB_RETRY_AT:
                    logger.info("LRCLIB request cancelled by active Retry-After cooldown.")
                    return None

            response = requests.get(
                url,
                params=params,
                headers={
                    "User-Agent": (
                        "Neurovia/1.0 "
                        "(https://github.com/whtfly/Neurovia)"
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
                    _LRCLIB_RETRY_AT = max(
                        _LRCLIB_RETRY_AT,
                        time.monotonic() + retry_delay,
                    )
                logger.warning(
                    "LRCLIB temporarily throttled the request. "
                    "status=%s retry_after=%s",
                    response.status_code,
                    retry_after,
                )
                return None

            response.raise_for_status()
            if cancel_event is not None and cancel_event.is_set():
                return None
            return response
        except requests.RequestException:
            logger.warning("LRCLIB request failed.", exc_info=True)
            return None
        finally:
            self._lrclib_semaphore.release()

    def _lrclib_search(
        self,
        params: dict[str, str],
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        """Ищет в LRCLIB с общим ограничением параллелизма и частоты запросов."""
        response = self._lrclib_request(
            "https://lrclib.net/api/search",
            params=params,
            cancel_event=cancel_event,
        )
        if response is None:
            return []

        try:
            payload = response.json()
            if not isinstance(payload, list):
                logger.warning("LRCLIB returned an unexpected search payload.")
                return []
            return [
                item for item in payload[:20]
                if isinstance(item, dict)
            ]
        except (TypeError, ValueError):
            logger.warning("LRCLIB returned invalid JSON.", exc_info=True)
            return []

    def find_lyrics_record(
        self,
        query: str,
        *,
        cancel_event: threading.Event | None = None,
        require_lyrics: bool = False,
        genius_result: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Находит песню, кэширует ответ источника и возвращает метаданные с текстом."""
        if cancel_event is not None and cancel_event.is_set():
            return None

        terms = (
            self._parse_song_query(query, cancel_event=cancel_event)
            if cancel_event is not None
            else self._parse_song_query(query)
        )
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
        genius_candidates_count = 0
        genius_candidates_rejected = 0
        genius_candidates_without_lyrics = 0

        def verified_genius_record() -> dict[str, Any] | None:
            if not require_lyrics or not lyric_fragment or not resolved_genius:
                return None

            nonlocal genius_candidates_without_lyrics

            for candidate in resolved_genius.get("candidates", [])[:3]:
                lyrics = candidate.get("_verified_lyrics")
                if not isinstance(lyrics, str) or not lyrics.strip():
                    genius_candidates_without_lyrics += 1
                    continue
                title = _clean_genius_metadata(candidate.get("title") or "")
                artist = _clean_genius_metadata(candidate.get("artist") or "")
                match_score = float(
                    candidate.get("_match_score")
                    or _lyric_match_score(lyric_fragment, lyrics)
                )
                if not title or not artist or match_score < 0.80:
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
                    "_match_score": match_score,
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

        def genius_short_fragment_record() -> dict[str, Any] | None:
            """Resolve 3+ word title-only input through Genius lyric search."""
            if (
                not require_lyrics
                or not track_name
                or artist_name
                or lyric_fragment
                or not 3 <= len(track_name.split()) <= 4
                or not config.GENIUS_TOKEN
                or (cancel_event is not None and cancel_event.is_set())
            ):
                return None
            result = self.search(
                track_name,
                cancel_event=cancel_event,
                force_lyric_search=True,
            )
            candidates = result.get("candidates", []) if isinstance(result, dict) else []
            for candidate in candidates[:3]:
                lyrics = candidate.get("_verified_lyrics")
                if not isinstance(lyrics, str) or not lyrics.strip():
                    continue
                score = _lyric_match_score(track_name, lyrics)
                if score < 0.80:
                    continue
                title = _clean_genius_metadata(candidate.get("title") or "")
                artist = _clean_genius_metadata(candidate.get("artist") or "")
                if not title or not artist:
                    continue
                source_url = str(candidate.get("url") or "").strip()
                identity_source = f"{_normalise(artist)}\\0{_normalise(title)}\\0{source_url}"
                record_id = "g" + hashlib.sha256(identity_source.encode("utf-8")).hexdigest()[:20]
                record = {
                    "id": record_id, "trackName": title, "artistName": artist,
                    "albumName": "", "duration": None, "instrumental": False,
                    "plainLyrics": lyrics.strip(), "syncedLyrics": None,
                    "provider": "GENIUS", "source_url": source_url,
                    "_query_terms": {**terms, "lyric_fragment": track_name},
                    "_match_score": score,
                }
                if self.cache is not None:
                    try:
                        self.cache.set_lyrics_record(record_id, record)
                    except Exception:
                        logger.warning("Genius short-fragment cache write failed.", exc_info=True)
                return record
            return None

        def genius_title_record() -> dict[str, Any] | None:
            """Использует Genius как проверенный резервный источник для явно заданного названия."""
            if not require_lyrics or not track_name or not config.GENIUS_TOKEN:
                return None
            if cancel_event is not None and cancel_event.is_set():
                return None

            nonlocal genius_candidates_count
            nonlocal genius_candidates_rejected
            nonlocal genius_candidates_without_lyrics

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
                genius_candidates_count += len(candidates)
                ranked_candidates: list[tuple[float, dict[str, str]]] = []
                query_tokens = set(_significant_lyric_words(track_name))
                for candidate in candidates[:10]:
                    title = _clean_genius_metadata(candidate.get("title") or "")
                    artist = _clean_genius_metadata(candidate.get("artist") or "")
                    if not title or not artist:
                        genius_candidates_rejected += 1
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

                    if artist_name:
                        if title_score < 0.80 or artist_score < 0.80:
                            genius_candidates_rejected += 1
                            continue
                        score = (title_score + artist_score) / 2
                    elif len(query_tokens) >= 2:
                        title_tokens = set(_significant_lyric_words(title))
                        artist_tokens = set(_significant_lyric_words(artist))
                        combined_tokens = title_tokens | artist_tokens
                        combined_score = max(
                            SequenceMatcher(
                                None,
                                _normalise(track_name),
                                _normalise(f"{title} {artist}"),
                            ).ratio(),
                            SequenceMatcher(
                                None,
                                _normalise(track_name),
                                _normalise(f"{artist} {title}"),
                            ).ratio(),
                        )
                        has_title_and_artist = bool(
                            query_tokens & title_tokens
                            and query_tokens & artist_tokens
                        )
                        all_tokens_present = query_tokens.issubset(
                            combined_tokens
                        )
                        if title_score >= 0.80:
                            score = title_score
                        elif (
                            has_title_and_artist
                            and all_tokens_present
                        ):
                            score = max(0.85, combined_score)
                        else:
                            genius_candidates_rejected += 1
                            continue
                    else:
                        if title_score < 0.80:
                            genius_candidates_rejected += 1
                            continue
                        score = title_score

                    ranked_candidates.append((score, {
                        **candidate,
                        "title": title,
                        "artist": artist,
                    }))

                # Genius может вернуть несколько URL/релизов одной и той же
                # композиции. Схлопываем их до проверки неоднозначности.
                unique_candidates: dict[
                    tuple[str, str], tuple[float, dict[str, str]]
                ] = {}
                for score, item in ranked_candidates:
                    key = (_normalise(item["artist"]), _normalise(item["title"]))
                    previous = unique_candidates.get(key)
                    if (
                        previous is None
                        or score > previous[0]
                        or (
                            score == previous[0]
                            and _lyrics_payload_quality(item)
                            > _lyrics_payload_quality(previous[1])
                        )
                    ):
                        unique_candidates[key] = (score, item)
                ranked_candidates = list(unique_candidates.values())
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
                    genius_candidates_without_lyrics += 1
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
            # Без классификатора несколько слов могут быть названием вместе
            # с исполнителем. Полнотекстовый q-поиск не теряет эту комбинацию.
            params = (
                {"q": track_name}
                if len(_normalise(track_name).split()) > 1
                else {"track_name": track_name}
            )
            add_records(self._lrclib_search(
                params,
                cancel_event=cancel_event,
            ))
        elif artist_name:
            add_records(self._lrclib_search(
                {"q": artist_name},
                cancel_event=cancel_event,
            ))

        # Genius используется для поиска кандидата по фрагменту; затем LRCLIB
        # подтверждает его по собственному временному текстовому ответу.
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
            genius_candidates_count += len(
                (resolved_genius or {}).get("candidates", [])
            )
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

        if not records and not (track_name or artist_name):
            add_records(self._lrclib_search(
                {"q": query},
                cancel_event=cancel_event,
            ))

        if cancel_event is not None and cancel_event.is_set():
            return None

        query_words = _significant_lyric_words(lyric_fragment or "")

        def rank_records(
            items: list[dict[str, Any]],
            *,
            title_query: str | None = track_name,
        ) -> list[tuple[float, dict[str, Any]]]:
            ranked_items: list[tuple[float, dict[str, Any]]] = []
            for record in items:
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
                        None, _normalise(title_query), _normalise(actual_title)
                    ).ratio()
                    if title_query else 1.0
                )
                artist_score = (
                    SequenceMatcher(
                        None, _normalise(artist_name), _normalise(actual_artist)
                    ).ratio()
                    if artist_name else 1.0
                )
                combined_query = bool(
                    title_query
                    and not artist_name
                    and len(_normalise(title_query).split()) > 1
                )
                if title_query and not combined_query and title_score < 0.72:
                    continue
                if artist_name and artist_score < 0.72:
                    continue

                if combined_query:
                    metadata_score = max(
                        title_score,
                        SequenceMatcher(
                            None,
                            _normalise(title_query),
                            _normalise(f"{actual_title} {actual_artist}"),
                        ).ratio(),
                        SequenceMatcher(
                            None,
                            _normalise(title_query),
                            _normalise(f"{actual_artist} {actual_title}"),
                        ).ratio(),
                    )
                    if metadata_score < 0.72:
                        continue
                elif title_query or artist_name:
                    score_parts = []
                    if title_query:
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

                ranked_items.append(
                    (metadata_score + (1.0 if lyric_match else 0.0), record)
                )
            return ranked_items

        ranked = rank_records(records)
        if not ranked and (track_name or artist_name):
            fallback_query = (
                _clean_genius_metadata(
                    f"{track_name or ''} {artist_name or ''}".strip()
                )
                or track_name
                or artist_name
            )
            strict_q_query = (
                artist_name
                if not track_name
                else track_name
                if not artist_name and len(_normalise(track_name).split()) > 1
                else ""
            )
            fallback_query_is_new = (
                normalize_text(fallback_query) != normalize_text(strict_q_query)
            )
            if (
                fallback_query
                and fallback_query_is_new
                and (cancel_event is None or not cancel_event.is_set())
            ):
                fallback_records = self._lrclib_search(
                    {"q": fallback_query}, cancel_event=cancel_event
                )
                add_records(fallback_records)
                fallback_track_name = (
                    _clean_genius_metadata(track_name) or track_name
                )
                ranked = rank_records(
                    records,
                    title_query=fallback_track_name,
                )
                if ranked:
                    logger.info(
                        "[LRCLIB][LOOKUP][FUZZY_FALLBACK] query_fields=%s results=%s",
                        "track,artist" if track_name and artist_name else "track" if track_name else "artist",
                        len(ranked),
                    )

        if not ranked:
            genius_record = verified_genius_record() or genius_title_record() or genius_short_fragment_record()
            if genius_record is not None:
                return genius_record
            if require_lyrics and genius_candidates_without_lyrics:
                reason = "no_lyrics_available"
            elif not records and genius_candidates_count:
                reason = "genius_candidates_rejected"
            elif not records:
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
                "[LRCLIB][LOOKUP][NO_MATCH] reason=%s records=%s "
                "genius_candidates=%s genius_rejected=%s require_lyrics=%s "
                "track_query=%s artist_query=%s lyric_fragment=%s",
                reason, len(records), genius_candidates_count,
                genius_candidates_rejected, require_lyrics,
                bool(track_name), bool(artist_name), bool(lyric_fragment),
            )
            return None

        # Разные LRCLIB ID могут описывать один и тот же трек/исполнителя
        # (сингл, альбом, ремастер). Такие релизы не являются неоднозначностью.
        unique_ranked: dict[
            tuple[str, str], tuple[float, dict[str, Any]]
        ] = {}
        for score, item in ranked:
            key = (
                _normalise(str(item.get("artistName") or "")),
                _normalise(str(item.get("trackName") or item.get("name") or "")),
            )
            previous = unique_ranked.get(key)
            if (
                previous is None
                or score > previous[0]
                or (
                    score == previous[0]
                    and _lyrics_payload_quality(item)
                    > _lyrics_payload_quality(previous[1])
                )
            ):
                unique_ranked[key] = (score, item)
        ranked = list(unique_ranked.values())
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
            # A metadata ambiguity must be surfaced to the caller so it can
            # offer the user all distinct artists. A lyric fragment may still
            # provide independent verification and safely resolve the match.
            return verified_genius_record() if lyric_fragment else None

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

    def find_lyrics_candidates(
        self,
        query: str,
        limit: int = 5,
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[tuple[str, str, str, dict[str, Any]]]:
        """Returns distinct high-confidence artist/title matches with lyric records."""
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or limit < 1
            or cancel_event is not None and cancel_event.is_set()
        ):
            return []
        limit = min(limit, 5)

        # This method is called only after the normal lookup reported ambiguity.
        # Keep simple title queries deterministic and avoid spending another Groq
        # classification request on the same user input.
        raw_query = " ".join((query or "").split())
        explicit = re.fullmatch(r"(.+?)\s+[-—–]\s+(.+)", raw_query)
        if explicit:
            artist_name, track_name = (
                part.strip() for part in explicit.groups()
            )
        else:
            track_name, artist_name = raw_query, None
        terms = {
            "track_name": track_name or None,
            "artist_name": artist_name or None,
            "lyric_fragment": None,
        }
        if not track_name and not artist_name:
            return []

        unique: dict[
            tuple[str, str],
            tuple[float, str, str, str, dict[str, Any]],
        ] = {}

        def add_candidate(
            score: float,
            artist: str,
            title: str,
            source: str,
            record: dict[str, Any],
        ) -> None:
            if score < 0.85 or not artist or not title:
                return
            key = (_normalise(artist), _normalise(title))
            previous = unique.get(key)
            quality = _lyrics_payload_quality(record)
            if (
                previous is None
                or quality > _lyrics_payload_quality(previous[4])
                or (
                    quality == _lyrics_payload_quality(previous[4])
                    and score > previous[0]
                )
            ):
                unique[key] = (score, artist, title, source, record)

        if track_name and artist_name:
            lrclib_params = {"track_name": track_name, "artist_name": artist_name}
        elif track_name:
            lrclib_params = {"track_name": track_name}
        else:
            lrclib_params = {"q": artist_name or ""}

        lrclib_records = self._lrclib_search(
            lrclib_params,
            cancel_event=cancel_event,
        )
        def process_lrclib_records(
            items: list[dict[str, Any]],
            *,
            title_query: str | None = track_name,
        ) -> None:
            for item in items:
                if cancel_event is not None and cancel_event.is_set():
                    return
                artist = str(item.get("artistName") or "").strip()
                title = str(item.get("trackName") or item.get("name") or "").strip()
                lyrics = self._plain_lyrics(item)
                if not artist or not title or not lyrics or item.get("instrumental"):
                    continue
                title_score = (
                    SequenceMatcher(None, _normalise(title_query), _normalise(title)).ratio()
                    if title_query else 1.0
                )
                artist_score = (
                    SequenceMatcher(None, _normalise(artist_name), _normalise(artist)).ratio()
                    if artist_name else 1.0
                )
                score_parts = []
                if track_name:
                    score_parts.append(title_score)
                if artist_name:
                    score_parts.append(artist_score)
                score = sum(score_parts) / len(score_parts) if score_parts else 0.0
                if (track_name and title_score < 0.85) or (
                    artist_name and artist_score < 0.85
                ):
                    continue
                record_id = item.get("id")
                if record_id is None:
                    continue
                record = {
                    "id": record_id,
                    "trackName": title,
                    "artistName": artist,
                    "albumName": str(item.get("albumName") or ""),
                    "duration": item.get("duration"),
                    "instrumental": False,
                    "plainLyrics": item.get("plainLyrics"),
                    "syncedLyrics": item.get("syncedLyrics"),
                    "provider": "LRCLIB",
                    "source_url": f"https://lrclib.net/api/get/{record_id}",
                    "_query_terms": terms,
                }
                if self.cache is not None:
                    try:
                        self.cache.set_lyrics_record(record_id, record)
                    except Exception:
                        logger.warning(
                            "LRCLIB candidate cache write failed.",
                            exc_info=True,
                        )
                add_candidate(score, artist, title, "LRCLIB", record)
    

        process_lrclib_records(lrclib_records)
        if not unique and (track_name or artist_name) and (
            cancel_event is None or not cancel_event.is_set()
        ):
            fallback_query = (
                _clean_genius_metadata(
                    " ".join(part for part in (track_name, artist_name) if part)
                )
                or track_name
                or artist_name
            )
            strict_q = str(lrclib_params.get("q") or "").strip()
            if fallback_query and normalize_text(fallback_query) != normalize_text(strict_q):
                fallback_records = self._lrclib_search(
                    {"q": fallback_query}, cancel_event=cancel_event
                )
                fallback_track_name = (
                    _clean_genius_metadata(track_name) or track_name
                )
                process_lrclib_records(
                    fallback_records,
                    title_query=fallback_track_name,
                )
        if (
            track_name
            and config.GENIUS_TOKEN
            and len(unique) < limit
            and (cancel_event is None or not cancel_event.is_set())
        ):
            genius_deadline = time.monotonic() + LYRICS_SEARCH_TIMEOUT_SECONDS
            genius_result = self.search(track_name, cancel_event=cancel_event)
            raw_candidates = (
                genius_result.get("candidates", [])
                if isinstance(genius_result, dict)
                else []
            )
            ranked_genius: dict[
                tuple[str, str], tuple[float, dict[str, Any]]
            ] = {}
            for candidate in raw_candidates[:10]:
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
                score = (
                    (title_score + artist_score) / 2
                    if artist_name else title_score
                )
                if score < 0.85 or title_score < 0.85 or (
                    artist_name and artist_score < 0.85
                ):
                    continue
                key = (_normalise(artist), _normalise(title))
                previous = ranked_genius.get(key)
                cleaned = {**candidate, "artist": artist, "title": title}
                if (
                    previous is None
                    or score > previous[0]
                    or (
                        score == previous[0]
                        and _lyrics_payload_quality(cleaned)
                        > _lyrics_payload_quality(previous[1])
                    )
                ):
                    ranked_genius[key] = (score, cleaned)

            genius = None
            try:
                for key, (score, candidate) in ranked_genius.items():
                    if cancel_event is not None and cancel_event.is_set():
                        return []
                    if time.monotonic() >= genius_deadline:
                        break
                    if key in unique:
                        continue
                    if genius is None:
                        genius = lyricsgenius.Genius(
                            config.GENIUS_TOKEN,
                            remove_section_headers=True,
                            timeout=6,
                        )
                    try:
                        song = self._call_genius(
                            genius.search_song,
                            candidate["title"],
                            candidate["artist"],
                            cancel_event=cancel_event,
                            deadline=genius_deadline,
                        )
                    except Exception:
                        logger.warning(
                            "Genius candidate lookup failed for %r by %r.",
                            candidate["title"], candidate["artist"],
                            exc_info=True,
                        )
                        continue
                    lyrics = getattr(song, "lyrics", "") if song else ""
                    if not isinstance(lyrics, str) or not lyrics.strip():
                        continue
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
                    if self.cache is not None:
                        try:
                            self.cache.set_lyrics_record(record_id, record)
                        except Exception:
                            logger.warning(
                                "Genius candidate cache write failed.",
                                exc_info=True,
                            )
                    add_candidate(
                        score, candidate["artist"], candidate["title"],
                        "GENIUS", record,
                    )
                    if len(unique) >= limit:
                        break
            except Exception:
                logger.warning(
                    "Genius candidate search failed for query=%r.",
                    query,
                    exc_info=True,
                )
            finally:
                self._close_genius_session(genius)

        ordered = sorted(
            unique.values(),
            key=lambda item: (item[0], _lyrics_payload_quality(item[4])),
            reverse=True,
        )
        return [
            (artist, title, source, record)
            for _score, artist, title, source, record in ordered[:limit]
        ]

    def get_lyrics_record(
        self,
        track_id: str | int,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any] | None:
        """Возвращает полный текст по ID, сначала проверяя общий кэш с ограниченным TTL."""
        identity = str(track_id or "").strip()
        if not identity or cancel_event is not None and cancel_event.is_set():
            return None
        if self.cache is not None:
            try:
                cached = self.cache.get_lyrics_record(identity)
                if cached is not None:
                    if self._plain_lyrics(cached) and not cached.get("instrumental"):
                        return dict(cached)
                    self.cache.delete_lyrics_record(identity)
            except Exception:
                logger.warning("Lyrics cache read failed.", exc_info=True)

        # ID Genius используются только как локальные ключи кэша Neurovia и не являются ID LRCLIB.
        if identity.startswith("g"):
            return None

        try:
            response = self._lrclib_request(
                f"https://lrclib.net/api/get/{identity}",
                cancel_event=cancel_event,
            )
            if response is None:
                return None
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
                self._provider_outcome_local.outcome = (
                    ProviderStatus.TRANSIENT_ERROR, "TimeoutError", True,
                )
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
                self._provider_outcome_local.outcome = (
                    ProviderStatus.TRANSIENT_ERROR, "DeadlineExceeded", True,
                )
                return None
            return method(*args, **kwargs)
        except (requests.RequestException, TimeoutError) as exc:
            self._provider_outcome_local.outcome = (
                ProviderStatus.TRANSIENT_ERROR, type(exc).__name__, True,
            )
            raise
        except Exception as exc:
            self._provider_outcome_local.outcome = (
                ProviderStatus.SYSTEM_ERROR, type(exc).__name__, False,
            )
            raise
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
            return copy.deepcopy(result)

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
        """Выделяет фрагмент песни из разговорного запроса с помощью языковой модели."""
        # Для резервного поиска сохраняем исходную фразу пользователя целиком. Старая очистка
        # подсказки удаляет разговорные слова, но без ответа ИИ
        # нельзя надёжно определить, какие слова относятся к песне, а какие — к формулировке.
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
            response = chat_completion(
                self.client,
                usage_type="music_classifier",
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
        """Удаляет формулировку запроса, сохраняя слова самого фрагмента песни."""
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
        """Требует непрерывного совпадения фразы в правильном порядке и достаточного покрытия слов."""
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

        # Подсказка из двух слов принимается только при точном совпадении соседней фразы.
        if len(query_words) == 2:
            return any(
                lyric_words[index:index + 2] == query_words
                for index in range(len(lyric_words) - 1)
            )
        if len(query_words) < 3 or len(lyric_words) < 3:
            return False

        # В длинной подсказке допускается одно лишнее разговорное слово или имя исполнителя вне текста песни.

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

    def _ai_verify_lyrics(
        self,
        clues: list[str],
        lyrics: str,
        *,
        deadline: float | None = None,
    ) -> bool:
        """Проверяет через Groq, встречается ли указанный фрагмент в полученном тексте песни."""
        if not self.client:
            return any(self._has_lyric_match(clue, lyrics) for clue in clues)

        if not lyrics or deadline is not None and time.monotonic() >= deadline:
            return False

        timeout = LYRIC_AI_VERIFY_TIMEOUT_SECONDS
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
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
            timeout=timeout,
        )
        answer = (response.choices[0].message.content or "").strip().upper()
        return answer.startswith("ДА") or answer.startswith("YES")

    @staticmethod
    def _candidate_lyric_excerpt(clues: list[str], lyrics: str, limit: int = 1100) -> str:
        """Возвращает короткий фрагмент текста вокруг наиболее сильного совпадения."""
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
        *,
        deadline: float | None = None,
    ) -> set[int]:
        """Проверяет сомнительных кандидатов Genius одним компактным запросом к модели."""
        if (
            not self.client
            or not candidates
            or deadline is not None and time.monotonic() >= deadline
        ):
            return set()

        timeout = LYRIC_AI_VERIFY_TIMEOUT_SECONDS
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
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
                timeout=timeout,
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
        """Принимает только кандидатов с совпадением фразы в тексте песни."""
        dropped_candidates = max(0, len(candidates) - LYRIC_CANDIDATE_VERIFY_LIMIT)
        if dropped_candidates:
            logger.info(
                "Genius lyric candidates limited | received=%s verifying=%s dropped=%s",
                len(candidates),
                LYRIC_CANDIDATE_VERIFY_LIMIT,
                dropped_candidates,
            )

        verified_scores: dict[int, int] = {}
        verified_lyrics: dict[int, str] = {}
        verified_clues: dict[int, list[str]] = {}
        dropped_by_reason: dict[str, int] = {}

        def record_drop(reason: str, count: int = 1) -> None:
            dropped_by_reason[reason] = dropped_by_reason.get(reason, 0) + count

        for position, candidate in enumerate(
            candidates[:LYRIC_CANDIDATE_VERIFY_LIMIT],
            start=1,
        ):
            if (
                (cancel_event is not None and cancel_event.is_set())
                or (deadline is not None and time.monotonic() >= deadline)
            ):
                remaining_candidates = min(
                    len(candidates), LYRIC_CANDIDATE_VERIFY_LIMIT
                ) - position + 1
                record_drop("deadline_or_cancelled", remaining_candidates)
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
                    record_drop("lyrics_unavailable")
                    logger.debug(
                        "Genius candidate rejected: lyrics unavailable (%s — %s).",
                        candidate["artist"],
                        candidate["title"],
                    )
                    continue

                candidate_label = (
                    f"{candidate.get('artist', '')} {candidate.get('title', '')}"
                )
                if len(lyrics) > 18000 or re.search(
                    r"(?:новинки|трек[\s-]?лист|track[\s-]?list|"
                    r"релизы\s+недели|weekly\s+releases|compilation)",
                    candidate_label,
                    flags=re.IGNORECASE,
                ):
                    record_drop("compilation_or_tracklist")
                    logger.debug(
                        "Genius candidate rejected: compilation/tracklist (%s — %s).",
                        candidate.get("artist", ""),
                        candidate.get("title", ""),
                    )
                    continue

                clue_scores = {
                    clue: _lyric_match_score(clue, lyrics)
                    for clue in clues
                }
                matched_clue_list = [
                    clue for clue, score in clue_scores.items()
                    if score >= 0.60
                ]
                matched_clues = len(matched_clue_list)
                if matched_clues:
                    verified_scores[position] = matched_clues
                    verified_lyrics[position] = lyrics
                    verified_clues[position] = matched_clue_list
                    best_match_score = max(clue_scores.values(), default=0.0)
                    if matched_clues >= len(clues) or (
                        len(clues) <= 1
                        and matched_clues >= 1
                        and best_match_score >= 0.90
                    ):
                        logger.debug(
                            "Genius verification stopped early after a strong lyric match."
                        )
                        break
                else:
                    record_drop("lyric_mismatch")
                    logger.debug(
                        "Genius candidate rejected: no phrase-level lyric match (%s — %s).",
                        candidate["artist"],
                        candidate["title"],
                    )
            except (requests.Timeout, requests.ConnectionError, TimeoutError) as exc:
                remaining_candidates = min(
                    len(candidates), LYRIC_CANDIDATE_VERIFY_LIMIT
                ) - position + 1
                record_drop("provider_timeout", remaining_candidates)
                logger.warning(
                    "Genius candidate verification stopped after a timeout or connection failure (%s).",
                    type(exc).__name__,
                )
                break
            except Exception:
                record_drop("provider_error")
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
            candidate["_match_score"] = max(
                (
                    _lyric_match_score(clue, verified_lyrics[position])
                    for clue in verified_clues[position]
                ),
                default=0.0,
            )
            verified_candidates.append(candidate)
        if dropped_candidates:
            dropped_by_reason["candidate_limit"] = dropped_candidates
        logger.info(
            "[MUSIC][LYRICS][VERIFY] received=%s verified=%s dropped_by_reason=%s",
            len(candidates), len(verified_candidates), dropped_by_reason,
        )
        return verified_candidates

    @staticmethod
    def _explicit_track_candidate_matches(
        candidate: dict[str, str],
        expected: dict[str, str],
    ) -> bool:
        """Keep explicit Artist - Title results matching either identity field."""
        def comparable(value: object) -> str:
            normalized = _normalise(str(value or ""))
            normalized = " ".join(re.sub(r"[^\w\s]", " ", normalized).split())
            return transliterate_words(normalized)

        for field in ("artist", "title"):
            wanted = comparable(expected.get(field))
            actual = comparable(candidate.get(field))
            if not wanted or not actual:
                continue
            if wanted == actual or SequenceMatcher(None, wanted, actual).ratio() >= 0.88:
                return True
        return False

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

    def search_outcome(
        self,
        query: str,
        context: str | None = None,
        cancel_event: threading.Event | None = None,
        force_lyric_search: bool = False,
    ) -> ProviderOutcome:
        """Return Genius candidates with an explicit provider status."""
        self._provider_outcome_local.outcome = None
        try:
            result = self.search(
                query,
                context=context,
                cancel_event=cancel_event,
                force_lyric_search=force_lyric_search,
            )
        except Exception as exc:
            logger.exception("[MUSIC][PROVIDER][SYSTEM_ERROR] provider=Genius")
            return ProviderOutcome(
                provider="Genius",
                status=ProviderStatus.SYSTEM_ERROR,
                error_type=type(exc).__name__,
            )
        if cancel_event is not None and cancel_event.is_set():
            status, error_type, retryable = ProviderStatus.CANCELLED, None, False
        elif isinstance(result, dict):
            status, error_type, retryable = ProviderStatus.SUCCESS, None, False
        else:
            recorded = getattr(self._provider_outcome_local, "outcome", None)
            if recorded is not None:
                status, error_type, retryable = recorded
            elif not config.GENIUS_TOKEN:
                status, error_type, retryable = (
                    ProviderStatus.SYSTEM_ERROR, "MissingGeniusToken", False,
                )
            else:
                status, error_type, retryable = ProviderStatus.NOT_FOUND, None, False
        return ProviderOutcome(
            provider="Genius",
            status=status,
            items=tuple(result.get("candidates", ())) if isinstance(result, dict) else (),
            error_type=error_type,
            retryable=retryable,
        )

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
        # lyricsgenius выполняет синхронные HTTP-запросы, поэтому отмена
        # кооперативная: останавливаем работу до начала и между обращениями к источникам;
        # уже выполняющийся запрос ограничен настроенным таймаутом Genius.
        if cancel_event is not None and cancel_event.is_set():
            return None

        explicit_track_match = re.fullmatch(
            r"(.+?)\s+[-—–]\s+(.+)",
            " ".join(str(query or "").split()),
        )
        explicit_track = None
        if explicit_track_match and len(str(query).split()) <= 8:
            artist, title = (part.strip() for part in explicit_track_match.groups())
            if artist and title:
                explicit_track = {"artist": artist, "title": title}

        cache_key = self._result_cache_key(query, context)
        if force_lyric_search:
            cache_key += "\\0lyric-fragment"
        cached_result = self._get_cached_result(cache_key)
        if cached_result is not None:
            if explicit_track:
                cached_candidates = [
                    candidate for candidate in cached_result.get("candidates", [])
                    if self._explicit_track_candidate_matches(
                        candidate, explicit_track
                    )
                ]
                if not cached_candidates:
                    return None
                cached_result["candidates"] = cached_candidates
                cached_result.update(
                    {
                        "artist": cached_candidates[0]["artist"],
                        "title": cached_candidates[0]["title"],
                        "url": cached_candidates[0].get("url", ""),
                        "is_artist_query": False,
                    }
                )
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

        # Ограничиваем полную операцию поиска в Genius, включая подготовку подсказки
        # и проверку кандидатов. Для активных HTTP-запросов сохраняется
        # таймаут шесть секунд; после общего срока новые запросы не начинаются.
        deadline = time.monotonic() + LYRICS_SEARCH_TIMEOUT_SECONDS
        planned_queries = (
            [] if explicit_track else self._extract_lyric_queries(query)
        )
        if (
            (cancel_event is not None and cancel_event.is_set())
            or time.monotonic() >= deadline
        ):
            return None
        if not planned_queries:
            planned_queries = [clean_query]

        # Фраза «Нет, Кишлак поёт» содержит подсказку об исполнителе, а не текст песни.
        # Удаляем разговорное отрицание и ищем в каталоге этого исполнителя.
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
        # В коротком уточнении может быть назван исполнитель, а предыдущие подсказки
        # остаются в контексте. Ищем каталог исполнителя напрямую, сохраняя проверку текста
        # чтобы не принять фрагмент из трёх слов за название песни.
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
            lyric_queries = [] if artist_hint or explicit_track else planned_queries

            # Предыдущие пользовательские реплики сохраняют дополнительные
            # строчки, которые помогают отличить похожие песни.
            if context and not explicit_track:
                for line in context.splitlines():
                    role, separator, content = line.partition(":")
                    if separator and role.strip().lower() == "user":
                        # Сохраняем прежнюю формулировку фрагмента без изменений. Очистка команды
                        # удаляет частые слова, которые могут быть важны
                        # в запомненной строке (например, «буду твоим»).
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

            # Используем не более двух независимых подсказок. Для длинной фразы
            # выполняем один дополнительный поиск по окончанию вместо трёх пересекающихся
            # запросов: это ограничивает задержку Genius и не отбрасывает
            # исходную формулировку.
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

            # Если исходная фраза дала слишком мало результатов, повторяем поиск
            # по 3–4 длинным значимым словам. Это помогает при шумном ASR и
            # не превращает всю длинную реплику в один слабый запрос.
            rare_fallback_used = False
            if len(lyric_scores) < 3 and lyric_queries:
                latest_words = _significant_lyric_words(lyric_queries[-1])
                rare_words = sorted(
                    set(word for word in latest_words if len(word) >= 5),
                    key=lambda word: (-len(word), word),
                )[:4]
                if len(rare_words) >= 3 and time.monotonic() < deadline:
                    rare_fallback_used = True
                    fallback_query = " ".join(rare_words)
                    fallback_hits = self._search_lyric_fragment(
                        genius,
                        fallback_query,
                        cancel_event=cancel_event,
                        deadline=deadline,
                    )
                    for rank, candidate in enumerate(fallback_hits):
                        key = (
                            _normalise(candidate["artist"]),
                            _normalise(candidate["title"]),
                        )
                        if key not in lyric_scores:
                            lyric_scores[key] = {
                                "candidate": candidate,
                                "matches": 0,
                                "rank_total": rank,
                                "first_seen": first_seen,
                            }
                            first_seen += 1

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
            is_short_lookup = bool(explicit_track) or (
                bool(artist_hint)
                or (
                    not force_lyric_search
                    and len(clean_query.split()) <= 2
                    and not context
                )
            )
            should_search_artist_catalog = bool(
                not explicit_track
                and (
                    artist_hint
                    or context_artist_hint
                    or (
                        not force_lyric_search
                        and len(clean_query.split()) <= 2
                        and not context
                    )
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
                    if explicit_track:
                        title_candidates = [
                            candidate for candidate in title_candidates
                            if self._explicit_track_candidate_matches(
                                candidate, explicit_track
                            )
                        ]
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

            # Наличие результата поиска ещё не доказывает совпадение фрагмента песни.
            # Перед показом загружаем текст кандидата и проверяем характерные слова.
            if cancel_event is not None and cancel_event.is_set():
                return None

            if not is_short_lookup and candidates:
                candidates = self._verify_lyric_candidates(
                    genius,
                    candidates,
                    lyric_queries[-LYRIC_SEARCH_CLUE_LIMIT:],
                    cancel_event=cancel_event,
                    deadline=deadline,
                )
                if cancel_event is not None and cancel_event.is_set():
                    return None

                # If the first verified result is still weak, spend one remaining
                # query on rare words even when Genius initially returned 3+ hits.
                if (
                    not rare_fallback_used
                    and lyric_queries
                    and (
                        not candidates
                        or float(candidates[0].get("_match_score", 0.0)) < 0.80
                    )
                    and time.monotonic() < deadline
                ):
                    latest_words = _significant_lyric_words(lyric_queries[-1])
                    rare_words = sorted(
                        set(word for word in latest_words if len(word) >= 5),
                        key=lambda word: (-len(word), word),
                    )[:4]
                    if len(rare_words) >= 3:
                        fallback_hits = self._search_lyric_fragment(
                            genius,
                            " ".join(rare_words),
                            cancel_event=cancel_event,
                            deadline=deadline,
                        )
                        existing_keys = {
                            (_normalise(item["artist"]), _normalise(item["title"]))
                            for item in candidates
                        }
                        extra_hits = [
                            item for item in fallback_hits
                            if (
                                _normalise(item["artist"]),
                                _normalise(item["title"]),
                            ) not in existing_keys
                        ]
                        if extra_hits:
                            verified_extra = self._verify_lyric_candidates(
                                genius,
                                extra_hits,
                                lyric_queries[-LYRIC_SEARCH_CLUE_LIMIT:],
                                cancel_event=cancel_event,
                                deadline=deadline,
                            )
                            candidates = self._deduplicate(
                                candidates + verified_extra
                            )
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

        except Exception as exc:
            if getattr(self._provider_outcome_local, "outcome", None) is None:
                self._provider_outcome_local.outcome = (
                    ProviderStatus.SYSTEM_ERROR, type(exc).__name__, False,
                )
            logger.exception(
                "Не удалось выполнить поиск через Genius: %s",
                query,
            )
            return None
        finally:
            self._close_genius_session(genius)
