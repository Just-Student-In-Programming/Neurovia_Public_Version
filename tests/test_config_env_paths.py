"""Regression tests for dotenv Windows path examples."""

from io import StringIO
from pathlib import Path

from dotenv import dotenv_values


def test_env_example_windows_paths_are_single_quoted_and_preserved():
    """Ensure documented Windows paths survive python-dotenv parsing."""
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    configured_values = {}

    for line in env_example.read_text(encoding="utf-8").splitlines():
        if line.startswith(("# NODE_PATH=", "# FFMPEG_PATH=", "# FFPROBE_PATH=")):
            key, value = line[2:].split("=", maxsplit=1)
            parsed = dotenv_values(stream=StringIO(f"{key}={value}\n"))
            configured_values[key] = parsed[key]

    assert configured_values == {
        "NODE_PATH": r"C:\path\to\node.exe",
        "FFMPEG_PATH": r"C:\path\to\ffmpeg\bin",
        "FFPROBE_PATH": r"C:\path\to\ffmpeg\bin\ffprobe.exe",
    }
