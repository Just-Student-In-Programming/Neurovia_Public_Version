import os
from unittest.mock import Mock

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-api-key")

import handlers as handlers_module
import core.bootstrap as bootstrap_module


class FakeBot:
    def __init__(self):
        self.message_handlers = []
        self.callback_handlers = []
        self.reply_to = Mock()
        self.answer_callback_query = Mock()

    def message_handler(self, **kwargs):
        def decorator(callback):
            self.message_handlers.append((kwargs, callback))
            return callback
        return decorator

    def callback_query_handler(self, **kwargs):
        def decorator(callback):
            self.callback_handlers.append((kwargs, callback))
            return callback
        return decorator


def _register_with_stubbed_components(monkeypatch):
    bot = FakeBot()

    def register_music(*_args, **_kwargs):
        return (
            Mock(name="execute_music_search"),
            Mock(name="handle_music_refinement"),
            Mock(name="cancel_music_search"),
        )

    for name in (
        "register_user_handlers",
        "register_popular_handlers",
        "register_media_handlers",
        "register_message_handlers",
    ):
        monkeypatch.setattr(handlers_module, name, Mock(name=name))
    monkeypatch.setattr(handlers_module, "register_music_handlers", register_music)

    handlers_module.register_handlers(
        bot=bot,
        ai_service=Mock(),
        groq_client=Mock(),
        music_service=Mock(),
        lyrics_service=Mock(),
        user_repository=Mock(),
    )
    return bot


def _message_filter(bot):
    return next(
        options["func"]
        for options, _callback in bot.message_handlers
        if options.get("content_types")
    )


def _message_gate(bot):
    return next(
        callback
        for options, callback in bot.message_handlers
        if options.get("content_types")
    )


def _callback_filter(bot):
    return next(options["func"] for options, _callback in bot.callback_handlers)


def _callback_gate(bot):
    return next(callback for _options, callback in bot.callback_handlers)


def test_message_gate_does_not_match_messages_when_maintenance_is_disabled(monkeypatch):
    bot = _register_with_stubbed_components(monkeypatch)
    monkeypatch.setattr(
        handlers_module,
        "get_maintenance_state",
        lambda: {"enabled": False},
    )
    message = Mock()

    assert _message_filter(bot)(message) is False
    bot.reply_to.assert_not_called()


def test_all_messages_are_blocked_during_maintenance(monkeypatch):
    bot = _register_with_stubbed_components(monkeypatch)
    monkeypatch.setattr(
        handlers_module,
        "get_maintenance_state",
        lambda: {"enabled": True},
    )
    message = Mock()

    assert _message_filter(bot)(message) is True
    _message_gate(bot)(message)
    bot.reply_to.assert_called_once()
    assert "технические работы" in bot.reply_to.call_args.args[1]


def test_callback_gate_does_not_match_callbacks_when_maintenance_is_disabled(monkeypatch):
    bot = _register_with_stubbed_components(monkeypatch)
    monkeypatch.setattr(
        handlers_module,
        "get_maintenance_state",
        lambda: {"enabled": False},
    )

    assert _callback_filter(bot)(Mock()) is False
    bot.answer_callback_query.assert_not_called()


def test_all_callbacks_are_blocked_during_maintenance(monkeypatch):
    bot = _register_with_stubbed_components(monkeypatch)
    monkeypatch.setattr(
        handlers_module,
        "get_maintenance_state",
        lambda: {"enabled": True},
    )
    call = Mock(id="callback-1")

    assert _callback_filter(bot)(call) is True
    _callback_gate(bot)(call)
    bot.answer_callback_query.assert_called_once()


def test_admin_and_moderation_callbacks_are_blocked_during_maintenance(monkeypatch):
    bot = _register_with_stubbed_components(monkeypatch)
    monkeypatch.setattr(
        handlers_module,
        "get_maintenance_state",
        lambda: {"enabled": True},
    )

    for callback_data in ("nvadmin:card:123", "nvmod:ban:123"):
        call = Mock(id=f"callback-{callback_data}", data=callback_data)
        assert _callback_filter(bot)(call) is True
        _callback_gate(bot)(call)

    assert bot.answer_callback_query.call_count == 2


