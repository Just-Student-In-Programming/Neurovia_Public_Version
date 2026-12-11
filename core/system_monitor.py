"""Собирает показатели ресурсов процесса и системы для команд просмотра состояния."""
from __future__ import annotations
from pathlib import Path
import time
import psutil

from core.timezone_config import BOT_TZ
from core.time_utils import format_tg_datetime

MOSCOW_TZ = BOT_TZ

def format_uptime(seconds: float) -> str:
    """Преобразует длительность работы в компактную строку дней, часов и минут."""
    total = max(0, int(seconds))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, _ = divmod(remainder, 60)
    return f"{days}д {hours:02d}ч {minutes:02d}м"

def _main_application_process(pid: int):
    """Возвращает процесс с PID, переданным супервизором.

    ProcessSupervisor запускает main.py напрямую через subprocess.Popen, поэтому
    его PID уже является PID основного приложения. Поиск дочерних процессов опасен:
    при вызове из Control Manager он может выбрать процесс Neurovia и вернуть
    одинаковые PID и метрики для двух разных процессов.
    """
    return psutil.Process(int(pid))


def resolve_process_pid(pid: int | None) -> int | None:
    """Возвращает PID без изменений: супервизор уже отслеживает нужный процесс."""
    if not pid:
        return None
    try:
        return int(psutil.Process(int(pid)).pid)
    except (psutil.Error, OSError, ValueError, AttributeError):
        return int(pid)


NEUROVIA_MEMORY_WARNING_MB = 300.0


def _safe_process_snapshot(pid: int | None) -> tuple[str, float | None]:
    if not pid:
        return "н/д", None
    try:
        process = psutil.Process(int(pid))
        cpu = process.cpu_percent(interval=0.1)
        memory_mb = process.memory_info().rss / (1024 * 1024)
        return f"{cpu:.1f}%", memory_mb
    except (psutil.Error, OSError, ValueError):
        return "н/д", None


def _safe_process_metrics(pid: int | None) -> tuple[str, str]:
    cpu, memory_mb = _safe_process_snapshot(pid)
    return cpu, f"{memory_mb:.0f} МБ" if memory_mb is not None else "н/д"


def _severity(value: float, warning: float = 80, critical: float = 90) -> tuple[str, str | None]:
    if value >= critical:
        return "🔴", "CRITICAL"
    if value >= warning:
        return "🟡", "WARNING"
    return "🟢", None

def collect_resource_lines(processes: list[tuple[str, int | None]]) -> tuple[list[str], list[str], list[str]]:
    """Возвращает строки ресурсов системы и процессов, а также предупреждения о порогах."""
    warnings: list[str] = []
    lines: list[str] = []
    try:
        cpu_percent = psutil.cpu_percent(interval=0.1)
        memory = psutil.virtual_memory()
        disk_root = Path.cwd().anchor or str(Path.cwd())
        disk = psutil.disk_usage(disk_root)
        cpu_icon, cpu_state = _severity(cpu_percent)
        # На рабочей станции Windows с 8 ГБ памяти загрузка 80% возможна в обычном режиме.
        # Критическим остаётся порог 90%, предупреждение начинаем с 88%.
        ram_icon, ram_state = _severity(memory.percent, warning=88, critical=90)
        disk_icon, disk_state = _severity(disk.percent)
        lines.extend([
            f"{cpu_icon} CPU системы: {cpu_percent:.0f}%",
            f"{ram_icon} RAM системы: {memory.used / (1024 ** 3):.1f} / {memory.total / (1024 ** 3):.1f} ГБ ({memory.percent:.0f}%)",
            f"{disk_icon} Диск ({disk_root}): {disk.percent:.0f}% занято",
        ])
        for label, state in (("Высокая загрузка CPU", cpu_state), ("Высокое использование RAM", ram_state), ("Мало свободного места на диске", disk_state)):
            if state:
                warnings.append(f"{state}: {label}")
    except (psutil.Error, OSError):
        lines.append("⚪ Ресурсы системы: не удалось получить данные")
        warnings.append("UNKNOWN: Метрики ресурсов недоступны")
    process_lines: list[str] = []
    for label, pid in processes:
        if pid is None:
            process_lines.append(f"• {label}: не запущен")
            continue
        actual_pid = resolve_process_pid(pid)
        cpu, memory_mb = _safe_process_snapshot(actual_pid)
        memory_label = f"{memory_mb:.0f} МБ" if memory_mb is not None else "н/д"
        if (
            memory_mb is not None
            and str(label).strip().lower().startswith("neurovia")
            and memory_mb >= NEUROVIA_MEMORY_WARNING_MB
        ):
            memory_label = f"🟡 {memory_label}"
            warnings.append(
                f"WARNING: Neurovia использует много памяти ({memory_mb:.0f} МБ; порог 300 МБ)"
            )
        process_lines.append(f"• {label} (PID {actual_pid}): CPU {cpu} | RAM {memory_label}")
    return lines, process_lines, warnings

def local_timestamp() -> str:
    """Возвращает стабильную временную метку в часовом поясе бота независимо от имени зоны в Windows."""
    return format_tg_datetime()
