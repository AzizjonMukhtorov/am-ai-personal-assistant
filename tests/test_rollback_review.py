"""Review of F-38d, the rest of F-58: a rollback that stops halfway, copies made too rarely,
a lost connection during a restore.

The server and its database are those of test_backup.py, the terminal is that of
test_backup_review.py.
"""
# ruff: noqa: F811 - the fixtures are imported from the other files.

import contextlib
import os
import signal
import subprocess
import time
from collections.abc import Callable

import pytest

from tests.test_backup import Server, server, stack  # noqa: F401
from tests.test_backup_review import Terminal, commands, slow_docker, terminal  # noqa: F401

# --- a rollback that stops halfway ----------------------------------------------------------------


def roll_back(terminal: Terminal, copy: str) -> tuple[list[str], str]:
    """The commands that ran and what the owner sees."""
    (terminal.home / f"backups/{copy}.dump.gpg").write_text("x")
    terminal.journal.write_text("")
    result = subprocess.run(
        ["bash", "-c", commands("rollback-choice") + commands("rollback")],
        cwd=terminal.home,
        env={"HOME": str(terminal.home), "PATH": f"{terminal.home}/bin:/usr/bin:/bin"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    return terminal.journal.read_text().splitlines(), result.stdout + result.stderr


@pytest.mark.parametrize(
    "copy", ["before-update-2026-12-28-1530", "before-update-2026-12-28-1530-main"]
)
def test_a_copy_without_a_commit_stops_the_rollback_while_the_bot_works(
    terminal: Terminal, copy: str
) -> None:
    done, shown = roll_back(terminal, copy)

    assert not any(line.startswith("docker") or "--replace" in line for line in done)
    assert "нет коммита" in shown


@pytest.mark.parametrize(
    ("path", "arguments"), [("bin/git", "checkout"), ("bin/docker", "compose up")]
)
def test_the_rollback_names_what_is_left_after_the_data_is_replaced(
    terminal: Terminal, path: str, arguments: str
) -> None:
    """`docker compose up -d` alone would start the newer code on the older data."""
    terminal.fail(path, arguments)

    done, shown = roll_back(terminal, "before-update-2026-12-28-1530-ed66cfa")

    assert any("--replace" in line for line in done)
    rest = "cd ~/assistant && git checkout ed66cfa && docker compose up -d --build"
    assert rest in shown.splitlines()
    assert shown.count("docker compose up") == 1


def test_replace_does_not_advise_to_start_the_bot_with_any_code(server: Server) -> None:
    result = server.restore("--replace", server.made_backup())

    assert result.returncode == 0, result.stderr
    assert "ok replaced" in result.stdout
    assert "docker compose up" not in result.stdout + result.stderr


# --- copies made too rarely -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("keep_days", "ages", "stay"),
    [
        (14, range(15, 361, 15), 21),  # every 15 days
        (14, range(30, 1200, 30), 21),
        (7, range(2, 61, 2), 14),  # every other day
        (14, [*range(1, 7), *range(15, 40)], 21),  # daily after a break
    ],
)
def test_rare_copies_do_not_pile_up(
    server: Server, keep_days: int, ages: list[int], stay: int
) -> None:
    copies = [server.copy_of(age) for age in ages]
    for copy in copies:
        copy.write_text("x")

    result = server.backup(BACKUP_KEEP_DAYS=str(keep_days))

    assert result.returncode == 0, result.stderr
    # `copies` goes from the newest: the oldest are removed.
    assert server.files() == {copy.name for copy in [server.copy_of(), *copies[:stay]]}
    old = sum(age > keep_days for age in list(ages)[:stay])
    assert f"kept {old} copies older than {keep_days} days" in result.stdout


@pytest.mark.parametrize("ages", [range(15, 36), [*range(1, 7), *range(15, 30)]])
def test_all_copies_of_a_daily_backup_survive_a_break(server: Server, ages: list[int]) -> None:
    copies = [server.copy_of(age) for age in ages]
    for copy in copies:
        copy.write_text("x")

    result = server.backup()

    assert result.returncode == 0, result.stderr
    assert server.files() == {copy.name for copy in [server.copy_of(), *copies]}


# --- a lost connection during a restore -----------------------------------------------------------


@pytest.mark.parametrize("mode", ["--check", "--replace"])
@pytest.mark.parametrize("number", [signal.SIGHUP, signal.SIGINT])
@pytest.mark.parametrize("step", ["exec createdb", "pg_restore -U", "exec dropdb"])
def test_a_lost_terminal_leaves_no_database_behind(
    server: Server, step: str, number: int, mode: str
) -> None:
    """The signal goes to every command of the terminal, not to the script alone."""
    copy = server.made_backup()
    before = server.stack.snapshot()
    databases = server.stack.databases()
    if (mode, step) == ("--replace", "exec dropdb"):
        # A finished --replace drops nothing; one that fails does.
        path = failing_load(server)
    else:
        path = slow_docker(server, step, "sleep 1")
    process = subprocess.Popen(
        [str(server.home / "assistant/scripts/restore.sh"), mode, str(copy)],
        cwd=server.home,
        env=server.environment(PATH=path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        # A shell started with SIGINT ignored could not react to it.
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    try:
        wait_for(lambda: (server.home / "begun").exists() or process.poll() is not None)
        assert process.poll() is None
        # A lost connection sends the signal more than once, a person presses Ctrl-C again.
        with contextlib.suppress(ProcessLookupError):
            for _ in range(60):
                os.killpg(process.pid, number)
                time.sleep(0.005)
        process.wait(60)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)

    time.sleep(1.5)  # what outlived the script, if anything did
    assert server.stack.databases() == databases
    assert server.stack.snapshot() == before


def failing_load(server: Server) -> str:
    path = slow_docker(server, "exec dropdb", "sleep 1")
    fake = server.home / "fake/docker"
    lines = fake.read_text().splitlines()
    lines.insert(1, 'case "$*" in *"pg_restore -U"*) cat >/dev/null; exit 1;; esac')
    fake.write_text("\n".join(lines) + "\n")
    return path


def wait_for(ready: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 60
    while not ready():
        assert time.monotonic() < deadline
        time.sleep(0.02)