def test_global_shutdown_invalidates_top10_before_waiting_for_music_workers(monkeypatch):
    bot = FakeBot()
    events = []

    def register_music(*_args, **_kwargs):
        def cancel_music(*_args, shutdown=False, **_kwargs):
            assert shutdown is True
            events.append("music_queue_cancel_and_join")
            return True

        return Mock(), Mock(), cancel_music

    def register_popular(*_args, **_kwargs):
        def stop_popular(*, wait_timeout=5.0, **_kwargs):
            events.append(
                "top10_invalidate_and_begin_stop"
                if wait_timeout == 0.0
                else "top10_join"
            )
            return True

        return stop_popular

    monkeypatch.setattr(handlers_module, "register_music_handlers", register_music)
    monkeypatch.setattr(handlers_module, "register_popular_handlers", register_popular)
    for name in (
        "register_user_handlers",
        "register_media_handlers",
        "register_message_handlers",
    ):
        monkeypatch.setattr(handlers_module, name, Mock(name=name))

    cancel_all = handlers_module.register_handlers(
        bot=bot,
        ai_service=Mock(),
        groq_client=Mock(),
        music_service=Mock(),
        lyrics_service=Mock(),
        user_repository=Mock(),
    )

    assert cancel_all(shutdown=True, wait_timeout=5.0) is True
    assert events == [
        "top10_invalidate_and_begin_stop",
        "music_queue_cancel_and_join",
        "top10_join",
    ]



def test_subscription_callback_registered_after_shared_maintenance_gate_is_blocked(monkeypatch):
    from handlers.subscription_handlers import SubscriptionHandlers

    bot = _register_with_stubbed_components(monkeypatch)
    monkeypatch.setattr(
        handlers_module,
        "get_maintenance_state",
        lambda: {"enabled": True},
    )
    service = Mock()
    subscription_handlers = SubscriptionHandlers(bot, service)
    subscription_handlers.register_handlers()

    call = Mock(id="subscription-during-maintenance", data="nvsub:check")
    first_options, first_handler = bot.callback_handlers[0]
    subscription_options, _subscription_handler = bot.callback_handlers[-1]

    assert first_options["func"](call) is True
    assert subscription_options["func"](call) is True

    # TeleBot dispatches the first matching callback handler; the central
    # maintenance gate must consume the update before subscription can resume.
    for options, handler in bot.callback_handlers:
        predicate = options.get("func")
        if predicate is None or predicate(call):
            handler(call)
            break

    bot.answer_callback_query.assert_called_once()
    service.check.assert_not_called()



def test_maintenance_precedes_subscription_and_moderation_admission(monkeypatch):
    monkeypatch.setattr(
        bootstrap_module,
        "get_maintenance_state",
        lambda: {"enabled": True},
    )
    subscription = Mock()
    subscription.admit_update.return_value = True
    moderation = Mock()
    moderation.admit_update.return_value = True
    update = Mock(data="nvsub:check")

    assert bootstrap_module._admit_update(
        update,
        subscription,
        moderation,
        Mock(),
    ) is True

    subscription.admit_update.assert_not_called()
    moderation.admit_update.assert_not_called()


def test_normal_admission_keeps_subscription_before_moderation(monkeypatch):
    monkeypatch.setattr(
        bootstrap_module,
        "get_maintenance_state",
        lambda: {"enabled": False},
    )
    subscription = Mock()
    subscription.admit_update.return_value = True
    moderation = Mock()
    moderation.admit_update.return_value = True
    update = Mock(data="ordinary")

    assert bootstrap_module._admit_update(
        update,
        subscription,
        moderation,
        "request-guard",
    ) is True

    subscription.admit_update.assert_called_once_with(update)
    moderation.admit_update.assert_called_once_with(update, "request-guard")


def test_subscription_check_callback_bypasses_only_moderation(monkeypatch):
    monkeypatch.setattr(
        bootstrap_module,
        "get_maintenance_state",
        lambda: {"enabled": False},
    )
    subscription = Mock()
    moderation = Mock()
    update = Mock(data="nvsub:check")

    assert bootstrap_module._admit_update(
        update,
        subscription,
        moderation,
        "request-guard",
    ) is True

    subscription.admit_update.assert_called_once_with(update)
    moderation.admit_update.assert_not_called()
