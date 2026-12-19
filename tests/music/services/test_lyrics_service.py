import os
import time
from types import SimpleNamespace

import requests
import pytest

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from services import lyrics_service as lyrics_module
from services.lyrics_service import LyricsService


@pytest.fixture(autouse=True)
def reset_shared_lrclib_rate_state():
    lyrics_module._LRCLIB_NEXT_REQUEST_AT = 0.0
    lyrics_module._LRCLIB_RETRY_AT = 0.0
    yield
    lyrics_module._LRCLIB_NEXT_REQUEST_AT = 0.0
    lyrics_module._LRCLIB_RETRY_AT = 0.0


class FakeGenius:
    def __init__(self, *_args, **_kwargs):
        self.title_search_calls = 0
        self.artist_search_calls = 0

    def search_lyrics(self, query, per_page=10):
        if "убей меня выкинь тело" in query:
            return {
                "sections": [{
                    "hits": [{
                        "result": {
                            "title": "Проверенная песня",
                            "primary_artist": {"name": "Исполнитель"},
                            "url": "https://genius.com/example",
                        }
                    }]
                }]
            }
        return {"sections": []}

    def search_song(self, title, artist):
        class Song:
            lyrics = "Убей меня, выкинь тело — проверенная строка из песни."
        if title == "Проверенная песня" and artist == "Исполнитель":
            return Song()
        return None

    def search_songs(self, *_args, **_kwargs):
        self.title_search_calls += 1
        return {"sections": []}

    def search_all(self, *_args, **_kwargs):
        self.artist_search_calls += 1
        return {"sections": []}


@pytest.mark.parametrize(
    "network_error",
    [
        requests.Timeout("Genius is unavailable"),
        requests.ConnectionError("Genius connection failed"),
        TimeoutError("Genius request timed out"),
    ],
)
def test_genius_verification_stops_after_first_network_failure(network_error):
    class TimeoutGenius:
        def __init__(self):
            self.calls = []

        def search_song(self, title, artist):
            self.calls.append((title, artist))
            raise network_error

    candidates = [
        {"artist": f"Artist {index}", "title": f"Track {index}", "url": ""}
        for index in range(5)
    ]
    genius = TimeoutGenius()

    verified = LyricsService()._verify_lyric_candidates(
        genius,
        candidates,
        ["some lyric fragment"],
    )

    assert verified == []
    assert genius.calls == [(candidates[0]["title"], candidates[0]["artist"])]


def test_explicit_artist_title_search_skips_lyric_search_and_filters_identity(monkeypatch):
    class ExplicitTrackGenius(FakeGenius):
        def __init__(self):
            super().__init__()
            self.song_queries = []
            self.lyric_queries = []

        def search_songs(self, query, per_page=5):
            self.song_queries.append(query)
            return {"sections": [{"hits": [
                {"result": {
                    "title": "Kosandra",
                    "primary_artist": {"name": "Miyagi"},
                    "url": "https://genius.com/miyagi-kosandra",
                }},
                {"result": {
                    "title": "Unrelated Japanese Song",
                    "primary_artist": {"name": "Foreign Artist"},
                    "url": "https://genius.com/unrelated",
                }},
                {"result": {
                    "title": "Kosandra",
                    "primary_artist": {"name": "Another Artist"},
                    "url": "https://genius.com/other-kosandra",
                }},
            ]}]}

        def search_lyrics(self, query, per_page=10):
            self.lyric_queries.append(query)
            raise AssertionError("Explicit track identity must not search lyric text")

        def search_all(self, *_args, **_kwargs):
            raise AssertionError("Explicit track identity must not search artist catalog")

    fake_genius = ExplicitTrackGenius()
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        lyrics_module.lyricsgenius, "Genius", lambda *_args, **_kwargs: fake_genius
    )

    result = LyricsService().search("miyagi - kosandra")

    assert fake_genius.song_queries == ["miyagi kosandra"]
    assert fake_genius.lyric_queries == []
    assert [(item["artist"], item["title"]) for item in result["candidates"]] == [
        ("Miyagi", "Kosandra"),
        ("Another Artist", "Kosandra"),
    ]


def test_explicit_artist_title_filters_stale_cached_lyric_candidates():
    service = LyricsService()
    query = "miyagi - kosandra"
    service._store_cached_result(
        service._result_cache_key(query, None),
        {
            "artist": "Foreign Artist",
            "title": "Unrelated Japanese Song",
            "url": "https://genius.com/unrelated",
            "candidates": [
                {"artist": "Foreign Artist", "title": "Unrelated Japanese Song"},
                {"artist": "Miyagi", "title": "Kosandra", "url": "https://genius.com/miyagi-kosandra"},
            ],
        },
    )

    result = service.search(query)

    assert result is not None
    assert [(item["artist"], item["title"]) for item in result["candidates"]] == [
        ("Miyagi", "Kosandra")
    ]
    assert (result["artist"], result["title"]) == ("Miyagi", "Kosandra")


def test_lyric_phrase_does_not_mix_in_title_search_results(monkeypatch):
    fake_genius = FakeGenius()
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: fake_genius,
    )

    result = LyricsService().search("убей меня выкинь тело виндела")

    assert result is not None
    assert [item["title"] for item in result["candidates"]] == [
        "Проверенная песня"
    ]
    assert fake_genius.title_search_calls == 0
    assert fake_genius.artist_search_calls == 0


def test_lyric_phrase_with_no_lyric_hits_returns_no_candidates(monkeypatch):
    fake_genius = FakeGenius()
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: fake_genius,
    )

    result = LyricsService().search("совершенно неизвестная строчка")

    assert result is None
    assert fake_genius.title_search_calls == 0
    assert fake_genius.artist_search_calls == 0


@pytest.mark.parametrize("query", ["Lil Peep Star Shopping", "Кишлак Слезы", "Моя песня"])
def test_short_song_query_skips_llm_and_keeps_full_title(monkeypatch, query):
    calls = []
    monkeypatch.setattr(
        lyrics_module,
        "chat_completion",
        lambda *_args, **_kwargs: calls.append(True),
    )
    service = LyricsService(client=object())

    terms = service._parse_song_query(query)

    assert terms["track_name"] == query
    assert terms["artist_name"] is None
    assert terms["lyric_fragment"] is None
    assert calls == []


def test_conversational_lyric_marker_still_uses_llm(monkeypatch):
    calls = []
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(
                content='{"track_name":null,"artist_name":null,"lyric_fragment":"строчка из песни"}'
            )
        )]
    )
    monkeypatch.setattr(
        lyrics_module,
        "chat_completion",
        lambda *_args, **_kwargs: calls.append(True) or response,
    )
    service = LyricsService(client=object())

    service._parse_song_query("найди текст песни")

    assert calls == [True]


def test_short_title_query_can_still_use_title_search(monkeypatch):
    fake_genius = FakeGenius()
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: fake_genius,
    )

    LyricsService().search("Моя песня")

    assert fake_genius.title_search_calls == 1
    assert fake_genius.artist_search_calls == 1


class IrrelevantGenius(FakeGenius):
    def search_lyrics(self, query, per_page=10):
        return {
            "sections": [{
                "hits": [{
                    "result": {
                        "title": "THE PERFECT NIGHTMARE",
                        "primary_artist": {"name": "Yunghustlemusic"},
                        "url": "https://genius.com/unrelated",
                    }
                }]
            }]
        }

    def search_song(self, title, artist):
        class Song:
            lyrics = "A completely unrelated English song about a nightmare."
        return Song()


def test_unrelated_genius_candidates_are_rejected(monkeypatch):
    fake_genius = IrrelevantGenius()
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: fake_genius,
    )

    result = LyricsService().search("убей меня выкинь тело винтела")

    assert result is None

def test_lyric_match_accepts_small_typo_in_heard_word():
    service = LyricsService()

    assert service._has_lyric_match(
        "убей меня выкинь тело винтела",
        "Убей меня, выкинь тело — виндела.",
    )


def test_lyric_match_rejects_only_two_common_words_from_four():
    service = LyricsService()

    assert not service._has_lyric_match(
        "убей меня выкинь тело виолета",
        "Убей меня, но оставь моё тело.",
    )


def test_lyric_match_still_accepts_exact_distinctive_words():
    service = LyricsService()

    assert service._has_lyric_match(
        "убей меня выкинь тело виолета",
        "Убей меня, выкинь тело, Виолета.",
    )


def test_lyric_match_rejects_candidate_containing_only_half_of_long_phrase():
    service = LyricsService()

    assert not service._has_lyric_match(
        "убей меня выкинь тело винтелла",
        "Убей меня, но оставь моё тело.",
    )


def test_candidate_can_match_second_clue_when_first_clue_is_wrong():
    class TwoClueGenius:
        def search_song(self, title, artist):
            class Song:
                lyrics = "Там поётся про винтеллу и ночные огни, винтелла горит ночью."
            return Song()

    candidate = {
        "artist": "Исполнитель",
        "title": "Нужная песня",
        "url": "https://genius.com/example",
    }

    verified = LyricsService()._verify_lyric_candidates(
        TwoClueGenius(),
        [candidate],
        ["совершенно другая первая подсказка", "винтелла горит ночью"],
    )

    assert len(verified) == 1
    assert {key: verified[0][key] for key in candidate} == candidate


