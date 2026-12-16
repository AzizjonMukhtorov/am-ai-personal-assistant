"""F-01: the `app` package and all of its subpackages import cleanly."""

import importlib
import pkgutil

import pytest

# Package layout from docs/ARCHITECTURE.md ("Структура репозитория").
EXPECTED_PACKAGES = [
    "app",
    "app.bot",
    "app.bot.handlers",
    "app.services",
    "app.ai",
    "app.scheduler",
    "app.notion",
    "app.db",
]


@pytest.mark.parametrize("name", EXPECTED_PACKAGES)
def test_expected_package_imports(name: str) -> None:
    module = importlib.import_module(name)
    assert hasattr(module, "__path__"), f"{name} must be a package"


def test_all_app_modules_import() -> None:
    app = importlib.import_module("app")
    failed: list[str] = []
    for info in pkgutil.walk_packages(app.__path__, prefix="app."):
        try:
            importlib.import_module(info.name)
        except Exception as exc:  # noqa: BLE001 - report every broken module, not just the first
            failed.append(f"{info.name}: {exc!r}")
    assert not failed, "modules failed to import:\n" + "\n".join(failed)
