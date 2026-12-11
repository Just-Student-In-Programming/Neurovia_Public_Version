"""Интерфейс Telegram и допуск апдейтов по обязательной подписке на канал."""

from __future__ import annotations

import logging

from telebot import types

import config
from core.request_context import mark_request_rejected
from presentation.telegram_delivery import safe_answer_callback_query

logger = logging.getLogger("neurovia.subscription")


class SubscriptionHandlers:
    """Управляет уведомлениями, callback-кнопками и общей проверкой подписки."""

    def __init__(self, bot, service) -> None:
        self.bot = bot
        self.service = service

    def _send_prompt(self, chat_id: int) -> None:
        markup = types.InlineKeyboardMarkup()
        markup.add(
            types.InlineKeyboardButton(
                "📢 Подписаться на канал",
                url=self.service.channel_url,
            )
        )
        markup.add(
            types.InlineKeyboardButton(
                "✅ Проверить подписку",
                callback_data="nvsub:check",
            )
        )
        self.bot.send_message(
            chat_id,
            "🔒 <b>Доступ временно ограничен</b>\n\n"
            "Чтобы пользоваться Neurovia, подпишись на наш канал, "
            "затем нажми «Проверить подписку».",
            parse_mode="HTML",
            reply_markup=markup,
        )

    def _send_unavailable(self, chat_id: int) -> None:
        """Сообщает о временной ошибке Telegram API и предлагает повторить проверку."""
        markup = types.InlineKeyboardMarkup()
        markup.add(
            types.InlineKeyboardButton(
                "🔄 Повторить проверку",
                callback_data="nvsub:check",
            )
        )
        self.bot.send_message(
            chat_id,
            "⚠️ <b>Не удалось проверить подписку</b>\n\n"
            "Telegram временно не отвечает. Доступ пока не изменён. "
            "Попробуй повторить проверку позже.",
            parse_mode="HTML",
            reply_markup=markup,
        )

    def admit_update(self, update) -> bool:
        """Проверяет подписку до функциональных обработчиков.

Администраторы и callback nvsub:check имеют узкие исключения; при недоступности
Telegram API доступ не предоставляется, а пользователю предлагается повторить проверку.
"""
        is_callback = isinstance(update, types.CallbackQuery)
        is_message = isinstance(update, types.Message)
        if not (is_callback or is_message) or not self.service.enabled:
            return True
        actor = getattr(update, "from_user", None)
        user_id = getattr(actor, "id", None)
        if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
            return True
        if user_id in config.ADMIN_IDS:
            return True
        if is_callback and getattr(update, "data", None) == "nvsub:check":
            return True

        result = self.service.check(user_id)
        if result == "subscribed":
            return True

        mark_request_rejected()
        chat = update.message if is_callback else update
        chat_id = getattr(getattr(chat, "chat", None), "id", None)
        if is_callback:
            safe_answer_callback_query(
                self.bot,
                update.id,
                "Не удалось проверить подписку. Попробуй ещё раз."
                if result == "unavailable"
                else "Сначала подпишись на канал.",
                show_alert=result == "unavailable",
            )
        if chat_id is not None:
            try:
                if result == "unavailable":
                    self._send_unavailable(chat_id)
                else:
                    self._send_prompt(chat_id)
            except Exception:
                logger.warning(
                    "subscription.prompt_failed | user_id=%s",
                    user_id,
                    exc_info=True,
                )
        return False

    def register_handlers(self) -> None:
        """Регистрирует callback принудительной проверки до функциональных callback."""

        @self.bot.callback_query_handler(
            func=lambda call: getattr(call, "data", None) == "nvsub:check"
        )
        def check_subscription_callback(call):
            user_id = getattr(getattr(call, "from_user", None), "id", None)
            if (
                not isinstance(user_id, int)
                or isinstance(user_id, bool)
                or user_id <= 0
            ):
                safe_answer_callback_query(
                    self.bot,
                    call.id,
                    "Не удалось определить пользователя.",
                    show_alert=True,
                )
                return

            if user_id not in config.ADMIN_IDS:
                result = self.service.check(user_id, force=True)
            else:
                result = "subscribed"

            if result == "subscribed":
                safe_answer_callback_query(
                    self.bot,
                    call.id,
                    "Подписка подтверждена. Доступ открыт.",
                )
                try:
                    self.bot.edit_message_text(
                        "✅ Подписка подтверждена. Neurovia снова доступна.",
                        chat_id=call.message.chat.id,
                        message_id=call.message.message_id,
                        reply_markup=types.InlineKeyboardMarkup(),
                    )
                except Exception:
                    logger.debug(
                        "Не удалось обновить сообщение проверки подписки.",
                        exc_info=True,
                    )
            elif result == "not_subscribed":
                safe_answer_callback_query(
                    self.bot,
                    call.id,
                    "Подписка пока не найдена.",
                    show_alert=True,
                )
            else:
                safe_answer_callback_query(
                    self.bot,
                    call.id,
                    "Telegram временно недоступен. Попробуй проверить подписку позже.",
                    show_alert=True,
                )


__all__ = ["SubscriptionHandlers"]
