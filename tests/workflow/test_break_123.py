"""Breaking tests for pull request 123: one machine runs Shipline for several repositories.

Each test sets two repositories on one machine (one home, one set of `tmux` sockets, one
machine's figures) and tries to make one of them hurt the other: two installs at the same
moment, a prefix a neighbour took, a start of one that the other does not see, an installation
from before beside a new one, a killed tick, an uninstall.

GitHub and Claude are stand-ins; `tmux` is the real one where sessions run.
"""

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from workflow.test_ticket_starts import (
    _draft,
    _labelled,
    _model,
    _pick,
    _room_since,
    _start_now,
    _tick,
)
from workflow.test_usage import _ANSWER, _answering, _credentials
from workflow_harness import SESSION_LINK, Workflow, install_shipline, neighbour

_TMUX = shutil.which("tmux")
# Environment prerequisite: requires an installed tmux binary.
_needs_tmux = pytest.mark.skipif(_TMUX is None, reason="tmux is not installed")  # noqa: TID251

Pair = tuple[Workflow, Workflow]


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
def two(workflow: Workflow, programs_folder: Path) -> Iterator[Callable[..., Pair]]:
    """Makes two repositories on one machine, served by one Shipline checkout. The second is
    `repository` on GitHub; with `tmux`, both run the real one."""
    sockets = Path(tempfile.mkdtemp(prefix="wf-"))
    workflow.env["TMUX_TMPDIR"] = str(sockets)

    def make(repository: str = "example-org/other-app", *, tmux: bool = False) -> Pair:
        first = workflow
        second = neighbour(first, first.root / "other", programs_folder, repository)
        home = install_shipline(first)
        second.git("rm", "-r", "--quiet", "scripts/workflow")
        second.git("commit", "--quiet", "-m", "chore: shipline is called, not held")
        second.git("push", "--quiet", "origin", "main")
        shutil.rmtree(second.repo / "scripts" / "workflow", ignore_errors=True)
        second.home = home
        if tmux:
            for made in (first, second):
                _real_tmux(made)
        return first, second

    try:
        yield make
    finally:
        if _TMUX:
            for socket in sockets.glob("tmux-*/*"):
                subprocess.run(
                    [_TMUX, "-L", socket.name, "kill-server"],
                    env=workflow.env,
                    capture_output=True,
                    check=False,
                )
        shutil.rmtree(sockets, ignore_errors=True)


def _units(made: Workflow) -> Path:
    return Path(made.env["HOME"]) / ".config" / "systemd" / "user"


def _prefix(made: Workflow) -> str:
    record = made.repo / ".local" / "workflow" / "session-prefix"
    return record.read_text().strip() if record.exists() else ""


def _install(made: Workflow) -> None:
    done = made.run_script("install-timer")
    assert done.returncode == 0, done.stdout + done.stderr


