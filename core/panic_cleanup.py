"""Изолированный исполнитель аварийной очистки по команде /wipe.

Ожидает завершения Control Manager, показывает ход обработки файлов в отдельной
консоли, создаёт новый журнал очистки и отправляет итоговый отчёт через Telegram
без запуска основного бота и polling.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import signal
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import psutil
import truststore
from dotenv import dotenv_values


logger = logging.getLogger("neurovia.panic_cleanup")
logger.addHandler(logging.NullHandler())
_CHUNK_SIZE = 64 * 1024

_RED = "\033[91m"
_GREEN = "\033[92m"
_YELLOW = "\033[93m"
_CYAN = "\033[96m"
_GRAY = "\033[90m"
_BOLD = "\033[1m"
_RESET = "\033[0m"
_CLEAR_LINE = "\033[K"

if os.name == "nt":
    os.system("")


def _paint(value: str, color: str) -> str:
    return f"{color}{value}{_RESET}" if getattr(sys.stdout, "isatty", lambda: False)() else value


class CleanupCancelled(Exception):
    """Возникает, если контроллер отменил очистку до удаления файлов."""


def _wait_for_process_exit(
    pid: int,
    *,
    timeout: float | None = None,
    cancel_file: str | Path | None = None,
) -> bool:
    """Wait without killing either process; cancellation never touches user data."""
    if pid <= 0:
        return True
    process = None
    try:
        process = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return True

    deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    while True:
        if cancel_file is not None and Path(cancel_file).exists():
            print(_paint("[CANCELLED] Остановка отменена; файлы не удалялись.", _YELLOW), flush=True)
            return False
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return False
        try:
            process.wait(timeout=min(0.25, remaining) if remaining is not None else 0.25)
            return True
        except psutil.TimeoutExpired:
            continue
        except psutil.NoSuchProcess:
            return True
        except psutil.Error:
            logger.exception("Could not verify process exit | pid=%s", pid)
            return False


def _cleanup_targets(project_dir: Path) -> list[Path]:
    data_dir = project_dir / "storage" / "data"
    database_files = []
    for database in (
        data_dir / "neurovia.sqlite3",
        data_dir / "music_cache.sqlite3",
    ):
        database_files.extend(
            Path(str(database) + suffix)
            for suffix in ("", "-wal", "-shm", "-journal")
        )
    log_dir = project_dir / "logs"
    log_files = (
        sorted(path for path in log_dir.rglob("*") if path.is_file() and not path.is_symlink())
        if log_dir.exists()
        else []
    )
    return [path for path in database_files if path.is_file() and not path.is_symlink()] + log_files


def _render_bar(percent: int, width: int = 18) -> str:
    filled = max(0, min(width, int(width * percent / 100)))
    return "█" * filled + "░" * (width - filled)


def _console_progress(percent: int, label: str) -> None:
    color = _GREEN if percent >= 100 else _RED
    line = f"[{_paint(_render_bar(percent), color)}] {_paint(f'{percent:3d}%', _BOLD)}  {_paint(label[:42], _CYAN)}"
    sys.stdout.write(f"\r{line}{_CLEAR_LINE}")
    sys.stdout.flush()


def _finish_progress_line() -> None:
    """Оставляет итоговый прогресс видимым и переводит вывод на следующую строку."""
    sys.stdout.write("\n")
    sys.stdout.flush()


def _shred_and_remove(path: Path, progress_callback=None) -> int:
    """Overwrite a regular file in chunks, fsync, then unlink it.

    This is best-effort overwrite, not a guarantee of physical erasure on SSDs,
    copy-on-write filesystems, snapshots, or backups.
    """
    size = path.stat().st_size
    written = 0
    if size:
        with path.open("r+b", buffering=0) as stream:
            while written < size:
                amount = min(_CHUNK_SIZE, size - written)
                stream.write(os.urandom(amount))
                written += amount
                if progress_callback is not None:
                    progress_callback(written, size)
            stream.flush()
            os.fsync(stream.fileno())
    path.unlink()
    return size


def _send_telegram_report(project_dir: Path, report: str) -> bool:
    """Отправляет отчёт напрямую через Bot API, не запуская бота и polling."""
    values = dotenv_values(project_dir / ".env")
    token = str(os.getenv("CONTROL_BOT_TOKEN") or values.get("CONTROL_BOT_TOKEN") or "").strip()
    chat_id = str(os.getenv("ADMIN_CHAT_ID") or values.get("ADMIN_CHAT_ID") or "").strip()
    if not token or not chat_id:
        logger.error("Telegram report skipped: CONTROL_BOT_TOKEN or ADMIN_CHAT_ID is missing.")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": report, "parse_mode": "HTML"}
    ).encode("utf-8")
    request = urllib.request.Request(url, data=payload, method="POST")
    # Используем системное хранилище доверенных сертификатов, включая корпоративные
    # и антивирусные корневые сертификаты, сохраняя проверку сертификата и хоста.
    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=10, context=context) as response:
                if not 200 <= response.status < 300:
                    logger.warning("Telegram returned HTTP status %s.", response.status)
                else:
                    try:
                        payload_result = json.loads(response.read().decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
                        payload_result = None
                    if isinstance(payload_result, dict) and payload_result.get("ok") is True:
                        return True
                    logger.warning(
                        "Telegram rejected cleanup notification | http_status=%s | description=%s",
                        response.status,
                        payload_result.get("description", "invalid API response")
                        if isinstance(payload_result, dict)
                        else "invalid API response",
                    )
        except (OSError, urllib.error.URLError, ssl.SSLError):
            logger.warning("Telegram cleanup notification attempt %s/3 failed.", attempt + 1, exc_info=True)
        if attempt < 2:
            time.sleep(2 * (attempt + 1))
    logger.error("Telegram cleanup notification failed after 3 attempts.")
    return False


def cleanup_after_parent_exit(
    parent_pid: int,
    project_dir: str | Path,
    *,
    main_pid: int | None = None,
    cancel_file: str | Path | None = None,
    started_at: float | None = None,
    wait_timeout: float | None = None,
    retry_count: int = 40,
    retry_delay: float = 0.25,
    progress_callback=None,
) -> dict:
    """Wait for both application processes, then shred/remove agreed DB/log files."""
    if parent_pid <= 0:
        raise ValueError("parent_pid must be positive")
    root = Path(project_dir).resolve()
    operation_started = time.perf_counter() if started_at is None else started_at
    shutdown_started = time.perf_counter()
    print("\n☢ NEUROVIA / PROTOCOL ZERO", flush=True)
    print(_paint("[01/04] Остановка Neurovia и Control Manager...", _CYAN), flush=True)
    if not _wait_for_process_exit(
        parent_pid, timeout=wait_timeout, cancel_file=cancel_file
    ):
        if cancel_file is not None and Path(cancel_file).exists():
            raise CleanupCancelled("Cleanup was cancelled by Control Manager.")
        raise TimeoutError("Control Manager did not exit; cleanup was not started.")
    if main_pid and main_pid != parent_pid and not _wait_for_process_exit(
        main_pid, timeout=wait_timeout, cancel_file=cancel_file
    ):
        if cancel_file is not None and Path(cancel_file).exists():
            raise CleanupCancelled("Cleanup was cancelled by Control Manager.")
        raise TimeoutError("Neurovia did not exit; cleanup was not started.")
    shutdown_seconds = time.perf_counter() - shutdown_started
    print(_paint(f"[OK] Оба процесса завершены за {shutdown_seconds:.2f} сек.", _GREEN), flush=True)

    resource_check_started = time.perf_counter()
    print(_paint("[02/04] Проверка освобождения ресурсов...", _CYAN), flush=True)
    targets = _cleanup_targets(root)
    total_bytes = sum(path.stat().st_size for path in targets if path.exists())
    resource_check_seconds = time.perf_counter() - resource_check_started
    print(_paint(f"[OK] Проверка завершена за {resource_check_seconds:.2f} сек.", _GREEN), flush=True)
    print(_paint("[03/04] Перезапись и удаление целевых файлов...", _CYAN), flush=True)
    deletion_started = time.perf_counter()
    total_units = total_bytes or len(targets) or 1
    completed_units = 0
    removed = []
    failed = []

    def report_progress(label: str, units: int) -> None:
        percent = min(99, int((completed_units + units) * 100 / total_units))
        _console_progress(percent, label)
        if progress_callback is not None:
            progress_callback(percent, label)

    _console_progress(0, "NEUROVIA / PROTOCOL ZERO — starting")
    for path in targets:
        try:
            if not path.exists():
                continue
            relative = path.relative_to(root).as_posix()
            size = path.stat().st_size
            if size:
                def on_chunk(written: int, _size: int, *, name=relative):
                    report_progress(f"Удаление {Path(name).name}", written)
                for attempt in range(retry_count):
                    try:
                        _shred_and_remove(path, on_chunk)
                        break
                    except OSError:
                        if attempt + 1 == retry_count:
                            raise
                        time.sleep(retry_delay)
            else:
                for attempt in range(retry_count):
                    try:
                        path.unlink(missing_ok=True)
                        break
                    except OSError:
                        if attempt + 1 == retry_count:
                            raise
                        time.sleep(retry_delay)
            removed.append({"path": relative, "size_bytes": size})
            completed_units += size or 1
            # Подробные размеры файлов записываем в журнал очистки, а не в консоль.
        except Exception as exc:
            failed.append({"path": str(path), "error": str(exc)})
            logger.exception("Failed to process cleanup target: %s", path)

    # Создаём новый каталог логов только после обработки всех старых журналов.
    log_dir = root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    fresh_log = log_dir / "panic_cleanup.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        handlers=[logging.FileHandler(fresh_log, encoding="utf-8")],
        force=True,
    )
    for item in removed:
        logger.info("Removed file | path=%s | size_bytes=%s", item["path"], item["size_bytes"])
    for item in failed:
        logger.error("Cleanup failed | path=%s | error=%s", item["path"], item["error"])
    logger.info(
        "Cleanup finished: removed=%s failed=%s",
        len(removed),
        len(failed),
    )

    success = not failed
    deletion_seconds = time.perf_counter() - deletion_started
    timings = {
        "shutdown": shutdown_seconds,
        "resource_check": resource_check_seconds,
        "deletion": deletion_seconds,
    }
    final_percent = 100 if success else min(99, int(completed_units * 100 / total_units))
    _console_progress(final_percent, "Очистка завершена" if success else "Очистка завершена с ошибками")
    _finish_progress_line()
    return {
        "success": success,
        "removed": removed,
        "failed": failed,
        "total_bytes_removed": sum(item["size_bytes"] for item in removed),
        "fresh_log": str(fresh_log),
        "timings": timings,
        "total_seconds": time.perf_counter() - operation_started,
    }


def _format_size(size_bytes: int) -> str:
    value = float(max(0, size_bytes))
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if value < 1024 or unit == "ТБ":
            return f"{value:.1f} {unit}" if unit != "Б" else f"{int(value)} {unit}"
        value /= 1024
    return f"{value:.1f} ТБ"


def _database_result(label: str, filename: str, removed: list, failed: list) -> str:
    prefix = f"storage/data/{filename}"
    removed_items = [item for item in removed if str(item["path"]).startswith(prefix)]
    failed_items = [item for item in failed if str(item["path"]).replace("\\", "/").endswith(filename)
                    or f"{prefix}-" in str(item["path"]).replace("\\", "/")]
    removed_bytes = sum(item["size_bytes"] for item in removed_items)
    if failed_items:
        state = "частично обработана" if removed_items else "не удалена"
    elif removed_items:
        state = "удалена"
    else:
        state = "не обнаружена"
    return (
        f"• <b>{label}:</b> {state} "
        f"(<code>{len(removed_items)}</code> файлов, {_format_size(removed_bytes)})"
    )


def _format_telegram_report(result: dict) -> str:
    removed = result.get("removed", [])
    failed = result.get("failed", [])
    success = bool(result.get("success")) and not failed
    status = (
        "✅ <b>ОЧИСТКА УСПЕШНО ЗАВЕРШЕНА</b>"
        if success
        else "⚠️ <b>ОЧИСТКА ЗАВЕРШЕНА НЕ ПОЛНОСТЬЮ</b>"
    )
    removed_bytes = result.get(
        "total_bytes_removed",
        sum(item.get("size_bytes", 0) for item in removed),
    )
    lines = [
        "☢️ <b>NEUROVIA · PROTOCOL ZERO</b>",
        "<i>Отчёт об экстренной очистке данных</i>",
        "",
        status,
        "",
        "<b>Базы данных</b>",
        _database_result("Основная БД", "neurovia.sqlite3", removed, failed),
        _database_result("Музыкальный кэш", "music_cache.sqlite3", removed, failed),
        "",
        "<b>Итоги операции</b>",
        f"• Удалено файлов: <code>{len(removed)}</code>",
        f"• Объём удалённых файлов: <code>{_format_size(removed_bytes)}</code>",
        f"• Ошибок: <code>{len(failed)}</code>",
    ]
    timings = result.get("timings", {})
    if timings:
        lines.extend([
            "",
            "<b>Время выполнения</b>",
            f"• Остановка процессов: <code>{timings.get('shutdown', 0):.2f} сек.</code>",
            f"• Проверка ресурсов: <code>{timings.get('resource_check', 0):.2f} сек.</code>",
            f"• Удаление файлов: <code>{timings.get('deletion', 0):.2f} сек.</code>",
            f"• Всего: <code>{result.get('total_seconds', 0):.2f} сек.</code>",
        ])
    if failed:
        lines.extend(["", "<b>Не удалось обработать</b>"])
        for item in failed[:6]:
            path = html.escape(str(item.get("path", "неизвестный файл"))[:100])
            error = html.escape(str(item.get("error", "неизвестная ошибка"))[:160])
            lines.append(f"• <code>{path}</code> — {error}")
        if len(failed) > 6:
            lines.append(f"… и ещё {len(failed) - 6} ошибок")
    log_path = html.escape(str(result.get("fresh_log", "logs/panic_cleanup.log")))
    lines.extend([
        "",
        f"📝 Подробный журнал: <code>{log_path}</code>",
        "",
        "Данные обработаны. Основной бот и Control Manager оставлены остановленными.",
    ])
    return "\n".join(lines)


def _pause_console() -> None:
    try:
        input("Нажми Enter, чтобы закрыть окно протокола...")
    except EOFError:
        pass


def main() -> int:
    """Разбирает параметры запуска и выполняет очистку после завершения контроллера."""
    # Не позволяем случайному прерыванию в консоли оборвать разрушительную операцию.
    # Процесс по-прежнему можно завершить извне, например через Диспетчер задач.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, signal.SIG_IGN)
    parser = argparse.ArgumentParser()
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--main-pid", type=int, default=0)
    parser.add_argument("--cancel-file", type=Path)
    parser.add_argument("--started-at", type=float)
    parser.add_argument("--project-dir", type=Path, required=True)
    args = parser.parse_args()
    root = args.project_dir.resolve()
    try:
        result = cleanup_after_parent_exit(
            args.parent_pid,
            root,
            main_pid=args.main_pid,
            cancel_file=args.cancel_file,
            started_at=args.started_at,
        )
    except CleanupCancelled:
        if args.cancel_file is not None:
            args.cancel_file.unlink(missing_ok=True)
        print(_paint("[CANCELLED] Очистка отменена. Данные сохранены.", _YELLOW), flush=True)
        _pause_console()
        return 2
    except Exception as exc:
        root.joinpath("logs").mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            filename=root / "logs" / "panic_cleanup.log",
            level=logging.ERROR,
            format="%(asctime)s | %(levelname)s | %(message)s",
            force=True,
        )
        logger.exception("Emergency cleanup worker failed.")
        failure_report = (
            "☢️ <b>NEUROVIA · PROTOCOL ZERO</b>\n\n"
            "❌ <b>ОЧИСТКА НЕ ЗАВЕРШЕНА</b>\n"
            f"Тип ошибки: <code>{html.escape(type(exc).__name__)}</code>\n"
            "Детали сохранены в локальном журнале: "
            "<code>logs/panic_cleanup.log</code>.\n\n"
            "Не запускай Neurovia до проверки состояния данных."
        )
        sent = _send_telegram_report(root, failure_report)
        logger.error("Failure notification sent=%s", sent)
        print(_paint("\n[FAILED] Cleanup worker could not complete.", _RED), flush=True)
        print(_paint(f"Новый журнал: {root / 'logs' / 'panic_cleanup.log'}", _GRAY), flush=True)
        _pause_console()
        return 1

    report = _format_telegram_report(result)
    notification_started = time.perf_counter()
    print(_paint("[04/04] Отправка уведомления в Telegram...", _CYAN), flush=True)
    sent = _send_telegram_report(root, report)
    notification_seconds = time.perf_counter() - notification_started
    total_seconds = (
        time.perf_counter() - args.started_at
        if args.started_at is not None
        else result.get("total_seconds", 0.0) + notification_seconds
    )
    logger.info(
        "Telegram cleanup notification sent=%s | notification_seconds=%.3f | total_seconds=%.3f",
        sent,
        notification_seconds,
        total_seconds,
    )
    notification_status = "ОТПРАВЛЕНО" if sent else "НЕ ОТПРАВЛЕНО"
    notification_color = _GREEN if sent else _YELLOW
    print(_paint(f"[OK] Уведомление Telegram: {notification_status} ({notification_seconds:.2f} сек.)" if sent else f"[WARN] Уведомление Telegram: {notification_status} ({notification_seconds:.2f} сек.)", notification_color), flush=True)
    timings = result.get("timings", {})
    print(_paint(
        "Время этапов: "
        f"остановка {timings.get('shutdown', 0):.2f} сек. · "
        f"ресурсы {timings.get('resource_check', 0):.2f} сек. · "
        f"удаление {timings.get('deletion', 0):.2f} сек. · "
        f"Telegram {notification_seconds:.2f} сек.",
        _GRAY,
    ), flush=True)
    print(_paint(f"ОБЩЕЕ ВРЕМЯ: {total_seconds:.2f} сек.", _BOLD), flush=True)
    print(_paint(f"Новый журнал: {root / 'logs' / 'panic_cleanup.log'}", _GRAY), flush=True)
    print(_paint("✔ PROTOCOL ZERO COMPLETE" if result["success"] and sent else "⚠ PROTOCOL ZERO FINISHED WITH WARNINGS", _GREEN if result["success"] and sent else _YELLOW), flush=True)
    _pause_console()
    return 0 if result["success"] and sent else 1


if __name__ == "__main__":
    raise SystemExit(main())
