"""Shared Telegram text delivery safeguards for every Neurovia bot instance."""

from __future__ import annotations

import html
import logging
import time
import unicodedata
from html.parser import HTMLParser

from core.request_context import chat_id_var, message_id_var, user_id_var

logger = logging.getLogger("telegram.out")
user_logger = logging.getLogger("neurovia.user")

MAX_MESSAGE_LENGTH = 4096
TELEGRAM_429_MAX_RETRIES = 3
TELEGRAM_CHUNK_DELAY_SECONDS = 0.15
DELIVERY_FALLBACK = "Не получилось отправить ответ. Попробуй попросить меня повторить."


def _delivery_error_kind(exc: BaseException) -> str:
    """Classify transport failures without exposing exception messages or tracebacks."""
    pending = [exc]
    visited: set[int] = set()
    names = []
    messages = []

    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        names.append(type(current).__name__.casefold())
        messages.append(str(current).casefold())
        cause = current.__cause__
        context = current.__context__
        if cause is not None:
            pending.append(cause)
        if context is not None:
            pending.append(context)

    combined_names = " ".join(names)
    combined_messages = " ".join(messages)
    if "timeout" in combined_names or "timed out" in combined_messages:
        return "network_timeout"
    if any(
        marker in combined_names
        for marker in ("connectionerror", "connectionreset", "proxyerror", "sslerror")
    ):
        return "network_connection"
    if "apihelperexception" in combined_names or "telebot" in combined_names:
        return "telegram_api"
    return "delivery_error"


def _telegram_retry_after(exc: Exception) -> float | None:
    """Extract Telegram's retry_after value from a 429 API response."""
    if getattr(exc, "error_code", None) != 429:
        return None
    result = getattr(exc, "result_json", None)
    parameters = result.get("parameters") if isinstance(result, dict) else None
    retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
    try:
        delay = float(retry_after)
    except (TypeError, ValueError):
        return 1.0
    return max(0.1, delay)


def _send_with_rate_limit_retry(send, *args, **kwargs):
    """Retry only Telegram 429 responses; never replay ambiguous transport failures."""
    for attempt in range(TELEGRAM_429_MAX_RETRIES + 1):
        try:
            return send(*args, **kwargs)
        except Exception as exc:
            retry_after = _telegram_retry_after(exc)
            if retry_after is None or attempt >= TELEGRAM_429_MAX_RETRIES:
                raise
            logger.warning(
                "telegram.delivery.rate_limited | retry=%s/%s retry_after=%.1f",
                attempt + 1,
                TELEGRAM_429_MAX_RETRIES,
                retry_after,
            )
            time.sleep(retry_after)


class TelegramDeliveryError(RuntimeError):
    """A Telegram delivery failed after the user-facing fallback was attempted."""


def safe_answer_callback_query(
    bot,
    callback_id: str,
    text: str | None = None,
    *,
    show_alert: bool = False,
    **kwargs,
) -> bool:
    """Answer a Telegram callback without letting expired queries abort handlers."""
    try:
        answer_kwargs = dict(kwargs)
        answer_kwargs["show_alert"] = show_alert
        if text is not None:
            answer_kwargs["text"] = text
        bot.answer_callback_query(callback_id, **answer_kwargs)
        return True
    except Exception as exc:
        description = str(getattr(exc, "description", exc)).casefold()
        expired_query = any(
            marker in description
            for marker in (
                "query is too old",
                "response timeout expired",
                "query id is invalid",
                "query_id_invalid",
                "query id is too old",
            )
        )
        if expired_query:
            logger.debug(
                "telegram.callback.answer_skipped | reason=expired_or_invalid_query"
            )
        else:
            logger.warning(
                "telegram.callback.answer_failed | error_type=%s | error_kind=%s",
                type(exc).__name__,
                _delivery_error_kind(exc),
            )
        return False


def _is_grapheme_extension(char: str) -> bool:
    codepoint = ord(char)
    return (
        bool(unicodedata.combining(char))
        or unicodedata.category(char) in {"Mn", "Mc", "Me"}
        or 0xFE00 <= codepoint <= 0xFE0F
        or 0x1F3FB <= codepoint <= 0x1F3FF
        or 0xE0100 <= codepoint <= 0xE01EF
    )


def _graphemes(value: str):
    """Yield practical Unicode grapheme clusters without splitting emoji sequences."""
    cluster = ""
    join_next = False
    regional_count = 0

    for char in value:
        codepoint = ord(char)
        is_regional = 0x1F1E6 <= codepoint <= 0x1F1FF
        if not cluster:
            cluster = char
            regional_count = 1 if is_regional else 0
        elif _is_grapheme_extension(char) or join_next or char == "\u200d":
            cluster += char
            if is_regional:
                regional_count += 1
        elif is_regional and regional_count == 1:
            cluster += char
            regional_count = 2
        else:
            yield cluster
            cluster = char
            regional_count = 1 if is_regional else 0

        join_next = char == "\u200d"

    if cluster:
        yield cluster


def _units(value: str) -> int:
    """Count UTF-16 code units, the unit used by Telegram entity offsets."""
    return len(value.encode("utf-16-le")) // 2


