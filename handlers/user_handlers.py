"""Telegram-обработчики пользовательских команд, меню и событий аккаунта."""

import logging
import random
import re

from collections.abc import Callable
from telebot import types

import config
from handlers.common import log_incoming, process_ai_message
from handlers.keyboards import (
    HELP_BUTTON,
    JOKE_BUTTON,
    RESET_HISTORY_BUTTON,
    build_main_keyboard,
)
from prompts.content import JOKE_TOPICS
from services.mode_manager import ModeManager


logger = logging.getLogger(__name__)
user_logger = logging.getLogger("neurovia.user")


def _user_label(user) -> str:
    """Формирует описание пользователя с доступными данными Telegram."""
    if user is None:
        return "Неизвестный пользователь"

    parts = []

    full_name = " ".join(
        value
        for value in (
            getattr(user, "first_name", None),
            getattr(user, "last_name", None),
        )
        if value
    )
    if full_name:
        parts.append(f"Имя: {full_name}")

    username = getattr(user, "username", None)
    if username:
        parts.append(f"Username: @{username}")

    user_id = getattr(user, "id", None)
    if user_id is not None:
        parts.append(f"ID: {user_id}")
    return " | ".join(parts)


def _valid_actor_id(value) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value > 0
    )


def _clear_input_mode(music_pending: ModeManager, chat_id: int, actor_id) -> None:
    """Clear only the sender's pending input mode, including anonymous scope."""
    scope_actor_id = actor_id if _valid_actor_id(actor_id) else 0
    music_pending.pop((chat_id, scope_actor_id), None)


