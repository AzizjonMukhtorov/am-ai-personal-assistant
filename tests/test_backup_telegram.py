"""F-59: the encrypted copy of the database comes to the owner in Telegram.

`app.backup_send` runs in a process of its own against a pretended Bot API on this
machine, with made-up settings in a folder without `.env`; nothing outside the machine
can be reached from it. backup.sh runs for real, as in test_backup.py: `docker compose
exec app` is replaced by a script that passes the file through a real `docker compose
exec` into the pretended `app` and hands it to the module on this machine.
"""
# ruff: noqa: F811 - the fixtures are imported from test_backup.py.

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tests.test_backup import PASSPHRASE, ROOT, Server, gpg, server, stack  # noqa: F401

DOCKER = shutil.which("docker")
TOKEN = "590059:fake-token-of-the-tests"  # pragma: allowlist secret
OWNER = 590059
NAME = "assistant-2026-12-30.dump.gpg"
# The first bytes of a file made by `gpg --symmetric`: the session key of the
# passphrase (packet 3), then the encrypted data (packet 18).
ENCRYPTED = bytes.fromhex("8c0d0409030ad4c9d2464b455bc3ffd2") + os.urandom(3000)

SETTINGS = {
    "TELEGRAM_BOT_TOKEN": TOKEN,
    "TELEGRAM_WEBHOOK_SECRET": "0123456789abcdef0123456789abcdef",  # pragma: allowlist secret
    "OWNER_TELEGRAM_ID": str(OWNER),
    "GROQ_API_KEY": "fake-groq",  # pragma: allowlist secret
    "GEMINI_API_KEY": "fake-gemini",  # pragma: allowlist secret
    "POSTGRES_USER": "bot",
    "POSTGRES_PASSWORD": "bot",  # pragma: allowlist secret
    "POSTGRES_DB": "assistant",
    "DATABASE_URL": "postgresql+asyncpg://bot:bot@db:5432/assistant",  # pragma: allowlist secret
}

# Runs the module with the address of the pretended API and short waits.
WRAPPER = """\
import socket, sys

resolve = socket.getaddrinfo


def only_this_machine(host, *args, **kwargs):
    if host not in ("127.0.0.1", b"127.0.0.1"):
        raise OSError("the tests do not go to the network")
    return resolve(host, *args, **kwargs)


socket.getaddrinfo = only_this_machine

import app.backup_send as sender

sender.API_URL = sys.argv.pop(1)
sender.PAUSES_S = (0.0, 0.0)
sender.REQUEST_TIMEOUT_S = 5.0
sender.DEADLINE_S = 3.0
sys.exit(sender.main(sys.argv[1:]))
"""


@dataclass
class Sent:
    path: str
    fields: dict[str, str]
    filename: str | None
    content: bytes


@dataclass
class Telegram:
    """A Bot API that keeps what it got; `answers` are given in turn, then success."""

    url: str = ""
    requests: list[Sent] = field(default_factory=list)
    answers: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    silent: threading.Event = field(default_factory=threading.Event)
    released: threading.Event = field(default_factory=threading.Event)


def parsed(path: str, content_type: str, body: bytes) -> Sent:
    head = f"Content-Type: {content_type}\r\n\r\n".encode()
    message = BytesParser(policy=policy.HTTP).parsebytes(head + body)
    sent = Sent(path, {}, None, b"")
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        data = part.get_payload(decode=True)
        assert isinstance(name, str) and isinstance(data, bytes)
        if name == "document":
            sent.filename, sent.content = part.get_filename(), data
        else:
            sent.fields[name] = data.decode()
    return sent


@pytest.fixture
def telegram() -> Iterator[Telegram]:
    api = Telegram()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            api.requests.append(parsed(self.path, self.headers["Content-Type"], body))
            if api.silent.is_set():
                api.released.wait(60)
                return
            status, answer = api.answers.pop(0) if api.answers else (200, {"ok": True})
            data = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    api.url = f"http://127.0.0.1:{http.server_port}"
    try:
        yield api
    finally:
        api.released.set()
        http.shutdown()
        http.server_close()


