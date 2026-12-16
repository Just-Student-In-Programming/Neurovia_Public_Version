"""Worker orchestration and Telegram delivery for daily reports."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, time as datetime_time, timedelta
from pathlib import Path

from core.timezone_config import BOT_TZ
from presentation.telegram_delivery import (
    DELIVERY_FALLBACK,
    _send_with_rate_limit_retry,
)
from storage.daily_report_store import (
    RETRY_INTERVAL_SECONDS,
    SQLiteDailyReportStore,
)

logger = logging.getLogger(__name__)



class DailyReportService:
    """Schedule daily reports, deliver the summary/document pair and retry failures."""

    def __init__(
        self,
        *,
        bot,
        database_path: str | Path,
        admin_chat_id: int | str,
        reports_dir: str | Path | None = None,
        clock=None,
    ) -> None:
        self.bot = bot
        self.admin_chat_id = admin_chat_id
        self._clock = clock or (lambda: datetime.now(BOT_TZ))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        database = Path(database_path)
        target_reports_dir = (
            Path(reports_dir)
            if reports_dir is not None
            else database.parent.parent / "reports"
        )
        from config import ADMIN_IDS

        self.store = SQLiteDailyReportStore(
            database,
            target_reports_dir,
            admin_user_ids={str(user_id) for user_id in ADMIN_IDS},
        )

    def start(self) -> None:
        """Start the single daemon worker; repeated starts are harmless."""
        if not self.admin_chat_id:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="neurovia-daily-reports",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> bool:
        """Stop the worker without blocking shutdown indefinitely."""
        self._stop_event.set()
        thread = self._thread
        if thread is None:
            return True
        thread.join(3.0)
        return not thread.is_alive()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            now = self._clock().astimezone(BOT_TZ)
            if now.time() < datetime_time(0, 0, 15):
                grace_deadline = datetime.combine(
                    now.date(),
                    datetime_time.min,
                    tzinfo=BOT_TZ,
                ) + timedelta(seconds=15)
                self._stop_event.wait(
                    max(1.0, (grace_deadline - now).total_seconds())
                )
                continue
            try:
                self.run_pending()
            except Exception:
                logger.exception("daily_report.worker_failed")
            now = self._clock().astimezone(BOT_TZ)
            midnight = datetime.combine(
                now.date() + timedelta(days=1),
                datetime_time.min,
                tzinfo=BOT_TZ,
            )
            wait_seconds = min(
                RETRY_INTERVAL_SECONDS,
                max(1.0, (midnight - now).total_seconds() + 15.0),
            )
            self._stop_event.wait(wait_seconds)

    @staticmethod
    def _format_number(value: int) -> str:
        """Format integer counts with spaces as Russian thousands separators."""
        return f"{value:,}".replace(",", " ")

    @staticmethod
    def _format_message(report: dict) -> str:
        activity = report["activity"]
        groq = report["groq"]
        moderation = report.get("moderation", {"available": False})
        admin = report.get("admin", {})
        has_admin_activity = bool(admin.get("requests", 0) or admin.get("tokens", 0))
        has_moderation_activity = moderation.get("available") and any(
            moderation.get(key, 0)
            for key in ("mutes", "blocks", "spam_rejections")
        )
        if (
            not any(
                activity.get(key, 0)
                for key in (
                    "requests",
                    "ai_requests",
                    "success",
                    "errors",
                    "delegated",
                    "unique_users",
                    "new_users",
                )
            )
            and not has_moderation_activity
            and not has_admin_activity
        ):
            return (
                f"<b>Neurovia · отчёт за {report['date']}</b>\n\n"
                "За сутки обращений не было.\n"
                f"Токены Groq: <code>{DailyReportService._format_number(groq['tokens'])}</code>"
            )
        lines = [
            f" <b>Neurovia · отчёт за {report['date']}</b>",
            "",
            "<b>Пользовательская активность</b>",
            f"• Уникальных пользователей: <code>{activity['unique_users']}</code>",
            f"• Новых пользователей: <code>{activity['new_users']}</code>",
            f"• Входящих обращений и действий: <code>{activity['requests']}</code>",
            "",
            "<b>AI-обработка</b>",
            f"• Принято AI-запросов: <code>{activity['ai_requests']}</code>",
            f"• Успешных AI-ответов: <code>{activity['success']}</code>",
            f"• Ошибок AI: <code>{activity['errors']}</code>",
            f"• Передач в музыкальный поиск: <code>{activity['delegated']}</code>",
            "",
            "<b>Groq</b>",
            f"• Всего токенов: <code>{DailyReportService._format_number(groq['tokens'])}</code>",
            f"• Prompt: <code>{DailyReportService._format_number(groq['prompt_tokens'])}</code>",
            f"• Completion: <code>{DailyReportService._format_number(groq['completion_tokens'])}</code>",
            "",
            "<b>Типы операций · токены</b>",
        ]
        lines.extend(
            f"• {name}: <code>{DailyReportService._format_number(values['tokens'])}</code>"
            for name, values in groq["by_usage_type"].items()
        )
        if not groq["by_usage_type"]:
            lines.append("• Нет данных")
        lines.extend(["", "<b>Использование AI-функций</b>"])
        for name, values in report["product"]["ai_feature_usage"].items():
            lines.append(
                f"• {name}: <code>{values['requests']}</code> запросов, "
                f"<code>{values['success']}</code> успешных, "
                f"<code>{values['errors']}</code> ошибок, "
                f"<code>{values['unique_users']}</code> пользователей"
            )
        if not report["product"]["ai_feature_usage"]:
            lines.append("• Нет данных")
        lines.extend(["", "<b>Музыкальные и сервисные функции</b>"])
        for name, values in report["product"].get("feature_usage", {}).items():
            lines.append(
                f"• {name}: <code>{values['requests']}</code> запросов, "
                f"<code>{values['success']}</code> успешных, "
                f"<code>{values['errors']}</code> ошибок, "
                f"<code>{values['unique_users']}</code> пользователей"
            )
        if not report["product"].get("feature_usage"):
            lines.append("• Нет данных")
        lines.extend(["", "<b>Модели · токены</b>"])
        lines.extend(
            f"• {name}: <code>{DailyReportService._format_number(tokens)}</code>"
            for name, tokens in groq["by_model"].items()
        )
        if not groq["by_model"]:
            lines.append("• Нет данных")
        lines.extend(["", "<b>Источники новых пользователей</b>"])
        lines.extend(
            f"• {name}: <code>{count}</code>"
            for name, count in report["acquisition"][
                "new_users_by_first_source"
            ].items()
        )
        if not report["acquisition"]["new_users_by_first_source"]:
            lines.append("• Нет данных")
        if has_admin_activity:
            lines.extend([
                "",
                "<b>Активность администраторов</b>",
                f"• Запросов и действий: <code>{admin.get('requests', 0)}</code>",
                f"• AI-запросов: <code>{admin.get('ai_requests', 0)}</code>",
                f"• Токенов Groq: <code>{DailyReportService._format_number(admin.get('tokens', 0))}</code>",
            ])
        lines.extend(["", "<b>Модерация</b>"])
        if moderation["available"]:
            lines.extend([
                f"• Мутов: <code>{moderation['mutes']}</code>",
                f"• Блокировок: <code>{moderation['blocks']}</code>",
                (
                    "• Отклонённых спам/лимит-запросов: "
                    f"<code>{moderation['spam_rejections']}</code>"
                ),
            ])
        else:
            lines.append("• Дневные счётчики недоступны")
        return "\n".join(lines)

    def _send_pair(
        self,
        report_day: str,
        report: dict,
        path: Path,
    ) -> None:
        if not self.store.summary_sent(report_day):
            message = _send_with_rate_limit_retry(
                lambda: self.bot.send_message(
                    self.admin_chat_id,
                    self._format_message(report),
                    parse_mode="HTML",
                )
            )
            if (
                message is None
                or getattr(message, "text", None) == DELIVERY_FALLBACK
            ):
                raise RuntimeError("Telegram summary message was not delivered")
            # Telegram and SQLite cannot share a transaction. Persist the
            # acknowledged summary before starting the second delivery step.
            self.store.mark_summary_sent(report_day)

        def send_document():
            with path.open("rb") as document:
                return self.bot.send_document(
                    self.admin_chat_id,
                    document,
                    caption=f"Полный JSON-отчёт Neurovia за {report['date']}",
                )

        document_message = _send_with_rate_limit_retry(send_document)
        if document_message is None:
            raise RuntimeError("Telegram JSON document was not delivered")

    def run_pending(self) -> int:
        """Deliver all overdue reports in order; stop at the first failed day."""
        if not self.admin_chat_id:
            return 0
        now = self._clock().astimezone(BOT_TZ)
        self.store.ensure_backlog(now.date())
        self.store.rotate_files(now.date())
        delivered = 0
        while not self._stop_event.is_set():
            report_day = self.store.claim_next(self._clock())
            if report_day is None:
                break
            try:
                report, path = self.store.load_or_create_report(report_day)
                self._send_pair(report_day, report, path)
            except Exception as exc:
                logger.warning(
                    "daily_report.delivery_failed | day=%s | error=%s",
                    report_day,
                    type(exc).__name__,
                    exc_info=True,
                )
                self.store.finish(report_day, self._clock(), error=exc)
                break
            self.store.finish(report_day, self._clock())
            delivered += 1
            self._stop_event.wait(0.2)
        return delivered
