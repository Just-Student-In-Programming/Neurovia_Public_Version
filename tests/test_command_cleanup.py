from types import SimpleNamespace
from unittest.mock import Mock

from core.command_cleanup import CommandMessageCleaner, format_actor_html


def test_format_actor_html_escapes_fallback_name_and_links_telegram_user():
    actor = SimpleNamespace(id=42, username=None, first_name='<script>"x"</script>')

    rendered = format_actor_html(actor)

    assert rendered == '<a href="tg://user?id=42">&lt;script&gt;&quot;x&quot;&lt;/script&gt;</a>'


def test_format_actor_html_uses_username_without_markup_injection():
    actor = SimpleNamespace(id=42, username='admin"&<b>', first_name="Admin")

    assert format_actor_html(actor) == "@admin&quot;&amp;&lt;b&gt;"


def test_cleaner_caches_delete_permission_for_sixty_seconds():
    bot = Mock()
    bot.get_me.return_value = SimpleNamespace(id=99)
    bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator",
        can_delete_messages=True,
    )
    cleaner = CommandMessageCleaner(bot, admin_chat_id=-1001)

    assert cleaner.can_delete_in_chat(-1001, "supergroup") is True
    assert cleaner.can_delete_in_chat(-1001, "supergroup") is True
    bot.get_chat_member.assert_called_once_with(-1001, 99)


def test_cleaner_does_not_delete_in_private_or_unconfigured_chats():
    bot = Mock()
    cleaner = CommandMessageCleaner(bot, admin_chat_id=-1001)

    assert cleaner.can_delete_in_chat(123, "private") is False
    assert cleaner.can_delete_in_chat(-1002, "supergroup") is False
    bot.get_chat_member.assert_not_called()


def test_cleaner_requires_admin_delete_permission():
    bot = Mock()
    bot.get_me.return_value = SimpleNamespace(id=99)
    bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator",
        can_delete_messages=False,
    )
    cleaner = CommandMessageCleaner(bot, admin_chat_id=-1001)

    assert cleaner.can_delete_in_chat(-1001, "supergroup") is False


def test_cleanup_failure_does_not_escape_to_command_handler():
    bot = Mock()
    bot.get_me.return_value = SimpleNamespace(id=99)
    bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator",
        can_delete_messages=True,
    )
    bot.delete_message.side_effect = RuntimeError("Telegram rejected deletion")
    cleaner = CommandMessageCleaner(bot, admin_chat_id=-1001)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-1001, type="supergroup"),
        message_id=77,
        from_user=SimpleNamespace(id=42),
    )

    assert cleaner.cleanup_after_success(message) is False
    bot.delete_message.assert_called_once_with(chat_id=-1001, message_id=77)



def test_concurrent_cache_misses_share_one_permission_lookup():
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    bot = Mock()
    bot.get_me.return_value = SimpleNamespace(id=99)
    bot.get_chat_member.side_effect = lambda *_args: (
        time.sleep(0.05),
        SimpleNamespace(status="administrator", can_delete_messages=True),
    )[1]
    cleaner = CommandMessageCleaner(bot, admin_chat_id=-1001)
    barrier = Barrier(6)

    def check_rights():
        barrier.wait()
        return cleaner.can_delete_in_chat(-1001, "supergroup")

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _index: check_rights(), range(6)))

    assert results == [True] * 6
    bot.get_chat_member.assert_called_once_with(-1001, 99)
