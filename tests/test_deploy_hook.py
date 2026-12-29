"""The plan loop with a server: what is reviewed is deployed before the next feature."""

from pathlib import Path

import pytest

from tests.test_plan_loop_hook import Loop, asks_builder
from tests.test_review_chain_hook import CLEAN_REPORT, REPORT

DONE = "**Деплой F-02: выполнен** — работает новая версия."
FAILED = "**Деплой F-02: не выполнен** — сборка не удалась."


class Server(Loop):
    def start_deployer(self) -> None:
        call = {"subagent_type": "deployer", "description": "Деплой F-02", "prompt": "F-02"}
        self.hook("PostToolUse", tool_name="Agent", tool_input=call)

    def deployer_ends(self, text: str) -> None:
        self.hook("SubagentStop", agent_type="deployer", agent_id="d1", last_assistant_message=text)

    def asks_deployer(self) -> bool:
        output = self.hook("Stop")
        return output.get("decision") == "block" and "deployer" in output["reason"]


@pytest.fixture
def loop(tmp_path: Path) -> Server:
    """F-02 is with the tester, F-03 is next."""
    loop = Server(tmp_path)
    loop.finish("F-02")
    loop.hook("PostToolUse", tool_name="Bash")
    loop.plan("F-03")
    loop.start_tester()
    loop.command("deploy", "deploy@example.com")
    return loop


def test_the_fixer_is_followed_by_the_deploy_and_then_the_next_feature(loop: Server) -> None:
    loop.report(REPORT)
    assert not loop.asks_deployer()
    loop.start_fixer("Исправить F-02")
    assert loop.hook("Stop") == {}
    loop.fixer_ends()
    assert loop.asks_deployer()
    loop.start_deployer()
    assert loop.hook("Stop") == {}
    loop.deployer_ends(DONE)
    assert asks_builder(loop.hook("Stop"))
    loop.start_builder()
    assert loop.hook("Stop") == {}


def test_a_clean_report_is_deployed_too(loop: Server) -> None:
    loop.report(CLEAN_REPORT)
    assert loop.asks_deployer()


def test_a_failed_deploy_stops_the_loop_until_it_is_repeated(loop: Server) -> None:
    loop.report(CLEAN_REPORT)
    loop.start_deployer()
    loop.deployer_ends(FAILED)
    assert loop.hook("Stop") == {}
    loop.deployer_ends("Жду сборку.")
    assert loop.hook("Stop") == {}
    loop.deployer_ends(DONE)
    assert asks_builder(loop.hook("Stop"))


def test_retelling_by_the_working_session_is_not_a_deploy(loop: Server) -> None:
    loop.report(CLEAN_REPORT)
    loop.start_deployer()
    assert loop.hook("Stop", last_assistant_message=DONE) == {}
    assert loop.hook("Stop") == {}


def test_the_last_feature_is_deployed_and_the_loop_ends(loop: Server) -> None:
    loop.report(CLEAN_REPORT)
    loop.start_deployer()
    loop.mark_done("F-03")
    loop.deployer_ends(DONE)
    assert loop.hook("Stop") == {}


def test_a_pause_does_not_cancel_the_deploy(loop: Server) -> None:
    loop.command("pause")
    loop.report(CLEAN_REPORT)
    assert loop.asks_deployer()
    loop.start_deployer()
    loop.deployer_ends(DONE)
    assert loop.hook("Stop") == {}


def test_the_owner_can_turn_the_deploys_off(loop: Server) -> None:
    loop.command("deploy", "off")
    loop.report(CLEAN_REPORT)
    assert asks_builder(loop.hook("Stop"))


def test_the_server_is_not_kept_in_the_repository(loop: Server) -> None:
    assert (loop.root / ".git/deploy-target").read_text() == "deploy@example.com\n"
    loop.git("diff", "--quiet")
