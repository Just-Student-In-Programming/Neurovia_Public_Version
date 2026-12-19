"""Central redaction helpers for application logs and diagnostics."""

from __future__ import annotations

import re

from security.network_sanitizer import sanitize_network_report


_BEARER = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]+")
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?P<prefix>[\"']?\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd|secret)[\"']?\s*[:=]\s*)(?P<value>\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
)


def _redact_secret_assignment(match: re.Match[str]) -> str:
    value = match.group("value")
    if len(value) >= 2 and value[0] in {'"', "'"} and value[-1] == value[0]:
        value = f"{value[0]}[REDACTED]{value[-1]}"
    else:
        value = "[REDACTED]"
    return f"{match.group('prefix')}{value}"


_URL_CREDENTIALS = re.compile(
    r"(?i)(https?://)[^/@\s:]+(?::[^/@\s]*)?@"
)
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_TELEGRAM_API_REQUEST_QUERY = re.compile(
    r"""(?i)((?:https?://api\.telegram\.org)?/bot[^/\s?]+/[A-Za-z][A-Za-z0-9_]*)\?([^\s"')]+)"""
)
_SAFE_TELEGRAM_QUERY_PARAMS = frozenset({
    "offset", "limit", "timeout", "allowed_updates",
})


def _redact_telegram_api_query(match: re.Match[str]) -> str:
    """Keep harmless polling controls while masking request payload parameters."""
    safe_query_parts = []
    for part in match.group(2).split("&"):
        key, separator, _ = part.partition("=")
        if key.casefold() in _SAFE_TELEGRAM_QUERY_PARAMS:
            safe_query_parts.append(part)
        elif separator:
            safe_query_parts.append(f"{key}=[REDACTED]")
        else:
            safe_query_parts.append("[REDACTED]")
    return f"{match.group(1)}?{'&'.join(safe_query_parts)}"


_WINDOWS_USER_PATH = re.compile(r"(?i)\b[A-Z]:\\Users\\[^\r\n,;|\"']+?(?=(?:\s+[A-Za-z_][\w.-]*=)|[,;|\"'\r\n]|$)")
_TELEGRAM_BOT_TOKEN = re.compile(r"(?i)\bbot\d+:[A-Za-z0-9_-]+")
_KNOWN_TOKENS = re.compile(
    r"(?i)\b(?:gsk_[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|\d{8,12}:[A-Za-z0-9_-]{30,})\b"
)


def sanitize_sensitive_text(value: object) -> str:
    """Redact credentials, Telegram bot URLs, public IPs, and user-profile paths."""
    text = str(value)
    # Strip provider-supplied terminal controls before our own console formatter
    # applies trusted level colors. Redact Telegram query payloads even in
    # third-party exception strings and tracebacks.
    text = _ANSI_ESCAPE.sub("", text)
    text = _TELEGRAM_API_REQUEST_QUERY.sub(_redact_telegram_api_query, text)
    text = sanitize_network_report(text)
    text = _TELEGRAM_BOT_TOKEN.sub("bot***:REDACTED", text)
    text = _BEARER.sub(r"\1 [REDACTED]", text)
    text = _KNOWN_TOKENS.sub("[REDACTED]", text)
    text = _SECRET_ASSIGNMENT.sub(_redact_secret_assignment, text)
    text = _URL_CREDENTIALS.sub(r"\1[REDACTED]@", text)
    text = _WINDOWS_USER_PATH.sub("[USER_PATH_REDACTED]", text)
    return text
