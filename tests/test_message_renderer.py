from types import SimpleNamespace

from presentation.message_renderer import MessageRenderer


class FakeBot:
    def __init__(self):
        self.calls = []

    def send_message(self, chat_id, text, parse_mode=None, reply_markup=None, entities=None):
        message = SimpleNamespace(message_id=len(self.calls) + 1)
        self.calls.append({
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "reply_markup": reply_markup,
            "entities": entities,
            "message": message,
        })
        return message

    def edit_message_text(self, text, *args, **kwargs):
        return True


def test_renderer_sends_plain_menu_with_keyboard():
    bot = FakeBot()
    keyboard = object()

    sent = MessageRenderer(bot).send(
        123,
        "Музыкальное меню",
        reply_markup=keyboard,
        markdown=False,
    )

    assert len(sent) == 1
    assert bot.calls[0]["parse_mode"] is None
    assert bot.calls[0]["reply_markup"] is keyboard


def test_renderer_uses_telegram_entities_for_ai_output():
    bot = FakeBot()

    sent = MessageRenderer(bot).send(123, "Привет, **мир**")

    assert len(sent) == 1
    telegramify = __import__("telegramify_markdown")
    assert callable(getattr(telegramify, "convert", None))
    assert callable(getattr(telegramify, "split_entities", None))
    assert bot.calls[0]["parse_mode"] is None
    assert bot.calls[0]["entities"] is not None
    assert bot.calls[0]["chat_id"] == 123


def test_renderer_logs_successful_delivery_at_info_level(caplog):
    bot = FakeBot()

    with caplog.at_level("INFO", logger="telegram.out"):
        MessageRenderer(bot).send(123, "Привет")

    record = next(record for record in caplog.records if record.name == "telegram.out")
    assert record.levelname == "INFO"
    assert record.getMessage() == "message.delivered | chunk=1/1 message_id=1"


def test_renderer_skips_empty_messages():
    bot = FakeBot()

    assert MessageRenderer(bot).send(123, "  ") == []
    assert bot.calls == []



def test_renderer_keeps_unicode_source_within_single_message_limit():
    bot = FakeBot()

    sent = MessageRenderer(bot).send(123, "😀" * 2001)

    assert len(sent) == 1
    assert len(bot.calls) == 1
    assert sum(call["text"].count("😀") for call in bot.calls) == 2001
    assert len(bot.calls[0]["text"].encode("utf-16-le")) // 2 == 4002


def test_renderer_splits_long_unicode_source_before_markdown_conversion():
    bot = FakeBot()

    sent = MessageRenderer(bot).send(123, "😀" * 2050)

    assert len(sent) >= 2
    assert len(bot.calls) == len(sent)
    assert sum(call["text"].count("😀") for call in bot.calls) == 2050
    assert all(
        len(call["text"].encode("utf-16-le")) // 2 <= 4096
        for call in bot.calls
    )



def test_renderer_propagates_shared_delivery_failure_marker():
    from presentation.telegram_delivery import TelegramDeliveryError

    class FailedDeliveryBot(FakeBot):
        def send_message(self, chat_id, text, parse_mode=None, reply_markup=None, entities=None):
            message = SimpleNamespace(message_id=999)
            message._neurovia_delivery_failed = True
            return message

    bot = FailedDeliveryBot()

    try:
        MessageRenderer(bot).send(123, "Ответ")
    except TelegramDeliveryError:
        pass
    else:
        raise AssertionError("A failed shared delivery must fail the renderer")



def test_renderer_clips_markdown_entities_across_message_boundaries():
    import telegramify_markdown

    assert callable(getattr(telegramify_markdown, "convert", None))
    assert callable(getattr(telegramify_markdown, "split_entities", None))

    bot = FakeBot()
    source = (
        "**" + ("bold " * 1099) + "bold" + "**\n"
        + "[link](https://example.com)\n"
        + "```python\n" + ("print('x')\n" * 100) + "```"
    )

    sent = MessageRenderer(bot).send(123, source)

    assert len(sent) >= 2
    all_entities = [
        entity
        for call in bot.calls
        for entity in (call["entities"] or [])
    ]
    assert any(entity["type"] == "bold" for entity in all_entities)
    assert any(entity["type"] == "text_link" for entity in all_entities)
    assert any(entity["type"] == "pre" for entity in all_entities)
    for call in bot.calls:
        entities = call["entities"] or []
        visible_length = len(call["text"].encode("utf-16-le")) // 2
        assert all(
            entity["offset"] >= 0
            and entity["length"] > 0
            and entity["offset"] + entity["length"] <= visible_length
            for entity in entities
        )

