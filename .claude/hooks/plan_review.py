#!/usr/bin/env python3
"""Hook that drives the plan loop: feature -> tester -> fixer -> deploy -> next feature.

A commit that marks plan features `[x]` opens a chain owned by the committing
session. The Stop hook does not let that session end its turn while the next
agent of the chain has not been started. State is kept inside .git, so all
worktrees share it: the tester works in his own worktree and his final message
is saved from there.

Stages: `finished` (start the tester) -> `testing` (wait for the report) ->
`reported` (start the fixer) -> `fixing` (wait for him) -> `reviewed` (start the
builder with the next feature) -> the chain is closed. A clean report leads
straight to `reviewed`. With a server set (`deploy USER@HOST`) a reviewed chain is deployed
before the builder: `reviewed` -> `deploying` -> `deployed`. A failed deploy leaves the chain
in `deploying`: the loop waits for the owner.

The builder and the tester work in new sessions, never as subagents: PreToolUse refuses those.
A started builder leaves a `building` chain of the session that started him, so that his commit
returns the chain to it (`finished`) and not to his own session. If he stops with a question
instead, the chain stays in `building` and the loop waits for the owner.

`plan_review.py skip F-NN` closes a chain by hand; `pause` and `resume` stop
and continue the loop, reviews already open are finished anyway. `deploy off` stops the
deploys. The server is kept in .git/deploy-target: the repository is public.
"""

import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

DONE = re.compile(r"^### \[x\] (F-\d+[a-z]?)\.", re.MULTILINE)
TODO = re.compile(r"^### \[ \] (F-\d+[a-z]?)\.", re.MULTILINE)
FEATURE = re.compile(r"F-\d+[a-z]?")
VERDICT = re.compile(r"\bпринят[аоы]?\b", re.IGNORECASE)
FINDINGS = re.compile(
    r"\[(критично|важно|мелочь)\]|требования без теста|с замечаниями|не принят", re.IGNORECASE
)
FIXED = re.compile(r"исправлени\w* по ревью", re.IGNORECASE)
# The summary of a compacted conversation comes as a final message too and quotes reports.
SUMMARY = re.compile(r"\s*<(summary|analysis)>")
DEPLOYED = re.compile(r"деплой[^:\n]*:[\s*]*выполнен", re.IGNORECASE)
PAUSED = "plan-loop-paused"
TARGET = "deploy-target"
SERVER = re.compile(r"\w[\w.-]*(@[A-Za-z0-9][A-Za-z0-9.-]*)?", re.ASCII)

# The difficulty is judged by the working session: the hook only reminds it of the rule.
MODEL = (
    " Перед запуском сам определи сложность задачи по AGENTS.md («Выбор модели»), передай "
    "подходящую модель параметром model и назови владельцу уровень, модель и причину одной фразой."
)

# The owner wants a clean session for every feature and every review.
NEW_SESSION = (
    "Субагентом не заменяй. Если start_session отказал, потому что ход начал не владелец — повтори "
    "с initiation «own_initiative» без wake_when_done: владелец запустит карточку сам. Если из-за "
    "model — повтори без model. Если по другой причине или недоступен — назови её владельцу и жди."
)

Chain = dict[str, Any]


def git(root: str, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", root, *args], capture_output=True, text=True, check=True, timeout=5
    )
    return result.stdout


class Chains:
    """Open review chains, saved in .git/review-chains.json."""

    def __init__(self, common: Path) -> None:
        self.path = common / "review-chains.json"
        self.items: list[Chain] = json.loads(self.path.read_text()) if self.path.exists() else []

    def save(self) -> None:
        temporary = self.path.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(self.items, ensure_ascii=False, indent=1))
        temporary.replace(self.path)

    def drop(self, features: set[str]) -> None:
        self.items = [chain for chain in self.items if not features & set(chain["features"])]


