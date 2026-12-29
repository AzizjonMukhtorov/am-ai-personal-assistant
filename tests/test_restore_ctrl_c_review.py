"""Review of F-38d: Ctrl-C while restore.sh creates or removes its temporary database.

`docker compose` listens to Ctrl-C itself, even when the script has told its commands to
ignore it. So here the command that is running stops at the signal, as the real one does.
"""
# ruff: noqa: F811 - the fixtures are imported from test_backup.py.

import contextlib
import os
import shutil
import signal
import subprocess
import time

import pytest

from tests.test_backup import Server, server, stack  # noqa: F401
from tests.test_rollback_review import wait_for

LISTENING = """\
import os, signal, sys, time
if "{step}" in " ".join(sys.argv):
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    open("{begun}", "w").close()
    time.sleep(1)
os.execv("{docker}", ["docker", *sys.argv[1:]])
"""


@pytest.mark.parametrize("step", ["exec createdb", "exec dropdb"])
def test_ctrl_c_does_not_reach_the_temporary_database(server: Server, step: str) -> None:
    copy = server.made_backup()
    databases = server.stack.databases()
    begun = server.home / "begun"
    script = server.home / "listening.py"
    script.write_text(
        LISTENING.format(step=step, begun=begun, docker=shutil.which("docker")), encoding="utf-8"
    )
    finished = server.home / "finished"
    body = f'/usr/bin/python3 "{script}" "$@" && echo "$*" >>"{finished}"'
    path = server.fake("docker", body)
    process = subprocess.Popen(
        [str(server.home / "assistant/scripts/restore.sh"), "--check", str(copy)],
        cwd=server.home,
        env=server.environment(PATH=path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        wait_for(lambda: begun.exists() or process.poll() is not None)
        assert process.poll() is None
        with contextlib.suppress(ProcessLookupError):
            for _ in range(20):
                os.killpg(process.pid, signal.SIGINT)
                time.sleep(0.005)
        process.wait(60)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)

    assert step in finished.read_text()
    assert server.stack.databases() == databases
