import sqlite3

from storage.sqlite_music_cache import SQLiteMusicCache


def test_cache_initializes_versioned_schema_and_persists_search_results(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    cache.set_search(
        "combined",
        "Artist Song",
        5,
        [{"title": "Song", "artist": "Artist", "source": "YouTube"}],
    )
    cache.close()

    with sqlite3.connect(path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        rows = connection.execute(
            "SELECT COUNT(*) FROM music_search_cache"
        ).fetchone()[0]

    assert version == 3
    assert rows == 1


def test_search_results_survive_cache_recreation(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    tracks = [{
        "track_id": "video-1",
        "title": "Song",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=video-1",
        "source": "YouTube",
        "view_count": 123,
        "like_count": 12,
        "ranking_score": 0.9,
    }]

    cache.set_search("combined", "Artist Song", 5, tracks)
    assert cache.get_search("combined", "artist song", 5) == tracks
    cache.close()

    reopened = SQLiteMusicCache(path)
    try:
        assert reopened.get_search("combined", "ARTIST SONG", 5) == tracks
    finally:
        reopened.close()


def test_track_metadata_is_persisted_for_reuse(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    track = {
        "track_id": "video-2",
        "title": "Rare Song",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=video-2",
        "source": "YouTube",
        "channel": "Artist - Topic",
        "channel_id": "channel-2",
        "view_count": 42,
        "like_count": 4,
        "upload_date": "20261101",
        "originality_score": 1.0,
    }

    try:
        cache.set_search("combined", "rare song", 5, [track])
        metadata = cache.get_track_metadata(
            "YouTube",
            track_id="video-2",
        )
    finally:
        cache.close()

    assert metadata is not None
    assert metadata["view_count"] == 42
    assert metadata["channel"] == "Artist - Topic"
    assert metadata["channel_id"] == "channel-2"
    assert metadata["originality_score"] == 1.0


def test_cache_stores_query_digest_not_raw_lyric_text(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    private_lyric = "private lyric words that should not be stored"
    try:
        cache.set_search(
            "combined",
            private_lyric,
            5,
            [{
                "title": "Song",
                "artist": "Artist",
                "url": "https://example.com/song",
                "source": "YouTube",
            }],
        )
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        stored_query = connection.execute(
            "SELECT query FROM music_search_cache"
        ).fetchone()[0]

    assert private_lyric not in stored_query
    assert len(stored_query) == 64


def test_cache_expires_search_results(tmp_path, monkeypatch):
    import storage.sqlite_music_cache as module

    now = [1000.0]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_search(
            "combined",
            "Artist Song",
            5,
            [{"title": "Song", "artist": "Artist", "source": "YouTube"}],
            ttl_seconds=5,
        )
        assert cache.get_search("combined", "Artist Song", 5) is not None

        now[0] = 1006.0
        assert cache.get_search("combined", "Artist Song", 5) is None
    finally:
        cache.close()


def test_track_metadata_expires_and_is_deleted(tmp_path, monkeypatch):
    import storage.sqlite_music_cache as module

    now = [10_000.0]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    track = {
        "track_id": "old-track",
        "title": "Old Song",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=old-track",
        "source": "YouTube",
        "view_count": 10,
    }

    try:
        cache.set_search("combined", "old song", 5, [track])
        now[0] += 8 * 24 * 60 * 60
        assert cache.get_track_metadata(
            "YouTube",
            track_id="old-track",
        ) is None
        with sqlite3.connect(path) as connection:
            count_before_maintenance = connection.execute(
                "SELECT COUNT(*) FROM music_track_metadata"
            ).fetchone()[0]
        assert count_before_maintenance == 1
        assert cache.maintenance() is True
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM music_track_metadata"
        ).fetchone()[0]
    assert count == 0


def test_track_catalog_is_bounded_to_configured_record_count(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path, max_track_records=2)
    tracks = [
        {
            "track_id": f"video-{index}",
            "title": f"Song {index}",
            "artist": "Artist",
            "url": f"https://youtube.com/watch?v={index}",
            "source": "YouTube",
        }
        for index in range(3)
    ]

    try:
        cache.set_search("combined", "artist songs", 5, tracks)
        # Record-count and database-size pruning now run in explicit maintenance,
        # not on the latency-sensitive search write path.
        cache.maintenance()
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM music_track_metadata"
        ).fetchone()[0]
    assert count <= 2


def test_in_memory_lru_never_exceeds_its_byte_budget(tmp_path):
    cache = SQLiteMusicCache(
        tmp_path / "music.sqlite3",
        max_memory_bytes=1024,
    )
    try:
        for index in range(5):
            cache.set_search(
                "combined",
                f"artist song {index}",
                5,
                [{
                    "title": "Song " + ("x" * 400),
                    "artist": "Artist",
                    "url": f"https://example.com/{index}",
                    "source": "YouTube",
                }],
            )
        assert cache._memory_size <= cache.max_memory_bytes
    finally:
        cache.close()


def test_artist_top_ten_cache_persists_with_normalized_query_and_ttl(tmp_path, monkeypatch):
    import storage.sqlite_music_cache as module

    now = [20_000.0]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    try:
        cache.set_artist_popular(
            "  Ёлка   ",
            "Ёлка",
            [
                {"title": "Город обмана", "artist": "Ёлка"},
                {"title": "Прованс", "artist": "Ёлка"},
            ],
            ttl_seconds=10,
        )
        cached = cache.get_artist_popular("ёлка")
        assert cached == {
            "artist": "Ёлка",
            "tracks": [
                {"title": "Город обмана", "artist": "Ёлка"},
                {"title": "Прованс", "artist": "Ёлка"},
            ],
        }
        cache.close()

        reopened = SQLiteMusicCache(path)
        try:
            assert reopened.get_artist_popular("ЁЛКА") == cached
            now[0] += 11
            assert reopened.get_artist_popular("ёлка") is None
        finally:
            reopened.close()
    finally:
        # close() is idempotent for the in-memory portion.
        cache.close()


def test_artist_top_ten_cache_persists_known_track_duration(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_artist_popular(
            "Artist",
            "Artist",
            [
                {
                    "title": "Timed Song",
                    "artist": "Artist",
                    "duration_seconds": 225,
                }
            ],
        )
        assert cache.get_artist_popular("artist") == {
            "artist": "Artist",
            "tracks": [
                {
                    "title": "Timed Song",
                    "artist": "Artist",
                    "duration_seconds": 225,
                }
            ],
        }
    finally:
        cache.close()


def test_artist_top_ten_cache_is_bounded_to_configured_artist_count(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    try:
        for index in range(4):
            cache.set_artist_popular(
                f"Artist {index}",
                f"Artist {index}",
                [{"title": f"Song {index}", "artist": f"Artist {index}"}],
                max_artists=2,
            )
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM artist_popular_cache"
        ).fetchone()[0]
    assert count <= 2


def test_schema_v1_migrates_to_v3_without_losing_search_cache(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    cache.set_search(
        "combined",
        "Artist Song",
        5,
        [{"title": "Song", "artist": "Artist", "source": "YouTube"}],
    )
    cache.close()

    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE artist_popular_cache")
        connection.execute("PRAGMA user_version=1")
        connection.commit()

    migrated = SQLiteMusicCache(path)
    try:
        assert migrated.get_search("combined", "Artist Song", 5) == [
            {"title": "Song", "artist": "Artist", "source": "YouTube"}
        ]
        migrated.set_artist_popular(
            "Artist",
            "Artist",
            [{"title": "Song", "artist": "Artist"}],
        )
        assert migrated.get_artist_popular("artist") is not None
    finally:
        migrated.close()

    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3


def test_existing_schema_v2_is_opened_without_losing_top_ten_cache(tmp_path):
    path = tmp_path / "music.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE artist_popular_cache (
                normalized_artist TEXT PRIMARY KEY,
                artist TEXT NOT NULL,
                tracks_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO artist_popular_cache (
                normalized_artist, artist, tracks_json, created_at, expires_at
            ) VALUES ('artist', 'Artist', '[]', 1, 9999999999)
            """
        )
        connection.execute("PRAGMA user_version=2")
        connection.commit()

    cache = SQLiteMusicCache(path)
    try:
        assert cache.get_search("combined", "missing", 5) is None
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
        assert connection.execute(
            "SELECT artist FROM artist_popular_cache WHERE normalized_artist='artist'"
        ).fetchone()[0] == "Artist"

def test_unknown_future_schema_version_is_rejected(tmp_path):
    path = tmp_path / "music.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version=4")
        connection.commit()

    try:
        SQLiteMusicCache(path)
    except RuntimeError as exc:
        assert str(exc) == "Unsupported music cache schema version: 4"
    else:
        raise AssertionError("A future schema version must be rejected")


def test_lrclib_lyrics_are_persisted_and_retrieved_by_track_id_with_ttl(tmp_path, monkeypatch):
    import storage.sqlite_music_cache as module

    now = [50_000.0]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    record = {
        "id": 123,
        "trackName": "Nightcall",
        "artistName": "Kavinsky",
        "plainLyrics": "First verse\\n\\nChorus",
        "syncedLyrics": None,
        "instrumental": False,
    }

    try:
        cache.set_lyrics_record(123, record, ttl_seconds=10)
        assert cache.get_lyrics_record("123") == {
            **record,
            "track_id": "123",
            "source": "LRCLIB",
        }
        cache.close()

        reopened = SQLiteMusicCache(path)
        try:
            assert reopened.get_lyrics_record(123)["plainLyrics"] == "First verse\\n\\nChorus"
            now[0] += 11
            assert reopened.get_lyrics_record(123) is None
        finally:
            reopened.close()
    finally:
        cache.close()


def test_genius_lyrics_keep_provider_identity_in_shared_cache(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    record = {
        "id": "g123",
        "trackName": "Verified Song",
        "artistName": "Artist",
        "plainLyrics": "Verified verse",
        "provider": "GENIUS",
        "source_url": "https://genius.com/example",
    }

    try:
        cache.set_lyrics_record("g123", record)
        cached = cache.get_lyrics_record("g123")
        assert cached["provider"] == "GENIUS"
        assert cached["source"] == "GENIUS"
        assert cached["source_url"] == "https://genius.com/example"
    finally:
        cache.close()


def test_lrclib_lyrics_do_not_pollute_video_track_metadata(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_lyrics_record(
            321,
            {
                "id": 321,
                "trackName": "Song",
                "artistName": "Artist",
                "plainLyrics": "Verse",
            },
        )
        assert cache.get_track_metadata("LRCLIB", track_id="321") is None
    finally:
        cache.close()




def test_get_search_rejects_non_dict_items_in_cached_payload(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    try:
        cache.set_search("combined", "Artist Song", 5, [{"title": "Song"}])
        key = cache._key("combined", "Artist Song", 5)
        cache._memory.clear()
        cache._memory_size = 0
        with sqlite3.connect(path) as connection:
            connection.execute(
                "UPDATE music_search_cache SET payload = ? WHERE cache_key = ?",
                ('["corrupt-item"]', key),
            )
            connection.commit()
        assert cache.get_search("combined", "Artist Song", 5) is None
    finally:
        cache.close()


def test_genius_lyrics_record_does_not_create_track_metadata(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_lyrics_record(
            "g123",
            {
                "id": "g123",
                "provider": "GENIUS",
                "trackName": "Song",
                "artistName": "Artist",
                "plainLyrics": "Verse",
            },
        )

        assert cache.get_lyrics_record("g123")["provider"] == "GENIUS"
        with sqlite3.connect(cache.path) as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM music_track_metadata"
            ).fetchone()[0]
        assert count == 0
    finally:
        cache.close()


def test_delete_lyrics_record_invalidates_memory_and_sqlite(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_lyrics_record("123", {"id": 123, "plainLyrics": "Verse"})
        assert cache.get_lyrics_record("123") is not None
        cache.delete_lyrics_record("123")
        assert cache.get_lyrics_record("123") is None
    finally:
        cache.close()


def test_upsert_tracks_skips_genius_and_entries_without_identity(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_search(
            "combined",
            "query",
            5,
            [
                {
                    "source": "GENIUS",
                    "track_id": "genius-id",
                    "url": "https://genius.com/song",
                    "title": "Song",
                    "artist": "Artist",
                },
                {
                    "source": "YouTube",
                    "title": "Missing identity",
                    "artist": "Artist",
                },
            ],
        )
        with sqlite3.connect(cache.path) as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM music_track_metadata"
            ).fetchone()[0]
        assert count == 0
    finally:
        cache.close()


def test_schema_v2_migration_removes_legacy_empty_genius_metadata(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    cache.close()

    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            INSERT INTO music_track_metadata (
                track_key, provider, title, artist, updated_at
            ) VALUES ('legacy-genius', 'GENIUS', 'Без названия', '', 1)
            """
        )
        connection.execute("PRAGMA user_version=2")
        connection.commit()

    migrated = SQLiteMusicCache(path)
    migrated.close()

    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM music_track_metadata WHERE track_key='legacy-genius'"
        ).fetchone()[0] == 0
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3


def test_search_write_does_not_run_expensive_pruning(tmp_path, monkeypatch):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")

    def fail_if_pruned(*_args, **_kwargs):
        raise AssertionError("pruning must not run in set_search")

    monkeypatch.setattr(cache, "_prune", fail_if_pruned)
    try:
        cache.set_search(
            "combined",
            "Artist Song",
            5,
            [{"title": "Song", "artist": "Artist", "source": "YouTube"}],
        )
        assert cache.get_search("combined", "Artist Song", 5) is not None
    finally:
        cache.close()


def test_expired_search_entries_are_removed_by_maintenance(tmp_path, monkeypatch):
    import storage.sqlite_music_cache as module

    now = [1_000.0]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    try:
        cache.set_search(
            "combined",
            "Artist Song",
            5,
            [{"title": "Song", "artist": "Artist", "source": "YouTube"}],
            ttl_seconds=5,
        )
        now[0] = 1_006.0
        assert cache.get_search("combined", "Artist Song", 5) is None

        with sqlite3.connect(path) as connection:
            before = connection.execute(
                "SELECT COUNT(*) FROM music_search_cache"
            ).fetchone()[0]
        assert before == 1

        assert cache.maintenance() is True

        with sqlite3.connect(path) as connection:
            after = connection.execute(
                "SELECT COUNT(*) FROM music_search_cache"
            ).fetchone()[0]
        assert after == 0
    finally:
        cache.close()


def test_empty_provider_result_is_not_cached_as_not_found(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    try:
        cache.set_search("youtube", "missing track", 5, [])
        assert cache.get_search("youtube", "missing track", 5) is None
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM music_search_cache"
        ).fetchone()[0]
    assert count == 0
