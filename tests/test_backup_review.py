"""Review of F-58: copies after a break, scripts outside the repository, stops halfway, and
the commands of docs/SETUP.md for an update and a rollback.

The server and its database are those of test_backup.py.
"""
# ruff: noqa: F811 - the fixtures are imported from test_backup.py.

import contextlib
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.test_backup import (  # noqa: F401
    COMPOSE,
    ROOT,
    Server,
    server,
    stack,
)

DOCKER = shutil.which("docker")

# --- which copies stay --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ages",
    [
        range(15, 26),  # cron has not worked for two weeks
        range(20, 35),  # the clock of the server is 20 days ahead
        range(400, 415),
        [*range(1, 7), 15, 16, 17],  # six days after the break
        [15],
    ],
)
def test_all_copies_stay_until_new_ones_cover_a_week(server: Server, ages: list[int]) -> None:
    copies = [server.copy_of(age) for age in ages]
    for copy in copies:
        copy.write_text("x")

    result = server.backup()

    assert result.returncode == 0, result.stderr
    assert server.files() == {copy.name for copy in [*copies, server.copy_of()]}
    old = sum(age > 14 for age in ages)
    assert f"kept {old} copies older than 14 days" in result.stdout


@pytest.mark.parametrize("ages", [range(1, 8), range(1, 15), [7], [14]])
def test_old_copies_go_when_newer_ones_cover_a_week(server: Server, ages: list[int]) -> None:
    kept = [server.copy_of(age) for age in ages]
    for copy in [*kept, server.copy_of(15), server.copy_of(16), server.copy_of(90)]:
        copy.write_text("x")

    result = server.backup()

    assert result.returncode == 0, result.stderr
    assert server.files() == {copy.name for copy in [*kept, server.copy_of()]}
    assert "kept" not in result.stdout


# --- the scripts next to the repository, as cron runs them ----------------------------------------


def test_scripts_work_outside_the_repository(server: Server) -> None:
    """An older commit in ~/assistant has no scripts; the copies are made all the same."""
    for name in ("backup.sh", "restore.sh"):
        shutil.move(server.home / "assistant/scripts" / name, server.home / name)
    # On the server the project is known only from the folder with docker-compose.yml.
    compose_file = server.home / "assistant/docker-compose.yml"
    compose_file.write_text(f"name: {server.stack.project}\n{COMPOSE}")
    env = server.environment()
    del env["COMPOSE_PROJECT_NAME"]

    made = server.run(str(server.home / "backup.sh"), env=env)
    checked = server.run(str(server.home / "restore.sh"), "--check", str(server.copy_of()), env=env)

    assert made.returncode == 0, made.stderr
    assert checked.returncode == 0, checked.stderr
    assert "tasks 30" in checked.stdout


# --- an error in the middle of a pipeline ---------------------------------------------------------


def dump_whole_but_failed(server: Server) -> str:
    """All of the dump is there, only the exit status says that pg_dump failed."""
    body = f'case "$*" in *"exec pg_dump"*) {DOCKER} "$@"; exit 1;; esac\nexec {DOCKER} "$@"'
    return server.fake("docker", body)


def decryption_failed(server: Server) -> str:
    body = 'case "$*" in *--decrypt*) /usr/bin/gpg "$@"; exit 2;; esac\nexec /usr/bin/gpg "$@"'
    return server.fake("gpg", body)


@pytest.mark.parametrize("break_it", [dump_whole_but_failed, decryption_failed])
def test_an_error_before_the_end_of_a_pipeline_fails_the_backup(
    server: Server, break_it: Callable[[Server], str]
) -> None:
    server.copy_of().write_text("good")

    result = server.backup(PATH=break_it(server))

    assert result.returncode != 0
    assert "FAILED" in result.stderr
    assert server.files() == {server.copy_of().name}
    assert server.copy_of().read_text() == "good"


# --- a stop halfway -------------------------------------------------------------------------------


def slow_docker(server: Server, step: str, pause: str) -> str:
    """docker that marks `step` as begun, waits and then goes on with it."""
    body = (
        f'case "$*" in *"{step}"*) touch "{server.home}/begun"; {pause};; esac\nexec {DOCKER} "$@"'
    )
    return server.fake("docker", body)


