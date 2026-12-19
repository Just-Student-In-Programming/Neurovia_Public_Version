from concurrent.futures import ThreadPoolExecutor
from threading import Event

from services.artist_popular_service import (
    ArtistPopularTracksService,
    PopularArtistResult,
    PopularArtistTrack,
)
from storage.sqlite_music_cache import SQLiteMusicCache


class FakeClient:
    def __init__(self):
        self.search_calls = []
        self.playlist_calls = []

    def search(self, query, filter, limit):
        self.search_calls.append((query, filter, limit))
        self.artist_name = query
        return [
            {
                "browseId": "artist-channel-id",
                "artist": query,
            }
        ]

    def get_artist(self, artist_id):
        assert artist_id == "artist-channel-id"
        return {
            "name": self.artist_name,
            "songs": {
                "browseId": "popular-songs-playlist",
                "results": [],
            },
        }

    def get_playlist(self, browse_id, limit):
        self.playlist_calls.append((browse_id, limit))
        return {
            "tracks": [
                {
                    "title": f"Song {index}",
                    "artists": [{"name": self.artist_name}],
                }
                for index in range(1, 13)
            ]
        }


def test_get_popular_tracks_returns_top_ten_and_caches_result(tmp_path):
    client = FakeClient()
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("Example Artist")
        cached = service.get_popular_tracks("Example Artist")
    finally:
        cache.close()

    assert result == cached
    assert isinstance(result, PopularArtistResult)
    assert result.artist == "Example Artist"
    assert len(result.tracks) == 10
    assert result.tracks[0] == PopularArtistTrack("Song 1", "Example Artist")
    assert result.tracks[-1].title == "Song 10"
    assert client.search_calls == [("Example Artist", "artists", 5)]
    assert client.playlist_calls == [("popular-songs-playlist", 10)]


def test_artist_top_ten_cache_survives_service_and_database_recreation(tmp_path):
    path = tmp_path / "music.sqlite3"
    client = FakeClient()
    first_cache = SQLiteMusicCache(path)
    first_service = ArtistPopularTracksService(
        client_factory=lambda: client,
        cache=first_cache,
    )
    try:
        expected = first_service.get_popular_tracks("Example Artist")
    finally:
        first_cache.close()

    second_cache = SQLiteMusicCache(path)
    second_service = ArtistPopularTracksService(
        client_factory=lambda: client,
        cache=second_cache,
    )
    try:
        actual = second_service.get_popular_tracks("  EXAMPLE   ARTIST ")
    finally:
        second_cache.close()

    assert actual == expected
    assert len(client.search_calls) == 1


def test_get_popular_tracks_rejects_empty_query():
    service = ArtistPopularTracksService(client_factory=lambda: FakeClient())

    try:
        service.get_popular_tracks("   ")
    except ValueError as exc:
        assert "имя исполнителя" in str(exc)
    else:
        raise AssertionError("Expected ValueError for an empty artist query")


def test_get_popular_tracks_reports_missing_artist():
    class EmptyClient(FakeClient):
        def search(self, query, filter, limit):
            return []

    service = ArtistPopularTracksService(client_factory=EmptyClient)

    try:
        service.get_popular_tracks("Unknown")
    except LookupError as exc:
        assert "Unknown" in str(exc)
    else:
        raise AssertionError("Expected LookupError for an unknown artist")


def test_get_popular_tracks_deduplicates_repeated_tracks():
    class DuplicateClient(FakeClient):
        def get_playlist(self, browse_id, limit):
            return {
                "tracks": [
                    {"title": "Same Song", "artists": [{"name": "Example Artist"}]},
                    {"title": "Same Song", "artists": [{"name": "Example Artist"}]},
                    {"title": "Other Song", "artists": [{"name": "Example Artist"}]},
                ]
            }

    service = ArtistPopularTracksService(client_factory=DuplicateClient)
    result = service.get_popular_tracks("Example Artist")

    assert [track.title for track in result.tracks] == ["Same Song", "Other Song"]


def test_concurrent_identical_queries_share_one_provider_lookup():
    entered = Event()
    release = Event()

    class BlockingClient(FakeClient):
        def search(self, query, filter, limit):
            entered.set()
            assert release.wait(timeout=2)
            return super().search(query, filter, limit)

    client = BlockingClient()
    service = ArtistPopularTracksService(client_factory=lambda: client)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(service.get_popular_tracks, "Example Artist")
        assert entered.wait(timeout=2)
        second = executor.submit(service.get_popular_tracks, " EXAMPLE   ARTIST ")
        release.set()
        assert first.result(timeout=3) == second.result(timeout=3)

    assert len(client.search_calls) == 1


