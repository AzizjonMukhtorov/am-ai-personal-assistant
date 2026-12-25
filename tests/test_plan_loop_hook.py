"""The plan loop: after the tester and the fixer the hook asks for the next feature."""

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.test_review_chain_hook import CLEAN_REPORT, HOOK, REPORT, Project

FIXED = "**Исправления по ревью F-02:** исправлено 1 из 1 — готово."


class Loop(Project):
    def plan(self, *features: str) -> None:
        with (self.root / "docs/PLAN.md").open("a") as plan:
            plan.writelines(f"### [ ] {feature}. Название\n" for feature in features)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "docs: plan")

    def mark_done(self, feature: str) -> None:
        plan = self.root / "docs/PLAN.md"
        plan.write_text(plan.read_text().replace(f"[ ] {feature}.", f"[x] {feature}."))
        self.git("commit", "-aqm", "docs")

    def start_builder(self, **call: Any) -> None:
        call = call or {"subagent_type": "builder", "description": "Выполнить F-03"}
        self.hook("PostToolUse", tool_name="Agent", tool_input={"prompt": "F-03", **call})

    def fixer_ends(self, text: str = FIXED) -> None:
        self.hook("SubagentStop", agent_type="fixer", agent_id="a1", last_assistant_message=text)

    def command(self, *args: str) -> None:
        env = {key: value for key, value in os.environ.items() if key != "AM_AUTOPILOT"}
        subprocess.run(
            [sys.executable, str(HOOK), *args],
            env={**env, "CLAUDE_PROJECT_DIR": str(self.root)},
            check=True,
        )


@pytest.fixture
def loop(tmp_path: Path) -> Loop:
    """F-02 is with the tester, F-03 and F-04 are not done yet."""
    project = Loop(tmp_path)
    project.finish("F-02")
    project.hook("PostToolUse", tool_name="Bash")
    project.plan("F-03", "F-04")
    project.start_tester()
    return project


def asks_builder(output: dict[str, Any], feature: str = "F-03") -> bool:
    reason = output.get("reason", "")
    return output.get("decision") == "block" and "builder" in reason and feature in reason


def test_next_feature_starts_after_a_clean_report(loop: Loop) -> None:
    assert loop.hook("Stop") == {}
    loop.report(CLEAN_REPORT)
    output = loop.hook("Stop")
    assert asks_builder(output)
    assert "F-04" not in output["reason"]


def test_next_feature_waits_for_the_fixer_to_finish(loop: Loop) -> None:
    loop.report(REPORT)
    assert not asks_builder(loop.hook("Stop"))
    loop.start_fixer("Исправить F-02")
    assert loop.hook("Stop") == {}
    loop.fixer_ends("Жду pytest.")
    assert loop.hook("Stop") == {}
    loop.fixer_ends()
    assert asks_builder(loop.hook("Stop"))


def test_loop_goes_round(loop: Loop) -> None:
    loop.report(CLEAN_REPORT)
    loop.start_builder()
    assert loop.hook("Stop") == {}
    loop.mark_done("F-03")
    # The builder is a subagent: the main session starts the tester, not he.
    assert loop.hook("PostToolUse", tool_name="Bash", agent_id="b1", agent_type="builder") == {}
    output = loop.hook("Stop")
    assert "tester.md" in output["reason"]
    assert "F-03" in output["reason"]


def test_builder_with_a_question_is_not_started_again(loop: Loop) -> None:
    loop.report(CLEAN_REPORT)
    loop.start_builder()
    loop.hook("SubagentStop", agent_type="builder", last_assistant_message="**F-03: нужен ответ**")
    assert loop.hook("Stop") == {}


def test_builder_run_by_an_ordinary_agent_counts(loop: Loop) -> None:
    loop.report(CLEAN_REPORT)
    loop.start_builder(prompt="Прочитай .claude/agents/builder.md", description="F-03")
    assert loop.hook("Stop") == {}


def test_loop_ends_with_the_plan(loop: Loop) -> None:
    loop.mark_done("F-03")
    loop.mark_done("F-04")
    loop.report(CLEAN_REPORT)
    assert loop.hook("Stop") == {}


def test_next_feature_waits_for_every_open_review(loop: Loop) -> None:
    loop.mark_done("F-03")
    loop.hook("PostToolUse", tool_name="Bash")
    loop.report(CLEAN_REPORT)
    output = loop.hook("Stop")
    assert "tester.md" in output["reason"]
    assert "builder" not in output["reason"]


def test_owner_can_pause_and_resume(loop: Loop) -> None:
    loop.command("pause")
    loop.report(REPORT)
    assert "fixer" in loop.hook("Stop")["reason"]  # the review itself is finished
    loop.start_fixer("Исправить F-02")
    loop.fixer_ends()
    assert loop.hook("Stop") == {}
    loop.command("resume")
    assert asks_builder(loop.hook("Stop"))


def test_agents_that_finish_within_one_turn_do_not_break_the_loop(loop: Loop) -> None:
    loop.report(REPORT)
    assert "fixer" in loop.hook("Stop")["reason"]
    loop.start_fixer("Исправить F-02")
    loop.fixer_ends()
    assert asks_builder(loop.hook("Stop", stop_hook_active=True))
    assert loop.hook("Stop", stop_hook_active=True) == {}
    loop.start_builder()
    loop.mark_done("F-03")
    loop.hook("PostToolUse", tool_name="Bash", agent_id="b1", agent_type="builder")
    assert "tester.md" in loop.hook("Stop", stop_hook_active=True)["reason"]
    assert loop.hook("Stop", stop_hook_active=True) == {}
