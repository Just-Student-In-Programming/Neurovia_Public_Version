import os
from types import SimpleNamespace

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-api-key")

from handlers.admin_handlers import _is_authorized, register_admin_handlers
import config


class FakeBot:
    def __init__(self):
        self.registered = {}
        self.replies = []
        self.callback_handlers = []
        self.edits = []
        self.callback_answers = []
        self.sent_messages = []
        self.extra_message_handlers = []
    def callback_query_handler(self, **kwargs):
        def decorator(callback):
            self.callback_handlers.append((kwargs["func"], callback))
            return callback
        return decorator
    def edit_message_text(self, text, **kwargs):
        self.edits.append((text, kwargs))
    def answer_callback_query(self, callback_id, text, **kwargs):
        self.callback_answers.append((callback_id, text, kwargs))
    def send_message(self, chat_id, text, **kwargs):
        self.sent_messages.append((chat_id, text, kwargs))
    def reply_to(self, message, text, **kwargs):
        self.replies.append((message, text, kwargs))
    def message_handler(self, *, commands=None, func=None):
        def decorator(callback):
            if commands:
                self.registered[commands[0]] = (func, callback)
            else:
                self.extra_message_handlers.append((func, callback))
            return callback
        return decorator


def test_admin_commands_are_filtered_to_configured_admins_in_admin_group(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821, 123}))
    bot = FakeBot()
    register_admin_handlers(bot)

    assert set(bot.registered) == {"console", "help", "status", "diagnostics", "moderation", "users", "user", "blacklist", "block", "unblock", "unmute"}
    assert len(bot.extra_message_handlers) == 1
    allowed = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
    )
    other_member = SimpleNamespace(
        from_user=SimpleNamespace(id=999),
        chat=SimpleNamespace(id=-5469507329),
    )
    same_admin_private = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=2021352821),
    )
    for predicate, _handler in bot.registered.values():
        assert predicate(allowed)
        assert not predicate(other_member)
        assert not predicate(same_admin_private)




def test_moderation_actions_recheck_admin_authorization_on_every_callback(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class ModerationRepository:
        def __init__(self):
            self.actions = []

        def set_blocked(self, user_id, blocked, *, admin_id=None):
            self.actions.append(("block", user_id, blocked, admin_id))


        def get_user_summary(self, user_id):
            return {
                "user_id": user_id, "username": None, "first_name": None, "last_name": None,
                "activity_24h": {}, "rejection_categories_24h": {}, "admin_actions_24h": [],
                "is_blocked": False, "mute_until": None, "mute_count_24h": 0,
                "muted_attempts_24h": 0, "rejected_messages_24h": 0,
            }

        def reset_escalation_counter(self, user_id, *, admin_id=None):
            self.actions.append(("reset", user_id, admin_id))

        def unmute_user(self, user_id, *, admin_id=None):
            self.actions.append(("unmute", user_id, admin_id))

    repository = ModerationRepository()
    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=repository)
    def make_call(actor_id, data):
        return SimpleNamespace(
            id="moderation-callback",
            data=data,
            from_user=SimpleNamespace(id=actor_id),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=-5469507329),
                message_id=88,
            ),
        )

    predicate, callback = next((predicate, callback) for predicate, callback in bot.callback_handlers if predicate(make_call(2021352821, "nvmod:block:123")))
    unauthorized = make_call(999, "nvmod:block:123")
    assert predicate(unauthorized)
    callback(unauthorized)
    assert repository.actions == []
    assert bot.callback_answers[-1][1] == "Нет доступа."

    authorized = make_call(2021352821, "nvmod:block:123")
    callback(authorized)
    assert repository.actions == [("block", 123, True, 2021352821)]
    assert "заблокирован" in bot.callback_answers[-1][1]

def test_legacy_neurovia_status_redirects_to_control_manager(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))
    bot = FakeBot()
    register_admin_handlers(bot)
    allowed = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
    )

    bot.registered["status"][1](allowed)

    assert len(bot.replies) == 1
    assert "Control Manager" in bot.replies[0][1]
    assert "/status" in bot.replies[0][1]


