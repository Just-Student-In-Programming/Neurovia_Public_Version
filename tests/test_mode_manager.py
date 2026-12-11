from services.mode_manager import ModeManager


def test_mode_is_persistent_until_expiration():
    now = [100.0]
    manager = ModeManager(ttl_seconds=30, clock=lambda: now[0])

    session_id = manager.set(123, "continue")

    assert manager.get(123) == "continue"
    assert manager.get_session_id(123) == session_id

    now[0] += 29
    assert manager.get(123) == "continue"

    now[0] += 30
    assert manager.get(123) is None
    assert manager.get_session_id(123) is None


def test_pop_removes_one_shot_mode():
    manager = ModeManager()
    manager.set(123, "search")

    assert manager.pop(123) == "search"
    assert manager.get(123) is None


def test_clear_removes_all_modes():
    manager = ModeManager()
    manager.set(1, "continue")
    manager.set(2, "search")

    manager.clear()

    assert len(manager) == 0
    assert manager.get(1) is None
    assert manager.get(2) is None


def test_only_supported_modes_can_be_saved():
    manager = ModeManager()

    try:
        manager.set(123, "guess")
    except ValueError:
        pass
    else:
        raise AssertionError("unsupported mode must be rejected")


def test_setting_new_mode_purges_expired_entries():
    now = [100.0]
    manager = ModeManager(ttl_seconds=30, clock=lambda: now[0])

    manager.set(1, "continue")
    now[0] += 31
    manager.set(2, "search")

    assert manager.get(1) is None
    assert manager.get(2) == "search"
    assert len(manager._states) == 1


def test_group_modes_are_scoped_by_chat_and_user():
    manager = ModeManager()
    alice_key = (-100123, 111)
    bob_key = (-100123, 222)

    manager.set(alice_key, "continue")
    manager.set(bob_key, "search")

    assert manager.get(alice_key) == "continue"
    assert manager.get(bob_key) == "search"
    assert manager.pop_chat(-100123) == 2
    assert manager.get(alice_key) is None
    assert manager.get(bob_key) is None

def test_len_does_not_extend_mode_inactivity_timeout():
    now = [100.0]
    manager = ModeManager(ttl_seconds=30, clock=lambda: now[0])
    manager.set(( -100123, 111), "continue")

    now[0] += 20
    assert len(manager) == 1

    now[0] += 11
    assert len(manager) == 0
    assert manager.get((-100123, 111)) is None




def test_lyrics_is_a_supported_scoped_mode():
    manager = ModeManager()
    scope = (-100123, 111)
    manager.set(scope, "lyrics")
    assert manager.get(scope) == "lyrics"
