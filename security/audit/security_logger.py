"""Структурированное журналирование событий безопасности без содержимого сообщений."""

import json
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core.timezone_config import BOT_TZ


class SecurityLogger:
    """Записывает структурированные события безопасности в ежедневные JSONL-файлы.

    Вызывающие компоненты передают только эксплуатационные метаданные. Тексты
    сообщений, учётные данные, токены и содержимое файлов передавать запрещено.
    """

    _ALLOWED_CATEGORIES = {
        "ACCESS", "COMMAND", "NETWORK", "PROCESS", "FIREWALL",
        "STORAGE", "SERVICE", "SYSTEM", "REQUEST",
    }
    _ALLOWED_SEVERITIES = {"INFO", "WARNING", "ERROR", "CRITICAL"}
    _ALLOWED_OUTCOMES = {"ALLOWED", "DENIED", "DETECTED", "FAILED", "COMPLETED"}

    def __init__(self, log_directory: str | Path) -> None:
        self._directory = Path(log_directory) / "security"
        self._lock = threading.Lock()
        self._logger = logging.getLogger("neurovia.security")
        self._last_retention_cleanup: str | None = None
        self._retention_days = 30

    def record(
        self,
        *,
        category: str,
        severity: str,
        source: str,
        description: str,
        outcome: str,
        actor_id: int | str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Добавляет проверенное событие и возвращает его уникальный идентификатор."""

        category = category.upper()
        severity = severity.upper()
        outcome = outcome.upper()
        if category not in self._ALLOWED_CATEGORIES:
            raise ValueError("Unsupported security event category")
        if severity not in self._ALLOWED_SEVERITIES:
            raise ValueError("Unsupported security event severity")
        if outcome not in self._ALLOWED_OUTCOMES:
            raise ValueError("Unsupported security event outcome")

        event_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc)
        local_now = now.astimezone(BOT_TZ)
        safe_metadata = self._sanitize_metadata(metadata or {})
        event = {
            "timestamp": now.isoformat(timespec="seconds"),
            "event_id": event_id,
            "category": category,
            "severity": severity,
            "source": str(source)[:80],
            "description": str(description)[:500],
            "outcome": outcome,
            "actor_id": str(actor_id)[:64] if actor_id is not None else None,
            "metadata": safe_metadata,
        }

        try:
            self._directory.mkdir(parents=True, exist_ok=True)
            path = self._directory / f"security-{local_now:%Y-%m-%d}.jsonl"
            serialized = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
            with self._lock:
                day_key = local_now.date().isoformat()
                if self._last_retention_cleanup != day_key:
                    self._cleanup_old_logs(local_now.date())
                    self._last_retention_cleanup = day_key
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(serialized + "\n")
        except OSError:
            self._logger.exception("Не удалось записать событие Security.")
            raise

        return event_id

    def _cleanup_old_logs(self, today) -> None:
        """Удаляет только ежедневные файлы этого журнала старше срока хранения."""
        cutoff = today - timedelta(days=self._retention_days)
        try:
            for path in self._directory.glob("security-????-??-??.jsonl"):
                try:
                    file_date = datetime.strptime(
                        path.stem.removeprefix("security-"),
                        "%Y-%m-%d",
                    ).date()
                except ValueError:
                    continue
                if file_date < cutoff:
                    path.unlink(missing_ok=True)
        except OSError:
            self._logger.exception("Не удалось выполнить очистку старых Security log.")

    def read_recent(
        self,
        *,
        limit: int = 10,
        category: str | None = None,
        minimum_severity: str | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает ограниченный список последних событий безопасности, начиная с новых.

        Читаются только ежедневные JSONL-файлы этого журнала. Объём чтения каждого
        файла ограничен, чтобы большой или повреждённый журнал не вызвал чрезмерную нагрузку.
        """
        limit = max(1, min(int(limit), 25))
        category_filter = category.upper() if category else None
        severity_filter = minimum_severity.upper() if minimum_severity else None
        if category_filter is not None and category_filter not in self._ALLOWED_CATEGORIES:
            raise ValueError("Unsupported security event category")
        severity_order = {"INFO": 0, "WARNING": 1, "ERROR": 2, "CRITICAL": 3}
        if severity_filter is not None and severity_filter not in severity_order:
            raise ValueError("Unsupported minimum severity")

        try:
            paths = sorted(
                self._directory.glob("security-????-??-??.jsonl"),
                reverse=True,
            )[:7]
        except OSError:
            self._logger.exception("Не удалось получить список Security log.")
            return []

        events: list[dict[str, Any]] = []
        for path in paths:
            try:
                with path.open("rb") as stream:
                    stream.seek(0, 2)
                    size = stream.tell()
                    stream.seek(max(0, size - 256 * 1024))
                    chunk = stream.read(256 * 1024).decode("utf-8", errors="replace")
            except OSError:
                self._logger.exception("Не удалось прочитать Security log.")
                continue

            lines = chunk.splitlines()
            if size > 256 * 1024 and lines:
                lines = lines[1:]  # Ignore a potentially truncated first record.
            for line in reversed(lines):
                try:
                    event = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("category") not in self._ALLOWED_CATEGORIES:
                    continue
                if event.get("severity") not in self._ALLOWED_SEVERITIES:
                    continue
                if category_filter and event.get("category") != category_filter:
                    continue
                if (
                    severity_filter
                    and severity_order[event["severity"]] < severity_order[severity_filter]
                ):
                    continue
                events.append(event)
                if len(events) >= limit:
                    return events
        return events

    @classmethod
    def _sanitize_metadata(cls, metadata: dict[str, Any]) -> dict[str, Any]:
        """Ограничивает объём метаданных и отклоняет поля, которые могут содержать секреты или содержимое сообщений."""

        forbidden_exact = {
            "text", "message", "body", "content", "password",
            "secret", "api_key", "authorization", "credential",
            "credentials",
        }
        forbidden_fragments = (
            "token", "password", "secret", "api_key",
            "authorization", "credential",
        )
        sensitive_suffixes = ("_text", "_body", "_content")
        safe: dict[str, Any] = {}
        for key, value in list(metadata.items())[:20]:
            normalized_key = str(key).strip().lower()
            if (
                normalized_key in forbidden_exact
                or any(fragment in normalized_key for fragment in forbidden_fragments)
                or normalized_key.endswith(sensitive_suffixes)
            ):
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                safe[str(key)[:64]] = str(value)[:200] if isinstance(value, str) else value
        return safe