def test_admin_authorization_fails_closed_without_group_or_admin_ids(monkeypatch):
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
    )
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    assert not _is_authorized(message)



def test_neurovia_diagnostics_contains_only_api_and_ai_quota_data(monkeypatch):
    import handlers.admin_handlers as admin_handlers

    class Metrics:
        def snapshot(self):
            return {
                "today": {"requests": 5, "errors": 1, "tokens": 11087},
                "last_24h": {"requests": 7, "errors": 2},
                "rate_limits": {
                    "x-ratelimit-limit-requests": "1000",
                    "x-ratelimit-remaining-requests": "998",
                    "x-ratelimit-limit-tokens": "8000",
                    "x-ratelimit-remaining-tokens": "1262",
                    "x-ratelimit-reset-requests": "2m52.8s",
                    "x-ratelimit-reset-tokens": "9.5s",
                },
                "llm_latency": {
                    "avg_ms": 420,
                    "p95_ms": 669,
                    "sample_count": 10,
                    "last_error": {"error_type": "RuntimeError"},
                },
            }

    class Quotas:
        def usage_snapshot(self):
            return {
                config.GROQ_CHAT_MODEL: {
                    "kind": "chat", "requests_minute": 2, "requests_day": 12,
                    "tokens_minute": 3000, "tokens_day": 12000,
                    "limits": {"rpm": 27, "rpd": 900, "tpm": 7200, "tpd": 180000},
                },
                config.GROQ_WHISPER_MODEL: {
                    "kind": "whisper", "requests_minute": 1, "requests_day": 3,
                    "audio_seconds_hour": 20, "audio_seconds_day": 60,
                    "limits": {"rpm": 18, "rpd": 1800, "audio_hour": 6480, "audio_day": 25920},
                },
            }

    monkeypatch.setattr(admin_handlers, "get_quota_manager", lambda: Quotas())
    monkeypatch.setattr(
        admin_handlers,
        "get_last_quota_rejection",
        lambda: {
            "model": config.GROQ_CHAT_MODEL,
            "reason": "tokens_per_minute",
            "source": "local",
            "retry_after": 60,
            "timestamp": 1_800_000_000,
            "daily": False,
        },
    )
    monkeypatch.setattr(admin_handlers, "get_runtime_metrics", lambda: Metrics())
    bot = SimpleNamespace(get_me=lambda: SimpleNamespace(username="NeuroviaBot"))

    rendered = admin_handlers._render_diagnostics(bot, groq_client=None)

    assert "API И AI-ДИАГНОСТИКА" in rendered
    assert "Telegram API" in rendered
    assert "Groq API" in rendered
    assert f"Модель диалога: <code>{config.GROQ_CHAT_MODEL}</code>" in rendered
    assert "Токены за сегодня: <code>11 087</code>" in rendered
    assert "Запросы (RPD): <code>2 / 1 000</code>" in rendered
    assert "Токены (TPM): <code>6 738 / 8 000</code>" in rendered
    assert "сброс через" in rendered
    assert "Последняя ошибка: <code>RuntimeError</code>" in rendered
    assert "ЛОКАЛЬНЫЕ КВОТЫ GROQ" in rendered
    assert "3000/7200 TPM" in rendered
    assert "20/6480 сек/час" in rendered
    assert "Последний отказ:" in rendered
    assert "tokens_per_minute" in rendered
    for forbidden in ("Сегодня: <code>5</code> запросов", "За последние 24 ч", "P95", "CPU", "RAM", "Диск"):
        assert forbidden not in rendered