def newly_done(root: str, common: Path) -> list[str]:
    done = DONE.findall(git(root, "show", "HEAD:docs/PLAN.md"))
    state = common / "tester-announced"
    if not state.exists():
        # First run on this clone: features finished earlier are not reviewed.
        state.write_text("\n".join(done) + "\n")
        return []
    announced = set(state.read_text().split())
    new = [feature for feature in done if feature not in announced]
    if new:
        with state.open("a") as file:
            file.write("\n".join(new) + "\n")
    return new


def tester_request(chain: Chain, main_checkout: Path) -> str:
    features, sha = ", ".join(chain["features"]), chain["sha"]
    return (
        f"В docs/PLAN.md отмечено готовым: {features} (коммит {sha}). По правилу владельца из "
        "AGENTS.md («Ревью готовой функции») запусти тестировщика в новой сессии сейчас, до "
        "следующей функции и без вопроса владельцу: mcp__ccd_session__start_session, initiation "
        f"«user_asked», context «fresh», use_worktree true, title «Ревью {features}». В prompt: "
        f"прочитать {main_checkout}/.claude/agents/tester.md и действовать по нему; функции "
        f"{features}; в своём worktree выполнить `git checkout --detach {sha}`; интерпретатор "
        f"{main_checkout}/.venv/bin/python; закончить отчётом. {NEW_SESSION} Когда придёт отчёт "
        "с находками, сразу передай его исправителю (AGENTS.md, «Исправление находок»)." + MODEL
    )


def fixer_request(chain: Chain) -> str:
    features = ", ".join(chain["features"])
    return (
        f"Тестировщик закончил ревью {features}, отчёт сохранён: {chain['report']}. По правилу "
        "владельца из AGENTS.md («Исправление находок») запусти исправителя сейчас и без вопроса "
        f"владельцу: субагент fixer, description «Исправить {features}», в prompt — полный текст "
        "отчёта. Сначала закоммить свою работу. Если в основной папке уже работает другой "
        "исправитель, дождись его и запусти этого следом." + MODEL
    )


def deployer_request(features: str) -> str:
    return (
        f"Ревью {features} закончено. По правилу владельца из AGENTS.md («Деплой») проверь коммиты "
        "исправителя и сразу, без вопроса владельцу, запусти агента сервера: субагент deployer, "
        f"description «Деплой {features}», в prompt — номера функций и итог исправителя. Если тип "
        "deployer недоступен — обычный субагент, который прочитает .claude/agents/deployer.md и "
        "будет действовать по нему. Не запускай, если main остался с падающим тестом: спроси "
        "владельца. Если он отказался от деплоя: `python3 .claude/hooks/plan_review.py deploy off`."
        + MODEL
    )


def builder_request(feature: str, main_checkout: Path) -> str:
    return (
        f"Ревью закончено, следующая функция плана — {feature}. По правилу владельца из "
        "AGENTS.md («Цикл по плану») передай владельцу итог ревью и сразу, без вопроса, запусти "
        "исполнителя (builder) в новой сессии: mcp__ccd_session__start_session, initiation "
        "«user_asked», context «fresh», use_worktree false, wake_when_done true, title "
        f"«Выполнить {feature}». В prompt: прочитать {main_checkout}/.claude/agents/builder.md и "
        f"действовать по нему; работать в {main_checkout} на ветке main; функция {feature}; ответы "
        f"владельца, которые её касаются. {NEW_SESSION} Если владелец просил остановиться: "
        "`python3 .claude/hooks/plan_review.py pause`." + MODEL
    )


def refuse_subagent(data: dict[str, Any]) -> dict[str, Any]:
    kind = (data.get("tool_input") or {}).get("subagent_type")
    if kind not in ("builder", "tester"):
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"По правилу владельца {kind} работает только в новой сессии: запусти его через "
                f"mcp__ccd_session__start_session, в prompt — прочитать .claude/agents/{kind}.md "
                "и действовать по нему (AGENTS.md, «Новая сессия на каждую функцию»)."
            ),
        }
    }


