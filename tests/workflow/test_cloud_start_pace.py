"""A start that goes to the cloud is paced by the cloud's room, not by the machine's: it waits
for no memory or load ceiling and for no 5-minute gap, only for room in the cloud and for the
usage window, and one tick may make several."""

import fcntl
import json
import shlex
import shutil
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import pytest
from workflow_harness import Workflow
from workflow.test_ticket_starts import (
    _draft,
    _labelled,
    _model,
    _notes,
    _room_since,
    _start_now,
    _tick,
    _told,
)
from workflow.test_session_memory import _scope_check
from workflow.test_usage import _ANSWER, _answering, _credentials, _usage_answer
from workflow.test_wake import _at

_URL = "https://claude.ai/code/session_01Cloud?from=cli&m=0"
_OVERLOADED = "6.50 6.40 6.30 1/100 1234\n"


@pytest.fixture(autouse=True)
def _known_usage(workflow: Workflow) -> None:
    _credentials(workflow)
    _answering(workflow, json.dumps(_ANSWER))


def _settings(workflow: Workflow, **settings: object) -> None:
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), **settings}))


def _ticket(
    workflow: Workflow, number: int, path: str, *, labels: tuple[str, ...] = ()
) -> None:
    """A draft whose description names its files, so no model call is needed. Without
    `backend`, Codex's screen check finds screen work in it."""
    body = f"Change TICKET-{number}.\n\n## Files\n\n{path}\n"
    _draft(workflow, number, path, labels=labels, body=body)


def _backend(workflow: Workflow, number: int, path: str) -> None:
    """A draft with no screen work: Codex's screen check lets it go to Codex or the cloud."""
    body = f"Change TICKET-{number} in the backend scripts.\n\n## Files\n\n{path}\n"
    _draft(workflow, number, path, body=body)


