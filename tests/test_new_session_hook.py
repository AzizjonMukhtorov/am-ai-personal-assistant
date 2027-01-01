"""The plan loop: every feature is built and reviewed in a new session, not by a subagent."""

import json
from pathlib import Path
from typing import Any

import pytest

from tests.test_plan_loop_hook import Loop, asks_builder
from tests.test_review_chain_hook import CLEAN_REPORT

ROOT = Path(__file__).parents[1]
START = "mcp__ccd_session__start_session"


class Sessions(Loop):
    def start_builder_session(self, feature: str = "F-03", session: str = "work") -> None:
        call = {
            "title": f"Выполнить {feature}",
            "prompt": "Прочитай .claude/agents/builder.md и действуй по нему",
        }
        self.hook("PostToolUse", session=session, tool_name=START, tool_input=call)

    def try_agent(self, kind: str) -> dict[str, Any]:
        call = {"subagent_type": kind, "description": "F-03", "prompt": "F-03"}
        return self.hook("PreToolUse", tool_name="Agent", tool_input=call)


@pytest.fixture
def loop(tmp_path: Path) -> Sessions:
    """F-02 is accepted, F-03 and F-04 are not done yet."""
    project = Sessions(tmp_path)
    project.finish("F-02")
    project.hook("PostToolUse", tool_name="Bash")
    project.plan("F-03", "F-04")
    project.start_tester()
    project.report(CLEAN_REPORT)
    return project


def test_builder_is_asked_for_in_a_new_session(loop: Sessions) -> None:
    output = loop.hook("Stop")
    assert asks_builder(output)
    assert "start_session" in output["reason"]
    assert "Выполнить F-03" in output["reason"]
    assert "субагент builder" not in output["reason"]


def test_tester_is_not_replaced_by_a_subagent(loop: Sessions) -> None:
    loop.mark_done("F-03")
    output = loop.hook("PostToolUse", tool_name="Bash")
    context = output["hookSpecificOutput"]["additionalContext"]
    assert "start_session" in context
    assert "запусти субагента" not in context


def test_review_returns_to_the_session_that_started_the_builder(loop: Sessions) -> None:
    loop.start_builder_session()
    assert loop.hook("Stop") == {}
    loop.mark_done("F-03")
    assert loop.hook("PostToolUse", session="builder", tool_name="Bash") == {}
    assert loop.hook("Stop", session="builder") == {}
    output = loop.hook("Stop")
    assert output["decision"] == "block"
    assert "tester.md" in output["reason"]
    assert "F-03" in output["reason"]


def test_loop_goes_on_after_a_feature_built_in_a_session(loop: Sessions) -> None:
    loop.start_builder_session()
    loop.mark_done("F-03")
    loop.hook("PostToolUse", session="builder", tool_name="Bash")
    call = {"title": "Ревью F-03", "prompt": "Прочитай .claude/agents/tester.md"}
    loop.hook("PostToolUse", tool_name=START, tool_input=call)
    loop.report(CLEAN_REPORT.replace("F-02", "F-03"))
    assert asks_builder(loop.hook("Stop"), "F-04")


def test_session_with_a_question_is_not_started_again(loop: Sessions) -> None:
    loop.start_builder_session()
    loop.hook("Stop", session="builder", last_assistant_message="**F-03: нужен ответ**")
    assert loop.hook("Stop") == {}


def test_builder_started_again_leaves_one_chain(loop: Sessions) -> None:
    loop.start_builder_session()
    loop.start_builder_session()
    chains = json.loads((loop.root / ".git/review-chains.json").read_text())
    assert [chain["features"] for chain in chains] == [["F-03"]]


def test_feature_finished_without_a_builder_belongs_to_its_session(loop: Sessions) -> None:
    loop.start_builder_session("F-04")
    loop.mark_done("F-03")
    output = loop.hook("PostToolUse", session="other", tool_name="Bash")
    assert "tester.md" in output["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("kind", ["builder", "tester"])
def test_builder_and_tester_subagents_are_refused(loop: Sessions, kind: str) -> None:
    decision = loop.try_agent(kind)["hookSpecificOutput"]
    assert decision["hookEventName"] == "PreToolUse"
    assert decision["permissionDecision"] == "deny"
    assert "start_session" in decision["permissionDecisionReason"]


@pytest.mark.parametrize("kind", ["fixer", "deployer", "Explore"])
def test_other_subagents_are_allowed(loop: Sessions, kind: str) -> None:
    assert loop.try_agent(kind) == {}


def test_hook_is_connected_before_an_agent_starts() -> None:
    settings = json.loads((ROOT / ".claude/settings.json").read_text())
    [entry] = settings["hooks"]["PreToolUse"]
    assert entry["matcher"] == "Agent"
    assert "plan_review.py" in entry["hooks"][0]["command"]
