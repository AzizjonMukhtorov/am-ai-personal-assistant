"""The phrase set for checking how the model parses messages (F-32).

`tests/fixtures/phrases.yaml` lists phrases, the moment each is said and the
calls the model should propose. Expected arguments are partial; see
`tests/test_phrases.py` for the matcher rules. The live run asks the real model
(`pytest -m live`) and prints `render_report`.
"""

import importlib.util
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import ModuleType, UnionType
from typing import Any, Union, get_args, get_origin
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel

from app.ai.client import ToolCall
from app.services.context import AIContext, CategoryContext, ProjectContext
from app.services.errors import ServiceError
from app.services.tools import TOOLS, parse_call

ROOT = Path(__file__).resolve().parent.parent
PHRASES = Path(__file__).resolve().parent / "fixtures" / "phrases.yaml"
MATCHERS = frozenset({"contains", "prefix", "absent"})


def _system_categories() -> ModuleType:
    # The system categories live in their migration; read them from there, not a copy.
    path = ROOT / "app/db/migrations/versions/0002_users_settings_categories.py"
    spec = importlib.util.spec_from_file_location("categories_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CATEGORY_DESCRIPTIONS: dict[str, str] = dict(_system_categories().CATEGORIES)
SYSTEM_CATEGORIES = tuple(CATEGORY_DESCRIPTIONS)


@dataclass(frozen=True)
class ExpectedCall:
    tool: str
    args: Mapping[str, Any]


@dataclass(frozen=True)
class PhraseCase:
    id: str
    text: str
    now: datetime  # aware, in the user's time zone
    forwarded: bool
    expect: tuple[ExpectedCall, ...]


@dataclass(frozen=True)
class CaseResult:
    id: str
    passed: bool
    problems: tuple[str, ...]


@dataclass(frozen=True)
class _Shared:
    timezone: str
    projects: tuple[ProjectContext, ...]


# --- loading ------------------------------------------------------------------------------------


def load_cases(path: Path = PHRASES) -> list[PhraseCase]:
    """The cases of the file; ValueError on an unknown tool, field or matcher."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    shared = _shared(data)
    zone = ZoneInfo(shared.timezone)
    cases = []
    for raw in data["cases"]:
        expect = tuple(_expected(raw["id"], call) for call in raw.get("expect") or ())
        cases.append(
            PhraseCase(
                id=str(raw["id"]),
                text=str(raw["text"]),
                now=_moment(raw["now"]).replace(tzinfo=zone),
                forwarded=bool(raw.get("forwarded", False)),
                expect=expect,
            )
        )
    return cases


def context_for(case: PhraseCase, path: Path = PHRASES) -> AIContext:
    """The model context of the case: its moment, the shared projects, system categories."""
    shared = _shared(yaml.safe_load(path.read_text(encoding="utf-8")))
    return AIContext(
        now=case.now,
        timezone=shared.timezone,
        projects=shared.projects,
        categories=tuple(
            CategoryContext(name=name, description=CATEGORY_DESCRIPTIONS[name])
            for name in SYSTEM_CATEGORIES
        ),
        recipients=(),
        history=(),
    )


def _shared(data: Mapping[str, Any]) -> _Shared:
    projects = tuple(
        ProjectContext(
            name=str(project["name"]),
            aliases=tuple(project.get("aliases") or ()),
            category=project.get("category"),
        )
        for project in data.get("projects") or ()
    )
    return _Shared(timezone=str(data["timezone"]), projects=projects)


def _moment(value: Any) -> datetime:
    # YAML reads a timestamp with seconds as datetime, one without as text.
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return moment.replace(tzinfo=None)


def _expected(case_id: str, raw: Mapping[str, Any]) -> ExpectedCall:
    tool = str(raw["tool"])
    if tool not in TOOLS:
        raise ValueError(f"{case_id}: unknown tool {tool}")
    args = dict(raw.get("args") or {})
    _check_args(case_id, TOOLS[tool], args)
    return ExpectedCall(tool=tool, args=args)


def _check_args(case_id: str, schema: type[BaseModel], args: Mapping[str, Any]) -> None:
    for name, value in args.items():
        field = schema.model_fields.get(name)
        if field is None:
            raise ValueError(f"{case_id}: unknown field {name}")
        nested = _model_of(field.annotation)
        if isinstance(value, dict) and nested is not None:
            _check_args(case_id, nested, value)
        elif isinstance(value, dict) and not (len(value) == 1 and set(value) <= MATCHERS):
            raise ValueError(f"{case_id}: {name} needs one of {sorted(MATCHERS)}")


def _model_of(annotation: Any) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    if get_origin(annotation) in (Union, UnionType):
        for arg in get_args(annotation):
            if (model := _model_of(arg)) is not None:
                return model
    return None


# --- matching -----------------------------------------------------------------------------------


def match_case(case: PhraseCase, calls: Sequence[ToolCall]) -> CaseResult:
    """Expected calls against proposed ones, in any order; extra and missing calls fail."""
    problems: list[str] = []
    for call in calls:
        try:
            parse_call(call.name, call.arguments)
        except ServiceError as exc:
            problems.append(f"{call.name}: parse_call отклонил вызов ({exc})")
    unused = list(calls)
    for expected in case.expect:
        candidates = [
            (_differences(expected.args, call.arguments), call)
            for call in unused
            if call.name == expected.tool
        ]
        if not candidates:
            problems.append(f"нет вызова {expected.tool}")
            continue
        differences, best = min(candidates, key=lambda pair: len(pair[0]))
        unused.remove(best)
        problems.extend(f"{expected.tool}: {difference}" for difference in differences)
    problems.extend(f"лишний вызов {call.name}" for call in unused)
    return CaseResult(id=case.id, passed=not problems, problems=tuple(problems))


def _differences(
    expected: Mapping[str, Any], actual: Mapping[str, Any], path: str = ""
) -> list[str]:
    found = []
    for name, want in expected.items():
        key = f"{path}{name}"
        got = actual.get(name)
        if isinstance(want, dict) and not (len(want) == 1 and set(want) <= MATCHERS):
            found.extend(_differences(want, got if isinstance(got, dict) else {}, f"{key}."))
        elif not _matches(want, got):
            found.append(f"{key}: ожидалось {want!r}, получено {got!r}")
    return found


def _matches(want: Any, got: Any) -> bool:
    if isinstance(want, dict):
        [(kind, value)] = want.items()
        if kind == "absent":
            return (got in (None, "", [])) == bool(value)
        if not isinstance(got, str):
            return False
        if kind == "contains":
            return str(value).casefold() in got.casefold()
        return got.casefold().startswith(str(value).casefold())
    if isinstance(want, list):
        if not isinstance(got, list):
            return False
        return bool(sorted(map(_fold, want)) == sorted(map(_fold, got)))
    return bool(_fold(want) == _fold(got))


def _fold(value: Any) -> Any:
    return value.casefold() if isinstance(value, str) else value


# --- report -------------------------------------------------------------------------------------


def render_report(results: Sequence[CaseResult]) -> str:
    """How many cases matched, then every failed case with its problems."""
    passed = sum(result.passed for result in results)
    lines = [f"Разбор фраз: совпало {passed} / {len(results)}"]
    for result in results:
        if not result.passed:
            lines.append(f"- {result.id}: " + "; ".join(result.problems))
    return "\n".join(lines)
