"""Shared Telegram handler utilities for logging, delivery, and request flow."""

import json
import logging
import math
import threading
import time

from core.request_context import get_request_started_at, start_context_thread
from core.time_utils import format_tg_datetime
from handlers.keyboards import build_main_keyboard
from presentation import MessageRenderer
from presentation.telegram_delivery import TelegramDeliveryError
from services.runtime_metrics import get_runtime_metrics, reset_current_user, set_current_user
from services.groq_usage import GroqQuotaExceeded


logger = logging.getLogger(__name__)
ai_logger = logging.getLogger("ai.flow")
user_logger = logging.getLogger("neurovia.user")
_UNSET_MESSAGE_CONTENT = object()
_quota_notice_lock = threading.Lock()
_quota_notice_times: dict[tuple[int, int, str], float] = {}
_TYPING_WORKER_LIMIT = 4
_typing_worker_slots = threading.BoundedSemaphore(_TYPING_WORKER_LIMIT)


def send_quota_notice(
    bot,
    chat_id: int,
    exc: GroqQuotaExceeded,
    *,
    feature: str = "chat",
    actor_id: int | None = None,
) -> None:
    """Send a privacy-safe quota notice, throttled per chat and affected feature."""
    now = time.monotonic()
    notice_owner = (
        actor_id
        if isinstance(actor_id, int) and not isinstance(actor_id, bool) and actor_id > 0
        else chat_id
    )
    key = (chat_id, notice_owner, feature)
    with _quota_notice_lock:
        previous = _quota_notice_times.get(key)
        if previous is not None and now - previous < 60:
            return
        _quota_notice_times[key] = now
        for saved_key, saved_at in list(_quota_notice_times.items()):
            if now - saved_at >= 3600:
                _quota_notice_times.pop(saved_key, None)

    daily = exc.reason.endswith("_per_day") or exc.reason == "audio_seconds_per_day"
    if feature == "voice":
        if daily:
            text = (
                "Распознавание голосовых сообщений временно недоступно: "
                "дневная квота исчерпана. Текстовые сообщения и фотографии "
                "по-прежнему работают."
            )
        elif exc.retry_after is None:
            text = "Распознавание голосовых временно ограничено. Попробуй немного позже."
        else:
            seconds = max(1, math.ceil(exc.retry_after))
            text = f"Распознавание голосовых временно ограничено. Попробуй через {seconds} сек."
    elif feature == "photo":
        if daily:
            text = (
                "Обработка фотографий временно недоступна: дневная квота "
                "исчерпана. Текстовые сообщения и голосовые сообщения "
                "по-прежнему работают."
            )
        elif exc.retry_after is None:
            text = "Обработка фотографий временно ограничена. Попробуй немного позже."
        else:
            seconds = max(1, math.ceil(exc.retry_after))
            text = f"Обработка фотографий временно ограничена. Попробуй через {seconds} сек."
    elif daily:
        text = (
            "Neurovia временно недоступна: дневная квота ИИ исчерпана. "
            "Попробуй снова после обновления дневного лимита."
        )
    elif exc.retry_after is None:
        text = "Нейросеть временно перегружена. Попробуй ещё раз немного позже."
    else:
        seconds = max(1, math.ceil(exc.retry_after))
        text = (
            "Нейросеть временно перегружена. Попробуй ещё раз через "
            f"{seconds} сек."
        )
    try:
        bot.send_message(chat_id, text)
    except Exception:
        ai_logger.exception("telegram.out | quota_notice_failed=true")


ANONYMOUS_GROUP_BOT_ID = 1087968824
ANONYMOUS_GROUP_BOT_USERNAME = "groupanonymousbot"


def get_message_actor_id(message) -> int | None:
    """Return a stable human sender ID, excluding Telegram's anonymous chat sender."""
    if getattr(message, "sender_chat", None) is not None:
        return None

    user = getattr(message, "from_user", None)
    actor_id = getattr(user, "id", None)
    username = str(getattr(user, "username", "") or "").casefold()
    if (
        actor_id == ANONYMOUS_GROUP_BOT_ID
        or username == ANONYMOUS_GROUP_BOT_USERNAME
    ):
        return None
    if not isinstance(actor_id, int) or isinstance(actor_id, bool) or actor_id <= 0:
        return None
    return actor_id


