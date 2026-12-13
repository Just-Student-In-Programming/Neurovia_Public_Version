"""Передаёт контекст корреляции между обработчиками Telegram и фоновыми задачами."""

import contextvars
import logging
import re
import threading
import time
import uuid

from contextlib import contextmanager
from functools import wraps

from core.telegram_identity import get_bot_identity


trace_id_var = contextvars.ContextVar("neurovia_trace_id", default="-")
chat_id_var = contextvars.ContextVar("neurovia_chat_id", default="-")
message_id_var = contextvars.ContextVar("neurovia_message_id", default="-")
user_id_var = contextvars.ContextVar("neurovia_user_id", default="-")
session_id_var = contextvars.ContextVar("neurovia_session_id", default="-")
request_started_var = contextvars.ContextVar("neurovia_request_started", default=None)
request_rejected_var = contextvars.ContextVar("neurovia_request_rejected", default=False)
deferred_actions_var = contextvars.ContextVar("neurovia_deferred_actions", default=None)

_update_admission_handler = None
_update_pre_admission_handler = None

_COMMAND_ADDRESS_RE = re.compile(r"^/[A-Za-z0-9_]+@([A-Za-z0-9_]+)(?:\s|$)")


def set_update_admission_handler(handler) -> None:
    """Устанавливает общую проверку допуска, выполняемую перед обработчиком обновления."""
    global _update_admission_handler
    if handler is not None and not callable(handler):
        raise TypeError("update admission handler must be callable")
    _update_admission_handler = handler


def set_update_pre_admission_handler(handler) -> None:
    """Устанавливает фильтр, выполняемый до подписки, модерации и рейт-лимитов."""
    global _update_pre_admission_handler
    if handler is not None and not callable(handler):
        raise TypeError("update pre-admission handler must be callable")
    _update_pre_admission_handler = handler


def _is_command_addressed_to_another_bot(update) -> bool:
    """Определяет команды сообщений, явно адресованные другому Telegram-боту."""
    if hasattr(update, "data") or getattr(update, "callback_query", None) is not None:
        return False
    text = _get_update_value(update, "text")
    if not isinstance(text, str):
        return False
    match = _COMMAND_ADDRESS_RE.match(text)
    if match is None:
        return False

    identity = get_bot_identity()
    username = identity.username if identity is not None else None
    if not username:
        return False

    target_username = match.group(1)
    return target_username.casefold() != username.casefold()


class RequestContextFilter(logging.Filter):
    """Добавляет идентификаторы запроса; форматтеры выбирают нужные поля для вывода."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Добавляет идентификаторы активного запроса в запись лога."""
        record.trace_id = trace_id_var.get()
        record.chat_id = chat_id_var.get()
        record.user_id = user_id_var.get()
        record.session_id = session_id_var.get()
        return True


def _get_update_value(update, name: str):
    value = getattr(update, name, None)
    if value is not None:
        return value
    for nested_name in ("message", "edited_message", "callback_query"):
        nested = getattr(update, nested_name, None)
        if nested is None:
            continue
        value = getattr(nested, name, None)
        if value is not None:
            return value
    callback = getattr(update, "callback_query", None)
    callback_message = getattr(callback, "message", None)
    if callback_message is not None:
        return getattr(callback_message, name, None)
    return None


@contextmanager
def request_context(update):
    """Создаёт изолированный контекст корреляции для одного вызова обработчика Telegram."""
    # Несколько декораторов TeleBot могут обернуть один обработчик повторно.
    if trace_id_var.get() != "-":
        yield
        return

    chat = _get_update_value(update, "chat")
    user = _get_update_value(update, "from_user")
    tokens = (
        trace_id_var.set(uuid.uuid4().hex[:8]),
        chat_id_var.set(str(getattr(chat, "id", "-"))),
        message_id_var.set(str(_get_update_value(update, "message_id") or "-")),
        user_id_var.set(str(getattr(user, "id", "-"))),
        session_id_var.set("-"),
        request_started_var.set(time.perf_counter()),
        request_rejected_var.set(False),
        deferred_actions_var.set([]),
    )
    try:
        yield
    finally:
        deferred_actions_var.reset(tokens[7])
        request_rejected_var.reset(tokens[6])
        request_started_var.reset(tokens[5])
        session_id_var.reset(tokens[4])
        user_id_var.reset(tokens[3])
        message_id_var.reset(tokens[2])
        chat_id_var.reset(tokens[1])
        trace_id_var.reset(tokens[0])


def get_request_started_at() -> float | None:
    """Возвращает монотонное время начала обработки текущего обновления Telegram."""
    return request_started_var.get()


def mark_request_rejected() -> None:
    """Отключает входной лог для сообщения после отклонения запроса."""
    if trace_id_var.get() != "-":
        request_rejected_var.set(True)


def defer_until_after_handler(action, *, preserve_on_rejection: bool = False) -> None:
    """Откладывает уведомление до завершения обработчика с политикой для отказа."""
    actions = deferred_actions_var.get()
    if actions is None:
        action()
        return
    actions.append((action, preserve_on_rejection))


def flush_deferred_actions() -> None:
    """Отправляет уведомления, накопленные при проверке допуска, после обработчика."""
    actions = deferred_actions_var.get()
    if not actions:
        return
    pending, actions[:] = list(actions), []
    for entry in pending:
        action = entry[0] if isinstance(entry, tuple) else entry
        try:
            action()
        except Exception:
            logging.getLogger("telegram.admission").exception(
                "deferred_action.failed"
            )