def send(
    tmp_path: Path, url: str, data: bytes, name: str = NAME, **settings: str
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "wrapper.py").write_text(WRAPPER)
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT), **SETTINGS, **settings}
    result = subprocess.run(
        [sys.executable, str(tmp_path / "wrapper.py"), url, name],
        cwd=tmp_path,
        env=env,
        input=data,
        capture_output=True,
        timeout=60,
    )
    out, err = result.stdout.decode(), result.stderr.decode()
    assert TOKEN not in out + err
    return subprocess.CompletedProcess(result.args, result.returncode, out, err)


# --- app.backup_send ------------------------------------------------------------------------------


def test_the_file_goes_to_the_owner_without_sound(tmp_path: Path, telegram: Telegram) -> None:
    result = send(tmp_path, telegram.url, ENCRYPTED)

    assert result.returncode == 0, result.stderr
    assert "sent to Telegram" in result.stdout and NAME in result.stdout
    [sent] = telegram.requests
    assert sent.path == f"/bot{TOKEN}/sendDocument"
    assert (sent.filename, sent.content) == (NAME, ENCRYPTED)
    assert set(sent.fields) == {"chat_id", "caption", "disable_notification"}
    assert sent.fields["chat_id"] == str(OWNER)
    assert sent.fields["disable_notification"] == "true"
    caption = sent.fields["caption"]
    for expected in ("Копия базы", "30.12.2026", "пароля копий", "SETUP.md"):
        assert expected in caption
    assert len(caption) < 400
    for secret in (TOKEN, SETTINGS["DATABASE_URL"], "fake-groq"):
        assert secret not in caption


def test_a_file_of_the_largest_size_is_sent(tmp_path: Path, telegram: Telegram) -> None:
    data = ENCRYPTED + bytes(50_000_000 - len(ENCRYPTED))

    result = send(tmp_path, telegram.url, data)

    assert result.returncode == 0, result.stderr
    assert [len(sent.content) for sent in telegram.requests] == [50_000_000]


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"", "empty"),
        (b"PGDMP\x01\x0e\x00" + os.urandom(500), "not an encrypted"),
        (b"-- PostgreSQL database dump\n", "not an encrypted"),
        # The header of an encrypted file, but no encrypted data after it.
        (ENCRYPTED[:15] + b"PGDMP" + os.urandom(100), "not an encrypted"),
        (ENCRYPTED[:2], "not an encrypted"),
        (ENCRYPTED + bytes(50_000_001 - len(ENCRYPTED)), "50 MB"),
    ],
    ids=["empty", "dump", "sql", "header-only", "cut", "too-large"],
)
def test_what_must_not_leave_is_not_sent(
    tmp_path: Path, telegram: Telegram, data: bytes, reason: str
) -> None:
    result = send(tmp_path, telegram.url, data)

    assert result.returncode != 0
    assert reason in result.stderr.strip().splitlines()[-1]
    assert not telegram.requests


@pytest.mark.parametrize("name", [".env", "x/assistant-2026-12-30.dump.gpg", "assistant.dump"])
def test_only_a_copy_of_the_backup_script_is_sent(
    tmp_path: Path, telegram: Telegram, name: str
) -> None:
    result = send(tmp_path, telegram.url, ENCRYPTED, name=name)

    assert result.returncode != 0
    assert "not that of a copy" in result.stderr
    assert not telegram.requests


def test_a_refusal_of_telegram_is_told_and_not_repeated(tmp_path: Path, telegram: Telegram) -> None:
    telegram.answers = [(403, {"ok": False, "description": f"bot was blocked; {TOKEN}"})]

    result = send(tmp_path, telegram.url, ENCRYPTED)

    assert result.returncode != 0
    assert "bot was blocked" in result.stderr.strip().splitlines()[-1]
    assert len(telegram.requests) == 1


@pytest.mark.parametrize(
    "answer",
    [
        (500, {"ok": False, "description": "Internal Server Error"}),
        (429, {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 0}}),
    ],
    ids=["500", "429"],
)
def test_a_passing_error_is_tried_again(
    tmp_path: Path, telegram: Telegram, answer: tuple[int, dict[str, Any]]
) -> None:
    telegram.answers = [answer]

    result = send(tmp_path, telegram.url, ENCRYPTED)

    assert result.returncode == 0, result.stderr
    assert [sent.content for sent in telegram.requests] == [ENCRYPTED, ENCRYPTED]


