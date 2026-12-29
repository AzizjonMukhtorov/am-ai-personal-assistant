"""scripts/deploy.sh against a pretended server: `ssh` runs the command in another home folder.

Git is real; docker, backup.sh and restore.sh only write themselves to a journal.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
DOCKER = """case "$*" in
*"up -d --build") [ ! -e "$HOME/no-build" ] || exit 1;;
*"ps -aq app") echo c1;;
"inspect -f {{.State.StartedAt}} c1") echo 2026-01-01T00:00:00Z;;
inspect*) [ ! -e "$HOME/restarts" ] || date +%N >>"$HOME/runs"
    echo "running 0 $(cat "$HOME/runs" 2>/dev/null | tail -n 1)";;
logs*) [ -e "$HOME/silent" ] || echo "Run polling for bot @bot";;
esac"""
BACKUP = """[ ! -e "$HOME/no-backup" ] || exit 1
touch "$HOME/backups/assistant-$(date +%F).dump.gpg\""""


class Setup:
    def __init__(self, tmp: Path) -> None:
        self.pc, self.home, self.bin = tmp / "pc", tmp / "home", tmp / "bin"
        self.journal = tmp / "journal"
        for folder in (self.pc / "scripts", self.pc / "docs", self.home / "backups", self.bin):
            folder.mkdir(parents=True)
        shutil.copy(ROOT / "scripts/deploy.sh", self.pc / "scripts")
        shutil.copy(ROOT / "docs/SETUP.md", self.pc / "docs")
        self.script(self.pc / "scripts/backup.sh", BACKUP)
        self.script(self.pc / "scripts/restore.sh", "")
        self.script(self.home / "backup.sh", BACKUP)
        self.script(self.bin / "docker", DOCKER)
        run = f'cd "{self.home}"\nHOME="{self.home}" bash -c "${{@: -1}}"'
        self.script(self.bin / "ssh", run, arguments="${*:1:$#-1}")  # not the command itself
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", tmp / "origin"], check=True)
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", str(tmp / "origin"))
        self.commit("first")
        subprocess.run(["git", "clone", "-q", tmp / "origin", self.home / "assistant"], check=True)
        self.old = self.commit("second")

    def script(self, path: Path, body: str, arguments: str = "$*") -> None:
        path.write_text(f'#!/bin/bash\necho "{path.name} {arguments}" >>"{self.journal}"\n{body}\n')
        path.chmod(0o755)

    def git(self, *args: str, cwd: Path | None = None) -> str:
        user = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        done = subprocess.run(
            ["git", *user, *args], cwd=cwd or self.pc, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(self, text: str) -> str:
        """A new commit in main, already pushed; returns the one before it."""
        (self.pc / "file").write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", text)
        self.git("push", "-q", "origin", "main")
        return self.git("rev-list", "--max-count=2", "HEAD").split()[-1]

    def on_server(self) -> str:
        return self.git("rev-parse", "HEAD", cwd=self.home / "assistant")

    def deploy(self, target: str = "deploy@example.com") -> tuple[int, str]:
        done = subprocess.run(
            ["bash", self.pc / "scripts/deploy.sh", *([target] if target else [])],
            env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "DEPLOY_PAUSE": "0"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        return done.returncode, done.stdout + done.stderr

    def ran(self, command: str) -> bool:
        return self.journal.exists() and command in self.journal.read_text()


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(tmp_path)


def test_the_new_version_is_installed_after_a_copy(setup: Setup) -> None:
    code, output = setup.deploy()

    assert code == 0, output
    assert setup.on_server() == setup.git("rev-parse", "HEAD")
    [_copy] = setup.home.glob(f"backups/before-update-*-{setup.old[:7]}.dump.gpg")
    journal = setup.journal.read_text()
    assert journal.index("backup.sh") < journal.index("up -d --build")
    assert setup.ran("restore.sh --check")
    assert "ok" in output
    assert (setup.home / "backup-old.sh").exists()  # the owner's own script is kept


def test_nothing_is_touched_without_a_copy(setup: Setup) -> None:
    (setup.home / "no-backup").touch()

    code, output = setup.deploy()

    assert (code, setup.on_server()) == (1, setup.old), output
    assert not setup.ran("up -d")


def test_a_failed_build_is_told_and_repeated_without_a_second_copy(setup: Setup) -> None:
    (setup.home / "no-build").touch()
    assert setup.deploy()[0] == 2
    (setup.home / "no-build").unlink()

    code, output = setup.deploy()

    assert code == 0, output
    assert len(list(setup.home.glob("backups/before-update-*"))) == 1


@pytest.mark.parametrize("trouble", ["silent", "restarts"])
def test_a_bot_that_does_not_run_is_a_failure(setup: Setup, trouble: str) -> None:
    (setup.home / trouble).touch()

    assert setup.deploy()[0] == 2
    assert not setup.ran("restore.sh --replace")


def test_only_what_is_pushed_is_deployed(setup: Setup) -> None:
    (setup.pc / "file").write_text("not committed")
    assert setup.deploy()[0] == 1
    setup.git("commit", "-qam", "not pushed")
    assert setup.deploy()[0] == 1
    assert setup.on_server() == setup.old
    assert not setup.journal.exists() or not setup.ran("docker")


def test_a_rolled_back_server_waits_for_the_owner(setup: Setup) -> None:
    setup.git("checkout", "-q", "--detach", cwd=setup.home / "assistant")

    code, output = setup.deploy()

    assert (code, setup.on_server()) == (1, setup.old)
    assert "rolled back" in output


def test_changes_made_on_the_server_are_not_lost(setup: Setup) -> None:
    (setup.home / "assistant/file").write_text("changed by hand")

    assert setup.deploy()[0] == 1
    assert (setup.home / "assistant/file").read_text() == "changed by hand"


@pytest.mark.parametrize("target", ["", "-oProxyCommand=x", "a b", "deploy@-x"])
def test_a_wrong_server_is_refused(setup: Setup, target: str) -> None:
    code, _ = setup.deploy(target)

    assert code == 1
    assert not setup.ran("ssh")


def test_the_server_is_taken_from_the_git_folder(setup: Setup) -> None:
    (setup.pc / ".git/deploy-target").write_text("deploy@example.com\n")

    assert setup.deploy("")[0] == 0
    assert setup.ran("deploy@example.com")
