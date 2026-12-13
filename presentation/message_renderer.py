"""Consistent Telegram message formatting and delivery."""

import logging
import re

import telegramify_markdown
from telebot.apihelper import ApiTelegramException

from presentation.telegram_delivery import TelegramDeliveryError, split_plain_text


logger = logging.getLogger("telegram.out")


class MessageRenderer:
    """Render Markdown safely and deliver messages in Telegram-sized chunks."""

    def __init__(self, bot, max_length: int = 4096):
        if max_length <= 0:
            raise ValueError("max_length must be positive")
        self.bot = bot
        self.max_length = min(max_length, 4096)

    @staticmethod
    def _insert_entity_safe_breaks(text: str, entities, limit: int) -> str:
        """Turn nearby spaces into newlines so entity-aware splitting can clip them."""
        protected_ranges = []
        for entity in entities or []:
            entity_type = str(getattr(entity, "type", ""))
            if entity_type in {"code", "pre"}:
                start = int(getattr(entity, "offset", 0))
                end = start + int(getattr(entity, "length", 0))
                protected_ranges.append((start, end))

        output = []
        offset = 0
        current_length = 0
        for char in text:
            char_length = 2 if ord(char) > 0xFFFF else 1
            inside_code = any(
                start <= offset < end for start, end in protected_ranges
            )
            if char == "\n":
                output.append(char)
                current_length = 0
            elif (
                char in {" ", "\t"}
                and current_length >= limit - 256
                and not inside_code
            ):
                # Space and tab are each one UTF-16 unit, as is a newline,
                # so replacing either one preserves Telegram entity offsets.
                output.append("\n")
                current_length = 0
            else:
                output.append(char)
                current_length += char_length
            offset += char_length

        return "".join(output)

    @staticmethod
    def _markdown_to_plain_text(text: str) -> str:
        """Remove Markdown control syntax while preserving code and plain text."""
        code_blocks = []

        def preserve_fenced_code(match):
            code_blocks.append(match.group(2))
            return f"\x00NEUROVIA_CODE_{len(code_blocks) - 1}\x00"

        text = re.sub(
            r"(?ms)^[ ]{0,3}(`{3,}|~{3,})[^\r\n]*\r?\n(.*?)^[ ]{0,3}\1[ \t]*$",
            preserve_fenced_code,
            text,
        )
        text = re.sub(r"(?m)^[ ]{0,3}(`{3,}|~{3,})[^\r\n]*\r?\n", "", text)
        text = re.sub(r"(?m)^[ ]{0,3}(`{3,}|~{3,})[ ]*$", "", text)
        text = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", text)
        text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1", text)
        text = re.sub(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+", "", text)
        text = re.sub(r"(?m)^[ \t]*>[ \t]?", "", text)
        text = re.sub(r"(?m)^[ \t]*[-_=*]{3,}[ \t]*$", "", text)
        text = re.sub(r"(\*\*|~~|`{1,2})([^\r\n]*?)\1", r"\2", text)
        text = re.sub(
            r"(?<!\w)__(?!_)([^_\r\n]+?)(?<!_)__(?!\w)",
            r"\1",
            text,
        )
        text = re.sub(
            r"(?<!\w)\*([^\s*][^*\r\n]*?)\*(?!\w)",
            r"\1",
            text,
        )
        text = re.sub(
            r"(?<!\w)_([^\s_][^_\r\n]*?)_(?!\w)",
            r"\1",
            text,
        )
        text = re.sub(r"\\([\\`*_{}\[\]()#+\-.!|>])", r"\1", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        for index, code in enumerate(code_blocks):
            text = text.replace(f"\x00NEUROVIA_CODE_{index}\x00", code)
        return text.strip()

    def _render_chunks(self, text: str, markdown: bool):
        """Return text chunks plus per-chunk Telegram entities when supported."""
        if not markdown:
            return [
                (chunk, None, None)
                for chunk in split_plain_text(text, self.max_length)
            ]

        converter = getattr(telegramify_markdown, "convert", None)
        splitter = getattr(telegramify_markdown, "split_entities", None)
        if callable(converter) and callable(splitter):
            rendered_text, entities = converter(text)
            rendered_text = self._insert_entity_safe_breaks(
                rendered_text,
                entities,
                self.max_length,
            )
            parts = splitter(
                rendered_text,
                entities or [],
                max_utf16_len=self.max_length,
            )
            chunks = []
            for chunk_text, chunk_entities in parts:
                if len(chunk_text.encode("utf-16-le")) // 2 > self.max_length:
                    # A single unbreakable run may not have a safe entity
                    # boundary. Preserve every character and prefer plain text
                    # over sending an invalid or malformed entity payload.
                    chunks.extend(
                        (part, None, None)
                        for part in split_plain_text(chunk_text, self.max_length)
                    )
                else:
                    chunks.append(
                        (
                            chunk_text,
                            [entity.to_dict() for entity in chunk_entities],
                            None,
                        )
                    )
            return chunks

        # Compatibility for older telegramify-markdown releases that expose
        # only markdownify(). Keep the source conservatively bounded because
        # MarkdownV2 escaping can expand the outgoing payload.
        source_limit = min(self.max_length, 2000)
        return [
            (str(telegramify_markdown.markdownify(chunk)), None, "MarkdownV2")
            for chunk in split_plain_text(text, source_limit)
        ]

    def send(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup=None,
        markdown: bool = True,
    ) -> list:
        """Render and send a message, splitting it into Telegram-safe chunks."""
        if not isinstance(text, str) or not text.strip():
            return []

        try:
            chunks = self._render_chunks(text, markdown)
        except Exception:
            if not markdown:
                raise
            logger.warning(
                "formatting.fallback | reason=markdown_conversion_failed",
                exc_info=True,
            )
            plain_text = self._markdown_to_plain_text(text)
            chunks = [
                (chunk, None, None)
                for chunk in split_plain_text(
                    plain_text,
                    min(self.max_length, 2000),
                )
            ]

        chunks = [
            chunk for chunk in chunks
            if isinstance(chunk[0], str) and chunk[0].strip()
        ]
        sent_messages = []
        total = len(chunks)

        for index, (chunk_text, entities, parse_mode) in enumerate(chunks, start=1):
            markup = reply_markup if index == total else None
            try:
                send_kwargs = {
                    "parse_mode": parse_mode,
                    "reply_markup": markup,
                }
                if (
                    parse_mode == "MarkdownV2"
                    and getattr(self.bot, "_neurovia_message_safety_installed", False)
                ):
                    # Let this renderer retry a Telegram Markdown parse error
                    # as plain text instead of the shared delivery fallback.
                    send_kwargs["_neurovia_skip_fallback"] = True
                if entities is not None:
                    send_kwargs["entities"] = entities
                sent = self.bot.send_message(chat_id, chunk_text, **send_kwargs)
                if sent is None or getattr(sent, "_neurovia_delivery_failed", False):
                    raise TelegramDeliveryError("Telegram message delivery failed")
            except ApiTelegramException as exc:
                description = str(getattr(exc, "description", exc)).casefold()
                is_parse_error = (
                    parse_mode == "MarkdownV2"
                    and "parse" in description
                    and "entit" in description
                )
                if not is_parse_error:
                    raise

                logger.warning(
                    "delivery.markdown_fallback | reason=telegram_parse_error chunk=%s/%s",
                    index,
                    total,
                )
                plain_text = self._markdown_to_plain_text(chunk_text)
                sent = self.bot.send_message(
                    chat_id,
                    plain_text,
                    reply_markup=markup,
                )
                if sent is None or getattr(sent, "_neurovia_delivery_failed", False):
                    raise TelegramDeliveryError("Telegram message delivery failed")

            sent_messages.append(sent)
            logger.info(
                "message.delivered | chunk=%s/%s message_id=%s",
                index,
                total,
                sent.message_id,
            )

        return sent_messages
