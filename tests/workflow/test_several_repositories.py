"""Two repositories on one machine, served by one Shipline checkout: each keeps its own timer,
sessions, hooks' marks and logs, and both count against the machine's ceilings.

GitHub and Claude are stand-ins; `tmux` is the real one, whose servers both repositories share.
"""

import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from workflow_harness import SESSION_LINK, Workflow, install_shipline, neighbour

_TMUX = shutil.which("tmux")

# Environment prerequisite: requires an installed tmux binary.
pytestmark = pytest.mark.skipif(_TMUX is None, reason="tmux is not installed")  # noqa: TID251

_FIRST_UNIT = "shipline-tick-example-org-example-app"
_SECOND_UNIT = "shipline-tick-example-org-other-app"


def _real_tmux(made: Workflow) -> None:
    """The real `tmux`, and a `claude` that prints its link and stays open."""
    (made.bin / "tmux").unlink()
    (made.bin / "sleep").unlink()
    made.fake(
        "claude",
        "#!/bin/bash\n"
        'if [ "$*" = "agents --json" ]; then echo "[]"; exit 0; fi\n'
        f'echo "Remote Control: {SESSION_LINK}"\n'
        "exec /bin/sleep 600\n",
    )


@pytest.fixture
def machine(workflow: Workflow, programs_folder: Path) -> Iterator[tuple[Workflow, Workflow]]:
    """`example-org/example-app` and `example-org/other-app`, both installed from one Shipline
    checkout, sharing the home, the `tmux` sockets and the machine's figures."""
    sockets = Path(tempfile.mkdtemp(prefix="wf-"))
    workflow.env["TMUX_TMPDIR"] = str(sockets)
    first = workflow
    second = neighbour(first, first.root / "other", programs_folder)
    home = install_shipline(first)
    second.git("rm", "-r", "--quiet", "scripts/workflow")
    second.git("commit", "--quiet", "-m", "chore: shipline is called, not held")
    second.git("push", "--quiet", "origin", "main")
    shutil.rmtree(second.repo / "scripts" / "workflow", ignore_errors=True)
    second.home = home
    for made in (first, second):
        _real_tmux(made)
    try:
        yield first, second
    finally:
        for socket in sockets.glob("tmux-*/*"):
            subprocess.run(
                [str(_TMUX), "-L", socket.name, "kill-server"],
                env=first.env,
                capture_output=True,
                check=False,
            )
        shutil.rmtree(sockets, ignore_errors=True)


def _units(made: Workflow) -> Path:
    return Path(made.env["HOME"]) / ".config" / "systemd" / "user"


def _installed(machine: tuple[Workflow, Workflow]) -> tuple[Workflow, Workflow]:
    first, second = machine
    for made in machine:
        done = made.run_script("install-timer")
        assert done.returncode == 0, done.stderr
    return first, second


def _runs(made: Workflow, name: str) -> bool:
    """Whether the real `tmux` runs a session of that name on the machine."""
    return (
        subprocess.run(
            [str(_TMUX), "-L", name, "has-session", "-t", f"={name}"],
            env=made.env,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _start(made: Workflow, number: int) -> None:
    made.add_pull_request(number)
    done = made.run("start", "worker", str(number))
    assert done.returncode == 0, done.stderr


def test_installing_the_second_repository_keeps_the_first_ones_timer(
    machine: tuple[Workflow, Workflow],
) -> None:
    first, second = _installed(machine)

    for unit in (_FIRST_UNIT, _SECOND_UNIT):
        assert (_units(first) / f"{unit}.service").is_file()
        assert (_units(first) / f"{unit}.timer").is_file()
    assert [call for call in second.calls("systemctl") if "disable" in call] == []
    assert (first.repo / ".local/workflow/session-prefix").read_text() == "exampleapp\n"
    assert (second.repo / ".local/workflow/session-prefix").read_text() == "otherapp\n"


def test_ticket_4_of_each_repository_runs_and_each_sees_only_its_own(
    machine: tuple[Workflow, Workflow],
) -> None:
    first, second = _installed(machine)

    _start(first, 4)
    _start(second, 4)

    assert _runs(first, "exampleapp-ticket-4")
    assert _runs(first, "otherapp-ticket-4")
    for made in (first, second):
        listed = made.run("list")
        assert listed.returncode == 0, listed.stderr
        assert [line.split()[0] for line in listed.stdout.splitlines()] == ["ticket-4"]
    assert (first.notes(4) / "ticket-4.url").read_text() == SESSION_LINK + "\n"
    assert (second.notes(4) / "ticket-4.url").read_text() == SESSION_LINK + "\n"


def test_stop_and_cleanup_of_one_repository_leave_the_other_ones_sessions_running(
    machine: tuple[Workflow, Workflow],
) -> None:
    first, second = _installed(machine)
    _start(first, 4)
    _start(second, 4)
    head = first.git("rev-parse", "HEAD", cwd=first.worktree(4))
    first.set_pull_request(4, "MERGED", head)

    stopped = first.run("stop", "ticket-4")
    cleaned = first.run("cleanup")

    assert stopped.returncode == 0, stopped.stderr
    assert cleaned.returncode == 0, cleaned.stderr
    assert not _runs(first, "exampleapp-ticket-4")
    assert not first.worktree(4).exists()
    assert _runs(first, "otherapp-ticket-4")
    assert second.worktree(4).is_dir()


def test_a_hook_call_from_one_session_writes_only_into_its_own_repository(
    machine: tuple[Workflow, Workflow],
) -> None:
    first, second = _installed(machine)
    _start(first, 4)
    _start(second, 4)
    # As the session's environment holds them: its own name and its repository's main checkout.
    session_env = {"WORKFLOW_SESSION": "ticket-4", "SHIPLINE_REPO": str(second.repo)}
    second.set_draft(4, draft=False)

    done = second.run_script(
        "notify",
        env=session_env,
        stdin='{"hook_event_name": "Stop", "last_assistant_message": "Done."}',
        cwd=second.worktree(4),
    )

    assert done.returncode == 0, done.stderr
    assert (second.notes(4) / "ticket-4.idle").exists()
    assert not (first.notes(4) / "ticket-4.idle").exists()


def test_the_machine_s_ceilings_count_the_sessions_of_both_repositories(
    machine: tuple[Workflow, Workflow],
) -> None:
    first, second = _installed(machine)
    _start(first, 4)
    last_start = Path(first.env["HOME"]) / ".local/state/workflow/last-start"
    assert last_start.read_text().split()[1:] == ["example-org/example-app"]
    _start(second, 4)
    assert last_start.read_text().split()[1:] == ["example-org/other-app"]
    # The load both repositories' sessions make holds the next start of either.
    first.loadavg_file.write_text("1.00 99.00 1.00 1/100 1234\n")

    held = []
    for made in (first, second):
        made.add_pull_request(5)
        held.append(made.run("start", "worker", "5", env={"WORKFLOW_DEFER_START": "1"}))

    assert [done.returncode for done in held] == [75, 75]
    assert all("load 99.00 over 5 minutes" in done.stderr for done in held)
    assert not _runs(first, "exampleapp-ticket-5")
    assert not _runs(first, "otherapp-ticket-5")
