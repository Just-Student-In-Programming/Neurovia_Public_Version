"""Интерфейс Telegram и допуск апдейтов по обязательной подписке на канал."""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict, deque
from urllib.parse import urlsplit

from telebot import types

import config
from core.request_context import mark_request_rejected
from presentation.telegram_delivery import safe_answer_callback_query

logger = logging.getLogger("neurovia.subscription")

_PROMPT_COOLDOWN_SECONDS = 60.0
_CALLBACK_CHECK_COOLDOWN_SECONDS = 5.0
_COMPLETED_PROMPT_TTL_SECONDS = 60 * 60
_MAX_PROMPT_ENTRIES = 10_000
_MAX_COMPLETED_PROMPTS = 1_000
_GLOBAL_PROMPTS_PER_SECOND = 15


def _is_valid_channel_url(value: str | None) -> bool:
    """Проверяет безопасный формат публичной или пригласительной ссылки Telegram."""
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = urlsplit(value)
        return (
            parsed.scheme == "https"
            and parsed.hostname == "t.me"
            and parsed.port is None
            and not parsed.username
            and not parsed.password
            and parsed.path not in {"", "/"}
            and not parsed.query
            and not parsed.fragment
            and not any(character.isspace() for character in value)
        )
    except ValueError:
        return False


