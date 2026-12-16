from unittest.mock import patch

from services.music_service import MusicService
from services.vk_public_music_service import VKPublicMusicService


def test_unwrap_search_url_accepts_only_public_vk_wall_posts():
    service = VKPublicMusicService()

    assert service._unwrap_search_url("https://vk.com/wall-123_456") == (
        "https://vk.com/wall-123_456"
    )
    assert service._unwrap_search_url("https://vk.ru/wall-123_456") == (
        "https://vk.com/wall-123_456"
    )
    assert service._unwrap_search_url("https://example.com/wall-123_456") is None
    assert service._unwrap_search_url("https://vk.com/id123") is None
    assert service._unwrap_search_url("https://vk.com/login") is None


def test_search_result_parser_collects_public_post_links():
    from services.vk_public_music_service import _SearchResultParser

    parser = _SearchResultParser()
    parser.feed(
        '<a class="result__a" href="https://vk.com/wall-123_456">'
        "Artist - Track</a>"
    )

    assert parser.results == [{
        "href": "https://vk.com/wall-123_456",
        "title": "Artist - Track",
    }]


def test_track_match_requires_artist_and_title():
    info = {
        "title": "Night Drive (Official Audio)",
        "uploader": "Example Artist",
    }

    assert VKPublicMusicService._matches_track(
        info, "Example Artist", "Night Drive"
    )
    assert not VKPublicMusicService._matches_track(
        info, "Different Artist", "Night Drive"
    )
    assert not VKPublicMusicService._matches_track(
        info, "Example Artist", "Different Song"
    )


def test_vk_search_returns_only_public_posts_with_matching_audio():
    service = VKPublicMusicService()
    posts = [{"url": "https://vk.com/wall-123_456", "search_title": "Example"}]
    info = {
        "title": "Night Drive",
        "artist": "Example Artist",
        "duration": 185,
        "acodec": "mp3",
        "formats": [{"acodec": "mp3"}],
    }

    with (
        patch.object(service, "_search_public_posts", return_value=posts),
        patch("services.vk_public_music_service.yt_dlp.YoutubeDL") as mocked_ydl,
    ):
        mocked_ydl.return_value.__enter__.return_value.extract_info.return_value = info
        results = service.search_track("Example Artist", "Night Drive")

    assert results == [{
        "title": "Night Drive",
        "artist": "Example Artist",
        "url": "https://vk.com/wall-123_456",
        "duration": 185,
        "source": "VK",
    }]
    options = mocked_ydl.call_args.args[0]
    assert options["socket_timeout"] == 7
    assert options["retries"] == 0
    assert "cookiefile" not in options
    assert "cookiesfrombrowser" not in options


def test_vk_search_selects_the_matching_audio_entry_from_a_wall_post():
    service = VKPublicMusicService()
    posts = [{"url": "https://vk.com/wall-123_456", "search_title": "Example"}]
    playlist = {
        "entries": [
            {
                "title": "Example Artist - Different Song",
                "artist": "Example Artist",
                "track": "Different Song",
                "url": "https://cs1-123.vkuseraudio.net/different.m4a",
                "acodec": "mp4a.40.2",
                "duration": 120,
            },
            {
                "title": "Example Artist - Night Drive",
                "artist": "Example Artist",
                "track": "Night Drive",
                "url": "https://cs1-123.vkuseraudio.net/night-drive.m4a",
                "acodec": "mp4a.40.2",
                "duration": 185,
            },
        ]
    }

    with (
        patch.object(service, "_search_public_posts", return_value=posts),
        patch("services.vk_public_music_service.yt_dlp.YoutubeDL") as mocked_ydl,
    ):
        mocked_ydl.return_value.__enter__.return_value.extract_info.return_value = playlist
        results = service.search_track("Example Artist", "Night Drive")

    assert results == [{
        "title": "Night Drive",
        "artist": "Example Artist",
        "url": "https://cs1-123.vkuseraudio.net/night-drive.m4a",
        "duration": 185,
        "source": "VK",
    }]
    assert MusicService._is_allowed_music_url(results[0]["url"])
    assert mocked_ydl.call_args.args[0]["noplaylist"] is False