def test_candidates_matching_multiple_independent_clues_rank_first():
    class RankingGenius:
        def search_song(self, title, artist):
            class Song:
                lyrics = (
                    "Убей меня выкинь тело. "
                    "Там поётся про винтеллу."
                )
            return Song()

    first = {"artist": "A", "title": "Совпало один раз", "url": ""}
    second = {"artist": "B", "title": "Совпало два раза", "url": ""}

    class SelectiveGenius:
        def search_song(self, title, artist):
            class Song:
                lyrics = (
                    "Убей меня выкинь тело. "
                    if title == "Совпало два раза"
                    else "Убей меня выкинь тело."
                ) + ("Винтелла горит ночью." if title == "Совпало два раза" else "")
            return Song()

    verified = LyricsService()._verify_lyric_candidates(
        SelectiveGenius(),
        [first, second],
        ["убей меня выкинь тело", "винтелла горит ночью"],
    )

    assert [item["title"] for item in verified] == [
        "Совпало два раза",
        "Совпало один раз",
    ]


def test_artist_hint_with_sings_word_searches_artist_catalog(monkeypatch):
    fake_genius = FakeGenius()
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: fake_genius,
    )

    LyricsService().search("нет.. Кишлак поет")

    assert fake_genius.artist_search_calls == 1
    assert fake_genius.title_search_calls == 1


def test_ai_extracts_lyric_fragments_from_casual_voice_message():
    class FakeResponse:
        class Choice:
            class Message:
                content = (
                    "я трахал суку ей было 40\n"
                    "ей было 40"
                )
            message = Message()
        choices = [Choice()]

    class FakeCompletions:
        def create(self, **_kwargs):
            return FakeResponse()

    class FakeChat:
        completions = FakeCompletions()

    class FakeClient:
        chat = FakeChat()

    service = LyricsService(client=FakeClient())

    assert service._extract_lyric_queries(
        "я трахал суку и короче поется потом ей было 40 вот чета такое найди пж"
    ) == [
        "я трахал суку ей было 40",
        "ей было 40",
    ]


def test_plain_lyric_fragment_skips_unnecessary_ai_query_planning():
    calls = []

    class FakeCompletions:
        def create(self, **_kwargs):
            calls.append(True)
            raise AssertionError("A concise lyric fragment should not call Groq.")

    class FakeChat:
        completions = FakeCompletions()

    class FakeClient:
        chat = FakeChat()

    service = LyricsService(client=FakeClient())

    assert service._extract_lyric_queries("убей меня выкинь тело") == [
        "убей меня выкинь тело"
    ]
    assert calls == []


def test_candidate_verification_stops_after_first_full_clue_match():
    class FullMatchGenius:
        def __init__(self):
            self.calls = 0

        def search_song(self, _title, _artist):
            self.calls += 1

            class Song:
                lyrics = "Первая узнаваемая строка. Вторая независимая строка."

            return Song()

    genius = FullMatchGenius()
    candidates = [
        {"artist": "A", "title": f"Candidate {index}", "url": ""}
        for index in range(5)
    ]

    verified = LyricsService()._verify_lyric_candidates(
        genius,
        candidates,
        ["первая узнаваемая строка", "вторая независимая строка"],
    )

    assert len(verified) == 1
    assert {
        key: verified[0][key] for key in candidates[0]
    } == candidates[0]
    assert genius.calls == 1


def test_lyrics_verification_does_not_start_requests_after_deadline():
    class NeverCalledGenius:
        def search_song(self, *_args):
            raise AssertionError("Expired lyrics budget must not start a request.")

    candidate = {"artist": "Artist", "title": "Song", "url": ""}
    verified = LyricsService()._verify_lyric_candidates(
        NeverCalledGenius(),
        [candidate],
        ["remembered lyric phrase"],
        deadline=time.monotonic() - 1,
    )

    assert verified == []


def test_verified_genius_results_are_cached_in_memory(monkeypatch):
    class CountingGenius:
        def __init__(self):
            self.lyric_search_calls = 0

        def search_lyrics(self, _query, per_page=10):
            self.lyric_search_calls += 1
            return {
                "sections": [{
                    "hits": [{
                        "result": {
                            "title": "Проверенная песня",
                            "primary_artist": {"name": "Исполнитель"},
                            "url": "https://genius.com/example",
                        }
                    }]
                }]
            }

        def search_song(self, _title, _artist):
            class Song:
                lyrics = "Убей меня выкинь тело, проверенная строка."

            return Song()

    genius = CountingGenius()
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: genius,
    )
    service = LyricsService()

    first = service.search("убей меня выкинь тело")
    second = service.search("убей меня выкинь тело")

    assert first == second
    assert genius.lyric_search_calls == 1


def test_ai_query_planner_falls_back_to_original_text_on_error():
    class FakeCompletions:
        def create(self, **_kwargs):
            raise RuntimeError("temporary API error")

    class FakeChat:
        completions = FakeCompletions()

    class FakeClient:
        chat = FakeChat()

    service = LyricsService(client=FakeClient())

    assert service._extract_lyric_queries(
        "я трахал суку ей было 40 короче найди"
    ) == ["я трахал суку ей было 40 короче найди"]


def test_lrclib_rate_and_retry_state_is_shared_between_instances(monkeypatch):
    import time

    first = LyricsService()
    second = LyricsService()
    first._lrclib_next_request_at = time.monotonic() + 5
    assert second._lrclib_next_request_at == first._lrclib_next_request_at
    first._lrclib_next_request_at = 0.0

    response = SimpleNamespace(status_code=429, headers={"Retry-After": "5"})
    monkeypatch.setattr(
        lyrics_module.requests, "get",
        lambda *_args, **_kwargs: response,
    )
    assert first._lrclib_request("https://lrclib.net/api/search") is None
    assert second._lrclib_retry_at > time.monotonic()

    calls = []
    monkeypatch.setattr(
        lyrics_module.requests, "get",
        lambda *args, **kwargs: calls.append(args) or response,
    )
    assert second._lrclib_request("https://lrclib.net/api/search") is None
    assert calls == []


def test_ai_lyric_verifier_passes_bounded_timeout(monkeypatch):
    calls = []
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ДА"))]
    )
    monkeypatch.setattr(
        lyrics_module, "chat_completion",
        lambda _client, **kwargs: calls.append(kwargs) or response,
    )
    service = LyricsService(client=object())
    assert service._ai_verify_lyrics(["clue"], "lyrics")
    assert calls[0]["timeout"] == lyrics_module.LYRIC_AI_VERIFY_TIMEOUT_SECONDS


def test_batch_ai_lyric_verifier_passes_bounded_timeout(monkeypatch):
    calls = []
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="1"))]
    )
    monkeypatch.setattr(
        lyrics_module,
        "chat_completion",
        lambda _client, **kwargs: calls.append(kwargs) or response,
    )
    service = LyricsService(client=object())

    assert service._batch_ai_verify_lyrics(
        ["remembered clue"],
        [(1, {"artist": "Artist", "title": "Song"}, "matching excerpt")],
    ) == {1}
    assert calls[0]["timeout"] == lyrics_module.LYRIC_AI_VERIFY_TIMEOUT_SECONDS


def test_ai_lyric_verifier_skips_request_after_deadline(monkeypatch):
    monkeypatch.setattr(
        lyrics_module, "chat_completion",
        lambda *_args, **_kwargs: pytest.fail("expired deadline must skip Groq"),
    )
    service = LyricsService(client=object())
    assert not service._ai_verify_lyrics(
        ["clue"], "lyrics", deadline=time.monotonic() - 1
    )


def test_lyric_candidate_limit_logs_dropped_candidates(caplog):
    import logging

    service = LyricsService()
    candidates = [
        {"artist": f"Artist {index}", "title": f"Song {index}", "url": ""}
        for index in range(10)
    ]

    class Genius:
        def search_song(self, *_args, **_kwargs):
            return None

    with caplog.at_level(logging.INFO):
        assert service._verify_lyric_candidates(
            Genius(), candidates, ["some lyric clue"]
        ) == []
    assert "received=10 verifying=8 dropped=2" in caplog.text


def test_ai_lyric_verifier_accepts_explicit_match():
    class FakeResponse:
        class Choice:
            class Message:
                content = "ДА"
            message = Message()
        choices = [Choice()]

    class FakeCompletions:
        def create(self, **kwargs):
            assert kwargs["model"] == lyrics_module.config.GROQ_CLASSIFIER_MODEL
            assert "я трахал суку ей было 40" in kwargs["messages"][1]["content"]
            return FakeResponse()

    class FakeChat:
        completions = FakeCompletions()

    class FakeClient:
        chat = FakeChat()

    service = LyricsService(client=FakeClient())

    assert service._ai_verify_lyrics(
        ["я трахал суку ей было 40"],
        "В тексте песни есть строка: я трахал суку, ей было сорок.",
    )