def _runs(made: Workflow, name: str) -> bool:
    """Whether the real `tmux` runs a session of that name on the machine."""
    assert _TMUX
    return (
        subprocess.run(
            [_TMUX, "-L", name, "has-session", "-t", f"={name}"],
            env=made.env,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _start(made: Workflow, number: int) -> None:
    made.add_pull_request(number)
    done = made.run("start", "worker", str(number))
    assert done.returncode == 0, done.stdout + done.stderr


def _listed(made: Workflow) -> list[str]:
    listed = made.run("list")
    assert listed.returncode == 0, listed.stderr
    return [line.split()[0] for line in listed.stdout.splitlines()]


# --- Colliding prefixes -------------------------------------------------------------------


def test_two_same_named_repositories_installed_at_the_same_moment_get_different_prefixes(
    two: Callable[..., Pair],
) -> None:
    """Two owners' `example-app`, installed side by side at once (two terminals, one script):
    each `install-timer` reads the others' units before either has written its own."""
    first, second = two("other-org/example-app")
    # Both reach the label calls before either goes on, as two installs begun together do.
    meet = first.root / "meet"
    meet.mkdir()
    for made in (first, second):
        real = made.bin / "gh.real"
        (made.bin / "gh").rename(real)
        made.fake(
            "gh",
            "#!/bin/bash\n"
            f'touch "{meet}/reached-$$"\n'
            "for _ in $(seq 200); do\n"
            f'  [ "$(ls "{meet}" | wc -l)" -ge 2 ] && break\n'
            "  /bin/sleep 0.02\n"
            "done\n"
            f'exec "{real}" "$@"\n',
        )

    # The link `~/.local/bin/shipline` is already in place, so only the prefixes race here.
    link = Path(first.env["HOME"]) / ".local" / "bin" / "shipline"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(first.home / "bin" / "shipline")

    running = [
        subprocess.Popen(
            ["bash", str(made.script.parent / "install-timer")],
            cwd=made.repo,
            env=made.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for made in (first, second)
    ]
    outputs = [process.communicate(timeout=120)[0] for process in running]
    assert [process.returncode for process in running] == [0, 0], outputs

    assert _prefix(first) and _prefix(second)
    assert _prefix(first) != _prefix(second), (
        f"both installations name their sessions {_prefix(first)}-ticket-N"
    )


def test_two_same_named_repositories_installed_one_after_the_other_get_different_prefixes(
    two: Callable[..., Pair],
) -> None:
    first, second = two("other-org/example-app")

    _install(first)
    _install(second)

    assert _prefix(first) == "exampleapp"
    assert _prefix(second) == "exampleapp2"


@_needs_tmux
def test_a_repository_installed_again_does_not_take_back_a_prefix_a_neighbour_now_has(
    two: Callable[..., Pair],
) -> None:
    """Uninstalled for a while, its notes kept in its main checkout, then installed again after
    a neighbour of the same name was installed: the two must not share session names."""
    first, second = two("other-org/example-app", tmux=True)
    _install(first)
    done = first.run_script("uninstall")
    assert done.returncode == 0, done.stdout + done.stderr
    _install(second)
    _install(first)

    # What sharing a prefix costs: one repository lists, and so squeezes and stops, the other's.
    _start(first, 4)
    stopped = second.run("stop", "ticket-4")
    assert _runs(first, f"{_prefix(first)}-ticket-4"), (
        f"the other repository's stop ended {_prefix(first)}-ticket-4: {stopped.stdout}"
    )
    assert _prefix(first) != _prefix(second)


@_needs_tmux
def test_one_prefix_the_start_of_another_lists_stops_and_cleans_only_its_own(
    two: Callable[..., Pair],
) -> None:
    """`app` and `app2`: every name of the second begins with the letters of the first."""
    first, second = two(tmux=True)
    first.prefixed("app")
    second.prefixed("app2")
    for made in (first, second):
        _install(made)
    _start(first, 4)
    _start(second, 4)
    _start(second, 5)

    assert _listed(first) == ["ticket-4"]
    assert sorted(_listed(second)) == ["ticket-4", "ticket-5"]

    head = first.git("rev-parse", "HEAD", cwd=first.worktree(4))
    first.set_pull_request(4, "MERGED", head)
    assert first.run("stop", "ticket-4").returncode == 0
    assert first.run("cleanup").returncode == 0
    refused = first.run("stop", "ticket-5")

    assert not _runs(first, "app-ticket-4")
    assert _runs(first, "app2-ticket-4")
    assert _runs(first, "app2-ticket-5")
    assert "ticket-5 is not running" in refused.stdout
    assert second.worktree(4).is_dir()


# --- Machine-wide limits -------------------------------------------------------------------


def test_a_ticket_picked_on_one_repository_holds_the_next_pick_on_another(
    two: Callable[..., Pair],
) -> None:
    """The pick labels the next ticket; its worker starts at the next tick. A pick of the other
    repository in between must see that start coming, as a second pick of the same one does."""
    first, second = two()
    for made in (first, second):
        _credentials(made)
        _answering(made, json.dumps(_ANSWER))
        _model(made)
        _draft(made, 7, "web")
    moment = _start_now()
    for made in (first, second):
        _room_since(made, moment)

    _tick(first, moment)
    assert _labelled(first) == ["7"]
    # The same repository's next pick, a minute later, waits for it.
    _draft(first, 8, "api")
    _pick(first, moment + 60)
    assert _labelled(first) == ["7"]

    printed = _tick(second, moment + 60)

    assert _labelled(second) == [], (
        "two repositories each picked a ticket within a minute of the other: " + printed
    )


# --- An installation from before beside a new one ----------------------------------------------

_OLD_UNIT = """[Unit]
Description=Workflow tick: starts workers, squeezes idle sessions, removes what is finished

[Service]
Type=oneshot
WorkingDirectory={repo}
Environment="PATH=/usr/bin:/bin"
Environment="SHIPLINE_REPO={repo}"
ExecStart="{launcher}" tick
SyslogIdentifier=tick
KillMode=process
"""

_OLD_TIMER = """[Unit]
Description=Runs the workflow tick every 3 minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec=3min

[Install]
WantedBy=timers.target
"""


def _installed_before(made: Workflow) -> None:
    """An installation from before session prefixes: `workflow-tick` units as `install-timer`
    wrote them on `main`, and the notes of a repository Shipline has run on."""
    assert made.home
    units = _units(made)
    units.mkdir(parents=True, exist_ok=True)
    (units / "workflow-tick.service").write_text(
        _OLD_UNIT.format(repo=made.repo, launcher=made.home / "bin" / "shipline")
    )
    (units / "workflow-tick.timer").write_text(_OLD_TIMER)
    notes = made.repo / ".local" / "workflow"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "orchestrator").write_text("orchestrator\n")


def _systemctl(made: Workflow) -> list[str]:
    return made.calls("systemctl")


@_needs_tmux
def test_an_installation_from_before_and_a_new_one_each_see_and_touch_only_their_own(
    two: Callable[..., Pair],
) -> None:
    old, new = two(tmux=True)
    _installed_before(old)
    _start(old, 4)

    _install(new)

    # The old installation's units are left as they are, and it keeps its names.
    assert (_units(old) / "workflow-tick.service").is_file()
    assert not [call for call in _systemctl(new) if "workflow-tick" in call]
    assert _prefix(old) == ""
    assert _prefix(new) == "otherapp"
    _start(new, 4)
    _start(new, 5)
    assert _runs(old, "ticket-4")
    assert _runs(old, "otherapp-ticket-4")
    assert _listed(old) == ["ticket-4"]
    assert sorted(_listed(new)) == ["ticket-4", "ticket-5"]

    # The old one's stop and cleanup leave the new one's sessions; and the other way round.
    head = old.git("rev-parse", "HEAD", cwd=old.worktree(4))
    old.set_pull_request(4, "MERGED", head)
    assert old.run("stop", "ticket-4").returncode == 0
    assert old.run("cleanup").returncode == 0
    assert "not running" in old.run("stop", "ticket-5").stdout
    assert _runs(old, "otherapp-ticket-4")
    assert _runs(old, "otherapp-ticket-5")
    assert new.worktree(4).is_dir()

    _start(old, 6)
    assert new.run("stop", "ticket-5").returncode == 0
    assert "not running" in new.run("stop", "ticket-6").stdout
    assert _runs(old, "ticket-6")
    assert not _runs(old, "otherapp-ticket-5")


@_needs_tmux
def test_upgrading_an_installation_from_before_keeps_its_names_its_session_and_its_ticks(
    two: Callable[..., Pair],
) -> None:
    old, _ = two(tmux=True)
    _installed_before(old)
    _start(old, 4)
    wake_log = Path(old.env["HOME"]) / ".local" / "state" / "workflow" / "wake.log"
    wake_log.parent.mkdir(parents=True, exist_ok=True)
    wake_log.write_text("a line of before\n")

    _install(old)

    unit = "shipline-tick-example-org-example-app"
    calls = _systemctl(old)
    enabled = calls.index(f"systemctl --user enable --now {unit}.timer")
    disabled = calls.index("systemctl --user disable --now workflow-tick.timer")
    assert enabled < disabled, calls
    assert (_units(old) / f"{unit}.service").is_file()
    assert not (_units(old) / "workflow-tick.service").exists()
    assert _prefix(old) == ""
    assert _runs(old, "ticket-4")
    assert _listed(old) == ["ticket-4"]
    assert (old.notes(4) / "ticket-4.url").exists()
    shell = old.run_python("workflow_config.py", "shell")
    assert "SHIPLINE_SESSION_PREFIX=''" in shell.stdout, shell.stdout + shell.stderr
    assert wake_log.read_text() == "a line of before\n"
    # Installed again, it stays as it is.
    _install(old)
    assert _prefix(old) == ""
    assert _runs(old, "ticket-4")


@_needs_tmux
def test_uninstalling_one_of_two_leaves_the_other_s_units_hooks_link_and_sessions(
    two: Callable[..., Pair],
) -> None:
    old, new = two(tmux=True)
    _installed_before(old)
    _install(new)
    for made in (old, new):
        done = made.run_script("install-hooks")
        assert done.returncode == 0, done.stdout + done.stderr
    _start(old, 4)
    _start(new, 4)
    settings = Path(old.env["HOME"]) / ".claude" / "settings.json"
    link = Path(old.env["HOME"]) / ".local" / "bin" / "shipline"
    hooks = json.loads(settings.read_text())["hooks"]
    assert hooks

    done = new.run_script("uninstall", "--repo", str(new.repo), cwd=old.repo)

    assert done.returncode == 0, done.stdout + done.stderr
    assert not (_units(new) / "shipline-tick-example-org-other-app.service").exists()
    assert (_units(old) / "workflow-tick.service").is_file()
    assert not [call for call in _systemctl(new) if "workflow-tick" in call]
    assert json.loads(settings.read_text())["hooks"] == hooks
    assert link.is_symlink()
    assert _runs(old, "ticket-4")
    assert _runs(old, "otherapp-ticket-4")

    done = old.run_script("uninstall")

    assert done.returncode == 0, done.stdout + done.stderr
    assert not (_units(old) / "workflow-tick.service").exists()
    assert not json.loads(settings.read_text()).get("hooks")
    assert _runs(old, "otherapp-ticket-4")


@_needs_tmux
def test_a_hook_of_a_session_from_before_marks_only_its_own_repository(
    two: Callable[..., Pair],
) -> None:
    """The one set of hooks, rewritten by the new installation, serves the old one's sessions."""
    old, new = two(tmux=True)
    _installed_before(old)
    _install(new)
    new.run_script("install-hooks")
    _start(old, 4)
    _start(new, 4)
    old.set_draft(4, draft=False)
    hooks = json.loads((Path(old.env["HOME"]) / ".claude" / "settings.json").read_text())
    command = hooks["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert "--repo" not in command

    done = subprocess.run(
        ["bash", "-c", command],
        cwd=old.worktree(4),
        env={**old.env, "WORKFLOW_SESSION": "ticket-4", "SHIPLINE_REPO": str(old.repo)},
        input='{"hook_event_name": "Stop", "last_assistant_message": "Done."}',
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert (old.notes(4) / "ticket-4.idle").exists()
    assert not (new.notes(4) / "ticket-4.idle").exists()


# --- A killed tick ------------------------------------------------------------------------------


def _hanging_gh(made: Workflow) -> Path:
    """A `gh` that hangs once `hang` is in the state folder, noting it reached that point."""
    real = made.bin / "gh.real"
    (made.bin / "gh").rename(real)
    made.fake(
        "gh",
        "#!/bin/bash\n"
        'if [ -e "@STATE@/hang" ]; then touch "@STATE@/hung"; exec /bin/sleep 600; fi\n'
        f'exec "{real}" "$@"\n',
    )
    return made.state / "hang"


def test_a_killed_tick_holds_neither_its_next_tick_nor_another_repository_s(
    two: Callable[..., Pair],
) -> None:
    first, second = two()
    for made in (first, second):
        _install(made)
    hang = _hanging_gh(first)
    hang.touch()
    tick = subprocess.Popen(
        ["bash", str(first.script.parent / "tick")],
        cwd=first.repo,
        env=first.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 60
        while not (first.state / "hung").exists():
            assert tick.poll() is None, tick.communicate()[0]
            assert time.monotonic() < deadline, "the tick never reached GitHub"
            time.sleep(0.05)

        # While the first repository's tick hangs, the second's runs.
        beside = second.run_script("tick")
        assert beside.returncode == 0, beside.stdout + beside.stderr
        assert "still running" not in beside.stdout
    finally:
        os.killpg(tick.pid, signal.SIGKILL)
        tick.communicate()
    hang.unlink()

    again = first.run_script("tick")

    assert again.returncode == 0, again.stdout + again.stderr
    assert "still running" not in again.stdout
