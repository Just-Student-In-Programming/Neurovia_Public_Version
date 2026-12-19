"""Regression tests for the first move-only music presentation extraction."""

from handlers import music_handlers as legacy_music_handlers
from music.domain import identity as music_identity
from music.presentation.telegram import lyrics_ui, session


def test_music_session_legacy_export_is_same_class():
    assert legacy_music_handlers.MusicSearchSession is session.MusicSearchSession


def test_lyrics_ui_legacy_exports_are_same_objects():
    assert legacy_music_handlers.LyricsUIState is lyrics_ui.LyricsUIState
    assert legacy_music_handlers.split_lyrics_pages is lyrics_ui.split_lyrics_pages
    assert legacy_music_handlers.format_lyrics_page is lyrics_ui.format_lyrics_page


def test_track_identity_legacy_exports_are_same_functions():
    assert legacy_music_handlers._normalise_track_identity is music_identity._normalise_track_identity
    assert legacy_music_handlers._genius_lyrics_record_id is music_identity._genius_lyrics_record_id
