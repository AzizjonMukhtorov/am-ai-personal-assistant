"""The plan loop: every request to start an agent asks to choose his model by difficulty."""

from pathlib import Path

import pytest

from tests.test_plan_loop_hook import Loop
from tests.test_review_chain_hook import CLEAN_REPORT, REPORT

ROOT = Path(__file__).parents[1]


@pytest.fixture
def loop(tmp_path: Path) -> Loop:
    """F-02 is just finished, F-03 is not done yet."""
    project = Loop(tmp_path)
    project.plan("F-03")
    project.finish("F-02")
    return project


def asks_for_model(text: str) -> bool:
    return "«Выбор модели»" in text and "model" in text


def test_tester_request_asks_for_a_model(loop: Loop) -> None:
    output = loop.hook("PostToolUse", tool_name="Bash")
    assert asks_for_model(output["hookSpecificOutput"]["additionalContext"])


def test_fixer_request_asks_for_a_model(loop: Loop) -> None:
    loop.hook("PostToolUse", tool_name="Bash")
    loop.start_tester()
    loop.report(REPORT)
    assert asks_for_model(loop.hook("Stop")["reason"])


def test_builder_request_asks_for_a_model(loop: Loop) -> None:
    loop.hook("PostToolUse", tool_name="Bash")
    loop.start_tester()
    loop.report(CLEAN_REPORT)
    assert asks_for_model(loop.hook("Stop")["reason"])


def test_deployer_request_asks_for_a_model(loop: Loop) -> None:
    loop.command("deploy", "deploy@server.test")
    loop.hook("PostToolUse", tool_name="Bash")
    loop.start_tester()
    loop.report(CLEAN_REPORT)
    reason = loop.hook("Stop")["reason"]
    assert "deployer" in reason
    assert asks_for_model(reason)


def test_rules_named_by_the_hook_exist() -> None:
    rules = (ROOT / "AGENTS.md").read_text().split("### Выбор модели\n")[1].split("\n### ")[0]
    for name in ("haiku", "sonnet", "opus", "builder", "tester", "fixer", "deployer"):
        assert f"`{name}`" in rules