def _pick(workflow: Workflow, moment: int, program: str, codex_running: int = 0) -> str:
    """One pick, as the tick runs it, without the tick's other starts. What it printed."""
    snapshot = workflow.root / "snapshot.json"
    scripts = workflow.script.parent
    printed = ""
    for arguments in (
        ["tick_snapshot.py", "create", str(snapshot)],
        [
            "ticket_starts.py",
            "pick",
            str(workflow.repo),
            str(snapshot),
            program,
            str(codex_running),
        ],
    ):
        done = subprocess.run(
            [sys.executable, "-B", str(scripts / arguments[0]), *arguments[1:]],
            cwd=workflow.repo,
            env={**workflow.env, "WORKFLOW_NOW": str(moment)},
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        printed += done.stdout
    return printed


def _in_flight(workflow: Workflow, number: int, moment: int) -> None:
    """A cloud worker of a labelled draft that has not finished: it takes one place."""
    _ticket(workflow, number, f"elsewhere-{number}", labels=("workflow",))
    (_notes(workflow) / f"cloud-{number}").write_text(
        json.dumps(
            {
                "url": _URL,
                "started_at": moment - 3600,
                "status": "working",
                "last_comment_id": 0,
                "last_comment_at": None,
                "life_at": moment - 3500,
            }
        )
        + "\n"
    )


def _machine_start(workflow: Workflow) -> Path:
    return workflow.root / "home" / ".local" / "state" / "workflow" / "last-start"


# Several cloud starts in one tick.


def test_one_pick_starts_several_cloud_tickets_in_order(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    _ticket(workflow, 8, "src")
    _ticket(workflow, 9, "docs", labels=("priority:+high",))
    moment = _start_now()

    printed = _pick(workflow, moment, "auto")

    # Screen work under `auto` goes to the cloud while it has room: priority, then the older.
    assert _labelled(workflow) == ["9", "7", "8"]
    assert _told(workflow) == [
        "started 3 in the cloud: 9 (priority high), 7 (priority medium), 8 (priority medium)"
    ]
    assert "started 3 in the cloud" in printed
    # A cloud start is no start on the machine: the next local start does not wait for it.
    assert not (_notes(workflow) / "last-start").exists()
    assert not _machine_start(workflow).exists()


def test_cloud_starts_a_tick_are_at_most_the_setting(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, cloud_starts_per_tick=2)
    for number, answer in ((7, "web"), (8, "src"), (9, "docs")):
        _ticket(workflow, number, answer)
    moment = _start_now()

    printed = _pick(workflow, moment, "auto")

    assert _labelled(workflow) == ["7", "8"]
    assert _told(workflow) == [
        "started 2 in the cloud: 7 (priority medium), 8 (priority medium)",
        "9 waits: the cloud (2 cloud starts a tick at most)",
    ]
    assert "9 waits: 2 cloud starts a tick at most" in printed


def test_the_default_is_six_cloud_starts_a_tick(workflow: Workflow) -> None:
    _model(workflow)
    for number in range(7, 15):
        _ticket(workflow, number, f"folder-{number}")
    moment = _start_now()

    _pick(workflow, moment, "auto")

    assert _labelled(workflow) == [str(number) for number in range(7, 13)]
    assert "13 waits: the cloud (6 cloud starts a tick at most)" in _told(workflow)


def test_tickets_started_in_the_same_pick_hold_the_files_they_share(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 7, "src")
    _ticket(workflow, 8, "src/app.py")
    _ticket(workflow, 9, "web")
    moment = _start_now()

    _pick(workflow, moment, "auto")

    assert _labelled(workflow) == ["7", "9"]
    assert _told(workflow) == [
        "started 2 in the cloud: 7 (priority medium), 9 (priority medium)",
        "8 waits: shares src/app.py with 7",
    ]


def test_tickets_started_in_the_same_pick_hold_their_hot_paths(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, hot_paths=["web/src/pages/**"])
    _ticket(workflow, 7, "web/src/pages/menu/a.tsx")
    _ticket(workflow, 8, "web/src/pages/settings/b.tsx")
    moment = _start_now()

    _pick(workflow, moment, "auto")

    assert _labelled(workflow) == ["7"]
    assert "8 waits: hot path web/src/pages/** with 7" in _told(workflow)


def test_share_limit_counts_tickets_started_in_the_same_pick(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, share_limit=3)
    _ticket(workflow, 5, "src/app.py", labels=("workflow",))
    for number in (7, 8, 9):
        _ticket(workflow, number, "src/app.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == ["7", "8"]
    line = "9 waits: shares src/app.py with 5, 7, 8"
    assert json.loads((_notes(workflow) / "start-status.json").read_text())["9"] == line
    assert line in _told(workflow)


def test_share_limit_counts_each_holder_once_and_each_path_separately(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, share_limit=2)
    _ticket(workflow, 4, "src\nsrc/b.py", labels=("workflow",))
    _ticket(workflow, 5, "docs/a.md", labels=("workflow",))
    _ticket(workflow, 7, "src/a.py\ndocs")
    _ticket(workflow, 8, "src")
    _ticket(workflow, 9, "src/b.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == ["7", "9"]
    assert "8 waits: shares src/a.py with 4, 7" in _told(workflow)


def test_a_hot_path_keeps_its_limit_when_other_files_can_be_shared(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, share_limit=3, hot_paths=["web/src/pages/**"])
    _ticket(workflow, 5, "web/src/pages/a.tsx", labels=("workflow",))
    _ticket(workflow, 6, "src/app.py", labels=("workflow",))
    _ticket(workflow, 7, "web/src/pages/b.tsx")
    _ticket(workflow, 8, "src/app.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == ["8"]
    assert "7 waits: hot path web/src/pages/** with 5" in _told(workflow)


def test_a_folder_holds_a_hot_file_named_by_another_ticket(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, share_limit=3, hot_paths=["web/*.tsx"])
    _ticket(workflow, 5, "web", labels=("workflow",))
    _ticket(workflow, 7, "web/new.tsx")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == []
    assert "7 waits: hot path web/*.tsx with 5" in _told(workflow)


@pytest.mark.parametrize("hot_paths", [[], ["src/**"]], ids=["ordinary", "hot"])
def test_a_blocker_bypasses_file_limits_and_then_counts_as_a_holder(
    workflow: Workflow, hot_paths: list[str],
) -> None:
    _model(workflow)
    _settings(workflow, hot_paths=hot_paths)
    _ticket(workflow, 5, "src/app.py", labels=("workflow",))
    _ticket(workflow, 7, "src/app.py", labels=("priority:+blocker",))
    _ticket(workflow, 8, "src/app.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == ["7"]
    reason = "hot path src/**" if hot_paths else "shares src/app.py"
    assert f"8 waits: {reason} with 5, 7" in _told(workflow)


def test_a_start_plan_line_holds_a_cloud_start(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    _ticket(workflow, 8, "src")
    (_notes(workflow) / "start-plan").write_text("hold 7\n")
    moment = _start_now()

    _pick(workflow, moment, "auto")

    assert _labelled(workflow) == ["8"]
    assert "7 waits: hold 7 in start-plan" in _told(workflow)


# Room running out.


def test_under_cloud_the_starts_stop_where_the_room_runs_out(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, cloud_sessions=2)
    moment = _start_now()
    _in_flight(workflow, 5, moment)
    for number, answer in ((7, "web"), (8, "src"), (9, "docs")):
        _backend(workflow, number, answer)

    printed = _pick(workflow, moment, "cloud")

    assert _labelled(workflow) == ["7"]
    assert _told(workflow) == [
        "started 1 in the cloud: 7 (priority medium)",
        "8 waits: the cloud (no room in the cloud)",
    ]
    assert (
        "8 waits: no room in the cloud (1 in flight, 1 started by this pick, ceiling 2)"
        in printed
    )


def test_under_auto_a_full_cloud_sends_the_next_ticket_to_the_machine(
    workflow: Workflow,
) -> None:
    """The cloud full, screen work goes to local Claude: the machine's pacing holds it."""
    _model(workflow)
    _settings(workflow, cloud_sessions=2)
    moment = _start_now()
    _in_flight(workflow, 5, moment)
    _ticket(workflow, 7, "web")
    _ticket(workflow, 8, "src")
    _ticket(workflow, 9, "docs")
    workflow.loadavg_file.write_text(_OVERLOADED)

    printed = _pick(workflow, moment, "auto")

    assert _labelled(workflow) == ["7"]
    assert "8 waits: memory or load is over the ceilings" in printed
    assert _told(workflow) == [
        "started 1 in the cloud: 7 (priority medium)",
        "8 waits: the machine (a start needs 10 minutes of room, 5 minutes since the last start "
        "and the usage window)",
    ]


def test_no_room_in_the_cloud_starts_nothing_there(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, cloud_sessions=1)
    moment = _start_now()
    _in_flight(workflow, 5, moment)
    _backend(workflow, 7, "web")

    _pick(workflow, moment, "cloud")

    assert _labelled(workflow) == []
    assert _told(workflow) == ["7 waits: the cloud (no room in the cloud)"]


# The machine's pacing holds no cloud start, and still holds a local one.


@pytest.mark.parametrize("held", ["load", "gap", "minutes"])
def test_the_machine_holds_no_cloud_start(workflow: Workflow, held: str) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    moment = _start_now()
    if held == "load":
        _room_since(workflow, moment)
        workflow.loadavg_file.write_text(_OVERLOADED)
    elif held == "gap":
        _room_since(workflow, moment)
        (_notes(workflow) / "last-start").write_text(f"{moment - 60}\n")
    # "minutes": no earlier look found room.

    _pick(workflow, moment, "auto")

    assert _labelled(workflow) == ["7"]


def test_under_cloud_a_ticket_with_screen_work_keeps_the_machine_pacing(
    workflow: Workflow,
) -> None:
    """Under `cloud`, screen work stays with local Claude: the machine holds it, and a ticket
    after it that goes to the cloud starts all the same."""
    _model(workflow)
    _ticket(workflow, 7, "web")
    _backend(workflow, 8, "scripts")
    moment = _start_now()
    _room_since(workflow, moment)
    (_notes(workflow) / "last-start").write_text(f"{moment - 60}\n")

    printed = _pick(workflow, moment, "cloud")

    assert _labelled(workflow) == ["8"]
    assert "7 waits: a session started in the last 5 minutes" in printed
    assert "started 1 in the cloud: 8 (priority medium)" in _told(workflow)


def test_under_auto_codex_work_ignores_the_machine_load(workflow: Workflow) -> None:
    _model(workflow)
    _backend(workflow, 7, "scripts")
    moment = _start_now()
    _room_since(workflow, moment)
    workflow.loadavg_file.write_text(_OVERLOADED)

    printed = _pick(workflow, moment, "auto")

    assert _labelled(workflow) == ["7"]
    assert "started 7" in printed


def test_under_auto_codex_work_goes_to_the_cloud_once_codex_is_full(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, codex_workers=1)
    _backend(workflow, 7, "scripts")
    moment = _start_now()
    workflow.loadavg_file.write_text(_OVERLOADED)

    _pick(workflow, moment, "auto", codex_running=1)

    assert _labelled(workflow) == ["7"]


def test_one_local_start_a_pick_beside_the_cloud_starts(workflow: Workflow) -> None:
    """A local start keeps today's pace: one a pick, and it is noted as the last start."""
    _model(workflow)
    _ticket(workflow, 7, "web")
    _ticket(workflow, 8, "src")
    _backend(workflow, 9, "scripts")
    _backend(workflow, 10, "docs")
    moment = _start_now()
    _room_since(workflow, moment)

    _pick(workflow, moment, "cloud")

    # 7 and 8 are screen work for local Claude, 9 and 10 go to the cloud.
    assert _labelled(workflow) == ["7", "9", "10"]
    assert _told(workflow) == [
        "started 7 (priority medium)",
        "started 2 in the cloud: 9 (priority medium), 10 (priority medium)",
    ]
    assert (_notes(workflow) / "last-start").read_text().split() == [str(moment)]


def test_the_usage_window_holds_a_cloud_start(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    moment = _start_now()
    workflow.usage(90, time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(moment + 7200)))

    printed = _pick(workflow, moment, "auto")

    # Under `auto` the usage switch (#125) takes the usage window's place: at 90% Claude is
    # tight, and its screen work waits for it rather than going to the cloud.
    assert _labelled(workflow) == []
    assert "7 waits: its screen work waits for Claude, whose usage is tight" in printed
    assert _told(workflow) == ["7 waits: its screen work waits for Claude, whose usage is tight"]


def test_a_cloud_wait_is_told_once_until_it_changes(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, cloud_sessions=1)
    moment = _start_now()
    _in_flight(workflow, 5, moment)
    _backend(workflow, 7, "web")

    for later in (moment, moment + 180, moment + 360):
        _pick(workflow, later, "cloud")

    assert _told(workflow) == ["7 waits: the cloud (no room in the cloud)"]


# The tick.


def test_a_machine_over_its_load_ceiling_still_starts_a_cloud_worker(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    moment = _start_now()
    workflow.loadavg_file.write_text(_OVERLOADED)
    env = {"WORKFLOW_WORKER_PROGRAM": "auto"}

    done = workflow.run_script("tick", env={**env, "WORKFLOW_NOW": str(moment)})
    assert done.returncode == 0, done.stdout + done.stderr
    assert _labelled(workflow) == ["7"]

    done = workflow.run_script("tick", env={**env, "WORKFLOW_NOW": str(moment + 180)})
    assert done.returncode == 0, done.stdout + done.stderr
    record = json.loads((_notes(workflow) / "cloud-7").read_text())
    assert record["url"] == _URL
    assert not workflow.is_running("ticket-7")


def test_a_tick_passes_its_program_and_codex_workers_to_the_pick(workflow: Workflow) -> None:
    """Under `cloud` the tick's pick starts a ticket with no screen work on an overloaded
    machine, and still holds one with screen work."""
    _model(workflow)
    _ticket(workflow, 7, "web")
    _backend(workflow, 8, "scripts")
    moment = _start_now()
    _room_since(workflow, moment)
    workflow.loadavg_file.write_text(_OVERLOADED)

    done = workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": "cloud", "WORKFLOW_NOW": str(moment)}
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert _labelled(workflow) == ["8"]
    assert "7 waits: memory or load is over the ceilings" in done.stdout


def test_a_default_tick_keeps_one_start_and_the_machine_pacing(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    _ticket(workflow, 8, "src")
    moment = _start_now()
    _room_since(workflow, moment)

    _tick(workflow, moment)

    assert _labelled(workflow) == ["7"]
    assert _told(workflow) == ["started 7 (priority medium)"]


def test_a_tick_tells_the_pick_how_many_codex_workers_run(workflow: Workflow) -> None:
    """Under `auto` with Codex full, work with no screen changes goes to the cloud: the pick
    starts it on an overloaded machine."""
    _model(workflow)
    _settings(workflow, codex_workers=1)
    workflow.add_worktree(5)
    workflow.list_pull_request(5, draft=True, labels=("workflow",))
    (workflow.state / "body-5").write_text("Change TICKET-5.\n\n## Files\n\nelsewhere\n")
    workflow.notes(5).mkdir(parents=True, exist_ok=True)
    (workflow.notes(5) / "ticket-5.codex").touch()
    workflow.running("ticket-5")
    workflow.running("codex-5")
    _backend(workflow, 7, "scripts")
    moment = _start_now()
    _room_since(workflow, moment)
    workflow.loadavg_file.write_text(_OVERLOADED)

    done = workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": "auto", "WORKFLOW_NOW": str(moment)}
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert _labelled(workflow) == ["7"]
    assert "started 1 in the cloud: 7 (priority medium)" in _told(workflow)


# What the pick sent to the cloud.


def test_the_pick_marks_its_cloud_starts_only(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    _backend(workflow, 9, "scripts")
    moment = _start_now()
    _room_since(workflow, moment)

    _pick(workflow, moment, "cloud")

    assert _labelled(workflow) == ["7", "9"]
    assert (_notes(workflow) / "cloud-pick-9").exists()
    assert not (_notes(workflow) / "cloud-pick-7").exists()


def test_a_cloud_start_not_made_yet_takes_its_place(workflow: Workflow) -> None:
    """A draft the pick sent to the cloud whose worker has not started holds a place."""
    _model(workflow)
    _settings(workflow, cloud_sessions=2)
    _ticket(workflow, 6, "elsewhere", labels=("workflow",))
    (_notes(workflow) / "cloud-pick-6").touch()
    _backend(workflow, 7, "web")
    _backend(workflow, 8, "src")
    moment = _start_now()

    _pick(workflow, moment, "cloud")

    assert _labelled(workflow) == ["7"]
    assert "8 waits: the cloud (no room in the cloud)" in _told(workflow)


def test_a_mark_whose_worker_started_is_cleared(workflow: Workflow) -> None:
    _model(workflow)
    moment = _start_now()
    _in_flight(workflow, 6, moment)
    (_notes(workflow) / "cloud-pick-6").touch()
    _backend(workflow, 7, "web")

    _pick(workflow, moment, "cloud")

    assert not (_notes(workflow) / "cloud-pick-6").exists()
    assert _labelled(workflow) == ["7"]


def _sent_to_the_cloud(workflow: Workflow, number: int, path: str) -> None:
    """A screen-work draft the pick labelled for the cloud; its worker has not started."""
    _ticket(workflow, number, path, labels=("workflow",))
    (_notes(workflow) / f"cloud-pick-{number}").touch()


def test_a_cloud_start_that_turns_local_waits_for_the_machine(workflow: Workflow) -> None:
    """The cloud filled before the worker start: the start goes to the machine only by the
    machine's pacing."""
    _model(workflow)
    _settings(workflow, cloud_sessions=1)
    moment = _start_now()
    _in_flight(workflow, 5, moment)
    _sent_to_the_cloud(workflow, 7, "web")
    workflow.loadavg_file.write_text(_OVERLOADED)
    env = {"WORKFLOW_WORKER_PROGRAM": "auto", "WORKFLOW_NOW": str(moment)}

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("ticket-7")
    assert "7 waits: memory or load is over the ceilings" in done.stdout
    assert (_notes(workflow) / "cloud-pick-7").exists()


def test_cloud_starts_that_turn_local_start_one_a_tick(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, cloud_sessions=1)
    moment = _start_now()
    _in_flight(workflow, 5, moment)
    _sent_to_the_cloud(workflow, 7, "web")
    _sent_to_the_cloud(workflow, 8, "src")
    _room_since(workflow, moment)
    env = {"WORKFLOW_WORKER_PROGRAM": "auto", "WORKFLOW_NOW": str(moment)}

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("ticket-7")
    assert not workflow.is_running("ticket-8")
    assert "8 waits: a session started in the last 5 minutes" in done.stdout
    assert not (_notes(workflow) / "cloud-pick-7").exists()
    assert (_notes(workflow) / "cloud-pick-8").exists()


def test_a_cloud_start_clears_its_mark(workflow: Workflow) -> None:
    _model(workflow)
    moment = _start_now()
    _sent_to_the_cloud(workflow, 7, "web")
    env = {"WORKFLOW_WORKER_PROGRAM": "auto", "WORKFLOW_NOW": str(moment)}

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert (_notes(workflow) / "cloud-7").exists()
    assert not (_notes(workflow) / "cloud-pick-7").exists()


# The route as the worker start will take it.


def _diff_checks(workflow: Workflow, number: int) -> int:
    return len(workflow.calls(f"gh pr diff {number} "))


def test_the_screen_check_is_kept_until_the_description_changes(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, cloud_sessions=1)
    moment = _start_now()
    _in_flight(workflow, 5, moment)
    _backend(workflow, 7, "web")

    _pick(workflow, moment, "cloud")
    _pick(workflow, moment + 180, "cloud")
    assert _diff_checks(workflow, 7) == 1

    (workflow.state / "body-7").write_text(
        "Change TICKET-7 in the backend scripts, again.\n\n## Files\n\nweb\n"
    )
    _pick(workflow, moment + 360, "cloud")
    assert _diff_checks(workflow, 7) == 2


def test_a_screen_check_that_failed_is_not_kept(workflow: Workflow) -> None:
    _model(workflow)
    _backend(workflow, 7, "web")
    (workflow.state / "fail-diff-7").touch()
    moment = _start_now()
    _room_since(workflow, moment)
    workflow.loadavg_file.write_text(_OVERLOADED)

    printed = _pick(workflow, moment, "cloud")

    # As the tick reads a failed check: the work stays with Claude, on the machine.
    assert _labelled(workflow) == []
    assert "7 waits: memory or load is over the ceilings" in printed
    assert not (_notes(workflow) / "route-7").exists()


@pytest.mark.parametrize(
    ("program", "recorded", "cloud"),
    [("auto", "claude", False), ("claude", "cloud", True), ("cloud", "codex", False)],
)
def test_a_recorded_program_routes_the_start(
    workflow: Workflow, program: str, recorded: str, cloud: bool
) -> None:
    _model(workflow)
    _backend(workflow, 7, "web")
    (_notes(workflow) / "worker-program-7").write_text(f"{recorded}\n")
    moment = _start_now()
    workflow.loadavg_file.write_text(_OVERLOADED)

    _pick(workflow, moment, program, codex_running=8)

    assert _labelled(workflow) == (["7"] if cloud else [])


@pytest.mark.parametrize(("marker", "cloud"), [("cloud-built", True), ("codex-built", False)])
def test_a_fix_round_marker_routes_the_start(
    workflow: Workflow, marker: str, cloud: bool
) -> None:
    _model(workflow)
    _backend(workflow, 7, "web")
    (_notes(workflow) / f"{marker}-7").touch()
    moment = _start_now()
    workflow.loadavg_file.write_text(_OVERLOADED)

    _pick(workflow, moment, "cloud" if marker == "codex-built" else "claude")

    assert _labelled(workflow) == ["7"]
    assert (_notes(workflow) / "cloud-pick-7").exists() == cloud


def test_under_auto_a_ticket_moved_to_the_machine_keeps_its_pacing(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    (_notes(workflow) / "cloud-moved-7-100").write_text(json.dumps({"role": "worker"}) + "\n")
    moment = _start_now()
    workflow.loadavg_file.write_text(_OVERLOADED)

    printed = _pick(workflow, moment, "auto")

    assert _labelled(workflow) == []
    assert "7 waits: memory or load is over the ceilings" in printed


def test_after_a_start_on_the_machine_later_waits_are_not_told(workflow: Workflow) -> None:
    """Without a ticket for the cloud, the wake hears what it heard before."""
    _model(workflow)
    _ticket(workflow, 6, "src", labels=("workflow",))
    workflow.running("ticket-6")
    _ticket(workflow, 7, "web")
    _ticket(workflow, 8, "src/app.py")
    moment = _start_now()
    _room_since(workflow, moment)

    _pick(workflow, moment, "claude")

    assert _labelled(workflow) == ["7"]
    assert _told(workflow) == ["started 7 (priority medium)"]


# Codex starts on the machine: count, memory and CPU quota.


def _loaded(workflow: Workflow) -> None:
    workflow.loadavg_file.write_text("10.00 10.00 10.00 1/100 1234\n")


def _hold_machine_start(workflow: Workflow, reason: str) -> str:
    if reason == "count":
        _settings(workflow, codex_workers=0, codex_review_reserve=0)
        return "Codex count full (0/0)"
    if reason == "reserve":
        _settings(workflow, codex_workers=2, codex_review_reserve=2)
        return "Codex review reserve (2 places of 2)"
    workflow.pressure_file.write_text("some avg10=0 avg60=10.001 avg300=0 total=1\n")
    return "memory is short"


@pytest.mark.parametrize("reason", ["count", "reserve", "memory"])
def test_wait_after_selection_reaches_the_night_check_in(workflow: Workflow, reason: str) -> None:
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["21"]
    assert not workflow.is_running("codex-21")

    expected = _hold_machine_start(workflow, reason)
    workflow.orchestrator("idle")
    done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "codex"})
    assert done.returncode == 0, done.stderr
    assert expected in done.stderr
    assert not workflow.is_running("codex-21")
    [check_in] = workflow.sent()
    assert expected in check_in, f"wake check-in omitted the launch wait: {expected}"
    assert "started 21 (priority medium)" not in check_in


def test_a_selected_worker_is_reported_once_it_launches(workflow: Workflow) -> None:
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    workflow.orchestrator("idle")
    program = {"WORKFLOW_WORKER_PROGRAM": "codex"}

    done = workflow.run_script("wake", env={**_at(23), **program})
    assert done.returncode == 0, done.stderr
    [before_launch] = workflow.sent()
    assert "started 21 (priority medium)" not in before_launch

    expected = _hold_machine_start(workflow, "reserve")
    for at in (_at(23, 30), _at(0, day=14)):
        done = workflow.run_script("tick", env={**at, **program})
        assert done.returncode == 0, done.stderr
        assert expected in done.stderr
    assert sum(expected in message for message in workflow.sent()) == 1

    _settings(workflow, codex_workers=8)
    done = workflow.run_script("tick", env={**_at(0, 30, day=14), **program})
    assert done.returncode == 0, done.stderr
    assert workflow.is_running("codex-21")
    check_in = [message for message in workflow.sent() if "Wake check-in," in message][-1]
    assert "started 21 (priority medium)" in check_in
    assert expected not in check_in


@pytest.mark.parametrize("publish_error", [False, True], ids=["restart", "publication-error"])
def test_a_live_reserved_worker_is_reported_after_a_restart(
    workflow: Workflow, publish_error: bool,
) -> None:
    _backend(workflow, 21, "scripts/example-21.py")
    _backend(workflow, 22, "scripts/example-22.py")
    _settings(workflow, machine_starts_per_tick=1)
    _pick(workflow, _start_now(), "codex")
    done = workflow.run("start", "worker", "21", "medium", "codex")
    assert done.returncode == 0, done.stderr
    workflow.orchestrator("idle")
    program = {"WORKFLOW_WORKER_PROGRAM": "codex"}
    moment = _at(23)
    if publish_error:
        pending = _notes(workflow) / "ticket-starts.pending"
        saved = pending.with_suffix(".saved")
        pending.rename(saved)
        pending.write_text("unable to create the pending directory\n")
        failed = workflow.run_script("tick", env={**moment, **program})
        assert failed.returncode == 1, failed.stderr
        assert (_notes(workflow) / "machine-pick-21").exists()
        workflow.list_pull_request(21, draft=False)
        failed = workflow.run_script("tick", env={**_at(23, 15), **program})
        assert failed.returncode == 1, failed.stderr
        assert (_notes(workflow) / "machine-pick-21").exists()
        pending.unlink()
        saved.rename(pending)
        moment = _at(23, 30)

    done = workflow.run_script("tick", env={**moment, **program})

    assert done.returncode == 0, done.stderr
    assert sum("21 started elsewhere (priority medium)" in message for message in workflow.sent()) == 1
    assert not (_notes(workflow) / "machine-pick-21").exists()


def test_a_cloud_pick_waiting_on_the_machine_reports_its_wait(workflow: Workflow) -> None:
    _draft(workflow, 21, "scripts/example-21.py", labels=("workflow",),
           body="Change backend scripts.\n\n## Files\nscripts/example-21.py\n")
    (_notes(workflow) / "cloud-pick-21").touch()
    expected = _hold_machine_start(workflow, "reserve")
    workflow.orchestrator("idle")

    done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "codex"})

    assert done.returncode == 0, done.stderr
    assert expected in done.stdout
    assert not workflow.is_running("codex-21")
    [check_in] = workflow.sent()
    assert f"21 waits: the machine ({expected})" in check_in


def test_a_launch_is_reported_once_if_wait_status_cannot_be_saved(workflow: Workflow) -> None:
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    workflow.orchestrator("idle")
    blocked = _notes(workflow) / ".machine-launch-status.json.new"
    blocked.mkdir()
    program = {"WORKFLOW_WORKER_PROGRAM": "codex"}

    workflow.run_script("tick", env={**_at(23), **program})
    assert workflow.is_running("codex-21")
    blocked.rmdir()
    retry = workflow.run_script("tick", env={**_at(23, 30), **program})

    assert retry.returncode == 0, retry.stderr
    assert sum("started 21 (priority medium)" in message for message in workflow.sent()) == 1


def test_a_worker_that_ends_before_the_tick_keeps_its_launch_notice(workflow: Workflow) -> None:
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    started = workflow.run("start", "worker", "21", "medium", "codex")
    assert started.returncode == 0, started.stderr
    stopped = workflow.run("stop", "ticket-21")
    assert stopped.returncode == 0, stopped.stderr
    assert not workflow.is_running("codex-21")
    head = workflow.git("rev-parse", f"origin/{workflow.branch(21)}")
    workflow.set_pull_request(21, "CLOSED", head)
    workflow.orchestrator("idle")

    done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "codex"})

    assert done.returncode == 0, done.stderr
    assert any("21 started elsewhere (priority medium)" in message for message in workflow.sent())


def test_the_tick_waits_to_publish_while_the_start_lock_is_held(workflow: Workflow) -> None:
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    started = workflow.run("start", "worker", "21", "medium", "codex")
    assert started.returncode == 0, started.stderr
    workflow.orchestrator("idle")
    notes = _notes(workflow)
    program = {"WORKFLOW_WORKER_PROGRAM": "codex"}

    with (notes / "start-21.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = workflow.run_script("tick", env={**_at(23), **program})
        assert done.returncode == 0, done.stderr
        assert (notes / "machine-pick-21").exists()

    done = workflow.run_script("tick", env={**_at(23, 30), **program})

    assert done.returncode == 0, done.stderr
    assert sum("21 started elsewhere (priority medium)" in message for message in workflow.sent()) == 1


def test_a_manual_worker_replaces_its_legacy_selection_notice(workflow: Workflow) -> None:
    workflow.add_pull_request(21)
    workflow.orchestrator("idle")
    notes = _notes(workflow)
    pending = notes / "ticket-starts.pending"
    pending.mkdir()
    (notes / "machine-pick-21").touch()
    (pending / "1-1.json").write_text(json.dumps({"lines": ["started 21 (priority medium)"]}))
    manual = workflow.run("start", "worker", "21", "medium", "codex")
    assert manual.returncode == 0, manual.stderr

    tick = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "codex"})

    assert tick.returncode == 0, tick.stderr
    [check_in] = workflow.sent()
    assert check_in.count("21 started elsewhere") == 1
    assert "started 21 (priority medium)" not in check_in


def test_a_worker_seen_before_its_start_lock_is_rechecked_before_publication(workflow: Workflow) -> None:
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    notes = _notes(workflow)
    mark = notes / "machine-pick-21"
    assert mark.read_text() == "medium\n"
    # The native session was briefly visible during launch. Once the failed
    # bridge has been cleaned up and the lock is available, the worker is gone.
    snapshot = workflow.state / "sessions"
    snapshot.write_text("ticket-21 busy ? held, ? swap\n")

    done = workflow.run_python("ticket_starts.py", "worker-launches", str(workflow.repo),
                               str(workflow.state / "outcomes"),
                               env={"WORKFLOW_SESSION_SNAPSHOT": str(snapshot)})

    assert done.returncode == 0, done.stderr
    assert mark.read_text() == "medium\n"
    assert not any("started 21" in line for line in _told(workflow))


def test_the_tick_keeps_a_stale_pick_while_its_start_lock_is_held(workflow: Workflow) -> None:
    head = workflow.add_pull_request(21)
    workflow.set_pull_request(21, "CLOSED", head)
    _backend(workflow, 22, "scripts/example-22.py")
    notes = _notes(workflow)
    mark = notes / "machine-pick-21"
    mark.write_text("medium\n")
    program = {"WORKFLOW_WORKER_PROGRAM": "codex"}

    with (notes / "start-21.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = workflow.run_script("tick", env={**_at(23), **program})
        assert done.returncode == 0, done.stderr
        assert mark.read_text().strip() == "medium"

    _backend(workflow, 23, "scripts/example-23.py")
    done = workflow.run_script("tick", env={**_at(23, 30), **program})

    assert done.returncode == 0, done.stderr
    assert not mark.exists()


def test_a_cancelled_legacy_pick_is_never_reported_as_started(workflow: Workflow) -> None:
    head = workflow.add_pull_request(21)
    workflow.set_pull_request(21, "CLOSED", head)
    _backend(workflow, 22, "scripts/example-22.py")
    notes = _notes(workflow)
    (notes / "machine-pick-21").touch()
    pending = notes / "ticket-starts.pending"
    pending.mkdir()
    (pending / "1-1.json").write_text(json.dumps({"lines": ["started 21 (priority medium)"]}))
    workflow.orchestrator("idle")

    done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "codex"})

    assert done.returncode == 0, done.stderr
    [check_in] = workflow.sent()
    assert "started 21 (priority medium)" not in check_in


def test_a_zero_machine_batch_skips_worktree_setup(workflow: Workflow) -> None:
    _settings(workflow, machine_starts_per_tick=0)
    workflow.add_pull_request(21)
    workflow.fake("worktree-setup", "#!/bin/bash\necho 'setup should not run' >&2\nexit 42\n")

    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})

    assert done.returncode == 0, done.stderr
    assert "0 machine starts a tick at most" in done.stderr
    assert not workflow.worktree(21).exists()


def test_auto_uses_cloud_room_when_a_pending_pick_leaves_only_the_reserve(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=2, codex_review_reserve=1)
    _backend(workflow, 21, "scripts/example-21.py")
    moment = _start_now()
    _pick(workflow, moment, "auto")
    assert (_notes(workflow) / "machine-pick-21").exists()
    _backend(workflow, 22, "scripts/example-22.py")

    _pick(workflow, moment + 180, "auto")

    assert (_notes(workflow) / "cloud-pick-22").exists()
    assert _labelled(workflow) == ["21", "22"]


def test_auto_uses_cloud_room_when_a_live_review_leaves_only_the_reserve(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=2, codex_review_reserve=1)
    workflow.add_worktree(5, draft=False)
    workflow.notes(5).mkdir(parents=True, exist_ok=True)
    (workflow.notes(5) / "review-5.codex").touch()
    workflow.running("review-5")
    workflow.running("codex-5")
    _draft(workflow, 21, "scripts/example-21.py", labels=("workflow",),
           body="Change backend scripts.\n\n## Files\nscripts/example-21.py\n")

    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "auto"})

    assert done.returncode == 0, done.stderr
    assert (_notes(workflow) / "cloud-21").exists()
    assert not workflow.is_running("codex-21")


