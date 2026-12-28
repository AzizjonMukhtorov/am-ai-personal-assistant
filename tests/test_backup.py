"""F-58: encrypted backup and restore of the database.

The scripts run for real: `pg_dump` and `pg_restore` in a throwaway PostgreSQL of a
Docker Compose project of its own, `gpg` on this machine. The layout is the one of
the server: `~/assistant` with the scripts, `~/backups`, `~/.backup-pass`, the short
PATH of cron and no terminal. Without Docker or gpg these tests fail, not skip.
"""

import fcntl
import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ("backup.sh", "restore.sh")
PASSPHRASE = "correct-horse-battery-staple-58"  # pragma: allowlist secret

COMPOSE = """\
services:
  db:
    image: postgres:16-alpine
    environment:
      POSTGRES_USER: bot
      POSTGRES_PASSWORD: bot  # pragma: allowlist secret
      POSTGRES_DB: assistant
    ports: ["127.0.0.1::5432"]
    tmpfs: [/var/lib/postgresql/data]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U bot -d assistant"]
      interval: 1s
      retries: 60
  app:
    image: postgres:16-alpine
    command: ["sleep", "900"]
    init: true
"""

SEED = """
INSERT INTO users (telegram_id) VALUES (580058);
INSERT INTO user_settings (user_id, timezone) SELECT id, 'Europe/Moscow' FROM users;
INSERT INTO projects (user_id, name, aliases) SELECT id, 'SoftClub', '{sc,club}' FROM users;
INSERT INTO tasks (user_id, title, description, category_id, priority, due_at)
SELECT u.id, 'Позвонить поставщику ' || n, 'обсудить договор', c.id, 'high',
       timestamptz '2026-12-30 10:00+00'
FROM users u, generate_series(1, 30) n, (SELECT id FROM categories ORDER BY id LIMIT 1) c;
CREATE TABLE apscheduler_jobs (
    id varchar(191) PRIMARY KEY, next_run_time double precision, job_state bytea NOT NULL);
CREATE INDEX ix_apscheduler_jobs_next_run_time ON apscheduler_jobs (next_run_time);
INSERT INTO apscheduler_jobs VALUES ('event:1', 1798630000.5, decode('800495007f00ff', 'hex'));
"""


def docker_environment() -> dict[str, str]:
    """What the docker client needs when HOME is a temporary folder."""
    env = {k: v for k, v in os.environ.items() if k.startswith("DOCKER_")}
    env.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))
    return env


@dataclass
class Stack:
    directory: Path
    project: str

    def compose(self, *args: str, data: str | None = None) -> str:
        result = subprocess.run(
            ["docker", "compose", "-p", self.project, *args],
            cwd=self.directory,
            input=data,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == 0, f"docker compose {args}: {result.stderr}"
        return result.stdout

    def sql(self, statements: str, database: str = "assistant") -> str:
        return self.compose(
            "exec", "-T", "db", "psql", "-X", "-U", "bot", "-d", database,
            "-v", "ON_ERROR_STOP=1", "-qAt", data=statements,
        ).strip()  # fmt: skip

    def databases(self) -> list[str]:
        query = "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY 1"
        return self.sql(query, "postgres").split()

    def recreate(self, name: str, template: str = "template1") -> None:
        self.sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)', "postgres")
        self.sql(f'CREATE DATABASE "{name}" TEMPLATE "{template}"', "postgres")

    def snapshot(self, database: str = "assistant") -> str:
        """Schema, rows and sequence values, without the random lines of pg_dump."""
        dump = self.compose("exec", "-T", "db", "pg_dump", "-U", "bot", "--inserts", database)
        return "\n".join(
            line
            for line in dump.splitlines()
            if not line.startswith(("\\restrict", "\\unrestrict"))
        )


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    if not shutil.which("gpg") or not shutil.which("docker"):
        pytest.fail("the tests of backup.sh and restore.sh need gpg and docker")
    directory = tmp_path_factory.mktemp("stack")
    (directory / "docker-compose.yml").write_text(COMPOSE)
    stack = Stack(directory, f"am-backup-test-{uuid.uuid4().hex[:10]}")
    try:
        stack.compose("up", "-d", "--wait", "db")
        stack.recreate("seed")
        port = stack.compose("port", "db", "5432").strip().rsplit(":", 1)[1]
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option(
            "sqlalchemy.url",
            f"postgresql+asyncpg://bot:bot@127.0.0.1:{port}/seed",  # pragma: allowlist secret
        )
        command.upgrade(config, "head")
        stack.sql(SEED, "seed")
        yield stack
    finally:
        stack.compose("down", "-v", "--timeout", "1")