def test_neurovia_diagnostics_has_refresh_button_and_edits_same_message(monkeypatch):
    import handlers.admin_handlers as admin_handlers

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))
    monkeypatch.setattr(admin_handlers, "_render_diagnostics", lambda bot, groq: "<b>fresh diagnostics</b>")

    bot = FakeBot()
    register_admin_handlers(bot, groq_client=object())
    allowed = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
    )
    bot.registered["diagnostics"][1](allowed)

    markup = bot.replies[0][2]["reply_markup"]
    assert markup.keyboard[0][0].text == "Обновить"
    assert markup.keyboard[0][0].callback_data == "nvdiag:refresh"
    predicate, callback = bot.callback_handlers[0]
    call = SimpleNamespace(
        id="callback-1",
        data="nvdiag:refresh",
        from_user=SimpleNamespace(id=2021352821),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=-5469507329),
            message_id=77,
        ),
    )
    assert predicate(call)
    callback(call)

    assert len(bot.edits) == 1
    assert bot.edits[0][0] == "<b>fresh diagnostics</b>"
    assert bot.edits[0][1]["chat_id"] == -5469507329
    assert bot.edits[0][1]["message_id"] == 77
    assert bot.callback_answers[-1][1] == "Диагностика обновлена."


def test_unblock_callback_notifies_user_and_updates_card(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class Repository:
        def __init__(self):
            self.blocked = True

        def get_user_summary(self, user_id):
            return {
                "user_id": user_id, "username": None, "first_name": "Test", "last_name": None,
                "activity_24h": {}, "rejection_categories_24h": {}, "admin_actions_24h": [],
                "is_blocked": self.blocked, "mute_until": None, "mute_count_24h": 0,
                "muted_attempts_24h": 0, "rejected_messages_24h": 0,
            }

        def set_blocked(self, user_id, blocked, *, admin_id=None):
            self.blocked = blocked

    repository = Repository()
    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=repository)
    callback = next(callback for predicate, callback in bot.callback_handlers if predicate(SimpleNamespace(data="nvmod:unblock:123")))
    call = SimpleNamespace(
        id="unblock-1", data="nvmod:unblock:123",
        from_user=SimpleNamespace(id=2021352821),
        message=SimpleNamespace(chat=SimpleNamespace(id=-5469507329), message_id=77),
    )

    callback(call)

    assert bot.sent_messages[0][0] == 123
    assert bot.sent_messages[0][1] == "Ваша блокировка снята. Вы снова можете пользоваться Neurovia."
    assert bot.edits and "Активен" in bot.edits[-1][0]


def test_unblock_notification_failure_does_not_undo_database_change(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class FailingBot(FakeBot):
        def send_message(self, chat_id, text, **kwargs):
            raise RuntimeError("blocked by user")

    class Repository:
        def __init__(self):
            self.blocked = True

        def get_user_summary(self, user_id):
            return {
                "user_id": user_id, "username": None, "first_name": None, "last_name": None,
                "activity_24h": {}, "rejection_categories_24h": {}, "admin_actions_24h": [],
                "is_blocked": self.blocked, "mute_until": None, "mute_count_24h": 0,
                "muted_attempts_24h": 0, "rejected_messages_24h": 0,
            }

        def set_blocked(self, user_id, blocked, *, admin_id=None):
            self.blocked = blocked

    bot = FailingBot()
    register_admin_handlers(bot, moderation_repository=Repository())
    callback = next(callback for predicate, callback in bot.callback_handlers if predicate(SimpleNamespace(data="nvmod:unblock:123")))
    call = SimpleNamespace(
        id="unblock-2", data="nvmod:unblock:123",
        from_user=SimpleNamespace(id=2021352821),
        message=SimpleNamespace(chat=SimpleNamespace(id=-5469507329), message_id=78),
    )

    callback(call)

    assert bot.callback_answers[-1][1].startswith("Пользователь 123 разблокирован.")
    assert "уведомление не доставлено" in bot.callback_answers[-1][1]


def test_blacklist_is_read_only_and_unblock_command_shows_selectable_blocked_users(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class Repository:
        def list_blocked_users(self, *, limit=10, offset=0):
            return [{
                "user_id": 123, "username": "blocked_user",
                "first_name": "Blocked", "last_name": "Person",
            }][offset:offset + limit]

    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=Repository())
    admin = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/blacklist",
    )

    bot.registered["blacklist"][1](admin)
    blacklist_markup = bot.replies[-1][2]["reply_markup"]
    assert "Blocked" in bot.replies[-1][1]
    callbacks = [button.callback_data for row in blacklist_markup.keyboard for button in row]
    assert "nvadmin:user:123" in callbacks
    assert "nvunblock:select:123" in callbacks
    assert "/unblock_123" not in bot.replies[-1][1]

    admin.text = "/unblock"
    bot.registered["unblock"][1](admin)
    unblock_text = bot.replies[-1][1]
    unblock_markup = bot.replies[-1][2]["reply_markup"]
    assert "<b>Blocked Person</b>" in unblock_text
    assert "@blocked_user" in unblock_text
    assert "<code>123</code>" in unblock_text
    assert "<i>" in unblock_text
    assert "• <b>" not in unblock_text
    unblock_button = unblock_markup.keyboard[0][0]
    assert unblock_button.callback_data == "nvunblock:select:123"
    assert unblock_button.text.startswith("Разблокировать")


