"""The copy of the database comes to Telegram once a month; on the server it is made daily.

The owner asked for it on 2026-12-31: a file every night and at every update was too much.
The month of the last sent copy is kept in ~/.backup-sent, outside the folder of the copies.
"""
# ruff: noqa: F811 - the fixtures are imported from the other files.

import subprocess
from datetime import UTC, datetime

import pytest

from tests.test_backup import Server, server, stack  # noqa: F401
from tests.test_backup_telegram import (  # noqa: F401
    Telegram,
    app_container,
    instead_of_the_app,
    telegram,
    through_the_container,
)

SENT = "cat >/dev/null; echo 'sent to Telegram: the copy'; exit 0"


def month() -> str:
    return f"{datetime.now(UTC):%Y-%m}"


def sendings(server: Server) -> int:
    calls = server.home / "calls"
    return len(calls.read_text().splitlines()) if calls.exists() else 0


def made(server: Server, result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, result.stderr
    assert f"ok {server.copy_of()}" in result.stdout
    assert server.copy_of().stat().st_size > 1000


def test_the_second_copy_of_a_month_stays_on_the_server(
    app_container: Server, telegram: Telegram
) -> None:
    server = app_container
    env = through_the_container(server, telegram)
    made(server, server.backup(**env))
    server.copy_of().unlink()

    result = server.backup(**env)

    made(server, result)
    assert len(telegram.requests) == 1
    assert f"already sent in {month()}" in result.stdout.splitlines()[-1]
    assert "WARNING" not in result.stderr


def test_the_first_copy_of_a_new_month_is_sent(server: Server) -> None:
    (server.home / ".backup-sent").write_text("2020-01\n")
    path = instead_of_the_app(server, SENT)

    for _ in range(2):
        made(server, server.backup(PATH=path))

    assert sendings(server) == 1
    assert (server.home / ".backup-sent").read_text() == f"{month()}\n"


@pytest.mark.parametrize(
    "answer",
    ["echo 'bot was blocked' >&2; exit 1", "echo 'sending to Telegram is switched off'; exit 0"],
    ids=["failed", "switched-off"],
)
def test_a_copy_that_was_not_sent_does_not_use_up_the_month(server: Server, answer: str) -> None:
    made(server, server.backup(PATH=instead_of_the_app(server, f"cat >/dev/null; {answer}")))

    result = server.backup(PATH=instead_of_the_app(server, SENT))

    made(server, result)
    assert "sent to Telegram: the copy" in result.stdout
    assert sendings(server) == 2


def test_a_mark_that_cannot_be_kept_does_not_spoil_the_copy(server: Server) -> None:
    (server.home / ".backup-sent").mkdir()

    result = server.backup(PATH=instead_of_the_app(server, SENT))

    made(server, result)
    assert "sent to Telegram: the copy" in result.stdout
    assert ".backup-sent" in result.stderr