def split_plain_text(text: str, limit: int = MAX_MESSAGE_LENGTH) -> list[str]:
    """Split at whitespace where possible and never split a grapheme cluster."""
    if _units(text) <= limit:
        return [text]

    clusters = list(_graphemes(text))
    result = []
    start = 0

    while start < len(clusters):
        end = start
        length = 0
        last_boundary = None

        while end < len(clusters):
            cluster_length = _units(clusters[end])
            if length + cluster_length > limit:
                break
            length += cluster_length
            if clusters[end].isspace():
                last_boundary = end + 1
            end += 1

        if end == start:
            raise ValueError("A single Unicode grapheme exceeds Telegram's message limit")

        split_at = last_boundary if last_boundary and last_boundary > start else end
        result.append("".join(clusters[start:split_at]))
        start = split_at

    return [part for part in result if part]


class _HTMLTokens(HTMLParser):
    """Tokenize HTML while retaining source tags and decoded visible text."""

    _VOID_TAGS = {"br", "hr"}

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.tokens = []

    def handle_starttag(self, tag, attrs):
        self.tokens.append(("start", self.get_starttag_text(), "", tag))

    def handle_startendtag(self, tag, attrs):
        self.tokens.append(("raw", self.get_starttag_text(), "", None))

    def handle_endtag(self, tag):
        self.tokens.append(("end", f"</{tag}>", "", tag))

    def handle_data(self, data):
        self.tokens.append(("data", data, data, None))

    def handle_entityref(self, name):
        raw = f"&{name};"
        self.tokens.append(("data", raw, html.unescape(raw), None))

    def handle_charref(self, name):
        raw = f"&#{name};"
        self.tokens.append(("data", raw, html.unescape(raw), None))

    def handle_comment(self, data):
        self.tokens.append(("raw", f"<!--{data}-->", "", None))


def _split_html(text: str, limit: int = MAX_MESSAGE_LENGTH) -> list[str]:
    """Split HTML into independently balanced messages without breaking entities."""
    if not text:
        return [text]
    parser = _HTMLTokens()
    parser.feed(text)
    parser.close()

    chunks = []
    current = ""
    visible_units = 0
    active_tags = []

    def close_tags():
        return "".join(f"</{tag}>" for tag, _opening in reversed(active_tags))

    def reopen_tags():
        return "".join(opening for _tag, opening in active_tags)

    def flush():
        nonlocal current, visible_units
        if current:
            chunks.append(current + close_tags())
        current = reopen_tags()
        visible_units = 0

    for kind, raw, visible, tag in parser.tokens:
        if kind == "start":
            current += raw
            if tag not in _HTMLTokens._VOID_TAGS:
                active_tags.append((tag, raw))
        elif kind == "end":
            current += raw
            for index in range(len(active_tags) - 1, -1, -1):
                if active_tags[index][0] == tag:
                    del active_tags[index:]
                    break
        elif kind == "raw":
            current += raw
        else:
            visible_clusters = list(_graphemes(visible))
            if len(visible_clusters) <= 1:
                pieces = [(raw, visible)]
            else:
                # Entity references are atomic; ordinary text can be split by cluster.
                pieces = [(cluster, cluster) for cluster in visible_clusters]
            for raw_piece, visible_piece in pieces:
                piece_units = _units(visible_piece)
                if visible_units + piece_units > limit and visible_units:
                    flush()
                if piece_units > limit:
                    raise ValueError("A single HTML entity exceeds Telegram's message limit")
                current += raw_piece
                visible_units += piece_units
                # Prefer a nearby word boundary before the hard ceiling. If a
                # single word is longer than the remaining space, the hard
                # limit above still protects the Telegram request.
                if visible_piece.isspace() and visible_units >= limit - 256:
                    flush()

    if current:
        chunks.append(current + close_tags())

    return [chunk for chunk in chunks if chunk]


def _split_for_parse_mode(text: str, parse_mode: str | None) -> list[str]:
    if parse_mode and parse_mode.casefold() == "html":
        return _split_html(text)
    if parse_mode and parse_mode.casefold() in {"markdown", "markdownv2"}:
        # MessageRenderer bounds Markdown source before conversion. Arbitrary
        # Markdown cannot be split safely without changing entity semantics.
        if _units(text) > MAX_MESSAGE_LENGTH:
            raise ValueError("Oversized Markdown text must be split before formatting")
        return [text]
    return split_plain_text(text)


def _record_delivery_error(chat_id) -> None:
    resolved_chat = chat_id if chat_id is not None else chat_id_var.get()
    user_logger.error(
        "ERROR | chat=%s | user_id=%s | event=outgoing_delivery_failed",
        resolved_chat if resolved_chat is not None else "-",
        user_id_var.get(),
    )


