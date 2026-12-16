"""Координирует допуск запросов, эскалацию нарушений и уведомления администраторов."""

from __future__ import annotations

import html
import logging
from collections import OrderedDict
from datetime import datetime
from threading import Lock
from time import monotonic

from telebot import types

import config
from core.request_context import defer_until_after_handler, mark_request_rejected, trace_id_var
from security.request_guard import GuardDecision


logger = logging.getLogger("security.moderation")

_MAX_WARNING_CACHE_ENTRIES = 10_000


def _prune_timed_cache(
    cache: OrderedDict[tuple[int, str], float],
    now: float,
    *,
    ttl: float,
) -> None:
    """Удаляет просроченные записи с начала очереди без полного обхода кэша."""
    while cache:
        _key, saved_at = next(iter(cache.items()))
        if now - saved_at < ttl:
            break
        cache.popitem(last=False)
    while len(cache) > _MAX_WARNING_CACHE_ENTRIES:
        cache.popitem(last=False)


_CATEGORY_LIMITS = {
    "text": config.REQUEST_GUARD_TEXT_RPM,
    "voice": config.REQUEST_GUARD_VOICE_RPM,
    "photo": config.REQUEST_GUARD_PHOTO_RPM,
    "music": config.REQUEST_GUARD_MUSIC_RPM,
    "music_search": config.REQUEST_GUARD_MUSIC_SEARCH_RPM,
    "sticker": config.REQUEST_GUARD_STICKER_RPM,
    "overall": config.REQUEST_GUARD_TOTAL_RPM,
}

_CATEGORY_LABELS = {
    "text": "текстовых запросов",
    "voice": "голосовых сообщений",
    "photo": "фото-запросов",
    "sticker": "стикеров",
    "music": "музыкальных запросов",
    "music_search": "поисковых запросов музыки",
    "overall": "всех входящих сообщений",
    "start": "команды /start и запуска меню",
    "help": "команды /help и помощи",
    "music_action": "команды и действий музыкального меню",
    "reset": "команды /reset и сброса истории",
    "cancel": "команды /cancel и отмены",
}


def _valid_user_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _format_delay(seconds: float) -> str:
    total = max(1, int(seconds + (1 if seconds % 1 else 0)))
    minutes, remainder = divmod(total, 60)
    if minutes and remainder:
        return f"{minutes} мин. {remainder} сек."
    if minutes:
        return f"{minutes} мин."
    return f"{remainder} сек."


def _remaining_mute_time(mute_until: str, *, now: datetime | None = None):
    """Возвращает локальное время окончания мута и фактическое оставшееся время."""
    until = datetime.fromisoformat(mute_until).astimezone(config.BOT_TZ)
    current = (now or datetime.now(config.BOT_TZ)).astimezone(config.BOT_TZ)
    remaining = (until - current).total_seconds()
    label = _format_delay(remaining) if remaining > 0 else "мут уже завершился"
    return until, label