def test_ai_lyric_verifier_rejects_unrelated_song():
    class FakeResponse:
        class Choice:
            class Message:
                content = "НЕТ"
            message = Message()
        choices = [Choice()]

    class FakeCompletions:
        def create(self, **kwargs):
            return FakeResponse()

    class FakeChat:
        completions = FakeCompletions()

    class FakeClient:
        chat = FakeChat()

    service = LyricsService(client=FakeClient())

    assert not service._ai_verify_lyrics(
        ["я трахал суку ей было 40"],
        "Совершенно другой текст песни без похожей строки.",
    )


def test_candidates_without_phrase_evidence_are_not_accepted_by_ai_guess():
    calls = []

    class FakeResponse:
        class Choice:
            class Message:
                content = "2"
            message = Message()
        choices = [Choice()]

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            return FakeResponse()

    class FakeChat:
        completions = FakeCompletions()

    class FakeClient:
        chat = FakeChat()

    class BatchGenius:
        def search_song(self, title, artist):
            class Song:
                lyrics = (
                    "Совершенно посторонний текст без искомой фразы. "
                    "Ещё несколько строк для контекста."
                )
            return Song()

    candidates = [
        {"artist": "A", "title": "Первый", "url": ""},
        {"artist": "B", "title": "Второй", "url": ""},
        {"artist": "C", "title": "Третий", "url": ""},
    ]
    service = LyricsService(client=FakeClient())

    verified = service._verify_lyric_candidates(
        BatchGenius(),
        candidates,
        ["я рисую на холсте синие глаза"],
    )

    assert verified == []
    assert calls == []


def test_lyric_match_rejects_two_words_out_of_three():
    service = LyricsService()

    assert not service._has_lyric_match(
        "буду твоим песиком",
        "Буду твоим, но это совсем другая песня.",
    )


def test_lyric_match_accepts_all_words_with_one_transcription_typo():
    service = LyricsService()

    assert service._has_lyric_match(
        "буду твоим песиком",
        "Буду твоим песиком.",
    )
    assert service._has_lyric_match(
        "буду твоим песиком",
        "Буду твоим пёсиком.",
    )


def test_lyric_match_requires_words_in_the_original_order():
    service = LyricsService()

    assert not service._has_lyric_match(
        "буду твоим песиком",
        "Песиком буду, но никогда твоим не стану.",
    )


def test_lyric_match_rejects_words_scattered_across_different_verses():
    service = LyricsService()

    assert not service._has_lyric_match(
        "буду твоим песиком",
        "Буду ждать тебя. В другой части песни — твоим словам не верю. "
        "А в конце упоминается песик.",
    )


def test_short_artist_followup_uses_artist_catalog_with_previous_lyric_context(monkeypatch):
    class ArtistGenius(FakeGenius):
        def search_all(self, query, per_page=5):
            assert query == "Пошлая Молли"
            return {
                "sections": [{
                    "type": "artist",
                    "hits": [{
                        "result": {
                            "name": "Пошлая Молли",
                            "id": 123,
                        }
                    }],
                }]
            }

        def artist_songs(self, **_kwargs):
            return {
                "songs": [{
                    "title": "Буду твоим пёсиком",
                    "primary_artist": {"name": "Пошлая Молли"},
                    "url": "https://genius.com/example",
                }]
            }

        def search_song(self, title, artist):
            class Song:
                lyrics = "Буду твоим песиком, буду твоим песиком."
            if title == "Буду твоим пёсиком" and artist == "Пошлая Молли":
                return Song()
            return None

    fake_genius = ArtistGenius()
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: fake_genius,
    )

    result = LyricsService().search(
        "Пошлая Молли",
        context="user: буду твоим песиком",
    )

    assert result is not None
    assert result["is_artist_query"] is False
    assert result["artist"] == "Пошлая Молли"
    assert result["title"] == "Буду твоим пёсиком"
    assert result["candidates"][0]["title"] == "Буду твоим пёсиком"


def test_lyric_match_supports_english_phrases():
    service = LyricsService()

    assert service._has_lyric_match(
        "I wanna dance with somebody",
        "I wanna dance with somebody, I wanna feel the heat with somebody.",
    )


def test_lyric_verification_checks_at_most_eight_candidates():
    class CountingGenius:
        def __init__(self):
            self.calls = []

        def search_song(self, title, artist):
            self.calls.append((title, artist))
            return None

    genius = CountingGenius()
    candidates = [
        {"artist": "Исполнитель", "title": f"Песня {index}", "url": ""}
        for index in range(8)
    ]

    verified = LyricsService()._verify_lyric_candidates(
        genius,
        candidates,
        ["узнаваемая строка из песни"],
    )

    assert verified == []
    assert len(genius.calls) == 8


def test_lyric_search_limits_clues_and_long_phrase_variants(monkeypatch):
    calls = []

    class SearchGenius(FakeGenius):
        def search_lyrics(self, query, per_page=10):
            calls.append(query)
            return {"sections": []}

    fake_genius = SearchGenius()
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: fake_genius,
    )

    LyricsService().search(
        "первая длинная поисковая фраза содержит много слов для проверки",
        context=(
            "user: вторая длинная независимая подсказка тоже содержит много слов\n"
            "user: третья подсказка не должна запускать дополнительные запросы"
        ),
    )

    assert len(calls) <= 4


def test_search_accepts_cancellation_event_and_stops_before_genius_request(monkeypatch):
    import threading

    cancelled = threading.Event()
    cancelled.set()
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")

    def unexpected_genius_call(*_args, **_kwargs):
        raise AssertionError("Genius must not be initialized for a cancelled search")

    monkeypatch.setattr(lyrics_module.lyricsgenius, "Genius", unexpected_genius_call)

    assert LyricsService().search(
        "узнаваемая строчка из песни",
        cancel_event=cancelled,
    ) is None


def test_candidate_verification_stops_between_candidates_when_cancelled():
    import threading

    class CountingGenius:
        calls = 0

        def search_song(self, *_args, **_kwargs):
            self.calls += 1
            return None

    cancelled = threading.Event()
    genius = CountingGenius()
    original_search_song = genius.search_song

    def cancel_after_first(*args, **kwargs):
        result = original_search_song(*args, **kwargs)
        cancelled.set()
        return result

    genius.search_song = cancel_after_first
    candidates = [
        {"artist": "Исполнитель", "title": f"Песня {index}", "url": ""}
        for index in range(4)
    ]

    assert LyricsService()._verify_lyric_candidates(
        genius,
        candidates,
        ["узнаваемая строка из песни"],
        cancel_event=cancelled,
    ) == []
    assert genius.calls == 1


def test_genius_semaphore_wait_observes_cancellation():
    import threading
    import time

    service = LyricsService()
    for _ in range(3):
        assert service._genius_semaphore.acquire(blocking=False)

    cancel_event = threading.Event()
    timer = threading.Timer(0.05, cancel_event.set)
    called = []

    try:
        timer.start()
        started_at = time.monotonic()
        result = service._call_genius(
            lambda: called.append(True),
            cancel_event=cancel_event,
        )
        elapsed = time.monotonic() - started_at
    finally:
        timer.cancel()
        for _ in range(3):
            service._genius_semaphore.release()

    assert result is None
    assert called == []
    assert elapsed < 0.5


def test_lrclib_song_lookup_returns_and_caches_lyric_payload(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)
    record = {
        "id": 77,
        "trackName": "Nightcall",
        "artistName": "Kavinsky",
        "albumName": "OutRun",
        "duration": 258,
        "instrumental": False,
        "plainLyrics": "I'm giving you a night call to tell you how I feel",
        "syncedLyrics": None,
    }
    response = SimpleNamespace(
        status_code=200,
        headers={},
        json=lambda: [record],
        raise_for_status=lambda: None,
    )
    calls = []
    monkeypatch.setattr(
        lyrics_module.requests,
        "get",
        lambda url, **kwargs: calls.append((url, kwargs)) or response,
    )
    monkeypatch.setattr(
        lyrics_module,
        "chat_completion",
        lambda *_args, **_kwargs: pytest.fail(
            "Short title/artist queries must not invoke the classifier."
        ),
    )

    class LyricsCache:
        def __init__(self):
            self.records = {}

        def set_lyrics_record(self, track_id, payload):
            self.records[str(track_id)] = payload

        def get_lyrics_record(self, track_id):
            return self.records.get(str(track_id))

    cache = LyricsCache()
    service = LyricsService(client=object(), cache=cache)
    found = service.find_lyrics_record("Nightcall Kavinsky")

    assert found["id"] == 77
    assert found["trackName"] == "Nightcall"
    assert found["artistName"] == "Kavinsky"
    assert found["provider"] == "LRCLIB"
    assert found["source_url"] == "https://lrclib.net/api/get/77"
    assert found["plainLyrics"] == record["plainLyrics"]
    assert found["syncedLyrics"] is None
    assert cache.get_lyrics_record(77)["plainLyrics"] == record["plainLyrics"]
    assert calls[0][1]["params"] == {"q": "Nightcall Kavinsky"}
    assert "Neurovia/1.0" in calls[0][1]["headers"]["User-Agent"]
    assert not service._result_cache


