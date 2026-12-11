from datetime import datetime, timezone

from storage.sqlite_moderation_store import SQLiteModerationStore
from storage.sqlite_music_cache import SQLiteMusicCache


def _plan_details(connection, sql, params=()):
    return " ".join(
        str(row[3])
        for row in connection.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    )


def test_music_cache_eviction_queries_use_created_at_indexes(tmp_path):
    store = SQLiteMusicCache(tmp_path / "music.sqlite3")
    connection = store._connect()
    try:
        search_plan = _plan_details(
            connection,
            "SELECT cache_key FROM music_search_cache ORDER BY created_at ASC LIMIT 100",
        )
        artist_plan = _plan_details(
            connection,
            "SELECT normalized_artist FROM artist_popular_cache "
            "ORDER BY created_at DESC LIMIT -1 OFFSET ?",
            (100,),
        )
    finally:
        connection.close()
        store.close()

    assert "idx_music_search_cache_created_at" in search_plan
    assert "idx_artist_popular_cache_created_at" in artist_plan


def test_moderation_queries_use_targeted_indexes(tmp_path):
    store = SQLiteModerationStore(tmp_path / "moderation.sqlite3")
    with store._connection() as connection:
        cutoff = datetime(2026, 12, 1, tzinfo=timezone.utc).isoformat()
        plans = {
            "users": _plan_details(
                connection,
                "SELECT user_id FROM moderation_users WHERE last_activity_at >= ?",
                (cutoff,),
            ),
            "admin_actions": _plan_details(
                connection,
                "SELECT admin_id, action, created_at FROM moderation_admin_actions "
                "WHERE user_id = ? AND created_at >= ? ORDER BY created_at DESC LIMIT 20",
                (123, cutoff),
            ),
            "episodes": _plan_details(
                connection,
                "SELECT * FROM moderation_episodes "
                "WHERE user_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
                (123,),
            ),
            "mutes": _plan_details(
                connection,
                "SELECT id, mute_seconds FROM moderation_mutes "
                "WHERE user_id = ? AND mute_until = ? ORDER BY id DESC LIMIT 1",
                (123, cutoff),
            ),
        }

    assert "idx_moderation_users_last_activity" in plans["users"]
    assert "idx_moderation_admin_actions_user_created" in plans["admin_actions"]
    assert "idx_moderation_episodes_active_latest" in plans["episodes"]
    assert "idx_moderation_mutes_user_until" in plans["mutes"]