@dataclass
class Server:
    stack: Stack
    home: Path

    @property
    def backups(self) -> Path:
        return self.home / "backups"

    @property
    def pass_file(self) -> Path:
        return self.home / ".backup-pass"

    def environment(self, **extra: str) -> dict[str, str]:
        return {
            **docker_environment(),
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "TZ": "UTC",
            "COMPOSE_PROJECT_NAME": self.stack.project,
            **extra,
        }

    def run(
        self, *command_line: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            list(command_line),
            cwd=self.home,
            env=env or self.environment(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=180,
        )

    def backup(self, **extra: str) -> subprocess.CompletedProcess[str]:
        script = str(self.home / "assistant/scripts/backup.sh")
        return self.run(script, env=self.environment(**extra))

    def restore(self, *args: str | Path) -> subprocess.CompletedProcess[str]:
        script = str(self.home / "assistant/scripts/restore.sh")
        return self.run(script, *map(str, args))

    def copy_of(self, days_ago: int = 0) -> Path:
        day = datetime.now(UTC).date() - timedelta(days=days_ago)
        return self.backups / f"assistant-{day.isoformat()}.dump.gpg"

    def made_backup(self) -> Path:
        result = self.backup()
        assert result.returncode == 0, result.stderr
        return self.copy_of()

    def fake(self, name: str, body: str) -> str:
        """A PATH where `name` is replaced by a shell script."""
        folder = self.home / "fake"
        folder.mkdir(exist_ok=True)
        (folder / name).write_text(f"#!/bin/bash\n{body}\n")
        (folder / name).chmod(0o755)
        return f"{folder}:/usr/bin:/bin"

    def files(self) -> set[str]:
        return {str(p.relative_to(self.backups)) for p in self.backups.rglob("*")}


@pytest.fixture
def server(stack: Stack, tmp_path: Path) -> Iterator[Server]:
    home = tmp_path / "home"
    repository = home / "assistant"
    (repository / "scripts").mkdir(parents=True)
    for name in SCRIPTS:
        assert (ROOT / "scripts" / name).is_file(), f"scripts/{name} does not exist"
        shutil.copy2(ROOT / "scripts" / name, repository / "scripts" / name)
    (repository / "docker-compose.yml").write_text(COMPOSE)
    server = Server(stack, home)
    server.backups.mkdir(mode=0o700)
    server.pass_file.write_text(PASSPHRASE + "\n")
    server.pass_file.chmod(0o600)
    for name in stack.databases():
        if name not in ("postgres", "seed"):
            stack.sql(f'DROP DATABASE "{name}" WITH (FORCE)', "postgres")
    stack.recreate("assistant", "seed")
    try:
        yield server
    finally:
        subprocess.run(
            ["gpgconf", "--homedir", str(home / ".gnupg"), "--kill", "all"], capture_output=True
        )


def gpg(server: Server, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["gpg", "--batch", "--pinentry-mode", "loopback", "--no-symkey-cache",
         "--passphrase-file", str(server.pass_file), *args],
        env=server.environment(),
        capture_output=True,
        check=True,
    )  # fmt: skip


# --- backup.sh ---


def test_backup_makes_an_encrypted_dump(server: Server) -> None:
    result = server.backup()

    assert result.returncode == 0, result.stderr
    copy = server.copy_of()
    assert server.files() == {copy.name}
    assert f"ok {copy}" in result.stdout
    assert copy.stat().st_mode & 0o777 == 0o600
    assert not copy.read_bytes().startswith(b"PGDMP")
    assert gpg(server, "--decrypt", str(copy)).stdout.startswith(b"PGDMP")
    # 9 is AES256 in the OpenPGP packets.
    assert b"cipher 9" in gpg(server, "--list-packets", str(copy)).stdout
    assert PASSPHRASE not in result.stdout + result.stderr


def test_backup_passes_the_passphrase_only_as_a_file(server: Server) -> None:
    log = server.home / "calls"
    path = server.fake("gpg", f'printf "%s\\n" "$*" >>"{log}"; exec /usr/bin/gpg "$@"')

    result = server.backup(PATH=path)

    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert "--passphrase-file" in calls
    assert PASSPHRASE not in calls


def test_second_backup_of_a_day_replaces_the_first(server: Server) -> None:
    server.made_backup()
    server.stack.sql("DELETE FROM tasks")

    copy = server.made_backup()

    assert server.files() == {copy.name}
    result = server.restore("--check", copy)
    assert "tasks 0" in result.stdout, result.stderr


def test_backup_removes_only_its_own_copies_older_than_14_days(server: Server) -> None:
    kept = [server.copy_of(1), server.copy_of(14)]
    removed = [server.copy_of(15), server.copy_of(400)]
    old_day = server.copy_of(30).name
    elsewhere = server.home / "elsewhere"
    elsewhere.write_text("x")
    foreign = [
        server.backups / "my notes.txt",
        server.backups / "manual.dump.gpg",
        server.backups / f"copy of {old_day}",
        server.backups / f"{old_day}.bak",
        server.backups / "kept" / old_day,
    ]
    (server.backups / "kept").mkdir()
    for path in [*kept, *removed, *foreign]:
        path.write_text("x")
        os.utime(path, (0, 0))
    link = server.copy_of(31)
    link.symlink_to(elsewhere)
    folder = server.copy_of(32)
    folder.mkdir()

    result = server.backup()

    assert result.returncode == 0, result.stderr
    assert not any(path.exists() for path in removed)
    assert all(path.exists() for path in [*kept, *foreign, elsewhere, folder])
    assert link.is_symlink()


def test_backup_removes_unfinished_files_of_killed_runs(server: Server) -> None:
    left = [
        server.backups / f"{server.copy_of(2).name}.tmp",
        server.backups / f"{server.copy_of(3).name}.aB3dE9.tmp",
    ]
    for path in left:
        path.write_text("x")

    copy = server.made_backup()

    assert server.files() == {copy.name}


def test_backup_settings_and_paths_with_spaces(server: Server) -> None:
    folder = server.home / "my backups"
    folder.mkdir()
    secret = server.home / "my secret"
    secret.write_text(PASSPHRASE + "\n")
    server.pass_file.unlink()
    old = folder / server.copy_of(3).name
    old.write_text("x")

    result = server.backup(
        BACKUP_DIR="my backups", BACKUP_PASS_FILE="my secret", BACKUP_KEEP_DAYS="2"
    )

    assert result.returncode == 0, result.stderr
    assert [p.name for p in folder.iterdir()] == [server.copy_of().name]


def test_backup_works_through_a_link_in_the_home_folder(server: Server) -> None:
    link = server.home / "backup.sh"
    link.symlink_to(server.home / "assistant/scripts/backup.sh")

    result = server.run(str(link))

    assert result.returncode == 0, result.stderr
    assert server.copy_of().exists()


def no_pass_file(server: Server) -> dict[str, str]:
    server.pass_file.unlink()
    return {}


def empty_pass_file(server: Server) -> dict[str, str]:
    server.pass_file.write_text("")
    return {}


def blank_first_line(server: Server) -> dict[str, str]:
    server.pass_file.write_text(f"\n{PASSPHRASE}\n")
    return {}


def database_gone(server: Server) -> dict[str, str]:
    server.stack.sql("DROP DATABASE assistant WITH (FORCE)", "postgres")
    return {}


def database_empty(server: Server) -> dict[str, str]:
    server.stack.recreate("assistant")
    return {}


def dump_breaks_midway(server: Server) -> dict[str, str]:
    body = 'case "$*" in *"exec pg_dump"*) printf PGDMPxxxx; exit 1;; esac\n'
    return {"PATH": server.fake("docker", body + f'exec {shutil.which("docker")} "$@"')}


def dump_cut_short(server: Server) -> dict[str, str]:
    """pg_dump reports success, but the end of the dump is lost."""
    docker = shutil.which("docker")
    body = f'case "$*" in *"exec pg_dump"*) {docker} "$@" | head -c -200; exit 0;; esac\n'
    return {"PATH": server.fake("docker", body + f'exec {docker} "$@"')}


def gpg_fails(server: Server) -> dict[str, str]:
    body = 'while [ $# -gt 0 ]; do [ "$1" = -o ] && echo half >"$2"; shift; done; exit 2'
    return {"PATH": server.fake("gpg", body)}


def copy_unreadable(server: Server) -> dict[str, str]:
    """gpg reports success, but what it wrote is cut short."""
    body = (
        'case "$*" in *--symmetric*) /usr/bin/gpg "$@" || exit; '
        'for last; do [ "$previous" = -o ] && truncate -s 300 "$last"; previous=$last; done; '
        'exit 0;; esac\nexec /usr/bin/gpg "$@"'
    )
    return {"PATH": server.fake("gpg", body)}


def bad_keep_days(server: Server) -> dict[str, str]:
    return {"BACKUP_KEEP_DAYS": "0"}


@pytest.mark.parametrize(
    "break_it",
    [
        no_pass_file,
        empty_pass_file,
        blank_first_line,
        database_gone,
        database_empty,
        dump_breaks_midway,
        dump_cut_short,
        gpg_fails,
        copy_unreadable,
        bad_keep_days,
    ],
)
def test_failed_backup_leaves_every_copy_as_it_was(server: Server, break_it) -> None:  # type: ignore[no-untyped-def]
    copies = [server.copy_of(), server.copy_of(60)]
    for copy in copies:
        copy.write_text(f"good copy {copy.name}")
    extra = break_it(server)

    result = server.backup(**extra)

    assert result.returncode != 0
    assert "FAILED" in result.stderr
    assert " ok " not in result.stdout
    assert server.files() == {copy.name for copy in copies}
    assert all(copy.read_text() == f"good copy {copy.name}" for copy in copies)
    assert PASSPHRASE not in result.stdout + result.stderr


def test_backup_without_disk_space_fails(server: Server) -> None:
    old = server.copy_of(60)
    old.write_text("good")
    script = server.home / "assistant/scripts/backup.sh"

    # A file may not grow beyond one kilobyte, as on a full disk.
    result = server.run("bash", "-c", "trap '' XFSZ; ulimit -f 1; exec \"$0\"", str(script))

    assert result.returncode != 0
    assert "FAILED" in result.stderr
    assert server.files() == {old.name}


def test_backup_without_the_folder_fails(server: Server) -> None:
    server.backups.rmdir()

    result = server.backup()

    assert result.returncode != 0
    assert "no folder" in result.stderr
    assert not server.backups.exists()


def test_backup_does_not_run_twice_at_once(server: Server) -> None:
    old = server.copy_of(60)
    old.write_text("good")
    held = os.open(server.backups, os.O_RDONLY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = server.backup()
    finally:
        os.close(held)

    assert result.returncode != 0
    assert "is running" in result.stderr
    assert server.files() == {old.name}
    assert server.backup().returncode == 0


# --- restore.sh ---


def test_restore_into_an_empty_database_gives_the_same_data(server: Server) -> None:
    before = server.stack.snapshot()
    copy = server.made_backup()
    server.stack.recreate("assistant")

    result = server.restore(copy)

    assert result.returncode == 0, result.stderr
    assert server.stack.snapshot() == before
    for expected in ("CREATE TYPE public.task_status", "USING gin (search_vector)", "setval"):
        assert expected in before
    assert server.stack.sql("SELECT count(*) FROM apscheduler_jobs") == "1"
    found = (
        "SELECT count(*) FROM tasks WHERE search_vector @@ plainto_tsquery('russian','договоры')"
    )
    assert server.stack.sql(found) == "30"


def test_restore_opens_a_copy_of_the_old_script(server: Server) -> None:
    """The commands of ~/backup.sh from docs/SETUP.md, as the server has run them."""
    before = server.stack.snapshot()
    old_script = """
        set -euo pipefail
        umask 077
        cd ~/assistant
        out=~/backups/assistant-$(date +%F).dump.gpg
        docker compose exec -T db \\
          sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' </dev/null \\
          | gpg --batch --yes --pinentry-mode loopback --passphrase-file ~/.backup-pass \\
                --symmetric --cipher-algo AES256 -o "$out.tmp"
        mv "$out.tmp" "$out"
    """
    assert server.run("bash", "-c", old_script).returncode == 0
    server.stack.recreate("assistant")

    result = server.restore(server.copy_of())

    assert result.returncode == 0, result.stderr
    assert server.stack.snapshot() == before


def test_restore_refuses_a_database_with_data(server: Server) -> None:
    copy = server.made_backup()
    server.stack.sql("DELETE FROM tasks")
    before = server.stack.snapshot()

    result = server.restore(copy)

    assert result.returncode != 0
    assert "--replace" in result.stderr
    assert server.stack.snapshot() == before


def test_replace_needs_a_stopped_bot(server: Server) -> None:
    copy = server.made_backup()
    server.stack.sql("DELETE FROM tasks")
    server.stack.compose("up", "-d", "app")
    try:
        refused = server.restore("--replace", copy)
        checked = server.restore("--check", copy)
        server.stack.recreate("assistant")
        refused_empty = server.restore(copy)
    finally:
        server.stack.compose("rm", "-sf", "app")

    assert refused.returncode != 0 and "docker compose stop app" in refused.stderr
    assert refused_empty.returncode != 0 and "docker compose stop app" in refused_empty.stderr
    assert checked.returncode == 0, checked.stderr
    assert server.stack.sql("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'") == "0"


def test_replace_brings_the_copy_and_keeps_the_previous_data(server: Server) -> None:
    before = server.stack.snapshot()
    copy = server.made_backup()
    # What a failed update could leave: new tables and lost rows.
    server.stack.sql("DELETE FROM tasks; CREATE TABLE added_later (id int)")
    changed = server.stack.snapshot()

    result = server.restore("--replace", copy)

    assert result.returncode == 0, result.stderr
    assert server.stack.snapshot() == before
    others = [n for n in server.stack.databases() if n not in ("assistant", "postgres", "seed")]
    assert len(others) == 1 and others[0].startswith("assistant_before_")
    assert others[0] in result.stdout
    assert server.stack.snapshot(others[0]) == changed


def test_check_restores_aside_and_changes_nothing(server: Server) -> None:
    copy = server.made_backup()
    server.stack.sql("DELETE FROM tasks")
    before = server.stack.snapshot()
    databases = server.stack.databases()

    result = server.restore("--check", copy)

    assert result.returncode == 0, result.stderr
    assert "tasks 30, projects 1" in result.stdout
    assert server.stack.snapshot() == before
    assert server.stack.databases() == databases


@pytest.mark.parametrize("mode", [None, "--replace", "--check"])
def test_restore_that_fails_midway_changes_nothing(server: Server, mode: str | None) -> None:
    # A grant to a role that is gone at the restore: the error comes after the data.
    server.stack.sql("CREATE ROLE ghost; GRANT SELECT ON tasks TO ghost")
    copy = server.made_backup()
    server.stack.sql("REVOKE ALL ON tasks FROM ghost; DROP ROLE ghost")
    if mode is None:
        server.stack.recreate("assistant")
    before = server.stack.snapshot()
    databases = server.stack.databases()

    result = server.restore(*([mode] if mode else []), copy)

    assert result.returncode != 0
    assert "ghost" in result.stderr
    assert server.stack.snapshot() == before
    assert server.stack.databases() == databases


def wrong_passphrase(server: Server, copy: Path) -> None:
    server.pass_file.write_text("another\n")


def damaged_byte(server: Server, copy: Path) -> None:
    data = bytearray(copy.read_bytes())
    data[len(data) // 2] ^= 0xFF
    copy.write_bytes(data)


def cut_file(server: Server, copy: Path) -> None:
    copy.write_bytes(copy.read_bytes()[: copy.stat().st_size // 2])


def not_a_dump(server: Server, copy: Path) -> None:
    text = server.home / "text"
    text.write_text("not a dump\n")
    gpg(server, "--yes", "--symmetric", "-o", str(copy), str(text))


@pytest.mark.parametrize("break_it", [wrong_passphrase, damaged_byte, cut_file, not_a_dump])
def test_restore_of_a_bad_file_changes_nothing(server: Server, break_it) -> None:  # type: ignore[no-untyped-def]
    copy = server.made_backup()
    break_it(server, copy)
    before = server.stack.snapshot()
    databases = server.stack.databases()

    for mode in ("--replace", "--check"):
        result = server.restore(mode, copy)

        assert result.returncode != 0
        assert "FAILED" in result.stderr
    assert server.stack.snapshot() == before
    assert server.stack.databases() == databases


@pytest.mark.parametrize("args", [[], ["--replace"], ["--clean", "x"], ["a", "b"], ["missing"]])
def test_restore_rejects_bad_arguments(server: Server, args: list[str]) -> None:
    result = server.restore(*args)

    assert result.returncode != 0
    assert "FAILED" in result.stderr
