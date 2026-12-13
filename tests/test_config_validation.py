"""Validate environment-backed numeric limits before application startup."""

import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

POSITIVE_INT_ENV_NAMES = (
    "GROQ_CHAT_RPM",
    "GROQ_CHAT_RPD",
    "GROQ_CHAT_TPM",
    "GROQ_CHAT_TPD",
    "GROQ_CLASSIFIER_RPM",
    "GROQ_CLASSIFIER_RPD",
    "GROQ_CLASSIFIER_TPM",
    "GROQ_CLASSIFIER_TPD",
    "GROQ_VISION_RPM",
    "GROQ_VISION_RPD",
    "GROQ_VISION_TPM",
    "GROQ_VISION_TPD",
    "GROQ_WHISPER_RPM",
    "GROQ_WHISPER_RPD",
    "GROQ_WHISPER_AUDIO_SECONDS_PER_HOUR",
    "GROQ_WHISPER_AUDIO_SECONDS_PER_DAY",
    "REQUEST_GUARD_REQUESTS_PER_MINUTE",
    "REQUEST_GUARD_TOTAL_RPM",
    "REQUEST_GUARD_TEXT_RPM",
    "REQUEST_GUARD_VOICE_RPM",
    "REQUEST_GUARD_PHOTO_RPM",
    "REQUEST_GUARD_MUSIC_RPM",
    "REQUEST_GUARD_MUSIC_SEARCH_RPM",
    "REQUEST_GUARD_STICKER_RPM",
)


def _run_config_validation(script: str) -> subprocess.CompletedProcess[str]:
    """Run config imports in an isolated environment without local .env overrides."""
    env = os.environ.copy()
    for name in POSITIVE_INT_ENV_NAMES:
        env.pop(name, None)
    env.pop("REQUEST_GUARD_MIN_INTERVAL_SECONDS", None)
    env["TELEGRAM_TOKEN"] = "test-telegram-token"
    env["GROQ_API_KEY"] = "test-groq-key"
    env["PYTHON_DOTENV_DISABLED"] = "1"
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_all_groq_and_request_guard_integer_limits_reject_invalid_values():
    script = """
import importlib
import os
import config

names = %r
for name in names:
    for invalid in ("", "0", "-1", "not-a-number"):
        os.environ[name] = invalid
        try:
            importlib.reload(config)
        except ValueError as exc:
            assert name in str(exc), (name, str(exc))
        else:
            raise AssertionError(f"{name} accepted invalid value {invalid!r}")
        finally:
            os.environ.pop(name, None)
            importlib.reload(config)
""" % (POSITIVE_INT_ENV_NAMES,)
    result = _run_config_validation(script)

    assert result.returncode == 0, result.stderr


def test_request_guard_min_interval_accepts_zero_and_rejects_invalid_values():
    script = """
import importlib
import os
import config

name = "REQUEST_GUARD_MIN_INTERVAL_SECONDS"
for invalid in ("", "-0.1", "nan", "inf", "-inf"):
    os.environ[name] = invalid
    try:
        importlib.reload(config)
    except ValueError as exc:
        assert name in str(exc), str(exc)
    else:
        raise AssertionError(f"{name} accepted invalid value {invalid!r}")
    finally:
        os.environ.pop(name, None)
        importlib.reload(config)

os.environ[name] = "0"
importlib.reload(config)
assert config.REQUEST_GUARD_MIN_INTERVAL_SECONDS == 0
"""
    result = _run_config_validation(script)

    assert result.returncode == 0, result.stderr
