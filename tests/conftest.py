"""Shared test isolation for filesystem-backed runtime state."""

import pytest

import config
from services import groq_usage, runtime_metrics


@pytest.fixture(autouse=True)
def isolate_runtime_paths(monkeypatch, tmp_path_factory):
    """Redirect every default runtime data path away from the project tree."""
    root = tmp_path_factory.mktemp("neurovia-runtime")
    paths = {
        "DATABASE_PATH": root / "neurovia.sqlite3",
        "MUSIC_CACHE_DB_PATH": root / "music_cache.sqlite3",
        "LOG_DIR": root / "logs",
        "TEMP_DIR": root / "temp",
    }
    for name, path in paths.items():
        monkeypatch.setattr(config, name, path)

    # Only directory-valued settings are created as directories. SQLite files
    # must remain absent until sqlite3.connect() creates them.
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    config.TEMP_DIR.mkdir(parents=True, exist_ok=True)

    with runtime_metrics._instance_lock:
        runtime_metrics._instance = None
    monkeypatch.setattr(groq_usage, "_quota_manager", None)
    try:
        yield
    finally:
        with runtime_metrics._instance_lock:
            runtime_metrics._instance = None
