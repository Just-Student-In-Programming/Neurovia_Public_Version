from services.music_ranking import (
    assess_music_candidate,
    classify_music_version,
    evaluate_candidate_identity,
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




def test_similarity_transliterates_cyrillic_without_short_token_collisions():
    from services.music_ranking import _similarity

    assert _similarity("Кино", "Kino") >= 0.9
    assert _similarity("ми", "mi") < 0.9


def test_russian_speed_version_markers_are_classified():
    assert classify_music_version("Песня ускоренная") == "speed_up"
    assert classify_music_version("Песня замедленная") == "slowed"


def test_russian_speed_and_slowed_markers_cover_grammatical_forms():
    for marker in ("ускоренная", "ускоренный", "ускоренное", "ускоренные", "ускоренную"):
        assert classify_music_version(f"Песня {marker}") == "speed_up"
    for marker in ("замедленная", "замедленный", "замедленное", "замедленные", "замедленную"):
        assert classify_music_version(f"Песня {marker}") == "slowed"



def test_popularity_breaks_ties_between_equally_relevant_recordings():
    ranked = rank_music_results(
        [
            {
                "title": "Same Song",
                "artist": "Artist",
                "view_count": 25,
            },
            {
                "title": "Same Song",
                "artist": "Artist",
                "view_count": 25_000_000,
            },
        ],
        "Artist Same Song",
        expected={"artist": "Artist", "title": "Same Song"},
    )

    assert ranked[0]["view_count"] == 25_000_000
    assert ranked[0]["popularity_score"] > ranked[1]["popularity_score"]


def test_popularity_cannot_override_explicit_artist_mismatch():
    ranked = rank_music_results(
        [
            {
                "title": "Same Song",
                "artist": "Wrong Artist",
                "view_count": 100_000_000,
            },
            {
                "title": "Same Song",
                "artist": "Correct Artist",
                "view_count": 1,
            },
        ],
        "Correct Artist Same Song",
        expected={"artist": "Correct Artist", "title": "Same Song"},
    )

    assert ranked[0]["artist"] == "Correct Artist"


def test_artist_similarity_penalizes_unrelated_extra_tokens():
    assessment = assess_music_candidate(
        {"title": "Track", "artist": "Other Artist"},
        expected={"artist": "Artist"},
    )

    assert assessment["artist_match_score"] < 0.84


def test_artist_match_uses_independent_artist_and_channel_evidence():
    assessment = assess_music_candidate(
        {
            "title": "Hit Track",
            "artist": "Artist",
            "channel": "Artist - Topic",
        },
        expected={"artist": "Artist"},
    )

    assert assessment["artist_match_score"] == 1.0


def test_artist_only_search_ranks_tracks_by_artist_and_popularity():
    ranked = rank_music_results(
        [
            {"title": "Rare Track", "artist": "Artist", "view_count": 10},
            {"title": "Hit Track", "artist": "Artist", "view_count": 40_000_000},
            {"title": "Popular Wrong Artist", "artist": "Other Artist", "view_count": 100_000_000},
        ],
        "Artist",
        expected={"artist": "Artist"},
    )

    assert ranked[0]["title"] == "Hit Track"
    assert ranked[0]["artist"] == "Artist"
    assert ranked[-1]["artist"] == "Other Artist"


def test_common_russian_title_words_are_not_treated_as_versions():
    for title in (
        "Минус на минус", "Минус один", "Плюс на минус",
        "Пародия на любовь", "Акустика", "Концерт",
        "Концерт в рок-клубе", "Slowed",
    ):
        assert classify_music_version(title) == "original_or_unspecified"


def test_explicit_russian_instrumental_labels_are_classified():
    for title in (
        "Песня (минусовка)", "Песня — минус версия",
        "Песня (минус)", "Песня — минус",
    ):
        assert classify_music_version(title) == "instrumental"


def test_flat_uploader_is_not_treated_as_artist_evidence():
    assessed = assess_music_candidate(
        {
            "title": "Exact Song Title",
            "artist": None,
            "uploader": "Unrelated Fan Channel",
            "channel": "Unrelated Fan Channel",
            "is_flat": True,
        },
        {"artist": "Requested Artist", "title": "Exact Song Title"},
    )

    assert assessed["title_match"] is True
    assert assessed["artist_match_score"] == 0.4
    assert assessed["match_confidence"] == "medium"


def test_non_flat_channel_can_support_artist_identity():
    assessed = assess_music_candidate(
        {
            "title": "Song",
            "artist": None,
            "channel": "Artist - Topic",
            "is_flat": False,
        },
        {"artist": "Artist", "title": "Song"},
    )

    assert assessed["artist_match_score"] >= 0.84



def test_duration_similarity_is_a_soft_ranking_signal():
    expected = {"artist": "Artist", "title": "Song", "duration": 180}
    close = assess_music_candidate(
        {"title": "Song", "artist": "Artist", "duration": 184}, expected,
    )
    far = assess_music_candidate(
        {"title": "Song", "artist": "Artist", "duration": 250}, expected,
    )
    missing = assess_music_candidate(
        {"title": "Song", "artist": "Artist"}, expected,
    )

    assert close["duration_adjustment"] > 0
    assert far["duration_adjustment"] < 0
    assert missing["duration_adjustment"] == 0
    assert missing["duration_delta_seconds"] is None


def test_invalid_duration_values_are_neutral():
    expected = {"artist": "Artist", "title": "Song", "duration": 180}
    for duration in (True, False, 0, -1, float("nan"), float("inf"), "180"):
        result = assess_music_candidate(
            {"title": "Song", "artist": "Artist", "duration": duration},
            expected,
        )
        assert result["duration_adjustment"] == 0
        assert result["duration_delta_seconds"] is None


def test_identity_verdict_distinguishes_missing_artist_from_mismatch():
    expected = {"artist": "Artist", "title": "Halo"}
    uncertain = evaluate_candidate_identity({"title": "Halo"}, expected)
    rejected = evaluate_candidate_identity(
        {"title": "Halo", "artist": "Different Artist"}, expected,
    )
    confirmed = evaluate_candidate_identity(
        {"title": "Halo", "artist": "Artist"}, expected,
    )

    assert uncertain["status"] == "uncertain"
    assert rejected["status"] == "rejected"
    assert confirmed["status"] == "confirmed"


def test_identity_verdict_uses_artist_in_title_when_provider_label_is_not_artist():
    verdict = evaluate_candidate_identity(
        {
            "title": "Artist - Song Title (Official Video)",
            "artist": "YouTube",
            "channel": "YouTube",
        },
        {"artist": "Artist", "title": "Song Title"},
    )

    assert verdict == {"status": "confirmed", "reason": "artist_in_title"}


def test_identity_verdict_matches_mixed_script_artist_in_provider_title():
    verdict = evaluate_candidate_identity(
        {
            "title": "Gichik - Halo (Official Audio)",
            "artist": "YouTube",
            "channel": "YouTube",
        },
        {"artist": "Gи4иk", "title": "Halo"},
    )

    assert verdict == {"status": "confirmed", "reason": "artist_in_title"}
