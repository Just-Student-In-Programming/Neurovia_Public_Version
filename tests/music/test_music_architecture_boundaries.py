import ast
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN_IMPORTS = {"telebot", "aiogram", "pyrogram", "sqlite3", "requests", "httpx", "aiohttp", "urllib", "urllib3"}

def _module_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Import):
        return node.names[0].name.split(".")[0] if node.names else None
    if isinstance(node, ast.ImportFrom) and node.module:
        return node.module.split(".")[0]
    return None

def test_domain_and_ports_do_not_import_transport_storage_or_http_clients():
    violations = []
    for layer in ("domain", "application", "ports"):
        for path in (ROOT / "music" / layer).rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                module = _module_name(node)
                if module in FORBIDDEN_IMPORTS:
                    violations.append(f"{path.relative_to(ROOT)}: {module}")
    assert violations == []