@pytest.mark.parametrize("program", ["auto", "codex"])
def test_four_codex_starts_under_load_without_room_history(workflow: Workflow, program: str) -> None:
    _loaded(workflow)
    moment = _start_now()
    (_notes(workflow) / "last-start").write_text(f"{moment - 1}\n")
    for number in range(7, 12):
        _backend(workflow, number, f"scripts/part-{number}")

    printed = _pick(workflow, moment, program)

    assert _labelled(workflow) == ["7", "8", "9", "10"]
    # The load trial counts the labels the tick gave from these lines.
    assert [line for line in printed.splitlines() if line.startswith("started ")] == [
        f"started {number} (priority medium)" for number in range(7, 11)
    ]
    assert any("4 machine starts a tick at most" in line for line in _told(workflow))


@pytest.mark.parametrize(("running", "reserve", "expected", "reason"), [
    (3, 0, ["7"], "count full"),
    (4, 0, [], "count full"),
    (1, 2, ["7"], "reserve"),
    (0, 8, [], "reserve"),
])
def test_count_and_review_reserve_hold_worker_places(
    workflow: Workflow, running: int, reserve: int, expected: list[str], reason: str
) -> None:
    _settings(workflow, codex_workers=4, codex_review_reserve=reserve)
    for number in (7, 8, 9):
        _backend(workflow, number, f"scripts/part-{number}")

    _pick(workflow, _start_now(), "codex", codex_running=running)

    assert _labelled(workflow) == expected
    assert any(reason in line for line in _told(workflow))


def test_pending_machine_picks_keep_their_places_on_the_next_pick(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=3, codex_review_reserve=1)
    for number in (7, 8, 9):
        _backend(workflow, number, f"scripts/part-{number}")
    moment = _start_now()
    _pick(workflow, moment, "codex")
    _pick(workflow, moment + 180, "codex")
    assert _labelled(workflow) == ["7", "8"]


@pytest.mark.parametrize("program", ["codex", "auto"])
@pytest.mark.parametrize("workers", [2, 8], ids=["worker-place", "launch-budget"])
def test_unreserved_label_does_not_take_a_selected_workers_place(
    workflow: Workflow, program: str, workers: int,
) -> None:
    _settings(workflow, codex_workers=workers, codex_review_reserve=1,
              machine_starts_per_tick=1 if workers == 8 else 4)
    _loaded(workflow)
    _backend(workflow, 22, "scripts/example-22.py")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["22"]
    assert (_notes(workflow) / "machine-pick-22").exists()
    _ticket(workflow, 21, "scripts/example-21.py", labels=("workflow",))

    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": program})

    assert done.returncode == 0, done.stderr
    launched = [number for number in (21, 22) if workflow.is_running(f"codex-{number}")]
    assert launched == [22], "the unreserved label took the selected worker's start"


def test_tick_defers_a_selected_worker_while_its_manual_start_is_in_progress(
    workflow: Workflow,
) -> None:
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["21"]
    original = workflow.state / "original-worktree-setup"
    original.write_text((workflow.bin / "worktree-setup").read_text())
    ready = workflow.state / "manual-start-in-setup"
    release = workflow.state / "release-manual-start"
    workflow.fake(
        "worktree-setup",
        '#!/bin/bash\n'
        'touch "@STATE@/manual-start-in-setup"\n'
        'while [ ! -e "@STATE@/release-manual-start" ]; do /bin/sleep 0.02; done\n'
        'exec bash "@STATE@/original-worktree-setup" "$@"\n',
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        manual = pool.submit(workflow.run, "start", "worker", "21", "medium", "codex")
        try:
            deadline = time.monotonic() + 20
            while not ready.exists():
                assert not manual.done(), "manual start exited before setup"
                assert time.monotonic() < deadline, "manual start did not reach setup"
                time.sleep(0.02)
            tick = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})
            assert not workflow.is_running("codex-21")
            assert (_notes(workflow) / "machine-pick-21").read_text() == "medium\n"
        finally:
            release.touch()
        done = manual.result(timeout=20)

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("codex-21")
    assert tick.returncode == 0, tick.stderr


@pytest.mark.parametrize("program", ["codex", "auto"])
def test_a_busy_selected_worker_keeps_its_place_during_the_tick(
    workflow: Workflow, program: str,
) -> None:
    _settings(workflow, codex_workers=2, codex_review_reserve=1)
    _loaded(workflow)
    _backend(workflow, 22, "scripts/example-22.py")
    _pick(workflow, _start_now(), "codex")
    _ticket(workflow, 21, "scripts/example-21.py", labels=("workflow",))
    notes = _notes(workflow)

    with (notes / "start-22.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": program})
        assert (notes / "machine-pick-22").read_text() == "medium\n"

    assert not workflow.is_running("codex-21")
    assert not workflow.is_running("codex-22")
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("path", ["picker", "labelled", "direct", "fallback"])
@pytest.mark.parametrize("program", ["codex", "auto", "claude", "cloud"])
def test_every_codex_worker_path_honors_another_tickets_last_place(
    workflow: Workflow, path: str, program: str,
) -> None:
    _settings(workflow, codex_workers=2, codex_review_reserve=1, cloud_sessions=1)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["21"]
    if program == "auto":
        _in_flight(workflow, 5, _start_now())
    notes = _notes(workflow)
    _draft(workflow, 22, "scripts/example-22.py", labels=() if path == "picker" else ("workflow",),
           body="Change backend scripts.\n\n## Files\nscripts/example-22.py\n")
    if program in ("claude", "cloud") or path == "fallback":
        (notes / "worker-program-22").write_text("codex\n")
    if path == "fallback":
        (notes / "cloud-pick-22").touch()
    env = {"WORKFLOW_WORKER_PROGRAM": program}

    # Keep the reservation pending even when the tick tries the selected draft first.
    with (notes / "start-21.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path == "picker":
            assert "22 waits:" in _pick(workflow, _start_now(), program)
            assert any("Codex review reserve" in line for line in _told(workflow))
            assert _labelled(workflow) == ["21"]
        elif path == "direct":
            done = workflow.run("start", "worker", "22", "medium", "codex",
                                env={**env, "WORKFLOW_DEFER_START": "1"})
            assert done.returncode == 75, done.stderr
            assert "Codex review reserve" in done.stderr
        else:
            done = workflow.run_script("tick", env=env)
            assert done.returncode == 0, done.stderr
        assert not workflow.is_running("codex-22")
        assert (notes / "machine-pick-21").read_text() == "medium\n"

    selected = workflow.run("start", "worker", "21", "medium", "codex",
                            env={**env, "WORKFLOW_DEFER_START": "1"})
    assert selected.returncode == 0, selected.stderr
    assert workflow.is_running("codex-21")


def test_a_manual_codex_worker_waits_for_the_reserved_place(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=2, codex_review_reserve=1)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    _ticket(workflow, 22, "scripts/example-22.py", labels=("workflow",))
    waiting = workflow.state / "worker-waiting"
    release = workflow.state / "release-worker"
    workflow.fake(
        "sleep",
        '#!/bin/bash\n'
        'if [[ $1 == 17 ]]; then\n'
        '  touch "@STATE@/worker-waiting"\n'
        '  while [[ ! -e "@STATE@/release-worker" ]]; do /bin/sleep 0.02; done\n'
        'fi\n',
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(workflow.run, "start", "worker", "22", "medium", "codex",
                             env={"WORKFLOW_WAIT_SECONDS": "17"})
        try:
            deadline = time.monotonic() + 20
            while not waiting.exists():
                assert not worker.done(), "the manual worker took the reserved place"
                assert time.monotonic() < deadline, "the manual worker did not reach admission"
                time.sleep(0.02)
            selected = workflow.run("start", "worker", "21", "medium", "codex")
            assert selected.returncode == 0, selected.stderr
            assert workflow.is_running("codex-21")
            assert not workflow.is_running("codex-22")
            stopped = workflow.run("stop", "ticket-21")
            assert stopped.returncode == 0, stopped.stderr
        finally:
            release.touch()
        done = worker.result(timeout=20)

    assert done.returncode == 0, done.stderr
    assert "Codex review reserve" in done.stderr
    assert workflow.is_running("codex-22")


def test_tick_reports_a_reserved_worker_that_was_already_running(workflow: Workflow) -> None:
    workflow.orchestrator("idle")
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    manual = workflow.run("start", "worker", "21", "medium", "codex")
    assert manual.returncode == 0, manual.stderr

    tick = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "auto"})

    assert tick.returncode == 0, tick.stderr
    [check_in] = workflow.sent()
    assert "21 started elsewhere (priority medium)" in check_in
    assert "started 21 (priority medium)" not in check_in