def test_the_tries_are_few(tmp_path: Path, telegram: Telegram) -> None:
    telegram.answers = [(502, {"ok": False, "description": "Bad Gateway"})] * 10

    result = send(tmp_path, telegram.url, ENCRYPTED)

    assert result.returncode != 0
    assert "Bad Gateway" in result.stderr
    assert len(telegram.requests) == 3


def test_a_long_wait_asked_by_telegram_is_not_made(tmp_path: Path, telegram: Telegram) -> None:
    telegram.answers = [
        (429, {"ok": False, "description": "Too Many", "parameters": {"retry_after": 3600}})
    ]

    result = send(tmp_path, telegram.url, ENCRYPTED)

    assert result.returncode != 0
    assert len(telegram.requests) == 1


def test_no_connection_is_told_without_the_token(tmp_path: Path) -> None:
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))  # bound but not listening: the connection is refused
        url = f"http://127.0.0.1:{held.getsockname()[1]}"

        result = send(tmp_path, url, ENCRYPTED)

    assert result.returncode != 0
    assert "no connection" in result.stderr.strip().splitlines()[-1]
    assert "Traceback" not in result.stderr


def test_the_wait_for_telegram_ends(tmp_path: Path, telegram: Telegram) -> None:
    telegram.silent.set()
    started = time.monotonic()

    result = send(tmp_path, telegram.url, ENCRYPTED)

    assert result.returncode != 0
    assert "did not answer" in result.stderr.strip().splitlines()[-1]
    assert time.monotonic() - started < 30


def test_sending_can_be_switched_off(tmp_path: Path, telegram: Telegram) -> None:
    result = send(tmp_path, telegram.url, ENCRYPTED, BACKUP_TO_TELEGRAM="false")

    assert result.returncode == 0, result.stderr
    assert "switched off" in result.stdout
    assert not telegram.requests


def test_the_sender_does_not_bring_the_bot_with_it(tmp_path: Path) -> None:
    """A second process next to the working bot: no polling, scheduler or database."""
    code = (
        "import sys, app.backup_send\n"
        "bad = ('app.main', 'app.db', 'app.bot', 'app.scheduler', 'aiogram', 'apscheduler',"
        " 'sqlalchemy', 'alembic')\n"
        "print([name for name in bad if name in sys.modules])"
    )

    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.stdout.strip() == "[]", result.stderr


# --- backup.sh ------------------------------------------------------------------------------------


@pytest.fixture
def app_container(server: Server) -> Iterator[Server]:
    server.stack.compose("up", "-d", "app")
    try:
        yield server
    finally:
        server.stack.compose("rm", "-sf", "app")


def instead_of_the_app(server: Server, body: str) -> str:
    """A PATH where `docker compose exec -T app …` runs `body` with the module's arguments."""
    script = (
        'if [ "$1 $2 $3 $4" = "compose exec -T app" ]; then\n'
        f'echo "$*" >>"{server.home}/calls"\nshift 4\n{body}\nfi\nexec {DOCKER} "$@"'
    )
    return server.fake("docker", script)


def through_the_container(server: Server, telegram: Telegram) -> dict[str, str]:
    """The file goes through a real `docker compose exec`, the module runs on this machine."""
    (server.home / "wrapper.py").write_text(WRAPPER)
    body = (
        '[ "$1 $2 $3" = "python -m app.backup_send" ] || exit 9\n'
        f'{DOCKER} compose exec -T app cat | PYTHONPATH="{ROOT}" "{sys.executable}" '
        f'"{server.home}/wrapper.py" {telegram.url} "$4"\nexit'
    )
    return {"PATH": instead_of_the_app(server, body), **SETTINGS}


def old_copies(server: Server) -> list[Path]:
    """A week of copies and one past its time, which the next backup removes."""
    for age in range(1, 8):
        server.copy_of(age).write_text("x")
    server.copy_of(30).write_text("x")
    return [server.copy_of(30)]


