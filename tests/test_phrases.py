"""F-32: a set of phrases with the calls the model should propose.

`tests/fixtures/phrases.yaml` holds the cases; `tests/phrases.py` loads them,
builds the model context for each and compares proposed calls with the
expected ones. The checks here run in CI without a model; the run against the
real model is marked `live` and is left out unless asked for (`pytest -m live`).

Expected arguments are partial: a plain value must be equal (strings without
regard to case), `{contains: s}` — a substring, `{prefix: s}` — the start,
`{absent: true}` — no value, a list — the same items in any order. Calls match
in any order; a case fails on a missing call and on an extra one.
"""

import os
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from app.ai.client import AIClient, ToolCall
from app.ai.prompts import build_messages
from app.services.tools import TOOLS, tool_definitions
from tests.phrases import (
    PHRASES,
    SYSTEM_CATEGORIES,
    CaseResult,
    ExpectedCall,
    PhraseCase,
    context_for,
    load_cases,
    match_case,
    render_report,
)


def case(*expect: ExpectedCall, case_id: str = "c") -> PhraseCase:
    cases = load_cases()
    return PhraseCase(
        id=case_id,
        text="текст",
        now=cases[0].now,
        forwarded=False,
        expect=tuple(expect),
    )


def expected(tool: str, **args: object) -> ExpectedCall:
    return ExpectedCall(tool=tool, args=args)


def tc(tool: str, **arguments: object) -> ToolCall:
    return ToolCall(name=tool, arguments=dict(arguments))


# --- the phrase set ---------------------------------------------------------------------------


def test_phrase_set_loads_with_unique_ids() -> None:
    cases = load_cases()

    assert PHRASES.name == "phrases.yaml"
    assert len(cases) >= 20
    assert len({c.id for c in cases}) == len(cases)
    assert all(c.text.strip() for c in cases)


def test_expected_calls_name_known_tools_and_fields() -> None:
    for phrase in load_cases():
        for call in phrase.expect:
            assert call.tool in TOOLS, phrase.id
            fields = set(TOOLS[call.tool].model_fields)
            assert set(call.args) <= fields, (phrase.id, set(call.args) - fields)


def test_phrase_set_covers_the_main_tools_and_plain_answers() -> None:
    tools = {call.tool for phrase in load_cases() for call in phrase.expect}

    assert {"create_task", "update_task", "complete_task", "delete_task"} <= tools
    assert any(not phrase.expect for phrase in load_cases())
    assert any(phrase.forwarded for phrase in load_cases())
    assert any(len(phrase.expect) > 1 for phrase in load_cases())


def test_friday_on_friday_means_next_friday() -> None:
    [friday] = [c for c in load_cases() if c.id == "friday_on_friday"]

    assert friday.now.weekday() == 4
    [call] = friday.expect
    next_friday = (friday.now + timedelta(days=7)).date().isoformat()
    assert call.args["due"] in (next_friday, {"prefix": next_friday})


def test_context_is_built_for_the_case_time() -> None:
    [friday] = [c for c in load_cases() if c.id == "friday_on_friday"]

    context = context_for(friday)

    assert context.now == friday.now
    assert context.timezone == "Asia/Dushanbe"
    assert [category.name for category in context.categories] == list(SYSTEM_CATEGORIES)
    assert context.history == ()
    messages = build_messages(context, friday.text)
    assert "пятница" in messages[0]["content"]


