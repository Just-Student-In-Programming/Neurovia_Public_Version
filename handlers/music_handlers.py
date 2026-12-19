"""Telegram music search, session management, and lyrics UI handlers."""

import html
import inspect
import itertools
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from telebot import types

import config
from core.request_context import (
    chat_id_var,
    set_session_id,
    session_id_var,
    trace_id_var,
    user_id_var,
)
from handlers.common import get_message_actor_id, log_incoming, record_user_callback
from handlers.keyboards import (
    MUSIC_BUTTON_ALIASES,
    SYSTEM_REPLY_BUTTONS,
    build_main_keyboard,
)
from presentation import MessageRenderer
from presentation.telegram_delivery import safe_answer_callback_query
from prompts.content import MUSIC_PROMPTS
from services.mode_manager import ModeManager
from services.runtime_metrics import get_runtime_metrics
from services.music_task_queue import MusicTaskQueue
from music.domain.identity import (
    _genius_lyrics_record_id,
    _normalise_track_identity,
)
from music.presentation.telegram.lyrics_ui import (
    LyricsUIState,
    format_lyrics_page,
    split_lyrics_pages,
)
from music.presentation.telegram.session import MusicSearchSession
from services.music_search_utils import (
    clean_music_clue,
    detect_music_variant,
    extract_artist_search_query,
    format_music_clues_context,
    is_artist_hint,
    is_music_feedback_only,
    is_music_refinement,
    is_music_status_question,
    is_short_music_clue,
)

logger = logging.getLogger("music.search")
mode_logger = logging.getLogger("music.mode")
user_logger = logging.getLogger("neurovia.user")


def _detect_session_music_variant(session, user_text: str) -> str | None:
    """Accept version refinements only for active audio results, never lyrics mode."""
    if (
        session.mode == "lyrics"
        or session.phase not in {"audio_candidates", "completed"}
    ):
        return None
    return detect_music_variant(user_text)


def _should_ignore_long_audio_refinement(session, user_text: str) -> bool:
    """Keep ordinary long chat messages out of an active audio-candidate session."""
    return (
        session.phase == "audio_candidates"
        and len(user_text.split()) >= 4
        and not _detect_session_music_variant(session, user_text)
        and not is_music_refinement(user_text)
        and not is_artist_hint(user_text)
    )


def _build_music_variant_query(
    clues: list[str],
    candidates: list[dict],
    variant: str,
) -> str:
    """Prefer resolved track metadata over a lyric fragment for version searches."""
    if candidates:
        candidate = candidates[0]
        identity = (
            f"{candidate.get('artist') or ''} "
            f"{candidate.get('title') or ''}"
        )
        return f"{identity} {variant}".strip()
    return f"{clues[-1]} {variant}".strip() if clues else variant


def _query_matches_candidate_identity(query: str, candidate: dict) -> bool:
    """Allow raw-query fallback only when it names the resolved song."""
    ignored = {
        "найди", "найти", "песня", "песню", "песни", "трек", "треки",
        "музыка", "музыку", "скачай", "скинь", "кинь", "мне",
        "это", "там", "еще", "ещё", "поет", "поёт", "исполнитель",
    }

    def tokens(value: object) -> set[str]:
        normalized = str(value or "").casefold().replace("ё", "е")
        normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
        return {
            token for token in normalized.split()
            if len(token) > 1 and token not in ignored
        }

    query_tokens = tokens(query)
    identity_tokens = tokens(
        f"{candidate.get('artist') or ''} {candidate.get('title') or ''}"
    )
    if len(query_tokens) < 2 or not identity_tokens:
        return False
    overlap = len(query_tokens & identity_tokens) / len(query_tokens)
    return overlap >= 0.8


def _is_noisy_lyric_candidate(candidate: dict) -> bool:
    """Identify a weak lyric verification score that warrants direct audio fallback."""
    score = candidate.get("_match_score")
    if score is None:
        return False
    try:
        return float(score) < 0.80
    except (TypeError, ValueError):
        return True



def _is_explicit_music_rejection(value: str) -> bool:
    """Accept only unambiguous rejection phrases after a result was delivered."""
    normalized = " ".join(
        re.sub(r"[^\w\s]", " ", str(value or "").casefold()).split()
    )
    return normalized in {
        "не та песня",
        "другая песня",
        "другую песню",
        "не то",
        "не тот трек",
        "другой трек",
    }


def _looks_like_non_music_request(value: str) -> bool:
    """Recognize explicit non-music intents while a clue window is open."""
    normalized = " ".join(
        re.sub(r"[^\w\s]", " ", str(value or "").casefold()).split()
    )
    command_prefixes = (
        "расскажи ", "пошути", "объясни ", "переведи ", "реши ",
        "посчитай ", "напиши ", "составь ", "сделай ", "сгенерируй ",
        "придумай ", "подскажи ", "посоветуй ", "сравни ", "рассчитай ",
    )
    markers = (
        "анекдот", "погода", "курс валют", "курс доллара", "курс евро",
        "биткоин", "акции", "цена ", "стоимость ", "рецепт",
        "как приготовить", "где купить", "перевод", "реши задачу",
        "что такое", "кто такой", "помоги мне", "новости",
        "сколько времени", "который час", "как дела", "привет",
        "здравствуй", "доброе утро", "спасибо", "пока", "hello", "hi",
        "возможности", "очисти историю",
    )
    return normalized.startswith(command_prefixes) or any(
        marker in normalized for marker in markers
    )



