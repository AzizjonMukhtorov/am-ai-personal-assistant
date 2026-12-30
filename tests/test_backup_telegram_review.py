"""Review of F-59: the time in the caption, a transfer that broke off, the reasons in the log,
Ctrl-C during the sending.

The pretended Bot API and the server are those of test_backup_telegram.py.
"""
# ruff: noqa: F811 - the fixtures are imported from the other files.

import fcntl
import os
import pty
import signal
import subprocess
import sys
import termios
import time
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.backup_send import caption
from tests.test_backup import ROOT, Server, server, stack  # noqa: F401
from tests.test_backup_telegram import (  # noqa: F401
    ENCRYPTED,
    NAME,
    SETTINGS,
    WRAPPER,
    Telegram,
    app_container,
    instead_of_the_app,
    send,
    telegram,
    through_the_container,
)


def send_with_size(tmp_path: Path, url: str, data: bytes, size: str) -> tuple[int, str]:
    (tmp_path / "wrapper.py").write_text(WRAPPER)
    result = subprocess.run(
        [sys.executable, str(tmp_path / "wrapper.py"), url, NAME, size],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT), **SETTINGS},
        input=data,
        capture_output=True,
        timeout=60,
    )
    return result.returncode, result.stderr.decode()


# --- the time in the caption ----------------------------------------------------------------------


def test_the_nightly_copy_has_the_time_of_the_owner() -> None:
    made = datetime(2026, 12, 30, 22, 0, tzinfo=UTC).astimezone(ZoneInfo("Asia/Dushanbe"))

    text = caption(date(2026, 12, 30), made)

    assert "сделана 31.12.2026 в 03:00 (Asia/Dushanbe)" in text
    assert "30.12.2026" in text  # the date in the name is another one, so it is explained


def test_the_same_date_is_not_told_twice() -> None:
    made = datetime(2026, 12, 30, 15, 0, tzinfo=ZoneInfo("Asia/Dushanbe"))

    assert caption(date(2026, 12, 30), made).count("30.12.2026") == 1


@pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "Etc/GMT+12"])
def test_the_time_zone_is_that_of_the_settings(
    tmp_path: Path, telegram: Telegram, zone: str
) -> None:
    before = datetime.now(ZoneInfo(zone))

    result = send(tmp_path, telegram.url, ENCRYPTED, DEFAULT_TIMEZONE=zone)

    assert result.returncode == 0, result.stderr
    [sent] = telegram.requests
    possible = {before, datetime.now(ZoneInfo(zone))}
    assert any(
        f"{moment:%d.%m.%Y} в {moment:%H:%M} ({zone})" in sent.fields["caption"]
        for moment in possible
    )


# --- a file that came only in part ----------------------------------------------------------------


def test_a_part_of_the_file_is_not_sent(tmp_path: Path, telegram: Telegram) -> None:
    code, errors = send_with_size(tmp_path, telegram.url, ENCRYPTED[:2000], str(len(ENCRYPTED)))

    assert code != 0
    assert "only a part of the file came" in errors.strip().splitlines()[-1]
    assert not telegram.requests


def test_the_whole_file_with_its_size_is_sent(tmp_path: Path, telegram: Telegram) -> None:
    code, errors = send_with_size(tmp_path, telegram.url, ENCRYPTED, str(len(ENCRYPTED)))

    assert code == 0, errors
    assert [sent.content for sent in telegram.requests] == [ENCRYPTED]


@pytest.mark.parametrize("cut", [False, True])
def test_backup_gives_the_size_of_the_file(
    app_container: Server, telegram: Telegram, cut: bool
) -> None:
    server = app_container
    env = through_the_container(server, telegram)
    fake = server.home / "fake/docker"
    script = fake.read_text().replace('"$4"\nexit', '"${@:4}"\nexit')
    if cut:
        script = script.replace("app cat |", "app head -c 2000 |")
    fake.write_text(script)

    result = server.backup(**env)

    assert result.returncode == 0, result.stderr
    copy = server.copy_of().read_bytes()
    assert len(copy) > 2000
    assert [sent.content for sent in telegram.requests] == ([] if cut else [copy])
    assert ("only a part of the file came: 2000 bytes" in result.stderr) == cut