def on_tool(data: dict[str, Any], root: str, common: Path, chains: Chains) -> dict[str, Any]:
    if data.get("tool_name") == "Bash":
        new = newly_done(root, common)
        if not new:
            return {}
        by_subagent = bool(data.get("agent_id"))
        building = next(
            (c for c in chains.items if c["stage"] == "building" and set(new) & set(c["features"])),
            None,
        )
        # The chain belongs to the session that started the builder.
        owner = building["session"] if building else data.get("session_id")
        elsewhere = by_subagent or owner != data.get("session_id")
        if building:
            chains.items.remove(building)
        chain = {
            "features": new,
            "sha": git(root, "rev-parse", "HEAD").strip(),
            "session": owner,
            "stage": "finished",
            # The stage whose request the working session has already seen.
            "asked": None if elsewhere else "finished",
        }
        chains.items.append(chain)
        chains.save()
        if elsewhere:
            return {}  # the working session starts the tester when the builder ends
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": tester_request(chain, common.parent),
            }
        }

    # An agent or a session has been started: is it the next one of a chain?
    call = data.get("tool_input") or {}
    prompt = str(call.get("prompt", ""))
    kind = call.get("subagent_type")
    is_fixer = kind == "fixer" or "agents/fixer.md" in prompt
    is_tester = kind == "tester" or "agents/tester.md" in prompt
    if kind == "deployer" or "agents/deployer.md" in prompt:
        for chain in chains.items:
            if chain["stage"] == "reviewed" and chain["session"] == data.get("session_id"):
                chain["stage"] = "deploying"
        chains.save()
        return {}
    if kind == "builder" or "agents/builder.md" in prompt:
        chains.items = [
            chain
            for chain in chains.items
            if chain["stage"] not in ("reviewed", "deployed", "building")
            or chain["session"] != data.get("session_id")
        ]
        if data.get("tool_name") != "Agent":  # a new session, not a subagent
            named = FEATURE.findall(str(call.get("title", ""))) or FEATURE.findall(prompt)
            feature = named[0] if named else next_feature(root)
            if feature:
                chains.items.append(
                    {
                        "features": [feature],
                        "session": data.get("session_id"),
                        "stage": "building",
                        "asked": None,
                    }
                )
        chains.save()
        return {}
    if not (is_fixer or is_tester):
        return {}
    title = f"{call.get('title', '')} {call.get('description', '')}"
    named = set(FEATURE.findall(title)) or set(FEATURE.findall(prompt[:200]))
    stage = "reported" if is_fixer else "finished"
    started = [
        chain
        for chain in chains.items
        if chain["stage"] == stage
        and (
            named & set(chain["features"]) if named else chain["session"] == data.get("session_id")
        )
    ]
    for chain in started:
        chain["stage"] = "fixing" if is_fixer else "testing"
    if started:
        chains.save()
    return {}


def take_report(data: dict[str, Any], common: Path, chains: Chains) -> None:
    """Saves the tester's final message and moves his chain on."""
    text = str(data.get("last_assistant_message") or "")
    if not VERDICT.search(text):
        return
    named = set(FEATURE.findall(text))
    for chain in list(chains.items):
        own = chain["session"] == data.get("session_id")
        if data["hook_event_name"] == "Stop" and own:
            continue  # the working session retells the report to the owner
        if chain["stage"] != "testing" or not named & set(chain["features"]):
            continue
        folder = common.parent / ".autopilot" / "reviews"
        folder.mkdir(parents=True, exist_ok=True)
        report = folder / f"{chain['features'][0]}-{datetime.now():%Y%m%d-%H%M%S}.md"
        report.write_text(text)
        if FINDINGS.search(text):
            chain.update(stage="reported", report=str(report))
        else:
            chain["stage"] = "reviewed"
        chains.save()


def take_fixes(data: dict[str, Any], chains: Chains) -> None:
    """Moves a chain on when the fixer's final message arrives."""
    text = str(data.get("last_assistant_message") or "")
    if not FIXED.search(text):
        return  # he has only paused, for example to wait for the tests
    named = set(FEATURE.findall(text))
    for chain in chains.items:
        own = chain["session"] == data.get("session_id")
        if data["hook_event_name"] == "Stop" and own:
            continue  # the working session retells the report to the owner
        if chain["stage"] == "fixing" and named & set(chain["features"]):
            chain["stage"] = "reviewed"
            chains.save()