_MESSAGE_TYPE_ALIASES = {
    "текст": "text",
    "фото": "photo",
    "видео": "video",
    "стикер": "sticker",
    "аудио": "audio",
    "голосовое сообщение": "voice",
    "документ": "document",
}


def _plural(value: int, forms: tuple[str, str, str]) -> str:
    """Выбирает правильную форму существительного."""
    last_two = value % 100
    last_digit = value % 10

    if 11 <= last_two <= 14:
        return forms[2]
    if last_digit == 1:
        return forms[0]
    if 2 <= last_digit <= 4:
        return forms[1]

    return forms[2]


def format_delay(seconds: int) -> str:
    """Преобразует задержку в читаемый формат."""
    seconds = max(0, int(seconds))

    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)

    parts = []

    if days:
        parts.append(f"{days} {_plural(days, ('день', 'дня', 'дней'))}")

    if hours:
        parts.append(f"{hours} {_plural(hours, ('час', 'часа', 'часов'))}")

    if minutes:
        parts.append(
            f"{minutes} {_plural(minutes, ('минута', 'минуты', 'минут'))}"
        )

    if seconds or not parts:
        parts.append(
            f"{seconds} {_plural(seconds, ('секунда', 'секунды', 'секунд'))}"
        )

    return " ".join(parts)


def send_request_guard_notice(bot, chat_id: int, decision, *, category: str) -> None:
    """Send the common request-limit refusal when moderation did not handle it."""
    if getattr(decision, "moderation_handled", False):
        return
    if decision.reason == "message_too_long":
        text = "Сообщение слишком длинное. Сократи его и попробуй снова."
    elif decision.reason in {"rate_limit", "global_rate_limit"}:
        labels = {
            "text": "текстовых сообщений",
            "voice": "голосовых сообщений",
            "photo": "фотографий",
            "sticker": "стикеров",
            "music": "поисковых запросов музыки",
            "artist_top10": "запросов Top-10",
            "overall": "всех запросов к Neurovia",
        }
        limit = getattr(decision, "limit_value", None)
        label = "всех запросов к Neurovia" if decision.reason == "global_rate_limit" else labels.get(category, "запросов")
        retry_after = getattr(decision, "retry_after", 0.0) or 0.0
        text = (
            "ЛИМИТ ЗАПРОСОВ ИСЧЕРПАН\n\n"
            f"Лимит: {limit if limit is not None else 'достигнут'} для {label} за 60 секунд.\n"
            f"Повторить попытку можно через {format_delay(retry_after)}."
        )
    else:
        retry_after = getattr(decision, "retry_after", 0.0) or 0.0
        text = (
            "ЗАПРОС ВРЕМЕННО НЕ ПРИНЯТ\n\n"
            "Сейчас Neurovia обрабатывает максимально допустимое количество запросов.\n"
            f"Попробуй снова через {format_delay(retry_after)}."
        )
    bot.send_message(chat_id, text)


