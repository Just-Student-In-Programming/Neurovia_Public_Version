"""Административные команды основного Telegram-бота Neurovia."""
from __future__ import annotations
import html
import logging
import platform
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from telebot import types

from presentation.telegram_delivery import safe_answer_callback_query

import config
from core.diagnostic_formatters import build_ai_diagnostics_lines, latency_indicator, render_diagnostic_report
from core.time_utils import format_tg_datetime, to_local_datetime
from security.admin.command_registry import COMMANDS, render_command_help
from services.groq_usage import get_last_quota_rejection, get_quota_manager
from services.runtime_metrics import get_runtime_metrics

logger = logging.getLogger(__name__)

def _is_authorized(message) -> bool:
    actor = getattr(getattr(message, "from_user", None), "id", None)
    chat = getattr(getattr(message, "chat", None), "id", None)
    return bool(config.ADMIN_CHAT_ID and chat == config.ADMIN_CHAT_ID
                and isinstance(actor, int) and actor in config.ADMIN_IDS)

def _render_diagnostics(bot, groq_client) -> str:
    api_lines = []
    try:
        started = time.perf_counter()
        bot.get_me()
        elapsed_ms = (time.perf_counter() - started) * 1000
        api_lines.append(
            f"{latency_indicator(elapsed_ms)} Telegram API: <code>{elapsed_ms:.0f} мс</code>"
        )
    except Exception as exc:
        logger.warning("Telegram API diagnostics failed: %s", type(exc).__name__)
        api_lines.append(f"Telegram API: ошибка (<code>{html.escape(type(exc).__name__)}</code>)")

    if groq_client is None:
        api_lines.append("Groq API: клиент не подключён")
    else:
        try:
            started = time.perf_counter()
            probe = (
                groq_client.with_options(timeout=5.0, max_retries=0)
                if callable(getattr(groq_client, "with_options", None))
                else groq_client
            )
            probe.models.list()
            elapsed_ms = (time.perf_counter() - started) * 1000
            api_lines.append(
                f"{latency_indicator(elapsed_ms)} Groq API: <code>{elapsed_ms:.0f} мс</code>"
            )
        except Exception as exc:
            logger.warning("Groq API diagnostics failed: %s", type(exc).__name__)
            if getattr(exc, "status_code", None) == 403:
                api_lines.append(
                    "Groq /models недоступен (HTTP 403); "
                    "генерация оценивается по фактическим AI-запросам"
                )
            else:
                api_lines.append(
                    f"Groq API: ошибка (<code>{html.escape(type(exc).__name__)}</code>)"
                )

    active_model = html.escape(str(config.GROQ_CHAT_MODEL))
    api_lines.append(f"Модель диалога: <code>{active_model}</code>")

    snapshot = get_runtime_metrics().snapshot()
    local_quota_lines = []
    try:
        for model, usage in get_quota_manager().usage_snapshot().items():
            limits = usage["limits"]
            safe_model = html.escape(model)
            if usage["kind"] == "whisper":
                local_quota_lines.append(
                    f"<code>{safe_model}</code>: запросы "
                    f"<code>{usage['requests_minute']}/{limits['rpm']} за минуту</code>, "
                    f"<code>{usage['requests_day']}/{limits['rpd']} за день</code>; "
                    f"аудио <code>{usage['audio_seconds_hour']:.0f}/{limits['audio_hour']} сек/час</code>, "
                    f"<code>{usage['audio_seconds_day']:.0f}/{limits['audio_day']} сек/день</code>"
                )
            else:
                local_quota_lines.append(
                    f"<code>{safe_model}</code>: запросы "
                    f"<code>{usage['requests_minute']}/{limits['rpm']} RPM</code>, "
                    f"<code>{usage['requests_day']}/{limits['rpd']} RPD</code>; токены "
                    f"<code>{usage['tokens_minute']}/{limits['tpm']} TPM</code>, "
                    f"<code>{usage['tokens_day']}/{limits['tpd']} TPD</code>"
                )
    except Exception:
        logger.exception("Не удалось получить локальную статистику квот Groq.")
        local_quota_lines.append("Локальные квоты временно недоступны.")

    last_rejection = get_last_quota_rejection()
    if last_rejection:
        rejected_model = html.escape(str(last_rejection.get("model", "unknown")))
        rejected_reason = html.escape(str(last_rejection.get("reason", "unknown")))
        rejected_source = (
            "провайдер Groq"
            if last_rejection.get("source") == "provider"
            else "локальный контроль"
        )
        rejected_at = to_local_datetime(
            last_rejection.get("timestamp", time.time())
        ).strftime("%H:%M:%S")
        retry_after = max(1, int(float(last_rejection.get("retry_after", 1))))
        local_quota_lines.append(
            f"Последний отказ: <code>{rejected_model}</code> · "
            f"<code>{rejected_reason}</code> · {rejected_source} · "
            f"<code>{rejected_at}</code>; повтор через ~<code>{retry_after} сек.</code>"
        )

    return render_diagnostic_report(
        "NEUROVIA · API И AI-ДИАГНОСТИКА",
        [
            ("API", api_lines),
            ("ЛИМИТЫ И РАСХОД GROQ", build_ai_diagnostics_lines(snapshot)),
            ("ЛОКАЛЬНЫЕ КВОТЫ GROQ", local_quota_lines),
        ],
        footer="Проверки только для чтения; настройки не меняются.",
    )

