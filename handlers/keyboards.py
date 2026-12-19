"""Клавиатуры и названия основных кнопок Neurovia."""

from telebot import types


HELP_BUTTON = "Возможности"
JOKE_BUTTON = "Пошутить"
MUSIC_BUTTON = "Поиск музыки"
# Keep labels from keyboards already delivered to Telegram clients working
# until users receive a refreshed reply keyboard.
MUSIC_BUTTON_ALIASES = frozenset({
    MUSIC_BUTTON,
    "Музыка",
    "Музыка ",
    "Музыка 🎵",
})
RESET_HISTORY_BUTTON = "Очистить историю"
POPULAR_BUTTON = "Топ треков"

SYSTEM_REPLY_BUTTONS = frozenset({
    POPULAR_BUTTON,
    HELP_BUTTON,
    JOKE_BUTTON,
    RESET_HISTORY_BUTTON,
    "Помощь",
    "Расскажи шутку",
    "Сбросить память",
}) | MUSIC_BUTTON_ALIASES


def build_main_keyboard(chat_id: int | None = None) -> types.ReplyKeyboardMarkup | types.ReplyKeyboardRemove:
    """Создаёт пользовательскую клавиатуру, скрывая её в административной группе."""
    # Telegram group and supergroup IDs are negative. User reply keyboards
    # belong only in private chats; never expose them in group conversations.
    if chat_id is not None and chat_id < 0:
        return types.ReplyKeyboardRemove()

    keyboard = types.ReplyKeyboardMarkup(
        resize_keyboard=True,
        row_width=2,
        input_field_placeholder="Напиши сообщение Neurovia…",
        is_persistent=True,
    )
    keyboard.row(MUSIC_BUTTON, POPULAR_BUTTON)
    keyboard.row(HELP_BUTTON, JOKE_BUTTON)
    keyboard.row(RESET_HISTORY_BUTTON)
    return keyboard