def stop_at(server: Server, path: str, number: int, *command_line: str) -> int:
    """Runs a script and sends it a signal once the slow step has begun."""
    process = subprocess.Popen(
        [str(server.home / "assistant/scripts" / command_line[0]), *command_line[1:]],
        cwd=server.home,
        env=server.environment(PATH=path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 60
        while not (server.home / "begun").exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        process.send_signal(number)
        code = process.wait(60)
        # What the script left running goes on, as after a real stop.
        with contextlib.suppress(ProcessLookupError):
            while time.monotonic() < deadline:
                os.killpg(process.pid, 0)
                time.sleep(0.05)
        return code
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
@pytest.mark.parametrize("step", ["exec pg_dump", "pg_restore --list", "pg_restore -f /dev/null"])
def test_a_stopped_backup_leaves_every_copy_as_it_was(
    server: Server, step: str, number: int
) -> None:
    copies = [server.copy_of(), *map(server.copy_of, range(7, 20))]
    for copy in copies:
        copy.write_text("good")

    # The step ends soon after the signal: a shell may wait for it.
    code = stop_at(server, slow_docker(server, step, "sleep 2; exit 1"), number, "backup.sh")

    assert code != 0
    # gpg may outlive the script and leave its unfinished file; the next backup removes it.
    assert {name for name in server.files() if not name.endswith(".tmp")} == {
        copy.name for copy in copies
    }
    assert all(copy.read_text() == "good" for copy in copies)


@pytest.mark.parametrize("mode", ["--replace", "--check"])
@pytest.mark.parametrize("step", ["exec createdb", "pg_restore -U"])
def test_a_stopped_restore_leaves_no_database_behind(server: Server, mode: str, step: str) -> None:
    copy = server.made_backup()
    server.stack.sql("DELETE FROM tasks")
    before = server.stack.snapshot()
    databases = server.stack.databases()

    path = slow_docker(server, step, "sleep 1")
    code = stop_at(server, path, signal.SIGTERM, "restore.sh", mode, str(copy))

    assert code != 0
    assert server.stack.databases() == databases
    assert server.stack.snapshot() == before


# --- the bot and other clients during a restore ---------------------------------------------------


def assert_refused(server: Server, copy: Path) -> None:
    before = server.stack.snapshot()
    databases = server.stack.databases()

    result = server.restore("--replace", copy)

    assert result.returncode != 0
    assert "docker compose stop app" in result.stderr
    assert server.stack.databases() == databases
    assert server.stack.snapshot() == before


def test_replace_refuses_while_the_bot_is_paused(server: Server) -> None:
    copy = server.made_backup()
    server.stack.compose("up", "-d", "app")
    try:
        server.stack.compose("pause", "app")
        assert_refused(server, copy)
    finally:
        server.stack.compose("unpause", "app")
        server.stack.compose("rm", "-sf", "app")


def test_replace_refuses_while_the_bot_restarts(server: Server) -> None:
    """A bot that fails at its start is down most of the time, but comes back by itself."""
    copy = server.made_backup()
    failing = COMPOSE.replace('["sleep", "900"]', '["false"]\n    restart: unless-stopped')
    compose_file = server.home / "assistant/docker-compose.yml"
    compose_file.write_text(failing)
    compose = ("docker", "compose", "-f", str(compose_file))
    try:
        started = server.run(*compose, "up", "-d", "--no-deps", "app")
        assert started.returncode == 0, started.stderr
        container = server.run(*compose, "ps", "-aq", "app").stdout.strip()
        # The pauses double from 0.1 seconds: after the 8th start there is time for the test.
        for _ in range(240):
            state = server.run(
                "docker", "inspect", "-f", "{{.RestartCount}} {{.State.Status}}", container
            ).stdout.split()
            if int(state[0]) >= 8 and state[1] == "restarting":
                break
            time.sleep(0.25)
        assert state[1] == "restarting"
        assert_refused(server, copy)
    finally:
        server.stack.compose("rm", "-sf", "app")


def test_replace_works_while_a_client_is_connected(server: Server) -> None:
    before = server.stack.snapshot()
    copy = server.made_backup()
    server.stack.sql("DELETE FROM tasks")
    client = subprocess.Popen(
        ["docker", "compose", "-p", server.stack.project, "exec", "-T", "db",
         "psql", "-U", "bot", "-d", "assistant", "-c", "SELECT pg_sleep(120)"],
        cwd=server.stack.directory,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        connected = (
            "SELECT count(*) FROM pg_stat_activity"
            " WHERE datname = 'assistant' AND query LIKE '%pg_sleep(120)%'"
        )
        for _ in range(100):
            if server.stack.sql(connected, "postgres") == "1":
                break
            time.sleep(0.1)
        assert server.stack.sql(connected, "postgres") == "1"

        result = server.restore("--replace", copy)

        assert result.returncode == 0, result.stderr
        assert server.stack.snapshot() == before
    finally:
        client.kill()
        client.wait()


# --- the commands of docs/SETUP.md ----------------------------------------------------------------


def commands(anchor: str) -> str:
    """The block of commands after `<!-- anchor -->` in docs/SETUP.md."""
    text = (ROOT / "docs/SETUP.md").read_text()
    found = re.search(rf"<!-- {anchor} -->\n+```bash\n(.*?)```", text, re.DOTALL)
    assert found, f"docs/SETUP.md has no block {anchor}"
    return found[1]


class Terminal:
    """A home folder where every command of a block only writes itself to a journal."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.journal = home / "journal"
        for folder in ("bin", "backups", "assistant/scripts"):
            (home / folder).mkdir(parents=True)
        for path in ("bin/git", "bin/docker", "backup.sh", "restore.sh"):
            self.script(path, 'case "$*" in "rev-parse --short HEAD") echo ed66cfa;; esac')
        self.script("assistant/scripts/backup.sh", "echo new backup")
        self.script("assistant/scripts/restore.sh", "echo new restore")

    def today(self) -> Path:
        return self.home / f"backups/assistant-{datetime.now(UTC).date()}.dump.gpg"

    def script(self, path: str, body: str) -> None:
        name = Path(path).name
        (self.home / path).write_text(f'#!/bin/bash\necho "{name} $*" >>"{self.journal}"\n{body}\n')
        (self.home / path).chmod(0o755)

    def fail(self, path: str, arguments: str) -> None:
        self.script(path, f'case "$*" in "{arguments}"*) exit 1;; esac')

    def paste(self, block: str) -> list[str]:
        self.journal.write_text("")
        subprocess.run(
            ["bash", "-c", block],
            cwd=self.home,
            env={"HOME": str(self.home), "PATH": f"{self.home}/bin:/usr/bin:/bin", "TZ": "UTC"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
        )
        return [line.strip() for line in self.journal.read_text().splitlines()]


@pytest.fixture
def terminal(tmp_path: Path) -> Terminal:
    return Terminal(tmp_path / "home")


def test_the_update_makes_a_copy_that_names_the_version(terminal: Terminal) -> None:
    terminal.today().write_text("today")
    (terminal.home / "backups/before-update.dump.gpg").write_text("earlier")

    done = terminal.paste(commands("update"))

    changing = [line for line in done if "rev-parse" not in line]
    assert changing[0] == "backup.sh"
    assert changing[-1] == "docker compose up -d --build"
    assert any(line.startswith("git pull") for line in changing)
    [copy] = (terminal.home / "backups").glob("before-update-*.dump.gpg")
    assert re.fullmatch(r"before-update-\d{4}-\d\d-\d\d-\d{4}-ed66cfa\.dump\.gpg", copy.name)
    assert copy.read_text() == "today"
    assert (terminal.home / "backups/before-update.dump.gpg").read_text() == "earlier"
    assert "new backup" in (terminal.home / "backup.sh").read_text()
    assert "new restore" in (terminal.home / "restore.sh").read_text()


def test_the_update_stops_without_a_fresh_copy(terminal: Terminal) -> None:
    terminal.today().write_text("morning")
    terminal.fail("backup.sh", "")

    assert terminal.paste(commands("update")) == ["backup.sh"]
    assert not list((terminal.home / "backups").glob("before-update-*"))


def test_the_update_does_not_start_the_bot_without_the_new_code(terminal: Terminal) -> None:
    terminal.today().write_text("today")
    terminal.fail("bin/git", "pull")

    assert not any(line.startswith("docker") for line in terminal.paste(commands("update")))


def test_the_rollback_brings_the_data_and_then_the_code(terminal: Terminal) -> None:
    for name in ("2026-12-01-0900-aaaaaaa", "2026-12-28-1530-ed66cfa"):
        (terminal.home / f"backups/before-update-{name}.dump.gpg").write_text("x")
    copy = terminal.home / "backups/before-update-2026-12-28-1530-ed66cfa.dump.gpg"

    done = terminal.paste(commands("rollback-choice") + commands("rollback"))

    assert done == [
        f"restore.sh --check {copy}",
        "docker compose stop app",
        f"restore.sh --replace {copy}",
        "git checkout ed66cfa",
        "docker compose up -d --build",
    ]


def test_the_rollback_does_not_touch_the_bot_without_a_good_copy(terminal: Terminal) -> None:
    terminal.fail("restore.sh", "--check")

    done = terminal.paste(commands("rollback-choice") + commands("rollback"))

    assert [line.split()[:2] for line in done] == [["restore.sh", "--check"]]


def test_the_rollback_keeps_the_code_if_the_data_is_not_replaced(terminal: Terminal) -> None:
    terminal.fail("restore.sh", "--replace")

    done = terminal.paste(commands("rollback-choice") + commands("rollback"))

    assert not any(line.startswith(("git", "docker compose up")) for line in done)
