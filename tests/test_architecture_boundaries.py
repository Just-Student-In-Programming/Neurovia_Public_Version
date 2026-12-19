import ast
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _imported_modules(source_file: Path) -> set[str]:
    """Возвращает корневые имена модулей из import-выражений файла."""
    tree = ast.parse(source_file.read_text(encoding="utf-8"))
    modules = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".", maxsplit=1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module.split(".", maxsplit=1)[0])

    return modules


@pytest.mark.parametrize(
    ("package", "forbidden_module", "reason"),
    [
        (
            "services",
            "telebot",
            "Сервисы не должны зависеть от Telegram UI и API.",
        ),
        (
            "handlers",
            "sqlite3",
            "Хендлеры не должны обращаться к SQLite напрямую.",
        ),
    ],
)
def test_layer_does_not_import_forbidden_module(
    package: str,
    forbidden_module: str,
    reason: str,
):
    package_dir = PROJECT_ROOT / package
    source_files = sorted(package_dir.rglob("*.py"))

    violations = [
        str(source_file.relative_to(PROJECT_ROOT))
        for source_file in source_files
        if forbidden_module in _imported_modules(source_file)
    ]

    assert not violations, f"{reason} Нарушения: {', '.join(violations)}"


@pytest.mark.parametrize(
    ("package", "forbidden_modules"),
    [
        (
            "music/domain",
            {"telebot", "sqlite3", "requests", "urllib", "yt_dlp"},
        ),
        (
            "music/presentation",
            {"sqlite3", "requests", "urllib", "yt_dlp"},
        ),
    ],
)
def test_music_package_respects_dependency_boundaries(
    package: str,
    forbidden_modules: set[str],
):
    """Keep domain pure and Telegram presentation free of infrastructure access."""
    package_dir = PROJECT_ROOT / package
    source_files = sorted(package_dir.rglob("*.py"))
    violations = []
    for source_file in source_files:
        forbidden = _imported_modules(source_file) & forbidden_modules
        if forbidden:
            violations.append(
                f"{source_file.relative_to(PROJECT_ROOT)} imports {sorted(forbidden)}"
            )
    assert not violations, "; ".join(violations)
