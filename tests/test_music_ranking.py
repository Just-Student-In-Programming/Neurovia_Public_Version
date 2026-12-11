from services.music_ranking import (
    assess_music_candidate,
    classify_music_version,
    rank_music_results,
)


def test_original_recording_ranks_above_popular_remix_and_cover():
    expected = {"artist": "Artist", "title": "Song"}
    results = [
        {
            "title": "Song (Official Remix)",
            "artist": "Artist",
            "view_count": 50_000_000,
            "source": "YouTube",
        },
        {
            "title": "Song (Cover)",
            "artist": "Other Singer",
            "view_count": 5_000_000,
            "source": "YouTube",
        },
        {
            "title": "Song",
            "artist": "Artist",
            "view_count": 120,
            "source": "YouTube",
        },
    ]

    ranked = rank_music_results(results, "Artist Song", expected=expected)

    assert ranked[0]["title"] == "Song"
    assert ranked[0]["match_confidence"] == "high"
    assert ranked[0]["version_type"] == "original_or_unspecified"


def test_artist_match_outweighs_popularity_for_near_identical_titles():
    expected = {"artist": "Correct Artist", "title": "Same Song"}
    ranked = rank_music_results(
        [
            {
                "title": "Same Song",
                "artist": "Wrong Artist",
                "view_count": 80_000_000,
            },
            {
                "title": "Same Song",
                "artist": "Correct Artist",
                "view_count": 5,
            },
        ],
        "Correct Artist Same Song",
        expected=expected,
    )

    assert ranked[0]["artist"] == "Correct Artist"


def test_low_views_do_not_disqualify_a_matching_original():
    original = assess_music_candidate(
        {
            "title": "Rare Song",
            "artist": "Independent Artist",
            "view_count": 3,
            "like_count": 0,
        },
        {"artist": "Independent Artist", "title": "Rare Song"},
    )

    assert original["match_confidence"] == "high"
    assert original["originality_score"] == 0.65
    assert original["ranking_score"] > 0.8


def test_requested_alternative_version_is_not_penalized():
    requested = assess_music_candidate(
        {
            "title": "Song (Slowed + Reverb)",
            "artist": "Artist",
        },
        {"artist": "Artist", "title": "Song"},
        query="Artist Song slowed reverb",
    )

    assert requested["version_type"] == "slowed_reverb"
    assert requested["originality_score"] == 0.65


def test_official_channel_is_a_signal_not_a_hard_requirement():
    official = assess_music_candidate(
        {
            "title": "Song",
            "artist": "Artist",
            "channel": "Artist - Topic",
            "view_count": 0,
        },
        {"artist": "Artist", "title": "Song"},
    )
    unknown = assess_music_candidate(
        {
            "title": "Song",
            "artist": "Artist",
            "channel": "Unknown channel",
            "view_count": 0,
        },
        {"artist": "Artist", "title": "Song"},
    )

    assert official["official_channel_signal"] is True
    assert unknown["official_channel_signal"] is False
    assert official["originality_score"] >= unknown["originality_score"]
    assert unknown["match_confidence"] == "high"


def test_concatenated_vevo_channel_name_is_an_official_source_signal():
    result = assess_music_candidate(
        {
            "title": "Song",
            "artist": "Artist",
            "channel": "ArtistVEVO",
        },
        {"artist": "Artist", "title": "Song"},
    )

    assert result["official_channel_signal"] is True
    assert result["originality_score"] > 0.65


def test_song_titles_containing_live_or_cover_are_not_misclassified():
    assert classify_music_version("Live and Let Die") == "original_or_unspecified"
    assert classify_music_version("Alive") == "original_or_unspecified"
    assert classify_music_version("Cover Me") == "original_or_unspecified"
    assert classify_music_version("Song (Live)") == "live"
    assert classify_music_version("Song (Cover)") == "cover"


def test_classifies_common_alternative_versions():
    assert classify_music_version("Song karaoke") == "karaoke"
    assert classify_music_version("Song nightcore") == "nightcore"
    assert classify_music_version("Song slowed reverb") == "slowed_reverb"
    assert classify_music_version("Song live version") == "live"
    assert classify_music_version("Song parody") == "parody"



def test_version_markers_match_whole_words_not_artist_substrings():
    from services.music_ranking import classify_music_version

    assert classify_music_version("Olive Tree — Artist") == "original_or_unspecified"
    assert classify_music_version("Discover — Artist") == "original_or_unspecified"
    assert classify_music_version("Artist — Live Version") == "live"
    assert classify_music_version("Artist — Song Live") == "live"
    assert classify_music_version("Live and Let Die — Artist") == "original_or_unspecified"


def test_artist_words_cannot_make_an_unrelated_title_match():
    assessed = assess_music_candidate(
        {
            "title": "Completely Different Recording",
            "artist": "Target Song",
        },
        {"artist": "Other Artist", "title": "Target Song"},
    )

    assert assessed["title_match"] is False
    assert assessed["title_match_score"] < 0.72


def test_query_artist_tokens_are_removed_before_title_matching_without_expected_metadata():
    assessed = assess_music_candidate(
        {
            "title": "Rare Song",
            "artist": "Correct Artist",
        },
        query="Correct Artist Rare Song",
    )

    assert assessed["title_match"] is True
    assert assessed["title_match_score"] >= 0.84
