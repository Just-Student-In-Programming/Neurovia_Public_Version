"""Регистрация пользовательских Telegram-обработчиков Neurovia."""

import re
import time

import config

from core.maintenance import get_maintenance_state
from handlers.admin_handlers import register_admin_handlers
from handlers.media_handlers import register_media_handlers
from handlers.message_handlers import register_message_handlers
from handlers.music_handlers import register_music_handlers
from handlers.popular_handlers import register_popular_handlers
from handlers.user_handlers import register_user_handlers
from presentation.telegram_delivery import safe_answer_callback_query
from security.admin.command_registry import COMMANDS
from services.artist_popular_service import ArtistPopularTracksService
from services.mode_manager import ModeManager


def _is_silent_chat(chat_id: int | None) -> bool:
    """Проверяет, нужно ли игнорировать входящие апдейты из этого чата."""
    return chat_id is not None and chat_id in config.SILENT_CHAT_IDS


_ADMIN_COMMAND_NAMES = frozenset(command.name.casefold() for command in COMMANDS)
_QUICK_ADMIN_COMMAND_RE = re.compile(r"^/(?:user|unblock)_\d+(?:@[A-Za-z0-9_]+)?(?:\s|$)", re.IGNORECASE)
_ADMIN_COMMAND_RE = re.compile(r"^/([A-Za-z0-9_]+)(?:@[A-Za-z0-9_]+)?(?:\s|$)")


def is_allowed_silent_admin_command(message) -> bool:
    """Разрешает в Silent Chat только команды каталога от ID администраторов."""
    actor_id = getattr(getattr(message, "from_user", None), "id", None)
    if not isinstance(actor_id, int) or isinstance(actor_id, bool):
        return False
    if actor_id not in config.ADMIN_IDS:
        return False

    text = getattr(message, "text", None)
    if not isinstance(text, str):
        return False
    if _QUICK_ADMIN_COMMAND_RE.match(text):
        return True

    match = _ADMIN_COMMAND_RE.match(text)
    return bool(match and match.group(1).casefold() in _ADMIN_COMMAND_NAMES)


def is_allowed_silent_callback(call) -> bool:
    """Разрешает callback админских интерфейсов; проверка прав остаётся в хендлерах."""
    data = str(getattr(call, "data", "") or "")
    return data.startswith(("nvadmin:", "nvmod:"))


def _is_silent_chat_callback(call) -> bool:
    """Проверяет, блокируется ли callback фильтром Silent Chat."""
    message = getattr(call, "message", None)
    chat = getattr(message, "chat", None)
    chat_id = getattr(chat, "id", None)
    return _is_silent_chat(chat_id) and not is_allowed_silent_callback(call)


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
    subscription_handlers=None,
):
    """Подключает музыкальные, мультимедийные и пользовательские обработчики."""
    music_pending = ModeManager(ttl_seconds=30 * 60)

    def should_block_message(message) -> bool:
        if get_maintenance_state()["enabled"]:
            return True
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        return _is_silent_chat(chat_id) and not is_allowed_silent_admin_command(message)

    @bot.message_handler(
        func=should_block_message,
        content_types=[
            "text", "audio", "document", "photo", "sticker", "video", "voice",
            "animation", "video_note", "contact", "location", "venue", "poll",
            "dice", "new_chat_members", "left_chat_member", "new_chat_title",
            "new_chat_photo", "delete_chat_photo", "group_chat_created",
            "supergroup_chat_created", "channel_chat_created", "migrate_to_chat_id",
            "migrate_from_chat_id", "pinned_message", "web_app_data",
        ],
    )
    def incoming_message_gate(message):
        if get_maintenance_state()["enabled"]:
            bot.reply_to(
                message,
                "🛠 Ведутся плановые технические работы. Скоро вернёмся!",
            )

    def should_block_callback(call) -> bool:
        if get_maintenance_state()["enabled"]:
            return True
        return _is_silent_chat_callback(call)

    @bot.callback_query_handler(func=should_block_callback)
    def incoming_callback_gate(call):
        if get_maintenance_state()["enabled"]:
            safe_answer_callback_query(
                bot,
                call.id,
                "🛠 Neurovia временно на техническом обслуживании.",
            )
        else:
            safe_answer_callback_query(
                bot,
                call.id,
                "Действие недоступно в этом чате.",
            )

    # Регистрируем общий фильтр обслуживания и Silent Chat до функциональных обработчиков.
    register_admin_handlers(
        bot,
        groq_client=groq_client,
        terminal_console=terminal_console,
        moderation_repository=moderation_repository,
    )

    shutdown_popular_search = None

    def cancel_popular_search(*, chat_id: int, actor_id: int | None = None) -> None:
        # Музыкальные и пользовательские обработчики используют общую отложенную
        # ссылку: регистрация Top-10 зависит от execute_music_search из музыкального модуля.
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

    start_handler = register_user_handlers(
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
    if subscription_handlers is not None:
        subscription_handlers.set_start_handler(start_handler)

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
        cancel_popular_search=cancel_popular_search,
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
            # Сначала инвалидируем поколения Top-10 и прекращаем новые запросы к источникам,
            # затем ожидаем завершения потенциально долгих загрузок музыки.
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
                # Техническое обслуживание приостанавливает новые операции, но приложение
                # остаётся запущенным. Инвалидируем текущие результаты Top-10,
                # не отключая сервис фоновых задач навсегда.
                shutdown_popular_search(cancel_all=True)
                popular_workers_stopped = None

        if popular_begin_error is not None:
            raise popular_begin_error
        if shutdown:
            return music_workers_stopped is True and popular_workers_stopped is True
        return None

    return cancel_all_music_searches


__all__ = [
    "register_handlers",
    "is_allowed_silent_admin_command",
    "is_allowed_silent_callback",
]
