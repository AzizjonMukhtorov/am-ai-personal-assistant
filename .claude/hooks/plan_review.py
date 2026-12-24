#!/usr/bin/env python3
"""PostToolUse hook: when a commit marks plan features as done, ask for a review.

Compares the features marked `[x]` in the committed docs/PLAN.md with the ones
already announced (kept inside .git, shared by all worktrees). For new ones it
tells the working session to start the tester (.claude/agents/tester.md).
"""

import json
import os
import re
import subprocess
from pathlib import Path

DONE = re.compile(r"^### \[x\] (F-\d+[a-z]?)\.", re.MULTILINE)


def git(root: str, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", root, *args], capture_output=True, text=True, check=True, timeout=5
    )
    return result.stdout


def main() -> None:
    # scripts/autopilot.sh runs the tester itself.
    if os.environ.get("AM_AUTOPILOT"):
        return
    root = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    try:
        done = DONE.findall(git(root, "show", "HEAD:docs/PLAN.md"))
        sha = git(root, "rev-parse", "HEAD").strip()
        common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    except (subprocess.SubprocessError, OSError):
        return

    state = Path(common) / "tester-announced"
    if not state.exists():
        # First run on this clone: features finished earlier are not reviewed.
        state.write_text("\n".join(done) + "\n")
        return
    announced = set(state.read_text().split())
    new = [feature for feature in done if feature not in announced]
    if not new:
        return
    with state.open("a") as file:
        file.write("\n".join(new) + "\n")

    features = ", ".join(new)
    main_checkout = Path(common).parent
    message = (
        f"В docs/PLAN.md отмечено готовым: {features} (коммит {sha}). По правилу владельца из "
        "AGENTS.md («Ревью готовой функции») запусти тестировщика в новой сессии сейчас, до "
        "следующей функции: mcp__ccd_session__start_session, initiation «user_asked», context "
        f"«fresh», use_worktree true, title «Ревью {features}». В prompt: прочитать "
        f"{main_checkout}/.claude/agents/tester.md и действовать по нему; функции {features}; "
        f"в своём worktree выполнить `git checkout --detach {sha}`; интерпретатор "
        f"{main_checkout}/.venv/bin/python; закончить отчётом. Если start_session недоступен — "
        "запусти субагента tester с тем же заданием. Когда придёт отчёт с находками, передай его "
        "исправителю (AGENTS.md, «Исправление находок»)."
    )
    print(
        json.dumps(
            {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": message}},
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