class SubscriptionHandlers:
    """Управляет уведомлениями, callback-кнопками и общей проверкой подписки."""

    def __init__(self, bot, service) -> None:
        self.bot = bot
        self.service = service
        self.start_handler = None
        self._completed_prompts: OrderedDict[tuple, float] = OrderedDict()
        self._prompt_times: OrderedDict[tuple[int, int, str], float] = OrderedDict()
        self._prompt_send_times: deque[float] = deque()
        self._callback_check_times: OrderedDict[int, float] = OrderedDict()
        self._completion_lock = threading.Lock()

    def set_start_handler(self, handler) -> None:
        """Подключает штатный обработчик /start для успешной проверки подписки."""
        self.start_handler = handler

    @staticmethod
    def _prune_ordered_times(values: OrderedDict, now: float, ttl: float) -> None:
        while values:
            _key, saved_at = next(iter(values.items()))
            if now - saved_at < ttl:
                break
            values.popitem(last=False)

    def _claim_prompt(self, key: tuple[int, int, str]) -> float | None:
        """Резервирует одно уведомление на пользователя и чат в пределах cooldown."""
        now = time.monotonic()
        with self._completion_lock:
            self._prune_ordered_times(
                self._prompt_times, now, _PROMPT_COOLDOWN_SECONDS
            )
            previous = self._prompt_times.get(key)
            if previous is not None and now - previous < _PROMPT_COOLDOWN_SECONDS:
                return None
            while (
                self._prompt_send_times
                and now - self._prompt_send_times[0] >= 1.0
            ):
                self._prompt_send_times.popleft()
            if len(self._prompt_send_times) >= _GLOBAL_PROMPTS_PER_SECOND:
                return None
            self._prompt_times[key] = now
            self._prompt_times.move_to_end(key)
            self._prompt_send_times.append(now)
            while len(self._prompt_times) > _MAX_PROMPT_ENTRIES:
                self._prompt_times.popitem(last=False)
            return now

    def _release_prompt(self, key: tuple[int, int, str], token: float) -> None:
        """Освобождает cooldown, если отправка уведомления завершилась ошибкой."""
        with self._completion_lock:
            if self._prompt_times.get(key) == token:
                self._prompt_times.pop(key, None)

    def _claim_callback_check(self, user_id: int) -> bool:
        """Ограничивает повторные принудительные проверки от одного пользователя."""
        now = time.monotonic()
        with self._completion_lock:
            self._prune_ordered_times(
                self._callback_check_times, now, _CALLBACK_CHECK_COOLDOWN_SECONDS
            )
            previous = self._callback_check_times.get(user_id)
            if previous is not None and now - previous < _CALLBACK_CHECK_COOLDOWN_SECONDS:
                return False
            self._callback_check_times[user_id] = now
            self._callback_check_times.move_to_end(user_id)
            while len(self._callback_check_times) > _MAX_PROMPT_ENTRIES:
                self._callback_check_times.popitem(last=False)
            return True

    def _is_prompt_completed(self, prompt_key: tuple) -> bool:
        now = time.monotonic()
        with self._completion_lock:
            self._prune_ordered_times(
                self._completed_prompts, now, _COMPLETED_PROMPT_TTL_SECONDS
            )
            return prompt_key in self._completed_prompts

    def _mark_prompt_completed(self, prompt_key: tuple) -> None:
        now = time.monotonic()
        with self._completion_lock:
            self._prune_ordered_times(
                self._completed_prompts, now, _COMPLETED_PROMPT_TTL_SECONDS
            )
            self._completed_prompts[prompt_key] = now
            self._completed_prompts.move_to_end(prompt_key)
            while len(self._completed_prompts) > _MAX_COMPLETED_PROMPTS:
                self._completed_prompts.popitem(last=False)

    def _forget_prompt_completed(self, prompt_key: tuple) -> None:
        with self._completion_lock:
            self._completed_prompts.pop(prompt_key, None)

    def _build_prompt_markup(self):
        """Создаёт клавиатуру с действующей ссылкой и callback проверки."""
        markup = types.InlineKeyboardMarkup()
        if _is_valid_channel_url(self.service.channel_url):
            markup.add(
                types.InlineKeyboardButton(
                    "📢 Подписаться на канал",
                    url=self.service.channel_url,
                )
            )
        else:
            logger.error(
                "subscription.prompt_invalid_channel_url | channel_id=%s",
                self.service.channel_id,
            )
        markup.add(
            types.InlineKeyboardButton(
                "✅ Проверить подписку",
                callback_data="nvsub:check",
            )
        )
        return markup

    def _send_prompt(self, chat_id: int) -> None:
        self.bot.send_message(
            chat_id,
            "🔒 <b>Доступ временно ограничен</b>\n\n"
            "Чтобы пользоваться Neurovia, подпишись на наш канал, "
            "затем нажми «Проверить подписку».",
            parse_mode="HTML",
            reply_markup=self._build_prompt_markup(),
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
        if result == "checking":
            if is_callback:
                safe_answer_callback_query(
                    self.bot,
                    update.id,
                    "Проверка подписки уже выполняется.",
                    show_alert=True,
                )
            # Do not consume the prompt cooldown: the owner of the in-flight
            # check will send the actionable join/error notice when it finishes.
            return False

        chat = update.message if is_callback else update
        chat_object = getattr(chat, "chat", None)
        chat_id = getattr(chat_object, "id", None)
        chat_type = getattr(chat_object, "type", None)
        if is_callback:
            safe_answer_callback_query(
                self.bot,
                update.id,
                "Не удалось проверить подписку. Попробуй ещё раз."
                if result == "unavailable"
                else "Сначала подпишись на канал.",
                show_alert=result == "unavailable",
            )
        if chat_id is not None and chat_type == "private":
            prompt_kind = "unavailable" if result == "unavailable" else "join"
            prompt_key = (chat_id, user_id, prompt_kind)
            prompt_token = self._claim_prompt(prompt_key)
            if prompt_token is None:
                return False
            try:
                if result == "unavailable":
                    self._send_unavailable(chat_id)
                else:
                    self._send_prompt(chat_id)
            except Exception as exc:
                self._release_prompt(prompt_key, prompt_token)
                logger.exception(
                    "subscription.prompt_failed | channel_id=%s user_id=%s "
                    "chat_id=%s error_type=%s",
                    self.service.channel_id,
                    user_id,
                    chat_id,
                    type(exc).__name__,
                )
        elif chat_id is not None:
            logger.info(
                "subscription.prompt_skipped_non_private | channel_id=%s "
                "user_id=%s chat_id=%s chat_type=%s",
                self.service.channel_id,
                user_id,
                chat_id,
                chat_type or "unknown",
            )
        return False

    def register_handlers(self) -> None:
        """Регистрирует callback принудительной проверки подписки."""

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

            chat = getattr(call, "message", None)
            chat_id = getattr(getattr(chat, "chat", None), "id", None)
            message_id = getattr(chat, "message_id", None)
            prompt_key = (chat_id, message_id, user_id)
            if self._is_prompt_completed(prompt_key):
                safe_answer_callback_query(
                    self.bot,
                    call.id,
                    "Подписка уже подтверждена.",
                )
                return

            is_admin = user_id in config.ADMIN_IDS
            if not is_admin and not self._claim_callback_check(user_id):
                safe_answer_callback_query(
                    self.bot,
                    call.id,
                    "Проверка уже выполняется. Подожди немного.",
                    show_alert=True,
                )
                return

            # Acknowledge before the Telegram API request so the client spinner
            # is not held for the provider's network timeout.
            safe_answer_callback_query(
                self.bot,
                call.id,
                "Проверяю подписку…" if not is_admin else "Доступ администратора подтверждён.",
            )
            result = (
                "subscribed"
                if is_admin
                else self.service.check(user_id, force=True)
            )

            if result == "subscribed":
                self._mark_prompt_completed(prompt_key)
                try:
                    self.bot.edit_message_text(
                        "✅ Подписка подтверждена. Neurovia снова доступна.",
                        chat_id=chat_id,
                        message_id=message_id,
                        reply_markup=types.InlineKeyboardMarkup(),
                    )
                except Exception:
                    logger.debug(
                        "Не удалось обновить сообщение проверки подписки.",
                        exc_info=True,
                    )

                if self.start_handler is not None:
                    try:
                        self.start_handler(
                            call.message,
                            user_override=call.from_user,
                            reply=False,
                        )
                    except Exception:
                        self._forget_prompt_completed(prompt_key)
                        logger.exception(
                            "subscription.start_resume_failed | "
                            "channel_id=%s user_id=%s chat_id=%s",
                            self.service.channel_id,
                            user_id,
                            chat_id,
                        )
            elif result == "not_subscribed":
                self._edit_check_message(
                    chat_id,
                    message_id,
                    "🔒 Подписка пока не найдена. Подпишись на канал и повтори проверку.",
                    self._build_prompt_markup(),
                )
            elif result == "checking":
                self._edit_check_message(
                    chat_id,
                    message_id,
                    "⏳ Проверка подписки уже выполняется. Подожди немного.",
                    getattr(chat, "reply_markup", None),
                )
            else:
                self._edit_check_message(
                    chat_id,
                    message_id,
                    "⚠️ Telegram временно не отвечает. Доступ не изменён — попробуй позже.",
                    getattr(chat, "reply_markup", None),
                )

    def _edit_check_message(
        self,
        chat_id: int | None,
        message_id: int | None,
        text: str,
        reply_markup,
    ) -> None:
        """Обновляет сообщение проверки после уже подтверждённого callback."""
        if chat_id is None or message_id is None:
            return
        try:
            self.bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=reply_markup,
            )
        except Exception:
            logger.debug(
                "Не удалось обновить сообщение проверки подписки.",
                exc_info=True,
            )


__all__ = ["SubscriptionHandlers"]
