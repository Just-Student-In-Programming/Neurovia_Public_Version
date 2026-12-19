# Deprecation register

This register tracks temporary compatibility exports introduced during the
music subsystem migration. Entries are removed only after internal callers and
tests use the new module paths and the removal gate is met.

| ID | Legacy symbol/path | Replacement | Removal gate | Target review |
|---|---|---|---|---|
| D-MUSIC-001 | `handlers.music_handlers.MusicSearchSession` | `music.presentation.telegram.session.MusicSearchSession` | No production imports remain outside the compatibility facade; import-compatibility tests are updated. | 2027-03-31 |
| D-MUSIC-002 | `handlers.music_handlers.LyricsUIState` | `music.presentation.telegram.lyrics_ui.LyricsUIState` | No production imports remain outside the compatibility facade; state behavior tests target the new module. | 2027-03-31 |
| D-MUSIC-003 | `handlers.music_handlers.split_lyrics_pages` and `format_lyrics_page` | `music.presentation.telegram.lyrics_ui` | All callers and tests use the new module path. | 2027-03-31 |
| D-MUSIC-004 | `handlers.music_handlers._normalise_track_identity` and `_genius_lyrics_record_id` | `music.domain.identity` | No production imports remain outside the compatibility facade; identity regression tests target the new module. | 2027-03-31 |

The dates are review deadlines, not automatic deletion dates. If a removal gate
is not met, update this register with the blocker and a new explicit review
date. Do not silently extend compatibility exports or remove them while
supported callers still depend on the old path.