def test_lrclib_requires_the_supplied_lyric_fragment_to_match(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)
    record = {
        "id": 88,
        "trackName": "Nightcall",
        "artistName": "Kavinsky",
        "plainLyrics": "I'm giving you a night call to tell you how I feel",
        "syncedLyrics": None,
        "instrumental": False,
    }
    response = SimpleNamespace(
        status_code=200,
        headers={},
        json=lambda: [record],
        raise_for_status=lambda: None,
    )
    monkeypatch.setattr(
        lyrics_module.requests, "get", lambda *_args, **_kwargs: response
    )
    monkeypatch.setattr(
        lyrics_module,
        "chat_completion",
        lambda *_args, **_kwargs: SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content=(
                    '{"track_name":"Nightcall","artist_name":"Kavinsky",'
                    '"lyric_fragment":"giving you a night call"}'
                )
            ))]
        ),
    )

    found = LyricsService(client=object()).find_lyrics_record(
        "Nightcall Kavinsky giving you a night call"
    )

    assert found is not None
    assert found["trackName"] == "Nightcall"
    assert found["plainLyrics"] == record["plainLyrics"]


def test_genius_title_fallback_returns_verified_english_lyrics_when_lrclib_has_none(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "Dark Beaches",
            "artist_name": None,
            "lyric_fragment": None,
        },
    )
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [
        {"id": 1, "trackName": "Dark Beaches", "artistName": "Unknown", "plainLyrics": None}
    ])

    class TitleGenius:
        def search_songs(self, *_args, **_kwargs):
            return {"sections": [{"hits": [{
                "result": {
                    "title": "Dark Beaches",
                    "primary_artist": {"name": "Pastel Ghost"},
                    "url": "https://genius.com/pastel-ghost-dark-beaches-lyrics",
                }
            }]}]}

        def search_song(self, title, artist):
            assert (title, artist) == ("Dark Beaches", "Pastel Ghost")
            return SimpleNamespace(lyrics="I walk alone beneath the neon lights.")

        def search_lyrics(self, *_args, **_kwargs):
            return {"sections": []}

        def search_all(self, *_args, **_kwargs):
            return {"sections": []}

    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: TitleGenius(),
    )
    result = service.find_lyrics_record("Dark Beaches", require_lyrics=True)

    assert result is not None
    assert result["provider"] == "GENIUS"
    assert result["trackName"] == "Dark Beaches"
    assert result["artistName"] == "Pastel Ghost"
    assert result["plainLyrics"] == "I walk alone beneath the neon lights."


def test_genius_title_fallback_respects_explicit_artist(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "Dark Beaches",
            "artist_name": "Pastel Ghost",
            "lyric_fragment": None,
        },
    )
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])

    class TitleGenius:
        def search_songs(self, *_args, **_kwargs):
            return {"sections": [{"hits": [
                {"result": {
                    "title": "Dark Beaches",
                    "primary_artist": {"name": "Other Artist"},
                    "url": "https://genius.com/wrong",
                }},
                {"result": {
                    "title": "Dark Beaches",
                    "primary_artist": {"name": "Pastel Ghost"},
                    "url": "https://genius.com/right",
                }},
            ]}]}

        def search_song(self, title, artist):
            assert artist == "Pastel Ghost"
            return SimpleNamespace(lyrics="Verified lyrics for the requested song.")

        def search_lyrics(self, *_args, **_kwargs):
            return {"sections": []}

        def search_all(self, *_args, **_kwargs):
            return {"sections": []}

    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: TitleGenius(),
    )
    result = service.find_lyrics_record(
        "Dark Beaches Pastel Ghost",
        require_lyrics=True,
    )

    assert result is not None
    assert result["artistName"] == "Pastel Ghost"


def test_genius_title_fallback_rejects_ambiguous_duplicate_titles(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "Stay",
            "artist_name": None,
            "lyric_fragment": None,
        },
    )
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])

    class AmbiguousGenius:
        def search_songs(self, *_args, **_kwargs):
            return {"sections": [{"hits": [
                {"result": {
                    "title": "Stay", "primary_artist": {"name": "Artist A"},
                    "url": "https://genius.com/a",
                }},
                {"result": {
                    "title": "Stay", "primary_artist": {"name": "Artist B"},
                    "url": "https://genius.com/b",
                }},
            ]}]}

        def search_song(self, *_args, **_kwargs):
            raise AssertionError("Ambiguous candidates must not be fetched")

        def search_lyrics(self, *_args, **_kwargs):
            return {"sections": []}

        def search_all(self, *_args, **_kwargs):
            return {"sections": []}

    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: AmbiguousGenius(),
    )
    assert service.find_lyrics_record("Stay", require_lyrics=True) is None


def test_artist_only_lookup_does_not_choose_a_genius_track(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": None,
            "artist_name": "Pastel Ghost",
            "lyric_fragment": None,
        },
    )
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        service,
        "search",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Artist-only input must not trigger track fallback")
        ),
    )

    assert service.find_lyrics_record(
        "Pastel Ghost", require_lyrics=True
    ) is None


def test_lrclib_get_lyrics_record_prefers_cache_by_track_id(monkeypatch):
    class Cache:
        def get_lyrics_record(self, track_id):
            assert track_id == "77"
            return {"id": 77, "plainLyrics": "Cached verse"}

    def unexpected_request(*_args, **_kwargs):
        raise AssertionError("LRCLIB should not be called on a cache hit")

    monkeypatch.setattr(lyrics_module.requests, "get", unexpected_request)
    record = LyricsService(cache=Cache()).get_lyrics_record(77)
    assert record["plainLyrics"] == "Cached verse"


def test_lrclib_retry_after_blocks_immediate_follow_up(monkeypatch):
    from types import SimpleNamespace

    response = SimpleNamespace(
        status_code=429,
        headers={"Retry-After": "5"},
    )
    calls = []
    monkeypatch.setattr(
        lyrics_module.requests,
        "get",
        lambda *_args, **_kwargs: calls.append(True) or response,
    )

    service = LyricsService()
    assert service._lrclib_search({"q": "Nightcall"}) == []
    assert service._lrclib_search({"q": "Kavinsky"}) == []
    assert calls == [True]
    assert service._lrclib_retry_at > time.monotonic()


def test_lrclib_get_lyrics_record_shares_retry_after_cooldown(monkeypatch):
    from types import SimpleNamespace

    calls = []
    response = SimpleNamespace(
        status_code=429,
        headers={"Retry-After": "5"},
    )
    monkeypatch.setattr(
        lyrics_module.requests,
        "get",
        lambda url, **_kwargs: calls.append(url) or response,
    )

    service = LyricsService()
    assert service.get_lyrics_record(77) is None
    assert service._lrclib_search({"q": "Nightcall"}) == []

    assert calls == ["https://lrclib.net/api/get/77"]
    assert service._lrclib_retry_at > time.monotonic()


def test_lrclib_get_lyrics_record_observes_cancellation_before_dispatch(
    monkeypatch,
):
    import threading

    cancelled = threading.Event()
    cancelled.set()
    calls = []

    monkeypatch.setattr(
        lyrics_module.requests,
        "get",
        lambda *_args, **_kwargs: calls.append(True),
    )

    assert LyricsService().get_lyrics_record(
        77,
        cancel_event=cancelled,
    ) is None
    assert calls == []


def test_lrclib_get_lyrics_record_uses_shared_concurrency_and_rate_limits(
    monkeypatch,
):
    from types import SimpleNamespace

    service = LyricsService()
    response = SimpleNamespace(
        status_code=200,
        headers={},
        json=lambda: {
            "id": 77,
            "trackName": "Nightcall",
            "artistName": "Kavinsky",
            "plainLyrics": "A verified verse.",
            "syncedLyrics": None,
        },
        raise_for_status=lambda: None,
    )
    semaphore_was_held = []

    def fake_get(url, **_kwargs):
        semaphore_was_held.append(
            not service._lrclib_semaphore.acquire(blocking=False)
        )
        if not semaphore_was_held[-1]:
            service._lrclib_semaphore.release()
        return response

    monkeypatch.setattr(lyrics_module.requests, "get", fake_get)

    record = service.get_lyrics_record(77)

    assert record is not None
    assert semaphore_was_held == [True]
    assert service._lrclib_next_request_at > time.monotonic()


def test_lrclib_retry_after_accepts_http_date(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    from types import SimpleNamespace

    retry_date = format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=10),
        usegmt=True,
    )
    response = SimpleNamespace(
        status_code=503,
        headers={"Retry-After": retry_date},
    )
    monkeypatch.setattr(
        lyrics_module.requests, "get", lambda *_args, **_kwargs: response
    )

    service = LyricsService()
    assert service._lrclib_search({"q": "Nightcall"}) == []
    assert service._lrclib_retry_at > time.monotonic()


def test_lrclib_no_match_logs_a_specific_reason(monkeypatch, caplog):
    import logging

    service = LyricsService()
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        service,
        "search",
        lambda *_args, **_kwargs: {"candidates": []},
    )
    with caplog.at_level(logging.INFO, logger="services.lyrics_service"):
        assert service.find_lyrics_record("Nightcall Kavinsky", require_lyrics=True) is None

    assert "[LRCLIB][LOOKUP][NO_MATCH]" in caplog.text
    assert "reason=no_search_results" in caplog.text

