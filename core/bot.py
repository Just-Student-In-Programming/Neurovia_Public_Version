"""Создаёт Telegram-бота и настраивает меню пользовательских и административных команд."""
import logging
import telebot
from telebot import apihelper, types
import config
from core.request_context import wrap_bot_handler_registration
from presentation.telegram_delivery import install_message_safety
from security.admin.command_registry import COMMANDS

logger = logging.getLogger(__name__)

# pyTelegramBotAPI использует CONNECT_TIMEOUT и для отправки тела запроса.
# Для аудиофайлов нужен увеличенный лимит; в этом клиентском пути отдельного
# таймаута записи для загрузки нет, поэтому настройка действует на все запросы.
apihelper.CONNECT_TIMEOUT = 90
apihelper.READ_TIMEOUT = 120
# При неоднозначном результате загрузки нельзя автоматически повторять запрос.
apihelper.RETRY_ON_ERROR = False
USER_COMMANDS = (
    types.BotCommand("start", "Открыть главное меню"),
    types.BotCommand("help", "Показать возможности Neurovia"),
    types.BotCommand("music", "Открыть музыкальное меню"),
    types.BotCommand("reset", "Очистить историю диалога"),
    types.BotCommand("cancel", "Отменить музыкальную операцию"),
)

def create_bot(token: str) -> telebot.TeleBot:
    """Создаёт многопоточный Telegram-бот и подключает защиту сообщений."""
    bot = telebot.TeleBot(
        token,
        parse_mode=None,
        threaded=True,
        num_threads=config.TELEGRAM_NUM_THREADS,
    )
    install_message_safety(bot)
    wrap_bot_handler_registration(bot)
    logger.info("Telegram-бот создан.")
    return bot

def configure_bot_commands(bot: telebot.TeleBot) -> None:
    """Публикует общие команды и задаёт персональное меню для администраторов."""
    try:
        for scope in (types.BotCommandScopeDefault(), types.BotCommandScopeAllPrivateChats(),
                      types.BotCommandScopeAllGroupChats()):
            bot.set_my_commands(list(USER_COMMANDS), scope=scope)
        if config.ADMIN_CHAT_ID:
            bot.set_my_commands([], scope=types.BotCommandScopeChat(chat_id=config.ADMIN_CHAT_ID))
            # Telegram хранит reply-клавиатуру в состоянии чата. Незаметно удаляем старую
            # клавиатуру, а затем удаляем временное служебное сообщение.
            try:
                cleanup_message = bot.send_message(
                    config.ADMIN_CHAT_ID,
                    "\u2063",
                    reply_markup=types.ReplyKeyboardRemove(),
                    disable_notification=True,
                )
                cleanup_message_id = getattr(cleanup_message, "message_id", None)
                if cleanup_message_id is not None:
                    bot.delete_message(config.ADMIN_CHAT_ID, cleanup_message_id)
            except Exception:
                logger.warning(
                    "Не удалось удалить устаревшую reply-клавиатуру из административной группы.",
                    exc_info=True,
                )
            admin_commands = [types.BotCommand(item.name, item.description) for item in COMMANDS]
            for admin_id in sorted(config.ADMIN_IDS):
                bot.set_my_commands(admin_commands, scope=types.BotCommandScopeChatMember(
                    chat_id=config.ADMIN_CHAT_ID, user_id=admin_id))
        try:
            bot.set_my_description(description="Ты уверен(а) в своём решении?.", language_code="ru")
        except Exception:
            logger.debug("Не удалось обновить описание Telegram-бота.", exc_info=True)
        logger.info("Публичное и административное меню Telegram-команд Neurovia обновлено.")
    except Exception:
        logger.exception("Не удалось обновить меню Telegram-команд. Neurovia продолжит работу.")
