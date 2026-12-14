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
import stat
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
    def cancellation_requested() -> bool:
        return cancel_file is not None and Path(cancel_file).exists()

    if cancellation_requested():
        print(_paint("[CANCELLED] Остановка отменена; файлы не удалялись.", _YELLOW), flush=True)
        return False
    if pid <= 0:
        return True

    try:
        process = psutil.Process(pid)
    except psutil.NoSuchProcess:
        # The parent may have exited after creating the cancellation marker.
        return not cancellation_requested()

    deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    while True:
        if cancellation_requested():
            print(_paint("[CANCELLED] Остановка отменена; файлы не удалялись.", _YELLOW), flush=True)
            return False
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return False
        try:
            process.wait(timeout=min(0.25, remaining) if remaining is not None else 0.25)
            # Recheck after wait: the marker may have appeared while wait() blocked.
            return not cancellation_requested()
        except psutil.TimeoutExpired:
            continue
        except psutil.NoSuchProcess:
            return not cancellation_requested()
        except psutil.Error:
            logger.exception("Could not verify process exit | pid=%s", pid)
            return False


def _cleanup_targets(project_dir: Path, failed: list | None = None) -> list[Path]:
    """Collect runtime data in deletion priority order; never include project secrets."""
    root = Path(project_dir)
    discovery_failures = failed if failed is not None else []

    def record_failure(path: Path, error: OSError) -> None:
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            relative = str(path)
        discovery_failures.append({
            "path": relative,
            "error": f"{type(error).__name__}: {error}",
        })

    targets: list[Path] = []
    data_dir = root / "storage" / "data"
    try:
        if data_dir.is_dir() and not data_dir.is_symlink():
            for candidate in sorted(data_dir.glob("*.sqlite3*")):
                try:
                    if candidate.is_symlink():
                        record_failure(candidate, OSError("symbolic link not followed"))
                    elif candidate.is_file():
                        targets.append(candidate)
                except OSError as exc:
                    record_failure(candidate, exc)
        elif data_dir.is_symlink():
            record_failure(data_dir, OSError("symbolic link directory not followed"))
    except OSError as exc:
        record_failure(data_dir, exc)

    def collect_tree(directory: Path) -> list[Path]:
        collected: list[Path] = []
        try:
            if directory.is_symlink():
                record_failure(directory, OSError("symbolic link directory not followed"))
                return collected
        except OSError as exc:
            record_failure(directory, exc)
            return collected

        def on_walk_error(error: OSError) -> None:
            if isinstance(error, FileNotFoundError):
                return
            failed_path = Path(error.filename) if error.filename else directory
            record_failure(failed_path, error)

        for current, dirnames, filenames in os.walk(
            directory, topdown=True, followlinks=False, onerror=on_walk_error
        ):
            current_path = Path(current)
            safe_dirs = []
            for dirname in dirnames:
                candidate_dir = current_path / dirname
                try:
                    if candidate_dir.is_symlink():
                        record_failure(
                            candidate_dir,
                            OSError("symbolic link directory not followed"),
                        )
                    else:
                        safe_dirs.append(dirname)
                except OSError as exc:
                    record_failure(candidate_dir, exc)
            dirnames[:] = safe_dirs

            for filename in filenames:
                candidate = current_path / filename
                try:
                    if candidate.is_symlink():
                        record_failure(candidate, OSError("symbolic link not followed"))
                    elif candidate.is_file():
                        collected.append(candidate)
                except OSError as exc:
                    record_failure(candidate, exc)
        return sorted(collected)

    targets.extend(collect_tree(root / "storage" / "reports"))
    targets.extend(collect_tree(root / "temp"))
    targets.extend(collect_tree(root / "logs"))
    return targets


def _path_belongs_to_project(value: str, root: Path) -> bool:
    """Check a path prefix with a directory boundary, not a loose substring."""
    normalized_root = os.path.normcase(str(root.resolve())).replace("\\", "/").rstrip("/")
    normalized_value = os.path.normcase(str(value).strip().strip('"')).replace("\\", "/")
    start = normalized_value.find(normalized_root)
    while start >= 0:
        end = start + len(normalized_root)
        if end == len(normalized_value) or normalized_value[end] == "/":
            return True
        start = normalized_value.find(normalized_root, start + 1)
    return False