def test_genius_candidate_metadata_is_cleaned_before_lrclib_fallbacks(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": None,
            "artist_name": None,
            "lyric_fragment": "убей меня выкинь тело",
        },
    )
    calls = []
    record = {
        "id": 991,
        "trackName": "Песня",
        "artistName": "Исполнитель",
        "plainLyrics": "Убей меня, выкинь тело — это проверенная строка.",
        "syncedLyrics": None,
        "instrumental": False,
    }

    def fake_lrclib_search(params, **_kwargs):
        calls.append(params)
        return [record] if params == {"q": "Песня Исполнитель"} else []

    monkeypatch.setattr(service, "_lrclib_search", fake_lrclib_search)

    found = service.find_lyrics_record(
        "убей меня выкинь тело",
        require_lyrics=True,
        genius_result={
            "candidates": [{
                "title": "Песня (feat. Гость) [Deluxe Edition]",
                "artist": "Исполнитель [Prod. by Producer]",
            }]
        },
    )

    assert found is not None
    assert found["id"] == 991
    assert calls == [
        {"track_name": "Песня", "artist_name": "Исполнитель"},
        {"track_name": "Песня"},
        {"q": "Песня Исполнитель"},
    ]


def test_genius_metadata_cleaner_preserves_meaningful_parenthetical_text():
    assert lyrics_module._clean_genius_metadata(
        "Песня (feat. Гость) [Prod. by Producer]"
    ) == "Песня"
    assert lyrics_module._clean_genius_metadata(
        "Песня (Acoustic Version)"
    ) == "Песня"
    assert lyrics_module._clean_genius_metadata(
        "Песня (Из фильма)"
    ) == "Песня (Из фильма)"

def test_lrclib_lyric_match_tolerates_one_inserted_heard_word():
    query_words = lyrics_module._significant_lyric_words(
        "будь котом дай мне пойдем"
    )
    lyric_words = lyrics_module._significant_lyric_words(
        "будь котом ну дай мне пойдем"
    )

    assert lyrics_module._find_contiguous_lyric_match(
        query_words, lyric_words
    ) is not None


def test_lrclib_lyric_match_tolerates_russian_inflection():
    query_words = lyrics_module._significant_lyric_words(
        "соседи слышат стоны приколу"
    )
    lyric_words = lyrics_module._significant_lyric_words(
        "соседи слышали стоны приколу"
    )

    assert lyrics_module._find_contiguous_lyric_match(
        query_words, lyric_words
    ) is not None

def test_explicit_artist_track_query_is_split_without_groq(monkeypatch):
    def unexpected_groq_call(*_args, **_kwargs):
        raise AssertionError("Explicit artist/title syntax must bypass Groq")

    monkeypatch.setattr(
        lyrics_module,
        "chat_completion",
        unexpected_groq_call,
    )
    service = LyricsService(client=object())

    assert service._parse_song_query("КлоуКома - Секс по-питерски") == {
        "track_name": "Секс по-питерски",
        "artist_name": "КлоуКома",
        "lyric_fragment": None,
    }
    assert service._parse_song_query("cornerprod — Change") == {
        "track_name": "Change",
        "artist_name": "cornerprod",
        "lyric_fragment": None,
    }


def test_explicit_artist_track_parser_preserves_hyphens_inside_title():
    service = LyricsService()

    assert service._parse_song_query(
        "Artist Name - Track-Name (Live)"
    ) == {
        "track_name": "Track-Name (Live)",
        "artist_name": "Artist Name",
        "lyric_fragment": None,
    }


def test_unspaced_hyphen_is_not_treated_as_artist_track_separator():
    service = LyricsService()

    assert service._parse_song_query("Track-Name") == {
        "track_name": "Track-Name",
        "artist_name": None,
        "lyric_fragment": None,
    }


def test_groq_empty_classification_falls_back_to_lyric_fragment(monkeypatch):
    monkeypatch.setattr(
        lyrics_module,
        "chat_completion",
        lambda *_args, **_kwargs: SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content=(
                    '{"track_name":null,"artist_name":null,'
                    '"lyric_fragment":null}'
                )
            ))]
        ),
    )
    service = LyricsService(client=object())

    terms = service._parse_song_query(
        "будь котом будь котом дай мне пойдем"
    )

    assert terms == {
        "track_name": None,
        "artist_name": None,
        "lyric_fragment": "будь котом будь котом дай мне пойдем",
    }


def test_groq_empty_classification_keeps_short_title_query(monkeypatch):
    monkeypatch.setattr(
        lyrics_module,
        "chat_completion",
        lambda *_args, **_kwargs: SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content=(
                    '{"track_name":null,"artist_name":null,'
                    '"lyric_fragment":null}'
                )
            ))]
        ),
    )
    service = LyricsService(client=object())

    terms = service._parse_song_query("Время и Стекло")

    assert terms == {
        "track_name": "Время и Стекло",
        "artist_name": None,
        "lyric_fragment": None,
    }


def test_empty_groq_fields_trigger_same_genius_pipeline_for_lyrics(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        lyrics_module,
        "chat_completion",
        lambda *_args, **_kwargs: SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content=(
                    '{"track_name":null,"artist_name":null,'
                    '"lyric_fragment":null}'
                )
            ))]
        ),
    )

    service = LyricsService(client=object())
    raw_query = "будь котом будь котом дай мне пойдем"
    genius_queries = []
    lrclib_queries = []
    record = {
        "id": 18283493,
        "trackName": "Буду твоим пёсиком",
        "artistName": "ПОШЛАЯ МОЛЛИ",
        "plainLyrics": "Будь котом, будь котом, дай мне пойдем.",
        "syncedLyrics": None,
        "instrumental": False,
    }

    def fake_genius_search(query, cancel_event=None, **_kwargs):
        genius_queries.append(query)
        return {
            "candidates": [{
                "title": "Буду твоим пёсиком",
                "artist": "ПОШЛАЯ МОЛЛИ",
            }]
        }

    def fake_lrclib_search(params, cancel_event=None):
        lrclib_queries.append(params)
        if params == {
            "track_name": "Буду твоим пёсиком",
            "artist_name": "ПОШЛАЯ МОЛЛИ",
        }:
            return [record]
        return []

    monkeypatch.setattr(service, "search", fake_genius_search)
    monkeypatch.setattr(service, "_lrclib_search", fake_lrclib_search)

    found = service.find_lyrics_record(raw_query, require_lyrics=True)

    assert found is not None
    assert found["id"] == 18283493
    assert genius_queries == [raw_query]
    assert lrclib_queries[0] == {
        "track_name": "Буду твоим пёсиком",
        "artist_name": "ПОШЛАЯ МОЛЛИ",
    }

def test_genius_verification_preserves_the_verified_lyric_payload():
    candidate = {
        "artist": "Исполнитель",
        "title": "Проверенная песня",
        "url": "https://genius.com/example",
    }

    verified = LyricsService()._verify_lyric_candidates(
        FakeGenius(),
        [candidate],
        ["убей меня выкинь тело"],
    )

    assert len(verified) == 1
    assert verified[0]["_verified_lyrics"] == (
        "Убей меня, выкинь тело — проверенная строка из песни."
    )
    assert verified[0]["_verified_clues"] == ["убей меня выкинь тело"]


def test_verified_genius_lyrics_are_used_when_lrclib_has_no_match(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": None,
            "artist_name": None,
            "lyric_fragment": "убей меня выкинь тело",
        },
    )
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])
    lyrics = "Убей меня, выкинь тело — проверенная строка из песни."

    found = service.find_lyrics_record(
        "убей меня выкинь тело",
        require_lyrics=True,
        genius_result={
            "candidates": [{
                "artist": "Исполнитель",
                "title": "Проверенная песня",
                "url": "https://genius.com/example",
                "_verified_lyrics": lyrics,
                "_verified_clues": ["убей меня выкинь тело"],
            }]
        },
    )

    assert found is not None
    assert found["id"].startswith("g")
    assert found["provider"] == "GENIUS"
    assert found["trackName"] == "Проверенная песня"
    assert found["artistName"] == "Исполнитель"
    assert found["plainLyrics"] == lyrics
    assert found["source_url"] == "https://genius.com/example"


def test_unverified_or_nonmatching_genius_lyrics_are_never_returned(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": None,
            "artist_name": None,
            "lyric_fragment": "убей меня выкинь тело",
        },
    )
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])

    for candidate in (
        {
            "artist": "Исполнитель",
            "title": "Без проверки",
            "url": "https://genius.com/unverified",
        },
        {
            "artist": "Исполнитель",
            "title": "Чужая песня",
            "url": "https://genius.com/nonmatching",
            "_verified_lyrics": "Совсем другие слова в этой песне.",
            "_verified_clues": ["другая строка"],
        },
    ):
        assert service.find_lyrics_record(
            "убей меня выкинь тело",
            require_lyrics=True,
            genius_result={"candidates": [candidate]},
        ) is None


