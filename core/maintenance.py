"""Хранит состояние режима обслуживания, общего для обработчиков основного бота."""

from threading import RLock
from datetime import datetime, timezone

_lock = RLock()
_enabled = False
_started_at = None


def set_maintenance_mode(enabled: bool) -> dict:
    """Включает или отключает режим обслуживания и возвращает обновлённое состояние."""
    global _enabled, _started_at
    with _lock:
        enabled = bool(enabled)
        if enabled and not _enabled:
            _started_at = datetime.now(timezone.utc).isoformat()
        elif not enabled:
            _started_at = None
        _enabled = enabled
        return {"enabled": _enabled, "started_at": _started_at}


def get_maintenance_state() -> dict:
    """Возвращает текущее состояние режима обслуживания."""
    with _lock:
        return {"enabled": _enabled, "started_at": _started_at}
