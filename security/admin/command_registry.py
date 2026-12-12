"""Единый каталог команд административных интерфейсов Neurovia."""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AdminCommand:
    """Describe one command exposed by an administrative interface."""
    name: str
    description: str
    usage: str = ""
    category: str = "СИСТЕМА"
    access: str = "Администратор"


COMMANDS = (
    AdminCommand("console", "Открыть локальную консоль", category="СИСТЕМА"),
    AdminCommand("help", "Показать эту справку", category="ИНФОРМАЦИЯ"),
    AdminCommand("diagnostics", "Проверить Telegram, Groq, квоты и расход токенов", category="МОНИТОРИНГ"),
    AdminCommand("moderation", "Сводка активности и нарушителей за 24 часа", category="МОДЕРАЦИЯ"),
    AdminCommand("users", "Пользователи за последние 30 дней", category="МОДЕРАЦИЯ"),
    AdminCommand("user", "Карточка пользователя", "[ID|@username]", "МОДЕРАЦИЯ"),
    AdminCommand("blacklist", "Показать заблокированных пользователей", category="МОДЕРАЦИЯ"),
    AdminCommand("block", "Заблокировать пользователя", "ID", "ДЕЙСТВИЯ"),
    AdminCommand("unblock", "Снять блокировку пользователя", "ID", "ДЕЙСТВИЯ"),
    AdminCommand("unmute", "Снять временный мут пользователя", "ID", "ДЕЙСТВИЯ"),
)

CONTROL_COMMANDS = (
    AdminCommand("start", "Запустить Neurovia или возобновить приём запросов", category="УПРАВЛЕНИЕ"),
    AdminCommand("pause", "Временно приостановить приём запросов", category="УПРАВЛЕНИЕ"),
    AdminCommand("stop", "Штатно остановить Neurovia", category="УПРАВЛЕНИЕ"),
    AdminCommand("restart", "Перезапустить Neurovia", category="УПРАВЛЕНИЕ"),
    AdminCommand("status", "Показать состояние ботов и нагрузку сервера", category="МОНИТОРИНГ"),
    AdminCommand("diagnostics", "Проверить окружение, запуск и IPC Neurovia", category="МОНИТОРИНГ"),
    AdminCommand("wipe", "Экстренно удалить базы данных и логи", category="ОПАСНЫЕ ДЕЙСТВИЯ", access="Только владелец"),
)

CONSOLE_COMMANDS = (
    AdminCommand("help", "Список доступных команд", category="ИНФОРМАЦИЯ"),
    AdminCommand("status", "Состояние Neurovia и ресурсы", category="МОНИТОРИНГ"),
    AdminCommand("diagnostics", "Проверка рабочих каталогов", category="МОНИТОРИНГ"),
    AdminCommand("uptime", "Время работы локальной консоли", category="МОНИТОРИНГ"),
    AdminCommand("clear", "Очистить экран консоли", category="ИНТЕРФЕЙС"),
    AdminCommand("exit", "Закрыть окно консоли; бот продолжит работу", category="УПРАВЛЕНИЕ"),
)


def render_command_help(commands, *, title: str) -> str:
    """Render a grouped command catalogue without duplicate command entries."""
    groups = {}
    seen = set()
    for command in commands:
        if command.name in seen:
            continue
        seen.add(command.name)
        groups.setdefault(command.category, []).append(command)
    lines = [title]
    for category, entries in groups.items():
        lines.extend(("", f"<b>{category}</b>"))
        for entry in entries:
            usage = f" {entry.usage}" if entry.usage else ""
            lines.append(
                f"• <code>/{entry.name}{usage}</code> — {entry.description}"
                + (f" <i>({entry.access})</i>" if entry.access != "Администратор" else "")
            )
    return "\n".join(lines)


__all__ = [
    "AdminCommand", "COMMANDS", "CONTROL_COMMANDS",
    "CONSOLE_COMMANDS", "render_command_help",
]