def test_genius_fallback_is_restored_from_shared_cache(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")

    class LyricsCache:
        def __init__(self):
            self.records = {}

        def set_lyrics_record(self, track_id, record):
            self.records[str(track_id)] = dict(record)

        def get_lyrics_record(self, track_id):
            return self.records.get(str(track_id))

    cache = LyricsCache()
    service = LyricsService(cache=cache)
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": None,
            "artist_name": None,
            "lyric_fragment": "убей меня выкинь тело",
        },
    )
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])
    lyrics = "Убей меня, выкинь тело — проверенная строка из песни."

    found = service.find_lyrics_record(
        "убей меня выкинь тело",
        require_lyrics=True,
        genius_result={
            "candidates": [{
                "artist": "Исполнитель",
                "title": "Проверенная песня",
                "url": "https://genius.com/example",
                "_verified_lyrics": lyrics,
            }]
        },
    )

    assert found is not None
    restored = service.get_lyrics_record(found["id"])
    assert restored is not None
    assert restored["provider"] == "GENIUS"
    assert restored["plainLyrics"] == lyrics
    assert restored["source_url"] == "https://genius.com/example"


def test_title_only_lrclib_ranking_uses_only_title_similarity(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "Nightcall",
            "artist_name": None,
            "lyric_fragment": None,
        },
    )
    records = [
        {"id": 1, "trackName": "Nightcall", "artistName": "Kavinsky"},
        {"id": 2, "trackName": "Night Call", "artistName": "Another Artist"},
    ]
    monkeypatch.setattr(
        service, "_lrclib_search",
        lambda params, **_kwargs: records if params == {"track_name": "Nightcall"} else [],
    )

    found = service.find_lyrics_record("Nightcall")

    assert found is not None
    assert found["id"] == 1


def test_artist_only_lrclib_ranking_uses_only_artist_similarity(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": None,
            "artist_name": "Kavinsky",
            "lyric_fragment": None,
        },
    )
    records = [
        {"id": 1, "trackName": "Track A", "artistName": "Kavinsky"},
        {"id": 2, "trackName": "Track B", "artistName": "Kavinski"},
    ]
    monkeypatch.setattr(
        service, "_lrclib_search",
        lambda params, **_kwargs: records if params == {"q": "Kavinsky"} else [],
    )

    found = service.find_lyrics_record("Kavinsky")

    assert found is not None
    assert found["id"] == 1


def test_title_only_lrclib_lookup_still_rejects_genuinely_ambiguous_results(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "Nightcall",
            "artist_name": None,
            "lyric_fragment": None,
        },
    )
    records = [
        {"id": 1, "trackName": "Nightcall", "artistName": "Artist One"},
        {"id": 2, "trackName": "Nightcall", "artistName": "Artist Two"},
    ]
    monkeypatch.setattr(
        service, "_lrclib_search",
        lambda params, **_kwargs: records if params == {"track_name": "Nightcall"} else [],
    )

    assert service.find_lyrics_record("Nightcall") is None


def test_two_word_lyric_match_requires_exact_contiguous_words():
    service = LyricsService()

    assert service._has_lyric_match(
        "горький вкус",
        "И снова горький вкус остался на губах.",
    )
    assert not service._has_lyric_match(
        "горький вкус",
        "И снова горький сладкий вкус остался на губах.",
    )


def test_two_word_fragment_uses_genius_lyric_search_and_verified_fallback(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": None,
            "artist_name": None,
            "lyric_fragment": "горький вкус",
        },
    )
    monkeypatch.setattr(
        service,
        "_extract_lyric_queries",
        lambda query: [query],
    )
    monkeypatch.setattr(
        service,
        "_lrclib_search",
        lambda *_args, **_kwargs: [],
    )

    class FakeGenius:
        def search_lyrics(self, query, per_page=10):
            assert query == "горький вкус"
            return {
                "sections": [{
                    "hits": [{
                        "result": {
                            "title": "Горький вкус",
                            "primary_artist": {"name": "Исполнитель"},
                            "url": "https://genius.com/example",
                        }
                    }]
                }]
            }

        def search_song(self, title, artist):
            assert title == "Горький вкус"
            assert artist == "Исполнитель"
            return SimpleNamespace(
                lyrics="И снова горький вкус остался на губах."
            )

        def search_songs(self, *_args, **_kwargs):
            raise AssertionError(
                "A two-word lyric fragment must not use title search"
            )

    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: FakeGenius(),
    )

    found = service.find_lyrics_record(
        "горький вкус",
        require_lyrics=True,
    )

    assert found is not None
    assert found["provider"] == "GENIUS"
    assert found["trackName"] == "Горький вкус"
    assert found["plainLyrics"] == "И снова горький вкус остался на губах."

def test_genius_search_closes_its_requests_session(monkeypatch):
    from unittest.mock import Mock

    fake_genius = FakeGenius()
    fake_genius._session = Mock()
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: fake_genius,
    )

    LyricsService().search("Моя песня")

    fake_genius._session.close.assert_called_once_with()

def test_find_lyrics_record_closes_genius_sessions_used_for_title_fallback(monkeypatch):
    from unittest.mock import Mock

    sessions = []

    class SearchableGenius(FakeGenius):
        def __init__(self, *_args, **_kwargs):
            super().__init__()
            self._session = Mock()
            sessions.append(self._session)

        def search_songs(self, *_args, **_kwargs):
            return {
                "sections": [{
                    "hits": [{
                        "result": {
                            "title": "Моя песня",
                            "primary_artist": {"name": "Исполнитель"},
                            "url": "https://genius.com/example-song",
                        }
                    }]
                }]
            }

        def search_song(self, _title, _artist):
            class Song:
                lyrics = "Проверенный текст песни для тестирования закрытия сессии."
            return Song()

    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        SearchableGenius,
    )
    service = LyricsService()
    service._lrclib_search = lambda *_args, **_kwargs: []

    result = service.find_lyrics_record("Моя песня", require_lyrics=True)

    assert result is not None
    assert len(sessions) >= 2
    for session in sessions:
        session.close.assert_called_once_with()

def test_genius_title_fallback_matches_combined_title_and_artist(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "change cornerprod",
            "artist_name": None,
            "lyric_fragment": None,
        },
    )
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        service,
        "search",
        lambda *_args, **_kwargs: {
            "candidates": [{
                "artist": "cornerprod",
                "title": "Change",
                "url": "https://genius.com/cornerprod-change",
            }]
        },
    )

    song = SimpleNamespace(
        lyrics="Verified lyrics for the underground track."
    )
    genius = SimpleNamespace(
        search_song=Mock(return_value=song),
        _session=Mock(),
    )
    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: genius,
    )

    found = service.find_lyrics_record(
        "change cornerprod",
        require_lyrics=True,
    )

    assert found is not None
    assert found["provider"] == "GENIUS"
    assert found["trackName"] == "Change"
    assert found["artistName"] == "cornerprod"
    assert found["plainLyrics"] == song.lyrics
    genius.search_song.assert_called_once_with("Change", "cornerprod")
    genius._session.close.assert_called_once_with()


def test_genius_title_fallback_rejects_artist_only_token_match(monkeypatch, caplog):
    import logging

    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "change cornerprod",
            "artist_name": None,
            "lyric_fragment": None,
        },
    )
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        service,
        "search",
        lambda *_args, **_kwargs: {
            "candidates": [{
                "artist": "Taylor Swift",
                "title": "Change",
                "url": "https://genius.com/taylor-swift-change",
            }]
        },
    )

    with caplog.at_level(logging.INFO, logger="services.lyrics_service"):
        found = service.find_lyrics_record(
            "change cornerprod",
            require_lyrics=True,
        )

    assert found is None
    assert "reason=genius_candidates_rejected" in caplog.text
    assert "genius_candidates=1" in caplog.text


def test_lrclib_duplicate_releases_choose_the_most_complete_lyrics(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "mimimamamu",
            "artist_name": None,
            "lyric_fragment": None,
        },
    )
    records = [
        {
            "id": 101,
            "trackName": "mimimamamu",
            "artistName": "Artist A",
            "plainLyrics": "Short version.",
        },
        {
            "id": 202,
            "trackName": "Mimimamamu",
            "artistName": "Artist A",
            "plainLyrics": "Full version.\nSecond line.\nThird line.",
        },
    ]
    monkeypatch.setattr(
        service,
        "_lrclib_search",
        lambda *_args, **_kwargs: records,
    )

    found = service.find_lyrics_record("mimimamamu", require_lyrics=True)

    assert found is not None
    assert found["id"] == 202
    assert found["plainLyrics"] == records[1]["plainLyrics"]