def _music_match_marker(track: dict) -> str:
    """Return an explicit quality marker for every selectable audio result."""
    identity_status = str(track.get("identity_status") or "").casefold()
    if identity_status == "alternative":
        return "?"
    if identity_status == "uncertain":
        return "≈"
    if identity_status == "confirmed":
        return "✓"

    confidence = track.get("match_confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        return "✓" if confidence >= 0.8 else "≈" if confidence >= 0.5 else "?"

    normalized = str(confidence or "").casefold()
    if normalized == "high":
        return "✓"
    if normalized == "medium":
        return "≈"
    return "?"


def _is_youtube_audio_result(track: dict) -> bool:
    """Identify YouTube candidates by provider label or canonical URL."""
    source = str(track.get("source") or "").casefold()
    url = str(track.get("url") or "").casefold()
    return "youtube" in source or "youtube.com" in url or "youtu.be/" in url


def _filter_unavailable_audio_results(
    session: MusicSearchSession,
    results: list[dict],
) -> list[dict]:
    """Keep disabled providers out of every later result page in this session."""
    available = list(results)
    if "youtube" in session.unavailable_sources:
        available = [
            track for track in available
            if not _is_youtube_audio_result(track)
        ]
    return available


def _build_music_reject_markup(session: MusicSearchSession):
    """Build the refinement button only for sessions with an attributable owner."""
    owner_id = session.owner_id
    if (
        not isinstance(owner_id, int)
        or isinstance(owner_id, bool)
        or owner_id <= 0
    ):
        return None
    return types.InlineKeyboardMarkup().add(
        types.InlineKeyboardButton(
            "Не та песня?",
            callback_data=f"music_reject_{session.session_id}_{owner_id}",
        )
    )


SESSION_TTL_SECONDS = 30 * 60
AWAITING_CLUE_TTL_SECONDS = 3 * 60
MUSIC_UI_TTL_SECONDS = SESSION_TTL_SECONDS
MAX_MUSIC_UI_SCREENS = 1000
ANONYMOUS_SESSION_KEY_OFFSET = 1 << 62
LYRICS_INPUT_MAX_CHARS = 20000




def register_music_handlers(
    bot,
    ai_service,
    music_service,
    lyrics_service,
    music_pending: ModeManager,
    request_guard=None,
    cancel_popular_search=None,
) -> tuple[
    Callable[..., None],
    Callable[..., bool],
    Callable[..., None],
]:
    """Register music commands, callbacks, and per-user search sessions."""
    def clean_provider_query_part(value: object) -> str:
        """Use the music service's canonical Genius-metadata cleaner."""
        cleaner = getattr(music_service, "_clean_provider_query_part", None)
        if callable(cleaner):
            cleaned = cleaner(str(value or ""))
            if isinstance(cleaned, str):
                return cleaned
        return str(value or "").strip()

    sessions: dict[tuple[int, int], MusicSearchSession] = {}
    sessions_lock = threading.RLock()
    session_ids = itertools.count(1)
    music_workers_lock = threading.Lock()
    music_workers_shutdown = False

    # Music concurrency is isolated from the general RequestGuard pool.
    # Incoming music requests still pass its per-user rate limits, while this
    # queue owns the separate active-worker and pending-task capacity.
    music_task_queue = MusicTaskQueue(
        max_workers=4,
        max_pending=100,
    )
    # Search pools and the downloader have their own limits; uploads are
    # separately capped so slow Telegram writes cannot occupy every worker.
    music_upload_semaphore = threading.BoundedSemaphore(2)

    def acquire_session_slot(
        semaphore: threading.BoundedSemaphore,
        session: MusicSearchSession,
        timeout: float,
    ) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if session.cancel_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if semaphore.acquire(timeout=min(0.25, remaining)):
                if session.cancel_event.is_set():
                    semaphore.release()
                    return False
                return True

    def acquire_music_request(
        chat_id: int,
        actor_id: int | None,
        content_length: int,
        *,
        count_search: bool = True,
        transferred_reservation: bool = False,
    ):
        if request_guard is None:
            return None, True
        guard_id = (
            actor_id
            if isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
            else abs(chat_id)
        )
        count_budget = not (
            transferred_reservation and trace_id_var.get() == "-"
        )
        decision_kwargs = {
            "content_length": content_length,
            "category": "music",
            "reserve_concurrency": False,
            "chat_id": chat_id,
            "defer_limit_warning": True,
        }
        if not count_budget:
            decision_kwargs["count_request"] = False
        if transferred_reservation:
            decision_kwargs["check_min_interval"] = False
        decision = request_guard.try_acquire(guard_id, **decision_kwargs)
        if not decision.allowed:
            logger.warning(
                "Музыкальный запрос отклонён RequestGuard. Чат: %s, пользователь: %s, причина: %s.",
                chat_id, guard_id, decision.reason,
            )
            if not getattr(decision, "moderation_handled", False):
                bot.send_message(chat_id, "Сейчас слишком много запросов. Подожди немного и попробуй снова.")
            return guard_id, False

        search_decision = None
        if count_search:
            search_kwargs = {
                "content_length": content_length,
                "category": "music_search",
                "reserve_concurrency": False,
                "chat_id": chat_id,
                "defer_limit_warning": True,
                "check_min_interval": False,
            }
            if not count_budget:
                search_kwargs["count_request"] = False
            search_decision = request_guard.try_acquire(guard_id, **search_kwargs)
            if not search_decision.allowed:
                logger.warning(
                    "Поиск музыки отклонён подлимитом. Чат: %s, пользователь: %s, причина: %s.",
                    chat_id, guard_id, search_decision.reason,
                )
                if not getattr(search_decision, "moderation_handled", False):
                    bot.send_message(chat_id, "Лимит поисковых запросов музыки исчерпан. Попробуй позже.")
                return guard_id, False

        # A single incoming operation can reach both thresholds. Prefer the
        # more specific search warning and never send two notices for it.
        if search_decision is not None and getattr(search_decision, "limit_warning", False):
            request_guard.notify_limit_warning(guard_id, search_decision)
        elif getattr(decision, "limit_warning", False):
            request_guard.notify_limit_warning(guard_id, decision)
        return guard_id, True

    def release_session_guard(session: MusicSearchSession) -> None:
        guard_id = session.guard_user_id if session.guard_reserved else None
        session.guard_user_id = None
        session.guard_owner = None
        session.guard_reserved = False
        if guard_id is not None and request_guard is not None:
            request_guard.release(guard_id)

    def release_unowned_session_guard(session: MusicSearchSession) -> None:
        """Release a reservation only when no background worker owns it."""
        with sessions_lock:
            if session.guard_owner is None:
                release_session_guard(session)

    def start_music_worker(target, *, name: str, chat_id: int, session: MusicSearchSession) -> bool:
        guard_id = session.guard_user_id
        if guard_id is None:
            guard_id = (
                session.owner_id
                if isinstance(session.owner_id, int) and session.owner_id > 0
                else abs(chat_id)
            )

        def on_start() -> None:
            with sessions_lock:
                session.guard_user_id = guard_id
                session.guard_owner = name
                # MusicTaskQueue has its own worker cap and no longer
                # reserves the general RequestGuard concurrency slot.
                session.guard_reserved = False

        def on_finish() -> None:
            with sessions_lock:
                if session.guard_owner == name:
                    session.guard_owner = None
                    session.guard_reserved = False

        with music_workers_lock:
            if music_workers_shutdown:
                release_unowned_session_guard(session)
                bot.send_message(chat_id, "Музыкальный поиск сейчас завершает работу. Попробуй позже.")
                return False

        bind_music_session_context(chat_id, session)
        queue_owner_id = guard_id
        if not (
            isinstance(session.owner_id, int)
            and not isinstance(session.owner_id, bool)
            and session.owner_id > 0
        ):
            # Anonymous Telegram updates have no stable sender ID. Keep their
            # queue identity session-scoped instead of sharing abs(chat_id).
            queue_owner_id = ANONYMOUS_SESSION_KEY_OFFSET + session.session_id
        accepted, reason, queue_position = music_task_queue.submit(
            queue_owner_id,
            session,
            target,
            name=name,
            on_start=on_start,
            on_finish=on_finish,
        )
        if not accepted:
            release_unowned_session_guard(session)
            if reason == "queue_full":
                logger.warning("Музыкальная очередь заполнена; запрос отклонён.")
                bot.send_message(
                    chat_id,
                    "Очередь музыкальных запросов заполнена. Попробуй повторить немного позже.",
                )
            elif reason == "user_pending":
                bot.send_message(
                    chat_id,
                    "У тебя уже есть музыкальный запрос в очереди. Дождись его выполнения.",
                )
            else:
                logger.error("Не удалось поставить музыкальную задачу в очередь: %s.", reason)
                bot.send_message(chat_id, "Не удалось запустить музыкальный поиск. Попробуй ещё раз.")
            return False

        if queue_position > 1:
            logger.info(
                "Музыкальная задача поставлена в очередь. Чат: %s, поиск: %s, позиция: %s.",
                chat_id,
                session.session_id,
                queue_position,
            )
            bot.send_message(
                chat_id,
                f"Запрос добавлен в очередь. Ожидающих задач: {queue_position}.",
            )
        return True

    def bind_music_session_context(
        chat_id: int,
        session: MusicSearchSession,
    ) -> None:
        """Keep one trace ID across Telegram callbacks and queued workers."""
        if session.trace_id in ("", "-") or trace_id_var.get() == "-":
            return
        trace_id_var.set(session.trace_id)
        chat_id_var.set(str(chat_id))
        user_id_var.set(
            str(session.owner_id)
            if isinstance(session.owner_id, int)
            and not isinstance(session.owner_id, bool)
            and session.owner_id > 0
            else "-"
        )
        session_id_var.set(str(session.session_id))

    def session_key(chat_id: int, actor_id: int | None) -> tuple[int, int]:
        valid_actor = (
            isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
        )
        return chat_id, actor_id if valid_actor else 0

    def session_storage_key(
        chat_id: int,
        session: MusicSearchSession,
    ) -> tuple[int, int]:
        owner_id = session.owner_id
        if (
            isinstance(owner_id, int)
            and not isinstance(owner_id, bool)
            and owner_id > 0
        ):
            return session_key(chat_id, owner_id)
        # Telegram hides anonymous administrators' user IDs. Give every
        # anonymous operation its own storage/queue identity instead of
        # sharing one mutable chat-level session.
        return chat_id, ANONYMOUS_SESSION_KEY_OFFSET + session.session_id

    def current_session(
        chat_id: int,
        session_id: int | None = None,
        actor_id: int | None = None,
    ) -> MusicSearchSession | None:
        expired_key = None
        with sessions_lock:
            if session_id is not None:
                match = next(
                    (
                        (key, value)
                        for key, value in sessions.items()
                        if key[0] == chat_id and value.session_id == session_id
                    ),
                    (None, None),
                )
                key, session = match
                if session is not None and actor_id is not None:
                    valid_actor = (
                        isinstance(actor_id, int)
                        and not isinstance(actor_id, bool)
                        and actor_id > 0
                    )
                    valid_owner = (
                        isinstance(session.owner_id, int)
                        and not isinstance(session.owner_id, bool)
                        and session.owner_id > 0
                    )
                    # A callback from a group member may operate on an
                    # anonymous session: Telegram does not reveal its author.
                    if valid_owner and (not valid_actor or actor_id != session.owner_id):
                        return None
            elif actor_id is not None:
                valid_actor = (
                    isinstance(actor_id, int)
                    and not isinstance(actor_id, bool)
                    and actor_id > 0
                )
                if not valid_actor:
                    return None
                key = session_key(chat_id, actor_id)
                session = sessions.get(key)
            else:
                matches = [
                    (key, value) for key, value in sessions.items()
                    if key[0] == chat_id
                ]
                if len(matches) != 1:
                    return None
                key, session = matches[0]

            if session is None or session.cancel_event.is_set():
                return None

            now = time.monotonic()
            if (
                session.phase == "awaiting_clue"
                and session.awaiting_clue_expires_at is not None
                and now >= session.awaiting_clue_expires_at
            ):
                session.phase = "completed"
                session.awaiting_clue_expires_at = None
                logger.info(
                    "[MUSIC][SESSION][CLUE_WINDOW_EXPIRED] trace_id=%s chat=%s user=%s search=%s",
                    session.trace_id, chat_id, session.owner_id, session.session_id,
                )
            if now - session.last_activity >= SESSION_TTL_SECONDS:
                sessions.pop(key, None)
                session.cancel_event.set()
                release_unowned_session_guard(session)
                music_pending.pop(key, None)
                expired_key = key
            else:
                session.last_activity = now
                bind_music_session_context(chat_id, session)
                return session

        if expired_key is not None:
            music_task_queue.cancel_session(session)
            with session.upload_lock:
                pass
            delete_session_messages(chat_id, session)
            delete_music_screen(chat_id, actor_id=session.owner_id or 0)
            logger.info(
                "Музыкальная сессия истекла по бездействию. Чат: %s, поиск: %s.",
                chat_id,
                session.session_id,
            )
        return None

    def is_current(chat_id: int, session: MusicSearchSession) -> bool:
        return current_session(
            chat_id,
            session.session_id,
            actor_id=session.owner_id,
        ) is session

    def delete_session_messages(
        chat_id: int,
        session: MusicSearchSession,
    ) -> None:
        """Delete UI messages published by one invalidated session."""
        with session.ui_lock:
            message_ids = set(session.ui_message_ids)
            if session.results_message_id is not None:
                message_ids.add(session.results_message_id)
            if session.status_message_id is not None:
                message_ids.add(session.status_message_id)
            session.ui_message_ids.clear()
            session.results_message_id = None
            session.status_message_id = None
            for message_id in message_ids:
                try:
                    bot.delete_message(chat_id, message_id)
                except Exception:
                    logger.debug(
                        "Не удалось удалить сообщение предыдущей музыкальной сессии.",
                        exc_info=True,
                    )

    def cancel_session_if_current(
        chat_id: int,
        session: MusicSearchSession,
    ) -> bool:
        """Cancel only the exact session that still owns this user's search slot."""
        key = session_storage_key(chat_id, session)
        with sessions_lock:
            if sessions.get(key) is not session:
                return False
            sessions.pop(key, None)
            session.cancel_event.set()
            release_unowned_session_guard(session)
            music_pending.pop(key, None)
        music_task_queue.cancel_session(session)
        delete_session_messages(chat_id, session)
        delete_music_screen(chat_id, actor_id=session.owner_id)
        return True

    def clear_music_modes_for_chat(chat_id: int) -> None:
        """Clear a chat's modes for both ModeManager and legacy dict callers."""
        pop_chat = getattr(music_pending, "pop_chat", None)
        if callable(pop_chat):
            pop_chat(chat_id)
            return

        # Some integration tests and older callers still provide a plain
        # mapping. Keep that interface working without weakening user scoping.
        try:
            keys = tuple(music_pending)
        except TypeError:
            return

        for key in keys:
            belongs_to_chat = (
                key == chat_id
                or (
                    isinstance(key, tuple)
                    and bool(key)
                    and key[0] == chat_id
                )
            )
            if belongs_to_chat:
                music_pending.pop(key, None)

    def cancel_music_search(
        chat_id: int | None = None,
        *,
        actor_id: int | None = None,
        shutdown: bool = False,
        wait_timeout: float = 5.0,
        clear_awaiting_clue: bool = False,
    ) -> bool:
        """Invalidate sessions or passivate a clue window; report shutdown completion."""
        nonlocal music_workers_shutdown
        if clear_awaiting_clue:
            if (
                chat_id is None
                or not isinstance(actor_id, int)
                or isinstance(actor_id, bool)
                or actor_id <= 0
            ):
                return False
            with sessions_lock:
                session = sessions.get(session_key(chat_id, actor_id))
                if session is not None and session.phase == "awaiting_clue":
                    session.phase = "completed"
                    session.awaiting_clue_expires_at = None
                    logger.info(
                        "[MUSIC][SESSION][CLUE_WINDOW_CLEARED] trace_id=%s chat=%s user=%s search=%s reason=system_action",
                        session.trace_id, chat_id, actor_id, session.session_id,
                    )
            return False
        with music_workers_lock:
            if shutdown:
                music_workers_shutdown = True

        with sessions_lock:
            if chat_id is None:
                affected_items = list(sessions.items())
                sessions.clear()
                music_pending.clear()
            elif actor_id is None:
                affected_items = [
                    (key, session)
                    for key, session in sessions.items()
                    if key[0] == chat_id
                ]
                for key, _session in affected_items:
                    sessions.pop(key, None)
                clear_music_modes_for_chat(chat_id)
            elif (
                isinstance(actor_id, int)
                and not isinstance(actor_id, bool)
                and actor_id > 0
            ):
                key = session_key(chat_id, actor_id)
                session = sessions.pop(key, None)
                affected_items = [(key, session)] if session is not None else []
                music_pending.pop(key, None)
            else:
                # An anonymous Telegram sender cannot be mapped to one admin.
                # Cancel only anonymous operations in this chat, never named users.
                affected_items = [
                    (key, session)
                    for key, session in sessions.items()
                    if key[0] == chat_id
                    and not (
                        isinstance(session.owner_id, int)
                        and not isinstance(session.owner_id, bool)
                        and session.owner_id > 0
                    )
                ]
                for key, _session in affected_items:
                    sessions.pop(key, None)
                music_pending.pop(session_key(chat_id, 0), None)

            upload_may_complete = any(
                session.upload_in_progress or session.upload_delivery_confirmed
                for _key, session in affected_items
            )
            for _key, session in affected_items:
                session.cancel_event.set()

        affected = []
        for _key, session in affected_items:
            music_task_queue.cancel_session(session)
            # Invalidate immediately. A Telegram upload already in progress
            # cannot be interrupted safely; its worker owns final cleanup.
            delete_session_messages(_key[0], session)
            release_unowned_session_guard(session)
            affected.append(session)

        if chat_id is not None:
            delete_music_screen(chat_id, actor_id=actor_id)

        if affected:
            logger.info(
                "Отменены активные музыкальные операции. Область: %s, задач: %s.",
                chat_id if actor_id is None else f"{chat_id}/{actor_id}",
                len(affected),
            )

        shutdown_complete = None
        if shutdown:
            shutdown_complete = music_task_queue.shutdown(wait_timeout=wait_timeout)
            if not shutdown_complete:
                logger.warning(
                    "После ожидания завершения осталось музыкальных задач: %s.",
                    music_task_queue.active_count,
                )
            else:
                logger.info("Все фоновые музыкальные задачи завершены.")

        return shutdown_complete if shutdown else upload_may_complete

    def create_session(
        chat_id: int,
        clues: list[str],
        actor_id: int | None = None,
        *,
        mode: str = "search",
    ) -> MusicSearchSession:
        expired_sessions = []
        now = time.monotonic()
        session_id = next(session_ids)
        valid_actor = (
            isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
        )
        key = (
            session_key(chat_id, actor_id)
            if valid_actor
            else (chat_id, ANONYMOUS_SESSION_KEY_OFFSET + session_id)
        )
        with sessions_lock:
            for saved_key, saved_session in tuple(sessions.items()):
                if now - saved_session.last_activity >= SESSION_TTL_SECONDS:
                    sessions.pop(saved_key, None)
                    saved_session.cancel_event.set()
                    release_unowned_session_guard(saved_session)
                    music_pending.pop(saved_key, None)
                    expired_sessions.append((saved_key, saved_session))

            previous = sessions.pop(key, None)
            if previous is not None:
                previous.cancel_event.set()
                release_unowned_session_guard(previous)

            session = MusicSearchSession(
                session_id=session_id,
                cancel_event=threading.Event(),
                clues=clues[-5:],
                owner_id=actor_id,
                trace_id=trace_id_var.get(),
                mode=mode,
            )
            sessions[key] = session

        if previous is not None:
            music_task_queue.cancel_session(previous)
            with previous.upload_lock:
                pass
            # Wait for any in-flight UI publication, then remove its messages.
            delete_session_messages(chat_id, previous)
        for expired_key, expired_session in expired_sessions:
            music_task_queue.cancel_session(expired_session)
            with expired_session.upload_lock:
                pass
            delete_session_messages(expired_key[0], expired_session)
            delete_music_screen(expired_key[0], actor_id=expired_key[1])
        _prune_music_ui_state(now)
        return session

    lyrics_state = LyricsUIState()
    music_ui_messages: dict[tuple[int, int], int] = {}
    music_ui_states: dict[tuple[int, int], str] = {}
    music_ui_access: OrderedDict[tuple[int, int], float] = OrderedDict()

    def _cleanup_music_ui_entries(entries) -> None:
        for (chat_id, _actor_id), message_id, state in entries:
            if message_id is None:
                continue
            try:
                if state == "lyrics_page":
                    bot.edit_message_reply_markup(
                        chat_id=chat_id,
                        message_id=message_id,
                        reply_markup=None,
                    )
                else:
                    bot.delete_message(chat_id, message_id)
            except Exception:
                logger.debug(
                    "Не удалось очистить устаревший музыкальный экран. Чат: %s.",
                    chat_id,
                    exc_info=True,
                )

    def _prune_music_ui_state(now: float | None = None) -> None:
        """Expire inactive music screens and enforce the bounded UI-state cache."""
        current = time.monotonic() if now is None else now
        removed = []
        with sessions_lock:
            for key, accessed_at in tuple(music_ui_access.items()):
                if current - accessed_at < MUSIC_UI_TTL_SECONDS:
                    continue
                removed.append((
                    key,
                    music_ui_messages.pop(key, None),
                    music_ui_states.pop(key, None),
                ))
                music_ui_access.pop(key, None)

            max_screens = max(1, MAX_MUSIC_UI_SCREENS)
            while len(music_ui_access) > max_screens:
                key, _accessed_at = music_ui_access.popitem(last=False)
                removed.append((
                    key,
                    music_ui_messages.pop(key, None),
                    music_ui_states.pop(key, None),
                ))

        _cleanup_music_ui_entries(removed)

    def lyrics_key(scope_key: tuple[int, int], track_id: str):
        return lyrics_state.key(scope_key, track_id)

    def _get_lyrics_pages(scope_key, track_id):
        return lyrics_state.get_pages(scope_key, track_id)

    def _get_active_lyrics_track(scope_key):
        return lyrics_state.get_active_track(scope_key)

    def _get_lyrics_last_page(cache_key) -> int:
        return lyrics_state.get_last_page(cache_key)

    def _get_lyrics_title(scope_key, track_id: str) -> str | None:
        return lyrics_state.get_title(scope_key, track_id)

    def _get_lyrics_mode(cache_key) -> str | None:
        return lyrics_state.get_mode(cache_key)

    def _set_lyrics_last_page(cache_key, page_index: int) -> None:
        lyrics_state.set_last_page(cache_key, page_index)

    def _store_lyrics_state(
        scope_key,
        track_id: str,
        pages: list[str],
        title: str,
        mode: str,
        *,
        last_page: int = 0,
        make_active: bool = True,
    ) -> None:
        lyrics_state.store(
            scope_key,
            track_id,
            pages,
            title,
            mode,
            last_page=last_page,
            make_active=make_active,
        )

    def show_music_screen(
        chat_id: int,
        text: str,
        reply_markup,
        state: str,
        message_id: int | None = None,
        actor_id: int | None = None,
    ) -> None:
        """Replace this user's temporary music screen with a fresh message."""
        _prune_music_ui_state()
        key = session_key(chat_id, actor_id)
        with sessions_lock:
            previous_id = message_id or music_ui_messages.get(key)
            previous_is_lyrics = music_ui_states.get(key) == "lyrics_page"
        if previous_id is not None and not previous_is_lyrics:
            try:
                bot.delete_message(chat_id, previous_id)
            except Exception:
                logger.debug(
                    "Не удалось удалить предыдущее музыкальное сообщение. Чат: %s.",
                    chat_id,
                    exc_info=True,
                )

        sent_messages = MessageRenderer(bot).send(
            chat_id,
            text,
            reply_markup=reply_markup,
            markdown=False,
        )
        if not sent_messages:
            return
        with sessions_lock:
            music_ui_messages[key] = sent_messages[-1].message_id
            music_ui_states[key] = state
            music_ui_access[key] = time.monotonic()
            music_ui_access.move_to_end(key)
        _prune_music_ui_state()

    def delete_music_screen(
        chat_id: int,
        actor_id: int | None = None,
    ) -> None:
        """Remove one user's music screen, or every music screen in a chat."""
        with sessions_lock:
            if actor_id is None:
                keys = [key for key in music_ui_messages if key[0] == chat_id]
            else:
                keys = [session_key(chat_id, actor_id)]
            removed = [
                (
                    key,
                    music_ui_messages.pop(key, None),
                    music_ui_states.pop(key, None),
                )
                for key in keys
            ]
            for key in keys:
                music_ui_access.pop(key, None)

        for _key, message_id, state in removed:
            if message_id is None or state == "lyrics_page":
                continue
            try:
                bot.delete_message(chat_id, message_id)
            except Exception:
                logger.debug(
                    "Не удалось удалить временное музыкальное меню. Чат: %s.",
                    chat_id,
                    exc_info=True,
                )

    def clear_search_status(chat_id: int, session: MusicSearchSession) -> None:
        """Remove the temporary search-status message when it is no longer useful."""
        message_id = session.status_message_id
        session.status_message_id = None
        if message_id is None:
            return
        try:
            bot.delete_message(chat_id, message_id)
        except Exception:
            logger.debug(
                "Не удалось удалить сообщение статуса музыкального поиска. Чат: %s.",
                chat_id,
                exc_info=True,
            )

    def music_menu_markup():
        keyboard = types.InlineKeyboardMarkup(row_width=1)
        keyboard.add(
            types.InlineKeyboardButton("Найти и скачать песню", callback_data="music_search"),
            types.InlineKeyboardButton("Получить весь текст песни", callback_data="music_lyrics"),
            types.InlineKeyboardButton("Продолжить песню", callback_data="music_continue"),
        )
        return keyboard

    def lyrics_page_markup(scope_key: tuple[int, int], track_id: str, page_index: int):
        cache_key = lyrics_key(scope_key, track_id)
        pages = _get_lyrics_pages(scope_key, track_id) or []
        buttons = []
        if page_index > 0:
            buttons.append(types.InlineKeyboardButton(
                "‹", callback_data=f"music_lyrics_page_{track_id}_{page_index - 1}_{scope_key[1]}"
            ))
        if page_index + 1 < len(pages):
            buttons.append(types.InlineKeyboardButton(
                "›", callback_data=f"music_lyrics_page_{track_id}_{page_index + 1}_{scope_key[1]}"
            ))
        keyboard = types.InlineKeyboardMarkup(row_width=2)
        if buttons:
            keyboard.row(*buttons)
        if _get_lyrics_mode(cache_key) == "continue":
            keyboard.add(types.InlineKeyboardButton(
                "Продолжить песню",
                callback_data=f"music_lyrics_continue_{track_id}_{page_index}_{scope_key[1]}",
            ))
        with sessions_lock:
            active_session = sessions.get(scope_key)
        if active_session is not None and active_session.candidates:
            keyboard.add(types.InlineKeyboardButton(
                "Не та песня?",
                callback_data=(
                    f"music_reject_{active_session.session_id}_{scope_key[1]}"
                ),
            ))
        keyboard.add(types.InlineKeyboardButton("В музыкальное меню", callback_data=f"music_menu_{scope_key[1]}"))
        return keyboard

    def record_product_metric(
        feature: str,
        *,
        is_error: bool,
        actor_id: int | None,
    ) -> None:
        """Persist a bounded product outcome without affecting AI request totals."""
        try:
            get_runtime_metrics().record_feature_event(
                feature,
                is_error=is_error,
                user_id=actor_id,
            )
        except Exception:
            logger.exception(
                "[METRICS][MUSIC] feature outcome persistence failed | feature=%s",
                feature,
            )

    def log_lyrics_event(
        chat_id: int,
        actor_id: int,
        action: str,
        status: str,
        *,
        session: MusicSearchSession | None = None,
        track_id: str | None = None,
        page: int | None = None,
        total_pages: int | None = None,
        reason: str | None = None,
        error_type: str | None = None,
    ) -> None:
        """Write one correlated technical and user-facing lyrics event."""
        trace_id = session.trace_id if session is not None else trace_id_var.get()
        session_id = session.session_id if session is not None else "-"
        logger.info(
            "[MUSIC][LYRICS] trace_id=%s chat=%s user=%s session=%s action=%s "
            "status=%s track_id=%s page=%s total_pages=%s reason=%s error=%s",
            trace_id, chat_id, actor_id, session_id, action, status,
            track_id or "-", page if page is not None else "-",
            total_pages if total_pages is not None else "-",
            reason or "-", error_type or "-",
        )
        if action in {"lyrics_lookup", "lyrics_continue_lookup"} and status in {
            "success",
            "not_found",
            "failed",
        }:
            record_product_metric(
                "lyrics",
                is_error=status != "success",
                actor_id=actor_id,
            )
        user_logger.info(
            "OUT | chat=%s | action=%s | status=%s | session=%s | track_id=%s | "
            "page=%s/%s | reason=%s | error=%s",
            chat_id, action, status, session_id, track_id or "-",
            page if page is not None else "-",
            total_pages if total_pages is not None else "-",
            reason or "-", error_type or "-",
        )

    def show_lyrics_page(
        chat_id: int, scope_key: tuple[int, int], track_id: str,
        page_index: int, message_id: int | None = None,
    ) -> None:
        cache_key = lyrics_key(scope_key, track_id)
        pages = _get_lyrics_pages(scope_key, track_id)
        if not pages or not 0 <= page_index < len(pages):
            return
        text = format_lyrics_page(pages, page_index)
        title = _get_lyrics_title(scope_key, track_id)
        if title:
            text = f"{title}\n\n{text}"
        markup = lyrics_page_markup(scope_key, track_id, page_index)
        if message_id is None:
            show_music_screen(
                chat_id, text, markup, "lyrics_page", actor_id=scope_key[1]
            )
        else:
            bot.edit_message_text(
                text, chat_id=chat_id, message_id=message_id,
                reply_markup=markup, parse_mode=None,
            )
        _set_lyrics_last_page(cache_key, page_index)

    def log_user_upload_result(
        chat_id: int,
        status: str,
        session: MusicSearchSession,
        track: dict,
        *,
        stage: str = "upload",
        size_bytes: int | None = None,
        message_id: int | None = None,
        error_type: str | None = None,
        attempt_id: int | None = None,
        reason: str | None = None,
    ) -> None:
        """Record the outcome of one concrete download/upload attempt."""
        if status in {"success", "failed", "unknown"}:
            record_product_metric(
                "music_download",
                is_error=status != "success",
                actor_id=session.owner_id,
            )
        user_logger.info(
            "OUT | chat=%s | action=music_upload | status=%s | search=%s | attempt=%s | stage=%s | "
            "title=%s | artist=%s | source=%s | size_bytes=%s | msg=%s | reason=%s | error=%s",
            chat_id,
            status,
            session.session_id,
            attempt_id if attempt_id is not None else "-",
            stage,
            json.dumps(track.get("title", "Без названия"), ensure_ascii=False),
            json.dumps(track.get("artist", "Неизвестный исполнитель"), ensure_ascii=False),
            track.get("source", "unknown"),
            size_bytes if size_bytes is not None else "-",
            message_id if message_id is not None else "-",
            reason or "-",
            error_type or "-",
        )

    def send_session_message(
        chat_id: int,
        session: MusicSearchSession,
        text: str,
        *,
        reply_markup=None,
        parse_mode: str | None = None,
        track_results: bool = False,
        track_status: bool = False,
    ):
        """Publish a session message only while that session still owns the UI."""
        with session.ui_lock:
            if not is_current(chat_id, session):
                return None
            sent_message = bot.send_message(
                chat_id,
                text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            message_id = getattr(sent_message, "message_id", None)
            if isinstance(message_id, int):
                session.ui_message_ids.add(message_id)
                if track_results:
                    session.results_message_id = message_id
                if track_status:
                    session.status_message_id = message_id
            return sent_message

    def send_audio_results(
        chat_id: int,
        session: MusicSearchSession,
        results: list[dict],
        *,
        include_new_search: bool = False,
        notice: str | None = None,
    ) -> None:
        """Publish one current result page with explicit quality and restart actions."""
        with session.ui_lock:
            if not is_current(chat_id, session):
                return

            previous_message_id = session.results_message_id
            session.results_message_id = None
            if previous_message_id is not None:
                session.ui_message_ids.discard(previous_message_id)
                try:
                    bot.delete_message(chat_id, previous_message_id)
                except Exception:
                    logger.debug(
                        "Не удалось удалить устаревшее сообщение с вариантами музыки.",
                        exc_info=True,
                    )

            results = _filter_unavailable_audio_results(session, results)
            session.audio_results = list(results)
            session.phase = "audio_candidates"

            keyboard = types.InlineKeyboardMarkup(row_width=1)
            for index, track in enumerate(results):
                duration = int(track.get("duration") or 0)
                mins, secs = divmod(duration, 60)
                duration_text = f"{mins}:{secs:02d}" if duration else "?"
                title = track.get("title") or "Без названия"
                artist = track.get("artist") or "Неизвестный исполнитель"
                label = f"{title} — {artist}"
                if len(label) > 28:
                    label = label[:25] + "..."
                confidence_marker = _music_match_marker(track)
                version_labels = {
                    "karaoke": "караоке",
                    "instrumental": "минус",
                    "cover": "кавер",
                    "parody": "пародия",
                    "remix": "ремикс",
                    "nightcore": "nightcore",
                    "slowed_reverb": "slowed",
                    "slowed": "slowed",
                    "speed_up": "sped up",
                    "live": "live",
                    "acoustic": "акустика",
                    "mashup": "mashup",
                }
                version_label = version_labels.get(track.get("version_type"))
                source = str(track.get("source", "") or "").strip()
                parts = [duration_text]
                if source:
                    parts.append(source[:8])
                if version_label:
                    parts.append(version_label)
                button_text = f"{confidence_marker}  {label} · {' · '.join(parts)}"
                if len(button_text) > 64:
                    button_text = button_text[:61] + "..."
                keyboard.add(
                    types.InlineKeyboardButton(
                        button_text,
                        callback_data=f"ytdl_{session.session_id}_{index}",
                    )
                )

            owner_id = session.owner_id
            if (
                (include_new_search or bool(session.unavailable_sources))
                and isinstance(owner_id, int)
                and not isinstance(owner_id, bool)
                and owner_id > 0
            ):
                keyboard.add(
                    types.InlineKeyboardButton(
                        "Новый поиск",
                        callback_data=f"music_restart_{session.session_id}_{owner_id}",
                    )
                )

            if not is_current(chat_id, session):
                return
            default_notice = (
                "YouTube недоступен в этой сессии, а других источников не найдено. "
                "Нажми «Новый поиск»."
                if not results and session.unavailable_sources
                else (
                    "Выбери подходящую песню\n"
                    "✓ — сильное совпадение · ≈ — вероятное · ? — альтернативный вариант."
                )
            )
            sent_message = bot.send_message(
                chat_id,
                notice or default_notice,
                reply_markup=keyboard,
            )
            message_id = getattr(sent_message, "message_id", None)
            session.results_message_id = message_id
            if isinstance(message_id, int):
                session.ui_message_ids.add(message_id)

            if not session.search_metric_recorded:
                record_product_metric(
                    "music_search",
                    is_error=False,
                    actor_id=session.owner_id,
                )
                session.search_metric_recorded = True
            elapsed_ms = (time.perf_counter() - session.started_at) * 1000
            logger.info(
                "[MUSIC][SESSION][RESULTS_SHOWN] trace_id=%s count=%s chat=%s user=%s search=%s elapsed_ms=%.1f message_id=%s",
                session.trace_id,
                len(results),
                chat_id,
                session.owner_id,
                session.session_id,
                elapsed_ms,
                message_id if message_id is not None else "unknown",
            )
            user_logger.info(
                "OUT | chat=%s | action=music_search | msg=%s | results=%s | latency_ms=%s | text=%s",
                chat_id,
                message_id if message_id is not None else "unknown",
                len(results),
                round(elapsed_ms),
                json.dumps(notice or "Выбери аудиозапись:", ensure_ascii=False),
            )

    def search_audio(
        chat_id: int,
        session: MusicSearchSession,
        query: str,
        song_candidates: list[dict] | None = None,
        expected: dict | None = None,
    ) -> None:
        """Search YouTube and SoundCloud without losing the active session."""
        session.phase = "audio_search"
        expected_context = expected
        set_session_id(session.session_id)
        logger.info(
            "Начат поиск аудио. Чат: %s, поиск: %s.",
            chat_id,
            session.session_id,
        )

        def worker() -> None:
            def call_provider_search(method, *args, **kwargs):
                try:
                    parameters = inspect.signature(method).parameters
                except (TypeError, ValueError):
                    parameters = {}
                accepts_kwargs = any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters.values()
                )
                call_kwargs = {}
                if "cancel_event" in parameters or accepts_kwargs:
                    call_kwargs["cancel_event"] = session.cancel_event
                for key, value in kwargs.items():
                    if key in parameters or accepts_kwargs:
                        call_kwargs[key] = value
                return method(*args, **call_kwargs)

            try:
                if not is_current(chat_id, session):
                    return

                provider_search_started = time.perf_counter()
                search_kind = "candidates" if song_candidates else "query"

                used_parallel_fallback = False
                if song_candidates:
                    # Prefer the legacy list API so existing integrations and
                    # monkeypatched callers keep observing the established contract.
                    # Use the typed wrapper only when the legacy method is unavailable.
                    fallback_search_method = getattr(
                        music_service, "search_candidates_with_fallback", None
                    )
                    if not callable(fallback_search_method):
                        fallback_search_method = getattr(
                            music_service, "search_candidates_with_fallback_result", None
                        )
                    if (
                        (len(song_candidates) == 1 or _is_noisy_lyric_candidate(song_candidates[0]))
                        and callable(fallback_search_method)
                    ):
                        try:
                            fallback_parameters = inspect.signature(
                                fallback_search_method
                            ).parameters
                        except (TypeError, ValueError):
                            fallback_parameters = {}
                        fallback_kwargs = {"max_results": 5}
                        if "cancel_event" in fallback_parameters:
                            fallback_kwargs["cancel_event"] = session.cancel_event
                        fallback_value = fallback_search_method(
                            song_candidates[:5], query, **fallback_kwargs
                        )
                        if hasattr(fallback_value, "primary") and hasattr(fallback_value, "alternatives"):
                            results = list(fallback_value.primary + fallback_value.alternatives) or None
                        else:
                            results = fallback_value
                        used_parallel_fallback = True
                    else:
                        search_method = getattr(
                            music_service, "search_candidates_result", None
                        )
                        if not callable(search_method):
                            search_method = getattr(
                                music_service, "search_candidates", None
                            )
                    if used_parallel_fallback:
                        pass
                    elif search_method is None:
                        results = []
                        for song in song_candidates[:5]:
                            query_for_song = (
                                f"{clean_provider_query_part(song['artist'])} "
                                f"{clean_provider_query_part(song['title'])}"
                            ).strip()
                            found = call_provider_search(
                                music_service.search,
                                query_for_song,
                            ) or []
                            results.extend(found)
                            if len(results) >= 5:
                                break
                        results = results[:5] or None
                    else:
                        try:
                            parameters = inspect.signature(search_method).parameters
                        except (TypeError, ValueError):
                            parameters = {}
                        if "cancel_event" in parameters:
                            search_value = search_method(
                                song_candidates[:5],
                                max_results=5,
                                cancel_event=session.cancel_event,
                            )
                        else:
                            search_value = search_method(
                                song_candidates[:5],
                                max_results=5,
                            )
                        if hasattr(search_value, "primary") and hasattr(search_value, "alternatives"):
                            results = list(search_value.primary + search_value.alternatives) or None
                        else:
                            results = search_value

                    # Raw lyric fragments are not audio-search queries: a
                    # provider may return an unrelated popular track for them.
                    # Retry only when the original input itself identifies one
                    # of the verified artist/title candidates.
                    fallback_candidate = next(
                        (
                            song for song in song_candidates[:5]
                            if _query_matches_candidate_identity(query, song)
                        ),
                        None,
                    )
                    if (
                        not used_parallel_fallback
                        and not results
                        and fallback_candidate is not None
                        and not session.cancel_event.is_set()
                        and is_current(chat_id, session)
                    ):
                        # Raw lyric fragments are not audio identities. Only
                        # retry directly when the input independently identifies
                        # one of the resolved Genius/LRCLIB track candidates.
                        logger.info(
                            "[MUSIC][CANDIDATES][DIRECT_FALLBACK] chat=%s search=%s query_len=%s",
                            chat_id,
                            session.session_id,
                            len(query),
                        )
                        direct_method = getattr(music_service, "search", None)
                        if not callable(direct_method):
                            direct_method = getattr(music_service, "search_tracks", None)
                        if callable(direct_method):
                            results = call_provider_search(
                                direct_method,
                                query,
                                expected=fallback_candidate,
                            )
                else:
                    search_method = getattr(music_service, "search", None)
                    if search_method is None:
                        search_method = getattr(music_service, "search_tracks")
                    expected_candidate = expected_context or (
                        session.candidates[0]
                        if session.candidates and isinstance(session.candidates[0], dict)
                        else None
                    )
                    results = call_provider_search(
                        search_method,
                        query,
                        **({"expected": expected_candidate} if expected_candidate else {}),
                    )

                logger.info(
                    "[PERF] music.audio_search.completed | kind=%s duration_ms=%.1f results=%s",
                    search_kind,
                    (time.perf_counter() - provider_search_started) * 1000,
                    len(results or []),
                )

                if not is_current(chat_id, session):
                    return

                if not results:
                    if not session.search_metric_recorded:
                        record_product_metric(
                            "music_search",
                            is_error=True,
                            actor_id=session.owner_id,
                        )
                        session.search_metric_recorded = True
                    logger.info(
                        "[MUSIC][SESSION][NO_RESULTS] stage=audio chat=%s search=%s query_len=%s",
                        chat_id,
                        session.session_id,
                        len(query),
                    )
                    no_results_text = (
                        "Не удалось найти трек. Попробуй изменить запрос или прислать другую строчку из песни."
                    )
                    sent_message = send_session_message(
                        chat_id, session, no_results_text,
                    )
                    if sent_message is None:
                        return
                    elapsed_ms = (time.perf_counter() - session.started_at) * 1000
                    user_logger.info(
                        "OUT | chat=%s | action=music_search | status=no_results | "
                        "search=%s | msg=%s | latency_ms=%s | text=%s",
                        chat_id,
                        session.session_id,
                        getattr(sent_message, "message_id", "unknown"),
                        round(elapsed_ms),
                        json.dumps(no_results_text, ensure_ascii=False),
                    )
                    clear_search_status(chat_id, session)
                    logger.info(
                        "[MUSIC][SESSION][NO_RESULTS_SHOWN] chat=%s search=%s elapsed_ms=%.1f message_id=%s",
                        chat_id,
                        session.session_id,
                        elapsed_ms,
                        getattr(sent_message, "message_id", "unknown"),
                    )
                    session.phase = "awaiting_clue"
                    session.awaiting_clue_expires_at = (
                        time.monotonic() + AWAITING_CLUE_TTL_SECONDS
                    )
                    return

                # Never download automatically: show up to five options and
                # wait for the user's explicit selection.
                send_audio_results(chat_id, session, results[:5])

            except Exception:
                if (
                    is_current(chat_id, session)
                    and not session.cancel_event.is_set()
                    and not session.search_metric_recorded
                ):
                    record_product_metric(
                        "music_search",
                        is_error=True,
                        actor_id=session.owner_id,
                    )
                    session.search_metric_recorded = True
                if is_current(chat_id, session):
                    logger.exception(
                        "[MUSIC][AUDIO][ERROR] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                    )
                    sent_message = send_session_message(
                        chat_id,
                        session,
                        "Не получилось найти музыку. Попробуй ещё раз немного позже.",
                    )
                    if sent_message is None:
                        return
                    clear_search_status(chat_id, session)
                    logger.info(
                        "[MUSIC][SESSION][ERROR_SHOWN] chat=%s search=%s elapsed_ms=%.1f message_id=%s",
                        chat_id,
                        session.session_id,
                        (time.perf_counter() - session.started_at) * 1000,
                        getattr(sent_message, "message_id", "unknown"),
                    )

        start_music_worker(worker, name=f"music-audio-search-{chat_id}-{session.session_id}", chat_id=chat_id, session=session)

    def deliver_lyrics_record(
        chat_id: int,
        actor_id: int,
        scope_key: tuple[int, int],
        session: MusicSearchSession,
        record: dict,
        mode: str,
        *,
        message_id: int | None = None,
    ) -> bool:
        """Paginate, cache and display a previously resolved lyric record."""
        lyrics_text = lyrics_service._plain_lyrics(record)
        pages = split_lyrics_pages(lyrics_text)
        if not pages:
            log_lyrics_event(
                chat_id, actor_id,
                "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                "not_found", session=session,
                track_id=str(record.get("id") or "-"),
                reason="record_has_no_usable_lyrics",
            )
            bot.send_message(
                chat_id,
                "Не удалось найти текст песни. Попробуй другую песню или пришли фрагмент текста.",
            )
            return False

        track_id = str(record.get("id") or "")
        if not track_id:
            log_lyrics_event(
                chat_id, actor_id,
                "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                "failed", session=session, reason="lyrics_record_missing_id",
            )
            bot.send_message(
                chat_id,
                "Не получилось получить текст песни. Попробуй ещё раз немного позже.",
            )
            return False

        session.candidates = [{
            "id": track_id,
            "artist": str(record.get("artistName") or "").strip(),
            "title": str(record.get("trackName") or "").strip(),
        }]
        first_page = 0
        if mode == "lyrics":
            music_pending.pop(scope_key, None)
        else:
            terms = record.get("_query_terms") or {}
            fragment = terms.get("lyric_fragment")
            if fragment:
                normalized_fragment = " ".join(fragment.casefold().split())
                for index, page in enumerate(pages):
                    if normalized_fragment in " ".join(page.casefold().split()):
                        first_page = min(index + 1, len(pages) - 1)
                        break

        _store_lyrics_state(
            scope_key,
            track_id,
            pages,
            (
                f"{record.get('artistName') or 'Неизвестный исполнитель'} — "
                f"{record.get('trackName') or 'Без названия'}"
            ),
            mode or "lyrics",
            last_page=first_page,
        )
        show_lyrics_page(
            chat_id, scope_key, track_id, first_page, message_id=message_id
        )
        song_artist = str(record.get("artistName") or "").strip()
        song_title = str(record.get("trackName") or "").strip()
        if song_artist and song_title:
            try:
                ai_service.remember_song(
                    chat_id,
                    {
                        "artist": song_artist,
                        "title": song_title,
                        "url": str(record.get("url") or ""),
                    },
                    actor_id=actor_id,
                )
            except Exception:
                logger.warning(
                    "[MUSIC][LYRICS][CONTEXT_SAVE_FAILED] chat=%s actor=%s",
                    chat_id,
                    actor_id,
                    exc_info=True,
                )
        # Mark the result complete before metrics perform synchronous SQLite I/O.
        # The user may send a correction immediately after the lyrics message appears.
        session.phase = "completed"
        session.awaiting_clue_expires_at = None
        log_lyrics_event(
            chat_id, actor_id,
            "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
            "success", session=session, track_id=track_id,
            page=first_page + 1, total_pages=len(pages),
        )
        return True

    def run_lyrics_search(
        chat_id: int,
        session: MusicSearchSession,
        query: str,
    ) -> None:
        """Resolve a song with Genius/LRCLIB, then discover selectable audio."""
        set_session_id(session.session_id)

        def worker() -> None:
            # Не склеиваем независимые подсказки в одну бессмысленную строку.
            # Для аудиокаталога сначала используем последнюю, наиболее свежую подсказку.
            fallback_query = (session.clues[-1] if session.clues else query).strip()
            try:
                if not is_current(chat_id, session):
                    return

                requested_variant = detect_music_variant(query)
                if requested_variant:
                    logger.info(
                        "[MUSIC][LYRICS][VARIANT] requested=%s; skipping Genius and searching audio providers directly chat=%s search=%s",
                        requested_variant,
                        chat_id,
                        session.session_id,
                    )
                    search_audio(chat_id, session, query)
                    return

                context = format_music_clues_context(session.clues[:-1])
                lyrics_search_started = time.perf_counter()
                # Resolve lyrics before starting audio discovery. A raw-query
                # search here races candidate verification and can bypass the
                # candidate-aware fallback contract (especially for adapters
                # that expose permissive *args/**kwargs callables).
                song_data = lyrics_service.search(
                    query,
                    context=context,
                    cancel_event=session.cancel_event,
                )

                logger.info(
                    "[PERF] music.lyrics_search.completed | duration_ms=%.1f candidates=%s",
                    (time.perf_counter() - lyrics_search_started) * 1000,
                    len(song_data.get("candidates", [])) if song_data else 0,
                )

                if not is_current(chat_id, session):
                    return

                candidates = (
                    song_data.get("candidates", [])
                    if song_data
                    else []
                )
                candidates = [
                    item for item in candidates
                    if item.get("artist")
                    and item.get("title")
                    and (
                        _normalise_track_identity(item.get("artist"), item.get("title"))
                        not in session.rejected_tracks
                    )
                ][:7]

                # If Genius cannot verify a candidate, ask LRCLIB for a
                # LRCLIB match; the lyric payload is persisted in the shared TTL cache.
                if not candidates:
                    find_record = getattr(lyrics_service, "find_lyrics_record", None)
                    if callable(find_record):
                        try:
                            lrclib_record = find_record(
                                query,
                                cancel_event=session.cancel_event,
                                require_lyrics=False,
                                genius_result=song_data or {},
                            )
                        except Exception:
                            logger.warning(
                                "LRCLIB metadata fallback failed; continuing with audio search.",
                                exc_info=True,
                            )
                            lrclib_record = None

                        if isinstance(lrclib_record, dict):
                            artist = str(lrclib_record.get("artistName") or "").strip()
                            title = str(lrclib_record.get("trackName") or "").strip()
                            if (
                                artist
                                and title
                                and str(lrclib_record.get("id") or "")
                                not in session.rejected_track_ids
                                and _normalise_track_identity(artist, title)
                                not in session.rejected_tracks
                            ):
                                source_url = str(
                                    lrclib_record.get("source_url") or ""
                                ).strip()
                                candidates = [{
                                    "id": str(lrclib_record.get("id") or ""),
                                    "artist": artist,
                                    "title": title,
                                    "url": source_url,
                                    "source": "lrclib",
                                }]

                noisy_lyrics_verification = bool(
                    candidates and _is_noisy_lyric_candidate(candidates[0])
                )
                if len(candidates) > 1 and not noisy_lyrics_verification:
                    session.candidates = candidates[:5]
                    session.phase = "song_candidates"
                    keyboard = types.InlineKeyboardMarkup(row_width=1)
                    for index, candidate in enumerate(session.candidates):
                        label = f"{candidate['artist']} — {candidate['title']}"
                        if len(label) > 60:
                            label = label[:57].rstrip() + "…"
                        keyboard.add(types.InlineKeyboardButton(
                            label,
                            callback_data=f"song_{session.session_id}_{index}",
                        ))
                    sent_message = send_session_message(
                        chat_id,
                        session,
                        "Нашёл несколько возможных совпадений. Выбери нужную песню:",
                        reply_markup=keyboard,
                        track_results=True,
                    )
                    if sent_message is None:
                        return
                    logger.info(
                        "[MUSIC][LYRICS][SELECTION_REQUIRED] candidates=%s chat=%s search=%s",
                        len(session.candidates), chat_id, session.session_id,
                    )
                    return

                if candidates:
                    session.candidates = candidates[:5]
                    session.phase = "audio_search"
                    logger.info(
                        "[MUSIC][LYRICS][VERIFIED] candidates=%s chat=%s search=%s; starting audio discovery",
                        len(session.candidates),
                        chat_id,
                        session.session_id,
                    )
                    sent_message = send_session_message(
                        chat_id,
                        session,
                        "Нашли возможное совпадение. Подбираем аудиоверсии — выберешь подходящую.",
                    )
                    if sent_message is not None:
                        search_audio(
                            chat_id,
                            session,
                            query,
                            song_candidates=session.candidates,
                        )
                    return

                if not is_current(chat_id, session):
                    return

                # Отсутствие подтверждённого совпадения в Genius не означает,
                # что песню нельзя найти по самой фразе. Раньше здесь поиск
                # завершался сразу, поэтому YouTube/SoundCloud вообще
                # не запускались для обычного результата "ничего не найдено".
                logger.info(
                    "[MUSIC][LYRICS][FALLBACK] no verified Genius candidates; "
                    "searching audio providers directly chat=%s search=%s query_len=%s",
                    chat_id,
                    session.session_id,
                    len(fallback_query),
                )
                sent_message = send_session_message(
                    chat_id,
                    session,
                    "Продолжаем поиск по твоей строчке. Проверяем другие варианты…",
                )
                if sent_message is not None:
                    search_audio(chat_id, session, fallback_query)
                return

            except Exception:
                if is_current(chat_id, session):
                    logger.exception(
                        "[MUSIC][LYRICS][ERROR] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                    )
                    # Genius недоступен или не ответил — не обрываем поиск:
                    # пробуем все накопленные подсказки на YouTube/SoundCloud.
                    search_audio(chat_id, session, fallback_query)

        start_music_worker(worker, name=f"music-lyrics-search-{chat_id}-{session.session_id}", chat_id=chat_id, session=session)

    def execute_music_search(
        chat_id: int,
        raw_query: str,
        *,
        direct_track: dict[str, str] | None = None,
        actor_id: int | None = None,
        guard_checked: bool = False,
        on_admitted: Callable[[], None] | None = None,
    ) -> None:
        """Begin a lyric-led search or a direct search for a known track.

        When guard_checked is true, the caller transfers the request's
        existing rate-limit decision. Its active slot is released while the
        task waits and reserved again only when the queue starts a worker.
        """
        # None previously meant "cancel every user's session" inside
        # cancel_music_search. Use a dedicated anonymous scope instead.
        if (
            not isinstance(actor_id, int)
            or isinstance(actor_id, bool)
            or actor_id <= 0
        ):
            actor_id = 0

        def notify_admitted() -> None:
            """Log the incoming message only after the music request is accepted."""
            if callable(on_admitted):
                try:
                    on_admitted()
                except Exception:
                    logger.exception("Не удалось записать принятое входящее сообщение.")

        guard_id = None
        if guard_checked and request_guard is not None:
            guard_id = actor_id if actor_id > 0 else abs(chat_id)

        def release_transferred_guard() -> None:
            nonlocal guard_id
            if guard_id is not None and request_guard is not None:
                request_guard.release(guard_id)
                guard_id = None

        with music_workers_lock:
            if music_workers_shutdown:
                release_transferred_guard()
                bot.send_message(chat_id, "Музыкальный поиск сейчас завершает работу. Попробуй позже.")
                return
        query = clean_music_clue(raw_query)
        if not query:
            release_transferred_guard()
            logger.info("Поиск музыки не запущен: пустой запрос. Чат: %s.", chat_id)
            bot.send_message(chat_id, "Напиши название или несколько слов из песни.")
            return

        if len(query) > 500:
            release_transferred_guard()
            logger.info(
                "[MUSIC][SESSION][REJECTED] chat=%s reason=query_too_long query_len=%s",
                chat_id,
                len(query),
            )
            bot.send_message(
                chat_id,
                "Запрос слишком длинный. Максимальная длина — 500 символов.",
            )
            return

        if is_music_feedback_only(query):
            release_transferred_guard()
            logger.info(
                "Запрос на поиск не запущен: сообщение распознано как отказ от варианта. Чат: %s.",
                chat_id,
            )
            bot.send_message(
                chat_id,
                "Понял, это отказ от предыдущего варианта. Пришли ещё одну строчку или имя исполнителя.",
            )
            return

        if guard_checked:
            # Media-triggered searches already own a media workload lease,
            # but still consume the shared music budget and search sublimit.
            _, allowed = acquire_music_request(
                chat_id,
                actor_id,
                len(raw_query or ""),
                transferred_reservation=True,
            )
            if not allowed:
                release_transferred_guard()
                return
        else:
            guard_id, allowed = acquire_music_request(chat_id, actor_id, len(raw_query or ""))
            if not allowed:
                return

        notify_admitted()

        try:
            delete_music_screen(chat_id, actor_id=actor_id)
            if actor_id > 0:
                cancel_music_search(chat_id, actor_id=actor_id)
            session = create_session(chat_id, [query], actor_id=actor_id)
        except Exception:
            # A transferred lease must not leak if session initialization
            # fails before a worker can take ownership of it.
            release_transferred_guard()
            raise

        if guard_checked and guard_id is not None and request_guard is not None:
            # The upstream AI handler already counted this request. Release its
            # active slot while the music task waits; the queue reserves it
            # again only when a worker actually starts.
            request_guard.release(guard_id)

        session.guard_user_id = guard_id
        session.guard_reserved = False
        # Ownership has moved from this function to the new session.
        guard_id = None
        set_session_id(session.session_id)
        logger.info(
            "Создана сессия поиска музыки. Чат: %s, поиск: %s.",
            chat_id,
            session.session_id,
        )

        if direct_track:
            artist = str(direct_track.get("artist") or "").strip()
            title = str(direct_track.get("title") or "").strip()
            provider_artist = clean_provider_query_part(artist)
            provider_title = clean_provider_query_part(title)
            if not artist or not title or not provider_artist or not provider_title:
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][INVALID_TRACK] chat=%s search=%s",
                    chat_id,
                    session.session_id,
                )
                release_session_guard(session)
                send_session_message(
                    chat_id,
                    session,
                    "Не удалось определить исполнителя или название выбранной песни.",
                )
                return

            exact_track = {"artist": artist, "title": title}
            direct_query = f"{provider_artist} {provider_title}"
            logger.info(
                "[MUSIC][ARTIST_POPULAR][DIRECT_AUDIO_SEARCH] artist_len=%s title_len=%s chat=%s search=%s",
                len(artist),
                len(title),
                chat_id,
                session.session_id,
            )
            track_label = html.escape(f"{artist} — {title}")
            try:
                status_message = send_session_message(
                    chat_id,
                    session,
                    f"<b>Ищу аудио:</b> <code>{track_label}</code>\n\n"
                    "<i>Обычно это занимает 10–15 секунд. Иногда поиск может занять чуть дольше. "
                    "Скину варианты, как только найду.</i>",
                    parse_mode="HTML",
                    track_status=True,
                )
                if status_message is None:
                    return
            except Exception:
                release_unowned_session_guard(session)
                raise
            search_audio(
                chat_id,
                session,
                direct_query,
                song_candidates=[exact_track],
            )
            return

        split_artist_title = getattr(
            music_service, "_split_artist_title", None
        )
        explicit_track = (
            split_artist_title(query)
            if callable(split_artist_title)
            else None
        )
        if isinstance(explicit_track, dict):
            artist = str(explicit_track.get("artist") or "").strip()
            title = str(explicit_track.get("title") or "").strip()
            provider_query = f"{artist} {title}".strip()
            if artist and title:
                track_label = html.escape(f"{artist} — {title}")
                try:
                    status_message = send_session_message(
                        chat_id,
                        session,
                        f"<b>Ищу аудио:</b> <code>{track_label}</code>\n\n"
                        "<i>Обычно это занимает 10–15 секунд. Иногда поиск может занять чуть дольше. "
                        "Скину варианты, как только найду.</i>",
                        parse_mode="HTML",
                        track_status=True,
                    )
                    if status_message is None:
                        return
                except Exception:
                    release_session_guard(session)
                    raise
                search_audio(
                    chat_id,
                    session,
                    provider_query,
                    expected={"artist": artist, "title": title},
                )
                return

        artist_query = extract_artist_search_query(query)
        if artist_query:
            logger.info(
                "[MUSIC][ARTIST][DIRECT_SEARCH] artist_len=%s chat=%s search=%s",
                len(artist_query),
                chat_id,
                session.session_id,
            )
            try:
                sent_message = send_session_message(
                    chat_id,
                    session,
                    f"Ищу исполнителя\n {artist_query}\n"
                    "Покажу найденные аудиоверсии ниже.",
                )
                if sent_message is None:
                    return
            except Exception:
                release_session_guard(session)
                raise
            search_audio(
                chat_id,
                session,
                artist_query,
                expected={"artist": artist_query},
            )
            return

        try:
            sent_message = send_session_message(
                chat_id,
                session,
                f"Ищу по фрагменту\n «{query}»\n"
                "Проверю текст и подберу аудиоверсии.",
            )
            if sent_message is None:
                return
        except Exception:
            release_session_guard(session)
            raise
        run_lyrics_search(chat_id, session, query)

    def find_genius_lyric_candidates(
        query: str,
        session: MusicSearchSession,
    ) -> list[tuple[str, str, str, dict]]:
        """Convert verified Genius lyric hits into selectable lyric records."""
        search_method = getattr(lyrics_service, "search", None)
        if not callable(search_method):
            return []
        result = search_method(
            query,
            context=format_music_clues_context(session.clues[:-1]),
            cancel_event=session.cancel_event,
            force_lyric_search=True,
        )
        if not isinstance(result, dict):
            return []
        candidates = []
        for item in result.get("candidates", [])[:5]:
            score = float(item.get("_match_score") or 0.0)
            lyrics = item.get("_verified_lyrics")
            artist = str(item.get("artist") or "").strip()
            title = str(item.get("title") or "").strip()
            if score < 0.60 or not lyrics or not artist or not title:
                continue
            source_url = str(item.get("url") or "")
            record_id = _genius_lyrics_record_id(artist, title, source_url)
            record = {
                "id": record_id,
                "trackName": title,
                "artistName": artist,
                "plainLyrics": lyrics,
                "provider": "GENIUS",
                "source_url": source_url,
                "_match_score": score,
                "_query_terms": {"lyric_fragment": query},
            }
            lyrics_cache = getattr(lyrics_service, "cache", None)
            if lyrics_cache is not None:
                try:
                    lyrics_cache.set_lyrics_record(record_id, record)
                except Exception:
                    logger.warning(
                        "[MUSIC][LYRICS][GENIUS_CACHE_WRITE_FAILED] "
                        "track_id=%s session=%s",
                        record_id,
                        session.session_id,
                        exc_info=True,
                    )
            candidates.append((artist, title, "GENIUS", record))
        return candidates

    def run_explicit_lyrics_search(
        chat_id: int,
        session: MusicSearchSession,
        query: str,
    ) -> None:
        """Resolve a lyrics-mode refinement without entering audio discovery."""
        actor_id = session.owner_id
        scope_key = session_key(chat_id, actor_id)
        mode = session.lyrics_mode
        set_session_id(session.session_id)

        def worker() -> None:
            try:
                if not is_current(chat_id, session):
                    return
                record = lyrics_service.find_lyrics_record(
                    query,
                    cancel_event=session.cancel_event,
                    require_lyrics=True,
                )
                if not is_current(chat_id, session):
                    return
                if isinstance(record, dict):
                    identity = _normalise_track_identity(
                        record.get("artistName"), record.get("trackName")
                    )
                    if (
                        str(record.get("id") or "") not in session.rejected_track_ids
                        and identity not in session.rejected_tracks
                    ):
                        deliver_lyrics_record(
                            chat_id, actor_id, scope_key, session, record, mode
                        )
                        return

                find_candidates = getattr(
                    lyrics_service, "find_lyrics_candidates", None
                )
                candidates = []
                if callable(find_candidates):
                    try:
                        candidates = find_candidates(
                            query,
                            limit=5,
                            cancel_event=session.cancel_event,
                        )
                    except Exception:
                        logger.warning(
                            "[MUSIC][LYRICS][CANDIDATES_FAILED] trace_id=%s chat=%s session=%s",
                            session.trace_id, chat_id, session.session_id,
                            exc_info=True,
                        )
                if not candidates:
                    try:
                        candidates = find_genius_lyric_candidates(query, session)
                    except Exception:
                        logger.warning(
                            "[MUSIC][LYRICS][GENIUS_CANDIDATES_FAILED] trace_id=%s chat=%s session=%s",
                            session.trace_id, chat_id, session.session_id,
                            exc_info=True,
                        )
                if not is_current(chat_id, session):
                    return
                candidates = [
                    candidate for candidate in candidates
                    if (
                        str(candidate[3].get("id") or "") not in session.rejected_track_ids
                        and _normalise_track_identity(candidate[0], candidate[1])
                        not in session.rejected_tracks
                    )
                ]
                if (
                    len(candidates) == 1
                    and float(candidates[0][3].get("_match_score", 1.0)) >= 0.80
                ):
                    deliver_lyrics_record(
                        chat_id, actor_id, scope_key, session,
                        candidates[0][3], mode,
                    )
                    return
                if candidates:
                    session.candidates = [
                        {
                            "artist": artist,
                            "title": title,
                            "source": source,
                            "record": candidate_record,
                        }
                        for artist, title, source, candidate_record in candidates[:5]
                    ]
                    session.phase = "lyrics_candidates"
                    keyboard = types.InlineKeyboardMarkup(row_width=1)
                    for index, candidate in enumerate(session.candidates):
                        label = f"{candidate['artist']} — {candidate['title']}"
                        if len(label) > 60:
                            label = label[:57].rstrip() + "…"
                        keyboard.add(types.InlineKeyboardButton(
                            label,
                            callback_data=(
                                f"music_lyrics_candidate_{session.session_id}_"
                                f"{index}_{actor_id}"
                            ),
                        ))
                    bot.send_message(
                        chat_id,
                        "Нашёл несколько песен с таким названием. Выбери нужного исполнителя:",
                        reply_markup=keyboard,
                    )
                    log_lyrics_event(
                        chat_id, actor_id,
                        "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                        "ambiguous", session=session,
                        reason="user_selection_required",
                    )
                    return

                log_lyrics_event(
                    chat_id, actor_id,
                    "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                    "not_found", session=session,
                    reason="no_confident_lyrics_match",
                )
                bot.send_message(
                    chat_id,
                    "Не удалось найти текст песни. Попробуй ещё раз: напиши название песни и исполнителя или отправь несколько слов из её текста.",
                )
            except Exception as exc:
                log_lyrics_event(
                    chat_id, actor_id,
                    "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                    "failed", session=session,
                    reason="lyrics_refinement_failed",
                    error_type=type(exc).__name__,
                )
                logger.exception(
                    "[MUSIC][LYRICS][REFINEMENT_FAILED] trace_id=%s chat=%s session=%s",
                    session.trace_id, chat_id, session.session_id,
                )
                if is_current(chat_id, session):
                    bot.send_message(
                        chat_id,
                        "Не получилось получить текст песни. Попробуй ещё раз немного позже.",
                    )
            finally:
                clear_search_status(chat_id, session)

        if not start_music_worker(
            worker,
            name=f"lyrics-refinement-{chat_id}-{session.session_id}",
            chat_id=chat_id,
            session=session,
        ):
            log_lyrics_event(
                chat_id, actor_id,
                "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                "failed", session=session,
                reason="music_worker_rejected",
            )
            clear_search_status(chat_id, session)

    def remember_rejected_candidate(session: MusicSearchSession) -> None:
        """Persist the current result identity before requesting a replacement clue."""
        rejected = session.candidates[0] if session.candidates else None
        if not isinstance(rejected, dict):
            return
        rejected_id = rejected.get("id")
        if rejected_id is not None:
            session.rejected_track_ids.add(str(rejected_id))
        artist = str(
            rejected.get("artist") or rejected.get("artistName") or ""
        ).strip()
        title = str(
            rejected.get("title") or rejected.get("trackName") or ""
        ).strip()
        if artist and title:
            session.rejected_tracks.add(
                _normalise_track_identity(artist, title)
            )

    def activate_awaiting_clue(
        chat_id: int,
        session: MusicSearchSession,
        *,
        send_prompt: bool = True,
    ) -> None:
        """Open a bounded three-minute window for one explicit music refinement."""
        session.phase = "awaiting_clue"
        session.awaiting_clue_expires_at = (
            time.monotonic() + AWAITING_CLUE_TTL_SECONDS
        )
        if send_prompt:
            bot.send_message(
                chat_id,
                "Понял, это не та песня. Пришли ещё одну строчку или имя исполнителя — "
                "добавлю к предыдущей подсказке. Окно уточнения действует 3 минуты.",
            )

    def handle_music_refinement(
        chat_id: int,
        user_text: str,
        actor_id: int | None = None,
        on_admitted: Callable[[], None] | None = None,
    ) -> bool:
        """Handle corrections and extra lyric lines in the sender's own scope."""

        def notify_admitted() -> None:
            if callable(on_admitted):
                try:
                    on_admitted()
                except Exception:
                    logger.exception("Не удалось записать принятое входящее сообщение.")

        if (
            not isinstance(actor_id, int)
            or isinstance(actor_id, bool)
            or actor_id <= 0
        ):
            actor_id = 0

        if actor_id == 0:
            # No stable sender identity means a follow-up cannot be attributed
            # safely to one of several anonymous group operations.
            return False

        session = current_session(chat_id, actor_id=actor_id)
        if session is None:
            return False

        if _should_ignore_long_audio_refinement(session, user_text):
            return False

        # Version requests such as "speed up" refine the active music search.
        # Route them here instead of sending them to the general AI handler,
        # which could classify them as a new search and replace the old session.
        variant = _detect_session_music_variant(session, user_text)
        if variant:
            clues = list(session.clues)
            if clues or session.candidates:
                guard_id, allowed = acquire_music_request(chat_id, actor_id, len(user_text or ""))
                if not allowed:
                    return True
                updated_session = create_session(chat_id, clues, actor_id=actor_id)
                updated_session.candidates = list(session.candidates[:1])
                updated_session.guard_user_id = guard_id
                set_session_id(updated_session.session_id)
                variant_query = _build_music_variant_query(
                    clues,
                    updated_session.candidates,
                    variant,
                )
                logger.info(
                    "[MUSIC][SESSION][VARIANT] variant=%s chat=%s search=%s",
                    variant,
                    chat_id,
                    updated_session.session_id,
                )
                notify_admitted()
                try:
                    bot.send_message(
                        chat_id,
                        f"Понял, ищу эту песню в версии {variant}…",
                    )
                except Exception:
                    release_session_guard(updated_session)
                    raise
                search_audio(chat_id, updated_session, variant_query)
                return True

        feedback_requested = (
            _is_explicit_music_rejection(user_text)
            if session.phase in {"completed", "awaiting_clue"}
            else is_music_feedback_only(user_text)
        )
        if session.phase == "completed":
            if not feedback_requested:
                return False
            remember_rejected_candidate(session)
            notify_admitted()
            activate_awaiting_clue(chat_id, session)
            return True

        if session.phase == "awaiting_clue":
            if feedback_requested:
                remember_rejected_candidate(session)
                notify_admitted()
                activate_awaiting_clue(chat_id, session)
                return True
            if (
                user_text.startswith("/")
                or user_text in SYSTEM_REPLY_BUTTONS
                or _looks_like_non_music_request(user_text)
            ):
                session.phase = "completed"
                session.awaiting_clue_expires_at = None
                logger.info(
                    "[MUSIC][SESSION][CLUE_WINDOW_CLEARED] trace_id=%s chat=%s user=%s search=%s reason=non_music_input",
                    session.trace_id, chat_id, actor_id, session.session_id,
                )
                return False

        if user_text.strip().casefold() in {"назад", "отмена"}:
            cancel_music_search(chat_id, actor_id=actor_id)
            notify_admitted()
            bot.send_message(chat_id, "Музыкальный поиск отменён.")
            return True

        artist_query = extract_artist_search_query(user_text)
        if artist_query and session.mode != "lyrics":
            guard_id, allowed = acquire_music_request(chat_id, actor_id, len(user_text or ""))
            if not allowed:
                return True
            artist_session = create_session(chat_id, [artist_query], actor_id=actor_id)
            artist_session.guard_user_id = guard_id
            set_session_id(artist_session.session_id)
            logger.info(
                "[MUSIC][ARTIST][DIRECT_SEARCH] artist_len=%s chat=%s search=%s",
                len(artist_query),
                chat_id,
                artist_session.session_id,
            )
            notify_admitted()
            try:
                bot.send_message(
                    chat_id,
                    f"Ищу песни исполнителя: {artist_query}",
                )
            except Exception:
                release_session_guard(artist_session)
                raise
            search_audio(chat_id, artist_session, artist_query)
            return True

        words = user_text.split()
        # Во время активного сетевого поиска не перехватываем обычную
        # переписку. Принимать свободные подсказки можно только тогда,
        # когда бот явно ждёт уточнение или уже показал результаты.
        accepts_free_clue = session.phase in {
            "song_candidates",
            "audio_candidates",
            "awaiting_clue",
        }
        is_explicit_artist_hint = is_artist_hint(user_text)
        is_search_in_progress = session.phase in {
            "lyrics_search",
            "audio_search",
        }

        if is_music_status_question(user_text):
            if session.phase == "awaiting_clue":
                response = (
                    "Я сохранил предыдущую подсказку, но пока жду от тебя "
                    "ещё одну строчку из песни или имя исполнителя."
                )
            elif session.phase in {"song_candidates", "audio_candidates"}:
                response = (
                    "Варианты уже отправлены выше. Выбери песню кнопкой "
                    "или пришли ещё одну строчку/имя исполнителя для уточнения."
                )
            else:
                response = "Поиск ещё выполняется. Подожди немного — я пришлю результаты сюда."
            notify_admitted()
            bot.send_message(chat_id, response)
            return True
        normalized = re.sub(r"[^\w]", "", user_text.lower())
        is_short_ambiguous = (
            len(words) <= 2
            or normalized in {
                "да", "нет", "неа", "ага", "ахах", "жиза", "ок", "окей",
                "ладно", "понял", "понятно", "спасибо", "привет",
                "здравствуй", "здравствуйте", "пока", "доброе",
                "адин", "один", "проста", "просто",
            }
        )
        has_lyric_context_marker = any(
            marker in user_text.lower()
            for marker in (
                "строчк", "припев", "текст", "слова", "поет", "поёт",
                "исполнитель", "певец", "группа", "там еще", "там ещё",
            )
        )
        is_long_clue = (
            not is_short_ambiguous
            and len(words) >= 5
            and (
                accepts_free_clue
                or (is_search_in_progress and has_lyric_context_marker)
            )
        )
        is_single_artist_hint = (
            accepts_free_clue
            and len(words) == 1
            and len(normalized) >= 3
            and not is_short_ambiguous
        )
        # After an explicit rejection, users often send a short artist name
        # or a 2-4 word lyric fragment ("Пошлая Молли", "буду твоим песиком").
        # These are valid clues in this phase, not ordinary chat messages.
        is_waiting_short_clue = (
            session.phase == "awaiting_clue"
            and is_short_music_clue(user_text)
        )
        if not (
            is_music_refinement(user_text)
            or is_music_feedback_only(user_text)
            or is_long_clue
            or is_explicit_artist_hint
            or is_single_artist_hint
            or is_waiting_short_clue
        ):
            # Ordinary conversation must not cancel an independent music search.
            # The search keeps running while the message is handled by the AI.
            return False

        if feedback_requested:
            remember_rejected_candidate(session)
            notify_admitted()
            activate_awaiting_clue(chat_id, session)
            return True

        clue = clean_music_clue(user_text)
        clues = list(session.clues)

        if clue and clue not in clues:
            clues.append(clue)

        if not clues:
            notify_admitted()
            bot.send_message(chat_id, "Пришли ещё несколько слов из песни.")
            return True

        guard_id, allowed = acquire_music_request(chat_id, actor_id, len(user_text or ""))
        if not allowed:
            return True
        notify_admitted()
        new_session = create_session(
            chat_id, clues, actor_id=actor_id, mode=session.mode
        )
        new_session.lyrics_mode = session.lyrics_mode
        new_session.rejected_track_ids = set(session.rejected_track_ids)
        new_session.rejected_tracks = set(session.rejected_tracks)
        new_session.guard_user_id = guard_id
        set_session_id(new_session.session_id)
        query = new_session.clues[-1]
        if (
            new_session.mode == "lyrics"
            and len(new_session.clues) > 1
            and len(new_session.clues[-2].split()) <= 4
        ):
            # Preserve a short earlier clue as additional evidence during lyrics refinement.
            query = " ".join(new_session.clues[-2:])
        logger.info(
            "Получено уточнение музыкального поиска. Чат: %s, поиск: %s, подсказок: %s.",
            chat_id,
            new_session.session_id,
            len(new_session.clues),
        )

        try:
            bot.send_message(
                chat_id,
                "Окей, учитываю предыдущие слова и новую подсказку. Ищу ещё раз...",
            )
        except Exception:
            release_unowned_session_guard(new_session)
            raise
        if new_session.mode == "lyrics":
            run_explicit_lyrics_search(chat_id, new_session, query)
        else:
            run_lyrics_search(chat_id, new_session, query)
        return True

    @bot.callback_query_handler(func=lambda call: bool(call.data and call.data.startswith("song_")))
    def handle_song_candidate(call):
        safe_answer_callback_query(bot, call.id)
        chat_id = call.message.chat.id
        actor_id = getattr(call.from_user, "id", None)
        if (
            not isinstance(actor_id, int)
            or isinstance(actor_id, bool)
            or actor_id <= 0
        ):
            return

        try:
            _, session_raw, index_raw = call.data.split("_", 2)
            session_id = int(session_raw)
            index = int(index_raw)
        except (TypeError, ValueError):
            return

        session = current_session(
            chat_id,
            session_id,
            actor_id=actor_id,
        )
        if session is None:
            bot.send_message(chat_id, "Этот поиск уже отменён. Запусти новый.")
            return

        session_key_value = session_storage_key(chat_id, session)
        with sessions_lock:
            valid_owner = (
                not isinstance(session.owner_id, int)
                or isinstance(session.owner_id, bool)
                or session.owner_id <= 0
                or session.owner_id == actor_id
            )
            if (
                sessions.get(session_key_value) is not session
                or session.cancel_event.is_set()
                or not valid_owner
            ):
                invalid_session = True
                already_selected = False
            elif session.phase in {
                "song_candidate_selecting",
                "audio_search",
                "audio_candidates",
                "download_queued",
                "downloading",
            }:
                invalid_session = False
                already_selected = True
            elif (
                session.phase != "song_candidates"
                or not 0 <= index < len(session.candidates)
            ):
                invalid_session = True
                already_selected = False
            else:
                invalid_session = False
                already_selected = False
                song = dict(session.candidates[index])
                # Reserve the choice before leaving the lock. A second
                # Telegram worker must not be able to select it concurrently.
                session.phase = "song_candidate_selecting"

        if already_selected:
            return
        if invalid_session:
            bot.send_message(chat_id, "Этот поиск уже отменён. Запусти новый.")
            return

        record_user_callback(call)

        def restore_candidate_selection() -> None:
            with sessions_lock:
                if (
                    sessions.get(session_key_value) is session
                    and session.phase == "song_candidate_selecting"
                ):
                    session.phase = "song_candidates"

        try:
            guard_id, allowed = acquire_music_request(
                chat_id,
                actor_id,
                len(call.data or ""),
            )
        except Exception:
            restore_candidate_selection()
            raise
        if not allowed:
            restore_candidate_selection()
            return

        with sessions_lock:
            selection_is_current = (
                sessions.get(session_key_value) is session
                and not session.cancel_event.is_set()
                and session.phase == "song_candidate_selecting"
            )
            if selection_is_current:
                session.guard_user_id = guard_id
                session.candidates = [song]

        if not selection_is_current:
            return

        logger.info(
            "Выбран вариант песни из списка совпадений. Чат: %s, поиск: %s, вариант: %s.",
            chat_id,
            session.session_id,
            index + 1,
        )
        query = (
            f"{clean_provider_query_part(song['artist'])} "
            f"{clean_provider_query_part(song['title'])}"
        ).strip()

        try:
            if not query:
                restore_candidate_selection()
                release_unowned_session_guard(session)
                return

            ai_service.remember_song(
                chat_id,
                {
                    "artist": song["artist"],
                    "title": song["title"],
                    "url": song.get("url", ""),
                },
                actor_id=actor_id,
            )

            if not is_current(chat_id, session):
                release_unowned_session_guard(session)
                return

            bot.send_message(
                chat_id,
                f"Ищу аудио: {song['artist']} — {song['title']}",
            )
            search_audio(
                chat_id,
                session,
                query,
                song_candidates=[{
                    "artist": song["artist"],
                    "title": song["title"],
                }],
            )
        except Exception:
            restore_candidate_selection()
            release_unowned_session_guard(session)
            raise

    def start_download(
        chat_id: int,
        session: MusicSearchSession,
        index: int,
        message_id: int | None = None,
        actor_id: int | None = None,
    ) -> None:
        """Download and send a selected or automatically ranked audio result."""
        # Claim this session's single download slot before doing any guard
        # or queue work. Duplicate Telegram callbacks must not enqueue a second
        # upload for the same selected track.
        with sessions_lock:
            if (
                sessions.get(session_storage_key(chat_id, session)) is not session
                or session.cancel_event.is_set()
                or session.phase != "audio_candidates"
                or (message_id is not None and message_id != session.results_message_id)
                or not 0 <= index < len(session.audio_results)
            ):
                return
            session.phase = "download_queued"
            track = session.audio_results[index]

        guard_id, allowed = acquire_music_request(
            chat_id, actor_id, 0, count_search=False
        )
        if not allowed:
            with sessions_lock:
                if (
                    sessions.get(session_storage_key(chat_id, session)) is session
                    and session.phase == "download_queued"
                ):
                    session.phase = "audio_candidates"
            return

        with sessions_lock:
            if (
                sessions.get(session_storage_key(chat_id, session)) is not session
                or session.cancel_event.is_set()
                or session.phase != "download_queued"
            ):
                return
            session.guard_user_id = guard_id
            session.phase = "downloading"

        set_session_id(session.session_id)
        logger.info(
            "[MUSIC][TRACK][SELECTED] trace_id=%s chat=%s user=%s search=%s index=%s title=%r artist=%r source=%s",
            session.trace_id,
            chat_id,
            session.owner_id,
            session.session_id,
            index + 1,
            track.get("title", "Без названия"),
            track.get("artist", "Неизвестный исполнитель"),
            track.get("source", "unknown"),
        )

        def do_download() -> None:
            base_path = config.TEMP_DIR / (
                f"dl_{chat_id}_{session.session_id}_{int(time.time())}"
            )
            file_path = None
            download_prefixes: list[Path] = []
            upload_started = False
            upload_confirmed = False
            upload_size_bytes: int | None = None

            try:
                if not is_current(chat_id, session):
                    return

                with sessions_lock:
                    if (
                        sessions.get(session_storage_key(chat_id, session)) is not session
                        or session.cancel_event.is_set()
                    ):
                        return
                    session.download_attempts += 1
                    attempt_id = session.download_attempts

                logger.info(
                    "[MUSIC][DOWNLOAD][ATTEMPT] trace_id=%s chat=%s user=%s search=%s attempt=%s",
                    session.trace_id,
                    chat_id,
                    session.owner_id,
                    session.session_id,
                    attempt_id,
                )
                os.makedirs(config.TEMP_DIR, exist_ok=True)

                # Never silently replace the user's selected song with an
                # unrelated search result. If this source fails, offer the
                # remaining candidates and let the user choose explicitly.
                attempt_tracks = [track]

                for attempt_index, candidate_track in enumerate(attempt_tracks):
                    if not is_current(chat_id, session):
                        return

                    logger.info(
                        "[MUSIC][DOWNLOAD][START] trace_id=%s chat=%s user=%s search=%s attempt=%s title=%r artist=%r source=%s",
                        session.trace_id,
                        chat_id,
                        session.owner_id,
                        session.session_id,
                        attempt_id,
                        candidate_track.get("title", "Без названия"),
                        candidate_track.get("artist", "Неизвестный исполнитель"),
                        candidate_track.get("source", "unknown"),
                    )
                    attempt_base = base_path.with_name(
                        f"{base_path.name}_{attempt_index}"
                    )
                    download_prefixes.append(attempt_base)

                    try:
                        download_method = music_service.download
                        try:
                            download_parameters = inspect.signature(download_method).parameters
                        except (TypeError, ValueError):
                            download_parameters = {}
                        download_kwargs = {"cancel_event": session.cancel_event}
                        if "attempt_id" in download_parameters:
                            download_kwargs["attempt_id"] = attempt_id
                        download_failure_reasons: list[str] = []
                        if "on_failure" in download_parameters:
                            download_kwargs["on_failure"] = download_failure_reasons.append
                        downloaded = download_method(
                            candidate_track["url"],
                            str(attempt_base),
                            **download_kwargs,
                        )
                    except Exception:
                        if not is_current(chat_id, session):
                            return
                        logger.warning(
                            "[MUSIC][DOWNLOAD][PROVIDER_EXCEPTION] trace_id=%s chat=%s user=%s search=%s attempt=%s title=%r source=%s",
                            session.trace_id,
                            chat_id,
                            session.owner_id,
                            session.session_id,
                            attempt_id,
                            candidate_track.get("title", "без названия"),
                            candidate_track.get("source", "неизвестный источник"),
                            exc_info=True,
                        )
                        downloaded = None

                    if not is_current(chat_id, session):
                        if session.cancel_event.is_set():
                            logger.info(
                                "[MUSIC][DOWNLOAD][CANCELLED] trace_id=%s chat=%s user=%s search=%s attempt=%s",
                                session.trace_id,
                                chat_id,
                                session.owner_id,
                                session.session_id,
                                attempt_id,
                            )
                        return

                    if downloaded:
                        expected_path = Path(f"{downloaded}.mp3")
                        alternative_path = Path(downloaded)
                        if expected_path.is_file() and expected_path.stat().st_size:
                            file_path = expected_path
                        elif alternative_path.is_file() and alternative_path.stat().st_size:
                            file_path = alternative_path

                    if file_path is not None:
                        logger.info(
                            "[MUSIC][DOWNLOAD][SUCCESS] trace_id=%s chat=%s user=%s search=%s attempt=%s size_bytes=%s",
                            session.trace_id,
                            chat_id,
                            session.owner_id,
                            session.session_id,
                            attempt_id,
                            file_path.stat().st_size,
                        )
                        break

                    # Remove partial files before attempting the next source.
                    for partial in Path(config.TEMP_DIR).glob(f"{attempt_base.name}*"):
                        try:
                            partial.unlink(missing_ok=True)
                        except OSError:
                            logger.warning("Не удалось удалить частичный временный файл.")

                if file_path is None or not file_path.is_file():
                    if is_current(chat_id, session):
                        logger.warning(
                            "[MUSIC][DOWNLOAD][FAILED] trace_id=%s chat=%s user=%s search=%s attempt=%s "
                            "title=%r artist=%r source=%s reason=provider_returned_no_file",
                            session.trace_id,
                            chat_id,
                            session.owner_id,
                            session.session_id,
                            attempt_id,
                            track.get("title", "Без названия"),
                            track.get("artist", "Неизвестный исполнитель"),
                            track.get("source", "unknown"),
                        )
                        log_user_upload_result(
                            chat_id,
                            "failed",
                            session,
                            track,
                            stage="download",
                            error_type="DownloadUnavailable",
                            attempt_id=attempt_id,
                            reason="provider_returned_no_file",
                        )
                        failure_reason = (
                            download_failure_reasons[-1]
                            if download_failure_reasons
                            else None
                        )
                        if failure_reason in {
                            "youtube_bot_check",
                            "youtube_sign_in_required",
                        }:
                            session.unavailable_sources.add("youtube")
                            session.audio_results = _filter_unavailable_audio_results(
                                session,
                                session.audio_results,
                            )
                            logger.warning(
                                "[MUSIC][DOWNLOAD][SOURCE_DISABLED] provider=YouTube "
                                "reason=%s remaining=%s chat=%s search=%s",
                                failure_reason,
                                len(session.audio_results),
                                chat_id,
                                session.session_id,
                            )
                            send_audio_results(
                                chat_id,
                                session,
                                session.audio_results,
                                include_new_search=True,
                                notice=(
                                    (
                                        "YouTube временно требует входа или проверки. Убрал "
                                        "все YouTube-варианты. Выбери доступный источник ниже "
                                        "или нажми «Новый поиск»."
                                    )
                                    if session.audio_results
                                    else (
                                        "YouTube временно требует входа или проверки. "
                                        "Других доступных источников в этой выдаче нет. "
                                        "Нажми «Новый поиск»."
                                    )
                                ),
                            )
                            return

                        failed_url = track.get("url")
                        session.audio_results = [
                            item
                            for item in session.audio_results
                            if item.get("url") != failed_url
                        ]

                        if session.audio_results:
                            logger.warning(
                                "Выбранный источник недоступен; остались альтернативы. Чат: %s, поиск: %s, вариантов: %s.",
                                chat_id,
                                session.session_id,
                                len(session.audio_results),
                            )
                            send_session_message(
                                chat_id,
                                session,
                                "Не удалось скачать именно этот источник "
                                "(возможно, DRM или ограничение площадки). "
                                "Я не буду подменять песню случайной — выбери другой вариант:",
                            )
                            send_audio_results(
                                chat_id,
                                session,
                                session.audio_results,
                            )
                        else:
                            session.phase = "awaiting_clue"
                            session.awaiting_clue_expires_at = (
                                time.monotonic() + AWAITING_CLUE_TTL_SECONDS
                            )
                            logger.warning(
                                "Скачивание не удалось, альтернативных источников нет. Чат: %s, поиск: %s.",
                                chat_id,
                                session.session_id,
                            )
                            send_session_message(
                                chat_id,
                                session,
                                "Источник выбранной песни недоступен, "
                                "а других вариантов не осталось. Пришли другую строчку "
                                "или уточни исполнителя — попробую найти другой источник.",
                            )
                    return

                # A reset/cancel between download completion and upload must
                # prevent the audio from being sent.
                if not is_current(chat_id, session):
                    return

                upload_size_bytes = file_path.stat().st_size
                bot.send_chat_action(chat_id, "upload_audio")
                if not is_current(chat_id, session):
                    return

                if file_path.stat().st_size > config.MAX_AUDIO_UPLOAD_BYTES:
                    raise ValueError("Аудиофайл превышает допустимый размер для отправки в Telegram.")

                if not acquire_session_slot(
                    music_upload_semaphore,
                    session,
                    timeout=20.0,
                ):
                    logger.warning(
                        "[MUSIC][UPLOAD][DEFERRED] trace_id=%s chat=%s user=%s search=%s attempt=%s reason=upload_capacity_timeout",
                        session.trace_id,
                        chat_id,
                        session.owner_id,
                        session.session_id,
                        attempt_id,
                    )
                    if is_current(chat_id, session):
                        session.phase = "audio_candidates"
                        sent_message = send_session_message(
                            chat_id,
                            session,
                            "Сейчас много одновременных отправок. Выбери трек ещё раз чуть позже.",
                        )
                        if sent_message is None:
                            return
                        send_audio_results(
                            chat_id,
                            session,
                            session.audio_results,
                        )
                    return

                try:
                    with file_path.open("rb") as audio:
                        # Serialize only this session's final validity check and
                        # Telegram upload with cancellation/reset. Other users'
                        # sessions remain free to progress while this upload waits
                        # on the network.
                        with session.upload_lock:
                            with sessions_lock:
                                if (
                                    sessions.get(session_storage_key(chat_id, session)) is not session
                                    or session.cancel_event.is_set()
                                ):
                                    return
                            with sessions_lock:
                                session.upload_in_progress = True
                            logger.info(
                                "[MUSIC][UPLOAD][START] trace_id=%s chat=%s user=%s search=%s attempt=%s size_bytes=%s",
                                session.trace_id,
                                chat_id,
                                session.owner_id,
                                session.session_id,
                                attempt_id,
                                upload_size_bytes,
                            )
                            upload_started = True
                            try:
                                sent_audio = bot.send_audio(
                                    chat_id,
                                    audio=audio,
                                    title=track.get("title"),
                                    performer=track.get("artist"),
                                )
                                if sent_audio is None:
                                    raise RuntimeError(
                                        "Telegram did not return an upload confirmation."
                                    )
                                with sessions_lock:
                                    session.upload_delivery_confirmed = True
                                    session.upload_in_progress = False
                                upload_confirmed = True
                            finally:
                                with sessions_lock:
                                    session.upload_in_progress = False
                            with sessions_lock:
                                if sessions.get(session_storage_key(chat_id, session)) is session:
                                    # Mark delivery before any follow-up UI cleanup.
                                    # A cleanup error must never make the same track
                                    # appear selectable for an automatic retry.
                                    session.audio_results.clear()
                                    session.results_message_id = None
                                    session.candidates = [{
                                        "id": str(track.get("id") or track.get("track_id") or ""),
                                        "artist": str(track.get("artist") or "").strip(),
                                        "title": str(track.get("title") or "").strip(),
                                    }]
                                    session.phase = "completed"
                                    session.awaiting_clue_expires_at = None
                finally:
                    music_upload_semaphore.release()

                song_artist = str(track.get("artist") or "").strip()
                song_title = str(track.get("title") or "").strip()
                if (
                    song_artist
                    and song_title
                    and isinstance(session.owner_id, int)
                    and not isinstance(session.owner_id, bool)
                    and session.owner_id > 0
                ):
                    try:
                        ai_service.remember_song(
                            chat_id,
                            {
                                "artist": song_artist,
                                "title": song_title,
                                "url": str(track.get("url") or ""),
                            },
                            actor_id=session.owner_id,
                        )
                    except Exception:
                        logger.warning(
                            "[MUSIC][DOWNLOAD][CONTEXT_SAVE_FAILED] chat=%s actor=%s search=%s",
                            chat_id,
                            session.owner_id,
                            session.session_id,
                            exc_info=True,
                        )
                logger.info(
                    "[MUSIC][UPLOAD][SUCCESS] trace_id=%s chat=%s user=%s search=%s attempt=%s failed_attempts=%s title=%r artist=%r source=%s message_id=%s",
                    session.trace_id,
                    chat_id,
                    session.owner_id,
                    session.session_id,
                    attempt_id,
                    attempt_id - 1,
                    track.get("title", "Без названия"),
                    track.get("artist", "Неизвестный исполнитель"),
                    track.get("source", "unknown"),
                    getattr(sent_audio, "message_id", None),
                )
                log_user_upload_result(
                    chat_id,
                    "success",
                    session,
                    track,
                    size_bytes=upload_size_bytes,
                    message_id=getattr(sent_audio, "message_id", None),
                    attempt_id=attempt_id,
                )
                reject_markup = _build_music_reject_markup(session)
                if is_current(chat_id, session) and reject_markup is not None:
                    try:
                        send_session_message(
                            chat_id,
                            session,
                            "Если это не та песня, нажми кнопку — попрошу другую подсказку.",
                            reply_markup=reject_markup,
                        )
                    except Exception:
                        logger.warning(
                            "[MUSIC][SESSION][REJECT_BUTTON_FAILED] trace_id=%s chat=%s search=%s",
                            session.trace_id, chat_id, session.session_id, exc_info=True,
                        )
                clear_search_status(chat_id, session)
                delete_music_screen(chat_id, actor_id=session.owner_id or 0)
                try:
                    if message_id is not None:
                        bot.delete_message(chat_id, message_id)
                except Exception:
                    logger.debug("Не удалось удалить сообщение с вариантами музыки.")

            except Exception as exc:
                if upload_started and not upload_confirmed:
                    logger.warning(
                        "[MUSIC][UPLOAD][UNKNOWN] trace_id=%s chat=%s user=%s search=%s attempt=%s "
                        "title=%r artist=%r source=%s size_bytes=%s error=%s",
                        session.trace_id,
                        chat_id,
                        session.owner_id,
                        session.session_id,
                        attempt_id,
                        track.get("title", "Без названия"),
                        track.get("artist", "Неизвестный исполнитель"),
                        track.get("source", "unknown"),
                        upload_size_bytes,
                        type(exc).__name__,
                        exc_info=True,
                    )
                    log_user_upload_result(
                        chat_id,
                        "unknown",
                        session,
                        track,
                        size_bytes=upload_size_bytes,
                        error_type=type(exc).__name__,
                        attempt_id=attempt_id,
                        reason="telegram_confirmation_unknown",
                    )
                    if is_current(chat_id, session):
                        # Do not leave a retry button active after an
                        # ambiguous upload. The user must verify delivery and
                        # start a fresh search if the audio did not arrive.
                        session.phase = "awaiting_clue"
                        session.awaiting_clue_expires_at = (
                            time.monotonic() + AWAITING_CLUE_TTL_SECONDS
                        )
                        send_session_message(
                            chat_id,
                            session,
                            "Telegram не подтвердил результат отправки. Файл мог уже прийти — "
                            "сначала проверь чат, чтобы не получить дубликат. Если файла нет, "
                            "запусти поиск заново.",
                        )
                        if message_id is not None:
                            try:
                                bot.delete_message(chat_id, message_id)
                            except Exception:
                                logger.debug(
                                    "Не удалось удалить неопределённую кнопку отправки аудио.",
                                    exc_info=True,
                                )
                elif upload_confirmed:
                    logger.exception(
                        "Трек отправлен, но последующая очистка интерфейса завершилась ошибкой. "
                        "Чат: %s, поиск: %s.",
                        chat_id,
                        session.session_id,
                    )
                    if is_current(chat_id, session):
                        send_session_message(
                            chat_id,
                            session,
                            "Трек отправлен. Не удалось только обновить сообщение с результатами.",
                        )
                elif is_current(chat_id, session):
                    session.phase = "audio_candidates"
                    log_user_upload_result(
                        chat_id,
                        "failed",
                        session,
                        track,
                        stage="download_or_prepare",
                        size_bytes=upload_size_bytes,
                        error_type=type(exc).__name__,
                        attempt_id=attempt_id,
                        reason="preparation_or_download_exception",
                    )
                    logger.exception(
                        "[MUSIC][DOWNLOAD_OR_PREPARE][FAILED] trace_id=%s chat=%s user=%s search=%s attempt=%s "
                        "title=%r artist=%r source=%s error=%s",
                        session.trace_id,
                        chat_id,
                        session.owner_id,
                        session.session_id,
                        attempt_id,
                        track.get("title", "Без названия"),
                        track.get("artist", "Неизвестный исполнитель"),
                        track.get("source", "unknown"),
                        type(exc).__name__,
                    )
                    send_session_message(
                        chat_id,
                        session,
                        "Не получилось скачать этот источник. Попробуй другой вариант.",
                    )

            finally:
                # Remove both the original download and the converted MP3,
                # including partial files left after cancellation.
                for prefix in download_prefixes:
                    for candidate in Path(config.TEMP_DIR).glob(f"{prefix.name}*"):
                        try:
                            candidate.unlink(missing_ok=True)
                        except OSError:
                            logger.warning(
                                "Не удалось удалить временный музыкальный файл.",
                            )

        queued = start_music_worker(
            do_download,
            name=f"music-download-{chat_id}-{session.session_id}",
            chat_id=chat_id,
            session=session,
        )
        if not queued:
            with sessions_lock:
                if (
                    sessions.get(session_storage_key(chat_id, session)) is session
                    and session.phase in {"download_queued", "downloading"}
                ):
                    session.phase = "audio_candidates"


    @bot.callback_query_handler(func=lambda call: bool(call.data and call.data.startswith("ytdl_")))
    def handle_music_download(call):
        safe_answer_callback_query(bot, call.id)
        chat_id = call.message.chat.id
        actor_id = getattr(call.from_user, "id", None)
        if (
            not isinstance(actor_id, int)
            or isinstance(actor_id, bool)
            or actor_id <= 0
        ):
            return

        try:
            _, session_raw, index_raw = call.data.split("_", 2)
            session_id = int(session_raw)
            index = int(index_raw)
        except (TypeError, ValueError):
            return

        session = current_session(
            chat_id,
            session_id,
            actor_id=actor_id,
        )
        if session is None:
            bot.send_message(chat_id, "Эта выдача уже устарела. Поищи трек заново.")
            return
        if session.phase in {"download_queued", "downloading"}:
            bot.send_message(chat_id, "Этот трек уже скачивается. Подожди завершения.")
            return
        if session.phase != "audio_candidates":
            bot.send_message(chat_id, "Эта выдача уже устарела. Поищи трек заново.")
            return
        if call.message.message_id != session.results_message_id:
            return

        record_user_callback(call)
        try:
            bot.edit_message_text(
                "Готовим выбранный трек...",
                chat_id,
                call.message.message_id,
                reply_markup=None,
            )
        except Exception:
            logger.debug("Не удалось изменить сообщение с результатами поиска.")

        start_download(chat_id, session, index, call.message.message_id, actor_id)

    @bot.message_handler(commands=["music"])
    @bot.message_handler(
        func=lambda message: getattr(message, "text", None) in MUSIC_BUTTON_ALIASES
    )
    def show_music_menu(message):
        chat_id = message.chat.id
        actor_id = get_message_actor_id(message)
        scope_key = session_key(chat_id, actor_id)
        # Switch input routing before performing the menu action.
        music_pending.pop(scope_key, None)
        if isinstance(actor_id, int) and not isinstance(actor_id, bool) and actor_id > 0:
            cancel_music_search(
                chat_id,
                actor_id=actor_id,
                clear_awaiting_clue=True,
            )
        if (
            cancel_popular_search is not None
            and isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
        ):
            cancel_popular_search(chat_id=chat_id, actor_id=actor_id)
        user_logger.info(log_incoming(message, "меню музыки"))
        if actor_id is None:
            bot.send_message(
                chat_id,
                "В анонимном режиме меню не может связать следующие сообщения с твоим запросом. "
                "Отправь запрос целиком одним сообщением.",
            )
            return
        show_music_screen(
            chat_id,
            "Что будем слушать?\nВыбери, что хочешь сделать.",
            music_menu_markup(),
            "menu",
            actor_id=actor_id,
        )
        logger.info("Показано главное меню музыки. Чат: %s.", chat_id)

    def should_receive_user_lyrics(message) -> bool:
        text = getattr(message, "text", None) or ""
        actor_id = get_message_actor_id(message)
        chat = getattr(message, "chat", None)
        if (
            not text
            or text.startswith("/")
            or text in SYSTEM_REPLY_BUTTONS
            or not isinstance(actor_id, int)
            or isinstance(actor_id, bool)
            or actor_id <= 0
            or chat is None
        ):
            return False
        return music_pending.get((chat.id, actor_id)) in {"lyrics", "continue"}

    @bot.message_handler(
        func=should_receive_user_lyrics,
        content_types=["text"],
    )
    def receive_user_lyrics(message):
        chat_id = message.chat.id
        actor_id = get_message_actor_id(message)
        if actor_id is None:
            return
        scope_key = session_key(chat_id, actor_id)
        supplied_text = (message.text or "").strip()
        mode = music_pending.get(scope_key)
        if mode not in {"lyrics", "continue"}:
            # A system action may have cleared the mode after the filter ran.
            return
        if mode == "lyrics":
            # Lyrics input is one-shot. The queued lookup owns its own
            # MusicSearchSession and continues independently of this mode.
            music_pending.pop(scope_key, None)
        if supplied_text.casefold() in {"назад", "отмена"}:
            user_logger.info(log_incoming(message, "отмена просмотра текста песни"))
            log_lyrics_event(chat_id, actor_id, "lyrics_request", "cancelled", reason="user_cancelled")
            music_pending.pop(scope_key, None)
            delete_music_screen(chat_id, actor_id=actor_id)
            bot.send_message(chat_id, "Готово! Просмотр текста завершён.")
            return

        active_track_id = _get_active_lyrics_track(scope_key)
        active_cache_key = lyrics_key(scope_key, active_track_id) if active_track_id else None
        active_pages = _get_lyrics_pages(scope_key, active_track_id) if active_track_id else None
        if mode == "continue" and active_pages and supplied_text.casefold() in {
            "продолжи песню", "продолжи", "что там поется дальше",
            "что там поётся дальше", "дальше",
        }:
            user_logger.info(log_incoming(message, "продолжение песни LRCLIB"))
            pages = active_pages
            current_page = _get_lyrics_last_page(active_cache_key)
            next_page = current_page + 1
            track_id = active_track_id
            if next_page >= len(pages):
                log_lyrics_event(
                    chat_id, actor_id, "lyrics_continue", "not_sent",
                    track_id=track_id, page=current_page + 1,
                    total_pages=len(pages), reason="end_of_available_lyrics",
                )
                bot.send_message(chat_id, "Это конец песни. Дальше текста нет.")
                return
            try:
                show_lyrics_page(chat_id, scope_key, track_id, next_page)
            except Exception as exc:
                log_lyrics_event(
                    chat_id, actor_id, "lyrics_continue", "failed",
                    track_id=track_id, page=next_page + 1,
                    total_pages=len(pages), reason="telegram_delivery_failed",
                    error_type=type(exc).__name__,
                )
                logger.warning(
                    "[MUSIC][LYRICS][CONTINUE_FAILED] trace_id=%s chat=%s",
                    trace_id_var.get(), chat_id, exc_info=True,
                )
                return
            _set_lyrics_last_page(active_cache_key, next_page)
            log_lyrics_event(
                chat_id, actor_id, "lyrics_continue", "success",
                track_id=track_id, page=next_page + 1,
                total_pages=len(pages),
            )
            return

        if not supplied_text:
            bot.send_message(chat_id, "Напиши название песни, исполнителя или фрагмент текста.")
            return
        if len(supplied_text) > LYRICS_INPUT_MAX_CHARS:
            bot.send_message(
                chat_id,
                f"Запрос слишком большой. Максимум — {LYRICS_INPUT_MAX_CHARS} символов.",
            )
            return

        action_label = (
            "запрос текста песни" if mode == "lyrics"
            else "запрос продолжения песни"
        )
        user_logger.info(log_incoming(message, action_label))
        session = create_session(
            chat_id, [supplied_text], actor_id=actor_id, mode="lyrics"
        )
        session.lyrics_mode = mode
        log_lyrics_event(
            chat_id, actor_id,
            "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
            "started", session=session,
        )
        status_text = (
            "Ищем текст песни\nПодбираем текст по твоему запросу и проверяем найденные варианты."
            if mode == "lyrics"
            else "Ищем продолжение песни\nПроверяем твою строчку и ищем подходящий текст песни."
        )
        status = bot.send_message(chat_id, status_text)
        session.status_message_id = getattr(status, "message_id", None)

        def lookup_worker():
            try:
                if not is_current(chat_id, session):
                    return
                try:
                    record = lyrics_service.find_lyrics_record(
                        supplied_text,
                        cancel_event=session.cancel_event,
                        require_lyrics=True,
                    )
                except Exception as exc:
                    logger.warning(
                        "[MUSIC][LYRICS][LOOKUP_FAILED] trace_id=%s chat=%s session=%s error=%s",
                        session.trace_id, chat_id, session.session_id,
                        type(exc).__name__, exc_info=True,
                    )
                    log_lyrics_event(
                        chat_id, actor_id,
                        "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                        "failed", session=session, reason="provider_exception",
                        error_type=type(exc).__name__,
                    )
                    if is_current(chat_id, session):
                        bot.send_message(chat_id, "Не получилось получить текст песни. Попробуй ещё раз немного позже.")
                    return
                if not is_current(chat_id, session):
                    log_lyrics_event(
                        chat_id, actor_id,
                        "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                        "cancelled", session=session, reason="session_invalidated",
                    )
                    return
                if not isinstance(record, dict):
                    find_candidates = getattr(
                        lyrics_service, "find_lyrics_candidates", None
                    )
                    candidates = []
                    if callable(find_candidates):
                        try:
                            candidates = find_candidates(
                                supplied_text,
                                limit=5,
                                cancel_event=session.cancel_event,
                            )
                        except Exception:
                            logger.warning(
                                "[MUSIC][LYRICS][CANDIDATES_FAILED] trace_id=%s chat=%s session=%s",
                                session.trace_id, chat_id, session.session_id,
                                exc_info=True,
                            )
                    if not candidates:
                        try:
                            candidates = find_genius_lyric_candidates(
                                supplied_text, session
                            )
                        except Exception:
                            logger.warning(
                                "[MUSIC][LYRICS][GENIUS_CANDIDATES_FAILED] trace_id=%s chat=%s session=%s",
                                session.trace_id, chat_id, session.session_id,
                                exc_info=True,
                            )
                    if not is_current(chat_id, session):
                        return
                    candidates = [
                        candidate for candidate in candidates
                        if (
                            str(candidate[3].get("id") or "") not in session.rejected_track_ids
                            and _normalise_track_identity(candidate[0], candidate[1])
                            not in session.rejected_tracks
                        )
                    ]
                    if (
                        len(candidates) == 1
                        and float(candidates[0][3].get("_match_score", 1.0)) >= 0.80
                    ):
                        deliver_lyrics_record(
                            chat_id,
                            actor_id,
                            scope_key,
                            session,
                            candidates[0][3],
                            mode,
                        )
                        return
                    if candidates:
                        session.candidates = [
                            {
                                "artist": artist,
                                "title": title,
                                "source": source,
                                "record": candidate_record,
                            }
                            for artist, title, source, candidate_record in candidates[:5]
                        ]
                        session.phase = "lyrics_candidates"
                        keyboard = types.InlineKeyboardMarkup(row_width=1)
                        for index, candidate in enumerate(session.candidates):
                            label = (
                                f"{candidate['artist']} — {candidate['title']}"
                            )
                            if len(label) > 60:
                                label = label[:57].rstrip() + "…"
                            keyboard.add(types.InlineKeyboardButton(
                                label,
                                callback_data=(
                                    f"music_lyrics_candidate_{session.session_id}_"
                                    f"{index}_{actor_id}"
                                ),
                            ))
                        bot.send_message(
                            chat_id,
                            "Нашёл несколько песен с таким названием. Выбери нужного исполнителя:",
                            reply_markup=keyboard,
                        )
                        log_lyrics_event(
                            chat_id, actor_id,
                            "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                            "ambiguous", session=session,
                            reason="user_selection_required",
                        )
                        return

                    log_lyrics_event(
                        chat_id, actor_id,
                        "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                        "not_found", session=session, reason="no_confident_lyrics_match",
                    )
                    not_found_text = (
                        "Не удалось найти текст песни. Попробуй ещё раз: напиши название песни "
                        "и исполнителя или отправь несколько слов из её текста."
                        if mode == "lyrics"
                        else "Не получилось узнать песню. Попробуй отправить другую строчку "
                        "или добавить ещё несколько слов из песни."
                    )
                    bot.send_message(chat_id, not_found_text)
                    return

                identity = _normalise_track_identity(
                    record.get("artistName"), record.get("trackName")
                )
                if (
                    str(record.get("id") or "") in session.rejected_track_ids
                    or identity in session.rejected_tracks
                ):
                    record = None
                if record is None:
                    # Continue below through the candidate-selection path on a rejected result.
                    find_candidates = getattr(
                        lyrics_service, "find_lyrics_candidates", None
                    )
                    candidates = (
                        find_candidates(
                            supplied_text,
                            limit=5,
                            cancel_event=session.cancel_event,
                        )
                        if callable(find_candidates) else []
                    )
                    if not candidates:
                        candidates = find_genius_lyric_candidates(
                            supplied_text, session
                        )
                    candidates = [
                        candidate for candidate in candidates
                        if (
                            str(candidate[3].get("id") or "") not in session.rejected_track_ids
                            and _normalise_track_identity(candidate[0], candidate[1])
                            not in session.rejected_tracks
                        )
                    ]
                    if candidates:
                        session.candidates = [
                            {
                                "artist": artist,
                                "title": title,
                                "source": source,
                                "record": candidate_record,
                            }
                            for artist, title, source, candidate_record in candidates[:5]
                        ]
                        session.phase = "lyrics_candidates"
                        keyboard = types.InlineKeyboardMarkup(row_width=1)
                        for index, candidate in enumerate(session.candidates):
                            label = f"{candidate['artist']} — {candidate['title']}"
                            if len(label) > 60:
                                label = label[:57].rstrip() + "…"
                            keyboard.add(types.InlineKeyboardButton(
                                label,
                                callback_data=(
                                    f"music_lyrics_candidate_{session.session_id}_"
                                    f"{index}_{actor_id}"
                                ),
                            ))
                        bot.send_message(
                            chat_id,
                            "Нашёл несколько песен с таким названием. Выбери нужного исполнителя:",
                            reply_markup=keyboard,
                        )
                    else:
                        bot.send_message(
                            chat_id,
                            "Не удалось найти другой текст. Пришли ещё одну строчку или уточни исполнителя.",
                        )
                    return

                try:
                    deliver_lyrics_record(
                        chat_id, actor_id, scope_key, session, record, mode
                    )
                except Exception as exc:
                    track_id = str(record.get("id") or "-")
                    log_lyrics_event(
                        chat_id, actor_id,
                        "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                        "failed", session=session, track_id=track_id,
                        reason="telegram_delivery_failed",
                        error_type=type(exc).__name__,
                    )
                    logger.warning(
                        "[MUSIC][LYRICS][DELIVERY_FAILED] trace_id=%s chat=%s session=%s",
                        session.trace_id, chat_id, session.session_id, exc_info=True,
                    )
                    try:
                        bot.send_message(chat_id, "Не получилось отправить текст. Попробуй ещё раз немного позже.")
                    except Exception:
                        logger.warning(
                            "[MUSIC][LYRICS][ERROR_NOTICE_FAILED] trace_id=%s chat=%s",
                            session.trace_id, chat_id, exc_info=True,
                        )
                    return
            except Exception as exc:
                log_lyrics_event(
                    chat_id, actor_id,
                    "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                    "failed", session=session, reason="unexpected_worker_error",
                    error_type=type(exc).__name__,
                )
                logger.exception(
                    "[MUSIC][LYRICS][WORKER_FAILED] trace_id=%s chat=%s session=%s",
                    session.trace_id, chat_id, session.session_id,
                )
                if is_current(chat_id, session):
                    try:
                        bot.send_message(chat_id, "Не получилось получить текст песни. Попробуй ещё раз немного позже.")
                    except Exception:
                        logger.warning("[MUSIC][LYRICS][ERROR_NOTICE_FAILED] trace_id=%s chat=%s",
                                       session.trace_id, chat_id, exc_info=True)
            finally:
                clear_search_status(chat_id, session)

        if not start_music_worker(
            lookup_worker,
            name=f"lrclib-lyrics-{chat_id}-{session.session_id}",
            chat_id=chat_id,
            session=session,
        ):
            log_lyrics_event(
                chat_id, actor_id,
                "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                "failed", session=session, reason="music_worker_rejected",
            )
            clear_search_status(chat_id, session)

    def restore_lyrics_track(scope_key: tuple[int, int], track_id: str) -> list[str]:
        """Restore an LRCLIB text from the persistent music cache after RAM loss."""
        cache_key = lyrics_key(scope_key, track_id)
        pages = _get_lyrics_pages(scope_key, track_id)
        if pages:
            return pages
        try:
            record = lyrics_service.get_lyrics_record(track_id)
        except Exception:
            logger.warning(
                "[MUSIC][LYRICS][CACHE_RESTORE_FAILED] chat=%s track_id=%s",
                scope_key[0], track_id, exc_info=True,
            )
            return []
        if not isinstance(record, dict):
            return []
        try:
            pages = split_lyrics_pages(lyrics_service._plain_lyrics(record))
        except Exception:
            logger.warning(
                "[MUSIC][LYRICS][CACHE_RESTORE_INVALID] chat=%s track_id=%s",
                scope_key[0], track_id, exc_info=True,
            )
            return []
        if not pages:
            return []
        _store_lyrics_state(
            scope_key,
            track_id,
            pages,
            (
                f"{record.get('artistName') or 'Неизвестный исполнитель'} — "
                f"{record.get('trackName') or 'Без названия'}"
            ),
            _get_lyrics_mode(cache_key) or "lyrics",
            make_active=False,
        )
        return pages

    def handle_stale_lyrics_callback(call, chat_id: int, track_id: str) -> None:
        safe_answer_callback_query(bot,
            call.id, text="Текст устарел, повторите поиск", show_alert=False,
        )
        try:
            bot.edit_message_reply_markup(
                chat_id=chat_id,
                message_id=call.message.message_id,
                reply_markup=None,
            )
        except Exception:
            logger.debug(
                "[MUSIC][LYRICS][STALE_KEYBOARD_REMOVE_FAILED] chat=%s track_id=%s",
                chat_id, track_id, exc_info=True,
            )

    @bot.callback_query_handler(func=lambda call: bool(call.data and call.data.startswith("music_")))
    def handle_music_callbacks(call):
        _prune_music_ui_state()
        chat_id = call.message.chat.id
        actor_id = getattr(call.from_user, "id", None)
        action = call.data.removeprefix("music_")
        if (
            not isinstance(actor_id, int)
            or isinstance(actor_id, bool)
            or actor_id <= 0
        ):
            safe_answer_callback_query(bot, call.id)
            return
        scope_key = session_key(chat_id, actor_id)
        with sessions_lock:
            current_message_id = music_ui_messages.get(scope_key)
            current_ui_state = music_ui_states.get(scope_key)
            if current_message_id == call.message.message_id and scope_key in music_ui_access:
                music_ui_access[scope_key] = time.monotonic()
                music_ui_access.move_to_end(scope_key)

        if action.startswith("restart_"):
            try:
                session_raw, owner_raw = action.removeprefix("restart_").split("_", 1)
                session_id = int(session_raw)
                owner_id = int(owner_raw)
            except (TypeError, ValueError):
                safe_answer_callback_query(bot, call.id)
                return
            if owner_id != actor_id:
                safe_answer_callback_query(bot, call.id)
                return
            session = current_session(chat_id, session_id, actor_id=actor_id)
            if session is None or session.phase != "audio_candidates":
                safe_answer_callback_query(
                    bot, call.id, text="Эта выдача уже устарела. Запусти новый поиск."
                )
                return
            with session.ui_lock:
                if (
                    not is_current(chat_id, session)
                    or session.results_message_id != call.message.message_id
                ):
                    safe_answer_callback_query(
                        bot, call.id, text="Эта выдача уже устарела. Запусти новый поиск."
                    )
                    return
                session.ui_message_ids.discard(call.message.message_id)
                session.results_message_id = None
                try:
                    bot.delete_message(chat_id, call.message.message_id)
                except Exception:
                    logger.debug(
                        "Не удалось удалить список перед новым поиском.",
                        exc_info=True,
                    )
            if not cancel_session_if_current(chat_id, session):
                safe_answer_callback_query(
                    bot, call.id, text="Уже запущен другой поиск."
                )
                return
            safe_answer_callback_query(bot, call.id)
            record_user_callback(call)
            mode_session_id = music_pending.set(scope_key, "search")
            set_session_id(mode_session_id)
            mode_logger.info("mode.activated | mode=search | source=restart_button")
            keyboard = types.InlineKeyboardMarkup().add(
                types.InlineKeyboardButton("Назад", callback_data="music_menu")
            )
            show_music_screen(
                chat_id,
                MUSIC_PROMPTS["search"],
                keyboard,
                "search",
                actor_id=actor_id,
            )
            return

        if action.startswith("reject_"):
            try:
                session_raw, owner_raw = action.removeprefix("reject_").split("_", 1)
                session_id = int(session_raw)
                owner_id = int(owner_raw)
            except (TypeError, ValueError):
                safe_answer_callback_query(bot, call.id)
                return
            if owner_id != actor_id:
                safe_answer_callback_query(bot, call.id)
                return
            session = current_session(
                chat_id, session_id, actor_id=actor_id
            )
            if session is None or session.phase != "completed":
                safe_answer_callback_query(
                    bot, call.id, text="Окно уточнения уже закрыто."
                )
                try:
                    bot.edit_message_reply_markup(
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                        reply_markup=None,
                    )
                except Exception:
                    logger.debug(
                        "[MUSIC][SESSION][EXPIRED_REJECT_BUTTON_REMOVE_FAILED] chat=%s",
                        chat_id, exc_info=True,
                    )
                return
            record_user_callback(call)
            remember_rejected_candidate(session)
            activate_awaiting_clue(chat_id, session, send_prompt=True)
            safe_answer_callback_query(bot, call.id)
            try:
                bot.edit_message_reply_markup(
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=None,
                )
            except Exception:
                logger.debug(
                    "[MUSIC][SESSION][REJECT_BUTTON_REMOVE_FAILED] chat=%s",
                    chat_id, exc_info=True,
                )
            return

        if action.startswith("lyrics_candidate_"):
            try:
                session_raw, index_raw, owner_raw = (
                    action.removeprefix("lyrics_candidate_").split("_", 2)
                )
                session_id = int(session_raw)
                candidate_index = int(index_raw)
                owner_id = int(owner_raw)
            except (TypeError, ValueError):
                safe_answer_callback_query(bot, call.id)
                return
            if owner_id != actor_id:
                safe_answer_callback_query(bot, call.id)
                return
            session = current_session(
                chat_id, session_id, actor_id=actor_id
            )
            if (
                session is None
                or session.phase != "lyrics_candidates"
                or not 0 <= candidate_index < len(session.candidates)
            ):
                safe_answer_callback_query(
                    bot, call.id, text="Этот список уже устарел. Запусти поиск заново."
                )
                return

            candidate = session.candidates[candidate_index]
            record = candidate.get("record")
            if not isinstance(record, dict):
                safe_answer_callback_query(
                    bot, call.id, text="Не удалось открыть этот вариант."
                )
                return
            with sessions_lock:
                if (
                    sessions.get(session_storage_key(chat_id, session)) is not session
                    or session.phase != "lyrics_candidates"
                ):
                    safe_answer_callback_query(
                        bot, call.id, text="Этот список уже устарел."
                    )
                    return
                session.phase = "lyrics_candidate_selected"

            safe_answer_callback_query(bot, call.id)
            record_user_callback(call)
            try:
                deliver_lyrics_record(
                    chat_id,
                    actor_id,
                    scope_key,
                    session,
                    record,
                    session.lyrics_mode,
                    message_id=call.message.message_id,
                )
            except Exception as exc:
                log_lyrics_event(
                    chat_id, actor_id,
                    "lyrics_lookup" if session.lyrics_mode == "lyrics" else "lyrics_continue_lookup",
                    "failed", session=session,
                    track_id=str(record.get("id") or "-"),
                    reason="selected_candidate_delivery_failed",
                    error_type=type(exc).__name__,
                )
                logger.warning(
                    "[MUSIC][LYRICS][CANDIDATE_DELIVERY_FAILED] trace_id=%s chat=%s session=%s",
                    session.trace_id, chat_id, session.session_id, exc_info=True,
                )
                bot.send_message(
                    chat_id,
                    "Не получилось отправить текст. Попробуй ещё раз немного позже.",
                )
            return

        if action.startswith("lyrics_page_"):
            try:
                track_id, page_value, owner_value = action.removeprefix("lyrics_page_").rsplit("_", 2)
                page_index = int(page_value)
            except (ValueError, TypeError):
                # Legacy callbacks are accepted only while their message is
                # still the current lyrics screen owned by this user.
                try:
                    track_id, page_value = action.removeprefix("lyrics_page_").rsplit("_", 1)
                    page_index = int(page_value)
                except (ValueError, TypeError):
                    safe_answer_callback_query(bot, call.id)
                    return
                if (
                    current_message_id != call.message.message_id
                    or current_ui_state != "lyrics_page"
                ):
                    safe_answer_callback_query(bot, call.id)
                    return
            else:
                if owner_value != str(actor_id):
                    safe_answer_callback_query(bot, call.id)
                    return
            track_id = str(track_id).strip()
            pages = restore_lyrics_track(scope_key, track_id) if track_id else []
            if not pages or not 0 <= page_index < len(pages):
                handle_stale_lyrics_callback(call, chat_id, track_id)
                log_lyrics_event(
                    chat_id, actor_id, "lyrics_page", "stale",
                    track_id=track_id, page=page_index + 1,
                    total_pages=len(pages) or None, reason="cache_miss_or_invalid_page",
                )
                return
            safe_answer_callback_query(bot, call.id)
            record_user_callback(call)
            try:
                show_lyrics_page(
                    chat_id, scope_key, track_id, page_index,
                    call.message.message_id,
                )
                log_lyrics_event(
                    chat_id, actor_id, "lyrics_page", "success",
                    track_id=track_id, page=page_index + 1, total_pages=len(pages),
                )
            except Exception as exc:
                log_lyrics_event(
                    chat_id, actor_id, "lyrics_page", "failed",
                    track_id=track_id, page=page_index + 1, total_pages=len(pages),
                    reason="telegram_edit_failed", error_type=type(exc).__name__,
                )
                logger.warning(
                    "[MUSIC][LYRICS][PAGE_FAILED] trace_id=%s chat=%s",
                    trace_id_var.get(), chat_id, exc_info=True,
                )
            return

        if action.startswith("lyrics_continue_"):
            try:
                track_id, page_value, owner_value = action.removeprefix("lyrics_continue_").rsplit("_", 2)
                current_page = int(page_value)
            except (ValueError, TypeError):
                safe_answer_callback_query(bot, call.id)
                return
            if owner_value != str(actor_id):
                safe_answer_callback_query(bot, call.id)
                return
            pages = restore_lyrics_track(scope_key, track_id)
            if not pages:
                handle_stale_lyrics_callback(call, chat_id, track_id)
                return
            safe_answer_callback_query(bot, call.id)
            record_user_callback(call)
            next_page = current_page + 1
            if next_page >= len(pages):
                log_lyrics_event(
                    chat_id, actor_id, "lyrics_continue", "not_sent",
                    track_id=track_id, page=current_page + 1,
                    total_pages=len(pages), reason="end_of_available_lyrics",
                )
                return
            try:
                show_lyrics_page(
                    chat_id, scope_key, track_id, next_page,
                    call.message.message_id,
                )
            except Exception as exc:
                log_lyrics_event(
                    chat_id, actor_id, "lyrics_continue", "failed",
                    track_id=track_id, page=next_page + 1,
                    total_pages=len(pages), reason="telegram_edit_failed",
                    error_type=type(exc).__name__,
                )
                logger.warning(
                    "[MUSIC][LYRICS][CONTINUE_FAILED] trace_id=%s chat=%s",
                    trace_id_var.get(), chat_id, exc_info=True,
                )
                return
            log_lyrics_event(
                chat_id, actor_id, "lyrics_continue", "success",
                track_id=track_id, page=next_page + 1, total_pages=len(pages),
            )
            return

        safe_answer_callback_query(bot, call.id)
        if action == "menu" or action.startswith("menu_"):
            if action.startswith("menu_"):
                if action.removeprefix("menu_") != str(actor_id):
                    return
            elif current_message_id != call.message.message_id:
                return
            record_user_callback(call)
            mode_logger.info("mode.menu.opened")
            cancel_music_search(chat_id, actor_id=actor_id)
            if cancel_popular_search is not None:
                cancel_popular_search(chat_id=chat_id, actor_id=actor_id)
            ai_service.clear_session(chat_id, actor_id)
            music_pending.pop(scope_key, None)
            show_music_screen(
                chat_id,
                "Что будем слушать?\nВыбери, что хочешь сделать.",
                music_menu_markup(),
                "menu",
                actor_id=actor_id,
            )
            mode_logger.info("mode.menu.displayed")
            return

        if current_message_id != call.message.message_id:
            return
        if action not in MUSIC_PROMPTS:
            logger.warning(
                "Получено неизвестное действие музыкального меню. Чат: %s, действие: %s.",
                chat_id, action,
            )
            return
        with sessions_lock:
            current_ui_state = music_ui_states.get(scope_key)
        if current_ui_state == action:
            return

        record_user_callback(call)
        if action in {"lyrics", "continue"}:
            log_lyrics_event(
                chat_id, actor_id,
                "lyrics_lookup" if action == "lyrics" else "lyrics_continue_lookup",
                "requested", reason="menu_button_pressed",
            )
        # Selecting a music action replaces any pending Top-10 input
        # prompt owned by this user, without cancelling unrelated music work.
        if cancel_popular_search is not None:
            cancel_popular_search(chat_id=chat_id, actor_id=actor_id)
        if action == "search":
            cancel_music_search(chat_id, actor_id=actor_id)
        mode_session_id = music_pending.set(scope_key, action)
        set_session_id(mode_session_id)
        mode_logger.info("mode.activated | mode=%s", action)

        keyboard = types.InlineKeyboardMarkup().add(
            types.InlineKeyboardButton("Назад", callback_data="music_menu")
        )
        show_music_screen(
            chat_id, MUSIC_PROMPTS[action], keyboard, action, actor_id=actor_id,
        )
        mode_logger.info("mode.instruction.displayed | mode=%s", action)

    @bot.message_handler(commands=["cancel"])
    def cancel_music(message):
        chat_id = message.chat.id
        actor_id = get_message_actor_id(message) or 0
        scope_key = session_key(chat_id, actor_id)
        user_logger.info(log_incoming(message, "команду /cancel"))
        # Clear input routing before cancelling background work.
        music_pending.pop(scope_key, None)
        upload_may_complete = cancel_music_search(chat_id, actor_id=actor_id)
        if cancel_popular_search is not None:
            cancel_popular_search(chat_id=chat_id, actor_id=actor_id)
        delete_music_screen(chat_id, actor_id=actor_id)
        ai_service.clear_session(chat_id, actor_id)
        response_text = (
            "Поиск отменён. Но отправка аудио уже началась или была подтверждена Telegram — "
            "трек ещё может прийти. Проверь чат, чтобы не запустить дубликат.\n"
            "Главное меню снова перед тобой."
            if upload_may_complete
            else "Твоя музыкальная операция отменена.\n"
            "Главное меню снова перед тобой."
        )
        bot.reply_to(
            message,
            response_text,
            reply_markup=build_main_keyboard(message.chat.id),
        )

    return execute_music_search, handle_music_refinement, cancel_music_search
