"""Telegram handlers for voice, photo, and other incoming media."""

import base64
import io
import logging
import tempfile
from pathlib import Path

from groq import PermissionDeniedError
from PIL import Image

import config
from core.request_context import trace_id_var
from handlers.common import (
    TypingStatus,
    get_message_actor_id,
    log_incoming,
    process_ai_message,
    send_quota_notice,
    send_request_guard_notice,
)
from services.groq_usage import GroqQuotaExceeded, audio_transcription, chat_completion
from services.runtime_metrics import (
    get_runtime_metrics,
    reset_current_user,
    set_current_user,
)

logger = logging.getLogger(__name__)
user_logger = logging.getLogger("neurovia.user")

# Telegram's Bot API currently limits downloadable files to 20 MB.
MAX_MEDIA_DOWNLOAD_BYTES = 20 * 1024 * 1024
# Keep decoded images bounded as well: compressed files can expand dramatically.
MAX_IMAGE_PIXELS = 25_000_000
MEDIA_AI_TIMEOUT_SECONDS = 30.0


def _record_media_feature(feature: str, *, is_error: bool, user_id: int | None) -> None:
    """Persist one media feature outcome without affecting global AI totals."""
    try:
        get_runtime_metrics().record_feature_event(
            feature,
            is_error=is_error,
            user_id=user_id,
        )
    except Exception:
        logger.exception(
            "[METRICS][MEDIA] feature outcome persistence failed | feature=%s",
            feature,
        )


def _media_groq_client(groq_client):
    """Use a bounded timeout without retrying expensive media requests."""
    with_options = getattr(groq_client, "with_options", None)
    if callable(with_options):
        return with_options(timeout=MEDIA_AI_TIMEOUT_SECONDS, max_retries=0)
    return groq_client


def _download_file_bytes(bot, file_id: str, max_bytes: int = MAX_MEDIA_DOWNLOAD_BYTES) -> bytes:
    """Download one Telegram file after checking its advertised and actual size."""
    file_info = bot.get_file(file_id)
    advertised_size = getattr(file_info, "file_size", None)
    if isinstance(advertised_size, int) and advertised_size > max_bytes:
        raise ValueError("Размер медиафайла превышает допустимый предел.")

    content = bot.download_file(file_info.file_path)
    if not isinstance(content, (bytes, bytearray)):
        raise ValueError("Telegram вернул некорректные данные медиафайла.")
    if len(content) > max_bytes:
        raise ValueError("Размер загруженного медиафайла превышает допустимый предел.")
    return bytes(content)


def _describe_image(groq_client, image_bytes: bytes, instruction: str, user_id: int | None = None, usage_type: str = "photo") -> str:
    if len(image_bytes) > MAX_MEDIA_DOWNLOAD_BYTES:
        raise ValueError("Размер изображения превышает допустимый предел.")

    with Image.open(io.BytesIO(image_bytes)) as source:
        width, height = source.size
        if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
            raise ValueError("Слишком большое разрешение изображения.")
        source.thumbnail((1024, 1024))
        image = source.convert("RGB")

    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85, optimize=True)
    encoded = base64.b64encode(buffer.getvalue()).decode("utf-8")

    media_client = _media_groq_client(groq_client)
    context_token = set_current_user(user_id)
    try:
        response = chat_completion(media_client,
        model=config.GROQ_VISION_MODEL,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": instruction},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{encoded}"
                        },
                    },
                ],
            }
        ],
        reasoning_effort="none",
            max_completion_tokens=600,
            usage_type=usage_type,
        )
        return (response.choices[0].message.content or "Изображение не удалось описать.").strip()
    finally:
        reset_current_user(context_token)


def _cancel_media_music_searches(
    cancel_music_search,
    cancel_popular_search,
    message,
) -> None:
    """Cancel music modes only for the media sender with a known Telegram ID."""
    actor_id = get_message_actor_id(message)
    if (
        not isinstance(actor_id, int)
        or isinstance(actor_id, bool)
        or actor_id <= 0
    ):
        return
    if cancel_music_search is not None:
        cancel_music_search(message.chat.id, actor_id=actor_id)
    if cancel_popular_search is not None:
        cancel_popular_search(chat_id=message.chat.id, actor_id=actor_id)


