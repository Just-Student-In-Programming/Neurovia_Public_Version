"""Telegram text-message routing and AI/music request admission."""

import logging

from core.request_context import set_session_id
from handlers.common import get_message_actor_id, log_incoming, process_ai_message
from handlers.keyboards import SYSTEM_REPLY_BUTTONS

logger = logging.getLogger(__name__)
mode_logger = logging.getLogger("music.mode")
user_logger = logging.getLogger("neurovia.user")


def register_message_handlers(
    bot,
    ai_service,
    music_pending,
    execute_music_search,
    handle_music_refinement=None,
    cancel_music_search=None,
    request_guard=None,
) -> None:
    """Register the text-message handler and route accepted requests."""
    @bot.message_handler(content_types=["text"])
    def handle_text(message):
        chat_id = message.chat.id
        user_text = message.text or ""
        if not user_text.strip():
            return

        def log_accepted():
            user_logger.info(log_incoming(message, "текст"))

        user = getattr(message, "from_user", None)
        actor_id = get_message_actor_id(message)
        actor_name = (
            getattr(user, "first_name", None)
            or getattr(user, "username", None)
        ) if actor_id is not None else None
        actor_scope_id = (
            actor_id
            if isinstance(actor_id, int) and not isinstance(actor_id, bool) and actor_id > 0
            else 0
        )
        scope_key = (chat_id, actor_scope_id)
        action = music_pending.get(scope_key)

        # Specific commands and Reply-keyboard actions always outrank a
        # pending input mode. Their dedicated handlers run earlier; this is
        # the safe fallback for unknown commands or unhandled menu labels.
        if user_text.startswith("/") or user_text in SYSTEM_REPLY_BUTTONS:
            # A menu/system action must close a pending music-clue window before
            # its dedicated handler takes over this message.
            if handle_music_refinement is not None:
                handle_music_refinement(
                    chat_id,
                    user_text,
                    actor_id=actor_id,
                )
            music_pending.pop(scope_key, None)
            return

        # Background MusicSearchSession objects do not own text routing.
        # Only an explicitly selected ModeManager mode may route text to music.
        if action in {"continue", "search"} and user_text.strip().casefold() in {"назад", "отмена"}:
            mode_logger.info("mode.cancelled | mode=%s", action)
            if cancel_music_search is not None:
                cancel_music_search(chat_id, actor_id=actor_scope_id)
            else:
                music_pending.pop(scope_key, None)
            ai_service.clear_session(chat_id, actor_scope_id)
            log_accepted()
            bot.send_message(chat_id, "Музыкальный режим завершён.")
            return

        if action == "search":
            # Search is a one-shot mode and belongs only to its selecting user.
            music_pending.pop(scope_key, None)
            mode_logger.info("mode.consumed | mode=search")
            execute_music_search(chat_id, user_text, actor_id=actor_id, on_admitted=log_accepted)
            return

        if action == "continue":
            set_session_id(music_pending.get_session_id(scope_key))
            process_ai_message(
                bot,
                ai_service,
                chat_id,
                user_text,
                on_music_search=execute_music_search,
                force_role="singer",
                request_guard=request_guard,
                actor_id=actor_id,
                actor_name=actor_name,
                on_admitted=log_accepted,
            )
            return

        if handle_music_refinement is not None and handle_music_refinement(
            chat_id,
            user_text,
            actor_id=actor_id,
            on_admitted=log_accepted,
        ):
            return

        reply_message = getattr(message, "reply_to_message", None)
        routing_context = (
            getattr(reply_message, "text", None)
            or getattr(reply_message, "caption", None)
        )
        process_ai_message(
            bot,
            ai_service,
            chat_id,
            user_text,
            on_music_search=execute_music_search,
            request_guard=request_guard,
            actor_id=actor_id,
            actor_name=actor_name,
            on_admitted=log_accepted,
            routing_context=routing_context,
        )