def test_unblock_list_requires_confirmation_and_only_initiator_can_confirm(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821, 456}))

    class Repository:
        def __init__(self):
            self.blocked = True
            self.actions = []

        def list_blocked_users(self, *, limit=10, offset=0):
            return [{
                "user_id": 123, "username": "blocked_user",
                "first_name": "Blocked", "last_name": "Person",
            }][offset:offset + limit] if self.blocked else []

        def get_user_summary(self, user_id):
            return {
                "user_id": user_id, "username": "blocked_user",
                "first_name": "Blocked", "last_name": "Person",
                "is_blocked": self.blocked,
            }

        def set_blocked(self, user_id, blocked, *, admin_id=None):
            self.actions.append((user_id, blocked, admin_id))
            self.blocked = blocked

    repository = Repository()
    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=repository)
    admin = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        message_id=90,
    )
    callback = next(
        callback for predicate, callback in bot.callback_handlers
        if predicate(SimpleNamespace(data="nvunblock:select:123"))
    )

    admin_call = SimpleNamespace(
        id="select", data="nvunblock:select:123",
        from_user=admin.from_user,
        message=SimpleNamespace(chat=admin.chat, message_id=90),
    )
    callback(admin_call)
    assert repository.blocked is True
    assert repository.actions == []
    assert "ПОДТВЕРЖДЕНИЕ РАЗБЛОКИРОВКИ" in bot.edits[-1][0]
    confirm_button = bot.edits[-1][1]["reply_markup"].keyboard[0][0]
    assert confirm_button.text == "Да, разблокировать"

    token = confirm_button.callback_data.rsplit(":", 1)[1]
    unauthorized_call = SimpleNamespace(
        id="other-admin", data=f"nvunblock:confirm:{token}",
        from_user=SimpleNamespace(id=456),
        message=SimpleNamespace(chat=admin.chat, message_id=90),
    )
    callback(unauthorized_call)
    assert repository.blocked is True
    assert repository.actions == []
    assert "только инициатор" in bot.callback_answers[-1][1]

    confirm_call = SimpleNamespace(
        id="confirm", data=f"nvunblock:confirm:{token}",
        from_user=admin.from_user,
        message=SimpleNamespace(chat=admin.chat, message_id=90),
    )
    callback(confirm_call)
    assert repository.blocked is False
    assert repository.actions == [(123, False, 2021352821)]
    assert bot.sent_messages[0][0] == 123
    assert "Ваша блокировка снята" in bot.sent_messages[0][1]
    assert "Заблокированных пользователей нет." in bot.edits[-1][0]



def test_unblock_pending_confirmations_are_bounded(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class Repository:
        def list_blocked_users(self, *, limit=10, offset=0):
            return [{"user_id": 123, "username": None, "first_name": "Blocked", "last_name": None}]
        def get_user_summary(self, user_id):
            return {"user_id": user_id, "username": None, "first_name": "Blocked",
                    "last_name": None, "is_blocked": True}

    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=Repository())
    callback = next(
        handler for predicate, handler in bot.callback_handlers
        if predicate(SimpleNamespace(data="nvunblock:select:123"))
    )
    actor = SimpleNamespace(id=2021352821)
    chat = SimpleNamespace(id=-5469507329)
    for index in range(130):
        callback(SimpleNamespace(
            id=f"select-{index}", data="nvunblock:select:123", from_user=actor,
            message=SimpleNamespace(chat=chat, message_id=100 + index),
        ))
    assert any(
        "Слишком много ожидающих подтверждений" in answer
        for _callback_id, answer, _kwargs in bot.callback_answers
    )