def register_user_handlers(
    bot,
    ai_service,
    user_repository,
    music_pending: ModeManager,
    music_service=None,
    cancel_music_search: Callable[..., None] | None = None,
    cancel_popular_search: Callable[..., None] | None = None,
    on_music_search=None,
    request_guard=None,
) -> Callable[..., None]:
    """Регистрирует пользовательские команды и возвращает обработчик /start."""

    # Команда /start.
    @bot.message_handler(commands=["start"])
    def send_welcome(message, *, user_override=None, reply=True):
        user = (
            user_override
            if user_override is not None
            else getattr(message, "from_user", None)
        )
        actor_id = getattr(user, "id", None)

        def deliver(text, markup):
            if reply:
                bot.reply_to(message, text, reply_markup=markup)
            else:
                bot.send_message(
                    message.chat.id,
                    text,
                    reply_markup=markup,
                )

        _clear_input_mode(music_pending, message.chat.id, actor_id)
        if _valid_actor_id(actor_id):
            if cancel_music_search is not None:
                cancel_music_search(message.chat.id, actor_id=actor_id)
            if cancel_popular_search is not None:
                cancel_popular_search(
                    chat_id=message.chat.id,
                    actor_id=actor_id,
                )

        if user is None or not _valid_actor_id(actor_id):
            user_logger.info(log_incoming(message, "команду /start"))
            deliver(
                "Привет! не стоило тебе этого делать...",
                build_main_keyboard(message.chat.id),
            )
            return

        user_id = str(actor_id)
        parts = (getattr(message, "text", "") or "").split(maxsplit=1)
        payload = parts[1].strip() if len(parts) > 1 else ""
        source_aliases = {
            "tiktok": "tiktok",
            "yt": "youtube",
            "youtube": "youtube",
            "instagram": "instagram",
            "telegram": "telegram",
            "referral": "referral",
        }
        source = (
            source_aliases.get(payload.casefold())
            if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", payload)
            else None
        )
        if source is None:
            status, updated = user_repository.register_start(user_id)
        else:
            status, updated = user_repository.register_start(
                user_id,
                source=source,
            )

        if status == "new":
            welcome_text = (
                "Здравствуйте. Я Neurovia — AI-ассистент для диалога, "
                "работы с информацией и музыкой.\n\n"
                "Задайте вопрос или выберите функцию в меню."
            )
        elif status == "recent":
            welcome_text = (
                "Neurovia уже готов к работе.\n"
                "Продолжайте диалог или выберите нужную функцию в меню. "
                "Чем могу помочь?"
            )
        else:
            welcome_text = (
                "С возвращением. Neurovia готов к работе. "
                f"Вы уже обращались ко мне {updated.get('start_count', 1)} раз. "
                "Чем могу помочь?"
            )

        if user_override is None:
            user_logger.info(log_incoming(message, "команду /start"))
        else:
            user_logger.info(
                "subscription.start_resumed | chat=%s user=%s",
                message.chat.id,
                actor_id,
            )

        markup = build_main_keyboard(message.chat.id)

        deliver(welcome_text, markup)

    # Кнопка помощи.
    @bot.message_handler(commands=["help"])
    @bot.message_handler(
        func=lambda message: message.text in {HELP_BUTTON, "Помощь"}
    )
    def help_button(message):
        actor_id = getattr(getattr(message, "from_user", None), "id", None)
        _clear_input_mode(music_pending, message.chat.id, actor_id)
        if _valid_actor_id(actor_id) and cancel_music_search is not None:
            cancel_music_search(
                message.chat.id,
                actor_id=actor_id,
                clear_awaiting_clue=True,
            )
        if _valid_actor_id(actor_id) and cancel_popular_search is not None:
            cancel_popular_search(chat_id=message.chat.id, actor_id=actor_id)
        user_logger.info(
            log_incoming(
                message,
                "нажатие кнопки «Возможности»",
            )
        )

        help_text = (
            "<b>NEUROVIA — ВОЗМОЖНОСТИ</b>\n\n"
            "<b>Общение и работа</b>\n"
            "Вопросы, обучение, решение задач, программирование, "
            "работа с текстами и идеями.\n\n"
            "<b>Музыка</b>\n"
            "• Поиск и загрузка аудио.\n"
            "• Поиск текста песни и продолжение по фрагменту.\n"
            "• Популярные композиции исполнителей.\n\n"
            "<b>Медиа</b>\n"
            "• Голосовые сообщения: распознавание музыки или речи.\n"
            "• Фотографии: анализ изображения и распознавание текста.\n"
            "• Стикеры: описание содержания, эмоций и действий.\n\n"
            "<b>Команды</b>\n"
            "<code>/start</code> — главное меню\n"
            "<code>/help</code> — эта справка\n"
            "<code>/music</code> — музыкальное меню\n"
            "<code>/reset</code> — очистить историю диалога\n"
            "<code>/cancel</code> — отменить музыкальную операцию\n\n"
            "Выберите функцию в меню или отправьте сообщение."
        )
        bot.reply_to(
            message,
            help_text,
            parse_mode="HTML",
            reply_markup=build_main_keyboard(message.chat.id),
        )

    # Кнопка генерации шутки.
    @bot.message_handler(
        func=lambda message: message.text in {JOKE_BUTTON, "Расскажи шутку"}
    )
    def joke_button(message):
        chat_id = message.chat.id
        actor_id = getattr(getattr(message, "from_user", None), "id", None)
        _clear_input_mode(music_pending, chat_id, actor_id)
        if _valid_actor_id(actor_id) and cancel_music_search is not None:
            cancel_music_search(
                chat_id,
                actor_id=actor_id,
                clear_awaiting_clue=True,
            )
        if _valid_actor_id(actor_id) and cancel_popular_search is not None:
            cancel_popular_search(chat_id=chat_id, actor_id=actor_id)
        topic = random.choice(JOKE_TOPICS)

        try:
            recent_jokes = [
                item["content"][:200]
                for item in ai_service.history.get(chat_id)
                if item.get("role") == "assistant"
                and isinstance(item.get("content"), str)
            ][-3:]

        except Exception:
            logger.exception(
                "Не удалось получить предыдущие шутки чата %s.",
                chat_id,
            )
            recent_jokes = []

        prompt = f"Расскажи шутку на тему: {topic}."

        if recent_jokes:
            prompt += (
                " Не повторяй недавние шутки:\n"
                + "\n".join(recent_jokes)
            )

        process_ai_message(
            bot,
            ai_service,
            chat_id,
            prompt,
            on_music_search=on_music_search,
            force_role="comedian",
            request_guard=request_guard,
            actor_id=getattr(message.from_user, "id", None),
            actor_name=(
                getattr(message.from_user, "first_name", None)
                or getattr(message.from_user, "username", None)
            ),
            on_admitted=lambda: user_logger.info(
                log_incoming(message, "нажатие кнопки «Расскажи шутку»")
            ),
        )

    # Сброс памяти.
    @bot.message_handler(
        func=lambda message: message.text in {RESET_HISTORY_BUTTON, "Сбросить память"}
    )
    @bot.message_handler(commands=["reset"])
    def reset_memory(message):
        chat_id = message.chat.id
        actor_id = getattr(getattr(message, "from_user", None), "id", None)
        _clear_input_mode(music_pending, chat_id, actor_id)

        user_logger.info(
            log_incoming(
                message,
                "команду /reset или кнопку сброса памяти",
            )
        )

        if not _valid_actor_id(actor_id):
            bot.reply_to(
                message,
                "Не удалось определить пользователя Telegram. История и музыкальные сессии не изменены.",
            )
            return

        if cancel_music_search is not None:
            cancel_music_search(chat_id, actor_id=actor_id)
        if cancel_popular_search is not None:
            cancel_popular_search(chat_id=chat_id, actor_id=actor_id)

        ai_service.reset_history(chat_id, actor_id)

        reset_message = "Память диалога полностью очищена!"
        if chat_id < 0 and isinstance(actor_id, int) and actor_id > 0:
            reset_message = (
                "Твои сообщения и ответы удалены из истории. "
                "Общая память группы и переписка остальных участников сохранены. "
                "Старые записи без автора оставить пришлось — их нельзя безопасно отнести к конкретному человеку."
            )

        bot.reply_to(
            message,
            reset_message,
        )

        if message.text and message.text.split("@")[0] == "/reset":
            try:
                bot.delete_message(
                    chat_id,
                    message.message_id,
                )
            except Exception:
                logger.debug(
                    "Не удалось удалить команду /reset в чате %s.",
                    chat_id,
                )

    # Изменение статуса бота пользователем.
    @bot.my_chat_member_handler()
    def handle_my_chat_member(
        update: types.ChatMemberUpdated,
    ):
        user_info = _user_label(update.from_user)

        if update.new_chat_member.status == "kicked":
            actor_id = getattr(update.from_user, "id", None)
            if cancel_music_search is not None:
                try:
                    is_group_chat = int(update.chat.id) < 0
                except (TypeError, ValueError):
                    is_group_chat = False

                if is_group_chat:
                    # my_chat_member describes the bot's own membership.
                    # Once removed, every song-search/download session for
                    # this group must be invalidated, not just the admin's.
                    cancel_music_search(update.chat.id)
                    if cancel_popular_search is not None:
                        cancel_popular_search(chat_id=update.chat.id)
                elif _valid_actor_id(actor_id):
                    cancel_music_search(update.chat.id, actor_id=actor_id)
                    if cancel_popular_search is not None:
                        cancel_popular_search(
                            chat_id=update.chat.id,
                            actor_id=actor_id,
                        )

            logger.warning(
                "Пользователь %s заблокировал бота.",
                user_info,
            )

            # Уведомляем администратора в Telegram: одной записи в логе
            # недостаточно, поскольку блокировка может остаться незамеченной.
            if config.ADMIN_CHAT_ID:
                try:
                    bot.send_message(
                        config.ADMIN_CHAT_ID,
                        "Пользователь заблокировал Neurovia.\n"
                        f"Пользователь: {user_info}\n"
                        f"Chat ID: {update.chat.id}",
                    )
                    logger.info(
                        "Администратор уведомлён о блокировке бота пользователем %s.",
                        user_info,
                    )
                except Exception as exc:
                    # Telegram возвращает 403, если сам получатель уведомления
                    # заблокировал бота. Это ожидаемое ограничение API, а не
                    # ошибка обработки события блокировки другим пользователем.
                    error_code = getattr(exc, "error_code", None)
                    description = str(getattr(exc, "description", exc))

                    if error_code == 403 and "blocked by the user" in description.lower():
                        logger.warning(
                            "Не удалось отправить уведомление о блокировке %s: "
                            "получатель ADMIN_CHAT_ID (%s) заблокировал бота. "
                            "Проверь ADMIN_CHAT_ID или разблокируй бота в аккаунте администратора.",
                            user_info,
                            config.ADMIN_CHAT_ID,
                        )
                    else:
                        logger.exception(
                            "Не удалось уведомить администратора о блокировке бота пользователем %s.",
                            user_info,
                        )
            else:
                logger.warning(
                    "ADMIN_CHAT_ID не настроен: уведомление о блокировке %s не отправлено.",
                    user_info,
                )

        elif (
            update.new_chat_member.status == "member"
            and update.old_chat_member.status == "kicked"
        ):
            logger.info(
                "Пользователь %s разблокировал бота.",
                user_info,
            )

            if config.ADMIN_CHAT_ID:
                try:
                    bot.send_message(
                        config.ADMIN_CHAT_ID,
                        "Пользователь снова разблокировал Neurovia.\n"
                        f"Пользователь: {user_info}\n"
                        f"Chat ID: {update.chat.id}",
                    )
                    logger.info(
                        "Администратор уведомлён о разблокировке бота пользователем %s.",
                        user_info,
                    )
                except Exception as exc:
                    error_code = getattr(exc, "error_code", None)
                    description = str(getattr(exc, "description", exc))

                    if error_code == 403 and "blocked by the user" in description.lower():
                        logger.warning(
                            "Не удалось отправить уведомление о разблокировке %s: "
                            "получатель ADMIN_CHAT_ID (%s) заблокировал бота.",
                            user_info,
                            config.ADMIN_CHAT_ID,
                        )
                    else:
                        logger.exception(
                            "Не удалось уведомить администратора о разблокировке бота пользователем %s.",
                            user_info,
                        )
            else:
                logger.warning(
                    "ADMIN_CHAT_ID не настроен: уведомление о разблокировке %s не отправлено.",
                    user_info,
                )

    return send_welcome