# --- the reason in the log ------------------------------------------------------------------------


def warning(result: subprocess.CompletedProcess[str]) -> str:
    assert result.returncode == 0, result.stderr
    [line] = [line for line in result.stderr.splitlines() if "not sent to Telegram" in line]
    return line


def test_a_killed_sending_is_not_called_a_long_wait(server: Server) -> None:
    result = server.backup(PATH=instead_of_the_app(server, "cat >/dev/null; exit 137"))

    assert "was killed" in warning(result)
    assert "no answer" not in result.stderr


def test_a_silent_failure_has_a_reason(server: Server) -> None:
    result = server.backup(PATH=instead_of_the_app(server, "cat >/dev/null; exit 3"))

    assert warning(result).endswith("exit status 3")


def test_a_sending_that_ignores_the_stop_is_a_long_wait(server: Server) -> None:
    body = "trap '' TERM; sleep 60 & wait; sleep 60"

    result = server.backup(PATH=instead_of_the_app(server, body), BACKUP_SEND_SECONDS="1")

    assert "no answer in 1 seconds" in warning(result)


@pytest.mark.parametrize("wrong", ["3min", "0", "-1", "1.5"])
def test_a_wrong_wait_is_told_and_does_not_stop_the_copy(server: Server, wrong: str) -> None:
    path = instead_of_the_app(server, "cat >/dev/null; echo sent; exit 0")

    result = server.backup(PATH=path, BACKUP_SEND_SECONDS=wrong)

    assert result.returncode == 0, result.stderr
    assert "BACKUP_SEND_SECONDS must be a number" in result.stderr
    assert result.stdout.strip().endswith("sent")
    assert server.copy_of().stat().st_size > 1000


@pytest.mark.parametrize(
    ("setting", "value"),
    [("OWNER_TELEGRAM_ID", "secret-value"), ("DEFAULT_TIMEZONE", "secret/value")],
)
def test_wrong_settings_are_named_without_their_values(
    tmp_path: Path, telegram: Telegram, setting: str, value: str
) -> None:
    result = send(tmp_path, telegram.url, ENCRYPTED, **{setting: value})

    assert result.returncode != 0
    assert "settings of the bot are not valid" in result.stderr
    assert setting.lower() in result.stderr.lower()
    assert value not in result.stdout + result.stderr
    assert not telegram.requests


def test_the_limit_of_a_wait_is_the_reason_not_the_deadline(
    tmp_path: Path, telegram: Telegram
) -> None:
    """Without the limit the module would wait until its deadline and call that the reason."""
    refusal = {"ok": False, "description": "Too Many", "parameters": {"retry_after": 31}}
    telegram.answers = [(429, refusal)]

    result = send(tmp_path, telegram.url, ENCRYPTED)

    assert result.returncode != 0
    assert "Too Many" in result.stderr
    assert "did not answer" not in result.stderr


# --- Ctrl-C ---------------------------------------------------------------------------------------


def own_terminal() -> None:
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def test_ctrl_c_stops_the_sending_at_once_and_keeps_the_copy(server: Server) -> None:
    path = instead_of_the_app(server, f'touch "{server.home}/begun"; sleep 60; exit 0')
    ours, theirs = pty.openpty()
    process = subprocess.Popen(
        # As the block of the update: what comes after an interrupted backup is not run.
        ["bash", "-c", f'"{server.home}/assistant/scripts/backup.sh" && touch went-on'],
        cwd=server.home,
        env=server.environment(PATH=path),
        stdin=theirs,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        # A terminal of its own, whose Ctrl-C goes to the commands in the foreground.
        preexec_fn=own_terminal,
    )
    os.close(theirs)
    try:
        deadline = time.monotonic() + 60
        while not (server.home / "begun").exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        pressed = time.monotonic()
        os.write(ours, b"\x03")
        out, err = process.communicate(timeout=50)
    finally:
        process.kill()
        os.close(ours)

    assert time.monotonic() - pressed < 15
    assert process.returncode != 0
    assert not (server.home / "went-on").exists()
    assert "stopped while sending" in err and f"ok {server.copy_of()}" in out
    assert server.files() == {server.copy_of().name}