def test_unblock_confirmation_cancel_does_not_change_block_status(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class Repository:
        def __init__(self):
            self.blocked = True

        def list_blocked_users(self, *, limit=10, offset=0):
            return [{
                "user_id": 123, "username": None,
                "first_name": "Blocked", "last_name": None,
            }]

        def get_user_summary(self, user_id):
            return {
                "user_id": user_id, "username": None,
                "first_name": "Blocked", "last_name": None,
                "is_blocked": self.blocked,
            }

        def set_blocked(self, user_id, blocked, *, admin_id=None):
            self.blocked = blocked

    repository = Repository()
    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=repository)
    callback = next(
        callback for predicate, callback in bot.callback_handlers
        if predicate(SimpleNamespace(data="nvunblock:select:123"))
    )
    actor = SimpleNamespace(id=2021352821)
    chat = SimpleNamespace(id=-5469507329)
    callback(SimpleNamespace(
        id="select", data="nvunblock:select:123", from_user=actor,
        message=SimpleNamespace(chat=chat, message_id=91),
    ))
    cancel_button = bot.edits[-1][1]["reply_markup"].keyboard[0][1]
    token = cancel_button.callback_data.rsplit(":", 1)[1]
    callback(SimpleNamespace(
        id="cancel", data=f"nvunblock:cancel:{token}", from_user=actor,
        message=SimpleNamespace(chat=chat, message_id=91),
    ))

    assert repository.blocked is True
    assert bot.sent_messages == []
    assert bot.edits[-1][0] == "Разблокировка отменена."


def test_repeated_block_is_noop_and_does_not_notify_or_write_again(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class Repository:
        def __init__(self):
            self.blocked = True
            self.actions = []

        def get_user_summary(self, user_id):
            return {"is_blocked": self.blocked}

        def set_blocked(self, user_id, blocked, *, admin_id=None):
            self.actions.append((user_id, blocked, admin_id))
            self.blocked = blocked

    repository = Repository()
    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=repository)
    admin = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/block 123",
    )

    bot.registered["block"][1](admin)

    assert bot.replies[-1][1] == "Пользователь уже в чёрном списке."
    assert repository.actions == []
    assert bot.sent_messages == []


def test_quick_user_and_unblock_commands_are_registered_and_dispatched(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class Repository:
        def get_user_summary(self, user_id):
            return {
                "user_id": user_id, "username": None, "first_name": "Quick",
                "last_name": "User", "activity_24h": {}, "rejection_categories_24h": {},
                "admin_actions_24h": [], "is_blocked": True, "mute_until": None,
                "mute_count_24h": 0, "muted_attempts_24h": 0,
                "rejected_messages_24h": 0,
            }

        def set_blocked(self, user_id, blocked, *, admin_id=None):
            self.changed = (user_id, blocked, admin_id)

    repository = Repository()
    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=repository)
    predicate, callback = bot.extra_message_handlers[0]
    admin = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/user_123",
    )

    assert predicate(admin)
    callback(admin)
    assert "Telegram ID: <code>123</code>" in bot.replies[-1][1]

    admin.text = "/unblock_123"
    assert predicate(admin)
    callback(admin)
    assert repository.changed == (123, False, 2021352821)
    assert "разблокирован" in bot.replies[-1][1]


def test_blacklist_does_not_show_next_page_for_exactly_five_users(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class Repository:
        def list_blocked_users(self, *, limit=10, offset=0):
            users = [
                {"user_id": index, "username": None, "first_name": f"User{index}", "last_name": None}
                for index in range(5)
            ]
            return users[offset:offset + limit]

    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=Repository())
    admin = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/blacklist",
    )
    bot.registered["blacklist"][1](admin)
    markup = bot.replies[-1][2]["reply_markup"]
    assert all(
        button.text != "Вперёд"
        for row in markup.keyboard for button in row
    )