def test_zero_cache_ttl_does_not_store_results():
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=0,
        client_factory=lambda: client,
    )

    service.get_popular_tracks("Example Artist")
    service.get_popular_tracks("Example Artist")

    assert len(client.search_calls) == 2
    assert service._cache is None


def test_artist_cache_is_bounded(monkeypatch, tmp_path):
    import services.artist_popular_service as service_module
    import storage.sqlite_music_cache as cache_module

    monkeypatch.setattr(service_module, "MAX_CACHE_ENTRIES", 2)
    clock = [100.0]
    monkeypatch.setattr(cache_module.time, "time", lambda: clock[0])
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: FakeClient(),
        cache=cache,
    )

    try:
        for artist in ("One", "Two", "Three"):
            clock[0] += 1
            service.get_popular_tracks(artist)

        assert cache.get_artist_popular("artist-popular-v2 One", ttl_seconds=60) is None
        assert cache.get_artist_popular("artist-popular-v2 Two", ttl_seconds=60) is not None
        assert cache.get_artist_popular("artist-popular-v2 Three", ttl_seconds=60) is not None
    finally:
        cache.close()


def test_artist_lookup_rejects_unrelated_provider_results():
    class UnrelatedClient(FakeClient):
        def search(self, query, filter, limit):
            self.search_calls.append((query, filter, limit))
            return [
                {"browseId": "wrong-id", "artist": "Бонд с кнопкой"},
                {"browseId": "another-wrong-id", "artist": "Пошлая Молли"},
            ]

    service = ArtistPopularTracksService(client_factory=UnrelatedClient)

    try:
        service.get_popular_tracks("Кишлак")
    except LookupError as exc:
        assert getattr(exc, "reason", None) == "artist_mismatch"
    else:
        raise AssertionError("An unrelated artist must not be returned")


def test_artist_lookup_selects_exact_artist_even_when_not_first():
    class MixedResultsClient(FakeClient):
        def search(self, query, filter, limit):
            self.search_calls.append((query, filter, limit))
            return [
                {"browseId": "wrong-id", "artist": "Бонд с кнопкой"},
                {"browseId": "kishlak-id", "artist": "Кишлак"},
            ]

        def get_artist(self, artist_id):
            assert artist_id == "kishlak-id"
            return {
                "name": "Кишлак",
                "songs": {
                    "browseId": "kishlak-playlist",
                    "results": [
                        {"title": "Схема", "artists": [{"name": "Кишлак"}]}
                    ],
                },
            }

        def get_playlist(self, browse_id, limit):
            return {"tracks": []}

    result = ArtistPopularTracksService(
        client_factory=MixedResultsClient
    ).get_popular_tracks("кишлак")

    assert result.artist == "Кишлак"
    assert result.tracks == (PopularArtistTrack("Схема", "Кишлак"),)


def test_artist_lookup_rejects_profile_mismatch():
    class MismatchedProfileClient(FakeClient):
        def search(self, query, filter, limit):
            return [{"browseId": "kishlak-id", "artist": "Кишлак"}]

        def get_artist(self, artist_id):
            return {
                "name": "Бонд с кнопкой",
                "songs": {"results": [{"title": "Wrong song"}]},
            }

    try:
        ArtistPopularTracksService(
            client_factory=MismatchedProfileClient
        ).get_popular_tracks("Кишлак")
    except LookupError as exc:
        assert getattr(exc, "reason", None) == "artist_profile_mismatch"
    else:
        raise AssertionError("A mismatched artist profile must be rejected")


def test_artist_lookup_filters_tracks_with_explicit_other_artist():
    class WrongTrackClient(FakeClient):
        def get_playlist(self, browse_id, limit):
            return {
                "tracks": [
                    {"title": "Wrong song", "artists": [{"name": "Бонд с кнопкой"}]},
                    {"title": "Correct song", "artists": [{"name": "Example Artist"}]},
                ]
            }

    result = ArtistPopularTracksService(
        client_factory=WrongTrackClient
    ).get_popular_tracks("Example Artist")

    assert result.tracks == (PopularArtistTrack("Correct song", "Example Artist"),)


def test_artist_lookup_normalizes_case_and_punctuation():
    class PunctuatedClient(FakeClient):
        def search(self, query, filter, limit):
            return [{"browseId": "kishlak-id", "artist": "Кишлак"}]

        def get_artist(self, artist_id):
            return {
                "name": "КИШЛАК",
                "songs": {
                    "browseId": "kishlak-playlist",
                    "results": [
                        {"title": "Схема", "artists": [{"name": "Кишлак"}]}
                    ],
                },
            }

        def get_playlist(self, browse_id, limit):
            return {"tracks": []}

    result = ArtistPopularTracksService(
        client_factory=PunctuatedClient
    ).get_popular_tracks("Кишлак!")

    assert result.artist == "КИШЛАК"
    assert result.tracks[0].title == "Схема"