def register_media_handlers(
    bot,
    ai_service,
    groq_client,
    music_service,
    on_music_search=None,
    cancel_music_search=None,
    request_guard=None,
    cancel_popular_search=None,
) -> None:
    """Register Telegram handlers for incoming media messages."""

    def _handle_voice(message, music_search_handler=None, typing_status=None, guard_decision=None):
        chat_id = message.chat.id
        voice_path: Path | None = None
        user_text = None
        incoming_logged = False

        def _log_voice_incoming() -> None:
            nonlocal incoming_logged
            if incoming_logged:
                return
            user_logger.info(
                log_incoming(
                    message,
                    "голосовое сообщение",
                    message_content_override=user_text,
                )
            )
            incoming_logged = True

        try:
            _cancel_media_music_searches(cancel_music_search, cancel_popular_search, message)

            if message.voice.duration > config.MAX_VOICE_DURATION:
                bot.reply_to(
                    message,
                    f"Голосовое слишком длинное.\nЛимит: {config.MAX_VOICE_DURATION} сек.",
                )
                return

            config.TEMP_DIR.mkdir(parents=True, exist_ok=True)
            # A unique path prevents concurrent deliveries of the same Telegram
            # file_unique_id from overwriting each other's audio.
            with tempfile.NamedTemporaryFile(
                dir=config.TEMP_DIR,
                prefix="voice_",
                suffix=".ogg",
                delete=False,
            ) as temporary_file:
                voice_path = Path(temporary_file.name)

            audio_bytes = _download_file_bytes(bot, message.voice.file_id)
            voice_path.write_bytes(audio_bytes)

            recognition_failed = False
            try:
                recognizer = getattr(music_service, "recognize", None)
                if recognizer is None:
                    recognizer = getattr(music_service, "recognize_music")
                track = recognizer(str(voice_path))
            except Exception:
                recognition_failed = True
                logger.exception("Ошибка распознавания музыки через Shazam")
                track = None

            # Отсутствие совпадения — штатный результат для речи/шума.
            # Ошибкой считаем только исключение самого провайдера.
            if track or recognition_failed:
                _record_media_feature(
                    "music_recognition",
                    is_error=recognition_failed,
                    user_id=get_message_actor_id(message),
                )
            if track:
                artist = str(track.get("artist") or "").strip()
                title = str(track.get("title") or "").strip()
                actor_id = get_message_actor_id(message)
                if (
                    artist
                    and title
                    and isinstance(actor_id, int)
                    and not isinstance(actor_id, bool)
                    and actor_id > 0
                ):
                    try:
                        ai_service.remember_song(
                            chat_id,
                            {"artist": artist, "title": title},
                            actor_id=actor_id,
                        )
                    except Exception:
                        logger.warning(
                            "[MUSIC][SHAZAM][CONTEXT_SAVE_FAILED] chat=%s actor=%s",
                            chat_id,
                            actor_id,
                            exc_info=True,
                        )
                bot.reply_to(
                    message,
                    f"Нашёл: {artist or 'Неизвестный исполнитель'} — "
                    f"{title or 'Неизвестная песня'}",
                )
                return

            media_client = _media_groq_client(groq_client)
            user_id = get_message_actor_id(message)
            context_token = set_current_user(user_id)
            try:
                with voice_path.open("rb") as audio_file:
                    transcription = audio_transcription(
                        media_client,
                        audio_seconds=message.voice.duration,
                        file=audio_file,
                        model=config.GROQ_WHISPER_MODEL,
                        response_format="text",
                        usage_type="voice",
                    )
            finally:
                reset_current_user(context_token)

            if isinstance(transcription, str):
                user_text = transcription.strip()
            elif transcription is None:
                user_text = ""
            else:
                user_text = str(transcription).strip()
            _log_voice_incoming()

            max_text_length = getattr(request_guard, "max_text_length", None)
            if user_text and isinstance(max_text_length, int) and len(user_text) > max_text_length:
                bot.reply_to(
                    message,
                    "Распознанный текст слишком длинный. Сократи голосовое сообщение и попробуй снова.",
                )
                return

            if user_text:
                process_ai_message(
                    bot,
                    ai_service,
                    chat_id,
                    user_text,
                    on_music_search=music_search_handler or on_music_search,
                    actor_id=get_message_actor_id(message),
                    actor_name=(
                        getattr(getattr(message, "from_user", None), "first_name", None)
                        or getattr(getattr(message, "from_user", None), "username", None)
                    ) if get_message_actor_id(message) is not None else None,
                    typing_status=typing_status,
                    request_type="voice",
                    guard_checked=guard_decision is not None,
                    guard_decision=guard_decision,
                    routing_context=(
                        getattr(getattr(message, "reply_to_message", None), "text", None)
                        or getattr(getattr(message, "reply_to_message", None), "caption", None)
                    ),
                )
            else:
                bot.reply_to(message, "Не получилось разобрать речь. Попробуй ещё раз.")

        except GroqQuotaExceeded as exc:
            logger.warning(
                "[GROQ][QUOTA][WHISPER_REJECTED] exception=%s chat=%s model=%s reason=%s retry_after=%.1f",
                type(exc).__name__,
                chat_id,
                exc.model,
                exc.reason,
                exc.retry_after,
                exc_info=True,
            )
            actor_id = get_message_actor_id(message)
            user_logger.error(
                "ERROR | chat=%s | user_id=%s | reason=whisper_quota_exceeded",
                chat_id,
                actor_id if isinstance(actor_id, int) and not isinstance(actor_id, bool) and actor_id > 0 else "unknown",
            )
            send_quota_notice(
                bot, chat_id, exc, feature="voice",
                actor_id=get_message_actor_id(message),
            )
        except PermissionDeniedError:
            logger.warning(
                "[GROQ][VOICE][PROVIDER_FORBIDDEN] chat=%s",
                chat_id,
            )
            actor_id = get_message_actor_id(message)
            user_logger.error(
                "ERROR | chat=%s | user_id=%s | reason=voice_provider_forbidden",
                chat_id,
                actor_id if isinstance(actor_id, int) and not isinstance(actor_id, bool) and actor_id > 0 else "unknown",
            )
            bot.reply_to(
                message,
                "Голосовой сервис ИИ временно недоступен со стороны провайдера. "
                "Попробуй написать текстом.",
            )
        except Exception:
            logger.exception("Ошибка обработки голосового сообщения в чате %s", chat_id)
            actor_id = get_message_actor_id(message)
            user_logger.error(
                "ERROR | chat=%s | user_id=%s | reason=voice_processing_failed",
                chat_id,
                actor_id if isinstance(actor_id, int) and not isinstance(actor_id, bool) and actor_id > 0 else "unknown",
            )
            bot.reply_to(message, "Не получилось распознать голосовое сообщение.")
        finally:
            # Log early exits and failures too; successful paths already logged
            # immediately after Whisper and are protected against duplicates.
            _log_voice_incoming()
            if voice_path is not None:
                try:
                    voice_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Не удалось удалить временное голосовое сообщение %s", voice_path)

    def _handle_sticker(message, music_search_handler=None, guard_decision=None):
        chat_id = message.chat.id
        _cancel_media_music_searches(cancel_music_search, cancel_popular_search, message)

        user_logger.info(log_incoming(message, "стикер"))
        try:
            sticker = message.sticker
            file_id = (
                sticker.thumbnail.file_id
                if sticker.thumbnail
                else sticker.file_id
            )
            image_bytes = _download_file_bytes(bot, file_id)
            description = _describe_image(
                groq_client,
                image_bytes,
                "Опиши стикер коротко, 3–6 словами. Укажи эмоцию или действие.",
                get_message_actor_id(message),
                "sticker",
            )
            prompt = f"[Стикер: {description}]"
        except GroqQuotaExceeded as exc:
            logger.warning(
                "[GROQ][QUOTA][VISION_REJECTED] chat=%s model=%s reason=%s retry_after=%.1f",
                chat_id, exc.model, exc.reason, exc.retry_after,
            )
            send_quota_notice(
                bot, chat_id, exc, feature="photo",
                actor_id=get_message_actor_id(message),
            )
            return
        except Exception:
            logger.exception("Не удалось распознать стикер в чате %s", chat_id)
            emoji = message.sticker.emoji or "неизвестная эмоция"
            prompt = f"[Стикер: эмоция {emoji}]"

        process_ai_message(
            bot,
            ai_service,
            chat_id,
            prompt,
            on_music_search=music_search_handler or on_music_search,
            is_sticker=True,
            actor_id=get_message_actor_id(message),
            actor_name=(
                getattr(getattr(message, "from_user", None), "first_name", None)
                or getattr(getattr(message, "from_user", None), "username", None)
            ) if get_message_actor_id(message) is not None else None,
            request_type="sticker",
            guard_checked=guard_decision is not None,
            guard_decision=guard_decision,
        )

    def _handle_photo(message, music_search_handler=None, typing_status=None, guard_decision=None):
        chat_id = message.chat.id
        _cancel_media_music_searches(cancel_music_search, cancel_popular_search, message)


        try:
            image_bytes = _download_file_bytes(bot, message.photo[-1].file_id)
            description = _describe_image(
                groq_client,
                image_bytes,
                "Перепиши текст или условие задачи с картинки. Если текста нет, кратко опиши изображение.",
                get_message_actor_id(message),
                "photo",
            )
            caption = f" Подпись пользователя: «{message.caption}». " if message.caption else ""
            prompt = f"[Фото: {description}].{caption}"
        except GroqQuotaExceeded as exc:
            logger.warning(
                "[GROQ][QUOTA][VISION_REJECTED] chat=%s model=%s reason=%s retry_after=%.1f",
                chat_id, exc.model, exc.reason, exc.retry_after,
            )
            send_quota_notice(
                bot, chat_id, exc, feature="photo",
                actor_id=get_message_actor_id(message),
            )
            return
        except Exception:
            logger.exception("Не удалось распознать фото в чате %s", chat_id)
            prompt = "Пользователь прислал фото, но я не смог его распознать."

        process_ai_message(
            bot,
            ai_service,
            chat_id,
            prompt,
            on_music_search=music_search_handler or on_music_search,
            actor_id=get_message_actor_id(message),
            actor_name=(
                getattr(getattr(message, "from_user", None), "first_name", None)
                or getattr(getattr(message, "from_user", None), "username", None)
            ) if get_message_actor_id(message) is not None else None,
            typing_status=typing_status,
            request_type="photo",
            guard_checked=guard_decision is not None,
            guard_decision=guard_decision,
        )

    @bot.message_handler(content_types=["video"])
    def handle_video(message):
        _cancel_media_music_searches(cancel_music_search, cancel_popular_search, message)

        user_logger.info(log_incoming(message, "видео"))
        bot.reply_to(
            message,
            "Ого, видео!  Я пока не умею смотреть видео напрямую, "
            "но можешь прислать скриншот — я его разберу.",
        )

    def _run_guarded_media(message, handler, media_type: str) -> None:
        # Voice logging is deferred until Whisper completes so the recognized
        # text can be included. Other media is logged only after admission.
        user_id = get_message_actor_id(message)
        guard_id = (
            user_id
            if isinstance(user_id, int)
            and not isinstance(user_id, bool)
            and user_id > 0
            else abs(message.chat.id)
        )
        acquired = False
        decision = None
        if request_guard is not None:
            caption = getattr(message, "caption", None) or ""
            decision = request_guard.try_acquire(
                guard_id,
                content_length=len(caption),
                category=media_type,
                # Persistent category budgets are enforced by the outer
                # moderation admission; this guard only reserves workload.
                # In the real Telegram wrapper, SQLite moderation has already
                # counted the category. Standalone callers still use this guard's
                # local category bucket.
                count_request=trace_id_var.get() == "-",
                chat_id=message.chat.id,
                defer_limit_warning=True,
            )
            if not decision.allowed:
                logger.warning(
                    "Медиа-запрос отклонён RequestGuard. Чат: %s, тип: %s, причина: %s.",
                    message.chat.id,
                    media_type,
                    decision.reason,
                )
                send_request_guard_notice(
                    bot, message.chat.id, decision,
                    category=media_type,
                )
                return
            acquired = True
        if media_type == "photo":
            user_logger.info(log_incoming(message, "фото"))
        transferred = False
        music_search_handler = on_music_search
        if acquired and on_music_search is not None:
            def transfer_media_reservation(chat_id, query, *, actor_id=None):
                nonlocal transferred
                # execute_music_search now owns the media request's existing
                # reservation. It will either release it on an early exit or
                # keep it until the worker finishes.
                transferred = True
                return on_music_search(
                    chat_id,
                    query,
                    actor_id=actor_id,
                    guard_checked=True,
                )
            music_search_handler = transfer_media_reservation

        try:
            if media_type in {"voice", "photo"}:
                with TypingStatus(bot, message.chat.id) as typing_status:
                    handler(
                        message,
                        music_search_handler,
                        typing_status=typing_status,
                        guard_decision=decision,
                    )
            else:
                handler(
                    message,
                    music_search_handler,
                    guard_decision=decision,
                )
        finally:
            if acquired and not transferred:
                request_guard.release(guard_id)

    @bot.message_handler(content_types=["voice"])
    def handle_voice(message):
        _run_guarded_media(message, _handle_voice, "voice")

    @bot.message_handler(content_types=["sticker"])
    def handle_sticker(message):
        _run_guarded_media(message, _handle_sticker, "sticker")

    @bot.message_handler(content_types=["photo"])
    def handle_photo(message):
        _run_guarded_media(message, _handle_photo, "photo")
