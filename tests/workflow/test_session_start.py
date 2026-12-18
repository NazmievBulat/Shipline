"""`session start` puts one Claude session, in its own worktree, behind one pull request."""

import fcntl
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from workflow_harness import (
    SESSION_LINK,
    Workflow,
    in_scope,
    instruction,
    install_shipline,
    session_arguments,
)

_WORKER = instruction("Implement pull request 7")
_AUDIT = instruction("Audit pull request 7")

_ALLOWED_VARIABLES = {
    "HOME",
    "USER",
    "SHELL",
    "PATH",
    "LANG",
    "TERM",
    "XDG_RUNTIME_DIR",
    "XDG_STATE_HOME",
    "WORKFLOW_SESSION",
    # The repository's main checkout, for `shipline` and the hooks in the session.
    "SHIPLINE_REPO",
}
# What the shell that runs the stand-in `tmux` adds by itself.
_SHELL_VARIABLES = {"PWD", "SHLVL", "_", "OLDPWD"}

_HIGH_PRESSURE = "some avg10=30.00 avg60=10.01 avg300=1.00 total=1\n"
_PRESSURE_AT_LIMIT = "some avg10=30.00 avg60=10.00 avg300=1.00 total=1\n"
_LOW_PRESSURE = "some avg10=0.00 avg60=0.00 avg300=0.00 total=1\n"
_SWAPS_HEADER = "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"


def _session_environment(workflow: Workflow, name: str) -> dict[str, str]:
    lines = (workflow.state / "env" / name).read_text().splitlines()
    return dict(line.split("=", 1) for line in lines)


def _session_arguments(workflow: Workflow, name: str) -> list[str]:
    return session_arguments(workflow.state, name)


def test_a_worker_gets_a_worktree_on_the_branch_of_its_pull_request(workflow: Workflow) -> None:
    head = workflow.add_pull_request(7)

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    worktree = workflow.worktree(7)
    assert workflow.git("rev-parse", "--abbrev-ref", "HEAD", cwd=worktree) == workflow.branch(7)
    assert workflow.git("rev-parse", "HEAD", cwd=worktree) == head


def test_a_new_worktree_is_made_able_to_test_and_push(workflow: Workflow) -> None:
    workflow.add_pull_request(7)

    workflow.run("start", "worker", "7")

    worktree = workflow.worktree(7)
    assert workflow.calls("worktree-setup") == [f"worktree-setup  in {worktree}"]


