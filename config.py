import os
import shutil
from pathlib import Path

from dotenv import load_dotenv


# Корневая папка проекта
BASE_DIR = Path(__file__).resolve().parent

# Загружаем переменные окружения
load_dotenv(BASE_DIR / ".env")


def get_required_env(name: str) -> str:
    """Получает обязательную переменную окружения."""
    value = os.getenv(name)

    if not value:
        raise ValueError(
            f"Не найдена обязательная настройка {name}. "
            "Проверь файл .env"
        )

    return value


def _get_positive_int_env(name: str, default: int) -> int:
    """Read a positive integer setting and fail fast on invalid configuration."""
    raw_value = os.getenv(name, str(default))
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} должен быть положительным целым числом.") from exc
    if value < 1:
        raise ValueError(f"{name} должен быть положительным целым числом.")
    return value


from core.timezone_config import BOT_TZ, BOT_TIMEZONE_LABEL, BOT_TIMEZONE_NAME


# API-ключи
TELEGRAM_TOKEN = get_required_env("TELEGRAM_TOKEN")
GROQ_API_KEY = get_required_env("GROQ_API_KEY")

# Необязательные настройки
GENIUS_TOKEN = os.getenv("GENIUS_TOKEN")
# Optional YouTube Data API key for batched public video statistics.
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0"))
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))


def _parse_admin_ids() -> frozenset[int]:
    values = [os.getenv("ADMIN_IDS", ""), str(ADMIN_ID or "")]
    result: set[int] = set()
    for raw in values:
        for item in raw.split(","):
            value = item.strip()
            if not value:
                continue
            try:
                admin_id = int(value)
            except ValueError as exc:
                raise ValueError("ADMIN_IDS должен содержать числовые Telegram ID через запятую.") from exc
            if admin_id > 0:
                result.add(admin_id)
    return frozenset(result)


ADMIN_IDS = _parse_admin_ids()

# Explicit pyTelegramBotAPI handler-pool size; keep dispatch threads predictable.
TELEGRAM_NUM_THREADS = _get_positive_int_env("TELEGRAM_NUM_THREADS", 8)


# Модели Groq
GROQ_CHAT_MODEL = "openai/gpt-oss-120b"
GROQ_CLASSIFIER_MODEL = "openai/gpt-oss-20b"
GROQ_VISION_MODEL = "qwen/qwen3.8-27b"
GROQ_WHISPER_MODEL = "whisper-large-v3"

# Groq organization limits supplied for the current plan. Each model has an
# independent budget; all values can be overridden without changing code.
GROQ_CHAT_RPM = int(os.getenv("GROQ_CHAT_RPM", "30"))
GROQ_CHAT_RPD = int(os.getenv("GROQ_CHAT_RPD", "1000"))
GROQ_CHAT_TPM = int(os.getenv("GROQ_CHAT_TPM", "8000"))
GROQ_CHAT_TPD = int(os.getenv("GROQ_CHAT_TPD", "200000"))

GROQ_CLASSIFIER_RPM = int(os.getenv("GROQ_CLASSIFIER_RPM", "30"))
GROQ_CLASSIFIER_RPD = int(os.getenv("GROQ_CLASSIFIER_RPD", "1000"))
GROQ_CLASSIFIER_TPM = int(os.getenv("GROQ_CLASSIFIER_TPM", "8000"))
GROQ_CLASSIFIER_TPD = int(os.getenv("GROQ_CLASSIFIER_TPD", "200000"))

GROQ_VISION_RPM = int(os.getenv("GROQ_VISION_RPM", "30"))
GROQ_VISION_RPD = int(os.getenv("GROQ_VISION_RPD", "1000"))
GROQ_VISION_TPM = int(os.getenv("GROQ_VISION_TPM", "8000"))
GROQ_VISION_TPD = int(os.getenv("GROQ_VISION_TPD", "200000"))

GROQ_WHISPER_RPM = int(os.getenv("GROQ_WHISPER_RPM", "20"))
GROQ_WHISPER_RPD = int(os.getenv("GROQ_WHISPER_RPD", "2000"))
GROQ_WHISPER_AUDIO_SECONDS_PER_HOUR = int(
    os.getenv("GROQ_WHISPER_AUDIO_SECONDS_PER_HOUR", "7200")
)
GROQ_WHISPER_AUDIO_SECONDS_PER_DAY = int(
    os.getenv("GROQ_WHISPER_AUDIO_SECONDS_PER_DAY", "28800")
)
GROQ_QUOTA_SAFETY_MARGIN = float(os.getenv("GROQ_QUOTA_SAFETY_MARGIN", "0.9"))