def discard_deferred_actions(*, preserve_on_rejection: bool = False) -> None:
    """Удаляет отложенные уведомления, сохраняя явно разрешённые при отказе."""
    actions = deferred_actions_var.get()
    if actions is None:
        return
    if not preserve_on_rejection:
        actions.clear()
        return
    actions[:] = [
        entry
        for entry in actions
        if isinstance(entry, tuple) and len(entry) == 2 and entry[1]
    ]


def set_session_id(session_id: str | int | None) -> None:
    """Связывает последующие события активного запроса с длительной пользовательской сессией."""
    # Не переносим идентификатор сессии в посторонние задачи и тесты вне контекста запроса.
    if trace_id_var.get() == "-":
        return
    session_id_var.set(str(session_id) if session_id is not None else "-")


def start_context_thread(
    target,
    *,
    name: str,
    args: tuple = (),
    kwargs: dict | None = None,
    daemon: bool = True,
) -> threading.Thread:
    """Запускает поток со снимком contextvars вызывающего потока."""
    context = contextvars.copy_context()
    thread = threading.Thread(
        target=context.run,
        args=(target, *args),
        kwargs=kwargs or {},
        daemon=daemon,
        name=name,
    )
    thread.start()
    return thread


def wrap_bot_handler_registration(bot) -> None:
    """Оборачивает обработчики, чтобы контекст создавался внутри рабочих потоков TeleBot."""
    for method_name in (
        "message_handler",
        "callback_query_handler",
        "my_chat_member_handler",
    ):
        original = getattr(bot, method_name, None)
        if not callable(original):
            continue

        def make_registration(original_method):
            def register(*args, **kwargs):
                decorator = original_method(*args, **kwargs)

                def decorate(callback):
                    @wraps(callback)
                    def contextual_callback(update, *callback_args, **callback_kwargs):
                        is_new_context = trace_id_var.get() == "-"
                        with request_context(update):
                            if is_new_context:
                                preview = _get_update_preview(update)
                                input_text = (
                                    _get_update_value(update, "text")
                                    or _get_update_value(update, "caption")
                                )
                                input_len = (
                                    len(input_text)
                                    if isinstance(input_text, str)
                                    else 0
                                )
                                logging.getLogger("telegram.in").info(
                                    "update.received | type=%s %s input_len=%s",
                                    type(update).__name__,
                                    preview[:240],
                                    input_len,
                                )
                                try:
                                    if _is_command_addressed_to_another_bot(update):
                                        logging.getLogger("telegram.admission").debug(
                                            "update.ignored_other_bot_command | command=%s",
                                            str(_get_update_value(update, "text")).split(
                                                maxsplit=1
                                            )[0][:64],
                                        )
                                        discard_deferred_actions()
                                        return None
                                    if (
                                        _update_pre_admission_handler is not None
                                        and not _update_pre_admission_handler(update)
                                    ):
                                        discard_deferred_actions()
                                        return None
                                    if (
                                        _update_admission_handler is not None
                                        and not _update_admission_handler(update)
                                    ):
                                        discard_deferred_actions(
                                            preserve_on_rejection=True
                                        )
                                        flush_deferred_actions()
                                        return None
                                except Exception:
                                    logging.getLogger("telegram.admission").exception(
                                        "update.pre_admission_failed | update_type=%s",
                                        type(update).__name__,
                                    )
                                    return None
                            try:
                                if is_new_context:
                                    logging.getLogger("telegram.in").info(
                                        "handler.started | handler=%s",
                                        getattr(
                                            callback,
                                            "__qualname__",
                                            callback.__class__.__name__,
                                        ),
                                    )
                                result = callback(
                                    update,
                                    *callback_args,
                                    **callback_kwargs,
                                )
                                if is_new_context and not request_rejected_var.get():
                                    logging.getLogger("telegram.in").info(
                                        "update.dispatched | handler=%s",
                                        getattr(
                                            callback,
                                            "__qualname__",
                                            callback.__class__.__name__,
                                        ),
                                    )
                                # Предупреждения о допуске отправляются только после
                                # успешного завершения обработчика.
                                if is_new_context:
                                    if request_rejected_var.get():
                                        discard_deferred_actions(
                                            preserve_on_rejection=True
                                        )
                                    flush_deferred_actions()
                                if is_new_context and not request_rejected_var.get():
                                    logging.getLogger("telegram.in").info(
                                        "handler.completed | handler=%s",
                                        getattr(
                                            callback,
                                            "__qualname__",
                                            callback.__class__.__name__,
                                        ),
                                    )
                                return result
                            except Exception:
                                logging.getLogger("telegram.handler").exception(
                                    "handler.failed | handler=%s update_type=%s",
                                    getattr(callback, "__qualname__", callback.__class__.__name__),
                                    type(update).__name__,
                                )
                                raise

                    return decorator(contextual_callback)

                return decorate

            return register

        setattr(bot, method_name, make_registration(original))


def _get_update_preview(update) -> str:
    """Возвращает безопасное описание события без записи текста пользователя в лог."""
    if hasattr(update, "content_type"):
        text = getattr(update, "text", None) or getattr(update, "caption", None)
        if isinstance(text, str) and text.startswith("/"):
            return text.split(maxsplit=1)[0][:64]
        return f"content_type={getattr(update, 'content_type', 'unknown')}"

    for candidate_name in ("message", "edited_message"):
        message = getattr(update, candidate_name, None)
        if message is None:
            continue
        text = getattr(message, "text", None) or getattr(message, "caption", None)
        if isinstance(text, str) and text.startswith("/"):
            return text.split(maxsplit=1)[0][:64]
        content_type = getattr(message, "content_type", None)
        return f"content_type={content_type or 'unknown'}"

    callback = getattr(update, "callback_query", None)
    if callback is not None:
        return "callback_query"
    return type(update).__name__