def _terminate_orphaned_project_processes(root: Path, failed: list) -> int:
    """Kill known media/runtime children whose executable or command line is in root."""
    terminated = 0
    expected_names = {"ffmpeg.exe", "ffprobe.exe", "node.exe"}
    try:
        processes = psutil.process_iter(["pid", "name", "exe", "cmdline"])
        for process in processes:
            try:
                info = process.info
                name = str(info.get("name") or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
                if name not in expected_names:
                    continue
                exe = str(info.get("exe") or "")
                command_line = info.get("cmdline") or []
                belongs = _path_belongs_to_project(exe, root) if exe else False
                if not belongs:
                    belongs = any(
                        _path_belongs_to_project(str(argument), root)
                        for argument in command_line
                    )
                if not belongs:
                    continue
                pid = int(info.get("pid") or process.pid)
                try:
                    process.kill()
                    process.wait(timeout=2.0)
                    terminated += 1
                except psutil.NoSuchProcess:
                    terminated += 1
                except (psutil.Error, OSError) as exc:
                    failed.append({
                        "path": f"process:{pid}",
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                    logger.warning(
                        "Could not terminate orphaned project process | pid=%s | error_type=%s",
                        pid,
                        type(exc).__name__,
                    )
            except (psutil.Error, OSError, TypeError, ValueError) as exc:
                pid = getattr(process, "pid", "unknown")
                failed.append({
                    "path": f"process:{pid}",
                    "error": f"{type(exc).__name__}: {exc}",
                })
    except psutil.Error as exc:
        failed.append({
            "path": "process:enumeration",
            "error": f"{type(exc).__name__}: {exc}",
        })
        logger.warning(
            "Could not enumerate project child processes | error_type=%s",
            type(exc).__name__,
        )
    return terminated


def _remove_empty_subdirectories(root: Path, failed: list) -> None:
    """Remove empty descendants while preserving each configured root directory."""
    for directory in (
        root / "storage" / "reports",
        root / "temp",
        root / "logs",
    ):
        if not directory.is_dir() or directory.is_symlink():
            continue
        for current, dirnames, _filenames in os.walk(directory, topdown=False):
            for dirname in dirnames:
                candidate = Path(current) / dirname
                try:
                    candidate.rmdir()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    failed.append({
                        "path": candidate.relative_to(root).as_posix(),
                        "error": f"{type(exc).__name__}: {exc}",
                    })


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
    """Wait for both application processes, then shred/remove sensitive project data."""
    if parent_pid <= 0:
        raise ValueError("parent_pid must be positive")
    if retry_count < 1:
        raise ValueError("retry_count must be at least 1")
    if retry_delay < 0:
        raise ValueError("retry_delay must be non-negative")

    root = Path(project_dir).resolve()
    operation_started = time.perf_counter() if started_at is None else started_at
    shutdown_started = time.perf_counter()
    print("\n☢ NEUROVIA / PROTOCOL ZERO", flush=True)
    print(_paint("[01/04] Остановка Neurovia и Control Manager...", _CYAN), flush=True)
    def raise_if_cancelled() -> None:
        if cancel_file is not None and Path(cancel_file).exists():
            raise CleanupCancelled("Cleanup was cancelled by Control Manager.")

    raise_if_cancelled()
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
    raise_if_cancelled()
    shutdown_seconds = time.perf_counter() - shutdown_started
    print(
        _paint(f"[OK] Оба процесса завершены за {shutdown_seconds:.2f} сек.", _GREEN),
        flush=True,
    )
    failed = []
    terminated_children = _terminate_orphaned_project_processes(root, failed)
    print(
        _paint(
            f"[OK] Осиротевшие процессы проекта завершены: {terminated_children}.",
            _GREEN,
        ),
        flush=True,
    )

    resource_check_started = time.perf_counter()
    print(_paint("[02/04] Проверка освобождения ресурсов...", _CYAN), flush=True)
    raise_if_cancelled()
    targets = _cleanup_targets(root, failed)
    raise_if_cancelled()
    target_sizes = {}
    for path in targets:
        try:
            target_sizes[path] = path.stat().st_size
        except (FileNotFoundError, OSError):
            # The deletion attempt remains authoritative; inventory errors do not
            # prevent the remaining files from being processed.
            target_sizes[path] = None
    resource_check_seconds = time.perf_counter() - resource_check_started
    print(
        _paint(f"[OK] Проверка завершена за {resource_check_seconds:.2f} сек.", _GREEN),
        flush=True,
    )

    print(_paint("[03/04] Перезапись и удаление целевых файлов...", _CYAN), flush=True)
    deletion_started = time.perf_counter()
    total_units = sum((size or 1) for size in target_sizes.values())
    total_units = total_units or 1
    completed_units = 0
    removed = []
    retry_queue = list(targets)

    def report_progress(label: str, units: int) -> None:
        percent = min(99, int((completed_units + units) * 100 / total_units))
        _console_progress(percent, label)
        if progress_callback is not None:
            progress_callback(percent, label)

    _console_progress(0, "NEUROVIA / PROTOCOL ZERO — starting")
    max_passes = min(4, retry_count)
    for pass_number in range(max_passes):
        if not retry_queue:
            break
        if pass_number:
            time.sleep(0.5)
        pending = []
        for path in retry_queue:
            raise_if_cancelled()
            relative = path.relative_to(root).as_posix()
            try:
                def on_chunk(written: int, _size: int, *, name=relative):
                    report_progress(f"Удаление {Path(name).name}", written)

                try:
                    removed_size = _shred_and_remove(path, on_chunk)
                except FileNotFoundError:
                    continue
                except PermissionError:
                    # Clear the read-only bit and retry this file immediately.
                    try:
                        os.chmod(path, path.stat().st_mode | stat.S_IWRITE)
                    except FileNotFoundError:
                        continue
                    removed_size = _shred_and_remove(path, on_chunk)
                removed.append({"path": relative, "size_bytes": removed_size})
                completed_units += removed_size or 1
            except FileNotFoundError:
                continue
            except OSError as exc:
                pending.append((path, exc))
            except Exception as exc:
                failed.append({
                    "path": relative,
                    "error": f"{type(exc).__name__}: {exc}",
                })
                logger.exception("Failed to process cleanup target: %s", relative)
        retry_queue = [path for path, _error in pending]
        if pass_number + 1 == max_passes:
            for path, error in pending:
                failed.append({
                    "path": path.relative_to(root).as_posix(),
                    "error": f"{type(error).__name__}: {error}",
                })
                logger.warning(
                    "Cleanup target remained unavailable after %s passes | path=%s",
                    max_passes,
                    path.relative_to(root).as_posix(),
                )

    _remove_empty_subdirectories(root, failed)

    # A failure to create a fresh log must not discard completed deletion results.
    fresh_log = None
    log_handler = None
    try:
        log_dir = root / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        fresh_log = log_dir / "panic_cleanup.log"
        log_handler = logging.FileHandler(fresh_log, encoding="utf-8")
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
            handlers=[log_handler],
            force=True,
        )
    except Exception as exc:
        if log_handler is not None:
            log_handler.close()
        failed.append({
            "path": "logs/panic_cleanup.log",
            "error": f"{type(exc).__name__}: {exc}",
        })
        logger.error(
            "Could not create fresh cleanup log | error_type=%s",
            type(exc).__name__,
        )
        fresh_log = None

    for item in removed:
        logger.info(
            "Removed file | path=%s | size_bytes=%s",
            item["path"],
            item["size_bytes"],
        )
    for item in failed:
        logger.error(
            "Cleanup failed | path=%s | error=%s",
            item["path"],
            item["error"],
        )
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
    final_percent = (
        100
        if success
        else min(99, int(completed_units * 100 / total_units))
    )
    _console_progress(
        final_percent,
        "Очистка завершена" if success else "Очистка завершена с ошибками",
    )
    _finish_progress_line()
    return {
        "success": success,
        "removed": removed,
        "failed": failed,
        "total_bytes_removed": sum(item["size_bytes"] for item in removed),
        "fresh_log": str(fresh_log) if fresh_log is not None else None,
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


def _category_result(label: str, prefix: str, removed: list, failed: list) -> str:
    normalized_prefix = prefix.replace("\\", "/").rstrip("/")
    is_directory = prefix.endswith("/")

    def matches(item: dict) -> bool:
        path = str(item.get("path", "")).replace("\\", "/")
        return (
            path == normalized_prefix or path.startswith(normalized_prefix + "/")
            if is_directory
            else path == normalized_prefix
        )

    removed_items = [item for item in removed if matches(item)]
    failed_items = [item for item in failed if matches(item)]
    removed_bytes = sum(item.get("size_bytes", 0) for item in removed_items)
    if failed_items:
        state = "частично обработана" if removed_items else "не обработана"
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
        "Конфигурация (.env) сохранена; Neurovia готова к повторному запуску",
        "<b>Базы данных</b>",
        _database_result("Основная БД", "neurovia.sqlite3", removed, failed),
        _database_result("Музыкальный кэш", "music_cache.sqlite3", removed, failed),
        "<b>Архивы и временные файлы</b>",
        _category_result("Архив ежедневных отчётов", "storage/reports/", removed, failed),
        _category_result("Временные медиафайлы", "temp/", removed, failed),
        _category_result("Журналы", "logs/", removed, failed),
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
    fresh_log = result.get("fresh_log")
    lines.append("")
    if fresh_log:
        lines.append(
            f"📝 Подробный журнал: <code>{html.escape(str(fresh_log))}</code>"
        )
    else:
        lines.append("⚠️ Локальный журнал создать не удалось.")
    lines.extend([
        "",
        "Основной бот и Control Manager оставлены остановленными.",
        "Системные переменные окружения, резервные копии и внешние хранилища не затрагиваются.",
        "Перезапись файлов — best effort: SSD, snapshots и резервные копии могут сохранять остаточные копии.",
        "Если ключи были раскрыты, отзови их у соответствующих провайдеров: удаление файла не аннулирует ключи.",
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
            try:
                args.cancel_file.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove cleanup cancellation marker.")
        print(_paint("[CANCELLED] Очистка отменена. Данные сохранены.", _YELLOW), flush=True)
        _pause_console()
        return 2
    except Exception as exc:
        fresh_log = None
        try:
            log_path = root / "logs" / "panic_cleanup.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            logging.basicConfig(
                filename=log_path,
                level=logging.ERROR,
                format="%(asctime)s | %(levelname)s | %(message)s",
                force=True,
            )
            fresh_log = log_path
            logger.exception("Emergency cleanup worker failed.")
        except Exception as log_exc:
            logger.error(
                "Emergency cleanup failed and local logging is unavailable | "
                "cleanup_error_type=%s | log_error_type=%s",
                type(exc).__name__,
                type(log_exc).__name__,
            )
        failure_lines = [
            "☢️ <b>NEUROVIA · PROTOCOL ZERO</b>",
            "",
            "❌ <b>ОЧИСТКА ПРЕРВАНА — СОСТОЯНИЕ ДАННЫХ ТРЕБУЕТ ПРОВЕРКИ</b>",
            f"Тип ошибки: <code>{html.escape(type(exc).__name__)}</code>",
        ]
        if fresh_log is not None:
            failure_lines.append("Детали сохранены: <code>logs/panic_cleanup.log</code>.")
        else:
            failure_lines.append("Локальный журнал создать не удалось.")
        failure_lines.extend([
            "",
            "Операция могла успеть удалить часть файлов. Не запускай Neurovia до проверки.",
        ])
        failure_report = "\n".join(failure_lines)
        sent = _send_telegram_report(root, failure_report)
        logger.error("Failure notification sent=%s", sent)
        print(_paint("\n[FAILED] Cleanup worker could not complete.", _RED), flush=True)
        if fresh_log is not None:
            print(_paint(f"Новый журнал: {fresh_log}", _GRAY), flush=True)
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