def test_block_invalid_id_keeps_usage_hint(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))
    class Repository:
        pass

    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=Repository())
    admin = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/block abc",
    )

    bot.registered["block"][1](admin)

    assert bot.replies[-1][1] == "Использование: /block TELEGRAM_ID"


def test_unmute_command_uses_shared_moderation_action(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class Repository:
        def __init__(self):
            self.actions = []

        def unmute_user(self, user_id, *, admin_id=None):
            self.actions.append((user_id, admin_id))
            return True

    repository = Repository()
    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=repository)
    admin = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/unmute 123",
    )

    bot.registered["unmute"][1](admin)

    assert repository.actions == [(123, 2021352821)]
    assert bot.replies[-1][1] == "Временный мут пользователя 123 снят."


def test_blacklist_shows_next_page_when_eleventh_user_exists(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class Repository:
        def list_blocked_users(self, *, limit=10, offset=0):
            return [
                {"user_id": index, "username": None, "first_name": f"User{index}", "last_name": None}
                for index in range(11)
            ][offset:offset + limit]

    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=Repository())
    admin = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/blacklist",
    )
    bot.registered["blacklist"][1](admin)
    markup = bot.replies[-1][2]["reply_markup"]

    assert any(
        button.text == "Вперёд"
        for row in markup.keyboard for button in row
    )


def test_user_card_displays_block_timestamp_and_actor(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class Repository:
        def get_user_summary(self, user_id):
            return {
                "user_id": user_id, "username": "blocked_user",
                "first_name": "Blocked", "last_name": "Person",
                "activity_24h": {}, "rejection_categories_24h": {},
                "admin_actions_24h": [], "is_blocked": True,
                "blocked_at": "2026-12-01T10:30:00+00:00", "blocked_by": 900,
                "mute_until": None, "mute_count_24h": 0,
                "muted_attempts_24h": 0, "rejected_messages_24h": 0,
            }

    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=Repository())
    admin = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/user 123",
    )

    bot.registered["user"][1](admin)

    rendered = bot.replies[-1][1]
    assert "<b>NEUROVIA · КАРТОЧКА</b>" in rendered
    assert "01.12.2026 13:30:00 МСК" in rendered
    assert "<code>900</code>" in rendered


def test_moderation_panel_has_user_buttons_and_page_navigation(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class Repository:
        users = [
            {
                "user_id": index, "username": None, "first_name": f"User{index}",
                "last_name": None, "is_blocked": False, "mute_until": None,
                "incoming_messages_24h": 3, "rejected_24h": 0, "mutes_24h": 0,
            }
            for index in range(21)
        ]

        def count_recent_users(self):
            return len(self.users)

        def list_recent_users(self, *, limit=20, offset=0):
            return self.users[offset:offset + limit]

    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=Repository())
    admin = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/moderation",
    )

    bot.registered["moderation"][1](admin)

    text, kwargs = bot.replies[-1][1], bot.replies[-1][2]
    assert "<b>NEUROVIA · МОДЕРАЦИЯ</b>" in text
    buttons = [button for row in kwargs["reply_markup"].keyboard for button in row]
    assert any(button.callback_data == "nvadmin:user:0" for button in buttons)
    assert any(button.callback_data == "nvadmin:moderation:1" for button in buttons)
    assert any(button.text == "1 / 3" for button in buttons)

def test_unblock_command_reports_repository_failure_instead_of_silence(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class BrokenRepository:
        def count_blocked_users(self):
            raise RuntimeError("database unavailable")

    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=BrokenRepository())
    admin = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/unblock@NEUR0VIA_bot",
    )

    predicate, handler = bot.registered["unblock"]
    assert predicate(admin)
    handler(admin)

    assert len(bot.replies) == 1
    assert "Не удалось загрузить список заблокированных" in bot.replies[0][1]



def test_admin_help_is_generated_from_catalogue_without_duplicate_commands(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))
    bot = FakeBot()
    register_admin_handlers(bot)
    admin = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
    )

    bot.registered["help"][1](admin)
    rendered = bot.replies[-1][1]
    assert "NEUROVIA · АДМИНИСТРАТИВНАЯ ПАНЕЛЬ" in rendered
    assert rendered.count("<code>/help</code>") == 1
    assert "<b>МОНИТОРИНГ</b>" in rendered
    assert "<b>МОДЕРАЦИЯ</b>" in rendered
    assert "/block ID" in rendered
    assert "/unblock ID" in rendered


