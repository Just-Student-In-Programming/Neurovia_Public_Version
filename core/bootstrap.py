"""Собирает зависимости приложения и выполняет предварительные проверки среды."""

import html
import logging
import subprocess
import time
from pathlib import Path

from groq import Groq

import config
from core.application import Application
from core.bot import create_bot
from core.lifecycle_client import extract_lifecycle_credentials
from core.maintenance import PeriodicMaintenanceWorker, get_maintenance_state
from core.task_supervisor import TaskSupervisor
from core.request_context import (
    set_update_admission_handler,
    set_update_pre_admission_handler,
)
from core.terminal_console import TerminalConsole
from handlers import (
    is_allowed_silent_admin_command,
    is_allowed_silent_callback,
    register_handlers,
)
from handlers.subscription_handlers import SubscriptionHandlers
from presentation.telegram_delivery import safe_answer_callback_query
from security import RequestGuard
from security.moderation_coordinator import ModerationCoordinator
from services.ai_service import AIService
from services.daily_report_service import DailyReportService
from services.pending_activity_report_service import PendingActivityReportService
from services.groq_usage import set_quota_alert_callback
from services.lyrics_service import LyricsService
from services.music_service import MusicService
from services.subscription_service import SubscriptionService
from storage.history_repository import HistoryRepository
from storage.moderation_repository import ModerationRepository
from storage.sqlite_maintenance import run_default_sqlite_maintenance
from storage.user_repository import UserRepository


logger = logging.getLogger(__name__)


def _cleanup_stale_temp_files(temp_dir: Path, *, max_age_seconds: float = 3600) -> int:
    """Remove stale voice/download artifacts without failing application startup."""
    cutoff = time.time() - max_age_seconds
    removed = 0
    try:
        entries = list(temp_dir.iterdir())
    except OSError:
        logger.warning("Не удалось прочитать временный каталог: %s", temp_dir)
        return removed

    for path in entries:
        if not path.name.startswith(("voice_", "dl_")):
            continue
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            # Antivirus scanners and concurrent file handles can temporarily lock files.
            logger.debug("Пропущен недоступный временный файл: %s", path)
    if removed:
        logger.info("[TEMP][CLEANUP] removed=%s", removed)
    return removed