def install_message_safety(bot) -> None:
    """Install one shared safeguard on a TeleBot instance; safe to call once."""
    if getattr(bot, "_neurovia_message_safety_installed", None) is True:
        return

    original_send = bot.send_message
    original_edit = bot.edit_message_text

    def deliver_fallback(chat_id):
        try:
            fallback_message = original_send(chat_id, DELIVERY_FALLBACK)
            try:
                fallback_message._neurovia_delivery_failed = True
            except Exception:
                pass
            return fallback_message
        except Exception as exc:
            logger.error(
                "telegram.delivery.fallback_failed | chat=%s | error_type=%s | error_kind=%s",
                chat_id,
                type(exc).__name__,
                _delivery_error_kind(exc),
            )
            return None

    def safe_send(chat_id, text, *args, **kwargs):
        skip_fallback = bool(kwargs.pop("_neurovia_skip_fallback", False))
        # A message ID is never a valid destination chat ID. Catch this exact
        # callback/update mix-up at the delivery boundary. Keep the event compact;
        # full stack output can expose source lines and request-local details.
        current_message_id = message_id_var.get()
        current_chat_id = chat_id_var.get()
        if (
            current_message_id != "-"
            and current_chat_id != "-"
            and str(chat_id) == current_message_id
            and str(chat_id) != current_chat_id
        ):
            logger.error(
                "telegram.delivery.message_id_used_as_chat_id | supplied=%s "
                "message_id=%s corrected_chat=%s",
                chat_id,
                current_message_id,
                current_chat_id,
            )
            chat_id = (
                int(current_chat_id)
                if current_chat_id.lstrip("-").isdigit()
                else current_chat_id
            )

        if not isinstance(text, str):
            return original_send(chat_id, text, *args, **kwargs)

        parse_mode = kwargs.get("parse_mode")
        if parse_mode is None and args:
            parse_mode = args[0]
        try:
            chunks = _split_for_parse_mode(text, parse_mode)
            entities = kwargs.get("entities")
            if entities is None and len(args) > 1:
                entities = args[1]
            if len(chunks) > 1 and entities:
                raise ValueError("Telegram entities cannot be reused across split messages")
            if len(chunks) == 1:
                return _send_with_rate_limit_retry(
                    original_send, chat_id, chunks[0], *args, **kwargs
                )

            first_message = None
            for index, chunk in enumerate(chunks):
                chunk_kwargs = dict(kwargs)
                is_last = index == len(chunks) - 1
                if not is_last:
                    chunk_kwargs["reply_markup"] = None
                if index:
                    time.sleep(TELEGRAM_CHUNK_DELAY_SECONDS)
                    chunk_kwargs.pop("reply_parameters", None)
                    chunk_kwargs.pop("reply_to_message_id", None)
                sent = _send_with_rate_limit_retry(
                    original_send, chat_id, chunk, *args, **chunk_kwargs
                )
                if first_message is None:
                    first_message = sent
            return first_message
        except Exception as exc:
            description = str(getattr(exc, "description", exc)).casefold()
            is_markdown_parse_error = (
                parse_mode == "MarkdownV2"
                and "parse" in description
                and "entit" in description
            )
            if skip_fallback and is_markdown_parse_error:
                raise
            logger.error(
                "telegram.delivery.send_failed | chat=%s | text_length=%s "
                "| error_type=%s | error_kind=%s",
                chat_id,
                len(text),
                type(exc).__name__,
                _delivery_error_kind(exc),
            )
            _record_delivery_error(chat_id)
            return deliver_fallback(chat_id)

    def safe_edit(text, *args, **kwargs):
        chat_id = kwargs.get("chat_id")
        if chat_id is None and args:
            chat_id = args[0]
        if not isinstance(text, str):
            return original_edit(text, *args, **kwargs)

        parse_mode = kwargs.get("parse_mode")
        if parse_mode is None and len(args) > 3:
            parse_mode = args[3]
        try:
            chunks = _split_for_parse_mode(text, parse_mode)
            entities = kwargs.get("entities")
            if entities is None and len(args) > 4:
                entities = args[4]
            if len(chunks) > 1 and entities:
                raise ValueError("Telegram entities cannot be reused across split edits")
            if len(chunks) == 1:
                return original_edit(text, *args, **kwargs)

            edit_kwargs = dict(kwargs)
            markup = edit_kwargs.pop("reply_markup", None)
            edited = original_edit(chunks[0], *args, reply_markup=None, **edit_kwargs)
            for index, chunk in enumerate(chunks[1:], start=1):
                send_kwargs = {"parse_mode": parse_mode}
                if index == len(chunks) - 1:
                    send_kwargs["reply_markup"] = markup
                original_send(chat_id, chunk, **send_kwargs)
            return edited
        except Exception as exc:
            description = str(getattr(exc, "description", exc)).casefold()
            if "message is not modified" in description:
                logger.debug(
                    "telegram.delivery.edit_skipped | reason=message_not_modified chat=%s",
                    chat_id,
                )
                return False

            logger.error(
                "telegram.delivery.edit_failed | chat=%s | text_length=%s "
                "| error_type=%s | error_kind=%s",
                chat_id,
                len(text),
                type(exc).__name__,
                _delivery_error_kind(exc),
            )
            _record_delivery_error(chat_id)
            fallback_message = deliver_fallback(chat_id)
            return fallback_message if chat_id is not None else False

    bot.send_message = safe_send
    bot.edit_message_text = safe_edit
    bot._neurovia_message_safety_installed = True
