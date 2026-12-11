"""Telegram-интерфейс популярных треков выбранного исполнителя."""

import contextvars
import html
import itertools
import logging
import queue
import threading
import time
from collections.abc import Callable

from handlers.common import log_incoming, record_user_callback
from handlers.keyboards import POPULAR_BUTTON, SYSTEM_REPLY_BUTTONS
from presentation.telegram_delivery import safe_answer_callback_query
from services.artist_popular_service import (
    ArtistPopularTracksService,
    PopularArtistResult,
)
from telebot import types


logger = logging.getLogger("music.artist_popular")
user_logger = logging.getLogger("neurovia.user")

TRACK_LIMIT = 10
POPULAR_STATE_TTL_SECONDS = 30 * 60
MAX_TRACKED_CHATS = 5000
MAX_POPULAR_WORKERS = 4
MAX_POPULAR_PENDING = 8


def _valid_actor_id(value) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value > 0
    )


def register_popular_handlers(
    bot,
    execute_music_search,
    artist_service: ArtistPopularTracksService | None = None,
    request_guard=None,
    music_pending=None,
) -> Callable[..., bool]:
    """Регистрирует поиск популярных песен и возвращает остановку worker-потоков."""

    service = artist_service or ArtistPopularTracksService()
    waiting_for_artist: set[tuple[int, int]] = set()
    chat_results: dict[tuple[int, int], PopularArtistResult] = {}
    chat_generations: dict[tuple[int, int], int] = {}
    selected_generations: dict[tuple[int, int], int] = {}
    chat_last_activity: dict[tuple[int, int], float] = {}
    generation_counter = itertools.count(1)
    state_lock = threading.RLock()
    workers_lock = threading.Lock()
    workers: list[threading.Thread] = []
    worker_queue = queue.Queue(maxsize=MAX_POPULAR_PENDING)
    workers_shutdown = False

    def cancel_chat_workers(
        chat_id: int,
        actor_id: int | None = None,
    ) -> int:
        """Invalidate Top-10 state for one participant or an entire chat.

        The provider call itself may be synchronous and cannot always be
        interrupted. Its generation is invalidated immediately, so a late
        result cannot update Telegram after reset or bot removal.
        """
        owner_filter = _scope_key(chat_id, actor_id)[1] if actor_id is not None else None
        with state_lock:
            scoped_keys = {
                key
                for mapping in (
                    chat_last_activity,
                    chat_generations,
                    chat_results,
                    selected_generations,
                )
                for key in mapping
                if key[0] == chat_id
                and (owner_filter is None or key[1] == owner_filter)
            }
            scoped_keys.update(
                key for key in waiting_for_artist
                if key[0] == chat_id
                and (owner_filter is None or key[1] == owner_filter)
            )
            for scope_key in scoped_keys:
                chat_generations[scope_key] = next(generation_counter)
                _remove_scope_state(scope_key)
        return len(scoped_keys)

    def cancel_all_worker_results() -> int:
        """Invalidate every Top-10 result without disabling future searches."""
        with state_lock:
            scoped_keys = {
                key
                for mapping in (
                    chat_last_activity,
                    chat_generations,
                    chat_results,
                    selected_generations,
                )
                for key in mapping
            }
            scoped_keys.update(waiting_for_artist)
            for scope_key in scoped_keys:
                chat_generations[scope_key] = next(generation_counter)
                _remove_scope_state(scope_key)
        return len(scoped_keys)

    def shutdown_workers(
        wait_timeout: float = 5.0,
        *,
        chat_id: int | None = None,
        actor_id: int | None = None,
        cancel_all: bool = False,
    ) -> bool:
        """Invalidate one participant/chat, or stop and join every Top-10 worker."""
        nonlocal workers_shutdown
        if chat_id is not None:
            cancel_chat_workers(chat_id, actor_id=actor_id)
            return True
        if cancel_all:
            cancel_all_worker_results()
            return True

        with state_lock:
            with workers_lock:
                should_stop_workers = not workers_shutdown
                workers_shutdown = True
                active_workers = tuple(workers)
            # Invalidate in-flight results before waiting so shutdown cannot
            # produce fresh Telegram messages from an old search.
            for scope_key in tuple(chat_generations):
                chat_generations[scope_key] = next(generation_counter)
            waiting_for_artist.clear()
            chat_results.clear()
            selected_generations.clear()

        if should_stop_workers:
            # Discard pending provider calls; running workers finish their
            # bounded provider operation and then consume a stop marker.
            while True:
                try:
                    worker_queue.get_nowait()
                except queue.Empty:
                    break
                else:
                    worker_queue.task_done()
            for _worker in active_workers:
                worker_queue.put_nowait(None)

        deadline = time.monotonic() + max(0.0, float(wait_timeout))
        current = threading.current_thread()
        for worker in active_workers:
            if worker is not current:
                worker.join(timeout=max(0.0, deadline - time.monotonic()))
        alive = sum(worker.is_alive() for worker in active_workers)
        if alive:
            logger.warning(
                "После ожидания завершения осталось поисковых задач Top-10: %s.",
                alive,
            )
        else:
            logger.info("Все фоновые задачи поиска Top-10 завершены.")
        return alive == 0

    def worker_loop() -> None:
        while True:
            task = worker_queue.get()
            try:
                if task is None:
                    return
                context, target, name = task
                try:
                    context.run(target)
                except Exception:
                    logger.exception(
                        "[MUSIC][ARTIST_POPULAR][WORKER_ERROR] worker=%s",
                        name,
                    )
            finally:
                worker_queue.task_done()

    def start_worker(target, *, name: str) -> bool:
        context = contextvars.copy_context()
        with workers_lock:
            if workers_shutdown:
                return False
            try:
                worker_queue.put_nowait((context, target, name))
            except queue.Full:
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][CAPACITY] queue is full; request rejected"
                )
                return False
        logger.debug("[MUSIC][ARTIST_POPULAR][SUBMITTED] worker=%s", name)
        return True

    def _scope_key(chat_id: int, actor_id: int | None) -> tuple[int, int]:
        valid_actor = (
            isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
        )
        owner_id = actor_id if valid_actor else 0
        return chat_id, owner_id

    def _remove_scope_state(scope_key: tuple[int, int]) -> None:
        waiting_for_artist.discard(scope_key)
        chat_results.pop(scope_key, None)
        chat_generations.pop(scope_key, None)
        selected_generations.pop(scope_key, None)
        chat_last_activity.pop(scope_key, None)

    def _prune_scope_state(now: float) -> None:
        expired = [
            scope_key
            for scope_key, last_activity in chat_last_activity.items()
            if now - last_activity >= POPULAR_STATE_TTL_SECONDS
        ]
        for scope_key in expired:
            _remove_scope_state(scope_key)

        excess = len(chat_last_activity) - MAX_TRACKED_CHATS
        if excess > 0:
            oldest = sorted(
                chat_last_activity,
                key=chat_last_activity.get,
            )[:excess]
            for scope_key in oldest:
                _remove_scope_state(scope_key)

    def _touch_scope(scope_key: tuple[int, int]) -> None:
        now = time.monotonic()
        _prune_scope_state(now)
        chat_last_activity[scope_key] = now
        _prune_scope_state(now)

    def _is_waiting_for_artist(chat_id: int, actor_id: int | None) -> bool:
        if not _valid_actor_id(actor_id):
            return False
        scope_key = _scope_key(chat_id, actor_id)
        with state_lock:
            _prune_scope_state(time.monotonic())
            return scope_key in waiting_for_artist

    def acquire_artist_request(chat_id: int, actor_id: int | None, content_length: int):
        if request_guard is None:
            return None, True, None
        guard_id = (
            actor_id
            if isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
            else abs(chat_id)
        )
        decision = request_guard.try_acquire(
            guard_id,
            content_length=content_length,
            category="music",
            reserve_concurrency=False,
            defer_limit_warning=True,
        )
        if not decision.allowed:
            logger.warning(
                "Поиск Top-10 отклонён RequestGuard. Чат: %s, пользователь: %s, причина: %s.",
                chat_id, guard_id, decision.reason,
            )
            if not getattr(decision, "moderation_handled", False):
                bot.send_message(
                    chat_id,
                    "⛔ ЛИМИТ ЗАПРОСОВ TOP-10 ИСЧЕРПАН. "
                    "Повторить попытку можно после окончания 60-секундного периода.",
                )
            return guard_id, False, None
        return guard_id, True, decision

    def prompt_for_artist(chat_id: int, actor_id: int | None) -> None:
        scope_key = _scope_key(chat_id, actor_id)
        with state_lock:
            _touch_scope(scope_key)
            waiting_for_artist.add(scope_key)
            chat_generations[scope_key] = next(generation_counter)
            chat_results.pop(scope_key, None)
            selected_generations.pop(scope_key, None)
        bot.send_message(
            chat_id,
            "🔥 <b>Чей топ треков показать?</b>\n"
            "Напиши имя исполнителя или название группы — покажу 10 популярных песен.",
            parse_mode="HTML",
        )

    def build_keyboard(scope_key: tuple[int, int]):
        result = chat_results.get(scope_key)
        keyboard = types.InlineKeyboardMarkup(row_width=1)
        if result is None:
            return keyboard

        generation = chat_generations.get(scope_key, 0)
        for index, track in enumerate(result.tracks[:TRACK_LIMIT]):
            duration = ""
            if getattr(track, "duration_seconds", None):
                minutes, seconds = divmod(track.duration_seconds, 60)
                duration = f" · {minutes}:{seconds:02d}"
            label = f"{index + 1}. {track.title}{duration}"
            if len(label) > 48:
                label = label[:45] + "..."
            keyboard.add(
                types.InlineKeyboardButton(
                    label,
                    callback_data=f"artist:track:{generation}:{index}",
                )
            )

        keyboard.row(
            types.InlineKeyboardButton(
                "🔁 Выбрать другого исполнителя",
                callback_data=f"artist:again:{generation}",
            )
        )
        return keyboard

    def render_result(
        chat_id: int,
        scope_key: tuple[int, int],
        message_id: int,
    ) -> None:
        with state_lock:
            result = chat_results.get(scope_key)
            if result is None:
                return
            markup = build_keyboard(scope_key)
            artist_name = html.escape(result.artist)
            text = (
                f"💥 <b>Топ треков · {artist_name}</b>\n"
                "Жми на нужный трек — подберу аудиоверсию."
            )

        try:
            bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=markup,
                parse_mode="HTML",
            )
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                logger.exception(
                    "[MUSIC][ARTIST_POPULAR][RENDER_ERROR] chat=%s",
                    chat_id,
                )

    def load_artist_tracks(
        chat_id: int,
        scope_key: tuple[int, int],
        message_id: int,
        query: str,
        generation: int,
        guard_id: int | None,
    ) -> None:
        def release_guard_once() -> None:
            # Top-10 uses RequestGuard only for request-rate accounting.
            # Its active capacity is owned by the bounded worker pool, so
            # releasing here could decrement another operation's user lease.
            nonlocal guard_id
            guard_id = None

        def worker():
            try:
                result = service.get_popular_tracks(query)
                with state_lock:
                    _prune_scope_state(time.monotonic())
                    if generation != chat_generations.get(scope_key):
                        return
                    _touch_scope(scope_key)
                    chat_results[scope_key] = result
                render_result(chat_id, scope_key, message_id)
            except LookupError as exc:
                with state_lock:
                    if generation != chat_generations.get(scope_key):
                        return
                logger.info(
                    "[MUSIC][ARTIST_POPULAR][NOT_FOUND] chat=%s query_len=%s reason=%s",
                    chat_id,
                    len(query),
                    getattr(exc, "reason", "artist_not_found"),
                )
                try:
                    bot.edit_message_text(
                        "🤷‍♂️ Не нашёл этого артиста или группу.\n"
                        "Проверь написание, нет ли опечатки, или попробуй написать имя на другом языке (например, Lil Peep вместо Лил Пип).",
                        chat_id=chat_id,
                        message_id=message_id,
                    )
                except Exception as edit_exc:
                    if "message is not modified" not in str(edit_exc).lower():
                        logger.exception("Не удалось показать результат поиска артиста.")
            except Exception:
                with state_lock:
                    if generation != chat_generations.get(scope_key):
                        return
                logger.exception(
                    "[MUSIC][ARTIST_POPULAR][ERROR] chat=%s query_len=%s",
                    chat_id,
                    len(query),
                )
                try:
                    bot.edit_message_text(
                        "⚠️ Не получилось загрузить популярные песни. Попробуй ещё раз немного позже.",
                        chat_id=chat_id,
                        message_id=message_id,
                    )
                except Exception as edit_exc:
                    if "message is not modified" not in str(edit_exc).lower():
                        logger.exception("Не удалось показать ошибку поиска артиста.")
            finally:
                release_guard_once()

        try:
            started = start_worker(
                worker,
                name=f"music-artist-popular-{chat_id}-{scope_key[1]}",
            )
            if not started:
                release_guard_once()
                bot.edit_message_text(
                    "⏳ Сейчас не получается загрузить хиты. Попробуй ещё раз немного позже.",
                    chat_id=chat_id,
                    message_id=message_id,
                )
        except Exception:
            release_guard_once()
            raise

    for worker_index in range(MAX_POPULAR_WORKERS):
        worker = threading.Thread(
            target=worker_loop,
            name=f"music-artist-popular-{worker_index + 1}",
            daemon=True,
        )
        try:
            worker.start()
        except Exception:
            logger.exception(
                "[MUSIC][ARTIST_POPULAR][STARTUP_FAILED] worker=%s",
                worker.name,
            )
            workers_shutdown = True
            for _started_worker in workers:
                worker_queue.put_nowait(None)
            for started_worker in workers:
                started_worker.join(timeout=5.0)
            raise
        workers.append(worker)

    @bot.message_handler(func=lambda message: message.text == POPULAR_BUTTON)
    def open_popular_tracks(message):
        chat_id = message.chat.id
        actor_id = getattr(getattr(message, "from_user", None), "id", None)
        if not _valid_actor_id(actor_id):
            bot.reply_to(
                message,
                "Не удалось определить пользователя Telegram. Открой поиск Top-10 от своего аккаунта.",
            )
            return
        # The Top-10 button switches this user's input mode before opening
        # the artist prompt. Other group participants remain untouched.
        if music_pending is not None:
            music_pending.pop((chat_id, actor_id), None)
        user_logger.info(log_incoming(message, "поиск популярных треков исполнителя"))
        prompt_for_artist(chat_id, actor_id)

    @bot.message_handler(
        func=lambda message: bool(
            message.text
            and not message.text.startswith("/")
            and message.text not in SYSTEM_REPLY_BUTTONS
            and message.chat
            and _is_waiting_for_artist(
                message.chat.id,
                getattr(message.from_user, "id", None),
            )
        )
    )
    def receive_artist_name(message):
        chat_id = message.chat.id
        actor_id = getattr(getattr(message, "from_user", None), "id", None)
        if not _valid_actor_id(actor_id):
            return
        scope_key = _scope_key(chat_id, actor_id)
        query = " ".join(message.text.split())
        if not query:
            bot.reply_to(message, "Напиши имя исполнителя текстом.")
            return
        if len(query) > 500:
            bot.reply_to(
                message,
                "Запрос слишком длинный. Максимальная длина — 500 символов.",
            )
            return

        user_logger.info(
            log_incoming(message, "имя исполнителя для поиска Top-10")
        )
        guard_id, allowed, guard_decision = acquire_artist_request(
            chat_id, actor_id, len(query)
        )
        if not allowed:
            return

        with state_lock:
            _prune_scope_state(time.monotonic())
            prompt_is_active = scope_key in waiting_for_artist
            if prompt_is_active:
                waiting_for_artist.discard(scope_key)
                _touch_scope(scope_key)
                generation = chat_generations.get(scope_key, 0)

        if not prompt_is_active:
            # The rate-limit event remains counted, but no workload lease was
            # reserved because Top-10 has its own bounded worker capacity.
            return

        try:
            sent = bot.send_message(
                chat_id,
                f"⏳ Загружаю хиты исполнителя...\n🎤 {query}",
            )
        except Exception:
            logger.exception("Не удалось отправить статус поиска Top-10.")
            return
        if (
            guard_decision is not None
            and guard_decision.limit_warning
            and request_guard is not None
        ):
            request_guard.notify_limit_warning(guard_id, guard_decision)
        load_artist_tracks(
            chat_id,
            scope_key,
            sent.message_id,
            query,
            generation,
            guard_id,
        )

    @bot.callback_query_handler(
        func=lambda call: bool(call.data and call.data.startswith("artist:"))
    )
    def handle_artist_callback(call):
        safe_answer_callback_query(bot, call.id)
        chat_id = call.message.chat.id
        actor_id = getattr(getattr(call, "from_user", None), "id", None)
        if not _valid_actor_id(actor_id):
            return
        scope_key = _scope_key(chat_id, actor_id)
        parts = call.data.split(":")

        if len(parts) == 3 and parts[1] == "again":
            try:
                generation = int(parts[2])
            except ValueError:
                return

            with state_lock:
                _prune_scope_state(time.monotonic())
                owns_prompt = generation == chat_generations.get(scope_key)

            if not owns_prompt:
                bot.send_message(chat_id, "Это меню другого пользователя или оно уже устарело.")
                return

            record_user_callback(call)
            prompt_for_artist(chat_id, actor_id)
            return

        if len(parts) != 4 or parts[1] != "track":
            return

        try:
            generation = int(parts[2])
            index = int(parts[3])
        except ValueError:
            return

        with state_lock:
            _prune_scope_state(time.monotonic())
            if generation != chat_generations.get(scope_key):
                track = None
            elif selected_generations.get(scope_key) == generation:
                # Один список можно выбрать только один раз.
                return
            else:
                result = chat_results.get(scope_key)
                track = (
                    result.tracks[index]
                    if result and 0 <= index < len(result.tracks)
                    else None
                )
                if track is not None:
                    _touch_scope(scope_key)
                    # Блокируем повторные callback ещё до обращения к Telegram.
                    selected_generations[scope_key] = generation

        if track is None:
            bot.send_message(chat_id, "Список уже устарел. Запроси исполнителя ещё раз.")
            return

        record_user_callback(call)

        # Убираем кнопки сразу: повторный тап не должен запускать новый поиск.
        try:
            bot.edit_message_reply_markup(
                chat_id=chat_id,
                message_id=call.message.message_id,
                reply_markup=None,
            )
        except Exception as exc:
            logger.warning(
                "[MUSIC][ARTIST_POPULAR][KEYBOARD_REMOVE_FAILED] chat=%s error=%s",
                chat_id,
                exc,
            )

        query = f"{track.artist} {track.title}".strip()
        execute_music_search(
            chat_id,
            query,
            actor_id=actor_id,
            direct_track={
                "artist": track.artist,
                "title": track.title,
            },
        )

    logger.info("Обработчик популярных треков исполнителя зарегистрирован.")
    return shutdown_workers