def test_admin_command_catalogue_contains_usage_category_and_access_metadata():
    from security.admin.command_registry import COMMANDS, CONTROL_COMMANDS, render_command_help

    admin_help = render_command_help(COMMANDS, title="ADMIN")
    control_help = render_command_help(CONTROL_COMMANDS, title="CONTROL")

    assert all(command.name and command.description and command.category for command in COMMANDS)
    assert "/wipe" in control_help
    assert "Только владелец" in control_help
    assert "/user [ID|@username]" in admin_help
    assert "/users" in admin_help


def test_admin_is_visible_in_moderation_but_cannot_be_blocked(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class Repository:
        blocked_calls = []

        def count_recent_users(self):
            return 1

        def list_recent_users(self, *, limit=10, offset=0):
            return [{
                "user_id": 2021352821, "username": "admin",
                "first_name": "Neurovia", "last_name": "Admin",
                "is_blocked": False, "mute_until": None,
                "incoming_messages_24h": 3, "rejected_24h": 0, "mutes_24h": 0,
            }]

        def get_user_summary(self, user_id):
            return {
                "user_id": user_id, "username": "admin",
                "first_name": "Neurovia", "last_name": "Admin",
                "activity_24h": {"message:text": 3},
                "rejection_categories_24h": {}, "admin_actions_24h": [],
                "is_blocked": False, "blocked_at": None, "blocked_by": None,
                "mute_until": None, "mute_count_24h": 0,
                "muted_attempts_24h": 0, "rejected_messages_24h": 0,
            }

        def set_blocked(self, user_id, blocked, *, admin_id=None):
            self.blocked_calls.append((user_id, blocked, admin_id))

    repository = Repository()
    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=repository)
    admin_message = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/moderation",
    )

    bot.registered["moderation"][1](admin_message)
    assert "ADMIN · санкции отключены" in bot.replies[-1][1]

    user_command = SimpleNamespace(
        from_user=admin_message.from_user,
        chat=admin_message.chat,
        text="/user 2021352821",
    )
    bot.registered["user"][1](user_command)
    card_text, card_kwargs = bot.replies[-1][1], bot.replies[-1][2]
    assert "Роль: <b>ADMIN</b>" in card_text
    callbacks = [
        button.callback_data
        for row in card_kwargs["reply_markup"].keyboard
        for button in row
    ]
    assert not any(value == "nvmod:block:2021352821" for value in callbacks)

    block_command = SimpleNamespace(
        from_user=admin_message.from_user,
        chat=admin_message.chat,
        text="/block 2021352821",
    )
    bot.registered["block"][1](block_command)
    assert bot.replies[-1][1] == "Администратор исключён из санкций."
    assert repository.blocked_calls == []