def test_auto_reports_an_elsewhere_launch_after_the_cloud_pick_precheck(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=2, codex_review_reserve=1, cloud_sessions=1)
    _usage_answer(workflow, _ANSWER, "cache")
    workflow.orchestrator("idle")
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "cloud")
    notes = _notes(workflow)
    assert (notes / "cloud-pick-21").is_file()
    _in_flight(workflow, 5, _start_now())
    release = workflow.state / "release-routing"
    node = shutil.which("node")
    assert node is not None
    workflow.fake(
        "node",
        '#!/bin/bash\n'
        'if [[ $1 == */codex-eligible.mjs && $2 == 21 ]]; then\n'
        '  touch "@STATE@/routing"\n'
        '  while [[ ! -e "@STATE@/release-routing" ]]; do /bin/sleep 0.02; done\n'
        'fi\n'
        f'exec {shlex.quote(node)} "$@"\n',
    )
    env = {**_at(23), "WORKFLOW_WORKER_PROGRAM": "auto"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        tick = pool.submit(workflow.run_script, "tick", env=env)
        try:
            deadline = time.monotonic() + 20
            while not (workflow.state / "routing").exists():
                assert not tick.done(), "the tick exited before routing the selected worker"
                assert time.monotonic() < deadline, "the tick did not reach routing"
                time.sleep(0.02)
            manual = workflow.run("start", "worker", "21", "medium", "codex")
            assert manual.returncode == 0, manual.stderr
        finally:
            release.touch()
        done = tick.result(timeout=40)

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("codex-21")
    assert not (notes / "cloud-pick-21").exists()
    assert sum(message.count("21 started elsewhere") for message in workflow.sent()) == 1
    assert not any("21 waits: the machine" in message for message in workflow.sent())
    assert not any("in the cloud: 21" in message for message in workflow.sent())


def test_tick_reports_that_an_already_running_worker_had_a_cloud_pick(workflow: Workflow) -> None:
    workflow.orchestrator("idle")
    _backend(workflow, 21, "scripts/example-21.py")
    _backend(workflow, 22, "scripts/example-22.py")
    _pick(workflow, _start_now(), "cloud")
    mark = _notes(workflow) / "cloud-pick-21"
    assert mark.exists()
    manual = workflow.run("start", "worker", "21", "medium", "codex")
    assert manual.returncode == 0, manual.stderr

    tick = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "cloud"})

    assert tick.returncode == 0, tick.stderr
    assert not mark.exists()
    assert sum(message.count("21 started elsewhere") for message in workflow.sent()) == 1
    assert any("started 1 in the cloud: 22 (priority medium)" in message for message in workflow.sent())


def test_a_cloud_worker_start_fails_when_its_address_cannot_be_saved(workflow: Workflow) -> None:
    workflow.add_pull_request(21)
    workflow.fake(
        "python3",
        '#!/bin/bash\n'
        'if [[ $2 == */cloud_workers.py && $3 == address ]]; then exit 42; fi\n'
        f'exec {shlex.quote(sys.executable)} "$@"\n',
    )

    done = workflow.run("start", "worker", "21", "medium", "cloud")

    assert done.returncode == 42, done.stdout + done.stderr
    assert (_notes(workflow) / "cloud-21").is_file()


@pytest.mark.parametrize("program", ["codex", "auto", "claude", "cloud"])
@pytest.mark.parametrize("outcome", ["lock", "setup", "running"])
def test_tick_reports_a_selected_worker_started_elsewhere(
    workflow: Workflow, program: str, outcome: str,
) -> None:
    _settings(workflow, codex_workers=5, codex_review_reserve=1)
    _usage_answer(workflow, _ANSWER, "cache")
    workflow.orchestrator("idle")
    for number in (21, 22, 23):
        _backend(workflow, number, f"scripts/example-{number}.py")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["21", "22", "23"]
    notes = _notes(workflow)
    for number in (21, 23):
        (notes / f"worker-program-{number}").write_text("codex\n")
    original = workflow.state / "original-worktree-setup"
    original.write_text((workflow.bin / "worktree-setup").read_text())
    (workflow.state / "hold-21").touch()
    if outcome == "setup":
        (workflow.state / "hold-22").touch()
    workflow.fake(
        "worktree-setup",
        '#!/bin/bash\n'
        'number=${PWD##*-}\n'
        'touch "@STATE@/setup-$number"\n'
        'while [[ -e "@STATE@/hold-$number" ]]; do /bin/sleep 0.02; done\n'
        'exec bash "@STATE@/original-worktree-setup" "$@"\n',
    )

    def await_setup(number: int, running: Future[subprocess.CompletedProcess[str]]) -> None:
        deadline = time.monotonic() + 20
        while not (workflow.state / f"setup-{number}").exists():
            assert not running.done(), f"ticket {number} exited before setup"
            assert time.monotonic() < deadline, f"ticket {number} did not reach setup"
            time.sleep(0.02)

    env = {**_at(23), "WORKFLOW_WORKER_PROGRAM": program}
    with (notes / "start-22.lock").open("a") as lock, ThreadPoolExecutor(max_workers=2) as pool:
        tick = pool.submit(workflow.run_script, "tick", env=env)
        try:
            await_setup(21, tick)
            if outcome == "lock":
                fcntl.flock(lock, fcntl.LOCK_EX)
            else:
                manual = pool.submit(workflow.run, "start", "worker", "22", "medium", "codex", env=env)
                if outcome == "setup":
                    await_setup(22, manual)
                else:
                    done = manual.result(timeout=20)
                    assert done.returncode == 0, done.stderr
            (workflow.state / "hold-21").unlink()
            done = tick.result(timeout=40)
            assert done.returncode == 0, done.stderr
            assert workflow.is_running("codex-23")
            assert workflow.is_running("codex-22") is (outcome == "running")
            assert sum(message.count("22 started elsewhere") for message in workflow.sent()) == 1
            mark = notes / "machine-pick-22"
            if outcome == "running":
                assert not mark.exists()
            else:
                assert mark.read_text() == "medium\n"
        finally:
            for number in (21, 22):
                (workflow.state / f"hold-{number}").unlink(missing_ok=True)
        if outcome == "setup":
            done = manual.result(timeout=20)
            assert done.returncode == 0, done.stderr
            assert workflow.is_running("codex-22")


def test_picker_does_not_reserve_a_place_during_codex_admission(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=2, codex_review_reserve=1)
    _backend(workflow, 21, "scripts/example-21.py")
    notes = _notes(workflow)
    with (notes / "codex-start.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _pick(workflow, _start_now(), "codex")
        assert not (notes / "machine-pick-21").exists()
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["21"]


def test_reserved_workers_can_launch_when_the_worker_ceiling_shrinks(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=3, codex_review_reserve=1)
    for number in (21, 22):
        _backend(workflow, number, f"scripts/example-{number}.py")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["21", "22"]
    _settings(workflow, codex_workers=2)

    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("codex-21")
    assert not workflow.is_running("codex-22")
    assert (_notes(workflow) / "machine-pick-22").is_file()


def test_a_closed_pick_releases_its_place_when_no_new_draft_waits(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=2, codex_review_reserve=1)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    mark = _notes(workflow) / "machine-pick-21"
    assert mark.is_file()
    workflow.set_pull_request(21, "CLOSED", workflow.git("rev-parse", f"origin/{workflow.branch(21)}"))
    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})
    assert done.returncode == 0, done.stderr
    assert not mark.exists()


def test_running_codex_reviews_count_beside_pending_worker_starts(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=4, codex_review_reserve=1)
    workflow.add_worktree(5, draft=False)
    workflow.notes(5).mkdir(parents=True)
    (workflow.notes(5) / "review-5.codex").touch()
    workflow.running("review-5")
    workflow.running("codex-5")
    for number in (7, 8, 9):
        _backend(workflow, number, f"scripts/part-{number}")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["7", "8"]


def test_tick_launches_four_selected_codex_workers_under_load(workflow: Workflow) -> None:
    _loaded(workflow)
    for number in range(7, 11):
        _backend(workflow, number, f"scripts/part-{number}")
    moment = _start_now()
    env = {"WORKFLOW_NOW": str(moment), "WORKFLOW_WORKER_PROGRAM": "codex"}
    assert workflow.run_script("tick", env=env).returncode == 0
    done = workflow.run_script("tick", env={**env, "WORKFLOW_NOW": str(moment + 180)})
    assert done.returncode == 0, done.stdout + done.stderr
    assert all(workflow.is_running(f"codex-{number}") for number in range(7, 11))


def test_tick_limits_an_existing_backlog_of_labelled_codex_workers(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=10, machine_starts_per_tick=2)
    for number in range(7, 11):
        _draft(workflow, number, f"scripts/part-{number}", labels=("workflow",),
               body=f"Change backend scripts.\n\n## Files\nscripts/part-{number}\n")
    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})
    assert sum(workflow.is_running(f"codex-{number}") for number in range(7, 11)) == 2, done.stdout + done.stderr


def test_four_launches_leave_next_ticks_selection_eligible(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=12)
    _loaded(workflow)
    for number in range(7, 11):
        _draft(workflow, number, f"scripts/part-{number}", labels=("workflow",),
               body=f"Change backend scripts.\n\n## Files\nscripts/part-{number}\n")
    for number in range(11, 15):
        _backend(workflow, number, f"scripts/part-{number}")

    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})

    assert done.returncode == 0, done.stdout + done.stderr
    assert all(workflow.is_running(f"codex-{number}") for number in range(7, 11))
    assert _labelled(workflow) == [str(number) for number in range(11, 15)]
    assert not any(workflow.is_running(f"codex-{number}") for number in range(11, 15))


def test_codex_waits_for_memory_and_says_so(workflow: Workflow) -> None:
    _backend(workflow, 7, "scripts/part-7")
    workflow.pressure_file.write_text("some avg10=20.00 avg60=20.00 avg300=20.00 total=1\n")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == []
    assert any("memory is short" in line for line in _told(workflow))


def test_claude_still_waits_on_load_beside_codex(workflow: Workflow) -> None:
    _loaded(workflow)
    _ticket(workflow, 7, "web")
    _backend(workflow, 8, "scripts/part-8")
    (_notes(workflow) / "worker-program-7").write_text("claude\n")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["8"]
    assert any("7 waits: the machine" in line for line in _told(workflow))


def test_a_claude_load_wait_does_not_hold_later_codex_launches(workflow: Workflow) -> None:
    _loaded(workflow)
    workflow.add_pull_request(7, draft=False)
    _draft(workflow, 8, "scripts/part-8", labels=("workflow",),
           body="Change backend scripts.\n\n## Files\nscripts/part-8\n")
    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("review-7")
    assert workflow.is_running("codex-8")


@pytest.mark.parametrize("program", ["codex", "auto"])
def test_a_cloud_pick_rerouted_to_codex_uses_count_instead_of_load(
    workflow: Workflow, program: str
) -> None:
    _loaded(workflow)
    _draft(workflow, 7, "scripts/part-7", labels=("workflow",),
           body="Change backend scripts.\n\n## Files\nscripts/part-7\n")
    (_notes(workflow) / "cloud-pick-7").touch()
    workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": program})
    assert workflow.is_running("codex-7")


def test_codex_launch_ignores_load(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    _loaded(workflow)
    done = workflow.run("start", "worker", "7", "medium", "codex", env={"WORKFLOW_DEFER_START": "1"})
    assert done.returncode == 0, done.stderr
    assert workflow.is_running("codex-7")


@pytest.mark.parametrize("usage", ["tight", "unread"])
@pytest.mark.parametrize("path", ["pick", "cloud-fallback"])
def test_explicit_codex_workers_do_not_wait_on_claude_usage(
    workflow: Workflow, usage: str, path: str,
) -> None:
    moment = _start_now()
    if usage == "tight":
        resets = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment + 7200))
        _usage_answer(workflow, {**_ANSWER, "five_hour": {"utilization": 95, "resets_at": resets}}, "live")
    else:
        _answering(workflow, "{}")
        (workflow.root / "home/.claude/.credentials.json").unlink()
    if path == "pick":
        _backend(workflow, 21, "scripts/example-21.py")
        _pick(workflow, moment, "codex")
        assert _labelled(workflow) == ["21"]
    else:
        _draft(workflow, 21, "scripts/example-21.py", labels=("workflow",),
               body="Change backend scripts.\n\n## Files\nscripts/example-21.py\n")
        (_notes(workflow) / "cloud-pick-21").touch()
        done = workflow.run_script("tick", env={
            "WORKFLOW_NOW": str(moment), "WORKFLOW_WORKER_PROGRAM": "codex",
        })
        assert done.returncode == 0, done.stderr
        assert workflow.is_running("codex-21")