def take_deploy(data: dict[str, Any], chains: Chains) -> None:
    """Moves the chains on when the deployer says that the new version runs."""
    if data["hook_event_name"] != "SubagentStop":
        return  # the working session retells the report to the owner
    if not DEPLOYED.search(str(data.get("last_assistant_message") or "")):
        return
    for chain in chains.items:
        if chain["stage"] == "deploying" and chain["session"] == data.get("session_id"):
            chain["stage"] = "deployed"
    chains.save()


def next_feature(root: str) -> str | None:
    found = TODO.search(git(root, "show", "HEAD:docs/PLAN.md"))
    return found.group(1) if found else None


def on_stop(data: dict[str, Any], root: str, common: Path, chains: Chains) -> dict[str, Any]:
    own = [chain for chain in chains.items if chain["session"] == data.get("session_id")]
    # Within one turn every stage is asked for once.
    repeated = bool(data.get("stop_hook_active"))
    asking = [chain for chain in own if not repeated or chain.get("asked") != chain["stage"]]
    requests = []
    for chain in asking:
        if chain["stage"] == "finished":
            requests.append(tester_request(chain, common.parent))
        elif chain["stage"] == "reported":
            requests.append(fixer_request(chain))
    if requests:
        requests.append(
            "Только если владелец сам отказался от этого шага: "
            "`python3 .claude/hooks/plan_review.py skip F-NN`."
        )
    elif (
        asking
        and (common / TARGET).exists()
        and all(chain["stage"] in ("reviewed", "deployed") for chain in own)
        and any(chain["stage"] == "reviewed" for chain in own)
    ):
        waiting = [chain["features"] for chain in own if chain["stage"] == "reviewed"]
        requests.append(deployer_request(", ".join(name for names in waiting for name in names)))
    elif asking and all(chain["stage"] in ("reviewed", "deployed") for chain in own):
        feature = next_feature(root)
        if feature is None:
            chains.items = [chain for chain in chains.items if chain not in own]
            chains.save()
        elif not (common / PAUSED).exists():
            requests.append(builder_request(feature, common.parent))
    if not requests:
        return {}
    for chain in asking:
        chain["asked"] = chain["stage"]
    chains.save()
    return {"decision": "block", "reason": "\n\n".join(requests)}


def main() -> None:
    # scripts/autopilot.sh runs the whole loop itself.
    if os.environ.get("AM_AUTOPILOT"):
        return
    root = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    try:
        common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
        chains = Chains(common)
        if sys.argv[1:2] == ["skip"]:
            chains.drop(set(sys.argv[2:]))
            chains.save()
            return
        if sys.argv[1:] == ["pause"]:
            (common / PAUSED).touch()
            return
        if sys.argv[1:] == ["resume"]:
            (common / PAUSED).unlink(missing_ok=True)
            return
        if sys.argv[1:2] == ["deploy"]:
            if sys.argv[2:] == ["off"]:
                (common / TARGET).unlink(missing_ok=True)
            elif len(sys.argv) == 3 and SERVER.fullmatch(sys.argv[2]):
                (common / TARGET).write_text(sys.argv[2] + "\n")
            else:
                sys.exit("usage: plan_review.py deploy USER@HOST | off")
            return
        data = json.load(sys.stdin)
        event = data.get("hook_event_name")
        output: dict[str, Any] = {}
        if event == "PreToolUse":
            output = refuse_subagent(data)
        elif event == "PostToolUse":
            output = on_tool(data, root, common, chains)
        elif event in ("Stop", "SubagentStop"):
            if not SUMMARY.match(str(data.get("last_assistant_message") or "")):
                take_report(data, common, chains)
                take_fixes(data, chains)
                take_deploy(data, chains)
            if event == "Stop":
                output = on_stop(data, root, common, chains)
    except (subprocess.SubprocessError, OSError, ValueError):
        return
    if output:
        print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