def test_monthly_users_command_and_callback_pagination(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class MonthlyRepository:
        def count_monthly_users(
            self, *, days=30, exclude_user_ids=None, only_user_ids=None
        ):
            assert days == 30
            if only_user_ids is not None:
                assert only_user_ids == {2021352821}
                return 1
            assert exclude_user_ids == {2021352821}
            return 11

        def find_user_id_by_username(self, username):
            assert username == "@tester"
            return 777

        def list_monthly_users(
            self, *, limit=10, offset=0, days=30,
            exclude_user_ids=None, only_user_ids=None,
        ):
            if only_user_ids is not None:
                assert only_user_ids == {2021352821}
                return [{
                    "user_id": 2021352821, "username": "admin",
                    "first_name": "Admin", "last_name": None,
                    "is_blocked": False, "mute_until": None,
                    "total_messages": 0, "last_seen_at": None,
                }]
            assert exclude_user_ids == {2021352821}
            return [
                {
                    "user_id": user_id,
                    "username": f"user{user_id}",
                    "first_name": f"User{user_id}",
                    "last_name": None,
                    "is_blocked": False,
                    "mute_until": None,
                    "total_messages": 3,
                }
                for user_id in range(offset + 1, min(offset + limit, 11) + 1)
            ]

        def get_user_summary(self, user_id):
            return {
                "user_id": user_id, "username": "tester", "first_name": "Test",
                "last_name": None, "first_seen_at": None, "last_seen_at": None,
                "total_messages_30d": 3, "activity_24h": {},
                "rejection_categories_24h": {}, "admin_actions_24h": [],
                "is_blocked": False, "blocked_at": None, "blocked_by": None,
                "mute_until": None, "mute_count_24h": 0,
                "muted_attempts_24h": 0, "rejected_messages_24h": 0,
            }

    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=MonthlyRepository())
    admin_message = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/users",
    )
    bot.registered["users"][1](admin_message)
    assert "ПОЛЬЗОВАТЕЛИ (30 ДНЕЙ)" in bot.replies[-1][1]
    assert "Всего активных: <b>11</b>" in bot.replies[-1][1]
    buttons = [
        button.callback_data
        for row in bot.replies[-1][2]["reply_markup"].keyboard
        for button in row
    ]
    assert "nvadmin:users:1" in buttons

    call = SimpleNamespace(
        id="monthly-page",
        data="nvadmin:users:1",
        from_user=admin_message.from_user,
        message=SimpleNamespace(
            chat=admin_message.chat,
            message_id=99,
        ),
    )
    predicate, callback = next(
        pair for pair in bot.callback_handlers
        if pair[0](call)
    )
    callback(call)
    assert "Страница 2 из 2" in bot.edits[-1][0]

    admin_call = SimpleNamespace(
        id="monthly-admins",
        data="nvadmin:admins:0",
        from_user=admin_message.from_user,
        message=SimpleNamespace(chat=admin_message.chat, message_id=99),
    )
    predicate, callback = next(
        pair for pair in bot.callback_handlers if pair[0](admin_call)
    )
    callback(admin_call)
    assert "АДМИНИСТРАТОРЫ (30 ДНЕЙ)" in bot.edits[-1][0]
    assert "ID: <code>2021352821</code>" in bot.edits[-1][0]
    admin_buttons = [
        button.callback_data
        for row in bot.edits[-1][1]["reply_markup"].keyboard
        for button in row
    ]
    assert "nvadmin:user:2021352821" in admin_buttons
    assert "nvadmin:users:0" in admin_buttons

    user_without_args = SimpleNamespace(
        from_user=admin_message.from_user,
        chat=admin_message.chat,
        text="/user",
    )
    bot.registered["user"][1](user_without_args)
    assert bot.replies[-1][1] == (
        "Использование: /user [TELEGRAM_ID|@username] "
        "(список пользователей: /users)"
    )
    assert "ПОЛЬЗОВАТЕЛИ (30 ДНЕЙ)" not in bot.replies[-1][1]


def test_user_command_resolves_username_and_renders_visit_statistics(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -5469507329)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({2021352821}))

    class UserRepository:
        def find_user_id_by_username(self, username):
            assert username == "@tester"
            return 777

        def get_user_summary(self, user_id):
            assert user_id == 777
            return {
                "user_id": user_id, "username": "tester", "first_name": "Test",
                "last_name": "User", "first_seen_at": "2026-11-01T10:00:00+00:00",
                "last_seen_at": "2026-12-12T10:00:00+00:00", "total_messages_30d": 12,
                "activity_24h": {}, "rejection_categories_24h": {},
                "admin_actions_24h": [], "is_blocked": False, "blocked_at": None,
                "blocked_by": None, "mute_until": None, "mute_count_24h": 0,
                "muted_attempts_24h": 0, "rejected_messages_24h": 0,
            }

    bot = FakeBot()
    register_admin_handlers(bot, moderation_repository=UserRepository())
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=2021352821),
        chat=SimpleNamespace(id=-5469507329),
        text="/user @tester",
    )
    bot.registered["user"][1](message)
    card = bot.replies[-1][1]
    assert "Telegram ID: <code>777</code>" in card
    assert "Первый визит:" in card
    assert "Последний визит:" in card
    assert "Обращений за 30 дней: <b>12</b>" in card