def test_the_owner_gets_the_very_file_of_the_folder(
    app_container: Server, telegram: Telegram
) -> None:
    server = app_container

    result = server.backup(**through_the_container(server, telegram))

    assert result.returncode == 0, result.stderr
    copy = server.copy_of()
    assert f"ok {copy}" in result.stdout and "sent to Telegram" in result.stdout
    [sent] = telegram.requests
    assert (sent.filename, sent.content) == (copy.name, copy.read_bytes())
    assert sent.fields["chat_id"] == str(OWNER)
    assert (
        datetime.strptime(copy.name[10:20], "%Y-%m-%d").strftime("%d.%m.%Y")
        in (sent.fields["caption"])
    )
    assert not sent.content.startswith(b"PGDMP")
    everything = sent.content + json.dumps(sent.fields).encode() + sent.path.encode()
    assert PASSPHRASE.encode() not in everything
    assert PASSPHRASE not in (server.home / "calls").read_text()
    assert PASSPHRASE not in result.stdout + result.stderr
    assert server.files() == {copy.name}


def test_the_file_from_telegram_is_restored(app_container: Server, telegram: Telegram) -> None:
    server = app_container
    before = server.stack.snapshot()
    result = server.backup(**through_the_container(server, telegram))
    assert result.returncode == 0, result.stderr
    [sent] = telegram.requests
    # As after a lost server: nothing is left but the file in the chat and the passphrase.
    server.copy_of().unlink()
    downloaded = server.home / "Telegram Desktop" / f"{sent.filename}"
    downloaded.parent.mkdir()
    downloaded.write_bytes(sent.content)
    server.stack.recreate("assistant")
    server.stack.compose("stop", "--timeout", "1", "app")

    restored = server.restore(downloaded)

    assert restored.returncode == 0, restored.stderr
    assert server.stack.snapshot() == before
    assert gpg(server, "--decrypt", str(downloaded)).stdout.startswith(b"PGDMP")


def assert_kept_but_not_sent(
    server: Server, result: subprocess.CompletedProcess[str], removed: list[Path], reason: str
) -> None:
    assert result.returncode == 0, result.stderr
    assert f"ok {server.copy_of()}" in result.stdout
    assert server.copy_of().stat().st_size > 1000
    assert not any(path.exists() for path in removed)
    [line] = [line for line in result.stderr.splitlines() if "not sent to Telegram" in line]
    assert reason in line
    assert TOKEN not in result.stdout + result.stderr


def test_a_bot_that_is_off_does_not_spoil_the_copy(server: Server) -> None:
    removed = old_copies(server)

    result = server.backup()

    assert_kept_but_not_sent(server, result, removed, "not running")


def test_an_older_bot_does_not_spoil_the_copy(server: Server) -> None:
    removed = old_copies(server)
    missing = "/usr/local/bin/python: No module named app.backup_send"
    path = instead_of_the_app(server, f'cat >/dev/null; echo "{missing}" >&2; exit 1')

    result = server.backup(PATH=path)

    assert_kept_but_not_sent(server, result, removed, "No module named app.backup_send")


def test_a_refusal_of_telegram_does_not_spoil_the_copy(
    app_container: Server, telegram: Telegram
) -> None:
    server = app_container
    removed = old_copies(server)
    telegram.answers = [(403, {"ok": False, "description": "bot was blocked by the user"})]

    result = server.backup(**through_the_container(server, telegram))

    assert_kept_but_not_sent(server, result, removed, "bot was blocked by the user")


def test_a_sending_that_hangs_is_cut_off(server: Server) -> None:
    removed = old_copies(server)
    path = instead_of_the_app(server, "sleep 300; exit 0")
    started = time.monotonic()

    result = server.backup(PATH=path, BACKUP_SEND_SECONDS="2")

    assert_kept_but_not_sent(server, result, removed, "no answer in 2 seconds")
    assert time.monotonic() - started < 100


def test_a_slow_sending_does_not_hold_up_the_next_backup(server: Server) -> None:
    body = f'cat >/dev/null; flock -n "{server.backups}" true && echo free; exit 0'

    result = server.backup(PATH=instead_of_the_app(server, body))

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("free")


def test_nothing_is_sent_after_a_failed_backup(server: Server) -> None:
    server.stack.recreate("assistant")  # no tables of the bot
    path = instead_of_the_app(server, "exit 0")

    result = server.backup(PATH=path)

    assert result.returncode != 0
    assert not (server.home / "calls").exists()
