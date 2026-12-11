"""Регистрация пользовательских Telegram-обработчиков Neurovia."""

import time

from core.maintenance import get_maintenance_state
from presentation.telegram_delivery import safe_answer_callback_query
from handlers.admin_handlers import register_admin_handlers
from handlers.media_handlers import register_media_handlers
from handlers.message_handlers import register_message_handlers
from handlers.music_handlers import register_music_handlers
from handlers.popular_handlers import register_popular_handlers
from handlers.user_handlers import register_user_handlers
from services.mode_manager import ModeManager
from services.artist_popular_service import ArtistPopularTracksService


def register_handlers(
    bot,
    ai_service,
    groq_client,
    music_service,
    lyrics_service,
    user_repository,
    request_guard=None,
    moderation_repository=None,
    terminal_console=None,
):
    """Подключает музыкальные, мультимедийные и пользовательские обработчики."""
    music_pending = ModeManager(ttl_seconds=30 * 60)

    def should_block_maintenance_message(message) -> bool:
        return bool(get_maintenance_state()["enabled"])

    @bot.message_handler(
        func=should_block_maintenance_message,
        content_types=[
            "text", "audio", "document", "photo", "sticker", "video", "voice",
            "animation", "video_note", "contact", "location", "venue",
        ],
    )
    def maintenance_message_gate(message):
        bot.reply_to(
            message,
            "🛠 Ведутся плановые технические работы. Скоро вернёмся!",
        )

    @bot.callback_query_handler(
        func=lambda _call: bool(get_maintenance_state()["enabled"])
    )
    def maintenance_callback_gate(call):
        safe_answer_callback_query(bot, 
            call.id,
            "🛠 Neurovia временно на техническом обслуживании.",
        )

    # Register the global maintenance gate before feature-specific callbacks.
    register_admin_handlers(
        bot,
        groq_client=groq_client,
        terminal_console=terminal_console,
        moderation_repository=moderation_repository,
    )

    shutdown_popular_search = None

    def cancel_popular_search(*, chat_id: int, actor_id: int | None = None) -> None:
        # Music and user handlers share this deferred reference because
        # Top-10 registration needs execute_music_search from music handlers.
        if shutdown_popular_search is not None:
            shutdown_popular_search(chat_id=chat_id, actor_id=actor_id)

    (
        execute_music_search,
        handle_music_refinement,
        cancel_music_search,
    ) = register_music_handlers(
        bot,
        ai_service,
        music_service,
        lyrics_service,
        music_pending,
        request_guard=request_guard,
        cancel_popular_search=cancel_popular_search,
    )

    register_user_handlers(
        bot,
        ai_service,
        user_repository,
        music_pending,
        music_service=music_service,
        on_music_search=execute_music_search,
        cancel_music_search=cancel_music_search,
        cancel_popular_search=cancel_popular_search,
        request_guard=request_guard,
    )

    shutdown_popular_search = register_popular_handlers(
        bot,
        execute_music_search,
        artist_service=ArtistPopularTracksService(
            cache=getattr(music_service, "_music_cache", None),
        ),
        request_guard=request_guard,
        music_pending=music_pending,
    )

    register_media_handlers(
        bot,
        ai_service,
        groq_client,
        music_service,
        on_music_search=execute_music_search,
        cancel_music_search=cancel_music_search,
        request_guard=request_guard,
    )

    register_message_handlers(
        bot,
        ai_service,
        music_pending,
        execute_music_search,
        handle_music_refinement=handle_music_refinement,
        cancel_music_search=cancel_music_search,
        request_guard=request_guard,
    )

    def cancel_all_music_searches(
        chat_id: int | None = None,
        *,
        actor_id: int | None = None,
        shutdown: bool = False,
        wait_timeout: float = 5.0,
    ) -> bool | None:
        music_workers_stopped = None
        shutdown_deadline = time.monotonic() + max(0.0, wait_timeout)
        popular_begin_error = None
        if shutdown:
            # Invalidate Top-10 generations and stop accepting provider work
            # before waiting for potentially long music downloads to finish.
            try:
                shutdown_popular_search(wait_timeout=0.0)
            except Exception as exc:
                popular_begin_error = exc

        try:
            music_workers_stopped = cancel_music_search(
                chat_id,
                actor_id=actor_id,
                shutdown=shutdown,
                wait_timeout=wait_timeout,
            )
        finally:
            if shutdown:
                popular_workers_stopped = shutdown_popular_search(
                    wait_timeout=max(0.0, shutdown_deadline - time.monotonic())
                )
            elif chat_id is not None:
                shutdown_popular_search(
                    chat_id=chat_id,
                    actor_id=actor_id,
                )
                popular_workers_stopped = None
            else:
                # Maintenance pauses new work but the application remains
                # online. Invalidate existing Top-10 results without disabling
                # the worker service permanently.
                shutdown_popular_search(cancel_all=True)
                popular_workers_stopped = None

        if popular_begin_error is not None:
            raise popular_begin_error
        if shutdown:
            return music_workers_stopped is True and popular_workers_stopped is True
        return None

    return cancel_all_music_searches


__all__ = ["register_handlers"]
