"""Review of F-59: the copy made before an update names the version that worked until then.

A build that failed leaves the older bot running next to the newer code in ~/assistant. The
pretended server is that of test_deploy.py; here its docker knows which commit it built.
"""

import subprocess

import pytest

from tests.test_backup_review import commands
from tests.test_deploy import DOCKER, Setup, setup  # noqa: F401 - a fixture

RUNS = """case "$*" in
*"up -d --build") [ -e "$HOME/no-build" ] ||
    git -C "$HOME/assistant" rev-parse HEAD >"$HOME/runs-now";;
esac
"""


@pytest.fixture
def deployed(setup: Setup) -> Setup:  # noqa: F811
    setup.script(setup.bin / "docker", RUNS + DOCKER)
    (setup.home / "runs-now").write_text(setup.old + "\n")
    return setup


def copies(setup: Setup) -> list[str]:  # noqa: F811
    """The commits in the names of the copies, in the order they were made."""
    found = sorted(
        setup.home.glob("backups/before-update-*"), key=lambda path: path.stat().st_mtime
    )
    return [path.name.removesuffix(".dump.gpg").rsplit("-", 1)[1] for path in found]


def running(setup: Setup) -> str:  # noqa: F811
    return (setup.home / "runs-now").read_text()[:7]


def paste(setup: Setup, block: str) -> tuple[int, str]:  # noqa: F811
    """The owner puts a block of docs/SETUP.md into a terminal of the server."""
    done = subprocess.run(
        ["bash", "-c", block],
        cwd=setup.home,
        env={"HOME": str(setup.home), "PATH": f"{setup.bin}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    return done.returncode, done.stdout + done.stderr


def head(setup: Setup) -> str:  # noqa: F811
    return setup.git("rev-parse", "HEAD")[:7]


@pytest.mark.parametrize("failures", [1, 2])
def test_a_version_that_was_not_built_is_not_in_the_name(deployed: Setup, failures: int) -> None:
    worked = running(deployed)
    (deployed.home / "no-build").touch()
    for number in range(failures):
        assert deployed.deploy()[0] == 2
        deployed.commit(f"fix {number}")
    (deployed.home / "no-build").unlink()

    code, output = deployed.deploy()

    assert code == 0, output
    assert set(copies(deployed)) == {worked}
    assert f"before it: {worked}" in output
    assert running(deployed) == head(deployed)


def test_every_working_version_is_in_the_name_of_the_next_copy(deployed: Setup) -> None:
    first = running(deployed)
    assert deployed.deploy()[0] == 0
    second = running(deployed)
    deployed.commit("third")

    assert deployed.deploy()[0] == 0

    assert set(copies(deployed)) == {first, second}


def test_a_build_repeated_with_success_counts(deployed: Setup) -> None:
    (deployed.home / "no-build").touch()
    assert deployed.deploy()[0] == 2
    (deployed.home / "no-build").unlink()
    assert deployed.deploy()[0] == 0
    second = running(deployed)
    deployed.commit("third")

    assert deployed.deploy()[0] == 0

    assert second in copies(deployed)


def test_the_owner_updates_by_hand_after_a_failed_build(deployed: Setup) -> None:
    worked = running(deployed)
    (deployed.home / "no-build").touch()
    assert paste(deployed, commands("update"))[0] != 0
    deployed.commit("fix")
    (deployed.home / "no-build").unlink()

    code, output = paste(deployed, commands("update"))

    assert code == 0, output
    assert set(copies(deployed)) == {worked}
    assert running(deployed) == head(deployed)


def test_the_choice_of_the_rollback_is_the_version_that_worked(deployed: Setup) -> None:
    worked = running(deployed)
    (deployed.home / "no-build").touch()
    assert deployed.deploy()[0] == 2
    deployed.commit("fix")
    (deployed.home / "no-build").unlink()
    assert deployed.deploy()[0] == 0

    code, output = paste(deployed, commands("rollback-choice") + commands("rollback"))

    assert code == 0, output
    assert running(deployed) == worked


def test_an_update_after_a_rollback_names_the_older_version(deployed: Setup) -> None:
    worked = running(deployed)
    assert deployed.deploy()[0] == 0
    deployed.commit("third")
    (deployed.home / "no-build").touch()
    assert deployed.deploy()[0] == 2  # the second version still runs
    (deployed.home / "no-build").unlink()
    [copy] = deployed.home.glob(f"backups/before-update-*-{worked}.dump.gpg")
    choice = f'copy="{copy}"\ncommit={worked}\n'
    assert paste(deployed, choice + commands("rollback"))[0] == 0
    assert running(deployed) == worked
    copy.unlink()

    assert paste(deployed, commands("update"))[0] == 0

    assert copies(deployed)[-1] == worked


def test_the_rollback_that_stopped_halfway_is_remembered(deployed: Setup) -> None:
    """The data is that of the older version already, even if its code was not built."""
    worked = running(deployed)
    assert deployed.deploy()[0] == 0
    deployed.commit("third")
    (deployed.home / "no-build").touch()
    assert deployed.deploy()[0] == 2  # the second version still runs
    [copy] = deployed.home.glob(f"backups/before-update-*-{worked}.dump.gpg")
    choice = f'copy="{copy}"\ncommit={worked}\n'
    code, output = paste(deployed, choice + commands("rollback"))
    assert code != 0 and "СТОП" in output
    (deployed.home / "no-build").unlink()
    for copy in (deployed.home / "backups").glob("before-update-*"):
        copy.unlink()

    assert paste(deployed, commands("update"))[0] == 0

    assert copies(deployed) == [worked]