def test_genius_duplicate_releases_do_not_trigger_ambiguous_fallback(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "mimimamamu",
            "artist_name": None,
            "lyric_fragment": None,
        },
    )
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        service,
        "search",
        lambda *_args, **_kwargs: {
            "candidates": [
                {
                    "artist": "Artist A",
                    "title": "mimimamamu",
                    "url": "https://genius.com/artist-a-mimimamamu",
                },
                {
                    "artist": "Artist A",
                    "title": "Mimimamamu",
                    "url": "https://genius.com/artist-a-mimimamamu-album",
                },
            ]
        },
    )
    genius = SimpleNamespace(
        search_song=Mock(return_value=SimpleNamespace(
            lyrics="Complete verified lyrics for mimimamamu."
        )),
        _session=Mock(),
    )
    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        lambda *_args, **_kwargs: genius,
    )

    found = service.find_lyrics_record("mimimamamu", require_lyrics=True)

    assert found is not None
    assert found["provider"] == "GENIUS"
    assert found["artistName"] == "Artist A"
    genius.search_song.assert_called_once_with("mimimamamu", "Artist A")
    genius._session.close.assert_called_once_with()


def test_find_lyrics_candidates_returns_distinct_artists_for_same_title(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "mimimamamu",
            "artist_name": None,
            "lyric_fragment": None,
        },
    )
    monkeypatch.setattr(
        service,
        "_lrclib_search",
        lambda *_args, **_kwargs: [
            {
                "id": 301,
                "trackName": "mimimamamu",
                "artistName": "Artist A",
                "plainLyrics": "Lyrics by artist A.",
            },
            {
                "id": 302,
                "trackName": "Mimimamamu",
                "artistName": "Artist B",
                "plainLyrics": "Lyrics by artist B.",
            },
        ],
    )

    candidates = service.find_lyrics_candidates("mimimamamu", limit=5)

    assert [(artist, title) for artist, title, _source, _record in candidates] == [
        ("Artist A", "mimimamamu"),
        ("Artist B", "Mimimamamu"),
    ]
    assert all(source == "LRCLIB" for _artist, _title, source, _record in candidates)
    assert all(record["plainLyrics"] for _artist, _title, _source, record in candidates)


def test_find_lyrics_candidates_can_resolve_distinct_genius_artists(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        service,
        "search",
        lambda *_args, **_kwargs: {
            "candidates": [
                {
                    "artist": "Artist A",
                    "title": "mimimamamu",
                    "url": "https://genius.com/artist-a-mimimamamu",
                },
                {
                    "artist": "Artist B",
                    "title": "mimimamamu",
                    "url": "https://genius.com/artist-b-mimimamamu",
                },
            ]
        },
    )

    class FakeGenius:
        def __init__(self, *_args, **_kwargs):
            self._session = SimpleNamespace(close=lambda: None)

        def search_song(self, title, artist):
            return SimpleNamespace(lyrics=f"Verified lyrics for {artist}.")

    monkeypatch.setattr(
        lyrics_module.lyricsgenius,
        "Genius",
        FakeGenius,
    )

    candidates = service.find_lyrics_candidates("mimimamamu")

    assert [(artist, title, source) for artist, title, source, _record in candidates] == [
        ("Artist A", "mimimamamu", "GENIUS"),
        ("Artist B", "mimimamamu", "GENIUS"),
    ]
    assert all(record["plainLyrics"] for *_prefix, record in candidates)


def test_genius_same_title_by_different_artists_remains_ambiguous(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "mimimamamu",
            "artist_name": None,
            "lyric_fragment": None,
        },
    )
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        service,
        "search",
        lambda *_args, **_kwargs: {
            "candidates": [
                {"artist": "Artist A", "title": "mimimamamu"},
                {"artist": "Artist B", "title": "mimimamamu"},
            ]
        },
    )

    assert service.find_lyrics_record(
        "mimimamamu",
        require_lyrics=True,
    ) is None


def test_lyric_match_score_accepts_phonetic_asr_spelling():
    """Accept a common Cyrillic ASR spelling of a Latin artist name."""
    from services.lyrics_service import _lyric_match_score

    assert _lyric_match_score("стафар", "Snapfire") >= 0.60
    assert _lyric_match_score(
        "удалю доту чтобы не видеть стафар",
        "удалю доту чтобы не видеть Snapfire",
    ) >= 0.80


def test_lyric_match_score_rejects_weak_keyword_overlap():
    """Reject candidates that share too few significant lyric words."""
    from services.lyrics_service import _lyric_match_score

    assert _lyric_match_score(
        "удалю доту чтобы не видеть стафар",
        "сегодня хороший день и новая песня",
    ) < 0.60


def test_genius_candidate_keeps_medium_confidence_for_user_selection():
    """Keep a fuzzy but plausible lyric match available without auto-selecting it."""
    class FakeGenius:
        def search_song(self, title, artist):
            return SimpleNamespace(lyrics="Snapfire")

    candidate = {"artist": "Artist", "title": "Song", "url": ""}
    verified = LyricsService()._verify_lyric_candidates(
        FakeGenius(),
        [candidate],
        ["стафар"],
    )

    assert len(verified) == 1
    assert 0.60 <= verified[0]["_match_score"] < 0.80



def test_genius_verification_rejects_oversized_tracklist_lyrics():
    class TracklistGenius:
        def search_song(self, title, artist):
            return SimpleNamespace(
                lyrics=("MiMiMaMaMu Exile STOPBAN DILBLIN\n" * 1200)
            )

    candidate = {
        "artist": "РЗТ",
        "title": "РЗТ — Новинки — 234",
        "url": "https://genius.com/example",
    }
    verified = LyricsService()._verify_lyric_candidates(
        TracklistGenius(),
        [candidate],
        ["mimimamamu exile stopban dilblin"],
    )

    assert verified == []


def test_genius_verification_rejects_compilation_metadata_even_with_short_lyrics():
    class CompilationGenius:
        def search_song(self, title, artist):
            return SimpleNamespace(
                lyrics="MiMiMaMaMu Exile STOPBAN DILBLIN"
            )

    candidate = {
        "artist": "Various Artists",
        "title": "Новинки недели",
        "url": "https://genius.com/example",
    }
    verified = LyricsService()._verify_lyric_candidates(
        CompilationGenius(),
        [candidate],
        ["mimimamamu exile stopban dilblin"],
    )

    assert verified == []


def test_parse_song_query_records_music_classifier_usage(monkeypatch):
    captured = {}

    def fake_chat_completion(_client, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(
                    content='{"track_name": "Song", "artist_name": "Artist", "lyric_fragment": null}'
                )
            )]
        )

    monkeypatch.setattr(lyrics_module, "chat_completion", fake_chat_completion)
    service = LyricsService(client=object())

    service._parse_song_query("помоги найти песню исполнителя")

    assert captured["usage_type"] == "music_classifier"


def test_extract_lyric_queries_records_music_classifier_usage(monkeypatch):
    captured = {}

    def fake_chat_completion(_client, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="узнаваемая строка песни")
            )]
        )

    monkeypatch.setattr(lyrics_module, "chat_completion", fake_chat_completion)
    service = LyricsService(client=object())

    result = service._extract_lyric_queries(
        "пожалуйста найди песню где я помню только эту длинную фразу"
    )

    assert result == ["узнаваемая строка песни"]
    assert captured["usage_type"] == "music_classifier"


def test_find_lyrics_record_skips_classifier_when_cancelled_before_dispatch(
    monkeypatch,
):
    calls = 0

    class CancelAfterParseStarts:
        def is_set(self):
            nonlocal calls
            calls += 1
            # find_lyrics_record and _parse_song_query have both started;
            # cancellation wins immediately before the Groq request.
            return calls >= 3

    def unexpected_chat_completion(*_args, **_kwargs):
        raise AssertionError("Cancelled lookup must not dispatch a Groq request.")

    monkeypatch.setattr(lyrics_module, "chat_completion", unexpected_chat_completion)
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)
    service = LyricsService(client=object())

    result = service.find_lyrics_record(
        "помоги найти песню по этой длинной фразе",
        cancel_event=CancelAfterParseStarts(),
    )

    assert result is None
    assert calls >= 3



def test_significant_lyric_words_preserves_short_numbers():
    assert lyrics_module._significant_lyric_words("ей было 40") == [
        "было",
        "40",
    ]


def test_lyrics_service_instances_share_provider_concurrency_semaphores():
    first = LyricsService()
    second = LyricsService()

    assert first._genius_semaphore is second._genius_semaphore
    assert first._lrclib_semaphore is second._lrclib_semaphore

    genius_acquired = []
    lrclib_acquired = []
    try:
        for _ in range(3):
            assert first._genius_semaphore.acquire(blocking=False)
            genius_acquired.append(True)
        assert not second._genius_semaphore.acquire(blocking=False)

        assert first._lrclib_semaphore.acquire(blocking=False)
        lrclib_acquired.append(True)
        assert not second._lrclib_semaphore.acquire(blocking=False)
    finally:
        for _ in genius_acquired:
            first._genius_semaphore.release()
        for _ in lrclib_acquired:
            first._lrclib_semaphore.release()