def test_manual_worker_cannot_take_a_review_place(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    _settings(workflow, codex_workers=2, codex_review_reserve=2)
    done = workflow.run("start", "worker", "7", "medium", "codex", env={"WORKFLOW_DEFER_START": "1"})
    assert done.returncode == 75, done.stderr
    assert "reserve" in done.stderr
    assert not workflow.is_running("codex-7")


def test_a_codex_review_can_use_the_reserved_place_under_load(workflow: Workflow) -> None:
    from workflow.test_conflict_review import _codex_conflict

    _codex_conflict(workflow)
    _settings(workflow, codex_workers=1, codex_review_reserve=1)
    _loaded(workflow)
    done = workflow.run("start", "review", "7", env={"WORKFLOW_DEFER_START": "1"})
    assert done.returncode == 0, done.stderr
    assert workflow.is_running("codex-7")


def test_a_deferred_codex_start_does_not_wait_on_another_start_lock(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    with (_notes(workflow) / "codex-start.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            done = subprocess.run(
                ["bash", str(workflow.script), "start", "worker", "7", "medium", "codex"],
                cwd=workflow.repo, env={**workflow.env, "WORKFLOW_DEFER_START": "1"},
                capture_output=True, text=True, timeout=10,
            )
        except subprocess.TimeoutExpired:
            pytest.fail("a deferred start waited on the Codex start lock")
    assert done.returncode == 75
    assert "another Codex start is under way" in done.stderr


def test_concurrent_codex_workers_cannot_claim_the_same_place(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=1, codex_review_reserve=0)
    for number in (7, 8):
        workflow.add_worktree(number)

    def start(number: int) -> subprocess.CompletedProcess[str]:
        return workflow.run("start", "worker", str(number), "medium", "codex",
                            env={"WORKFLOW_DEFER_START": "1"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, (7, 8)))
    assert sum(done.returncode == 0 for done in results) == 1, [done.stderr for done in results]
    [refused] = [done for done in results if done.returncode != 0]
    # Each start's cleanup also takes per-ticket locks. That existing guard may
    # refuse the competing caller before it reaches the Codex admission lock.
    assert refused.returncode == 75 or (
        refused.returncode == 1 and "another start for pull request" in refused.stderr
    ), refused.stderr
    assert sum(workflow.is_running(f"codex-{number}") for number in (7, 8)) == 1


@pytest.mark.parametrize("percent", [400, 250])
def test_each_machine_scope_gets_its_cpu_quota(workflow: Workflow, percent: int) -> None:
    workflow.add_pull_request(7)
    _settings(workflow, session_cpu_percent=percent)
    done = workflow.run("start", "worker", "7")
    assert done.returncode == 0, done.stderr
    assert f"CPUQuota={percent}%" in (workflow.state / "args/ticket-7").read_text().splitlines()


@pytest.mark.parametrize("cpu", ["400000 100000", "200000 50000", "max 100000", "100000 100000", None])
def test_scope_checks_cpu_before_running_its_command(workflow: Workflow, cpu: str | None) -> None:
    workflow.add_pull_request(7)
    workflow.run("start", "worker", "7")
    check = _scope_check(workflow, "ticket-7")
    own = Path(Path("/proc/self/cgroup").read_text().split("::", 1)[1].strip())
    group = workflow.cgroup_root / own.relative_to("/")
    group.mkdir(parents=True, exist_ok=True)
    (group / "memory.max").write_text(f"{8 * 1024**3}\n")
    (group / "memory.swap.max").write_text(f"{4 * 1024**3}\n")
    (group / "cpu.max").unlink(missing_ok=True)
    if cpu is not None:
        (group / "cpu.max").write_text(cpu + "\n")
    marker = workflow.state / "command-ran"
    done = subprocess.run([*check[:-1], f"touch {marker}"], capture_output=True, text=True, timeout=10)
    expected = cpu in ("400000 100000", "200000 50000")
    assert marker.exists() == expected
    assert done.returncode == (0 if expected else 1)


# Returned breaker regressions: a deferred start leaves the tick successful.


@pytest.mark.parametrize("backlog", [4, 6])
def test_one_tick_launches_four_at_two_point_five_load_per_processor(
    workflow: Workflow, backlog: int, program: str = "codex"
) -> None:
    _loaded(workflow)
    workflow.fake("nproc", "#!/bin/bash\necho 4\n")
    for number in range(21, 21 + backlog):
        _draft(workflow, number, f"scripts/example-{number}.py", labels=("workflow",),
               body=f"Change backend scripts.\n\n## Files\nscripts/example-{number}.py\n")
    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": program})
    assert [n for n in range(21, 21 + backlog) if workflow.is_running(f"codex-{n}")] == [21, 22, 23, 24]
    for number in range(21, 25):
        for name in (f"codex-{number}", f"ticket-{number}"):
            assert "CPUQuota=400%" in (workflow.state / "args" / name).read_text().splitlines()
    assert done.returncode == 0, done.stderr


def test_two_ticks_share_one_batch_budget(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=8, codex_review_reserve=2, machine_starts_per_tick=2)
    _loaded(workflow)
    workflow.fake("nproc", "#!/bin/bash\necho 4\n")
    for number in range(21, 27):
        _draft(workflow, number, f"scripts/example-{number}.py", labels=("workflow",),
               body=f"Change backend scripts.\n\n## Files\nscripts/example-{number}.py\n")
    # Pause the admitted tick in worktree preparation, so the other certainly overlaps it.
    setup = workflow.bin / "worktree-setup"
    original = workflow.state / "breaker-setup-original"
    original.write_text(setup.read_text())
    workflow.fake("worktree-setup", '#!/bin/bash\n'
                  'touch "@STATE@/breaker-tick-entered"\n'
                  'while [ ! -e "@STATE@/breaker-tick-release" ]; do /bin/sleep 0.02; done\n'
                  'exec bash "@STATE@/breaker-setup-original" "$@"\n')
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(workflow.run_script, "tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})
        try:
            deadline = time.monotonic() + 20
            while not (workflow.state / "breaker-tick-entered").exists():
                assert not first.done(), "first tick exited before preparation"
                assert time.monotonic() < deadline, "first tick did not reach preparation"
                time.sleep(0.02)
            second = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})
            assert second.returncode == 0, second.stderr
            assert "tick before this one is still running" in second.stdout
        finally:
            (workflow.state / "breaker-tick-release").touch()
        done = first.result(timeout=60)
    assert sum(workflow.is_running(f"codex-{n}") for n in range(21, 27)) == 2
    assert done.returncode == 0, done.stderr


def test_auto_batch_exhaustion_is_a_successful_tick(workflow: Workflow) -> None:
    test_one_tick_launches_four_at_two_point_five_load_per_processor(workflow, 6, "auto")


@pytest.mark.parametrize("program", ["codex", "auto"])
@pytest.mark.parametrize(
    ("limit", "reserve", "batch", "backlog", "review", "old_markers", "expected"),
    [(8, 2, 4, 6, False, False, 4),
     (3, 1, 4, 4, False, False, 2),
     (1, 0, 4, 3, False, True, 1),
     (2, 0, 4, 3, True, False, 1),
     (8, 2, 0, 3, False, False, 0)],
    ids=["batch", "reserve", "old-markers", "running-review", "zero-batch"],
)
def test_shadow_codex_admission_matches_real_launches(
    workflow: Workflow, program: str, limit: int, reserve: int, batch: int,
    backlog: int, review: bool, old_markers: bool, expected: int,
) -> None:
    from workflow.test_shadow_run import _decisions, _shadow_log

    _loaded(workflow)
    _settings(workflow, codex_workers=limit, codex_review_reserve=reserve,
              machine_starts_per_tick=batch)
    if review:
        workflow.add_worktree(5, draft=False)
        workflow.notes(5).mkdir(parents=True, exist_ok=True)
        (workflow.notes(5) / "review-5.codex").touch()
        workflow.running("review-5")
        workflow.running("codex-5")
    numbers = range(21, 21 + backlog)
    for number in numbers:
        if old_markers:
            workflow.add_worktree(number)
            workflow.notes(number).mkdir(parents=True, exist_ok=True)
            (workflow.notes(number) / f"ticket-{number}.codex").touch()
        else:
            workflow.add_pull_request(number)
        (workflow.state / f"body-{number}").write_text(
            f"Change backend scripts.\n\n## Files\nscripts/example-{number}.py\n"
        )
    env = {"WORKFLOW_WORKER_PROGRAM": program}

    shadow = workflow.run_script("tick", "--shadow", env=env)

    assert shadow.returncode == 0, shadow.stdout + shadow.stderr
    assert [n for n in numbers if f"ticket-{n} started" in _decisions(_shadow_log(workflow))] == list(numbers)[:expected]
    assert not any(workflow.is_running(f"codex-{n}") for n in numbers)
    real = workflow.run_script("tick", env=env)
    assert real.returncode == 0, real.stdout + real.stderr
    assert [n for n in numbers if workflow.is_running(f"codex-{n}")] == list(numbers)[:expected]


def test_shadow_claude_load_wait_does_not_hold_codex(workflow: Workflow) -> None:
    from workflow.test_shadow_run import _decisions, _shadow_log

    _loaded(workflow)
    workflow.add_pull_request(7, draft=False)
    _draft(workflow, 8, "scripts/part-8", labels=("workflow",),
           body="Change backend scripts.\n\n## Files\nscripts/part-8\n")

    shadow = workflow.run_script("tick", "--shadow", env={"WORKFLOW_WORKER_PROGRAM": "codex"})

    assert shadow.returncode == 0, shadow.stdout + shadow.stderr
    assert "ticket-8 started" in _decisions(_shadow_log(workflow))
    assert not workflow.is_running("codex-8")


def test_shadow_claude_restart_overrides_its_old_codex_marker(workflow: Workflow) -> None:
    from workflow.test_shadow_run import _decisions, _shadow_log

    _settings(workflow, codex_workers=1, codex_review_reserve=0)
    workflow.add_worktree(7)
    workflow.notes(7).mkdir(parents=True, exist_ok=True)
    (workflow.notes(7) / "ticket-7.codex").touch()
    (_notes(workflow) / "worker-program-7").write_text("claude\n")
    workflow.add_pull_request(8)
    (workflow.state / "body-8").write_text(
        "Change backend scripts.\n\n## Files\nscripts/example-8.py\n"
    )
    env = {"WORKFLOW_WORKER_PROGRAM": "codex"}

    shadow = workflow.run_script("tick", "--shadow", env=env)

    assert shadow.returncode == 0, shadow.stdout + shadow.stderr
    decisions = _decisions(_shadow_log(workflow))
    assert "ticket-7 started" in decisions
    assert "ticket-8 started" in decisions
    assert not workflow.is_running("codex-8")
    real = workflow.run_script("tick", env=env)
    assert real.returncode == 0, real.stdout + real.stderr
    assert workflow.is_running("ticket-7") and not workflow.is_running("codex-7")
    assert workflow.is_running("codex-8")


def _conflict_review_handback(workflow: Workflow) -> str:
    from workflow.test_conflict_review import _codex_conflict

    head, _ = _codex_conflict(workflow)
    workflow.set_pull_request(7, "OPEN", head)
    (workflow.state / "reviews-7.json").write_text(json.dumps([
        {"body": "<!-- workflow-review round=1 result=passed -->", "commit_id": head},
    ]))
    return head


@pytest.mark.parametrize("worker", [False, True])
def test_shadow_codex_conflict_review_uses_reserve_without_worker_budget(
    workflow: Workflow, worker: bool,
) -> None:
    from workflow.test_shadow_run import _decisions, _shadow_log

    _conflict_review_handback(workflow)
    _settings(workflow, codex_workers=3 if worker else 1, codex_review_reserve=1,
              machine_starts_per_tick=1 if worker else 0)
    if worker:
        _draft(workflow, 8, "scripts/example.py", labels=("workflow",),
               body="Change backend scripts.\n\n## Files\nscripts/example.py\n")
    _loaded(workflow)

    shadow = workflow.run_script("tick", "--shadow", env={"WORKFLOW_WORKER_PROGRAM": "codex"})

    assert shadow.returncode == 0, shadow.stdout + shadow.stderr
    assert not workflow.is_running("codex-7")
    assert not (_notes(workflow) / "review-7.conflict-reviewer").exists()
    real = workflow.run("start", "review", "7", env={"WORKFLOW_DEFER_START": "1"})
    assert real.returncode == 0, real.stdout + real.stderr
    assert workflow.is_running("codex-7")
    assert "review-7 started" in _decisions(_shadow_log(workflow))
    if worker:
        assert "ticket-8 started" in _decisions(_shadow_log(workflow))
        real_tick = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})
        assert real_tick.returncode == 0, real_tick.stdout + real_tick.stderr
        assert workflow.is_running("codex-8")


@pytest.mark.parametrize("wait", ["count", "memory", "usual"])
def test_shadow_codex_conflict_review_keeps_count_memory_and_usual_holds(
    workflow: Workflow, wait: str,
) -> None:
    from workflow.test_shadow_run import _decisions, _shadow_log

    head = _conflict_review_handback(workflow)
    _settings(workflow, codex_workers=0 if wait == "count" else 1,
              codex_review_reserve=1, machine_starts_per_tick=0)
    _loaded(workflow)
    if wait == "memory":
        workflow.pressure_file.write_text("some avg10=20.00 avg60=20.00 avg300=20.00 total=1\n")
    elif wait == "usual":
        (_notes(workflow) / "review-7.usual-reviewer").write_text(head + "\n")

    shadow = workflow.run_script("tick", "--shadow", env={"WORKFLOW_WORKER_PROGRAM": "codex"})

    assert shadow.returncode == 0, shadow.stdout + shadow.stderr
    decisions = _decisions(_shadow_log(workflow))
    assert "review-7 started" not in decisions
    reason = {"count": "Codex count full", "memory": "memory is short",
              "usual": "the processors are overloaded"}[wait]
    assert any(reason in line for line in decisions)
    real = workflow.run("start", "review", "7", env={"WORKFLOW_DEFER_START": "1"})
    assert real.returncode == 75, real.stdout + real.stderr
    assert reason in real.stdout + real.stderr


def test_shadow_uses_the_codex_reserve_for_a_first_handback(workflow: Workflow) -> None:
    from workflow.test_shadow_run import _decisions, _shadow_log

    _conflict_review_handback(workflow)
    scope = _notes(workflow) / "review-7.conflict.json"
    scope.unlink()
    _settings(workflow, codex_workers=1, codex_review_reserve=1)
    _loaded(workflow)
    env = {"WORKFLOW_WORKER_PROGRAM": "codex"}

    shadow = workflow.run_script("tick", "--shadow", env=env)

    assert shadow.returncode == 0, shadow.stderr
    assert not scope.exists()
    assert "review-7 started" in _decisions(_shadow_log(workflow))
    real = workflow.run_script("tick", env=env)
    assert real.returncode == 0, real.stderr
    assert workflow.is_running("codex-7")


@pytest.mark.parametrize("handback", [False, True], ids=["review", "handback"])
def test_a_codex_reviewer_wait_reaches_wake(workflow: Workflow, handback: bool) -> None:
    from workflow.test_conflict_review import _resolve

    _conflict_review_handback(workflow)
    if not handback:
        workflow.set_pull_request(7, "OPEN", _resolve(workflow))
        (_notes(workflow) / "merge-review-7").unlink()
    expected = _hold_machine_start(workflow, "count")
    workflow.orchestrator("idle")

    done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "codex"})

    assert done.returncode == 0, done.stderr
    assert not workflow.is_running("codex-7")
    assert any(f"7 waits: the machine ({expected})" in message for message in workflow.sent())


def test_shadow_auto_keeps_a_claude_conflict_review_local(workflow: Workflow) -> None:
    from workflow.test_conflict_review import _program, _resolve
    from workflow.test_shadow_run import _decisions, _shadow_log
    from workflow.test_usage import _usage_answer

    _conflict_review_handback(workflow)
    workflow.set_pull_request(7, "OPEN", _resolve(workflow))
    (_notes(workflow) / "merge-review-7").unlink()
    _program(workflow, "claude")
    _usage_answer(workflow, _ANSWER, "cache")
    _loaded(workflow)
    env = {"WORKFLOW_WORKER_PROGRAM": "auto"}

    shadow = workflow.run_script("tick", "--shadow", env=env)
    real = workflow.run_script("tick", env=env)

    assert shadow.returncode == real.returncode == 0, shadow.stderr + real.stderr
    assert "the processors are overloaded" in real.stdout + real.stderr
    assert any("the processors are overloaded" in line for line in _decisions(_shadow_log(workflow)))
    assert not (_notes(workflow) / "cloud-7").exists()


# A selected ticket started by another start: every outcome is reported as started elsewhere.


def _fail_launch_confirmation(workflow: Workflow) -> None:
    """The launch happens, then the process ends before it records the launch."""
    workflow.fake(
        "python3",
        '#!/bin/bash\n'
        'if [[ $2 == */ticket_starts.py && $3 == confirm-worker-launch ]]; then exit 42; fi\n'
        f'exec {shlex.quote(sys.executable)} "$@"\n',
    )


@pytest.mark.parametrize("program", ["codex", "auto"])
@pytest.mark.parametrize("selection", ["codex", "cloud"])
def test_an_unconfirmed_manual_launch_is_reported_as_started_elsewhere(
    workflow: Workflow, selection: str, program: str,
) -> None:
    _settings(workflow, codex_workers=4, codex_review_reserve=1)
    _usage_answer(workflow, _ANSWER, "cache")
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), selection)
    assert _labelled(workflow) == ["21"]
    mark = _notes(workflow) / f"{'machine' if selection == 'codex' else 'cloud'}-pick-21"
    reservation = mark.read_text()
    _fail_launch_confirmation(workflow)

    manual = workflow.run("start", "worker", "21", "medium", "codex")

    assert manual.returncode == 42, manual.stdout + manual.stderr
    assert workflow.is_running("codex-21")
    assert mark.read_text() == reservation
    workflow.orchestrator("idle")
    done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": program})

    assert done.returncode == 0, done.stderr
    assert len(workflow.calls("tmux codex-21 new-session")) == 1
    [check_in] = workflow.sent()
    starts = check_in.partition("Ticket starts by the tick: ")[2]
    # A cloud pick keeps no priority; a machine pick reports its own.
    assert "21 started elsewhere" + (" (priority medium)" if reservation else "") in starts
    assert "started 21 (priority medium)" not in starts
    assert "in the cloud: 21" not in starts
    assert not mark.exists()


