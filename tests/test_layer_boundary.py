"""F-08: the service layer knows nothing about Telegram or HTTP (ADR-006)."""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SERVICES = ROOT / "app" / "services"

# Frameworks of the entry points, plus our own modules that wrap them.
FORBIDDEN = ("aiogram", "fastapi", "starlette", "app.bot", "app.web")


def _imported_modules(source: str) -> set[str]:
    """Every absolute module name an `import` statement mentions, at any nesting level."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _forbidden(names: set[str]) -> list[str]:
    return sorted(n for n in names for f in FORBIDDEN if n == f or n.startswith(f + "."))


def _service_files() -> list[Path]:
    return sorted(SERVICES.rglob("*.py"))


def _service_modules() -> list[str]:
    return [
        ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")
        for path in _service_files()
    ]


def test_services_package_is_not_empty() -> None:
    # Guard against the checks below passing vacuously after a move or rename.
    assert len(_service_files()) >= 2


@pytest.mark.parametrize(
    "source",
    [
        "import aiogram",
        "import fastapi.routing",
        "from aiogram.types import Message",
        "from fastapi import FastAPI",
        "from starlette.requests import Request",
        "from app.bot.texts import CLOSED",
        "from app import web",
        "def f():\n    import aiogram\n",
        "try:\n    from fastapi import Depends\nexcept ImportError:\n    pass\n",
    ],
)
def test_scanner_catches_forbidden_import(source: str) -> None:
    assert _forbidden(_imported_modules(source))


@pytest.mark.parametrize(
    "source",
    [
        "from sqlalchemy import select",
        "from app.db.models import User",
        "import aiogramish",
        "from app.botany import x",
    ],
)
def test_scanner_allows_other_imports(source: str) -> None:
    assert not _forbidden(_imported_modules(source))


@pytest.mark.parametrize("path", _service_files(), ids=lambda p: str(p.relative_to(ROOT)))
def test_service_module_has_no_forbidden_imports(path: Path) -> None:
    found = _forbidden(_imported_modules(path.read_text(encoding="utf-8")))
    assert not found, f"{path.relative_to(ROOT)} imports {found}"


def test_services_do_not_pull_in_frameworks_transitively() -> None:
    # A fresh interpreter: the test process itself has aiogram and fastapi loaded already.
    code = (
        "import importlib, sys\n"
        f"for name in {_service_modules()!r}:\n"
        "    importlib.import_module(name)\n"
        f"bad = sorted(m for m in sys.modules for f in {FORBIDDEN!r}"
        " if m == f or m.startswith(f + '.'))\n"
        "print('\\n'.join(bad))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True
    )
    loaded = result.stdout.split()
    assert not loaded, "importing app.services loads: " + ", ".join(loaded)