def test_load_rejects_unknown_matcher(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(
        "timezone: Asia/Dushanbe\n"
        "cases:\n"
        "  - id: x\n"
        "    now: 2026-03-06T14:30\n"
        "    text: купить хлеб\n"
        "    expect:\n"
        "      - tool: create_task\n"
        "        args: {title: {regex: хлеб}}\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError):
        load_cases(path)


# --- matching -----------------------------------------------------------------------------------


def test_exact_and_case_insensitive_values_match() -> None:
    phrase = case(expected("create_task", title="Купить хлеб", priority="high"))

    result = match_case(phrase, [tc("create_task", title="купить ХЛЕБ", priority="high")])

    assert result == CaseResult(id="c", passed=True, problems=())


def test_contains_prefix_and_absent() -> None:
    phrase = case(
        expected(
            "create_task",
            title={"contains": "отчёт"},
            due={"prefix": "2026-03-07"},
            projects={"absent": True},
        )
    )

    good = match_case(phrase, [tc("create_task", title="Сдать Отчёт", due="2026-03-07T10:00")])
    bad = match_case(
        phrase,
        [tc("create_task", title="Сдать отчёт", due="2026-03-08", projects=["SoftClub Online"])],
    )

    assert good.passed
    assert not bad.passed
    assert any("due" in problem for problem in bad.problems)
    assert any("projects" in problem for problem in bad.problems)


def test_lists_match_in_any_order() -> None:
    phrase = case(expected("create_task", projects=["SoftClub Online", "Юпитер"]))

    assert match_case(
        phrase, [tc("create_task", title="Лого", projects=["юпитер", "SoftClub Online"])]
    ).passed
    assert not match_case(phrase, [tc("create_task", title="Лого", projects=["Юпитер"])]).passed


def test_nested_task_ref_and_changes_match() -> None:
    phrase = case(
        expected(
            "update_task",
            task_ref={"query": {"contains": "отчёт"}},
            changes={"due": "2026-03-07"},
        )
    )

    good = tc("update_task", task_ref={"query": "отчёт Алишеру"}, changes={"due": "2026-03-07"})
    wrong_ref = tc("update_task", task_ref={"id": 5}, changes={"due": "2026-03-07"})

    assert match_case(phrase, [good]).passed
    assert not match_case(phrase, [wrong_ref]).passed


def test_calls_match_in_any_order_and_extra_or_missing_fail() -> None:
    phrase = case(
        expected("create_task", title={"contains": "хлеб"}),
        expected("create_task", title={"contains": "молоко"}),
    )

    swapped = [tc("create_task", title="Молоко"), tc("create_task", title="Хлеб")]
    missing = [tc("create_task", title="Хлеб")]
    extra = [*swapped, tc("delete_task", task_ref={"query": "хлеб"})]

    assert match_case(phrase, swapped).passed
    assert not match_case(phrase, missing).passed
    assert not match_case(phrase, extra).passed
    assert any("delete_task" in p for p in match_case(phrase, extra).problems)


def test_no_expected_calls_means_a_plain_answer() -> None:
    phrase = case()

    assert match_case(phrase, []).passed
    assert not match_case(phrase, [tc("create_task", title="Как дела")]).passed


def test_invalid_call_fails_even_if_arguments_match() -> None:
    phrase = case(expected("create_task", title="Хлеб"))

    result = match_case(phrase, [tc("create_task", title="Хлеб", colour="red")])

    assert not result.passed
    assert any("parse_call" in problem for problem in result.problems)


def test_report_counts_matches_and_lists_failures() -> None:
    results = [
        CaseResult(id="ok_case", passed=True, problems=()),
        CaseResult(id="bad_case", passed=False, problems=("нет вызова create_task",)),
    ]

    report = render_report(results)

    assert "1 / 2" in report
    assert "bad_case" in report
    assert "нет вызова create_task" in report
    assert "ok_case" not in report


# --- the real model -----------------------------------------------------------------------------


@pytest.mark.live
async def test_live_phrases() -> None:
    """Asks the real model every phrase and prints the report; fails only if it is unavailable."""
    from app.config import Settings

    try:
        settings = Settings()  # type: ignore[call-arg]
    except Exception:  # noqa: BLE001 - no .env: nothing to run against
        pytest.skip("no settings for the AI providers")
    results = []
    async with httpx.AsyncClient(timeout=60) as http:
        ai = AIClient(
            groq_api_key=settings.groq_api_keys,
            gemini_api_key=settings.gemini_api_keys,
            llm_model=os.environ.get("LIVE_LLM_MODEL", settings.llm_model),
            fallback_model=settings.fallback_model,
            http=http,
        )
        for phrase in load_cases():
            tools = tool_definitions()
            if phrase.forwarded:
                tools = [t for t in tools if t["function"]["name"] == "create_task"]
            messages = build_messages(context_for(phrase), phrase.text, forwarded=phrase.forwarded)
            reply = await ai.complete(messages, tools)
            assert reply.ok, f"{phrase.id}: {reply.error}"
            results.append(match_case(phrase, reply.tool_calls))
    print("\n" + render_report(results))