@pytest.mark.parametrize("starter", ["manual", "tick"])
@pytest.mark.parametrize("reason", ["count", "reserve", "memory"])
def test_a_start_replaces_its_undelivered_launch_wait(
    workflow: Workflow, reason: str, starter: str,
) -> None:
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["21"]
    expected = _hold_machine_start(workflow, reason)
    program = {"WORKFLOW_WORKER_PROGRAM": "codex"}

    # No orchestrator yet: the wait stays queued for the next check-in.
    held = workflow.run_script("tick", env={**_at(23), **program})
    assert held.returncode == 0, held.stderr
    assert not workflow.is_running("codex-21")
    assert not workflow.sent()

    _settings(workflow, codex_workers=4, codex_review_reserve=1)
    workflow.pressure_file.write_text("some avg10=0 avg60=0 avg300=0 total=1\n")
    if starter == "manual":
        done = workflow.run("start", "worker", "21", "medium", "codex")
        assert done.returncode == 0, done.stderr
    workflow.orchestrator("idle")
    retried = workflow.run_script("tick", env={**_at(23, 30), **program})

    assert retried.returncode == 0, retried.stderr
    assert workflow.is_running("codex-21")
    [check_in] = workflow.sent()
    started = "21 started elsewhere" if starter == "manual" else "started 21"
    assert f"{started} (priority medium)" in check_in
    assert f"21 waits: the machine ({expected})" not in check_in


# Every Codex review path leaves a place reserved for a selected worker.


@pytest.mark.parametrize("program", ["codex", "auto"])
@pytest.mark.parametrize("path", ["direct", "review", "handback", "shadow"])
def test_every_codex_review_path_honors_a_selected_workers_last_place(
    workflow: Workflow, path: str, program: str,
) -> None:
    from workflow.test_conflict_review import _resolve
    from workflow.test_shadow_run import _decisions, _shadow_log

    _usage_answer(workflow, _ANSWER, "cache")
    _conflict_review_handback(workflow)
    if path in ("direct", "review"):
        workflow.set_pull_request(7, "OPEN", _resolve(workflow))
        (_notes(workflow) / "merge-review-7").unlink()
    _settings(workflow, codex_workers=1, codex_review_reserve=0)
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    notes = _notes(workflow)
    assert (notes / "machine-pick-21").read_text() == "medium\n"
    env = {"WORKFLOW_WORKER_PROGRAM": program}

    # Keep the reservation pending even when the tick tries the selected draft first.
    with (notes / "start-21.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path == "direct":
            done = workflow.run("start", "review", "7", env={**env, "WORKFLOW_DEFER_START": "1"})
            assert done.returncode == 75, done.stdout + done.stderr
            assert "Codex count full (1/1)" in done.stderr
        elif path == "shadow":
            done = workflow.run_script("tick", "--shadow", env=env)
            assert done.returncode == 0, done.stdout + done.stderr
            decisions = _decisions(_shadow_log(workflow))
            assert "review-7 started" not in decisions
            assert any("Codex count full (1/1)" in line for line in decisions), decisions
        else:
            done = workflow.run_script("tick", env=env)
            assert done.returncode == 0, done.stdout + done.stderr
            assert "Codex count full (1/1)" in done.stdout + done.stderr
        assert not workflow.is_running("codex-7")
        assert (notes / "machine-pick-21").read_text() == "medium\n"

    selected = workflow.run("start", "worker", "21", "medium", "codex",
                            env={**env, "WORKFLOW_DEFER_START": "1"})
    assert selected.returncode == 0, selected.stderr
    assert workflow.is_running("codex-21")


def test_a_confirmed_launch_keeps_its_starter_after_a_later_elsewhere_check(
    workflow: Workflow,
) -> None:
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    notes = _notes(workflow)
    # The tick confirmed its own launch; a later tick's check then found the worker started.
    (notes / "machine-pick-21").write_text(
        json.dumps({"lines": ["started 21 (priority medium)"]}) + "\n"
    )
    results = workflow.root / "worker-launches"
    results.write_text("21\telsewhere\tcloud-21 is already recorded\n")

    done = subprocess.run(
        [sys.executable, "-B", str(workflow.script.parent / "ticket_starts.py"),
         "worker-launches", str(workflow.repo), str(results)],
        cwd=workflow.repo, env=workflow.env, capture_output=True, text=True, check=False,
        timeout=60,
    )

    assert done.returncode == 0, done.stderr
    told = [line for event in sorted((notes / "ticket-starts.pending").glob("*.json"))
            for line in json.loads(event.read_text())["lines"]]
    assert told == ["started 21 (priority medium)"]
    assert not (notes / "machine-pick-21").exists()


@pytest.mark.parametrize("later", ["21 started elsewhere (start in progress)",
                                   "21 started elsewhere (priority medium)",
                                   "started 1 in the cloud: 21 (priority medium)",
                                   "started 21 (priority medium)"])
def test_only_a_completed_start_replaces_a_queued_wait(workflow: Workflow, later: str) -> None:
    pending = _notes(workflow) / "ticket-starts.pending"
    pending.mkdir(parents=True)
    wait = "21 waits: the machine (memory is short)"
    (pending / "1000-1.json").write_text(json.dumps({"lines": [wait]}) + "\n")
    (pending / "2000-1.json").write_text(json.dumps({"lines": [later]}) + "\n")
    workflow.orchestrator("idle")

    with (pending.parent / "start-21.lock").open("a") as starting:
        fcntl.flock(starting, fcntl.LOCK_EX)
        done = workflow.run_script("wake", env=_at(23))

    assert done.returncode == 0, done.stderr
    [check_in] = workflow.sent()
    assert later in check_in
    assert (wait in check_in) == later.endswith("(start in progress)")


def test_a_pick_already_in_the_cloud_holds_no_codex_review_place(workflow: Workflow) -> None:
    from workflow.test_conflict_review import _resolve

    _usage_answer(workflow, _ANSWER, "cache")
    _conflict_review_handback(workflow)
    workflow.set_pull_request(7, "OPEN", _resolve(workflow))
    (_notes(workflow) / "merge-review-7").unlink()
    _settings(workflow, codex_workers=1, codex_review_reserve=0)
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    notes = _notes(workflow)
    assert (notes / "machine-pick-21").read_text() == "medium\n"
    (notes / "cloud-21").write_text(json.dumps({
        "url": _URL, "started_at": _start_now(), "status": "working",
        "last_comment_id": 0, "last_comment_at": None, "life_at": _start_now(),
    }) + "\n")

    done = workflow.run("start", "review", "7", env={"WORKFLOW_DEFER_START": "1"})

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7")


def test_a_selected_worker_held_behind_a_memory_wait_names_its_wait(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=8, codex_review_reserve=2)
    _loaded(workflow)
    for number in (21, 22):
        _backend(workflow, number, f"scripts/example-{number}.py")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["21", "22"]
    expected = _hold_machine_start(workflow, "memory")
    workflow.orchestrator("idle")

    done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "codex"})

    assert done.returncode == 0, done.stderr
    assert not workflow.is_running("codex-21") and not workflow.is_running("codex-22")
    [check_in] = workflow.sent()
    assert f"21 waits: the machine ({expected})" in check_in
    assert f"22 waits: the machine ({expected})" in check_in


def test_a_running_selected_worker_names_no_memory_wait(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=8, codex_review_reserve=2)
    _loaded(workflow)
    for number in (21, 22):
        _backend(workflow, number, f"scripts/example-{number}.py")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["21", "22"]
    _fail_launch_confirmation(workflow)
    manual = workflow.run("start", "worker", "22", "medium", "codex")
    assert manual.returncode == 42, manual.stdout + manual.stderr
    assert workflow.is_running("codex-22")
    expected = _hold_machine_start(workflow, "memory")
    workflow.orchestrator("idle")

    # The manual start still holds its lock, so the tick cannot publish its launch yet.
    with (_notes(workflow) / "start-22.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "codex"})

    assert done.returncode == 0, done.stderr
    [check_in] = workflow.sent()
    assert f"21 waits: the machine ({expected})" in check_in
    assert "22 waits:" not in check_in


def test_a_pick_recorded_in_the_cloud_is_no_reservation_of_its_own(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=1, codex_review_reserve=0)
    notes = _notes(workflow)
    notes.mkdir(parents=True, exist_ok=True)
    for number in (21, 22):
        _backend(workflow, number, f"scripts/example-{number}.py")
        (notes / f"machine-pick-{number}").write_text("medium\n")
    (notes / "cloud-21").write_text(json.dumps({
        "url": _URL, "started_at": _start_now(), "status": "working",
        "last_comment_id": 0, "last_comment_at": None, "life_at": _start_now(),
    }) + "\n")

    room = workflow.run("room", "codex", "--launch", "21")

    assert room.returncode == 1, room.stdout + room.stderr
    assert "Codex count full (1/1)" in room.stdout


# Picks hold only the worker places they could launch into: a shrunk ceiling never lets
# stranded picks take the places kept for reviews.


@pytest.mark.parametrize("program", ["codex", "auto"])
@pytest.mark.parametrize("path", ["direct", "review", "handback", "shadow"])
def test_every_codex_review_path_keeps_its_reserve_from_picks_stranded_by_a_shrunk_ceiling(
    workflow: Workflow, path: str, program: str,
) -> None:
    from workflow.test_conflict_review import _resolve
    from workflow.test_shadow_run import _decisions, _shadow_log

    _usage_answer(workflow, _ANSWER, "cache")
    _conflict_review_handback(workflow)
    if path in ("direct", "review"):
        workflow.set_pull_request(7, "OPEN", _resolve(workflow))
        (_notes(workflow) / "merge-review-7").unlink()
    _settings(workflow, codex_workers=2, codex_review_reserve=1)
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    notes = _notes(workflow)
    assert (notes / "machine-pick-21").read_text() == "medium\n"
    # The owner lowers the count: the only place left is the review's.
    _settings(workflow, codex_workers=1, codex_review_reserve=1)
    env = {"WORKFLOW_WORKER_PROGRAM": program}

    if path == "direct":
        done = workflow.run("start", "review", "7", env={**env, "WORKFLOW_DEFER_START": "1"})
        assert done.returncode == 0, done.stdout + done.stderr
    elif path == "shadow":
        done = workflow.run_script("tick", "--shadow", env=env)
        assert done.returncode == 0, done.stdout + done.stderr
        decisions = _decisions(_shadow_log(workflow))
        assert any("review-7 started" in line for line in decisions), decisions
    else:
        done = workflow.run_script("tick", env=env)
        assert done.returncode == 0, done.stdout + done.stderr
    if path != "shadow":
        assert workflow.is_running("codex-7"), done.stdout + done.stderr
        assert not workflow.is_running("codex-21")
    if program == "codex":
        # Auto may move the stranded pick to the cloud; Codex keeps it for the machine.
        assert (notes / "machine-pick-21").read_text() == "medium\n"


def test_stranded_picks_hold_only_the_worker_places_left(workflow: Workflow) -> None:
    from workflow.test_conflict_review import _resolve

    _usage_answer(workflow, _ANSWER, "cache")
    _conflict_review_handback(workflow)
    workflow.set_pull_request(7, "OPEN", _resolve(workflow))
    (_notes(workflow) / "merge-review-7").unlink()
    _settings(workflow, codex_workers=3, codex_review_reserve=1)
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    _backend(workflow, 22, "scripts/example-22.py")
    _pick(workflow, _start_now(), "codex")
    notes = _notes(workflow)
    assert (notes / "machine-pick-21").is_file() and (notes / "machine-pick-22").is_file()
    # Two picks, one worker place left: they hold it, and the review keeps its own place.
    _settings(workflow, codex_workers=2, codex_review_reserve=1)
    occupied = workflow.run("codex-worker-occupancy", "23")
    assert occupied.returncode == 0, occupied.stderr
    assert occupied.stdout.strip() == "1"
    refused = workflow.run("room", "codex", "--worker", "23")
    assert refused.returncode != 0
    assert "Codex review reserve (1 places of 2)" in refused.stdout

    done = workflow.run("start", "review", "7", env={"WORKFLOW_DEFER_START": "1"})

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7")
    # The running review does not shrink what the picks hold: no second review takes it.
    room = workflow.run("room", "codex", "--review")
    assert room.returncode != 0
    assert "Codex count full (2/2)" in room.stdout


def _running_codex_review(workflow: Workflow, number: int) -> None:
    workflow.running(f"codex-{number}")
    folder = workflow.repo / ".claude" / "worktrees" / f"ticket-{number}" / ".local" / "workflow"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"review-{number}.codex").touch()


def test_running_reviews_do_not_free_the_places_picks_hold(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=3, codex_review_reserve=1)
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    _backend(workflow, 22, "scripts/example-22.py")
    _pick(workflow, _start_now(), "codex")
    notes = _notes(workflow)
    assert (notes / "machine-pick-21").is_file() and (notes / "machine-pick-22").is_file()
    assert workflow.run("room", "codex", "--review").returncode == 0

    # One review takes the reserve. The ceiling is unchanged, and the two picks keep their two
    # places: no second review takes one, and the selected worker still launches.
    _running_codex_review(workflow, 31)
    room = workflow.run("room", "codex", "--review")
    assert room.returncode != 0
    assert "Codex count full (3/3)" in room.stdout
    assert workflow.run("room", "codex", "--worker", "21").returncode == 0


def test_the_pick_names_the_same_wait_as_the_session_for_stranded_picks(
    workflow: Workflow,
) -> None:
    _settings(workflow, codex_workers=3, codex_review_reserve=1)
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    _backend(workflow, 22, "scripts/example-22.py")
    _pick(workflow, _start_now(), "codex")
    notes = _notes(workflow)
    assert (notes / "machine-pick-21").is_file() and (notes / "machine-pick-22").is_file()
    _settings(workflow, codex_workers=2, codex_review_reserve=1)
    _backend(workflow, 23, "scripts/example-23.py")

    printed = _pick(workflow, _start_now() + 600, "codex")

    reason = "Codex review reserve (1 places of 2)"
    assert f"23 waits: {reason}" in printed
    assert reason in workflow.run("room", "codex", "--worker", "23").stdout
    told = [line for event in sorted((notes / "ticket-starts.pending").glob("*.json"))
            for line in json.loads(event.read_text())["lines"]]
    assert f"23 waits: the machine ({reason})" in told
    assert not any("Codex count full" in line for line in told), told


@pytest.mark.parametrize("later", ["started 21 (priority medium)",
                                   "21 started elsewhere (priority medium)",
                                   "21 waits: the machine (memory is short)",
                                   "started 2 in the cloud: 20 (priority low), 21 (priority medium)",
                                   "21 started elsewhere (start in progress)"])