def _check_program(
    name: str,
    configured_path: str | Path | None,
    executable_name: str,
    version_argument: str,
) -> bool:
    """Проверяет наличие и работоспособность внешней программы."""
    if not configured_path:
        logger.warning(
            "%s не найден. Связанная функциональность может быть недоступна.",
            name,
        )
        return False

    path = Path(configured_path).expanduser()
    if path.is_dir():
        path = path / executable_name

    if not path.is_file():
        logger.warning("%s не найден по пути: %s", name, path)
        return False

    try:
        result = subprocess.run(
            [str(path), version_argument],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        if result.returncode != 0:
            logger.warning(
                "%s найден, но завершился с ошибкой: %s",
                name,
                (result.stderr or result.stdout).strip()[:300],
            )
            return False

        output = result.stdout or result.stderr
        version = next(
            (line.strip() for line in output.splitlines() if line.strip()),
            "версия не определена",
        )
        logger.info("%s доступен: %s", name, version)
        return True

    except subprocess.TimeoutExpired:
        logger.warning("%s не ответил за 5 секунд.", name)
    except OSError:
        logger.exception("Не удалось запустить %s.", name)

    return False


def _check_external_programs() -> None:
    """Проверяет только внешние инструменты, необходимые функциям бота."""
    logger.info("Проверка внешних программ...")

    node_ok = _check_program(
        "Node.js",
        config.NODE_PATH,
        "node.exe",
        "--version",
    )
    ffmpeg_ok = _check_program(
        "FFmpeg",
        config.FFMPEG_PATH,
        "ffmpeg.exe",
        "-version",
    )
    ffprobe_ok = _check_program(
        "FFprobe",
        config.FFPROBE_PATH,
        "ffprobe.exe",
        "-version",
    )

    if not node_ok:
        logger.warning("Доступность поиска YouTube может быть ограничена.")
    if not ffmpeg_ok or not ffprobe_ok:
        logger.warning(
            "Скачивание и конвертация аудио в MP3 могут быть недоступны."
        )


def _admit_update(
    update,
    subscription_handlers,
    moderation_coordinator,
    request_guard,
) -> bool:
    """Applies maintenance precedence before subscription and moderation admission."""
    if get_maintenance_state()["enabled"]:
        return True
    if not subscription_handlers.admit_update(update):
        return False
    if getattr(update, "data", None) == "nvsub:check":
        return True
    return moderation_coordinator.admit_update(update, request_guard)


def create_application() -> Application:
    """Создаёт Telegram-бота, прикладные сервисы и связывает их."""
    lifecycle_credentials = extract_lifecycle_credentials()

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.TEMP_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_temp_files(config.TEMP_DIR)

    _check_external_programs()

    bot = create_bot(config.TELEGRAM_TOKEN)

    def notify_quota_admins(event: dict) -> None:
        if not config.ADMIN_CHAT_ID:
            logger.warning("ADMIN_CHAT_ID не задан: уведомление о квоте не отправлено.")
            return
        model = html.escape(str(event.get("model", "unknown")))
        reason = html.escape(str(event.get("reason", "unknown")))
        source = "провайдер Groq" if event.get("source") == "provider" else "локальный контроль"
        retry_after = event.get("retry_after")
        if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool):
            recovery = f"Ориентировочное восстановление: через {max(1, int(retry_after + 0.999999))} сек."
        else:
            recovery = "Время восстановления неизвестно."
        period = "дневной лимит" if event.get("daily") else "временный лимит"
        bot.send_message(
            config.ADMIN_CHAT_ID,
            (
                "<b>Исчерпана квота Groq</b>\n"
                f"Модель: <code>{model}</code>\n"
                f"Ограничение: <code>{reason}</code> ({period})\n"
                f"Источник: {source}\n"
                f"{recovery}"
            ),
            parse_mode="HTML",
        )


    groq_client = Groq(
        api_key=config.GROQ_API_KEY,
        timeout=45.0,
        max_retries=0,
    )

    music_service = None
    ai_service = None
    task_supervisor = TaskSupervisor()
    try:
        user_repository = UserRepository()
        history_repository = HistoryRepository()

        music_service = MusicService(task_supervisor=task_supervisor)
        music_cache_maintenance_worker = PeriodicMaintenanceWorker(
            music_service.maintenance_cache,
            interval_seconds=15 * 60,
            name="neurovia-music-cache-maintenance",
        )
        lyrics_service = LyricsService(
            client=groq_client,
            cache=getattr(music_service, "_music_cache", None),
        )
        ai_service = AIService(
            client=groq_client,
            history_repository=history_repository,
            task_supervisor=task_supervisor,
        )

        moderation_repository = ModerationRepository()
        moderation_coordinator = ModerationCoordinator(bot, moderation_repository)
        subscription_service = SubscriptionService(bot.get_chat_member)
        subscription_handlers = SubscriptionHandlers(bot, subscription_service)

        def filter_before_admission(update) -> bool:
            """Отсекает Silent Chat до подписки, модерации и учёта запросов."""
            if get_maintenance_state()["enabled"]:
                return True

            callback = update if hasattr(update, "data") else getattr(
                update, "callback_query", None
            )
            if callback is not None:
                callback_message = getattr(callback, "message", None)
                chat_id = getattr(
                    getattr(callback_message, "chat", None), "id", None
                )
                if chat_id in config.SILENT_CHAT_IDS:
                    if is_allowed_silent_callback(callback):
                        return True
                    safe_answer_callback_query(
                        bot,
                        callback.id,
                        "Действие недоступно в этом чате.",
                    )
                    return False
                return True

            message = update if hasattr(update, "chat") else getattr(
                update, "message", None
            )
            if message is not None:
                chat_id = getattr(getattr(message, "chat", None), "id", None)
                if chat_id in config.SILENT_CHAT_IDS:
                    if is_allowed_silent_admin_command(message):
                        logger.debug(
                            "silent_chat.admin_command_allowed | chat=%s user=%s command=%s",
                            chat_id,
                            getattr(getattr(message, "from_user", None), "id", None),
                            (getattr(message, "text", "") or "").split(maxsplit=1)[0][:64],
                        )
                        return True
                    logger.debug(
                        "silent_chat.message_ignored | chat=%s user=%s",
                        chat_id,
                        getattr(getattr(message, "from_user", None), "id", None),
                    )
                    return False
            return True

        set_update_pre_admission_handler(filter_before_admission)

        def audit_request_rejection(actor_id, decision, content_length) -> bool:
            return moderation_coordinator.handle_rejection(
                actor_id,
                decision,
                content_length,
            )

        # Shared admission is counted once at the outer Telegram handler
        # boundary; category RPM and concurrency remain in RequestGuard.
        request_guard = RequestGuard(
            requests_per_minute=config.REQUEST_GUARD_REQUESTS_PER_MINUTE,
            total_requests_per_minute=config.REQUEST_GUARD_TOTAL_RPM,
            request_limits={
                "text": config.REQUEST_GUARD_TEXT_RPM,
                "voice": config.REQUEST_GUARD_VOICE_RPM,
                "photo": config.REQUEST_GUARD_PHOTO_RPM,
                "music": config.REQUEST_GUARD_MUSIC_RPM,
                "music_search": config.REQUEST_GUARD_MUSIC_SEARCH_RPM,
                "sticker": config.REQUEST_GUARD_STICKER_RPM,
            },
            warning_thresholds={
                "text": config.REQUEST_GUARD_TEXT_RPM,
                "photo": config.REQUEST_GUARD_PHOTO_RPM,
                "voice": config.REQUEST_GUARD_VOICE_RPM,
                "music": 5,
                "music_search": config.REQUEST_GUARD_MUSIC_SEARCH_RPM,
                "sticker": config.REQUEST_GUARD_STICKER_RPM,
            },
            exempt_user_ids=config.ADMIN_IDS,
            activity_recorder=moderation_repository.record_activity,
            activity_reclassifier=moderation_repository.reclassify_activity,
            min_interval_seconds=config.REQUEST_GUARD_MIN_INTERVAL_SECONDS,
            on_rejection=audit_request_rejection,
            on_limit_warning=moderation_coordinator.handle_limit_warning,
        )
        def admit_update(update) -> bool:
            return _admit_update(
                update,
                subscription_handlers,
                moderation_coordinator,
                request_guard,
            )

        set_update_admission_handler(admit_update)

        terminal_console = TerminalConsole()

        cancel_music_search = register_handlers(
            bot=bot,
            ai_service=ai_service,
            groq_client=groq_client,
            music_service=music_service,
            lyrics_service=lyrics_service,
            user_repository=user_repository,
            request_guard=request_guard,
            moderation_repository=moderation_repository,
            terminal_console=terminal_console,
            subscription_handlers=subscription_handlers,
        )
        # Register after the shared gate so nvsub:check cannot resume access during maintenance.
        subscription_handlers.register_handlers()

        daily_report_service = DailyReportService(
            bot=bot,
            database_path=config.DATABASE_PATH,
            admin_chat_id=config.ADMIN_CHAT_ID,
        )

        pending_activity_report_service = PendingActivityReportService(
            bot=bot,
            database_path=config.DATABASE_PATH,
            admin_chat_id=config.ADMIN_CHAT_ID,
        )

        application = Application(
            bot=bot,
            groq_client=groq_client,
            music_service=music_service,
            cancel_music_search=cancel_music_search,
            lifecycle_credentials=lifecycle_credentials,
            terminal_console=terminal_console,
            ai_service=ai_service,
            sqlite_maintenance=run_default_sqlite_maintenance,
            is_user_blocked=moderation_repository.is_user_blocked,
            user_repository=user_repository,
            daily_report_service=daily_report_service,
            pending_activity_report_service=pending_activity_report_service,
            maintenance_worker=music_cache_maintenance_worker,
            task_supervisor=task_supervisor,
        )

        set_quota_alert_callback(notify_quota_admins)

        logger.info("Все компоненты Neurovia успешно созданы.")
        return application

    except Exception:
        dependencies_stopped = True

        if ai_service is not None:
            try:
                ai_result = ai_service.shutdown()
                dependencies_stopped = ai_result is not False
            except Exception:
                dependencies_stopped = False
                logger.exception(
                    "Не удалось завершить AIService после ошибки запуска."
                )

        if dependencies_stopped and music_service is not None:
            try:
                music_result = music_service.shutdown()
                dependencies_stopped = music_result is not False
            except Exception:
                dependencies_stopped = False
                logger.exception(
                    "Не удалось закрыть MusicService после ошибки запуска."
                )

        if dependencies_stopped:
            close_client = getattr(groq_client, "close", None)
            if callable(close_client):
                try:
                    close_result = close_client()
                    dependencies_stopped = close_result is not False
                except Exception:
                    dependencies_stopped = False
                    logger.exception(
                        "Не удалось закрыть Groq после ошибки запуска."
                    )

        if dependencies_stopped:
            try:
                maintenance_result = run_default_sqlite_maintenance()
                if maintenance_result is False:
                    logger.error(
                        "SQLite maintenance после ошибки запуска завершилось не полностью."
                    )
            except Exception:
                logger.exception(
                    "Не удалось выполнить SQLite maintenance после ошибки запуска."
                )
        else:
            logger.critical(
                "SQLite maintenance пропущено: после ошибки запуска не подтверждена "
                "остановка всех зависимых сервисов."
            )
        raise
