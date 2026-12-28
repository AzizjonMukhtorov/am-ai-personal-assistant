"""The review hook does not take the summary of a compacted conversation for a report."""

from pathlib import Path

import pytest

from tests.test_plan_loop_hook import FIXED, Loop, asks_builder
from tests.test_review_chain_hook import REPORT

SUMMARIES = [
    "<summary>\n1. Ревью F-02: не принято, [важно] одна находка.\n{text}\n</summary>",
    "\n<analysis>\nNotes.\n</analysis>\n<summary>\n{text}\n</summary>",
]


@pytest.fixture
def loop(tmp_path: Path) -> Loop:
    loop = Loop(tmp_path)
    loop.plan("F-02", "F-03")
    loop.mark_done("F-02")
    loop.hook("PostToolUse", tool_name="Bash")
    loop.start_tester()
    return loop


@pytest.mark.parametrize("summary", SUMMARIES)
def test_a_summary_is_not_a_report(loop: Loop, summary: str) -> None:
    text = summary.format(text=REPORT)
    loop.hook("SubagentStop", last_assistant_message=text)
    assert not (loop.root / ".autopilot").exists()
    assert loop.hook("Stop") == {}  # the tester is still working

    loop.report(REPORT)
    [saved] = (loop.root / ".autopilot/reviews").iterdir()
    assert saved.read_text() == REPORT


@pytest.mark.parametrize("summary", SUMMARIES)
def test_a_summary_does_not_end_the_work_of_the_fixer(loop: Loop, summary: str) -> None:
    loop.report(REPORT)
    loop.start_fixer("Исправить F-02")
    loop.hook("SubagentStop", last_assistant_message=summary.format(text=FIXED))
    assert loop.hook("Stop") == {}

    loop.fixer_ends()
    assert asks_builder(loop.hook("Stop"))