def register_admin_handlers(
    bot,
    *,
    groq_client=None,
    terminal_console=None,
    moderation_repository=None,
) -> None:
    """Регистрирует административные команды и перенаправляет устаревшую /status."""
    def register(name, callback):
        def handler(message):
            callback(message)
        handler.__name__ = f"admin_{name}_handler"
        # Не перехватываем публичную команду /help в личных чатах и обычных группах.
        bot.message_handler(commands=[name], func=_is_authorized)(handler)

    def console(message):
        if platform.system() != "Windows" or terminal_console is None:
            bot.reply_to(message, "Локальная консоль доступна только на компьютере с Windows.")
        elif terminal_console.start_external():
            bot.reply_to(message, "Открываю локальную консоль Neurovia на компьютере.")
        elif not terminal_console.is_external_running():
            bot.reply_to(message, "Не удалось открыть локальную консоль. Проверь локальный журнал.")

    def help_command(message):
        text = render_command_help(
            COMMANDS,
            title="<b>NEUROVIA · АДМИНИСТРАТИВНАЯ ПАНЕЛЬ</b>",
        )
        text += (
            "\n\n<i>В списках доступны карточки, быстрые действия и постраничная навигация.</i>"
            "\n<i>Быстрые команды: /user_ID и /unblock_ID.</i>"
        )
        bot.reply_to(message, text, parse_mode="HTML")

    def status_redirect(message):
        bot.reply_to(
            message,
            "Сводка состояния системы доступна в Control Manager. Используй там команду /status.",
        )

    def diagnostics_markup():
        markup = types.InlineKeyboardMarkup()
        markup.add(
            types.InlineKeyboardButton("Обновить", callback_data="nvdiag:refresh")
        )
        return markup

    def diagnostics(message):
        try:
            bot.reply_to(
                message,
                _render_diagnostics(bot, groq_client),
                parse_mode="HTML",
                reply_markup=diagnostics_markup(),
            )
        except Exception:
            logger.exception("Не удалось сформировать административную диагностику.")
            bot.reply_to(message, "Не удалось выполнить диагностику. Подробности записаны в локальный журнал.")

    def refresh_diagnostics(call):
        callback_message = getattr(call, "message", None)
        actor = getattr(call, "from_user", None)
        authorized_message = type("AuthorizedCallbackMessage", (), {
            "from_user": actor,
            "chat": getattr(callback_message, "chat", None),
        })()
        if not _is_authorized(authorized_message):
            safe_answer_callback_query(bot, call.id, "Нет доступа.", show_alert=True)
            return
        try:
            bot.edit_message_text(
                _render_diagnostics(bot, groq_client),
                chat_id=callback_message.chat.id,
                message_id=callback_message.message_id,
                parse_mode="HTML",
                reply_markup=diagnostics_markup(),
            )
            safe_answer_callback_query(bot, call.id, "Диагностика обновлена.")
        except Exception:
            logger.exception("Не удалось обновить административную диагностику.")
            safe_answer_callback_query(bot, call.id, "Не удалось обновить диагностику.", show_alert=True)

    bot.callback_query_handler(
        func=lambda call: getattr(call, "data", None) == "nvdiag:refresh"
    )(refresh_diagnostics)

    def execute_moderation_action(action, target_user_id, admin_id):
        """Выполняет переход состояния модерации, аудит и уведомление."""
        if action == "block" and target_user_id in config.ADMIN_IDS:
            return "Администратор исключён из санкций.", False

        if action in ("block", "unblock"):
            previous = moderation_repository.get_user_summary(target_user_id)
            was_blocked = bool(previous.get("is_blocked"))
            blocked = action == "block"
            if was_blocked == blocked:
                return (
                    "Пользователь уже в чёрном списке."
                    if blocked else "Пользователь уже не заблокирован.",
                    False,
                )
            moderation_repository.set_blocked(target_user_id, blocked, admin_id=admin_id)
            notification = (
                "Ваш доступ к Neurovia заблокирован администрацией."
                if blocked else "Ваша блокировка снята. Вы снова можете пользоваться Neurovia."
            )
            notification_error = None
            try:
                bot.send_message(target_user_id, notification)
            except Exception as exc:
                notification_error = type(exc).__name__
                logger.warning(
                    "moderation.user_notification_failed | action=%s target_user_id=%s error=%s",
                    action, target_user_id, notification_error,
                )
            logger.warning(
                "moderation.admin_action | action=%s target_user_id=%s admin_id=%s",
                action, target_user_id, admin_id,
            )
            answer = f"Пользователь {target_user_id} {'заблокирован' if blocked else 'разблокирован'}."
            if notification_error:
                answer += " Статус сохранён, но личное уведомление не доставлено."
            return answer, True

        if action == "unmute":
            changed = moderation_repository.unmute_user(target_user_id, admin_id=admin_id)
            if not changed:
                return f"У пользователя {target_user_id} нет активного временного мута.", False
            logger.warning(
                "moderation.admin_action | action=unmute target_user_id=%s admin_id=%s",
                target_user_id, admin_id,
            )
            return f"Временный мут пользователя {target_user_id} снят.", True
        raise ValueError(f"Unsupported moderation action: {action}")

    def moderation_action(call):
        callback_message = getattr(call, "message", None)
        actor = getattr(call, "from_user", None)
        authorized_message = SimpleNamespace(
            from_user=actor,
            chat=getattr(callback_message, "chat", None),
        )
        if not _is_authorized(authorized_message):
            safe_answer_callback_query(bot, call.id, "Нет доступа.", show_alert=True)
            return
        if moderation_repository is None:
            safe_answer_callback_query(bot, call.id, "Модерация недоступна.", show_alert=True)
            return

        parts = str(getattr(call, "data", "")).split(":")
        if len(parts) != 3 or parts[0] != "nvmod":
            safe_answer_callback_query(bot, call.id, "Некорректное действие.", show_alert=True)
            return
        action, raw_user_id = parts[1], parts[2]
        try:
            target_user_id = int(raw_user_id)
            if target_user_id <= 0:
                raise ValueError
            admin_id = getattr(actor, "id", None)
            if action in ("block", "unblock", "unmute"):
                answer, changed = execute_moderation_action(action, target_user_id, admin_id)
                if changed and action in ("block", "unblock") and callback_message is not None:
                    try:
                        refreshed_text, refreshed_markup = user_card(target_user_id)
                        bot.edit_message_text(
                            refreshed_text, chat_id=callback_message.chat.id,
                            message_id=callback_message.message_id,
                            parse_mode="HTML", reply_markup=refreshed_markup,
                        )
                    except Exception:
                        logger.exception("Не удалось обновить карточку после изменения блокировки.")
            elif action == "reset":
                moderation_repository.reset_escalation_counter(target_user_id, admin_id=admin_id)
                logger.warning(
                    "moderation.admin_action | action=reset target_user_id=%s admin_id=%s",
                    target_user_id, admin_id,
                )
                answer = f"Счётчик эскалации пользователя {target_user_id} сброшен. История сохранена."
            else:
                safe_answer_callback_query(bot, call.id, "Неизвестное действие.", show_alert=True)
                return
            safe_answer_callback_query(bot, call.id, answer, show_alert=True)
        except (TypeError, ValueError):
            safe_answer_callback_query(bot, call.id, "Некорректный Telegram ID.", show_alert=True)
        except Exception:
            logger.exception("Не удалось выполнить действие модерации.")
            safe_answer_callback_query(bot, call.id, "Не удалось выполнить действие.", show_alert=True)

    if moderation_repository is not None:
        bot.callback_query_handler(
            func=lambda call: bool(
                getattr(call, "data", None)
                and str(call.data).startswith("nvmod:")
            )
        )(moderation_action)

    def _format_timestamp(value):
        if not value:
            return "неизвестно"
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return format_tg_datetime(parsed)
        except (TypeError, ValueError, OverflowError):
            return str(value)

    def _recent_users_page(page, *, command_message=None, callback=None):
        page_size = 10
        try:
            total = moderation_repository.count_recent_users()
        except AttributeError:
            total = len(moderation_repository.list_recent_users(limit=100))
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(max(0, page), total_pages - 1)
        try:
            users = moderation_repository.list_recent_users(
                limit=page_size, offset=page * page_size
            )
        except TypeError:
            users = moderation_repository.list_recent_users(limit=100)[page * page_size:(page + 1) * page_size]
        markup = types.InlineKeyboardMarkup(row_width=2)
        lines = [
            "<b>NEUROVIA · МОДЕРАЦИЯ</b>",
            f"<i>Страница {page + 1} из {total_pages}</i>",
            "<i>Активность за последние 24 часа · сначала пользователи с нарушениями</i>",
        ]
        if not users:
            lines.append("\nЗа последние 24 часа активности не обнаружено.")
        for item in users:
            name = " ".join(part for part in (item.get("first_name"), item.get("last_name")) if part) or "Нет ника"
            username = "@" + item["username"] if item.get("username") else "Нет username"
            is_admin = item["user_id"] in config.ADMIN_IDS
            status = "ADMIN · санкции отключены" if is_admin else (
                "заблокирован" if item["is_blocked"] else (
                    "временный мут" if item.get("mute_until") else "активен"
                )
            )
            lines.append(
                f"\n<b>{html.escape(name)}</b> · {html.escape(username)}\n"
                f"ID: <code>{item['user_id']}</code> · входящих: <b>{item.get('incoming_messages_24h', 0)}</b> · "
                f"отказов: <b>{item['rejected_24h']}</b> · мутов: <b>{item['mutes_24h']}</b> · {status}"
            )
            markup.add(types.InlineKeyboardButton(
                f"{name[:28]} · {item['user_id']}",
                callback_data=f"nvadmin:user:{item['user_id']}",
            ))
        navigation = []
        if page > 0:
            navigation.append(types.InlineKeyboardButton(
                "Назад", callback_data=f"nvadmin:moderation:{page - 1}"
            ))
        navigation.append(types.InlineKeyboardButton(
            f"{page + 1} / {total_pages}", callback_data="nvadmin:noop"
        ))
        if page + 1 < total_pages:
            navigation.append(types.InlineKeyboardButton(
                "Вперёд", callback_data=f"nvadmin:moderation:{page + 1}"
            ))
        markup.row(*navigation)
        text = "\n".join(lines)
        if callback is not None:
            bot.edit_message_text(
                text, chat_id=callback.message.chat.id,
                message_id=callback.message.message_id,
                parse_mode="HTML", reply_markup=markup,
            )
        else:
            bot.reply_to(command_message, text, parse_mode="HTML", reply_markup=markup)

    def _monthly_users_page(page, *, command_message=None, callback=None, tab="users"):
        page_size = 10
        if tab not in {"users", "admins"}:
            raise ValueError("Unknown monthly users tab")
        admin_tab = tab == "admins"
        filters = (
            {"only_user_ids": set(config.ADMIN_IDS)}
            if admin_tab else {"exclude_user_ids": set(config.ADMIN_IDS)}
        )
        total = moderation_repository.count_monthly_users(days=30, **filters)
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(max(0, page), total_pages - 1)
        users = moderation_repository.list_monthly_users(
            limit=page_size, offset=page * page_size, days=30, **filters,
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        lines = [
            (
                "<b> NEUROVIA · АДМИНИСТРАТОРЫ (30 ДНЕЙ)</b>"
                if admin_tab else
                "<b> NEUROVIA · ПОЛЬЗОВАТЕЛИ (30 ДНЕЙ)</b>"
            ),
            f"Всего {'администраторов' if admin_tab else 'активных'}: <b>{total}</b>",
            f"<i>Страница {page + 1} из {total_pages}</i>",
        ]
        if not users:
            lines.append(
                "\nАдминистраторы не настроены."
                if admin_tab else
                "\nЗа последние 30 дней пользователей не обнаружено."
            )
        for item in users:
            name = " ".join(
                part for part in (item.get("first_name"), item.get("last_name")) if part
            ) or ("Администратор" if admin_tab else "Нет ника")
            username = "@" + item["username"] if item.get("username") else "Нет username"
            status = "заблокирован" if item["is_blocked"] else (
                "временный мут" if item.get("mute_until") else "активен"
            )
            seen = _format_timestamp(item.get("last_seen_at"))
            lines.append(
                f"\n<b>{html.escape(name)}</b> · {html.escape(username)}\n"
                f"ID: <code>{item['user_id']}</code> · обращений: "
                f"<b>{item.get('total_messages', 0)}</b> · {status}\n"
                f"Последняя активность: <code>{html.escape(seen)}</code>"
            )
            markup.add(types.InlineKeyboardButton(
                f"{name[:24]} · {item['user_id']}",
                callback_data=f"nvadmin:user:{item['user_id']}",
            ))
        navigation = []
        if page > 0:
            navigation.append(types.InlineKeyboardButton(
                "Назад", callback_data=f"nvadmin:{tab}:{page - 1}"
            ))
        navigation.append(types.InlineKeyboardButton(
            f"{page + 1} / {total_pages}", callback_data="nvadmin:noop"
        ))
        if page + 1 < total_pages:
            navigation.append(types.InlineKeyboardButton(
                "Вперёд", callback_data=f"nvadmin:{tab}:{page + 1}"
            ))
        markup.row(*navigation)
        markup.row(types.InlineKeyboardButton(
            "Пользователи" if admin_tab else "Админы",
            callback_data="nvadmin:users:0" if admin_tab else "nvadmin:admins:0",
        ))
        text = "\n".join(lines)
        if callback is not None:
            bot.edit_message_text(
                text, chat_id=callback.message.chat.id,
                message_id=callback.message.message_id,
                parse_mode="HTML", reply_markup=markup,
            )
        else:
            bot.reply_to(command_message, text, parse_mode="HTML", reply_markup=markup)

    def users_command(message):
        if moderation_repository is None:
            bot.reply_to(message, "Реестр пользователей недоступен.")
            return
        _monthly_users_page(0, command_message=message)

    def moderation_panel(message):
        if moderation_repository is None:
            bot.reply_to(message, "Модерация недоступна.")
            return
        _recent_users_page(0, command_message=message)

    def user_card(user_id):
        summary = moderation_repository.get_user_summary(user_id)
        name = " ".join(part for part in (summary.get("first_name"), summary.get("last_name")) if part) or "Нет ника"
        username = "@" + summary["username"] if summary.get("username") else "Нет username"
        first_seen = _format_timestamp(summary.get("first_seen_at"))
        last_seen = _format_timestamp(summary.get("last_seen_at"))
        activity = summary.get("activity_24h", {})
        labels = {
            "message:text": "Текстовые сообщения",
            "message:photo": "Фотографии",
            "message:voice": "Голосовые сообщения",
            "message:sticker": "Стикеры",
            "callback": "Нажатия кнопок",
            "start": "/start и запуск меню",
            "help": "/help и помощь",
            "music_action": "Музыка и музыкальные кнопки",
            "reset": "/reset и сброс истории",
            "cancel": "/cancel и отмена",
        }
        incoming_total = sum(value for key, value in activity.items() if key.startswith("message:"))
        activity_lines = [
            f"• {html.escape(labels.get(key, key))}: <b>{value}</b>"
            for key, value in sorted(activity.items()) if not key.startswith("rejected:")
        ] or ["Нет зарегистрированных действий."]
        rejection_lines = [
            f"• {html.escape(key)}: <b>{value}</b>"
            for key, value in sorted(summary.get("rejection_categories_24h", {}).items())
        ] or ["Нет отказов."]
        admin_history_lines = [
            f"• {html.escape(item['action'])} · администратор <code>{item['admin_id'] if item['admin_id'] is not None else 'не указан'}</code>"
            for item in summary.get("admin_actions_24h", [])
        ] or ["Нет административных действий."]
        is_admin = user_id in config.ADMIN_IDS
        status = "Администратор · санкции отключены" if is_admin else (
            "Постоянно заблокирован" if summary["is_blocked"] else (
                f"Временный мут до {summary['mute_until']}" if summary.get("mute_until") else "Активен"
            )
        )
        block_details = ""
        if summary["is_blocked"]:
            blocked_by = summary.get("blocked_by")
            block_details = (
                f"\n<b>ЗАБЛОКИРОВАН</b>: <code>{html.escape(_format_timestamp(summary.get('blocked_at')))}</code>"
                f"\n<b>АДМИНИСТРАТОР</b>: <code>{blocked_by if blocked_by is not None else 'не указан'}</code>"
            )
        text = (
            "<b>NEUROVIA · КАРТОЧКА</b>\n"
            f"Имя: {html.escape(name)}\nUsername: {html.escape(username)}\n"
            f"Telegram ID: <code>{user_id}</code>\n"
            f"Первый визит: <b>{html.escape(first_seen)}</b>\n"
            f"Последний визит: <b>{html.escape(last_seen)}</b>\n"
            f"Обращений за 30 дней: <b>{summary.get('total_messages_30d', 0)}</b>\n"
            f"Роль: <b>{'ADMIN' if is_admin else 'USER'}</b>\n"
            f"Статус: {html.escape(status)}" + ("" if is_admin else block_details) + "\n"
            f"Мутов за 24 часа: <b>{summary['mute_count_24h']}</b>\n"
            f"Входящих сообщений за 24 часа: <b>{incoming_total}</b> (включая сообщения во время мута)\n"
            f"Сообщений во время мута: <b>{summary.get('muted_attempts_24h', 0)}</b>\n"
            f"Отклонённых действий за 24 часа: <b>{summary['rejected_messages_24h']}</b>\n\n"
            "<b>АКТИВНОСТЬ ЗА 24 ЧАСА</b>\n" + "\n".join(activity_lines) +
            "\n\n<b>ОТКЛОНЕНИЯ ПО КАТЕГОРИЯМ</b>\n" + "\n".join(rejection_lines) +
            "\n\n<b>АДМИНИСТРАТИВНЫЕ ДЕЙСТВИЯ</b>\n" + "\n".join(admin_history_lines)
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        if is_admin:
            # Оставляем только восстановительное действие для старого состояния блокировки;
            # новые блокировки обрабатываются через execute_moderation_action.
            if summary["is_blocked"]:
                markup.add(types.InlineKeyboardButton("Снять старую блокировку", callback_data=f"nvmod:unblock:{user_id}"))
        else:
            if summary["is_blocked"]:
                markup.add(types.InlineKeyboardButton("Разблокировать", callback_data=f"nvmod:unblock:{user_id}"))
            else:
                markup.add(types.InlineKeyboardButton("Заблокировать", callback_data=f"nvmod:block:{user_id}"))
            markup.add(
                types.InlineKeyboardButton("Снять мут", callback_data=f"nvmod:unmute:{user_id}"),
                types.InlineKeyboardButton("Сбросить эскалацию", callback_data=f"nvmod:reset:{user_id}"),
            )
        return text, markup

    def moderation_user(message):
        if moderation_repository is None:
            bot.reply_to(message, "Модерация недоступна.")
            return
        parts = (message.text or "").split()
        if len(parts) > 1:
            try:
                raw_identifier = parts[1]
                if raw_identifier.startswith("@"):
                    user_id = moderation_repository.find_user_id_by_username(raw_identifier)
                    if user_id is None:
                        bot.reply_to(message, "Пользователь с таким username не найден.")
                        return
                else:
                    user_id = int(raw_identifier)
                    if user_id <= 0:
                        raise ValueError
                text, markup = user_card(user_id)
                bot.reply_to(message, text, parse_mode="HTML", reply_markup=markup)
            except (TypeError, ValueError):
                bot.reply_to(message, "Использование: /user [TELEGRAM_ID|@username]")
            except Exception:
                logger.exception("Не удалось открыть карточку пользователя.")
                bot.reply_to(message, "Не удалось загрузить карточку пользователя.")
            return
        bot.reply_to(
            message,
            "Использование: /user [TELEGRAM_ID|@username] (список пользователей: /users)",
        )

    def _blocked_users_page(page, *, command_message=None, callback=None, mode="blacklist"):
        if moderation_repository is None:
            if command_message is not None:
                bot.reply_to(command_message, "Модерация недоступна.")
            elif callback is not None:
                safe_answer_callback_query(bot, callback.id, "Модерация недоступна.", show_alert=True)
            return
        page_size = 10
        try:
            total = moderation_repository.count_blocked_users()
        except AttributeError:
            total = len(moderation_repository.list_blocked_users(limit=100, offset=0))
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(max(0, page), total_pages - 1)
        users = moderation_repository.list_blocked_users(
            limit=page_size, offset=page * page_size
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        lines = []
        for item in users:
            name = " ".join(part for part in (item.get("first_name"), item.get("last_name")) if part) or "Нет ника"
            username = "@" + item["username"] if item.get("username") else "Нет username"
            blocked_at = _format_timestamp(item.get("blocked_at"))
            lines.append(
                f"<b>{html.escape(name)}</b>\n"
                f"   {html.escape(username)}\n"
                f"    <code>{item['user_id']}</code>\n"
                f"    <i>{html.escape(blocked_at)}</i>"
            )
            if mode == "blacklist":
                markup.row(
                    types.InlineKeyboardButton(
                        "Карточка",
                        callback_data=f"nvadmin:user:{item['user_id']}",
                    ),
                    types.InlineKeyboardButton(
                        "Разблокировать",
                        callback_data=f"nvunblock:select:{item['user_id']}",
                    ),
                )
            else:
                button_name = name[:24].rstrip()
                markup.add(types.InlineKeyboardButton(
                    f"Разблокировать · {button_name}",
                    callback_data=f"nvunblock:select:{item['user_id']}",
                ))
        prefix = "NEUROVIA · ЧЁРНЫЙ СПИСОК" if mode == "blacklist" else "NEUROVIA · РАЗБЛОКИРОВКА"
        text = f"<b>{prefix}</b>\n<i>Страница {page + 1} из {total_pages}</i>\n"
        text += "Заблокированные пользователи:" if users else "Заблокированных пользователей нет."
        if lines:
            text += "\n\n" + "\n".join(lines)
        navigation = []
        if page > 0:
            navigation.append(types.InlineKeyboardButton(
                "Назад",
                callback_data=f"nvadmin:blacklist:{page - 1}" if mode == "blacklist" else f"nvunblock:list:{page - 1}",
            ))
        navigation.append(types.InlineKeyboardButton(
            f"{page + 1} / {total_pages}", callback_data="nvadmin:noop"
        ))
        if page + 1 < total_pages:
            navigation.append(types.InlineKeyboardButton(
                "Вперёд",
                callback_data=f"nvadmin:blacklist:{page + 1}" if mode == "blacklist" else f"nvunblock:list:{page + 1}",
            ))
        markup.row(*navigation)
        if callback is not None:
            bot.edit_message_text(
                text, chat_id=callback.message.chat.id, message_id=callback.message.message_id,
                parse_mode="HTML", reply_markup=markup,
            )
        else:
            bot.reply_to(command_message, text, parse_mode="HTML", reply_markup=markup)

    def blacklist_page(page=0, *, message=None, call=None):
        _blocked_users_page(page, command_message=message, callback=call, mode="blacklist")

    pending_unblocks = {}
    pending_unblocks_lock = threading.Lock()
    max_pending_unblocks = 128

    def unblock_list_page(page=0, *, message=None, call=None):
        actor = getattr(message, "from_user", None) if message is not None else getattr(call, "from_user", None)
        actor_id = getattr(actor, "id", None)
        logger.info("moderation.unblock_list_open | admin_id=%s page=%s source=%s",
                    actor_id, page, "callback" if call is not None else "command")
        try:
            _blocked_users_page(page, command_message=message, callback=call, mode="unblock")
        except Exception:
            logger.exception("Не удалось открыть список разблокировки.")
            if call is not None:
                try:
                    safe_answer_callback_query(bot, call.id, "Не удалось загрузить список. Проверь журнал.", show_alert=True)
                except Exception:
                    logger.exception("Не удалось отправить ответ на callback разблокировки.")
            elif message is not None:
                bot.reply_to(message, "Не удалось загрузить список заблокированных. Подробности записаны в журнал.")

    def unblock_selection(call):
        target_user_id = int(str(call.data).split(":")[2])
        summary = moderation_repository.get_user_summary(target_user_id)
        if not summary.get("is_blocked"):
            safe_answer_callback_query(bot, call.id, "Пользователь уже не заблокирован.", show_alert=True)
            unblock_list_page(0, call=call)
            return
        now = time.monotonic()
        token = secrets.token_hex(4)
        with pending_unblocks_lock:
            for pending_token, pending in list(pending_unblocks.items()):
                if now > pending[2]:
                    pending_unblocks.pop(pending_token, None)
            at_capacity = len(pending_unblocks) >= max_pending_unblocks
            if not at_capacity:
                pending_unblocks[token] = (target_user_id, call.from_user.id, now + 10)
        if at_capacity:
            safe_answer_callback_query(
                bot,
                call.id,
                "Слишком много ожидающих подтверждений. Повтори попытку позже.",
                show_alert=True,
            )
            return
        name = " ".join(part for part in (summary.get("first_name"), summary.get("last_name")) if part) or "Нет ника"
        username = "@" + summary["username"] if summary.get("username") else "Нет username"
        text = (
            "<b> ПОДТВЕРЖДЕНИЕ РАЗБЛОКИРОВКИ</b>\n\n"
            f"Разблокировать пользователя <b>{html.escape(name)}</b> "
            f"({html.escape(username)}, <code>{target_user_id}</code>)?\n\n"
            "Подтверди действие в течение 10 секунд. Кнопки доступны только инициатору."
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("Да, разблокировать", callback_data=f"nvunblock:confirm:{token}"),
            types.InlineKeyboardButton("Нет, отмена", callback_data=f"nvunblock:cancel:{token}"),
        )
        bot.edit_message_text(
            text, chat_id=call.message.chat.id, message_id=call.message.message_id,
            parse_mode="HTML", reply_markup=markup,
        )
        safe_answer_callback_query(bot, call.id, "Ожидается подтверждение.")

    def unblock_confirmation(call):
        parts = str(call.data).split(":")
        token = parts[2]
        now = time.monotonic()
        with pending_unblocks_lock:
            pending = pending_unblocks.get(token)
            if pending is None:
                state = "missing"
            else:
                target_user_id, initiator_id, deadline = pending
                if call.from_user.id != initiator_id:
                    state = "unauthorized"
                elif now > deadline:
                    pending_unblocks.pop(token, None)
                    state = "expired"
                else:
                    pending_unblocks.pop(token, None)
                    state = "valid"
        if state == "missing":
            safe_answer_callback_query(bot, call.id, "Подтверждение уже недействительно.", show_alert=True)
            return
        if state == "unauthorized":
            safe_answer_callback_query(bot, call.id, "Подтвердить действие может только инициатор.", show_alert=True)
            return
        if state == "expired":
            safe_answer_callback_query(bot, call.id, "Время подтверждения истекло.", show_alert=True)
            unblock_list_page(0, call=call)
            return
        if parts[1] == "cancel":
            bot.edit_message_text(
                "Разблокировка отменена.",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                reply_markup=types.InlineKeyboardMarkup(),
            )
            safe_answer_callback_query(bot, call.id, "Действие отменено.")
            return
        answer, _changed = execute_moderation_action(
            "unblock", target_user_id, initiator_id
        )
        unblock_list_page(0, call=call)
        safe_answer_callback_query(bot, call.id, answer, show_alert=True)

    def admin_navigation(call):
        callback_message = getattr(call, "message", None)
        authorized_message = SimpleNamespace(
            from_user=getattr(call, "from_user", None),
            chat=getattr(callback_message, "chat", None),
        )
        if not _is_authorized(authorized_message):
            safe_answer_callback_query(bot, call.id, "Нет доступа.", show_alert=True)
            return
        if moderation_repository is None:
            safe_answer_callback_query(bot, call.id, "Модерация недоступна.", show_alert=True)
            return
        parts = str(getattr(call, "data", "")).split(":")
        try:
            if len(parts) == 3 and parts[1] == "user":
                user_id = int(parts[2])
                text, markup = user_card(user_id)
                bot.edit_message_text(
                    text, chat_id=callback_message.chat.id,
                    message_id=callback_message.message_id,
                    parse_mode="HTML", reply_markup=markup,
                )
            elif len(parts) == 3 and parts[1] == "blacklist":
                page = int(parts[2])
                if page < 0:
                    raise ValueError
                blacklist_page(page, call=call)
            elif len(parts) == 3 and parts[1] == "moderation":
                page = int(parts[2])
                if page < 0:
                    raise ValueError
                _recent_users_page(page, callback=call)
            elif len(parts) == 3 and parts[1] == "users":
                page = int(parts[2])
                if page < 0:
                    raise ValueError
                _monthly_users_page(page, callback=call)
            elif len(parts) == 3 and parts[1] == "admins":
                page = int(parts[2])
                if page < 0:
                    raise ValueError
                _monthly_users_page(page, callback=call, tab="admins")
            elif parts == ["nvadmin", "noop"]:
                safe_answer_callback_query(bot, call.id, "Номер текущей страницы.")
                return
            else:
                raise ValueError
            safe_answer_callback_query(bot, call.id, "Готово.")
        except (TypeError, ValueError):
            safe_answer_callback_query(bot, call.id, "Некорректный запрос.", show_alert=True)
        except Exception:
            logger.exception("Не удалось обработать навигацию модерации.")
            safe_answer_callback_query(bot, call.id, "Не удалось загрузить данные.", show_alert=True)

    bot.callback_query_handler(
        func=lambda call: bool(getattr(call, "data", None) and str(call.data).startswith("nvadmin:"))
    )(admin_navigation)

    def _handle_unblock_callback(call):
        callback_message = getattr(call, "message", None)
        authorized_message = SimpleNamespace(
            from_user=getattr(call, "from_user", None),
            chat=getattr(callback_message, "chat", None),
        )
        if not _is_authorized(authorized_message):
            safe_answer_callback_query(bot, call.id, "Нет доступа.", show_alert=True)
            return
        if moderation_repository is None:
            safe_answer_callback_query(bot, call.id, "Модерация недоступна.", show_alert=True)
            return
        parts = str(getattr(call, "data", "")).split(":")
        try:
            if len(parts) == 3 and parts[1] == "list":
                page = int(parts[2])
                if page < 0:
                    raise ValueError
                unblock_list_page(page, call=call)
                safe_answer_callback_query(bot, call.id, "Готово.")
            elif len(parts) == 3 and parts[1] == "select":
                target_user_id = int(parts[2])
                if target_user_id <= 0:
                    raise ValueError
                unblock_selection(call)
            elif len(parts) == 3 and parts[1] in {"confirm", "cancel"}:
                unblock_confirmation(call)
            else:
                raise ValueError
        except (TypeError, ValueError, IndexError):
            safe_answer_callback_query(bot, call.id, "Некорректный запрос.", show_alert=True)
        except Exception:
            logger.exception("Не удалось обработать подтверждение разблокировки.")
            safe_answer_callback_query(bot, call.id, "Не удалось выполнить действие.", show_alert=True)

    bot.callback_query_handler(
        func=lambda call: bool(getattr(call, "data", None) and str(call.data).startswith("nvunblock:"))
    )(_handle_unblock_callback)

    def moderation_id_command(message, action, raw_user_id=None):
        if moderation_repository is None:
            bot.reply_to(message, "Модерация недоступна.")
            return
        try:
            if raw_user_id is None:
                parts = (message.text or "").split()
                if len(parts) != 2:
                    raise ValueError
                raw_user_id = parts[1]
            user_id = int(raw_user_id)
            if user_id <= 0:
                raise ValueError
            answer, _changed = execute_moderation_action(
                action, user_id, message.from_user.id
            )
            bot.reply_to(message, answer)
        except (IndexError, TypeError, ValueError):
            bot.reply_to(message, f"Использование: /{action} TELEGRAM_ID")
        except Exception:
            logger.exception("Не удалось выполнить команду модерации.")
            bot.reply_to(message, "Не удалось выполнить действие модерации.")

    register("moderation", moderation_panel)
    register("users", users_command)
    register("user", moderation_user)
    register("blacklist", lambda message: blacklist_page(0, message=message))
    register("block", lambda message: moderation_id_command(message, "block"))
    def unblock_command(message):
        parts = (message.text or "").split()
        logger.info("moderation.unblock_command_received | admin_id=%s args=%s",
                    getattr(getattr(message, "from_user", None), "id", None), max(0, len(parts) - 1))
        if len(parts) == 1:
            unblock_list_page(0, message=message)
        else:
            moderation_id_command(message, "unblock")

    register("unblock", unblock_command)
    register("unmute", lambda message: moderation_id_command(message, "unmute"))

    def quick_moderation_command(message):
        if not _is_authorized(message):
            return
        match = re.match(
            r"^/(unblock|user)_(\d+)(?:@\w+)?(?:\s|$)",
            (message.text or "").strip(),
        )
        if not match:
            return
        action, raw_user_id = match.groups()
        if action == "user":
            message.text = f"/user {raw_user_id}"
            moderation_user(message)
        else:
            moderation_id_command(message, "unblock", raw_user_id)

    bot.message_handler(
        func=lambda message: (message.text or "").startswith(("/unblock_", "/user_"))
    )(quick_moderation_command)
    register("console", console)
    register("help", help_command)
    register("status", status_redirect)  # Redirect legacy /status; the command is not advertised.
    register("diagnostics", diagnostics)

__all__ = ["register_admin_handlers"]