def log_incoming(
    message,
    media_type: str = "текст",
    *,
    message_content_override=_UNSET_MESSAGE_CONTENT,
) -> str:
    """Формирует событие с метаданными и содержимым входящего сообщения."""
    actor_id = get_message_actor_id(message)
    if actor_id is not None:
        try:
            get_runtime_metrics().record_user_request(actor_id)
        except Exception:
            logger.exception("Не удалось сохранить входящее обращение пользователя.")

    user_id = actor_id if actor_id is not None else "unknown"

    chat = getattr(message, "chat", None)
    chat_id = getattr(chat, "id", "unknown")

    # repr() сохраняет полный текст и экранирует переносы строк в одной записи.
    if message_content_override is not _UNSET_MESSAGE_CONTENT:
        message_content = message_content_override
    else:
        message_content = getattr(message, "text", None)
        if message_content is None:
            message_content = getattr(message, "caption", None)
        if message_content is None and getattr(message, "sticker", None):
            message_content = getattr(message.sticker, "emoji", None)

    if message_content == "":
        message_content = None

    telegram_message_id = getattr(message, "message_id", None)
    message_timestamp = getattr(message, "date", None)
    delay = 0
    real_time = None
    if isinstance(message_timestamp, (int, float)):
        real_time = format_tg_datetime(message_timestamp)
        delay = max(0, int(time.time() - message_timestamp))

    normalized_media_type = media_type.casefold()
    message_type = _MESSAGE_TYPE_ALIASES.get(normalized_media_type)
    if message_type is None:
        if getattr(message, "sticker", None):
            message_type = "sticker"
        elif getattr(message, "photo", None):
            message_type = "photo"
        elif getattr(message, "video", None):
            message_type = "video"
        elif getattr(message, "voice", None):
            message_type = "voice"
        elif getattr(message, "audio", None):
            message_type = "audio"
        elif getattr(message, "document", None):
            message_type = "document"
        else:
            message_type = "text"

    fields = [
        f"chat={chat_id}",
        f"user_id={user_id}",
        f"msg={telegram_message_id if telegram_message_id is not None else '-'}",
        f"type={message_type}",
    ]
    if normalized_media_type not in _MESSAGE_TYPE_ALIASES:
        fields.append(f"action={media_type}")
    text_field = (
        f"text={json.dumps(message_content, ensure_ascii=False)}"
        if message_content is not None
        else "text=-"
    )
    fields.append(text_field)
    if delay > 5:
        fields.extend((f"delayed_by={delay}s", f"telegram_time={real_time}"))

    return "IN | " + " | ".join(fields)


def record_user_callback(call) -> None:
    """Count one accepted inline-button interaction in the shared activity metrics."""
    actor_id = getattr(getattr(call, "from_user", None), "id", None)
    if not isinstance(actor_id, int) or isinstance(actor_id, bool) or actor_id <= 0:
        return
    try:
        get_runtime_metrics().record_user_request(actor_id)
    except Exception:
        logger.exception("Не удалось сохранить действие пользователя через inline-кнопку.")


def _typing_worker(
    bot,
    chat_id: int,
    stop_event: threading.Event,
) -> None:
    """Периодически отправляет индикатор набора текста."""
    while not stop_event.is_set():
        try:
            bot.send_chat_action(chat_id, "typing")
        except Exception:
            logger.debug(
                "Не удалось отправить typing для чата %s.",
                chat_id,
                exc_info=True,
            )

        stop_event.wait(3)


def _start_typing_worker(bot, chat_id: int, stop_event: threading.Event):
    """Starts a typing worker only when bounded background capacity is available."""
    if not _typing_worker_slots.acquire(blocking=False):
        logger.debug(
            "typing.worker_capacity_reached | chat=%s limit=%s",
            chat_id,
            _TYPING_WORKER_LIMIT,
        )
        return None

    def run_worker() -> None:
        try:
            _typing_worker(bot, chat_id, stop_event)
        finally:
            _typing_worker_slots.release()

    try:
        thread = start_context_thread(
            run_worker,
            name=f"typing-{chat_id}",
        )
    except Exception:
        _typing_worker_slots.release()
        raise

    # Test doubles and alternative thread adapters may return a lightweight
    # handle without executing the target; they do not own a semaphore slot.
    if not isinstance(thread, threading.Thread):
        _typing_worker_slots.release()
    return thread


class TypingStatus:
    """Own one typing-action worker across a multi-stage request."""

    def __init__(self, bot, chat_id: int) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.stop_event = threading.Event()
        self.thread = None

    def __enter__(self):
        try:
            self.thread = _start_typing_worker(
                self.bot, self.chat_id, self.stop_event
            )
        except Exception:
            # A status indicator is best-effort; it must not prevent media
            # download, transcription, or AI processing from continuing.
            logger.debug(
                "Не удалось запустить typing для чата %s.",
                self.chat_id,
                exc_info=True,
            )
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.stop_event.set()
        if self.thread is not None:
            try:
                self.thread.join(timeout=1)
            except Exception:
                logger.exception("Не удалось корректно остановить typing-поток.")