def test_find_lyrics_short_fragment_uses_genius_lyric_search(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "я люблю тебя жизнь",
            "artist_name": None,
            "lyric_fragment": None,
        },
    )
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])
    calls = []

    def fake_search(query, **kwargs):
        calls.append(kwargs.get("force_lyric_search", False))
        if kwargs.get("force_lyric_search"):
            return {"candidates": [{
                "title": "Я люблю тебя, жизнь",
                "artist": "Автор",
                "url": "https://genius.com/example",
                "_verified_lyrics": "Я люблю тебя, жизнь, и верю в лучшее.",
            }]}
        return None

    monkeypatch.setattr(service, "search", fake_search)
    record = service.find_lyrics_record("я люблю тебя жизнь", require_lyrics=True)

    assert calls == [False, True]
    assert record is not None
    assert record["provider"] == "GENIUS"
    assert record["trackName"] == "Я люблю тебя, жизнь"
    assert record["_query_terms"]["lyric_fragment"] == "я люблю тебя жизнь"


def test_lrclib_fuzzy_fallback_runs_when_strict_record_is_rejected(monkeypatch):
    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda _query: {
            "track_name": "Nightcall",
            "artist_name": "Kavinsky",
            "lyric_fragment": None,
        },
    )
    strict = [{
        "id": 1, "trackName": "Unrelated Track", "artistName": "Kavinsky",
        "plainLyrics": "Some lyrics", "instrumental": False,
    }]
    fuzzy = [{
        "id": 2, "trackName": "Nightcall", "artistName": "Kavinsky",
        "plainLyrics": "I'm giving you a nightcall", "instrumental": False,
    }]
    calls = []

    def fake_lrclib(params, **_kwargs):
        calls.append(params)
        return strict if "track_name" in params else fuzzy

    monkeypatch.setattr(service, "_lrclib_search", fake_lrclib)
    record = service.find_lyrics_record("Nightcall Kavinsky", require_lyrics=True)

    assert calls == [
        {"track_name": "Nightcall", "artist_name": "Kavinsky"},
        {"q": "Nightcall Kavinsky"},
    ]
    assert record is not None
    assert record["id"] == 2


def test_find_lyrics_candidates_uses_q_fallback_when_strict_score_is_below_threshold(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)
    service = LyricsService()
    strict = [{
        "id": 10, "trackName": "Unrelated Track", "artistName": "Kavinsky",
        "plainLyrics": "Some lyrics", "instrumental": False,
    }]
    fallback = [{
        "id": 11, "trackName": "Nightcall", "artistName": "Kavinsky",
        "plainLyrics": "I'm giving you a nightcall", "instrumental": False,
    }]
    calls = []

    def fake_lrclib(params, **_kwargs):
        calls.append(params)
        return strict if "track_name" in params else fallback

    monkeypatch.setattr(service, "_lrclib_search", fake_lrclib)
    candidates = service.find_lyrics_candidates("Kavinsky - Nightcall")

    assert calls == [
        {"track_name": "Nightcall", "artist_name": "Kavinsky"},
        {"q": "Nightcall Kavinsky"},
    ]
    assert len(candidates) == 1
    assert candidates[0][3]["id"] == 11


def test_get_lyrics_record_invalidates_empty_cached_record_and_fetches_again(monkeypatch):
    from types import SimpleNamespace

    class Cache:
        def __init__(self):
            self.deleted = []
            self.saved = []

        def get_lyrics_record(self, _identity):
            return {"id": 77, "plainLyrics": None, "syncedLyrics": None, "instrumental": True}

        def delete_lyrics_record(self, identity):
            self.deleted.append(identity)

        def set_lyrics_record(self, identity, record):
            self.saved.append((identity, record))

    cache = Cache()
    service = LyricsService(cache=cache)
    response = SimpleNamespace(json=lambda: {
        "id": 77, "trackName": "Nightcall", "artistName": "Kavinsky",
        "plainLyrics": "Verified lyrics", "syncedLyrics": None,
        "instrumental": False,
    })
    monkeypatch.setattr(service, "_lrclib_request", lambda *_args, **_kwargs: response)

    record = service.get_lyrics_record(77)

    assert cache.deleted == ["77"]
    assert record["plainLyrics"] == "Verified lyrics"
    assert len(cache.saved) == 1


def test_lyric_match_score_uses_shared_cyrillic_transliteration():
    assert lyrics_module._lyric_match_score(
        "я люблю тебя",
        "ya lyublyu tebya",
    ) >= 0.90


def test_short_genius_lyric_fallback_is_limited_to_four_words(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    service = LyricsService()
    monkeypatch.setattr(service, "_parse_song_query", lambda _query: {
        "track_name": "one two three four five",
        "artist_name": None,
        "lyric_fragment": None,
    })
    monkeypatch.setattr(service, "_lrclib_search", lambda *_args, **_kwargs: [])
    calls = []
    monkeypatch.setattr(
        service,
        "search",
        lambda *_args, **kwargs: calls.append(kwargs) or {"candidates": []},
    )

    assert service.find_lyrics_record(
        "one two three four five",
        require_lyrics=True,
    ) is None
    assert not any(call.get("force_lyric_search") for call in calls)


def test_result_cache_returns_independent_deep_copies():
    service = LyricsService()
    service._store_cached_result(
        "deep-copy",
        {"candidates": [{"metadata": {"tags": ["original"]}}]},
    )

    first = service._get_cached_result("deep-copy")
    first["candidates"][0]["metadata"]["tags"].append("mutated")

    second = service._get_cached_result("deep-copy")
    assert second["candidates"][0]["metadata"]["tags"] == ["original"]


def test_lrclib_title_only_q_fallback_runs_after_strict_candidates_are_rejected(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)
    service = LyricsService()
    monkeypatch.setattr(service, "_parse_song_query", lambda _query: {
        "track_name": "Nightcall",
        "artist_name": None,
        "lyric_fragment": None,
    })
    strict = [{
        "id": 1,
        "trackName": "Unrelated Track",
        "artistName": "Other Artist",
        "plainLyrics": "Some unrelated lyrics",
        "instrumental": False,
    }]
    fallback = [{
        "id": 2,
        "trackName": "Nightcall",
        "artistName": "Kavinsky",
        "plainLyrics": "I'm giving you a nightcall",
        "instrumental": False,
    }]
    calls = []

    def fake_lrclib(params, **_kwargs):
        calls.append(params)
        return strict if "track_name" in params else fallback

    monkeypatch.setattr(service, "_lrclib_search", fake_lrclib)
    record = service.find_lyrics_record("Nightcall")

    assert calls == [{"track_name": "Nightcall"}, {"q": "Nightcall"}]
    assert record is not None
    assert record["id"] == 2


def test_lrclib_title_only_fallback_cleans_release_annotation(monkeypatch):
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)
    service = LyricsService()
    monkeypatch.setattr(service, "_parse_song_query", lambda _query: {
        "track_name": "Nightcall (Remastered)",
        "artist_name": None,
        "lyric_fragment": None,
    })
    calls = []
    strict = [{
        "id": 1,
        "trackName": "Unrelated Track",
        "artistName": "Other Artist",
        "plainLyrics": "Some lyrics",
        "instrumental": False,
    }]
    cleaned = [{
        "id": 2,
        "trackName": "Nightcall",
        "artistName": "Kavinsky",
        "plainLyrics": "I'm giving you a nightcall",
        "instrumental": False,
    }]

    def fake_lrclib(params, **_kwargs):
        calls.append(params)
        return strict if params.get("q") == "Nightcall (Remastered)" else cleaned

    monkeypatch.setattr(service, "_lrclib_search", fake_lrclib)
    record = service.find_lyrics_record("Nightcall (Remastered)")

    assert calls == [
        {"q": "Nightcall (Remastered)"},
        {"q": "Nightcall"},
    ]
    assert record is not None
    assert record["id"] == 2


def test_genius_verification_stops_after_near_exact_lyric_match():
    class FastMatchGenius:
        def __init__(self):
            self.calls = []

        def search_song(self, title, artist):
            self.calls.append((title, artist))
            return SimpleNamespace(
                lyrics="Я трахал суку ей было сорок, и это точная строка."
            )

    genius = FastMatchGenius()
    candidates = [
        {"artist": "cuteplugg", "title": "Gи4иk", "url": ""},
        {"artist": "Other", "title": "Unneeded", "url": ""},
        {"artist": "Other", "title": "Unneeded 2", "url": ""},
    ]
    verified = LyricsService()._verify_lyric_candidates(
        genius, candidates, ["я трахал суку ей было сорок"]
    )
    assert len(verified) == 1
    assert len(genius.calls) == 1



@pytest.mark.parametrize("query", [
    "Artist – Track",
    "Artist — Track",
    "Artist - Track",
])
def test_parse_song_query_accepts_hyphen_em_dash_and_en_dash(query):
    terms = LyricsService()._parse_song_query(query)
    assert terms["artist_name"] == "Artist"
    assert terms["track_name"] == "Track"
    assert terms["lyric_fragment"] is None


def test_find_lyrics_candidates_parses_en_dash_as_artist_title(monkeypatch):
    service = LyricsService()
    calls = []

    def fake_search(params, *, cancel_event=None):
        calls.append(dict(params))
        return []

    monkeypatch.setattr(service, "_lrclib_search", fake_search)
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)
    assert service.find_lyrics_candidates("Artist – Track") == []
    assert calls[0] == {"track_name": "Track", "artist_name": "Artist"}