def test_a_later_line_for_the_ticket_replaces_a_queued_start_in_progress(
    workflow: Workflow, later: str,
) -> None:
    pending = _notes(workflow) / "ticket-starts.pending"
    pending.mkdir(parents=True)
    provisional = "21 started elsewhere (start in progress)"
    other = "22 started elsewhere (start in progress)"
    (pending / "1000-1.json").write_text(json.dumps({"lines": [provisional, other]}) + "\n")
    (pending / "2000-1.json").write_text(json.dumps({"lines": [later]}) + "\n")
    workflow.orchestrator("idle")

    with (pending.parent / "start-21.lock").open("a") as first, \
         (pending.parent / "start-22.lock").open("a") as second:
        fcntl.flock(first, fcntl.LOCK_EX)
        fcntl.flock(second, fcntl.LOCK_EX)
        done = workflow.run_script("wake", env=_at(23))

    assert done.returncode == 0, done.stderr
    [check_in] = workflow.sent()
    assert check_in.count("21 started elsewhere (start in progress)") == int(later == provisional)
    assert later in check_in
    assert other in check_in


@pytest.mark.parametrize("program", ["codex", "auto"])
@pytest.mark.parametrize("reserve", [0, 1])
def test_memory_is_reported_before_the_codex_count_limit(
    workflow: Workflow, program: str, reserve: int,
) -> None:
    _settings(workflow, codex_workers=1 + reserve, codex_review_reserve=reserve)
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    assert workflow.run("start", "worker", "21", "medium", "codex").returncode == 0
    _backend(workflow, 22, "scripts/example-22.py")
    _in_flight(workflow, 5, _start_now())
    _settings(workflow, cloud_sessions=1)
    workflow.pressure_file.write_text("some avg60=10.001 total=1\n")

    printed = _pick(workflow, _start_now(), program)

    assert _labelled(workflow) == []
    assert "22 waits: memory is short" in printed
    assert "22 waits: the machine (memory is short)" in _told(workflow)


@pytest.mark.parametrize("override", ["claude", "cloud"])
def test_an_explicit_reroute_releases_a_pick_before_the_next_tick(
    workflow: Workflow, override: str,
) -> None:
    _settings(workflow, codex_workers=1, codex_review_reserve=0)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    notes = _notes(workflow)
    (notes / "worker-program-21").write_text(f" {override} \n")

    worker = workflow.run("room", "codex", "--worker", "22")
    review = workflow.run("room", "codex", "--review")

    assert worker.returncode == 0, worker.stdout
    assert review.returncode == 0, review.stdout
    _backend(workflow, 22, "scripts/example-22.py")
    _pick(workflow, _start_now(), "codex")
    assert _labelled(workflow) == ["21", "22"]


def test_a_pick_rerouted_to_screen_work_releases_its_codex_place(workflow: Workflow) -> None:
    _settings(workflow, codex_workers=1, codex_review_reserve=0)
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    (workflow.state / "body-21").write_text("Build the settings screen.\n\n## Files\nweb/settings.html\n")
    _backend(workflow, 22, "scripts/example-22.py")

    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})

    assert done.returncode == 0, done.stderr
    # Gone to local Claude, it waits on Claude's pacing, which the load holds.
    assert "21 waits: memory or load is over the ceilings" in done.stdout
    assert _labelled(workflow) == ["21", "22"]


def test_wake_clears_a_provisional_notice_after_the_start_lock_is_released(
    workflow: Workflow,
) -> None:
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    notes = _notes(workflow)
    provisional = "21 started elsewhere (start in progress)"
    with (notes / "start-21.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "codex"})
    assert done.returncode == 0, done.stderr
    assert provisional in _told(workflow)

    workflow.orchestrator("idle")
    done = workflow.run_script("wake", env=_at(23, 15))

    assert done.returncode == 0, done.stderr
    assert all(provisional not in message for message in workflow.sent())


@pytest.mark.parametrize(("program", "shadow"), [("codex", True), ("auto", True), ("auto", False)])
def test_a_rerouted_pick_releases_its_place_even_when_claude_cannot_start(
    workflow: Workflow, program: str, shadow: bool,
) -> None:
    from workflow.test_shadow_run import _decisions, _shadow_log
    from workflow.test_usage_switch import _claude

    _settings(workflow, codex_workers=1, codex_review_reserve=0)
    _loaded(workflow)
    _backend(workflow, 21, "scripts/example-21.py")
    moment = _start_now()
    _pick(workflow, moment, "codex")
    (workflow.state / "body-21").write_text("Build the settings screen.\n\n## Files\nweb/settings.html\n")
    _backend(workflow, 22, "scripts/example-22.py")
    workflow.list_pull_request(22, draft=True)
    if program == "auto":
        _claude(workflow, 95, now=moment)

    args = ("--shadow",) if shadow else ()
    tick = workflow.run_script("tick", *args, env={
        "WORKFLOW_WORKER_PROGRAM": program,
        "WORKFLOW_NOW": str(moment),
    })

    assert tick.returncode == 0, tick.stdout + tick.stderr
    assert not workflow.is_running("ticket-21")
    if shadow:
        assert "ticket-22 started" in _decisions(_shadow_log(workflow))
        assert not workflow.is_running("codex-22")
        assert (_notes(workflow) / "machine-pick-21").read_text() == "medium\n"
    else:
        assert "21 waits for Claude: its usage is tight" in tick.stdout
        assert workflow.is_running("codex-22")


def test_a_claude_worker_frees_its_codex_place_before_launch_confirmation(
    workflow: Workflow,
) -> None:
    _settings(workflow, codex_workers=1, codex_review_reserve=0)
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    _fail_launch_confirmation(workflow)

    manual = workflow.run("start", "worker", "21")

    assert manual.returncode == 42, manual.stdout + manual.stderr
    assert workflow.is_running("ticket-21")
    assert not workflow.is_running("codex-21")
    assert (_notes(workflow) / "machine-pick-21").read_text() == "medium\n"
    for args in (("--worker", "22"), ("--review",)):
        room = workflow.run("room", "codex", *args)
        assert room.returncode == 0, room.stdout + room.stderr


def test_wake_retires_an_expired_provisional_notice_without_a_check_in(workflow: Workflow) -> None:
    workflow.orchestrator("idle")
    assert workflow.run_script("wake", env=_at(23)).returncode == 0
    notes = _notes(workflow)
    pending = notes / "ticket-starts.pending"
    pending.mkdir(exist_ok=True)
    event = pending / "1000-1.json"
    event.write_text(json.dumps({"lines": ["21 started elsewhere (start in progress)"]}))
    (notes / "start-21.lock").touch()

    assert workflow.run_script("wake", env=_at(23, 6)).returncode == 0
    assert len(workflow.sent()) == 1
    assert not event.exists()


@pytest.mark.parametrize("other", ["audit", "review", "cloud"])
def test_worker_precheck_distinguishes_nonworker_conflicts(workflow: Workflow, other: str) -> None:
    workflow.add_worktree(21)
    if other == "cloud":
        (_notes(workflow) / "cloud-21").write_text(json.dumps({"status": "launching", "role": "worker"}))
    else:
        workflow.running(f"{other}-21")
    snapshot = workflow.root / "session-snapshot"

    done = workflow.run("check-worker-start", "21", env={
        "WORKFLOW_DEFER_START": "1", "WORKFLOW_SESSION_SNAPSHOT": str(snapshot),
    })

    assert done.returncode == 75, done.stdout + done.stderr
    assert snapshot.with_suffix(".start-wait").read_text().splitlines()[0] != "elsewhere"


@pytest.mark.parametrize("live", [False, True])
def test_a_pick_reads_current_sessions_when_the_tick_snapshot_is_old(workflow: Workflow, live: bool) -> None:
    _settings(workflow, codex_workers=2 if live else 1, codex_review_reserve=0)
    _backend(workflow, 21, "scripts/example-21.py")
    snapshot = workflow.root / "session-snapshot"
    if live:
        assert workflow.run("start", "worker", "21", "medium", "codex").returncode == 0
        snapshot.touch()
    else:
        workflow.add_worktree(11)
        workflow.notes(11).mkdir(parents=True, exist_ok=True)
        (workflow.notes(11) / "ticket-11.codex").touch()
        snapshot.write_text("ticket-11 busy\n")
    workflow.env["WORKFLOW_SESSION_SNAPSHOT"] = str(snapshot)

    _pick(workflow, _start_now(), "codex")

    assert _labelled(workflow) == ([] if live else ["21"])


def test_a_live_manual_worker_needs_no_generic_elsewhere_notice(workflow: Workflow) -> None:
    _backend(workflow, 21, "scripts/example-21.py")
    _pick(workflow, _start_now(), "codex")
    _fail_launch_confirmation(workflow)
    manual = workflow.run("start", "worker", "21", "medium", "codex")
    assert manual.returncode == 42
    assert workflow.is_running("codex-21")
    snapshot = workflow.root / "session-snapshot"
    snapshot.touch()
    results = workflow.root / "worker-launches"
    results.write_text("21\telsewhere\tticket-21 is already running\n")

    done = workflow.run_python("ticket_starts.py", "worker-launches", str(workflow.repo), str(results),
                               env={"WORKFLOW_SESSION_SNAPSHOT": str(snapshot)})

    assert done.returncode == 0, done.stderr
    assert _told(workflow) == ["21 started elsewhere (priority medium)"]


def test_noisy_setup_is_excluded_from_a_codex_hand_back_wait(workflow: Workflow) -> None:
    _conflict_review_handback(workflow)
    _hold_machine_start(workflow, "count")
    workflow.fake("worktree-setup", '#!/bin/bash\necho setup-progress\n')

    done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "codex"})

    assert done.returncode == 0, done.stderr
    [wait] = [line for line in done.stdout.splitlines() if line.startswith("hand-back 7 waits:")]
    assert wait.startswith("hand-back 7 waits: Codex count full")
    assert "setup-progress" not in (_notes(workflow) / "merge-review-7").read_text()


@pytest.mark.parametrize("kind", ["worker", "review"])
def test_an_unreserved_start_supersedes_its_undelivered_wait(workflow: Workflow, kind: str) -> None:
    if kind == "review":
        _conflict_review_handback(workflow)
        number = "7"
    else:
        number = "21"
        _backend(workflow, 21, "scripts/example-21.py")
        workflow.list_pull_request(21, draft=True)
    _hold_machine_start(workflow, "count")
    env = {"WORKFLOW_WORKER_PROGRAM": "codex"}
    first = workflow.run_script("tick", env={**_at(23), **env})
    assert first.returncode == 0, first.stderr
    wait = f"{number} waits: the machine (Codex count full (0/0))"
    assert wait in _told(workflow)
    _settings(workflow, codex_workers=2)

    done = workflow.run_script("tick", env={**_at(23, 6), **env})
    assert done.returncode == 0, done.stderr
    assert workflow.is_running(f"codex-{number}")
    workflow.orchestrator("idle")
    assert workflow.run_script("wake", env=_at(23, 12)).returncode == 0
    assert all(wait not in message for message in workflow.sent())


def test_a_codex_pick_need_not_wait_for_claude_room_history(workflow: Workflow) -> None:
    _backend(workflow, 21, "scripts/example-21.py")
    snapshot = workflow.root / "snapshot.json"
    made = workflow.run_python("tick_snapshot.py", "create", str(snapshot))
    assert made.returncode == 0, made.stderr
    with (_notes(workflow) / "room.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = subprocess.run(
            [sys.executable, "-B", str(workflow.script.parent / "ticket_starts.py"),
             "pick", str(workflow.repo), str(snapshot), "codex"],
            cwd=workflow.repo, env=workflow.env, capture_output=True, text=True, timeout=10,
        )
    assert done.returncode == 0, done.stderr
    assert _labelled(workflow) == ["21"]


@pytest.mark.parametrize("program", ["codex", "auto", "recorded"])
def test_a_codex_pick_skips_the_synchronous_claude_probe(workflow: Workflow, program: str) -> None:
    _backend(workflow, 21, "scripts/example-21.py")
    if program == "recorded":
        (_notes(workflow) / "worker-program-21").write_text("codex\n")
    workflow.fake("bash", '#!/bin/sh\n'
                  'if [ "$#" = 2 ] && [ "$2" = room ]; then touch "@STATE@/legacy-room"; exit 1; fi\n'
                  'exec /bin/bash "$@"\n')

    _pick(workflow, _start_now(), "claude" if program == "recorded" else program)

    assert _labelled(workflow) == ["21"]
    assert not (workflow.state / "legacy-room").exists()


@pytest.mark.parametrize("codex_first", [True, False])
def test_a_codex_selection_counts_as_a_start_for_a_later_claude_pick(
    workflow: Workflow, codex_first: bool
) -> None:
    """A Codex pick launches at the next tick like a Claude pick: a local Claude start later in
    the same pick would launch beside it, without its 5 minutes since the last start. A Claude
    start picked first holds no Codex start, which needs no spacing."""
    _model(workflow)
    codex, claude = (9, 10) if codex_first else (10, 9)
    _backend(workflow, codex, f"scripts/example-{codex}.py")
    _ticket(workflow, claude, "web")
    moment = _start_now()
    _room_since(workflow, moment)

    printed = _pick(workflow, moment, "codex")

    if codex_first:
        assert _labelled(workflow) == ["9"]
        assert "10 waits: a session started in the last 5 minutes" in printed
    else:
        assert _labelled(workflow) == ["9", "10"]
    # The pick notes its machine start as the last start, whichever program it went to.
    assert (_notes(workflow) / "last-start").read_text().split() == [str(moment)]
    assert _machine_start(workflow).read_text().split()[0] == str(moment)


def test_a_pending_codex_pick_holds_the_next_picks_claude_start(workflow: Workflow) -> None:
    """A Codex pick whose launch waits still counts as the last start: the next pick's local
    Claude start waits its 5 minutes, and goes once they are over."""
    _model(workflow)
    _backend(workflow, 9, "scripts/example-9.py")
    _ticket(workflow, 10, "web")
    moment = _start_now()
    _room_since(workflow, moment)
    _pick(workflow, moment, "codex")
    assert _labelled(workflow) == ["9"]

    # The next tick: 9's launch waited, so no session started and nothing else noted a start.
    later = moment + 180
    _room_since(workflow, later, 13)
    printed = _pick(workflow, later, "codex")
    assert _labelled(workflow) == ["9"]
    assert "10 waits: a session started in the last 5 minutes" in printed

    latest = moment + 360
    _room_since(workflow, latest, 16)
    _pick(workflow, latest, "codex")
    assert _labelled(workflow) == ["9", "10"]


@pytest.mark.parametrize("program", ["codex", "auto"])
def test_a_codex_pick_that_launches_as_local_claude_keeps_claudes_pacing(
    workflow: Workflow, program: str
) -> None:
    """Picked for Codex, routed to local Claude at its launch (here: screen work found since):
    it starts only as the pick's own local Claude start would, one a tick."""
    _model(workflow)
    _settings(workflow, codex_workers=4, codex_review_reserve=0, cloud_sessions=1)
    moment = _start_now()
    _in_flight(workflow, 5, moment)
    for number in (21, 22):
        _backend(workflow, number, f"scripts/example-{number}.py")
    (_notes(workflow) / "last-start").write_text(f"{moment - 600}\n")
    _pick(workflow, moment, program)
    assert _labelled(workflow) == ["21", "22"]
    for number in (21, 22):
        _ticket(workflow, number, "web", labels=("workflow",))

    # A minute after the pick: Claude's 5 minutes since the last start are not over.
    _room_since(workflow, moment + 60, 20)
    done = workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": program, "WORKFLOW_NOW": str(moment + 60)}
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("ticket-21") and not workflow.is_running("ticket-22")
    assert "21 waits: a session started in the last 5 minutes" in done.stdout

    # Once they are over, one starts; it is the last start for the other.
    _room_since(workflow, moment + 360, 25)
    done = workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": program, "WORKFLOW_NOW": str(moment + 360)}
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("ticket-21")
    assert not workflow.is_running("ticket-22")