class ModerationCoordinator:
    """Применяет сохранённые ограничения до обработчиков и учитывает каждый отказ."""

    def __init__(self, bot, repository) -> None:
        self.bot = bot
        self.repository = repository
        self._warning_lock = Lock()
        self._last_warning_at: OrderedDict[tuple[int, str], float] = OrderedDict()
        self._warning_events: OrderedDict[tuple[int, str], float] = OrderedDict()
        self._last_rejection_notice_at: OrderedDict[tuple[int, str], float] = OrderedDict()

    def admit_update(self, update, request_guard) -> bool:
        """Выполняется один раз на внешней границе обработки сообщений и callback."""
        is_callback = isinstance(update, types.CallbackQuery)
        is_message = isinstance(update, types.Message)
        if not is_callback and not is_message:
            logger.warning(
                "moderation.update_ignored | update_type=%s",
                type(update).__name__,
            )
            return True

        actor = getattr(update, "from_user", None)
        actor_id = getattr(actor, "id", None)
        chat = (
            getattr(getattr(update, "message", None), "chat", None)
            if is_callback else getattr(update, "chat", None)
        )
        chat_id = getattr(chat, "id", None)
        message_id = getattr(update, "message_id", None) if is_message else getattr(
            getattr(update, "message", None), "message_id", None
        )
        valid_chat_id = (
            isinstance(chat_id, int) and not isinstance(chat_id, bool) and chat_id != 0
        )
        valid_message_id = (
            isinstance(message_id, int)
            and not isinstance(message_id, bool)
            and message_id > 0
        )
        valid_callback_id = (
            isinstance(getattr(update, "id", None), str)
            and bool(getattr(update, "id", "").strip())
        )
        if (
            not _valid_user_id(actor_id)
            or not valid_chat_id
            or not valid_message_id
            or (is_callback and not valid_callback_id)
        ):
            logger.warning(
                "moderation.update_ignored | update_type=%s | reason=incomplete_telegram_fields",
                type(update).__name__,
            )
            return True
        content_type = getattr(update, "content_type", None) if is_message else None
        if is_message and not isinstance(content_type, str):
            logger.warning(
                "moderation.update_ignored | update_type=%s | reason=invalid_content_type",
                type(update).__name__,
            )
            return True
        is_new_user = False
        try:
            is_new_user = self.repository.register_user_if_new(
                actor_id,
                username=getattr(actor, "username", None),
                first_name=getattr(actor, "first_name", None),
                last_name=getattr(actor, "last_name", None),
            )
        except Exception:
            logger.exception("moderation.first_seen_registration_failed | user_id=%s", actor_id)

        # Администраторы получают те же предупреждения о порогах, но обходят отказы
        # по категориям и действиям, а также автоматические муты.
        if actor_id in config.ADMIN_IDS:
            total_decision = request_guard.try_acquire_total(
                actor_id,
                chat_id=chat_id,
                audit_rejection=False,
                defer_limit_warning=True,
            )
            if total_decision.limit_warning:
                request_guard.notify_limit_warning(actor_id, total_decision)
            try:
                profile = {
                    "username": getattr(actor, "username", None),
                    "first_name": getattr(actor, "first_name", None),
                    "last_name": getattr(actor, "last_name", None),
                }
                self.repository.record_activity(
                    actor_id,
                    action=f"message:{content_type}" if is_message else "callback",
                    limit=2_147_483_647,
                    **profile,
                )
                event_key = (
                    f"callback:{update.id}" if is_callback
                    else f"message:{chat_id}:{message_id}"
                )
                self.repository.record_user_event(actor_id, event_key=event_key)
                action = self._classify_action(update, is_callback=is_callback)
                category_policy = {
                    "text": (5, 5),
                    "photo": (3, 3),
                    "voice": (5, 5),
                    "sticker": (6, 6),
                }
                category_entry = (
                    category_policy.get(content_type)
                    if is_message and not (content_type == "text" and action is not None)
                    else None
                )
                if category_entry is not None:
                    category_limit, warning_at = category_entry
                    category_result = self.repository.record_activity(
                        actor_id,
                        action=f"category:{content_type}",
                        limit=category_limit,
                        warning_at=warning_at,
                        enforce_mute=False,
                        **profile,
                    )
                    if category_result.get("warning"):
                        self.handle_limit_warning(
                            actor_id, content_type, category_result["count_60s"],
                            category_limit, chat_id,
                            category_result.get("retry_after"),
                        )
                if action is not None:
                    action_name, action_limit = action
                    result = self.repository.record_activity(
                        actor_id, action=action_name, limit=action_limit, **profile,
                    )
                    warning_at = self._action_warning_threshold(action_name)
                    if result["count_60s"] == warning_at:
                        self._send_action_warning(
                            actor_id, chat_id, action_name,
                            result["count_60s"], action_limit,
                            result.get("retry_after"),
                        )
            except Exception:
                # Сбой мониторинга не должен мешать администратору пользоваться ботом.
                logger.exception("moderation.admin_activity_record_failed | user_id=%s", actor_id)
            return True

        try:
            access = self.repository.check_access(
                actor_id,
                username=getattr(actor, "username", None),
                first_name=getattr(actor, "first_name", None),
                last_name=getattr(actor, "last_name", None),
                count_muted_attempt=False,
            )
        except Exception:
            logger.exception("moderation.access_check_failed | user_id=%s", actor_id)
            return False

        if access["status"] == "blocked":
            if is_callback:
                try:
                    self.bot.answer_callback_query(update.id)
                except Exception:
                    logger.debug("Не удалось закрыть callback заблокированного пользователя.", exc_info=True)
            return False

        # SQLite — единственный общий источник счётчиков для обычных пользователей.
        # Общий счётчик RequestGuard используется для администраторов: они обходят
        # сохранённые санкции, но продолжают получать предупреждения о порогах.
        total_decision = None

        username = getattr(actor, "username", None)
        first_name = getattr(actor, "first_name", None)
        last_name = getattr(actor, "last_name", None)
        attempt_key = (
            f"callback:{update.id}" if is_callback
            else f"message:{chat_id}:{message_id}"
        )
        try:
            attempt = self.repository.record_incoming_attempt(
                actor_id, attempt_key=attempt_key, username=username,
                first_name=first_name, last_name=last_name,
                activity_action=f"message:{content_type}" if content_type else None,
            )
        except Exception:
            logger.exception("moderation.attempt_record_failed | user_id=%s", actor_id)
            return False

        attempt_status = attempt.get("status")
        if attempt_status in {"short_muted", "long_muted"}:
            self._send_mute_notice(chat_id or actor_id, attempt)
            if attempt.get("notify_admins"):
                self._notify_admins(actor_id, attempt)
            return False
        if attempt_status == "muted":
            # Уже действующий длительный мут подавляет повторные уведомления и санкции.
            # Callback-запросы закрываются без дополнительного сообщения пользователю.
            if is_callback:
                try:
                    self.bot.answer_callback_query(update.id)
                except Exception:
                    logger.debug("Не удалось закрыть callback пользователя под мутом.", exc_info=True)
            return False
        if attempt_status == "warn_8":
            self.handle_limit_warning(
                actor_id,
                "overall",
                int(attempt.get("count_60s", 0)),
                10,
                chat_id,
            )
        if attempt_status in {"muted", "duplicate"} or access["status"] == "muted":
            if is_callback:
                try:
                    self.bot.answer_callback_query(update.id)
                except Exception:
                    logger.debug("Не удалось закрыть callback пользователя под мутом.", exc_info=True)
            return False

        action = self._classify_action(update, is_callback=is_callback)

        # Бюджеты категорий контента сохраняются в SQLite и привязаны только к Telegram ID.
        # Команды используют отдельный бюджет действий и не расходуют лимит обычного текста.
        category_policy = {
            "text": (5, 5),
            "photo": (3, 3),
            "voice": (5, 5),
            "sticker": (6, 6),
        }
        category_policy_entry = (
            category_policy.get(content_type)
            if is_message and not (content_type == "text" and action is not None)
            else None
        )
        category_warning_sent = attempt_status == "warn_8"
        if category_policy_entry is not None:
            category_limit, category_warning_at = category_policy_entry
            try:
                category_result = self.repository.record_activity(
                    actor_id,
                    action=f"category:{content_type}",
                    limit=category_limit,
                    warning_at=category_warning_at,
                    enforce_mute=True,
                    username=username,
                    first_name=first_name,
                    last_name=last_name,
                )
            except Exception:
                logger.exception(
                    "moderation.category_counter_failed | user_id=%s category=%s",
                    actor_id, content_type,
                )
                return False
            if category_result.get("status") in {"short_muted", "long_muted"}:
                category_result["category"] = content_type
                self._send_mute_notice(chat_id or actor_id, category_result)
                return False
            if category_result.get("status") == "muted":
                return False
            if category_result.get("warning") and not category_warning_sent:
                self.handle_limit_warning(
                    actor_id, content_type, category_result["count_60s"],
                    category_limit, chat_id,
                )

        if is_callback:
            if action is not None:
                allowed = self._admit_action(
                    actor_id, chat_id, action, username, first_name, last_name,
                    suppress_warning=category_warning_sent,
                )
                if allowed and is_new_user:
                    self._notify_new_user(actor, chat)
                return allowed
            if is_new_user:
                self._notify_new_user(actor, chat)
            return True

        if action is not None:
            allowed = self._admit_action(
                actor_id, chat_id, action, username, first_name, last_name,
                suppress_warning=category_warning_sent,
            )
            if allowed and is_new_user:
                self._notify_new_user(actor, chat)
            return allowed
        if is_new_user:
            self._notify_new_user(actor, chat)
        return True

    def _notify_new_user(self, actor, chat) -> None:
        """Отправляет одно экранированное уведомление о первом появлении пользователя."""
        if not config.ADMIN_CHAT_ID:
            return
        user_id = getattr(actor, "id", 0)
        name = " ".join(
            value for value in (
                getattr(actor, "first_name", None),
                getattr(actor, "last_name", None),
            ) if isinstance(value, str) and value.strip()
        ) or "Без имени"
        username = getattr(actor, "username", None)
        username_text = f"@{username}" if username else "не указан"
        chat_type = getattr(chat, "type", "unknown")
        source = (
            f"Группа <code>{getattr(chat, 'id', 0)}</code>"
            if chat_type in {"group", "supergroup"}
            else "Личные сообщения"
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("👤 Карточка", callback_data=f"nvadmin:user:{user_id}"),
            types.InlineKeyboardButton("🚫 Заблокировать", callback_data=f"nvmod:block:{user_id}"),
        )
        try:
            self.bot.send_message(
                config.ADMIN_CHAT_ID,
                (
                    "🆕 <b>Новый пользователь Neurovia</b>\n"
                    f"Имя: {html.escape(name)}\n"
                    f"Username: {html.escape(username_text)}\n"
                    f"ID: <code>{user_id}</code>\n"
                    f"Источник: {source}"
                ),
                parse_mode="HTML",
                reply_markup=markup,
            )
        except Exception:
            logger.exception("moderation.new_user_notification_failed | user_id=%s", user_id)

    @staticmethod
    def _classify_action(update, *, is_callback: bool) -> tuple[str, int] | None:
        # Музыкальными действиями считаются только входы через команды и меню.
        # Внутренние callback музыкального сценария в этот счётчик не входят.
        if is_callback:
            return None

        text = getattr(update, "text", None)
        if not isinstance(text, str):
            return None
        stripped = text.strip()
        command = stripped.split(maxsplit=1)[0].split("@", 1)[0].lower() if stripped.startswith("/") else None
        if command == "/start":
            return ("start", 3)
        if command == "/help":
            return ("help", 3)
        if command in {"/music", "/top-10"}:
            return ("music_action", 8)
        if command == "/reset":
            return ("reset", 3)
        if command == "/cancel":
            return ("cancel", 8)
        buttons = {
            "✨ Возможности": ("help", 3),
            "⚡ Что я умею": ("help", 3),
            "Помощь": ("help", 3),
            "🧹 Очистить историю": ("reset", 3),
            "Сбросить память": ("reset", 3),
            "😄 Пошутить": ("random_joke", 8),
            "😄 Случайная шутка": ("random_joke", 8),
        }
        return buttons.get(stripped)

    @staticmethod
    def _action_warning_threshold(category: str) -> int:
        return {
            "start": 2,
            "help": 2,
            "music_action": 4,
            "reset": 2,
            "cancel": 4,
            "random_joke": 5,
        }.get(category, 1)

    def _send_action_warning(
        self, user_id, chat_id, category, count, limit,
        retry_after: float | None = None,
    ) -> None:
        target_chat_id = chat_id or user_id
        if target_chat_id in config.SILENT_CHAT_IDS:
            return
        if not self._claim_warning_slot(user_id, category):
            return
        labels = {
            "start": "/start",
            "help": "/help и «Что я умею»",
            "music_action": "/music и /top-10",
            "reset": "/reset и «Очистить историю»",
            "cancel": "/cancel",
            "random_joke": "случайной шутки",
        }
        remaining = max(0, limit - count)
        if remaining:
            next_step = (
                f"До исчерпания лимита осталось {remaining} "
                f"{'вызов' if remaining == 1 else 'вызова' if 2 <= remaining <= 4 else 'вызовов'}. "
                f"{limit + 1}-й вызов приведёт к ограничению на 1 минуту."
            )
        else:
            next_step = (
                "Лимит исчерпан. Следующий вызов приведёт к ограничению на 1 минуту; "
                "повторная попытка во время него усилит ограничение до 5 минут."
            )
        warning = (
            "⚠️ ПРЕДУПРЕЖДЕНИЕ О ЛИМИТЕ\n\n"
            f"Вы использовали {count} из {limit} вызовов: {labels.get(category, category)} за минуту.\n"
            f"{next_step}\n\n"
            + (
                f"🕒 До сброса счётчика: ~{_format_delay(retry_after)} "
                "(окно 60 сек.)"
                if retry_after is not None and retry_after > 0
                else "🕒 Период учёта: 60 секунд"
            )
        )
        defer_until_after_handler(
            lambda: self.bot.send_message(target_chat_id, warning)
        )

    def _admit_action(
        self, user_id, chat_id, action, username, first_name, last_name,
        *, suppress_warning: bool = False,
    ) -> bool:
        category, limit = action
        try:
            result = self.repository.record_activity(
                user_id, action=category, limit=limit,
                warning_at=self._action_warning_threshold(category),
                enforce_mute=True,
                username=username, first_name=first_name, last_name=last_name,
            )
        except Exception:
            logger.exception("moderation.action_counter_failed | user_id=%s action=%s", user_id, category)
            return False

        if result.get("status") in {"short_muted", "long_muted"}:
            self._send_mute_notice(chat_id or user_id, result)
            return False
        if result.get("status") == "muted":
            return False
        if result.get("warning") and not suppress_warning:
            self._send_action_warning(
                user_id, chat_id, category, result["count_60s"], limit,
                result.get("retry_after"),
            )
        if not result["allowed"]:
            decision = GuardDecision(False, "action_rate_limit", result.get("retry_after", 60.0), category=category, chat_id=chat_id)
            self.handle_rejection(user_id, decision, limit)
            return False
        return True

    def _claim_warning_slot(self, user_id: int, category: str) -> bool:
        now = monotonic()
        # Для предупреждений каждой категории действует отдельный минутный интервал.
        key = (user_id, category)
        trace_id = trace_id_var.get()
        event_key = (user_id, trace_id) if trace_id != "-" else None
        with self._warning_lock:
            _prune_timed_cache(self._last_warning_at, now, ttl=120)
            _prune_timed_cache(self._warning_events, now, ttl=120)
            # За один апдейт могут сработать разные счётчики. Объединяем повторные
            # предупреждения по контексту запроса, а не по времени: отдельные апдейты
            # сохраняют право на собственные предупреждения категорий.
            if event_key is not None and event_key in self._warning_events:
                return False
            previous = self._last_warning_at.get(key)
            if previous is not None and now - previous < 60:
                return False
            self._last_warning_at[key] = now
            self._last_warning_at.move_to_end(key)
            if event_key is not None:
                self._warning_events[event_key] = now
                self._warning_events.move_to_end(event_key)
            _prune_timed_cache(self._last_warning_at, now, ttl=120)
            _prune_timed_cache(self._warning_events, now, ttl=120)
        return True

    def handle_limit_warning(
        self,
        user_id: int,
        category: str,
        count: int,
        limit: int,
        chat_id: int | None,
        retry_after: float | None = None,
    ) -> None:
        """Отправляет не более одного согласованного предупреждения за минуту."""
        target_chat_id = chat_id or user_id
        if target_chat_id in config.SILENT_CHAT_IDS:
            return
        if not self._claim_warning_slot(user_id, category):
            return

        labels = {
            "text": "текстовых сообщений",
            "photo": "фотографий",
            "voice": "голосовых сообщений",
            "music": "музыкальных запросов",
            "music_search": "поисковых запросов музыки",
            "sticker": "стикеров",
            "overall": "запросов",
        }
        label = labels.get(category, "запросов этой категории")
        if category == "overall":
            allowed_updates = max(1, limit - 1)
            detail = f"Вы использовали {count} из {allowed_updates} доступных входящих обновлений за последнюю минуту."
        else:
            detail = f"Вы использовали {count} из {limit} доступных {label} за минуту."
        if category == "overall":
            next_step = (
                "10-е обновление приведёт к ограничению на 1 минуту. "
                "Следующая попытка во время этого ограничения усилит его до 5 минут."
            )
        elif count < limit:
            remaining = limit - count
            rejected_number = limit + 1
            next_step = (
                f"До исчерпания лимита осталось {remaining} "
                f"{'запрос' if remaining == 1 else 'запроса' if 2 <= remaining <= 4 else 'запросов'}. "
                f"{rejected_number}-й запрос приведёт к ограничению на 1 минуту."
            )
        else:
            next_step = (
                "Лимит исчерпан. Следующий запрос приведёт к ограничению на 1 минуту; "
                "повторная попытка во время него усилит ограничение до 5 минут."
            )
        period_text = (
            f"🕒 До сброса счётчика: ~{_format_delay(retry_after)} "
            "(окно 60 сек.)"
            if retry_after is not None and retry_after > 0
            else "🕒 Период учёта: 60 секунд"
        )
        warning = (
            "⚠️ ПРЕДУПРЕЖДЕНИЕ О ЛИМИТЕ\n\n"
            f"{detail}\n"
            f"{next_step}\n\n"
            f"{period_text}"
        )
        defer_until_after_handler(
            lambda: self.bot.send_message(target_chat_id, warning),
            preserve_on_rejection=category == "overall",
        )

    def _claim_rejection_notice_slot(self, user_id: int, category: str) -> bool:
        """Отправляет не более одного уведомления об отказе на категорию за минуту."""
        now = monotonic()
        key = (user_id, category)
        with self._warning_lock:
            _prune_timed_cache(self._last_rejection_notice_at, now, ttl=60)
            previous = self._last_rejection_notice_at.get(key)
            if previous is not None and now - previous < 60:
                return False
            self._last_rejection_notice_at[key] = now
            self._last_rejection_notice_at.move_to_end(key)
            _prune_timed_cache(self._last_rejection_notice_at, now, ttl=60)
        return True

    def handle_rejection(self, user_id, decision, content_length) -> bool:
        """Отказывает в запросе без регистрации нарушения модерации."""
        mark_request_rejected()
        if not _valid_user_id(user_id):
            logger.warning(
                "moderation.rejection_without_user | reason=%s",
                getattr(decision, "reason", "unknown"),
            )
            return False

        category = getattr(decision, "category", None) or "text"
        reason = getattr(decision, "reason", None) or "unknown"
        if reason == "moderation_mute":
            self._send_mute_notice(
                getattr(decision, "chat_id", None) or user_id,
                {
                    "category": category,
                    "count_60s": getattr(decision, "limit_count", None),
                    "limit": getattr(decision, "limit_value", None),
                    "mute_until": getattr(decision, "mute_until", None),
                    "mute_seconds": getattr(decision, "mute_seconds", 60),
                    "escalated": getattr(decision, "escalated", False),
                },
            )
            return True
        if reason in {"active_mute", "activity_store_unavailable"}:
            return True
        if reason == "request_too_frequent":
            # Это короткая защита от всплеска запросов, а не исчерпанная RPM-квота.
            # Отклоняем запрос без уведомления, чтобы не показывать вводящее в заблуждение «лимит: 0».
            return True
        if reason in {"rate_limit", "action_rate_limit", "category_cooldown", "global_rate_limit"}:
            if not self._claim_rejection_notice_slot(user_id, category):
                return True

        # Администраторы получают обычные уведомления RequestGuard о лимитах,
        # но их отказы не попадают в постоянную модерацию и не вызывают санкций.
        if user_id in config.ADMIN_IDS:
            self._send_first_warning(
                getattr(decision, "chat_id", None) or user_id,
                decision,
                category,
                action_limit=content_length if reason == "action_rate_limit" else None,
            )
            return True

        if reason in {"rate_limit", "action_rate_limit", "category_cooldown"}:
            self._send_first_warning(
                getattr(decision, "chat_id", None) or user_id,
                decision,
                category,
                action_limit=content_length if reason == "action_rate_limit" else None,
            )
            return True
        if reason == "global_rate_limit":
            # Срабатывание общего лимитера не является нарушением модерации
            # и не должно создавать эпизод или мут.
            self._send_first_warning(
                getattr(decision, "chat_id", None) or user_id,
                decision,
                "overall",
            )
            return True

        # Отказы RequestGuard не считаются нарушениями модерации. Единственное
        # автоматическое ограничение на пять минут — общий одиннадцатый апдейт в SQLite.
        self._send_first_warning(
            getattr(decision, "chat_id", None) or user_id,
            decision,
            category,
            action_limit=content_length if reason == "action_rate_limit" else None,
        )
        return True

    def _send_mute_notice(self, chat_id, result: dict) -> None:
        try:
            until, remaining = _remaining_mute_time(result["mute_until"])
            until_label = until.strftime("%d.%m.%Y %H:%M:%S")
            duration_seconds = int(result.get("mute_seconds", 300))
            duration = {60: "1 минуту", 300: "5 минут"}.get(
                duration_seconds, _format_delay(float(duration_seconds))
            )
            category = result.get("category") or result.get("action")
            limit = result.get("limit")
            count = result.get("count_60s")
            action_labels = {
                "start": "/start",
                "help": "/help и «Что я умею»",
                "music_action": "/music и /top-10",
                "reset": "/reset и «Очистить историю»",
                "cancel": "/cancel",
                "random_joke": "«Случайная шутка»",
                "text": "текстовых сообщений",
                "photo": "фотографий",
                "voice": "голосовых сообщений",
                "sticker": "стикеров",
                "music": "музыкальных запросов",
                "music_search": "поисковых запросов музыки",
                "overall": "входящих обновлений",
            }
            if result.get("escalated"):
                reason = "Повторная попытка поступила во время предыдущего минутного ограничения."
            elif limit is not None and count is not None:
                reason = (
                    f"Превышен лимит: <b>{count} из {limit}</b> "
                    f"для {action_labels.get(category, 'запросов')} за последние 60 секунд."
                )
            else:
                reason = "Превышено допустимое количество запросов за последние 60 секунд."
            message = (
                "⛔ <b>ВРЕМЕННОЕ ОГРАНИЧЕНИЕ ДОСТУПА К NEUROVIA</b>\n\n"
                f"{reason}\n\n"
                f"Доступ к боту ограничен на <b>{duration}</b>.\n\n"
                f"🕒 Оставшееся время: <b>{remaining}</b>\n"
                f"📅 Окончание ограничения: <b>{until_label}</b>\n\n"
                "Во время ограничения сообщения и действия не обрабатываются."
            )
            self.bot.send_message(chat_id, message, parse_mode="HTML")
        except Exception:
            logger.exception("moderation.mute_notice_failed | chat_id=%s", chat_id)

    def _send_first_warning(self, chat_id, decision, category: str, *, escalation: bool = False, action_limit: int | None = None) -> None:
        if chat_id in config.SILENT_CHAT_IDS:
            return
        reason = getattr(decision, "reason", None)
        retry_after = getattr(decision, "retry_after", 0.0) or 0.0
        if reason == "global_rate_limit":
            limit = config.REQUEST_GUARD_TOTAL_RPM
            label = "всех запросов к Neurovia"
        elif reason == "rate_limit":
            limit = _CATEGORY_LIMITS.get(category, config.REQUEST_GUARD_REQUESTS_PER_MINUTE)
            label = _CATEGORY_LABELS.get(category, "запросов")
        elif reason == "action_rate_limit":
            limit = action_limit or 0
            label = _CATEGORY_LABELS.get(category, "действий")
        elif reason == "category_cooldown" and category == "sticker":
            limit = 0
            label = "стикеров (минимальный интервал между отправками)"
        elif reason == "message_too_long":
            self.bot.send_message(chat_id, "Сообщение слишком длинное. Сократи его и попробуй снова.")
            return
        else:
            limit = 0
            label = "запросов"
        if reason == "category_cooldown" and category == "sticker":
            detail = "Стикеры можно отправлять не чаще одного раза в 3 секунды."
        else:
            detail = f"Лимит: {limit} для {label} за 60 секунд."
        text = (
            "⛔ ЛИМИТ ЗАПРОСОВ ИСЧЕРПАН\n\n"
            f"{detail}\n"
            f"Повторить попытку можно через {_format_delay(retry_after)}."
        )
        try:
            self.bot.send_message(chat_id, text)
        except Exception:
            logger.exception("moderation.warning_delivery_failed | chat_id=%s", chat_id)

    def _notify_admins(self, user_id: int, result: dict) -> None:
        if not config.ADMIN_CHAT_ID:
            logger.warning("moderation.admin_alert_skipped | reason=admin_chat_not_configured user_id=%s", user_id)
            return
        username = result.get("username")
        user_label = f"@{html.escape(username)}" if username else "не указан"
        display_name = " ".join(part for part in (result.get("first_name"), result.get("last_name")) if part) or "нет ника"
        category_counts = result.get("category_counts") or {}
        category_summary = ", ".join(f"{html.escape(str(key))}: {value}" for key, value in sorted(category_counts.items())) or "нет данных"
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton(
                "🚫 Заблокировать",
                callback_data=f"nvmod:block:{user_id}",
            ),
            types.InlineKeyboardButton(
                "🔓 Разблокировать",
                callback_data=f"nvmod:unblock:{user_id}",
            ),
        )
        markup.add(
            types.InlineKeyboardButton(
                "🔓 Снять временный мут",
                callback_data=f"nvmod:unmute:{user_id}",
            )
        )
        markup.add(
            types.InlineKeyboardButton(
                "♻️ Сбросить эскалацию",
                callback_data=f"nvmod:reset:{user_id}",
            )
        )
        text = (
            "⚠️ <b>NEUROVIA · ПОВТОРНЫЕ НАРУШЕНИЯ</b>\n"
            f"Пользователь: {html.escape(display_name)} ({user_label})\n"
            f"Telegram ID: <code>{user_id}</code>\n"
            f"Временных блокировок за 24 часа: <b>{result.get('mute_count_24h', 0)}</b>\n"
            f"Отклонённых сообщений: <b>{result.get('rejected_messages_24h', 0)}</b>\n"
            f"Категории отказов: {category_summary}"
        )
        try:
            self.bot.send_message(
                config.ADMIN_CHAT_ID,
                text,
                parse_mode="HTML",
                reply_markup=markup,
            )
        except Exception:
            logger.exception("moderation.admin_alert_delivery_failed | user_id=%s", user_id)