def test_cached_artist_name_mismatch_is_rejected_and_refetched(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    cache.set_artist_popular(
        "artist-popular-v2 Кишлак",
        "Бонд с кнопкой",
        [{"title": "Wrong song", "artist": "Бонд с кнопкой"}],
        ttl_seconds=60,
    )
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("Кишлак")
    finally:
        cache.close()

    assert result.artist == "Кишлак"
    assert result.tracks[0].artist == "Кишлак"
    assert client.search_calls == [("Кишлак", "artists", 5)]


def test_legacy_unversioned_artist_cache_is_ignored(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    cache.set_artist_popular(
        "Кишлак",
        "Кишлак",
        [{"title": "Legacy possibly wrong track", "artist": "Кишлак"}],
        ttl_seconds=60,
    )
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("Кишлак")
    finally:
        cache.close()

    assert result.tracks[0].title == "Song 1"
    assert client.search_calls == [("Кишлак", "artists", 5)]


def test_valid_artist_cache_is_used_without_provider_lookup(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    cache.set_artist_popular(
        "artist-popular-v2 Кишлак",
        "Кишлак",
        [{"title": "Схема", "artist": "Кишлак"}],
        ttl_seconds=60,
    )
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("КИШЛАК")
    finally:
        cache.close()

    assert result.artist == "Кишлак"
    assert result.tracks == (PopularArtistTrack("Схема", "Кишлак"),)
    assert client.search_calls == []



def test_artist_lookup_matches_cyrillic_query_to_latin_catalog_name():
    class LatinCatalogClient(FakeClient):
        def search(self, query, filter, limit):
            self.search_calls.append((query, filter, limit))
            return [
                {"browseId": "kishlak-id", "artist": "Kishlak"},
                {"browseId": "wrong-id", "artist": "Бонд с кнопкой"},
            ]

        def get_artist(self, artist_id):
            assert artist_id == "kishlak-id"
            return {
                "name": "Kishlak",
                "songs": {
                    "browseId": "kishlak-playlist",
                    "results": [
                        {"title": "Схема", "artists": [{"name": "Kishlak"}]}
                    ],
                },
            }

        def get_playlist(self, browse_id, limit):
            return {"tracks": []}

    result = ArtistPopularTracksService(
        client_factory=LatinCatalogClient
    ).get_popular_tracks("Кишлак")

    assert result.artist == "Kishlak"
    assert result.tracks == (PopularArtistTrack("Схема", "Kishlak"),)


def test_artist_cache_matches_cyrillic_and_latin_spellings(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    cache.set_artist_popular(
        "artist-popular-v2 Кишлак",
        "Kishlak",
        [{"title": "Схема", "artist": "Kishlak", "duration_seconds": 225}],
        ttl_seconds=60,
    )
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("КИШЛАК")
    finally:
        cache.close()

    assert result.artist == "Kishlak"
    assert result.tracks == (PopularArtistTrack("Схема", "Kishlak", 225),)
    assert client.search_calls == []


def test_artist_tracks_preserve_duration_and_filter_broken_records():
    class DurationClient(FakeClient):
        def get_playlist(self, browse_id, limit):
            return {
                "tracks": [
                    None,
                    {"title": ""},
                    {"title": "Timed track", "duration": "3:45"},
                    {"title": "No duration", "duration_seconds": 0},
                ]
            }

    result = ArtistPopularTracksService(
        client_factory=DurationClient
    ).get_popular_tracks("Example Artist")
    assert result.tracks == (
        PopularArtistTrack("Timed track", "Example Artist", 225),
        PopularArtistTrack("No duration", "Example Artist", None),
    )


def test_artist_empty_api_response_has_diagnostic_reason():
    class EmptyTracksClient(FakeClient):
        def get_playlist(self, browse_id, limit):
            return {"tracks": []}

        def get_artist(self, artist_id):
            return {"name": "Example Artist", "songs": {"browseId": "playlist", "results": []}}

    try:
        ArtistPopularTracksService(
            client_factory=EmptyTracksClient
        ).get_popular_tracks("Example Artist")
    except LookupError as exc:
        assert getattr(exc, "reason", None) == "empty_api_response"
    else:
        raise AssertionError("Expected empty API response to be reported")