def _send_ai_text(
    bot,
    chat_id: int,
    text: str,
    role: str | None = None,
    reply_markup=None,
) -> list:
    """Deliver AI output through the shared Telegram renderer."""
    if reply_markup is None and chat_id > 0:
        reply_markup = build_main_keyboard(chat_id)
    return MessageRenderer(bot).send(
        chat_id,
        text,
        reply_markup=reply_markup,
    )


def process_ai_message(
    bot,
    ai_service,
    chat_id: int,
    user_text: str,
    *,
    on_music_search=None,
    is_sticker: bool = False,
    force_role: str | None = None,
    request_guard=None,
    actor_id: int | None = None,
    actor_name: str | None = None,
    typing_status: TypingStatus | None = None,
    request_type: str = "text",
    on_admitted=None,
    guard_checked: bool = False,
    guard_decision=None,
    routing_context: str | None = None,
) -> None:
    """Generate and deliver one AI response while enforcing per-user limits."""
    request_started = get_request_started_at() or time.perf_counter()
    guard_user_id = (
        actor_id
        if isinstance(actor_id, int)
        and not isinstance(actor_id, bool)
        and actor_id > 0
        else abs(chat_id)
    )
    guard_acquired = False
    guard_category = request_type if request_type in {"text", "voice", "photo", "music", "sticker", "artist_top10"} else "text"
    owns_guard_reservation = not guard_checked
    if guard_checked:
        guard_acquired = bool(guard_decision and guard_decision.allowed)
    elif request_guard is not None:
        guard_decision = request_guard.try_acquire(
            guard_user_id,
            content_length=len(user_text or ""),
            category=guard_category,
            chat_id=chat_id,
            defer_limit_warning=guard_category == "text",
        )
        if not guard_decision.allowed:
            logger.warning(
                "Запрос отклонён RequestGuard. Чат: %s, пользователь: %s, причина: %s.",
                chat_id, guard_user_id, guard_decision.reason,
            )
            send_request_guard_notice(bot, chat_id, guard_decision, category=guard_category)
            return
        guard_acquired = True

    if callable(on_admitted):
        try:
            on_admitted()
        except Exception:
            logger.exception("Не удалось записать принятое входящее сообщение.")

    user_context_token = None
    stop_event = threading.Event()
    typing_thread = None
    owns_typing_status = typing_status is None
    status = "failed"

    try:
        user_context_token = set_current_user(actor_id)
        if owns_typing_status:
            typing_thread = _start_typing_worker(bot, chat_id, stop_event)
        result = ai_service.generate(
            user_text=user_text,
            chat_id=chat_id,
            is_sticker=is_sticker,
            force_role=force_role,
            actor_id=actor_id,
            actor_name=actor_name,
            request_type=request_type,
            routing_context=routing_context,
        )
        if result.action == "music_search":
            if on_music_search is None:
                if guard_acquired and request_guard is not None:
                    if owns_guard_reservation:
                        request_guard.release(guard_user_id)
                    guard_acquired = False
                bot.send_message(
                    chat_id,
                    "Сейчас не удалось запустить поиск музыки.",
                )
                status = "rejected_no_music_handler"
            elif guard_acquired and request_guard is not None:
                # The classifier has identified a music request. Move this
                # message's unique admission from text to music atomically;
                # do not charge it to both categories.
                music_decision = request_guard.reclassify_request(
                    guard_user_id, guard_decision.request_id, category="music", chat_id=chat_id
                )
                if not music_decision.allowed:
                    if owns_guard_reservation:
                        request_guard.release(guard_user_id)
                    guard_acquired = False
                    send_request_guard_notice(
                        bot, chat_id, music_decision, category="music"
                    )
                    status = "music_rate_limited"
                    return
                # Ownership transfers at the callback boundary. The music
                # handler releases the concurrency reservation on every early
                # exit or hands it to its worker.
                guard_acquired = False
                on_music_search(
                    chat_id,
                    result.query or user_text,
                    # Keep the actual Telegram identity (possibly None);
                    # execute_music_search uses the chat fallback only for
                    # RequestGuard, not as a synthetic session owner.
                    actor_id=actor_id,
                    guard_checked=True,
                )
                if music_decision.limit_warning:
                    request_guard.notify_limit_warning(guard_user_id, music_decision)
                status = "music_search_started"
            else:
                on_music_search(
                    chat_id,
                    result.query or user_text,
                    actor_id=actor_id,
                )
                status = "music_search_started"
            return

        if result.action != "reply":
            ai_logger.warning("ai.request.invalid_action | action=%r", result.action)
            bot.send_message(
                chat_id,
                "Не удалось обработать запрос. Попробуй ещё раз.",
            )
            status = "invalid_action"
            return

        if not result.text or not result.text.strip():
            ai_logger.warning("ai.request.empty_response")
            bot.send_message(chat_id, "Чёт я подвис, повтори.")
            status = "empty_response"
            return

        sent_messages = _send_ai_text(bot, chat_id, result.text, result.role)
        latency_ms = round((time.perf_counter() - request_started) * 1000)
        sent_ids = ",".join(
            str(getattr(sent, "message_id", "unknown"))
            for sent in sent_messages
        ) or "-"
        logged_user_id = (
            actor_id
            if isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
            else "unknown"
        )
        user_logger.info(
            "OUT | chat=%s | user_id=%s | role=%s | msg=%s | parts=%s | latency_ms=%s | text=%s",
            chat_id,
            logged_user_id,
            result.role or "unknown",
            sent_ids,
            len(sent_messages),
            latency_ms,
            json.dumps(result.text, ensure_ascii=False),
        )

        status = "success"
        if guard_acquired and request_guard is not None and guard_decision.limit_warning:
            request_guard.notify_limit_warning(guard_user_id, guard_decision)

    except TelegramDeliveryError:
        # The shared delivery layer has already attempted the neutral user-facing
        # fallback and recorded a technical traceback plus a neutral user ERROR.
        ai_logger.exception("ai.delivery.failed")
        status = "delivery_failed"
    except GroqQuotaExceeded as exc:
        ai_logger.warning(
            "ai.request.quota_exceeded | exception=%s model=%s reason=%s retry_after=%.1f",
            type(exc).__name__,
            exc.model,
            exc.reason,
            exc.retry_after,
        )
        user_logger.error(
            "ERROR | chat=%s | user_id=%s | reason=ai_quota_exceeded",
            chat_id,
            actor_id if isinstance(actor_id, int) and not isinstance(actor_id, bool) and actor_id > 0 else "unknown",
        )
        try:
            send_quota_notice(bot, chat_id, exc, actor_id=actor_id)
        except Exception:
            ai_logger.exception("telegram.out | quota_notice_failed=true")
        status = "quota_exceeded"
    except Exception:
        ai_logger.exception("ai.request.failed")
        user_logger.error(
            "ERROR | chat=%s | user_id=%s | reason=ai_processing_failed",
            chat_id,
            actor_id if isinstance(actor_id, int) and not isinstance(actor_id, bool) and actor_id > 0 else "unknown",
        )
        try:
            bot.send_message(
                chat_id,
                "Не получилось обработать запрос. Попробуй немного позже.",
            )
        except Exception:
            ai_logger.exception("telegram.out | error_notice_failed=true")

    finally:
        if guard_acquired and request_guard is not None and owns_guard_reservation:
            request_guard.release(guard_user_id)
        if owns_typing_status:
            stop_event.set()
            if typing_thread is not None:
                try:
                    typing_thread.join(timeout=1)
                except Exception:
                    logger.exception("Не удалось корректно остановить typing-поток.")
        try:
            feature_name = {
                "text": "chat",
                "sticker": "photo",
            }.get(request_type, request_type)
            get_runtime_metrics().record_request(
                status,
                actor_id,
                feature=feature_name,
            )
        except Exception:
            logger.exception("Не удалось сохранить метрики AI-запроса.")
        if user_context_token is not None:
            try:
                reset_current_user(user_context_token)
            except Exception:
                logger.exception("Не удалось сбросить контекст текущего пользователя.")
        ai_logger.info(
            "request.completed | status=%s duration_ms=%s",
            status,
            round((time.perf_counter() - request_started) * 1000),
        )