# User-facing request throttling is independent from Groq organization quotas.
# Per-user rolling 60-second request limits; external Groq quotas are separate.
REQUEST_GUARD_REQUESTS_PER_MINUTE = int(
    os.getenv("REQUEST_GUARD_REQUESTS_PER_MINUTE", "100")
)
REQUEST_GUARD_TOTAL_RPM = int(os.getenv("REQUEST_GUARD_TOTAL_RPM", "10"))
REQUEST_GUARD_TEXT_RPM = int(os.getenv("REQUEST_GUARD_TEXT_RPM", "5"))
REQUEST_GUARD_VOICE_RPM = int(os.getenv("REQUEST_GUARD_VOICE_RPM", "5"))
REQUEST_GUARD_PHOTO_RPM = int(os.getenv("REQUEST_GUARD_PHOTO_RPM", "3"))
REQUEST_GUARD_MUSIC_RPM = int(os.getenv("REQUEST_GUARD_MUSIC_RPM", "9"))
# Search is a subset of the shared music budget.
REQUEST_GUARD_MUSIC_SEARCH_RPM = int(os.getenv("REQUEST_GUARD_MUSIC_SEARCH_RPM", "3"))
REQUEST_GUARD_TOP10_RPM = REQUEST_GUARD_MUSIC_RPM
REQUEST_GUARD_STICKER_RPM = int(os.getenv("REQUEST_GUARD_STICKER_RPM", "6"))
REQUEST_GUARD_MIN_INTERVAL_SECONDS = float(
    os.getenv("REQUEST_GUARD_MIN_INTERVAL_SECONDS", "0.6")
)


# Ограничения
MAX_HISTORY_MESSAGES = 30
MAX_HISTORY_CONTEXT_MESSAGES = int(os.getenv("MAX_HISTORY_CONTEXT_MESSAGES", "10"))
MAX_HISTORY_CONTEXT_CHARS = int(os.getenv("MAX_HISTORY_CONTEXT_CHARS", "6000"))
MAX_VOICE_DURATION = 60
# Keep headroom below Telegram's 50 MB cloud Bot API upload ceiling.
MAX_AUDIO_UPLOAD_BYTES = 49 * 1024 * 1024
# Bound source downloads even when yt-dlp cannot determine their size in advance.
MAX_AUDIO_SOURCE_BYTES = 150 * 1024 * 1024
MAX_AI_RESPONSE_TOKENS = int(os.getenv("MAX_AI_RESPONSE_TOKENS", "4000"))
GROQ_MIN_COMPLETION_TOKENS = int(
    os.getenv("GROQ_MIN_COMPLETION_TOKENS", "256")
)
if not 1 <= GROQ_MIN_COMPLETION_TOKENS <= MAX_AI_RESPONSE_TOKENS:
    raise ValueError(
        "GROQ_MIN_COMPLETION_TOKENS must be between 1 and MAX_AI_RESPONSE_TOKENS"
    )


# Папки проекта и единая база данных
DATA_DIR = BASE_DIR / "storage" / "data"
DATABASE_PATH = DATA_DIR / "neurovia.sqlite3"
LOG_DIR = BASE_DIR / "logs"
TEMP_DIR = BASE_DIR / "temp"

# Music metadata/search cache: disk-backed SQLite plus a small in-memory LRU.
MUSIC_CACHE_DB_PATH = DATA_DIR / "music_cache.sqlite3"
MUSIC_CACHE_ENABLED = os.getenv("MUSIC_CACHE_ENABLED", "true").strip().lower() not in {
    "0", "false", "no", "off",
}
MUSIC_CACHE_MAX_BYTES = 500 * 1024 * 1024
MUSIC_CACHE_MEMORY_BYTES = 48 * 1024 * 1024
MUSIC_CACHE_MAX_TRACKS = 100_000
MUSIC_SEARCH_CACHE_TTL_SECONDS = 30 * 60


# Внешние программы
BIN_DIR = BASE_DIR / "bin"

NODE_PATH = (
    os.getenv("NODE_PATH")
    or (
        BIN_DIR / "node.exe"
        if (BIN_DIR / "node.exe").is_file()
        else None
    )
    or shutil.which("node")
)

FFMPEG_PATH = (
    os.getenv("FFMPEG_PATH")
    or (
        str(BIN_DIR)
        if (
            (BIN_DIR / "ffmpeg.exe").is_file()
            and (BIN_DIR / "ffprobe.exe").is_file()
        )
        else None
    )
    or shutil.which("ffmpeg")
)

FFPROBE_PATH = (
    os.getenv("FFPROBE_PATH")
    or (
        BIN_DIR / "ffprobe.exe"
        if (BIN_DIR / "ffprobe.exe").is_file()
        else None
    )
    or shutil.which("ffprobe")
)
