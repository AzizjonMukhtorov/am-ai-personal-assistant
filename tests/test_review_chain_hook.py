"""The review hook: a finished feature goes to the tester, his findings to the fixer."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

HOOK = Path(__file__).parents[1] / ".claude/hooks/plan_review.py"
REPORT = "**F-02 Настройки: принято с замечаниями** — итог.\n\n**Находки**\n1. **[важно]** Ошибка."
CLEAN_REPORT = "**F-02 Настройки: принято** — всё работает.\n\n**Проверки:** pytest — 5 пройдено."


class Project:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "test")
        self.git("config", "commit.gpgsign", "false")
        (root / "docs").mkdir()
        self.finish("F-01")
        self.hook("PostToolUse", tool_name="Bash")  # features finished before the hook

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def finish(self, *features: str) -> None:
        with (self.root / "docs/PLAN.md").open("a") as plan:
            plan.writelines(f"### [x] {feature}. Название\n" for feature in features)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "docs")

    def hook(
        self, event: str, session: str = "work", env: dict[str, str] | None = None, **data: Any
    ) -> dict[str, Any]:
        clean = {key: value for key, value in os.environ.items() if key != "AM_AUTOPILOT"}
        result = subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps({"hook_event_name": event, "session_id": session, **data}),
            env={**clean, "CLAUDE_PROJECT_DIR": str(self.root), **(env or {})},
            capture_output=True,
            text=True,
            check=True,
        )
        output: dict[str, Any] = json.loads(result.stdout) if result.stdout else {}
        return output

    def start_tester(self) -> None:
        self.hook(
            "PostToolUse",
            tool_name="mcp__ccd_session__start_session",
            tool_input={"title": "Ревью F-02", "prompt": "Прочитай .claude/agents/tester.md"},
        )

    def start_fixer(self, description: str, session: str = "work") -> None:
        self.hook(
            "PostToolUse",
            session=session,
            tool_name="Agent",
            tool_input={"subagent_type": "fixer", "description": description, "prompt": "Отчёт"},
        )

    def report(self, text: str) -> None:
        self.hook("Stop", session="tester", last_assistant_message=text)


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)


@pytest.fixture
def finished(project: Project) -> Project:
    project.finish("F-02")
    project.hook("PostToolUse", tool_name="Bash")
    return project


def test_nothing_happens_without_a_finished_feature(project: Project) -> None:
    assert project.hook("PostToolUse", tool_name="Bash") == {}
    assert project.hook("Stop") == {}


def test_commit_of_a_finished_feature_asks_for_the_tester(project: Project) -> None:
    project.finish("F-02")
    output = project.hook("PostToolUse", tool_name="Bash")
    context = output["hookSpecificOutput"]["additionalContext"]
    assert "F-02" in context
    assert "tester.md" in context
    assert project.hook("PostToolUse", tool_name="Bash") == {}


def test_turn_does_not_end_before_the_tester_starts(finished: Project) -> None:
    output = finished.hook("Stop")
    assert output["decision"] == "block"
    assert "tester.md" in output["reason"]
    finished.start_tester()
    assert finished.hook("Stop") == {}


def test_turn_does_not_end_before_the_fixer_gets_the_findings(finished: Project) -> None:
    finished.start_tester()
    finished.report(REPORT)
    output = finished.hook("Stop")
    assert output["decision"] == "block"
    assert "fixer" in output["reason"]
    [saved] = (finished.root / ".autopilot/reviews").glob("F-02*.md")
    assert str(saved) in output["reason"]
    assert saved.read_text() == REPORT
    finished.start_fixer("Исправить F-02")
    assert finished.hook("Stop") == {}


def test_report_of_a_tester_subagent_is_taken_too(finished: Project) -> None:
    finished.hook(
        "PostToolUse",
        tool_name="Agent",
        tool_input={"subagent_type": "tester", "description": "Ревью F-02", "prompt": "F-02"},
    )
    finished.hook("SubagentStop", agent_type="tester", last_assistant_message=REPORT)
    assert "fixer" in finished.hook("Stop")["reason"]


def test_clean_report_ends_the_chain(finished: Project) -> None:
    finished.start_tester()
    finished.report(CLEAN_REPORT)
    assert finished.hook("Stop") == {}


def test_retelling_by_the_working_session_is_not_a_report(finished: Project) -> None:
    finished.start_tester()
    assert finished.hook("Stop", last_assistant_message=CLEAN_REPORT) == {}
    finished.report(REPORT)
    assert finished.hook("Stop")["decision"] == "block"


def test_other_sessions_are_not_blocked(finished: Project) -> None:
    assert finished.hook("Stop", session="other") == {}


def test_fixer_for_another_feature_does_not_count(finished: Project) -> None:
    finished.start_tester()
    finished.report(REPORT)
    finished.start_fixer("Исправить F-01")
    assert finished.hook("Stop")["decision"] == "block"
    finished.start_fixer("Исправить F-02", session="other")
    assert finished.hook("Stop") == {}


def test_blocks_once_per_turn(finished: Project) -> None:
    assert finished.hook("Stop", stop_hook_active=True) == {}
    assert finished.hook("Stop")["decision"] == "block"


def test_owner_can_skip_a_feature(finished: Project) -> None:
    subprocess.run(
        [sys.executable, str(HOOK), "skip", "F-02"],
        env={**os.environ, "CLAUDE_PROJECT_DIR": str(finished.root)},
        check=True,
    )
    assert finished.hook("Stop") == {}


def test_silent_under_the_autopilot(project: Project) -> None:
    project.finish("F-02")
    autopilot = {"AM_AUTOPILOT": "1"}
    assert project.hook("PostToolUse", env=autopilot, tool_name="Bash") == {}
    assert project.hook("Stop", env=autopilot) == {}