def test_renderer_owns_markdown_parse_fallback_instead_of_shared_delivery_fallback(monkeypatch):
    from presentation import message_renderer
    from presentation.telegram_delivery import DELIVERY_FALLBACK, install_message_safety

    class ParseError(Exception):
        description = "Bad Request: can't parse entities"

    class ParseFailingBot(FakeBot):
        failed_once = False

        def send_message(self, chat_id, text, parse_mode=None, reply_markup=None, entities=None):
            if parse_mode == "MarkdownV2" and not self.failed_once:
                self.failed_once = True
                self.calls.append({
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": parse_mode,
                    "reply_markup": reply_markup,
                    "entities": entities,
                })
                raise ParseError(ParseError.description)
            return super().send_message(
                chat_id, text, parse_mode=parse_mode,
                reply_markup=reply_markup, entities=entities,
            )

    monkeypatch.setattr(message_renderer, "ApiTelegramException", ParseError)
    bot = ParseFailingBot()
    install_message_safety(bot)
    renderer = MessageRenderer(bot)
    # Isolate the Telegram parse-error fallback from markdown conversion.
    monkeypatch.setattr(
        renderer,
        "_render_chunks",
        lambda _text, _markdown: [("**Ответ**", None, "MarkdownV2")],
    )

    sent = renderer.send(123, "**Ответ**")

    assert len(sent) == 1
    assert len(bot.calls) == 2
    assert bot.calls[0]["parse_mode"] == "MarkdownV2"
    assert bot.calls[1]["parse_mode"] is None
    assert bot.calls[1]["text"] != DELIVERY_FALLBACK
    assert bot.calls[1]["text"] == "Ответ"




def test_entity_safe_breaks_use_real_newlines_and_tabs():
    text = "abcd\nxy z"
    result = MessageRenderer._insert_entity_safe_breaks(
        text,
        entities=[],
        limit=260,
    )
    assert result == text

    tabbed = "abcd\tz"
    result = MessageRenderer._insert_entity_safe_breaks(
        tabbed,
        entities=[],
        limit=260,
    )
    assert result == "abcd\nz"
    assert len(result.encode("utf-16-le")) // 2 == len(
        tabbed.encode("utf-16-le")
    ) // 2


def test_renderer_markdown_failure_falls_back_to_readable_plain_text(monkeypatch):
    from presentation import message_renderer

    def fail_conversion(_text):
        raise RuntimeError("converter failed")

    monkeypatch.setattr(message_renderer.telegramify_markdown, "convert", fail_conversion)
    bot = FakeBot()

    MessageRenderer(bot).send(
        123,
        "**Важный текст** и [ссылка](https://example.com)",
    )

    assert len(bot.calls) == 1
    assert bot.calls[0]["parse_mode"] is None
    assert bot.calls[0]["text"] == "Важный текст и ссылка"
    assert "**" not in bot.calls[0]["text"]
    assert "[ссылка]" not in bot.calls[0]["text"]



def test_markdown_fallback_preserves_python_identifiers_and_math():
    source = (
        "Пример кода:\n"
        "```python\n"
        "class Example:\n"
        "    def __init__(self):\n"
        "        return 2 * 3 * 4\n"
        "\n"
        'if __name__ == "__main__":\n'
        "    Example()\n"
        "```\n"
        "Итог: **готово**"
    )
    rendered = MessageRenderer._markdown_to_plain_text(source)
    assert "def __init__(self):" in rendered
    assert 'if __name__ == "__main__":' in rendered
    assert "return 2 * 3 * 4" in rendered
    assert "Итог: готово" in rendered
    assert "```" not in rendered