def test_rerouted_codex_picks_start_local_claude_at_most_one_a_tick(workflow: Workflow) -> None:
    """Several Codex picks that screen work sends to local Claude at the next tick: Claude's
    pacing lets none go in the same minutes as the pick, and then one a tick."""
    _settings(workflow, codex_workers=8, codex_review_reserve=2)
    for number in (21, 22, 23):
        _backend(workflow, number, f"scripts/example-{number}.py")
    moment = _start_now()
    _pick(workflow, moment, "codex")
    assert _labelled(workflow) == ["21", "22", "23"]
    for number in (21, 22, 23):  # screen work arrives: no longer Codex-eligible
        (workflow.state / f"body-{number}").write_text(
            f"Build screen {number}.\n\n## Files\nweb/screen-{number}.html\n"
        )
    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})
    assert done.returncode == 0, done.stderr
    assert not [n for n in (21, 22, 23) if workflow.is_running(f"ticket-{n}")]

    _room_since(workflow, moment + 360, 25)
    done = workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": "codex", "WORKFLOW_NOW": str(moment + 360)}
    )
    assert done.returncode == 0, done.stdout + done.stderr
    running = [n for n in (21, 22, 23) if workflow.is_running(f"ticket-{n}")]
    assert len(running) == 1, done.stdout


def test_a_rerouted_pick_waits_for_the_same_picks_local_claude_start(workflow: Workflow) -> None:
    """One pick labels 9 for local Claude and 10 for Codex; 10 goes to local Claude at its launch.
    9 is the pick's own start and needs no pacing at its launch: it goes first, and its start
    holds 10, so the two never start in one tick."""
    _model(workflow)
    _backend(workflow, 10, "scripts/example-10.py")
    _ticket(workflow, 9, "web")
    moment = _start_now()
    _room_since(workflow, moment)
    _pick(workflow, moment, "codex")
    assert _labelled(workflow) == ["9", "10"]
    _ticket(workflow, 9, "web", labels=("workflow",))
    _ticket(workflow, 10, "web", labels=("workflow",))

    _room_since(workflow, moment + 360, 16)
    done = workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": "codex", "WORKFLOW_NOW": str(moment + 360)}
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("ticket-9")
    assert not workflow.is_running("ticket-10")
    assert "10 waits: a session started in the last 5 minutes" in done.stdout


def test_a_rerouted_pick_waits_for_a_labelled_local_claude_draft(workflow: Workflow) -> None:
    """A labelled draft for local Claude starts at the tick with no pacing of its own; a Codex pick
    sent to local Claude in the same tick goes after it and waits for its start."""
    _backend(workflow, 21, "scripts/example-21.py")
    moment = _start_now()
    _pick(workflow, moment, "codex")
    assert _labelled(workflow) == ["21"]
    _ticket(workflow, 21, "web", labels=("workflow",))
    _ticket(workflow, 30, "web/other.html", labels=("workflow",))

    _room_since(workflow, moment + 360, 25)
    done = workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": "codex", "WORKFLOW_NOW": str(moment + 360)}
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("ticket-30")
    assert not workflow.is_running("ticket-21")
    assert "21 waits: a session started in the last 5 minutes" in done.stdout


def test_a_rerouted_pick_is_not_started_once_the_pull_requests_cannot_be_listed(
    workflow: Workflow,
) -> None:
    """The pass after the tick's other starts asks for the pull requests again before a start,
    as the loop does: a listing that fails by then starts no rerouted pick."""
    _backend(workflow, 21, "scripts/example-21.py")
    moment = _start_now()
    _pick(workflow, moment, "codex")
    _ticket(workflow, 21, "web", labels=("workflow",))
    _ticket(workflow, 30, "web/other.html", labels=("workflow",))
    # The listing fails from the moment 30's session is made.
    usual = workflow.bin / "tmux"
    (workflow.state / "tmux-usual").write_text(usual.read_text())
    (workflow.state / "tmux-usual").chmod(0o755)
    workflow.fake(
        "tmux",
        '#!/bin/bash\ncase " $* " in *" new-session "*" -s ticket-30 "*) '
        'touch "@STATE@/fail-gh-list" ;; esac\nexec "@STATE@/tmux-usual" "$@"\n',
    )

    _room_since(workflow, moment + 360, 25)
    done = workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": "codex", "WORKFLOW_NOW": str(moment + 360)}
    )
    assert workflow.is_running("ticket-30")
    assert not workflow.is_running("ticket-21")
    assert "cannot list the pull requests; the next tick tries again" in done.stderr
    assert "21 waits" not in done.stdout


def test_a_shadow_tick_starts_one_rerouted_pick_as_local_claude_as_the_tick_does(
    workflow: Workflow,
) -> None:
    from workflow.test_shadow_run import _decisions, _shadow_log

    _settings(workflow, codex_workers=8, codex_review_reserve=2)
    for number in (21, 22, 23):
        _backend(workflow, number, f"scripts/example-{number}.py")
    moment = _start_now()
    _pick(workflow, moment, "codex")
    assert _labelled(workflow) == ["21", "22", "23"]
    for number in (21, 22, 23):
        _ticket(workflow, number, "web", labels=("workflow",))
    (_notes(workflow) / "last-start").write_text(f"{moment - 600}\n")
    _machine_start(workflow).write_text(f"{moment - 600} example-app\n")
    _room_since(workflow, moment + 360, 25)
    assert workflow.run_script("usage").returncode == 0

    env = {"WORKFLOW_WORKER_PROGRAM": "codex", "WORKFLOW_NOW": str(moment + 360)}
    shadow = workflow.run_script("tick", "--shadow", env=env)
    assert shadow.returncode == 0, shadow.stdout + shadow.stderr
    started = [n for n in (21, 22, 23) if f"ticket-{n} started" in _decisions(_shadow_log(workflow))]
    assert started == [21], _decisions(_shadow_log(workflow))

    done = workflow.run_script("tick", env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert [n for n in (21, 22, 23) if workflow.is_running(f"ticket-{n}")] == [21]


def test_codex_picks_that_auto_sends_to_claude_when_codex_turns_tight_keep_claudes_pacing(
    workflow: Workflow,
) -> None:
    """Under `auto`, Codex picks whose launch finds Codex tight and the cloud full go to local
    Claude: one a tick, and only once Claude's 5 minutes since the pick are over."""
    from workflow.test_usage_switch import _claude

    _settings(workflow, codex_workers=4, codex_review_reserve=0, cloud_sessions=1)
    moment = _start_now()
    _in_flight(workflow, 5, moment)
    for number in (21, 22):
        _backend(workflow, number, f"scripts/example-{number}.py")
    (_notes(workflow) / "last-start").write_text(f"{moment - 600}\n")
    _pick(workflow, moment, "auto")
    assert _labelled(workflow) == ["21", "22"]
    # Codex turns tight; Claude has room; the cloud is full.
    _claude(workflow, 20, now=moment)
    (_notes(workflow) / "codex-quota").write_text(f"{moment + 3 * 3600}\n")

    _room_since(workflow, moment + 60, 20)
    done = workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": "auto", "WORKFLOW_NOW": str(moment + 60)}
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("ticket-21") and not workflow.is_running("ticket-22")
    assert not workflow.is_running("codex-21") and not workflow.is_running("codex-22")

    _room_since(workflow, moment + 360, 25)
    done = workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": "auto", "WORKFLOW_NOW": str(moment + 360)}
    )
    assert done.returncode == 0, done.stdout + done.stderr
    running = [n for n in (21, 22) if workflow.is_running(f"ticket-{n}")]
    assert len(running) == 1, done.stdout
    assert not workflow.is_running("codex-21") and not workflow.is_running("codex-22")


@pytest.mark.parametrize("cloud", [False, True])
def test_a_completed_worker_clears_a_wait_without_a_live_local_pane(
    workflow: Workflow, cloud: bool,
) -> None:
    _backend(workflow, 21, "scripts/example-21.py")
    workflow.list_pull_request(21, draft=True)
    _hold_machine_start(workflow, "count")
    env = {"WORKFLOW_WORKER_PROGRAM": "codex"}
    first = workflow.run_script("tick", env={**_at(23), **env})
    assert first.returncode == 0, first.stderr
    wait = "21 waits: the machine (Codex count full (0/0))"
    assert wait in _told(workflow)
    if cloud:
        (_notes(workflow) / "worker-program-21").write_text("cloud\n")
        done = workflow.run_script("tick", env={**_at(23, 6), **env})
        assert (_notes(workflow) / "cloud-21").is_file()
    else:
        results = workflow.root / "worker-launches"
        results.write_text("21\tworker-started\t\n")
        done = workflow.run_python("ticket_starts.py", "worker-launches", str(workflow.repo), str(results))
    assert done.returncode == 0, done.stderr
    workflow.orchestrator("idle")
    assert workflow.run_script("wake", env=_at(23, 12)).returncode == 0
    assert all(wait not in message for message in workflow.sent())


def test_wake_holds_the_delivery_lock_before_rewriting_a_mixed_event(workflow: Workflow) -> None:
    workflow.orchestrator("idle")
    notes = _notes(workflow)
    pending = notes / "ticket-starts.pending"
    pending.mkdir()
    provisional = "21 started elsewhere (start in progress)"
    retained = "22 waits: the machine (memory is short)"
    event = pending / "1000-1.json"
    event.write_text(json.dumps({"lines": [provisional, retained]}))
    workflow.fake("flock", '#!/bin/bash\n'
                  'if [[ $1 == --timeout && ${!#} == 6 ]]; then touch "@STATE@/delivery-lock-attempt"; fi\n'
                  'exec /usr/bin/flock "$@"\n')

    with ThreadPoolExecutor(max_workers=1) as pool:
        with (notes / "wake-phone.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            wake = pool.submit(workflow.run_script, "wake", env=_at(23))
            deadline = time.monotonic() + 15
            while not (workflow.state / "delivery-lock-attempt").exists():
                assert not wake.done() and time.monotonic() < deadline
                time.sleep(0.02)
            assert json.loads(event.read_text())["lines"] == [provisional, retained]
        done = wake.result(timeout=20)
    assert done.returncode == 0, done.stderr
    assert any(retained in message and provisional not in message for message in workflow.sent())


# A local Claude start that waits on load holds the later local Claude starts of its tick, as
# before: they would make worktrees only to wait too. Codex starts keep going.


def _setups(workflow: Workflow) -> int:
    return len(workflow.calls("worktree-setup"))


@pytest.mark.parametrize("draft", [True, False])
def test_a_claude_load_wait_holds_the_later_local_claude_starts(
    workflow: Workflow, draft: bool
) -> None:
    _loaded(workflow)
    for number in (7, 8):
        workflow.add_pull_request(number, draft=draft)
    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "claude"})
    assert done.returncode == 0, done.stdout + done.stderr
    for name in ("ticket-7", "review-7", "ticket-8", "review-8"):
        assert not workflow.is_running(name)
    # The first load wait holds the later local Claude start before its worktree is made.
    assert not (workflow.repo / ".claude/worktrees/ticket-8").exists()
    assert _setups(workflow) == 1


def test_an_auto_claude_load_wait_holds_the_next_auto_claude_start(workflow: Workflow) -> None:
    """The cloud full, screen work routes to local Claude, and the first one waits on load."""
    _model(workflow)
    _settings(workflow, cloud_sessions=1)
    _in_flight(workflow, 5, _start_now())
    for number in (7, 8):
        _ticket(workflow, number, "web", labels=("workflow",))
    _loaded(workflow)
    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "auto"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert "the processors are overloaded" in done.stdout + done.stderr
    assert not workflow.is_running("ticket-7") and not workflow.is_running("ticket-8")
    assert not (workflow.repo / ".claude/worktrees/ticket-8").exists()
    assert _setups(workflow) == 1


def test_a_claude_load_wait_holds_a_later_local_claude_review(workflow: Workflow) -> None:
    _loaded(workflow)
    workflow.add_pull_request(7)
    workflow.add_pull_request(8, draft=False)
    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "claude"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("ticket-7") and not workflow.is_running("review-8")
    assert "an earlier local Claude start of this tick waits on load" in done.stdout + done.stderr
    assert not (workflow.repo / ".claude/worktrees/ticket-8").exists()
    assert _setups(workflow) == 1


@pytest.mark.parametrize("program", ["codex", "claude"])
def test_a_claude_load_wait_holds_a_claude_hand_back_but_not_a_codex_one(
    workflow: Workflow, program: str,
) -> None:
    from workflow.test_conflict_review import _program

    _conflict_review_handback(workflow)
    _program(workflow, program)
    _settings(workflow, codex_workers=2, codex_review_reserve=1)
    workflow.add_pull_request(6)
    (_notes(workflow) / "worker-program-6").write_text("claude\n")
    _loaded(workflow)
    before = _setups(workflow)
    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("ticket-6")
    if program == "codex":
        assert workflow.is_running("codex-7")
        assert _setups(workflow) == before + 2
    else:
        assert not workflow.is_running("review-7")
        # Only ticket 6 made its worktree: the hand-back's Claude reviewer was held before.
        assert _setups(workflow) == before + 1
        assert (_notes(workflow) / "merge-review-7").exists()
        # The hand-back keeps the wait in the words it already knows.
        request = json.loads((_notes(workflow) / "merge-review-7").read_text())
        assert request["wait"] == "the processors are overloaded"


def test_shadow_claude_load_wait_holds_the_later_local_claude_start(workflow: Workflow) -> None:
    from workflow.test_shadow_run import _decisions, _shadow_log

    _loaded(workflow)
    workflow.add_pull_request(7)
    workflow.add_pull_request(8, draft=False)
    shadow = workflow.run_script("tick", "--shadow", env={"WORKFLOW_WORKER_PROGRAM": "claude"})
    assert shadow.returncode == 0, shadow.stdout + shadow.stderr
    decisions = _decisions(_shadow_log(workflow))
    assert "review-8 started" not in decisions
    held = "the processors are overloaded: an earlier local Claude start of this tick waits on load"
    assert any(line.startswith(held) for line in decisions), decisions


def test_a_claude_load_wait_does_not_hold_a_later_cloud_worker(workflow: Workflow) -> None:
    _model(workflow)
    _loaded(workflow)
    _ticket(workflow, 7, "web", labels=("workflow",))
    _draft(workflow, 8, "scripts/part-8", labels=("workflow",),
           body="Change backend scripts.\n\n## Files\nscripts/part-8\n")
    (_notes(workflow) / "worker-program-8").write_text("cloud\n")
    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "claude"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert "the processors are overloaded" in done.stdout + done.stderr
    assert not workflow.is_running("ticket-7")
    assert json.loads((_notes(workflow) / "cloud-8").read_text())["url"] == _URL


def test_a_tick_ignores_an_inherited_claude_load_hold(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    done = workflow.run_script("tick", env={
        "WORKFLOW_WORKER_PROGRAM": "claude", "WORKFLOW_CLAUDE_LOAD_HELD": "1",
    })
    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("review-7")