def test_vk_search_rejects_posts_without_audio():
    service = VKPublicMusicService()
    posts = [{"url": "https://vk.com/wall-123_456", "search_title": "Example"}]

    with (
        patch.object(service, "_search_public_posts", return_value=posts),
        patch("services.vk_public_music_service.yt_dlp.YoutubeDL") as mocked_ydl,
    ):
        mocked_ydl.return_value.__enter__.return_value.extract_info.return_value = {
            "title": "Night Drive",
            "uploader": "Example Artist",
            "formats": [{"acodec": "none"}],
            "acodec": "none",
        }
        results = service.search_track("Example Artist", "Night Drive")

    assert results is None


def test_music_search_uses_vk_only_after_other_providers_find_nothing(monkeypatch):
    # This test verifies provider fallback, not the persistent search cache.
    monkeypatch.setattr(
        "services.music_service.config.MUSIC_CACHE_ENABLED",
        False,
        raising=False,
    )
    service = MusicService()
    try:
        service._search_youtube = lambda query, max_results: []
        service._search_soundcloud = lambda query, max_results: []
        expected = [{
            "title": "Night Drive",
            "artist": "Example Artist",
            "url": "https://vk.com/wall-123_456",
            "duration": 185,
            "source": "VK",
        }]
        with patch.object(
            service._vk_public_service,
            "search_track",
            return_value=expected,
        ) as vk_search:
            results = service.search_candidates(
                [{"artist": "Example Artist", "title": "Night Drive"}],
                max_results=5,
            )

        assert len(results) == 1
        assert results[0]["title"] == "Night Drive"
        assert results[0]["artist"] == "Example Artist"
        assert results[0]["url"] == "https://vk.com/wall-123_456"
        assert results[0]["duration"] == 185
        assert results[0]["source"] == "VK"
        assert results[0]["matched_song"] == "Example Artist — Night Drive"
        assert expected == [{
            "title": "Night Drive",
            "artist": "Example Artist",
            "url": "https://vk.com/wall-123_456",
            "duration": 185,
            "source": "VK",
        }]
        vk_search.assert_called_once_with(
            "Example Artist",
            "Night Drive",
            max_results=2,
            cancel_event=None,
        )
    finally:
        service.shutdown()


def test_vk_search_result_can_reach_music_downloader(tmp_path):
    from pathlib import Path

    vk_service = VKPublicMusicService()
    posts = [{"url": "https://vk.com/wall-123_456", "search_title": "Example"}]
    playlist = {
        "entries": [{
            "title": "Example Artist - Night Drive",
            "artist": "Example Artist",
            "track": "Night Drive",
            "url": "https://cs1-123.vkuseraudio.net/night-drive.m4a",
            "acodec": "mp4a.40.2",
            "duration": 185,
        }]
    }

    with (
        patch.object(vk_service, "_search_public_posts", return_value=posts),
        patch("services.vk_public_music_service.yt_dlp.YoutubeDL") as vk_ydl,
    ):
        vk_ydl.return_value.__enter__.return_value.extract_info.return_value = playlist
        tracks = vk_service.search_track("Example Artist", "Night Drive")

    assert tracks
    music_service = MusicService()
    output_path = tmp_path / "vk-track"
    try:
        with patch("services.music_service.yt_dlp.YoutubeDL") as downloader:
            instance = downloader.return_value.__enter__.return_value
            instance.download.side_effect = lambda _urls: Path(
                str(output_path) + ".mp3"
            ).write_bytes(b"audio")

            downloaded = music_service.download(tracks[0]["url"], output_path)

        assert downloaded == str(output_path)
        assert (tmp_path / "vk-track.mp3").read_bytes() == b"audio"
    finally:
        music_service.shutdown()