def test_no_session_starts_when_the_worktree_cannot_be_prepared(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    (workflow.state / "fail-worktree-setup").touch()

    done = workflow.run("start", "worker", "7")

    assert done.returncode != 0
    assert not workflow.is_running("ticket-7")


def test_a_worker_is_a_claude_session_told_to_implement_the_pull_request(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)

    workflow.run("start", "worker", "7")

    assert _session_arguments(workflow, "ticket-7") == [
        "-d",
        "-x",
        "200",
        "-y",
        "50",
        "-s",
        "ticket-7",
        "-c",
        str(workflow.worktree(7)),
        f'claude --effort medium --remote-control ticket-7 "{_WORKER}"',
    ]


def test_a_audit_is_a_session_of_its_own_in_the_same_worktree(workflow: Workflow) -> None:
    workflow.add_pull_request(7)

    done = workflow.run("start", "audit", "7")

    assert done.returncode == 0, done.stderr
    assert _session_arguments(workflow, "audit-7") == [
        "-d",
        "-x",
        "200",
        "-y",
        "50",
        "-s",
        "audit-7",
        "-c",
        str(workflow.worktree(7)),
        f'claude --effort high --model opus --remote-control audit-7 "{_AUDIT}"',
    ]
    assert not workflow.is_running("ticket-7")


@pytest.mark.parametrize(
    ("kind", "name", "sentence"),
    [("worker", "ticket-7", _WORKER), ("audit", "audit-7", _AUDIT)],
    ids=["worker", "audit"],
)
def test_a_shell_hands_claude_the_whole_sentence_as_one_argument(
    workflow: Workflow, kind: str, name: str, sentence: str
) -> None:
    """`tmux` runs the command through a shell, which must read nothing in the sentence."""
    workflow.add_pull_request(7)
    workflow.run("start", kind, "7")
    command = _session_arguments(workflow, name)[-1]

    read = subprocess.run(
        ["bash", "-c", f'claude() {{ printf "%s\\n" "$@"; }}\n{command}'],
        capture_output=True,
        text=True,
        check=True,
    )

    assert read.stdout.splitlines()[-1] == sentence
    assert read.stderr == ""


def test_the_rules_the_sentence_names_are_the_workflow_rules() -> None:
    root = Path(__file__).resolve().parents[2]
    commands = "git fetch origin main && git show origin/main:AGENTS.md"

    assert _WORKER.endswith(f"read them with: {commands}")
    assert _AUDIT.endswith(f"read them with: {commands}")
    rules = (root / "scripts/workflow/RULES.md").read_text()
    assert "`git fetch origin main`, then `git show origin/main:AGENTS.md`" in rules


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_the_effort_level_named_at_the_start_is_handed_to_claude(
    workflow: Workflow, effort: str
) -> None:
    workflow.add_pull_request(7)

    done = workflow.run("start", "audit", "7", effort)

    assert done.returncode == 0, done.stderr
    assert _session_arguments(workflow, "audit-7")[-1] == (
        f'claude --effort {effort} --model opus --remote-control audit-7 "{_AUDIT}"'
    )


@pytest.mark.parametrize("model", ["opus", "sonnet"])
def test_the_model_named_at_the_start_is_handed_to_claude(workflow: Workflow, model: str) -> None:
    workflow.add_pull_request(7)

    done = workflow.run("start", "worker", "7", "low", model)

    assert done.returncode == 0, done.stderr
    assert _session_arguments(workflow, "ticket-7")[-1] == (
        f'claude --effort low --model {model} --remote-control ticket-7 "{_WORKER}"'
    )


def test_the_session_sees_only_the_listed_variables(workflow: Workflow) -> None:
    workflow.add_pull_request(7)

    workflow.run(
        "start",
        "worker",
        "7",
        env={"CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDECODE": "1", "SECRET_TOKEN": "x"},
    )

    seen = _session_environment(workflow, "ticket-7")
    # TMUX_TMPDIR is there because this test's caller has it: see the test below.
    assert set(seen) - _SHELL_VARIABLES == _ALLOWED_VARIABLES | {"TMUX_TMPDIR"}
    assert seen["WORKFLOW_SESSION"] == "ticket-7"
    assert seen["HOME"] == workflow.env["HOME"]
    assert seen["SHIPLINE_REPO"] == str(workflow.repo)
    gh_bin = workflow.script.parent / "gh-bin"
    assert seen["PATH"] == f"{gh_bin}:{workflow.env['PATH']}"


@pytest.mark.parametrize("named", ["SHIPLINE_CONFIG", "XDG_CONFIG_HOME", "both"])
@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_a_session_keeps_a_named_config(
    workflow: Workflow, named: str, relative: bool,
) -> None:
    """A session's own launcher must select the same config after changing to its worktree."""
    install_shipline(workflow)
    (workflow.repo / ".github/runner/settings.sh").write_text("repository=example-app/example-app\n")
    folder = workflow.repo / "named config"
    xdg = folder / "config home"
    home_file = xdg / "shipline/example-app-example-app/shipline.json"
    home_file.parent.mkdir(parents=True)
    home_file.write_text(json.dumps({"state_folder": ".local/xdg-state"}))
    explicit = folder / "explicit config.json"
    explicit.write_text(json.dumps({"state_folder": ".local/named-state"}))
    expected = explicit if named != "XDG_CONFIG_HOME" else home_file
    variables = {}
    if named != "XDG_CONFIG_HOME":
        variables["SHIPLINE_CONFIG"] = str(explicit.relative_to(workflow.repo) if relative else explicit)
    if named != "SHIPLINE_CONFIG":
        variables["XDG_CONFIG_HOME"] = str(xdg.relative_to(workflow.repo) if relative else xdg)
    workflow.add_pull_request(7)

    done = workflow.run("start", "worker", "7", env=variables)

    assert done.returncode == 0, done.stderr
    worktree = workflow.worktree(7)
    state = ".local/named-state" if named != "XDG_CONFIG_HOME" else ".local/xdg-state"
    assert (worktree / state).is_dir()
    env = _session_environment(workflow, "ticket-7")
    if "SHIPLINE_CONFIG" in variables:
        assert env.get("SHIPLINE_CONFIG") == str(explicit)
    else:
        assert "SHIPLINE_CONFIG" not in env
    if "XDG_CONFIG_HOME" in variables:
        assert env.get("XDG_CONFIG_HOME") == str(xdg)
    else:
        assert "XDG_CONFIG_HOME" not in env
    # Replay a session's launcher call using only the environment tmux received.
    read = subprocess.run(
        ["bash", str(workflow.home / "bin/shipline"), "pre-train-checks"],
        cwd=worktree, env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert read.returncode == 0, read.stderr
    read = subprocess.run(
        ["python3", str(workflow.script.parent / "workflow_config.py"), "shell"],
        cwd=worktree, env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert read.returncode == 0, read.stderr
    assert f"SHIPLINE_CONFIG='{expected}'\n" in read.stdout


def test_a_session_leaves_a_config_home_under_home_to_the_loader(workflow: Workflow) -> None:
    """A leading `~` is the loader's to expand, not a folder under the current one."""
    path = Path(workflow.env["HOME"]) / ".config/shipline/example-org-example-app/shipline.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"state_folder": ".local/named-state"}))
    workflow.add_pull_request(7)

    done = workflow.run("start", "worker", "7", env={"XDG_CONFIG_HOME": "~/.config"})

    assert done.returncode == 0, done.stderr
    worktree = workflow.worktree(7)
    assert (worktree / ".local/named-state").is_dir()
    env = _session_environment(workflow, "ticket-7")
    assert env["XDG_CONFIG_HOME"] == "~/.config"
    read = subprocess.run(
        ["python3", str(workflow.script.parent / "workflow_config.py"), "shell"],
        cwd=worktree, env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert read.returncode == 0, read.stderr
    assert "SHIPLINE_STATE_FOLDER=.local/named-state\n" in read.stdout


def test_a_audit_session_is_told_it_is_a_audit(workflow: Workflow) -> None:
    workflow.add_pull_request(7)

    workflow.run("start", "audit", "7")

    assert _session_environment(workflow, "audit-7")["WORKFLOW_SESSION"] == "audit-7"


def test_the_session_link_is_kept_in_the_worktree_for_the_push(workflow: Workflow) -> None:
    workflow.add_pull_request(7)

    done = workflow.run("start", "worker", "7")

    link_file = workflow.worktree(7) / ".local" / "workflow" / "ticket-7.url"
    assert link_file.read_text() == SESSION_LINK + "\n"
    assert SESSION_LINK in done.stdout


def test_the_link_is_found_after_it_scrolled_off_the_screen(workflow: Workflow) -> None:
    """A tall status line pushes the line with the link out of the visible window."""
    workflow.add_pull_request(7)
    workflow.screen("status line\n" * 20)
    workflow.scrollback(f"Welcome\n  Remote Control: {SESSION_LINK}\n", "ticket-7")

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    link_file = workflow.worktree(7) / ".local" / "workflow" / "ticket-7.url"
    assert link_file.read_text() == SESSION_LINK + "\n"


def test_a_start_without_a_session_link_stops_the_session_and_shows_the_screen(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)
    workflow.screen("Do you trust the files in this folder?\n")

    done = workflow.run("start", "worker", "7")

    assert done.returncode != 0
    assert "Do you trust the files in this folder?" in done.stderr
    assert not workflow.is_running("ticket-7")
    assert not (workflow.worktree(7) / ".local" / "workflow" / "ticket-7.url").exists()
    assert workflow.calls("sleep") == ["sleep 1"] * 60


def test_a_session_that_ends_at_once_is_reported_without_waiting(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.screen("")
    (workflow.state / "dies-at-once").touch()

    done = workflow.run("start", "worker", "7")

    assert done.returncode != 0
    assert "printed no session link" in done.stderr
    assert workflow.calls("sleep") == []


def test_the_link_is_waited_for_until_it_appears(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.screen("starting\n")
    (workflow.state / "on-sleep").write_text(
        f'echo "{SESSION_LINK}" > "{workflow.state}/screen/default"\n'
    )

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert workflow.calls("sleep") == ["sleep 1"]
    assert workflow.is_running("ticket-7")


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_a_closed_pull_request_gets_no_session(workflow: Workflow, state: str) -> None:
    workflow.add_pull_request(7, state=state)

    done = workflow.run("start", "worker", "7")

    assert done.returncode != 0
    assert "pull request 7 is closed" in done.stderr
    assert not workflow.is_running("ticket-7")
    assert not workflow.worktree(7).exists()


def test_a_pull_request_that_cannot_be_read_gets_no_session(workflow: Workflow) -> None:
    done = workflow.run("start", "worker", "7")

    assert done.returncode != 0
    assert "cannot read pull request 7" in done.stderr
    assert not workflow.is_running("ticket-7")


@pytest.mark.parametrize(
    ("kind", "running"),
    [
        ("worker", "ticket-7"),
        ("worker", "audit-7"),
        ("audit", "ticket-7"),
        ("audit", "audit-7"),
    ],
)
def test_a_worker_and_a_audit_never_share_the_worktree(
    workflow: Workflow, kind: str, running: str
) -> None:
    workflow.add_pull_request(7)
    workflow.running(running)

    done = workflow.run("start", kind, "7")

    assert done.returncode != 0
    assert f"{running} is already running" in done.stderr
    assert workflow.calls("tmux ticket-7 new-session") == []
    assert workflow.calls("tmux audit-7 new-session") == []
    assert not workflow.worktree(7).exists()


def test_a_socket_left_by_a_dead_server_does_not_block_a_start(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.socket("ticket-7")

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("ticket-7")


def test_a_branch_checked_out_elsewhere_is_refused_and_left_alone(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    elsewhere = workflow.repo / ".claude" / "worktrees" / "pr-7"
    workflow.git("fetch", "--quiet", "origin", workflow.branch(7))
    workflow.git(
        "worktree", "add", "--quiet", "-b", workflow.branch(7), str(elsewhere), "FETCH_HEAD"
    )

    done = workflow.run("start", "worker", "7")

    assert done.returncode != 0
    assert f"already checked out in {elsewhere}" in done.stderr
    assert elsewhere.is_dir()
    assert not workflow.worktree(7).exists()
    assert not workflow.is_running("ticket-7")


def test_an_existing_worktree_is_used_as_it_is(workflow: Workflow) -> None:
    worktree = workflow.add_worktree(7)
    (worktree / "notes.txt").write_text("work in progress\n")

    done = workflow.run("start", "audit", "7")

    assert done.returncode == 0, done.stderr
    assert (worktree / "notes.txt").read_text() == "work in progress\n"
    assert _session_arguments(workflow, "audit-7")[8] == str(worktree)
    # Prepared again: this repairs a worktree whose first setup failed half way.
    assert workflow.calls("worktree-setup") == [f"worktree-setup  in {worktree}"]


def test_a_worktree_folder_on_another_branch_is_refused(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.git("worktree", "add", "--quiet", "-b", "other", str(workflow.worktree(7)), "main")

    done = workflow.run("start", "worker", "7")

    assert done.returncode != 0
    assert "other" in done.stderr
    assert not workflow.is_running("ticket-7")


def test_a_start_waits_while_memory_pressure_is_above_ten(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.pressure_file.write_text(_HIGH_PRESSURE)
    (workflow.state / "on-sleep").write_text(
        f'[ "$1" = 60 ] && printf "{_LOW_PRESSURE.strip()}\\n" > "{workflow.pressure_file}"\n'
    )

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert workflow.calls("sleep") == ["sleep 60"]
    calls = workflow.calls()
    assert calls.index("sleep 60") < calls.index(
        next(call for call in calls if call.startswith("tmux ticket-7 new-session"))
    )


def test_pressure_of_exactly_ten_does_not_delay_a_start(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.pressure_file.write_text(_PRESSURE_AT_LIMIT)

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert workflow.calls("sleep") == []


def test_a_start_waits_while_the_swap_file_is_more_than_half_full(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.swaps_file.write_text(_SWAPS_HEADER + "/swapfile file 1000 501 10\n")
    (workflow.state / "on-sleep").write_text(
        f'printf "Filename\\n/swapfile file 1000 500 10\\n" > "{workflow.swaps_file}"\n'
    )

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert workflow.calls("sleep") == ["sleep 60"]


def test_full_compressed_memory_does_not_delay_a_start(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.swaps_file.write_text(
        _SWAPS_HEADER + "/dev/zram0 partition 1000 1000 100\n/swapfile file 1000 0 10\n"
    )

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert workflow.calls("sleep") == []


def test_the_wait_between_memory_checks_can_be_set(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.pressure_file.write_text(_HIGH_PRESSURE)
    (workflow.state / "on-sleep").write_text(
        f'printf "{_LOW_PRESSURE.strip()}\\n" > "{workflow.pressure_file}"\n'
    )

    workflow.run("start", "worker", "7", env={"WORKFLOW_WAIT_SECONDS": "7"})

    assert workflow.calls("sleep") == ["sleep 7"]


def test_a_load_at_the_ceiling_does_not_delay_a_start(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    # 1.5 times the 4 processors; the 1-minute and 15-minute figures do not count.
    workflow.loadavg_file.write_text("40.00 6.00 40.00 1/100 1234\n")

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert workflow.calls("sleep") == []
    assert workflow.is_running("ticket-7")


def test_a_start_waits_while_the_load_is_above_the_ceiling(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.loadavg_file.write_text("1.00 6.01 1.00 1/100 1234\n")
    (workflow.state / "on-sleep").write_text(
        f'printf "1.00 5.00 1.00 1/100 1234\\n" > "{workflow.loadavg_file}"\n'
    )

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert (
        "the processors are overloaded: load 6.01 over 5 minutes, ceiling 6"
        " (1.5 times 4 processors); looking again in 60 seconds"
    ) in done.stderr
    assert workflow.calls("sleep") == ["sleep 60"]
    calls = workflow.calls()
    assert calls.index("sleep 60") < calls.index(
        next(call for call in calls if call.startswith("tmux ticket-7 new-session"))
    )


@pytest.mark.parametrize(
    ("kind", "name"), [("worker", "ticket-7"), ("review", "review-7"), ("audit", "audit-7")]
)
def test_a_start_the_tick_makes_while_the_load_is_high_is_tried_next_tick(
    workflow: Workflow, kind: str, name: str
) -> None:
    workflow.add_pull_request(7, draft=kind == "worker")
    workflow.loadavg_file.write_text("1.00 9.00 1.00 1/100 1234\n")

    done = workflow.run("start", kind, "7", env={"WORKFLOW_DEFER_START": "1"})

    assert done.returncode == 75
    assert "load 9.00 over 5 minutes, ceiling 6" in done.stderr
    assert "the next tick tries this start again" in done.stderr
    assert workflow.calls("sleep") == []
    assert not workflow.is_running(name)


def test_a_load_ceiling_that_is_not_a_number_is_refused(workflow: Workflow) -> None:
    workflow.add_pull_request(7)

    done = workflow.run("start", "worker", "7", env={"WORKFLOW_LOAD_PER_PROCESSOR": "abc"})

    assert done.returncode not in (0, 75)
    assert "WORKFLOW_LOAD_PER_PROCESSOR" in done.stderr
    assert workflow.calls("sleep") == []
    assert not workflow.is_running("ticket-7")


def test_a_bad_load_ceiling_does_not_stop_the_listing_the_tick_reads(
    workflow: Workflow,
) -> None:
    done = workflow.run("list", env={"WORKFLOW_LOAD_PER_PROCESSOR": "abc"})

    assert done.returncode == 0, done.stderr
    assert "WORKFLOW_LOAD_PER_PROCESSOR" not in done.stderr


def _screen_seen(workflow: Workflow, name: str, at: int) -> None:
    """The tick's note: the sum of the screen and when it last changed, in seconds."""
    folder = workflow.repo / ".local" / "workflow"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.screen-seen").write_text(f"123456 {at}\n")


def test_the_listing_shows_when_the_tick_last_saw_a_screen_change(workflow: Workflow) -> None:
    workflow.add_worktree(7)
    workflow.running("ticket-7")
    workflow.running("audit-8")
    _screen_seen(workflow, "ticket-7", 1_790_000_000)

    done = workflow.run("list")

    assert done.returncode == 0, done.stderr
    assert done.stderr == ""
    # A session the tick has not looked at yet has no time.
    assert done.stdout.splitlines() == [
        "audit-8  busy  0 MB held  0 MB in swap",
        "ticket-7  busy  0 MB held  0 MB in swap  screen changed Sep 21, 2026, 2:13pm (UTC)",
    ]


def test_the_screen_change_comes_before_the_limit_the_tick_reads_last(
    workflow: Workflow,
) -> None:
    workflow.add_worktree(7)
    workflow.running("ticket-7")
    workflow.screen("● Working.\n  ⎿  You've hit your session limit · resets 4pm\n", "ticket-7")
    _screen_seen(workflow, "ticket-7", 1_790_000_000)

    done = workflow.run("list")

    assert done.stdout.splitlines() == [
        "ticket-7  limit  0 MB held  0 MB in swap  screen changed Sep 21, 2026, 2:13pm (UTC)"
        "  session limit  resets 4pm"
    ]


@pytest.mark.parametrize(("processors", "waits"), [(4, True), (8, False)])
def test_the_load_ceiling_scales_with_the_processors(
    workflow: Workflow, processors: int, waits: bool
) -> None:
    workflow.add_pull_request(7)
    workflow.fake("nproc", f"#!/bin/bash\necho {processors}\n")
    workflow.loadavg_file.write_text("1.00 10.00 1.00 1/100 1234\n")

    done = workflow.run("start", "worker", "7", env={"WORKFLOW_DEFER_START": "1"})

    assert done.returncode == (75 if waits else 0), done.stderr
    assert workflow.is_running("ticket-7") is not waits


def test_an_unreadable_load_does_not_hold_a_start(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.loadavg_file.unlink()

    done = workflow.run("start", "worker", "7", env={"WORKFLOW_DEFER_START": "1"})

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("ticket-7")


def test_the_load_is_said_with_its_ceiling(workflow: Workflow) -> None:
    workflow.loadavg_file.write_text("1.00 7.25 1.00 1/100 1234\n")

    done = workflow.run("load")

    assert done.returncode == 0, done.stderr
    assert (
        done.stdout == "load 7.25 over 5 minutes, ceiling 6 on 4 processors; above it starts wait\n"
    )


def test_an_unreadable_load_is_said(workflow: Workflow) -> None:
    workflow.loadavg_file.unlink()

    assert workflow.run("load").stdout == "load could not be read\n"


def test_a_start_first_removes_what_is_finished(workflow: Workflow) -> None:
    finished = workflow.add_worktree(3, state="MERGED")
    workflow.add_pull_request(7)

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert not finished.exists()
    assert workflow.is_running("ticket-7")


@pytest.mark.parametrize(
    "arguments",
    [
        ("start", "worker", "7a"),
        ("start", "worker", ""),
        ("start", "worker", "-7"),
        ("start", "worker"),
        ("start", "builder", "7"),
        ("start",),
        (),
        ("launch", "worker", "7"),
    ],
)
def test_a_start_that_is_not_a_kind_and_a_number_is_rejected(
    workflow: Workflow, arguments: tuple[str, ...]
) -> None:
    workflow.add_pull_request(7)

    done = workflow.run(*arguments)

    assert done.returncode != 0
    assert "usage" in done.stderr.lower()
    assert workflow.calls() == []


def test_marks_left_by_an_earlier_session_of_the_same_name_are_removed(
    workflow: Workflow,
) -> None:
    worktree = workflow.add_worktree(7)
    notes = worktree / ".local" / "workflow"
    notes.mkdir(parents=True)
    for mark in ("idle", "waiting", "pushed"):
        (notes / f"ticket-7.{mark}").touch()
    (notes / "audit-7.pushed").touch()
    (notes / "ticket-7.url").write_text("https://claude.ai/code/session_old\n")
    (notes / "ticket-7.limits").write_text("memory.max max, memory.swap.max max\n")

    workflow.run("start", "worker", "7")

    assert sorted(path.name for path in notes.iterdir()) == [
        "audit-7.pushed",
        "ticket-7.limits",
        "ticket-7.url",
    ]
    assert (notes / "ticket-7.url").read_text() == SESSION_LINK + "\n"
    # Written again by this session's own scope as it started.
    assert (notes / "ticket-7.limits").read_text() == "in place\n"


def test_a_new_worktree_starts_at_the_head_of_the_pull_request_not_at_a_stale_local_branch(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)
    workflow.git("branch", workflow.branch(7), "main")
    head = workflow.push_from_elsewhere(7)

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert workflow.git("rev-parse", "HEAD", cwd=workflow.worktree(7)) == head


def test_a_local_branch_with_commits_of_its_own_is_not_moved(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.git("branch", workflow.branch(7), "main")
    workflow.git("worktree", "add", "--quiet", str(workflow.root / "scratch"), workflow.branch(7))
    workflow.git(
        "commit", "--quiet", "--allow-empty", "-m", "fix: local only", cwd=workflow.root / "scratch"
    )
    local = workflow.git("rev-parse", workflow.branch(7))
    workflow.git("worktree", "remove", str(workflow.root / "scratch"))
    workflow.push_from_elsewhere(7)

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert workflow.git("rev-parse", "HEAD", cwd=workflow.worktree(7)) == local
    assert "has commits that are not on GitHub" in done.stderr


def test_a_branch_that_is_not_on_the_remote_is_refused(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.git("push", "--quiet", "origin", "--delete", workflow.branch(7))

    done = workflow.run("start", "worker", "7")

    assert done.returncode != 0
    assert f"cannot fetch {workflow.branch(7)} from origin" in done.stderr
    assert not workflow.worktree(7).exists()
    assert not workflow.is_running("ticket-7")


def test_a_plain_folder_where_the_worktree_belongs_is_refused(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.worktree(7).mkdir(parents=True)

    done = workflow.run("start", "worker", "7")

    assert done.returncode != 0
    assert "exists and is not a worktree" in done.stderr
    assert not workflow.is_running("ticket-7")


def test_a_worktree_whose_folder_was_deleted_by_hand_is_made_again(workflow: Workflow) -> None:
    worktree = workflow.add_worktree(7)
    shutil.rmtree(worktree)

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert (worktree / "scripts" / "workflow" / "session").is_file()
    assert workflow.is_running("ticket-7")


def test_a_start_is_not_delayed_where_memory_cannot_be_measured(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.pressure_file.unlink()
    workflow.swaps_file.unlink()

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert workflow.calls("sleep") == []


@pytest.mark.parametrize(
    "arguments",
    [
        ("start", "worker", "7", "8"),
        ("start", "audit", "7", "high", "sonnet"),
        ("start", "worker", "7", "fast"),
        ("start", "worker", "7", "slow"),
        ("start", "worker", "7", "higher"),
        ("start", "worker", "7", "high", "xopus"),
        ("start", "worker", "7", "high", "sonnets"),
        ("start", "worker", "7", "sonnet"),
        ("start", "worker", "7", "high", "haiku"),
        ("start", "worker", "7", "high", "high"),
        ("start", "worker", "7", "high", "opus", "now"),
        ("start", "worker", "7", "", "opus"),
        ("list", "ticket-7"),
        ("cleanup", "ticket-7"),
        ("stop", "ticket-7", "audit-7"),
        ("squeeze",),
        ("protect",),
        ("unprotect", "ticket-7", "now"),
    ],
)
def test_too_many_or_too_few_words_are_rejected(
    workflow: Workflow, arguments: tuple[str, ...]
) -> None:
    workflow.running("ticket-7")

    done = workflow.run(*arguments)

    assert done.returncode != 0
    assert "usage" in done.stderr.lower()
    assert workflow.calls() == []
    assert workflow.is_running("ticket-7")


def test_the_folder_of_tmux_sockets_reaches_the_session_only_when_the_caller_has_one(
    workflow: Workflow,
) -> None:
    """Otherwise the new server would listen where `list` and `stop` do not look."""
    workflow.add_pull_request(7)
    workflow.add_pull_request(8)
    elsewhere = str(workflow.root / "sockets")
    del workflow.env["TMUX_TMPDIR"]

    workflow.run("start", "worker", "7")
    workflow.run("start", "worker", "8", env={"TMUX_TMPDIR": elsewhere})

    assert "TMUX_TMPDIR" not in _session_environment(workflow, "ticket-7")
    assert _session_environment(workflow, "ticket-8")["TMUX_TMPDIR"] == elsewhere


@pytest.mark.parametrize("kind", ["worker", "audit"])
def test_a_second_start_for_the_same_pull_request_is_refused_while_the_first_prepares(
    workflow: Workflow, kind: str
) -> None:
    """Preparing a worktree takes minutes; both starts would pass the check for a session."""
    workflow.add_pull_request(7)
    lock = workflow.repo / ".local" / "workflow" / "start-7.lock"
    lock.parent.mkdir(parents=True)
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)

        done = workflow.run("start", kind, "7")

    assert done.returncode != 0
    assert "another start for pull request 7 is under way" in done.stderr
    assert workflow.calls("worktree-setup") == []
    assert not workflow.is_running("ticket-7")
    assert not workflow.is_running("audit-7")


def test_a_start_for_another_pull_request_is_not_held_up(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.add_pull_request(8)
    lock = workflow.repo / ".local" / "workflow" / "start-7.lock"
    lock.parent.mkdir(parents=True)
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)

        done = workflow.run("start", "worker", "8")

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("ticket-8")


@pytest.mark.parametrize("kind", ["worker", "audit", "review"])
def test_every_session_runs_in_a_scope_of_its_own_with_memory_limits(
    workflow: Workflow, kind: str
) -> None:
    """A runaway test run is killed inside its own session; the others go on."""
    workflow.add_pull_request(7)

    done = workflow.run("start", kind, "7")

    assert done.returncode == 0, done.stderr
    name = {"worker": "ticket-7", "audit": "audit-7", "review": "review-7"}[kind]
    arguments = (workflow.state / "args" / name).read_text().splitlines()
    assert in_scope(arguments, name)[-1].startswith("claude --effort ")


def test_the_memory_limits_can_be_set_for_a_test(workflow: Workflow) -> None:
    workflow.add_pull_request(7)

    workflow.run(
        "start",
        "worker",
        "7",
        env={"WORKFLOW_SESSION_MEMORY_MAX": "64M", "WORKFLOW_SESSION_SWAP_MAX": "0"},
    )

    arguments = (workflow.state / "args" / "ticket-7").read_text().splitlines()
    assert in_scope(arguments, "ticket-7", "64M", "0")[-1].startswith("claude --effort ")


_ANALYST = "analyst-day-2026-10-24"
_ANALYSIS_RULES = "by the section Analyse the workflow of ../../../scripts/workflow/RULES.md"


def _workflow_rules_section(title: str) -> str:
    root = Path(__file__).resolve().parents[2]
    rules = (root / "scripts/workflow/RULES.md").read_text()
    return " ".join(rules.split(f"\n## {title}\n", 1)[1].split("\n## ", 1)[0].split())


def test_an_analyst_reads_declined_proposals_and_names_new_evidence_to_reopen_one() -> None:
    rules = _workflow_rules_section("Analyse the workflow")
    reading = rules.split("2. ", 1)[1].split("3. ", 1)[0]
    proposals = rules.split("4. ", 1)[1].split("5. ", 1)[0]

    assert "earlier analyses" in reading
    assert "`.local/analyses/declined-proposals.md` in the main checkout" in reading
    assert "does not propose a declined change again unless" in proposals
    assert "cites new evidence that meets the entry's reopening condition" in proposals
    assert "says which evidence meets which condition" in proposals


def test_the_orchestrator_records_each_declined_analysis_proposal() -> None:
    rules = _workflow_rules_section("For the orchestrator session")
    analysis = rules.split("- When a check-in carries an analysis", 1)[1].split("- When a hunt", 1)[0]

    assert "records each declined proposal" in analysis
    assert "`.local/analyses/declined-proposals.md` of the main checkout" in analysis
    assert "its first line, the reports that made it, the reason" in analysis
    assert "what new evidence would reopen it" in analysis


def test_an_analyst_saves_each_cited_github_record_without_reconstructing_it() -> None:
    rules = _workflow_rules_section("Analyse the workflow")
    reading = rules.split("2. ", 1)[1].split("3. ", 1)[0]

    assert "every GitHub record it cites as evidence for a gap or proposal" in reading
    assert "a check run, a workflow run, a pull request or a review" in reading
    assert "exactly as `gh api` returned it" in reading
    assert "in its report folder as `evidence/<kind>-<id>.json`" in reading
    assert "`check-run`, `workflow-run`, `pull-request` or `review`" in reading
    assert "names that file beside the claim in `report.md`" in reading
    assert "does not reconstruct or omit fields" in reading
    assert "saves no uncited records" in reading
    assert "The one thing it writes is its report folder" in rules


def test_an_analyst_checks_its_evidence_files_before_publishing() -> None:
    publishing = _workflow_rules_section("Analyse the workflow").split("6. ", 1)[1]

    assert "Before publishing" in publishing
    assert (
        "every claim citing a GitHub record names the record's saved evidence file in its"
        " report folder"
    ) in publishing


def test_an_analysis_ticket_requires_a_fixture_from_the_saved_evidence() -> None:
    rules = _workflow_rules_section("For the orchestrator session")
    tickets = rules.split("- When a check-in carries an analysis", 1)[1].split("- When a hunt", 1)[0]

    assert "Each ticket names the saved evidence files for the proposal" in tickets
    assert "requires the worker's test for the fix to load a copy of each record" in tickets
    assert "as a test fixture, with nothing private in it" in tickets
    assert "in addition to any hand-written case" in tickets


def _claude_words(workflow: Workflow, name: str) -> list[str]:
    """The words Claude is given, as the shell `tmux` runs the command through reads them."""
    command = _session_arguments(workflow, name)[-1]
    read = subprocess.run(
        ["bash", "-c", f'claude() {{ printf "%s\\n" "$@"; }}\n{command}'],
        capture_output=True,
        text=True,
        check=True,
    )
    assert read.stderr == ""
    return read.stdout.splitlines()


@pytest.mark.parametrize("layout", ["bundled", "installed", "installed with spaces"])
def test_an_analyst_s_sentence_names_the_file_that_holds_its_rules(
    workflow: Workflow, layout: str
) -> None:
    if layout != "bundled":
        home = install_shipline(workflow)
        if layout == "installed with spaces":
            workflow.home = home.rename(home.with_name("installed tool"))
    (workflow.repo / "AGENTS.md").write_text("# Repository rules\n")
    workflow.git("add", "AGENTS.md")
    workflow.git("commit", "--quiet", "-m", "chore: repository rules")
    workflow.git("push", "--quiet", "origin", "main")

    done = workflow.run("start", "analyst", "day-2026-10-24")

    assert done.returncode == 0, done.stderr
    worktree = workflow.analyst_worktree("day-2026-10-24")
    assert "Analyse the workflow" not in (worktree / "AGENTS.md").read_text()
    sentence = _claude_words(workflow, _ANALYST)[-1]
    prefix = (
        f"Analyse the workflow over the last day, as {_ANALYST}, "
        "by the section Analyse the workflow of "
    )
    assert sentence.startswith(prefix)
    assert not any(character in sentence for character in "\"'$`\\\r\n")
    rules_file = worktree / sentence.removeprefix(prefix)
    assert rules_file.is_file(), sentence
    assert rules_file.resolve() == workflow.script.with_name("RULES.md").resolve()
    assert "\n## Analyse the workflow\n" in rules_file.read_text()


@pytest.mark.parametrize("character", ["\"", "'", "$", "`", "\\", "\n", "\r"])
def test_an_analyst_refuses_a_rules_path_its_sentence_cannot_hold(
    workflow: Workflow, character: str
) -> None:
    home = install_shipline(workflow)
    workflow.home = home.rename(home.with_name(f"installed{character}tool"))

    done = workflow.run("start", "analyst", "day-2026-10-24")

    assert done.returncode != 0
    assert "the path to the analyst rules contains characters its sentence cannot hold" in done.stderr
    assert not workflow.analyst_worktree("day-2026-10-24").exists()
    assert not workflow.analysis_report("day-2026-10-24").exists()
    assert not workflow.calls(f"tmux {_ANALYST} new-session")


@pytest.mark.parametrize(
    ("days", "span"),
    [((), "the last day"), (("1",), "the last day"), (("7",), "the last 7 days")],
    ids=["one day by default", "one day", "a week"],
)
def test_an_analyst_is_an_opus_session_at_medium_effort_told_to_analyse_the_workflow(
    workflow: Workflow, days: tuple[str, ...], span: str
) -> None:
    done = workflow.run("start", "analyst", "day-2026-10-24", *days)

    assert done.returncode == 0, done.stderr
    report = workflow.analysis_report("day-2026-10-24")
    worktree = workflow.analyst_worktree("day-2026-10-24")
    assert _session_arguments(workflow, _ANALYST)[:9] == [
        "-d",
        "-x",
        "200",
        "-y",
        "50",
        "-s",
        _ANALYST,
        "-c",
        str(worktree),
    ]
    assert _claude_words(workflow, _ANALYST) == [
        "--effort",
        "medium",
        "--model",
        "opus",
        "--add-dir",
        str(workflow.repo / ".local" / "analyses"),
        "--add-dir",
        str(workflow.repo / ".local" / "workflow"),
        "--add-dir",
        str(workflow.root / "home" / ".local" / "state" / "workflow"),
        "--remote-control",
        _ANALYST,
        f"Analyse the workflow over {span}, as {_ANALYST}, {_ANALYSIS_RULES}",
    ]
    assert _session_environment(workflow, _ANALYST)["WORKFLOW_ANALYSIS_REPORT"] == str(report)
    assert _session_environment(workflow, _ANALYST)["WORKFLOW_SESSION"] == _ANALYST
    assert report.is_dir()
    assert (worktree / ".local" / "workflow" / f"{_ANALYST}.url").read_text() == (
        SESSION_LINK + "\n"
    )
    assert (worktree / ".local" / "workflow" / f"{_ANALYST}.started").exists()
    assert f"{_ANALYST} started: {SESSION_LINK}" in done.stdout


def test_an_analyst_works_in_a_copy_of_main_on_no_branch_and_sets_nothing_up(
    workflow: Workflow,
) -> None:
    """It reads and writes its report: nothing in its worktree is tested or pushed."""
    done = workflow.run("start", "analyst", "day-2026-10-24")

    assert done.returncode == 0, done.stderr
    worktree = workflow.analyst_worktree("day-2026-10-24")
    assert workflow.git("rev-parse", "HEAD", cwd=worktree) == workflow.git("rev-parse", "main")
    assert workflow.git("rev-parse", "--abbrev-ref", "HEAD", cwd=worktree) == "HEAD"
    assert workflow.calls("worktree-setup") == []


def test_an_analysis_whose_report_folder_exists_is_not_started_again(workflow: Workflow) -> None:
    workflow.analysis_report("day-2026-10-24").mkdir(parents=True)

    done = workflow.run("start", "analyst", "day-2026-10-24")

    assert done.returncode != 0
    assert "has a report already" in done.stderr
    assert not workflow.is_running(_ANALYST)


def test_an_analyst_that_prints_no_link_is_stopped_and_leaves_no_report_folder(
    workflow: Workflow,
) -> None:
    workflow.screen("Do you trust the files in this folder?\n")

    done = workflow.run("start", "analyst", "day-2026-10-24")

    assert done.returncode != 0
    assert not workflow.is_running(_ANALYST)
    assert not workflow.analysis_report("day-2026-10-24").exists()


@pytest.mark.parametrize(
    "words",
    [
        ("analyst",),
        ("analyst", "Day_1"),
        ("analyst", "day-1", "8"),
        ("analyst", "day-1", "0"),
        ("analyst", "day-1", "week"),
        ("analyst", "day-1", "1", "opus"),
    ],
)
def test_an_analyst_start_with_wrong_words_is_rejected(
    workflow: Workflow, words: tuple[str, ...]
) -> None:
    done = workflow.run("start", *words)

    assert done.returncode == 2
    assert "session start analyst <name> [1-7]" in done.stderr
    assert workflow.calls("tmux") == []


def test_an_analyst_is_listed_stopped_and_its_worktree_removed_once_it_ended(
    workflow: Workflow,
) -> None:
    worktree = workflow.add_analyst("day-2026-10-24")
    workflow.running(_ANALYST)
    report = workflow.analysis_report("day-2026-10-24")
    (report / "report.md").write_text("# Analysis\n")

    listed = workflow.run("list")
    stopped = workflow.run("stop", _ANALYST)
    cleaned = workflow.run("cleanup", "hunts")

    assert listed.stdout.startswith(f"{_ANALYST}  busy  0 MB held")
    assert stopped.returncode == 0, stopped.stderr
    assert not workflow.is_running(_ANALYST)
    assert cleaned.returncode == 0, cleaned.stderr
    assert f"{_ANALYST}: removed, the analysis has ended; its report is in {report}" in (
        cleaned.stdout
    )
    assert not worktree.exists()
    assert (report / "report.md").read_text() == "# Analysis\n"


def test_a_running_analyst_keeps_its_worktree(workflow: Workflow) -> None:
    worktree = workflow.add_analyst("day-2026-10-24")
    workflow.running(_ANALYST)

    done = workflow.run("cleanup", "hunts")

    assert done.returncode == 0, done.stderr
    assert worktree.exists()


def test_an_analyst_is_never_sent_its_instruction_again(workflow: Workflow) -> None:
    """Its 40 minutes run on while the usage limit stops it."""
    workflow.add_analyst("day-2026-10-24")
    workflow.running(_ANALYST)

    done = workflow.run("resend", _ANALYST)

    assert done.returncode != 0
    assert "an analyst is not sent its instruction again" in done.stderr


def test_an_analyst_that_tmux_refuses_leaves_no_report_folder(workflow: Workflow) -> None:
    (workflow.state / f"refuse-launch-{_ANALYST}").touch()

    done = workflow.run("start", "analyst", "day-2026-10-24")

    assert done.returncode != 0
    assert f"{_ANALYST} could not be started" in done.stderr
    assert not workflow.analysis_report("day-2026-10-24").exists()


@pytest.mark.parametrize("reason", ["another start holds the lock", "the fetch fails"])
def test_an_analyst_start_refused_for_a_passing_reason_leaves_nothing_and_says_try_later(
    workflow: Workflow, reason: str
) -> None:
    """Exit 75, as a start deferred for memory: the tick tries the day's start again."""
    lock_path = workflow.repo / ".local" / "workflow" / "start-analyst.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        if reason == "another start holds the lock":
            fcntl.flock(lock, fcntl.LOCK_EX)
        else:
            workflow.fake(
                "git", '#!/bin/bash\n[[ $1 == fetch ]] && exit 128\nexec /usr/bin/git "$@"\n'
            )
        done = workflow.run("start", "analyst", "day-2026-10-24")

    assert done.returncode == 75, done.stderr
    assert not [call for call in workflow.calls("tmux") if " new-session " in call]
    assert not workflow.analysis_report("day-2026-10-24").exists()
    assert not workflow.analyst_worktree("day-2026-10-24").exists()


def test_a_prefixed_installation_names_the_session_on_the_machine_with_its_prefix(
    workflow: Workflow,
) -> None:
    workflow.prefixed()
    workflow.add_pull_request(7)

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("exampleapp-ticket-7")
    assert not workflow.is_running("ticket-7")
    assert session_arguments(workflow.state, "ticket-7", machine="exampleapp-ticket-7") == [
        "-d",
        "-x",
        "200",
        "-y",
        "50",
        "-s",
        "exampleapp-ticket-7",
        "-c",
        str(workflow.worktree(7)),
        f'claude --effort medium --remote-control exampleapp-ticket-7 "{_WORKER}"',
    ]
    # Inside, the session keeps its own name: its notes, hooks and worktree go by it.
    environment = _session_environment(workflow, "exampleapp-ticket-7")
    assert environment["WORKFLOW_SESSION"] == "ticket-7"


def test_a_prefixed_installation_lists_only_its_own_sessions(workflow: Workflow) -> None:
    workflow.prefixed()
    workflow.add_worktree(7)
    workflow.running("exampleapp-ticket-7")
    workflow.running("otherapp-ticket-8")
    workflow.running("audit-9")

    done = workflow.run("list")

    assert done.returncode == 0, done.stderr
    assert [line.split()[0] for line in done.stdout.splitlines()] == ["ticket-7"]


def test_an_installation_without_a_prefix_keeps_the_names_it_had(workflow: Workflow) -> None:
    workflow.add_pull_request(7)

    done = workflow.run("start", "worker", "7")

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("ticket-7")
    assert _session_environment(workflow, "ticket-7")["WORKFLOW_SESSION"] == "ticket-7"


@pytest.mark.parametrize("command", ["stop", "squeeze", "protect", "unprotect", "resend"])
def test_a_prefixed_installation_never_touches_a_session_of_another_repository(
    workflow: Workflow, command: str
) -> None:
    workflow.prefixed()
    workflow.add_worktree(7)
    workflow.running("otherapp-ticket-7")
    workflow.running("ticket-7")

    done = workflow.run(command, "ticket-7")

    assert "ticket-7 is not running" in done.stdout + done.stderr
    assert workflow.is_running("otherapp-ticket-7")
    assert workflow.is_running("ticket-7")
    assert [call for call in workflow.calls("tmux ") if "kill-server" in call] == []
    assert [call for call in workflow.calls("tmux ") if "send-keys" in call] == []


def test_a_prefixed_stop_ends_its_own_session_only(workflow: Workflow) -> None:
    workflow.prefixed()
    workflow.add_worktree(7)
    workflow.running("exampleapp-ticket-7")
    workflow.running("otherapp-ticket-7")

    done = workflow.run("stop", "ticket-7")

    assert done.returncode == 0, done.stderr
    assert not workflow.is_running("exampleapp-ticket-7")
    assert workflow.is_running("otherapp-ticket-7")


def test_a_session_of_another_repository_keeps_no_merged_worktree_of_this_one(
    workflow: Workflow,
) -> None:
    workflow.prefixed()
    worktree = workflow.add_worktree(7, state="MERGED")
    workflow.running("otherapp-ticket-7")

    done = workflow.run("cleanup")

    assert done.returncode == 0, done.stderr
    assert not worktree.exists()
    assert workflow.is_running("otherapp-ticket-7")


def test_an_installation_without_a_prefix_lists_no_prefixed_session_of_another(
    workflow: Workflow,
) -> None:
    workflow.add_worktree(7)
    workflow.running("ticket-7")
    workflow.running("exampleapp-ticket-8")
    workflow.running("exampleapp-codex-8")

    done = workflow.run("list")

    assert done.returncode == 0, done.stderr
    assert [line.split()[0] for line in done.stdout.splitlines()] == ["ticket-7"]


# Scripts that stop on errors never read a file with `$(<file)`.
#
# Under `set -e`, bash 5.2 ends the whole shell when `$(<file)` cannot open its file, even
# inside `if`, `[[ ]]` or before `||`, so no handler runs. CI's bash does not do this, so only a
# check of the text guards it there: such a script reads with `cat` instead. Without `set -e`, a
# missing file only gives an empty value.
_READ_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "workflow"
# `$(<file)`, or its backtick form.
_READ = re.compile(r"\$\(\s*<|`\s*<")
# A `read` from a file that ends an `a || read <file` list: a file with no trailing newline makes
# `read` fail, and the last command of a list ends a `set -e` shell.
_LAST_READ = re.compile(r"\|\|\s*read\b[^|]*<[^<|]*$")
# `set -e`, `-e` among other flags, or `set -o errexit`, or `-e` on the shebang line.
_ERREXIT = re.compile(r"^\s*set\s+(-[a-zA-Z]*e|.*-o\s+errexit)|\A#!.*bash.*\s-[a-zA-Z]*e", re.MULTILINE)


def _bash_scripts() -> list[Path]:
    return [
        path
        for path in sorted(_READ_SCRIPTS.iterdir())
        if path.is_file() and path.read_bytes()[:64].startswith(b"#!") and b"bash" in path.read_bytes()[:64]
    ]


# A library sourced by name from the script's folder: `source "$here/name"`.
_SOURCED = re.compile(r"^\s*(?:source|\.)\s+.*/([\w.-]+)\"?\s*$", re.MULTILINE)


def _stopping_scripts() -> list[Path]:
    """Scripts that stop on errors, with the libraries they source, which run the same way."""
    found: dict[str, Path] = {}
    pending = [path for path in _bash_scripts() if _ERREXIT.search(path.read_text())]
    while pending:
        path = pending.pop()
        if path.name in found:
            continue
        found[path.name] = path
        pending += [
            _READ_SCRIPTS / name
            for name in _SOURCED.findall(path.read_text())
            if (_READ_SCRIPTS / name).is_file()
        ]
    return sorted(found.values())


def _code_lines(path: Path) -> list[tuple[int, str]]:
    return [
        (number, line)
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if not line.lstrip().startswith("#")
    ]


def test_scripts_that_stop_on_errors_never_use_the_builtin_file_read() -> None:
    scripts = _stopping_scripts()
    assert {"session", "step_errors", "input-box"} <= {path.name for path in scripts}
    found = [
        f"{path.name}:{number}: {line.strip()}"
        for path in scripts
        for number, line in _code_lines(path)
        if _READ.search(line)
    ]
    assert found == []


def test_scripts_that_stop_on_errors_never_end_a_list_with_a_file_read() -> None:
    found = [
        f"{path.name}:{number}: {line.strip()}"
        for path in _stopping_scripts()
        for number, line in _code_lines(path)
        if _LAST_READ.search(line)
    ]
    assert found == []


def test_the_check_knows_each_way_to_stop_on_errors() -> None:
    for text in ["#!/usr/bin/env bash\nset -euo pipefail\n", "#!/bin/bash\n  set -o errexit\n", "#!/bin/bash -e\n", "set -Eeuo pipefail\n", "set -o pipefail -o errexit\n"]:
        assert _ERREXIT.search(text), text
    for text in ["#!/usr/bin/env bash\nset -uo pipefail\n", "#!/bin/bash\necho set -e\n"]:
        assert not _ERREXIT.search(text), text


def test_the_checks_know_each_form_of_read() -> None:
    assert _READ.search('x=`<"$f"`')
    assert _READ.search('x=$( <"$f")')
    assert _LAST_READ.search('  [[ ! -r $f ]] || read -r x <"$f"')
    assert not _LAST_READ.search('  [[ ! -r $f ]] || read -r x <"$f" || true')
    assert not _LAST_READ.search('  read -r x <<<"$text" || true')


# Every command `session` takes is named in its usage and in its header, internal ones too.


def _session_commands(text: str) -> set[str]:
    lines = text.splitlines()
    start = lines.index("case ${1:-} in")
    end = next(index for index in range(start, len(lines)) if lines[index] == "esac")
    commands: set[str] = set()
    for line in lines[start + 1:end]:
        # Every arm at the case's own depth names commands, or is the catch-all.
        if not line.startswith("  ") or line.startswith("   ") or line.lstrip().startswith(("#", ";;")):
            continue
        arm = line.strip()
        if arm.startswith("*)"):
            continue
        assert re.fullmatch(r"[a-z][a-z-]*( \| [a-z][a-z-]*)*\)", arm), arm
        commands.update(word.strip() for word in arm[:-1].split("|"))
    return commands


def test_every_session_command_is_in_the_usage_and_the_header() -> None:
    text = (_READ_SCRIPTS / "session").read_text()
    commands = _session_commands(text)
    assert {"start", "room", "check-worker-start", "codex-worker-occupancy"} <= commands
    usage = text.split("usage: session ", 1)[1].split("\nEOF\n", 1)[0]
    header = text.split("\n\n", 1)[0]
    for command in sorted(commands):
        named = re.compile(rf"session (?:[a-z-]+\|)*{re.escape(command)}(?=[\s|<\[]|$)", re.M)
        assert named.search("session " + usage), f"usage does not name {command}"
        assert named.search(header), f"the header does not name {command}"
