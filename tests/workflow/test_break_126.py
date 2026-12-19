"""Breaking tests for pull request 126: cloud starts are paced by the cloud's room, not the
machine's. Each test tries one way to break it: a cloud start waiting for the machine, more
than `cloud_starts_per_tick` in one pick, a start not made yet losing its place or starting
twice, a cloud start counted against the machine, the usage window ignored, local starts paced
differently than before, the clock jumping and the state folder missing."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from workflow_harness import Workflow
from workflow.test_cloud_start_pace import (
    _URL,
    _backend,
    _in_flight,
    _machine_start,
    _pick,
    _settings,
    _ticket,
)
from workflow.test_ticket_starts import (
    _labelled,
    _model,
    _notes,
    _room_since,
    _start_now,
    _told,
)
from workflow.test_usage import _ANSWER, _answering, _credentials, _usage_answer

_OVERLOADED = "6.50 6.40 6.30 1/100 1234\n"
_PRESSED = (
    "some avg10=90.00 avg60=90.00 avg300=90.00 total=22247292\n"
    "full avg10=90.00 avg60=90.00 avg300=90.00 total=21634252\n"
)


@pytest.fixture(autouse=True)
def _known_usage(workflow: Workflow) -> None:
    _credentials(workflow)
    _answering(workflow, json.dumps(_ANSWER))


def _snapshot(workflow: Workflow, moment: int) -> Path:
    snapshot = workflow.root / "snapshot.json"
    done = subprocess.run(
        [sys.executable, "-B", str(workflow.script.parent / "tick_snapshot.py"), "create",
         str(snapshot)],
        cwd=workflow.repo,
        env={**workflow.env, "WORKFLOW_NOW": str(moment)},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return snapshot


def _raw_pick(
    workflow: Workflow, moment: int, *arguments: str
) -> subprocess.CompletedProcess[str]:
    """One pick with any arguments after the snapshot; its exit is the test's to judge."""
    snapshot = _snapshot(workflow, moment)
    return subprocess.run(
        [sys.executable, "-B", str(workflow.script.parent / "ticket_starts.py"), "pick",
         str(workflow.repo), str(snapshot), *arguments],
        cwd=workflow.repo,
        env={**workflow.env, "WORKFLOW_NOW": str(moment)},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _tick(workflow: Workflow, moment: int, program: str) -> subprocess.CompletedProcess[str]:
    done = workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": program, "WORKFLOW_NOW": str(moment)}
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done


def _overload(workflow: Workflow, how: str, moment: int) -> None:
    """The machine holds every local start, in one of its ways."""
    if how == "load":
        _room_since(workflow, moment)
        workflow.loadavg_file.write_text(_OVERLOADED)
    elif how == "memory":
        _room_since(workflow, moment)
        workflow.pressure_file.write_text(_PRESSED)
    elif how == "gap":
        _room_since(workflow, moment)
        (_notes(workflow) / "last-start").write_text(f"{moment - 30}\n")
    elif how == "other-repository":
        # Another installation on the same machine started a session half a minute ago.
        _room_since(workflow, moment)
        _machine_start(workflow).parent.mkdir(parents=True, exist_ok=True)
        _machine_start(workflow).write_text(f"{moment - 30} example-org/other-app\n")
    elif how == "minutes":
        _room_since(workflow, moment, minutes=2)
    else:
        assert how == "all"
        workflow.loadavg_file.write_text(_OVERLOADED)
        workflow.pressure_file.write_text(_PRESSED)
        (_notes(workflow) / "last-start").write_text(f"{moment - 30}\n")


def _lose_label_answers(workflow: Workflow, *numbers: int) -> None:
    """GitHub adds the label to each of `numbers`, but the answer is lost: gh fails."""
    usual = workflow.bin / "gh-usual"
    if not usual.exists():
        shutil.copy2(workflow.bin / "gh", usual)
    for number in numbers:
        (workflow.state / f"lose-label-answer-{number}").touch()
    workflow.fake(
        "gh",
        "#!/bin/bash\n"
        'if [[ "$1 $2 $3" == "api -X POST" && $4 == repos/*/issues/*/labels ]]; then\n'
        "  number=${4%/labels}; number=${number##*/}\n"
        '  if [[ -e "@STATE@/lose-label-answer-$number" ]]; then\n'
        f'    "{usual}" "$@" >/dev/null\n'
        '    rm -f "@STATE@/lose-label-answer-$number"\n'
        '    echo "HTTP 502: the answer was lost" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "fi\n"
        f'exec "{usual}" "$@"\n',
    )


def _fail_label(workflow: Workflow, number: int) -> None:
    """GitHub refuses the label of `number`: nothing is added."""
    usual = workflow.bin / "gh-usual"
    if not usual.exists():
        shutil.copy2(workflow.bin / "gh", usual)
    (workflow.state / f"refuse-label-{number}").touch()
    workflow.fake(
        "gh",
        "#!/bin/bash\n"
        'if [[ "$1 $2 $3" == "api -X POST" && $4 == repos/*/issues/*/labels ]]; then\n'
        "  number=${4%/labels}; number=${number##*/}\n"
        '  if [[ -e "@STATE@/refuse-label-$number" ]]; then\n'
        '    echo "HTTP 502: refused" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "fi\n"
        f'exec "{usual}" "$@"\n',
    )


# 1. Cloud starts wait for no machine memory, load or gap.


@pytest.mark.parametrize("program", ["auto", "cloud"])
@pytest.mark.parametrize("how", ["load", "memory", "gap", "other-repository", "minutes", "all"])
def test_a_held_machine_holds_none_of_six_cloud_starts(
    workflow: Workflow, program: str, how: str
) -> None:
    _model(workflow)
    for number in range(7, 15):
        _backend(workflow, number, f"folder-{number}")
    moment = _start_now()
    _overload(workflow, how, moment)

    # Under `auto` with Codex full, work with no screen changes goes to the cloud.
    _pick(workflow, moment, program, codex_running=8)

    assert _labelled(workflow) == [str(number) for number in range(7, 13)]
    assert "13 waits: the cloud (6 cloud starts a tick at most)" in _told(workflow)
    assert not (_notes(workflow) / "last-start").exists() or how in ("gap", "all")


def test_a_room_look_that_hangs_holds_no_cloud_start(workflow: Workflow) -> None:
    """A machine so loaded that its room cannot be read in time: the look fails, and a start
    that goes to the cloud needs no look at the machine."""
    _model(workflow)
    _backend(workflow, 7, "scripts")
    _backend(workflow, 8, "docs")
    moment = _start_now()
    snapshot = _snapshot(workflow, moment)
    # Reading the load blocks: a named pipe nobody writes to.
    workflow.loadavg_file.unlink()
    os.mkfifo(workflow.loadavg_file)
    scripts = workflow.script.parent
    program = (
        "import sys\n"
        f"sys.path.insert(0, {str(scripts)!r})\n"
        "from pathlib import Path\n"
        "import ticket_starts\n"
        "ticket_starts.GIT_SECONDS = 3\n"
        f"sys.exit(ticket_starts.pick(Path({str(workflow.repo)!r}), Path({str(snapshot)!r}), "
        "'cloud', '0'))\n"
    )
    done = subprocess.run(
        [sys.executable, "-B", "-c", program],
        cwd=workflow.repo,
        env={**workflow.env, "WORKFLOW_NOW": str(moment)},
        capture_output=True,
        text=True,
        check=False,
        timeout=110,
    )

    assert _labelled(workflow) == ["7", "8"], done.stdout + done.stderr


# 2. No more than `cloud_starts_per_tick` in one pick.


@pytest.mark.parametrize("cap", [1, 3])
def test_the_cap_holds_with_room_to_spare_and_a_local_start_beside(
    workflow: Workflow, cap: int
) -> None:
    _model(workflow)
    _settings(workflow, cloud_starts_per_tick=cap, cloud_sessions=20)
    _ticket(workflow, 6, "web")
    for number in range(7, 13):
        _backend(workflow, number, f"folder-{number}")
    moment = _start_now()
    _room_since(workflow, moment)

    _pick(workflow, moment, "cloud")

    # 6 is screen work: the one local start of the pick, beside `cap` cloud starts.
    assert _labelled(workflow) == ["6", *[str(number) for number in range(7, 7 + cap)]]
    assert len(list(_notes(workflow).glob("cloud-pick-*"))) == cap


def test_a_cap_of_zero_starts_nothing_in_the_cloud_but_the_machine_still_starts(
    workflow: Workflow,
) -> None:
    _model(workflow)
    _settings(workflow, cloud_starts_per_tick=0)
    _backend(workflow, 7, "scripts")
    _ticket(workflow, 8, "web")
    moment = _start_now()
    _room_since(workflow, moment)

    _pick(workflow, moment, "cloud")

    assert _labelled(workflow) == ["8"]
    assert "7 waits: the cloud (0 cloud starts a tick at most)" in _told(workflow)


@pytest.mark.parametrize("value", [-1, "6", 2.5, True])
def test_a_cap_that_is_not_a_count_is_refused(workflow: Workflow, value: object) -> None:
    _model(workflow)
    _settings(workflow, cloud_starts_per_tick=value)
    for number in range(7, 10):
        _backend(workflow, number, f"folder-{number}")
    moment = _start_now()

    done = _raw_pick(workflow, moment, "cloud", "0")

    assert done.returncode != 0, done.stdout + done.stderr
    assert "cloud_starts_per_tick must be a whole number" in done.stderr
    assert _labelled(workflow) == []


def test_picks_one_after_another_never_fill_past_the_room(workflow: Workflow) -> None:
    """A tick run again at once (a partial re-run): its pick counts the starts the first made
    and has not seen start, and fills only what is left."""
    _model(workflow)
    _settings(workflow, cloud_sessions=4)
    for number in range(7, 17):
        _backend(workflow, number, f"folder-{number}")
    moment = _start_now()

    for later in (moment, moment + 1, moment + 60, moment + 180):
        _pick(workflow, later, "cloud")

    assert _labelled(workflow) == ["7", "8", "9", "10"]


# 3. A start not made yet keeps its place and starts once.


def test_a_label_whose_answer_was_lost_keeps_its_place_in_the_cloud(
    workflow: Workflow,
) -> None:
    """GitHub added the label but its answer was lost: the pick fails. The ticket is labelled
    and its worker starts next tick, so the next pick must still count its place."""
    _model(workflow)
    _settings(workflow, cloud_sessions=2)
    for number in (7, 8, 9):
        _backend(workflow, number, f"folder-{number}")
    _lose_label_answers(workflow, 7)
    moment = _start_now()

    first = _raw_pick(workflow, moment, "cloud", "0")
    assert first.returncode != 0
    assert _labelled(workflow) == ["7"]

    _pick(workflow, moment + 60, "cloud")

    # Two places: 7 holds one, so one more starts, not two.
    assert _labelled(workflow) == ["7", "8"]


def test_the_overflow_of_a_lost_label_answer_does_not_start_on_the_machine_unpaced(
    workflow: Workflow,
) -> None:
    """The consequence at the tick: three drafts labelled for a cloud of two. The one left over
    goes to local Claude; it must wait for the machine's pacing as a pick's start turned local
    does (`machine-holds`), here a session started half a minute ago."""
    _model(workflow)
    _settings(workflow, cloud_sessions=2)
    _ticket(workflow, 7, "folder-7")
    _lose_label_answers(workflow, 7)
    moment = _start_now()

    assert _raw_pick(workflow, moment, "auto", "0").returncode != 0
    # Two tickets of higher priority come in; the next pick sees the cloud empty.
    for number in (8, 9):
        _ticket(workflow, number, f"folder-{number}", labels=("priority:+high",))
    _pick(workflow, moment + 60, "auto")
    labelled = _labelled(workflow)
    _room_since(workflow, moment + 180, minutes=2)
    (_notes(workflow) / "last-start").write_text(f"{moment + 150}\n")

    workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": "auto", "WORKFLOW_NOW": str(moment + 180)}
    )

    local = [number for number in labelled if workflow.is_running(f"ticket-{number}")]
    assert local == [], f"labelled {labelled}, started on the machine unpaced: {local}"


def test_a_pick_that_stops_on_a_refused_label_keeps_the_places_it_took(
    workflow: Workflow,
) -> None:
    _model(workflow)
    _settings(workflow, cloud_sessions=3)
    for number in (7, 8, 9, 10, 11):
        _backend(workflow, number, f"folder-{number}")
    _fail_label(workflow, 9)
    moment = _start_now()

    first = _raw_pick(workflow, moment, "cloud", "0")
    assert first.returncode != 0
    assert _labelled(workflow) == ["7", "8"]
    # The wake still hears of the two starts made.
    assert "started 2 in the cloud: 7 (priority medium), 8 (priority medium)" in _told(workflow)

    (workflow.state / "refuse-label-9").unlink()
    _pick(workflow, moment + 60, "cloud")

    assert _labelled(workflow) == ["7", "8", "9"]


def test_a_cloud_start_is_labelled_once_while_its_worker_waits(workflow: Workflow) -> None:
    _model(workflow)
    _backend(workflow, 7, "scripts")
    moment = _start_now()

    for later in (moment, moment + 180, moment + 360):
        _pick(workflow, later, "cloud")

    assert _labelled(workflow) == ["7"]
    assert (_notes(workflow) / "cloud-pick-7").exists()


def test_a_cloud_start_turned_local_starts_once_over_two_ticks(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, cloud_sessions=1)
    moment = _start_now()
    _in_flight(workflow, 5, moment)
    _ticket(workflow, 7, "web", labels=("workflow",))
    (_notes(workflow) / "cloud-pick-7").touch()
    _room_since(workflow, moment)

    _tick(workflow, moment, "auto")
    assert workflow.is_running("ticket-7")
    starts = len(workflow.calls("tmux new-session"))
    _tick(workflow, moment + 180, "auto")

    assert len(workflow.calls("tmux new-session")) == starts
    assert not (_notes(workflow) / "cloud-pick-7").exists()


def test_a_mark_of_a_closed_ticket_holds_no_place(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, cloud_sessions=1)
    (_notes(workflow) / "cloud-pick-6").touch()
    (_notes(workflow) / "cloud-pick-x").touch()
    _backend(workflow, 7, "scripts")
    moment = _start_now()

    _pick(workflow, moment, "cloud")

    assert _labelled(workflow) == ["7"]
    assert not (_notes(workflow) / "cloud-pick-6").exists()


# 4. A cloud start is not counted against the machine.


def test_cloud_workers_started_by_a_tick_do_not_hold_the_next_local_start(
    workflow: Workflow,
) -> None:
    """Tick one labels three cloud tickets; tick two starts their workers in the cloud and its
    pick still makes the machine's start, as no session started on the machine."""
    _model(workflow)
    _settings(workflow, cloud_starts_per_tick=3)
    for number in (7, 8, 9):
        _ticket(workflow, number, f"folder-{number}")
    moment = _start_now()
    _room_since(workflow, moment)
    (_notes(workflow) / "last-start").write_text(f"{moment - 3600}\n")

    _tick(workflow, moment, "auto")
    assert _labelled(workflow) == ["7", "8", "9"]
    _settings(workflow, cloud_sessions=3)
    _ticket(workflow, 10, "folder-10")

    _room_since(workflow, moment + 180)
    _tick(workflow, moment + 180, "auto")

    for number in (7, 8, 9):
        assert (_notes(workflow) / f"cloud-{number}").exists()
        assert not workflow.is_running(f"ticket-{number}")
    # The cloud is full, so 10 goes to the machine, which has room and no recent start: the
    # three cloud workers of this tick did not count as starts on the machine.
    assert _labelled(workflow) == ["7", "8", "9", "10"]


def test_a_local_start_held_for_memory_holds_no_cloud_start_in_the_tick(
    workflow: Workflow,
) -> None:
    _model(workflow)
    moment = _start_now()
    # 6 is recorded for local Claude: its start waits for memory.
    _ticket(workflow, 6, "elsewhere-6", labels=("workflow",))
    (_notes(workflow) / "worker-program-6").write_text("claude\n")
    _ticket(workflow, 7, "web", labels=("workflow",))
    (_notes(workflow) / "cloud-pick-7").touch()
    workflow.pressure_file.write_text(_PRESSED)

    # A start deferred for memory fails the tick, as on main: only the starts are judged.
    done = workflow.run_script(
        "tick", env={"WORKFLOW_WORKER_PROGRAM": "auto", "WORKFLOW_NOW": str(moment)}
    )

    assert "memory is short" in done.stderr
    assert not workflow.is_running("ticket-6")
    record = json.loads((_notes(workflow) / "cloud-7").read_text())
    assert record["url"] == _URL


# 5. The usage window above its limit starts nothing in the cloud.


@pytest.mark.parametrize("program", ["auto", "cloud"])
def test_the_usage_window_above_its_limit_starts_nothing(
    workflow: Workflow, program: str
) -> None:
    _model(workflow)
    for number in range(7, 10):
        _backend(workflow, number, f"folder-{number}")
    moment = _start_now()
    _room_since(workflow, moment)
    workflow.usage(86, time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(moment + 7200)))

    _pick(workflow, moment, program, codex_running=8)

    assert _labelled(workflow) == []
    assert not list(_notes(workflow).glob("cloud-pick-*"))


def test_the_usage_window_resetting_within_the_hour_lets_cloud_starts_go(
    workflow: Workflow,
) -> None:
    _model(workflow)
    for number in range(7, 10):
        _backend(workflow, number, f"folder-{number}")
    moment = _start_now()
    workflow.usage(95, time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(moment + 1800)))

    _pick(workflow, moment, "cloud")

    assert _labelled(workflow) == ["7", "8", "9"]


def test_unread_usage_starts_nothing_in_the_cloud(workflow: Workflow) -> None:
    _model(workflow)
    _usage_answer(workflow, {"seven_day": _ANSWER["seven_day"]}, "live")
    for number in range(7, 10):
        _backend(workflow, number, f"folder-{number}")
    moment = _start_now()

    printed = _pick(workflow, moment, "cloud")

    assert "7 waits: the 5-hour usage window could not be read" in printed
    assert _labelled(workflow) == []
    assert _told(workflow) == ["7 waits: the cloud (the 5-hour usage window)"]
    # The stretch of unread usage is counted, for its alert.
    assert (_notes(workflow) / "ticket-starts-usage.json").exists()


def test_a_cloud_start_whose_usage_went_over_waits_and_does_not_turn_local(
    workflow: Workflow,
) -> None:
    """Labelled for the cloud, then the window passes its limit before the worker starts:
    neither the cloud nor the machine starts it."""
    _model(workflow)
    _ticket(workflow, 7, "web", labels=("workflow",))
    (_notes(workflow) / "cloud-pick-7").touch()
    moment = _start_now()
    _room_since(workflow, moment)
    workflow.usage(90, time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(moment + 7200)))

    _tick(workflow, moment, "auto")

    assert not (_notes(workflow) / "cloud-7").exists()
    assert not workflow.is_running("ticket-7")
    assert (_notes(workflow) / "cloud-pick-7").exists()


# 6. Local starts keep today's pacing.


@pytest.mark.parametrize("program", ["claude", ""])
def test_a_local_pick_makes_one_start_and_notes_it_as_before(
    workflow: Workflow, program: str
) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    _ticket(workflow, 8, "src")
    moment = _start_now()
    _room_since(workflow, moment)

    done = _raw_pick(workflow, moment, *([program] if program else []))

    assert done.returncode == 0, done.stdout + done.stderr
    assert _labelled(workflow) == ["7"]
    assert _told(workflow) == ["started 7 (priority medium)"]
    assert (_notes(workflow) / "last-start").read_text().split() == [str(moment)]
    assert _machine_start(workflow).read_text().split()[0] == str(moment)
    assert not list(_notes(workflow).glob("cloud-pick-*"))


@pytest.mark.parametrize(
    ("since", "started"),
    [(5 * 60 - 1, False), (5 * 60, True)],
)
def test_the_five_minute_gap_holds_a_local_start_to_the_second(
    workflow: Workflow, since: int, started: bool
) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    moment = _start_now()
    _room_since(workflow, moment)
    (_notes(workflow) / "last-start").write_text(f"{moment - since}\n")

    _pick(workflow, moment, "claude")

    assert _labelled(workflow) == (["7"] if started else [])


@pytest.mark.parametrize(("minutes", "started"), [(9, False), (10, True)])
def test_ten_minutes_of_room_hold_a_local_start(
    workflow: Workflow, minutes: int, started: bool
) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    moment = _start_now()
    _room_since(workflow, moment, minutes=minutes)

    _pick(workflow, moment, "claude")

    assert _labelled(workflow) == (["7"] if started else [])


def test_a_local_wait_is_told_in_the_one_wording_as_before(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    _ticket(workflow, 8, "src")
    moment = _start_now()
    _room_since(workflow, moment)
    workflow.loadavg_file.write_text(_OVERLOADED)

    for later in (moment, moment + 180):
        printed = _pick(workflow, later, "claude")

    assert _labelled(workflow) == []
    assert "7 waits: memory or load is over the ceilings" in printed
    assert _told(workflow) == [
        "7 waits: the machine (a start needs 10 minutes of room, 5 minutes since the last start "
        "and the usage window)"
    ]


def test_under_cloud_two_screen_tickets_still_start_five_minutes_apart(
    workflow: Workflow,
) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    _ticket(workflow, 8, "src")
    _backend(workflow, 9, "scripts")
    moment = _start_now()
    _room_since(workflow, moment)

    _pick(workflow, moment, "cloud")
    assert _labelled(workflow) == ["7", "9"]
    _room_since(workflow, moment + 180)
    _pick(workflow, moment + 180, "cloud")
    assert _labelled(workflow) == ["7", "9"]
    _room_since(workflow, moment + 300)
    _pick(workflow, moment + 300, "cloud")

    assert _labelled(workflow) == ["7", "9", "8"]


# 7. The clock jumping and the state folder missing.


def test_a_last_start_in_the_future_holds_no_cloud_start(workflow: Workflow) -> None:
    """The clock went back an hour: the machine's last start lies ahead. A local start waits as
    before; the cloud's do not."""
    _model(workflow)
    _ticket(workflow, 6, "web")
    _backend(workflow, 7, "scripts")
    _backend(workflow, 8, "docs")
    moment = _start_now()
    _room_since(workflow, moment)
    (_notes(workflow) / "last-start").write_text(f"{moment + 3600}\n")

    _pick(workflow, moment, "cloud")

    assert _labelled(workflow) == ["7", "8"]


def test_the_clock_going_back_frees_no_place_in_the_cloud(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, cloud_sessions=2)
    for number in range(7, 11):
        _backend(workflow, number, f"folder-{number}")
    moment = _start_now()

    _pick(workflow, moment, "cloud")
    _pick(workflow, moment - 7200, "cloud")
    _pick(workflow, moment + 7200, "cloud")

    assert _labelled(workflow) == ["7", "8"]


def test_a_missing_state_folder_still_starts_in_the_cloud(workflow: Workflow) -> None:
    _model(workflow)
    _backend(workflow, 7, "scripts")
    _backend(workflow, 8, "docs")
    moment = _start_now()
    shutil.rmtree(workflow.repo / ".local" / "workflow", ignore_errors=True)

    _pick(workflow, moment, "cloud")

    assert _labelled(workflow) == ["7", "8"]
    assert (_notes(workflow) / "cloud-pick-7").exists()


def test_machine_holds_with_a_missing_state_folder(workflow: Workflow) -> None:
    shutil.rmtree(workflow.repo / ".local" / "workflow", ignore_errors=True)

    done = workflow.run_python("ticket_starts.py", "machine-holds", str(workflow.repo))

    # No earlier look found room: the machine holds a start, and says why.
    assert done.returncode == 1, done.stdout + done.stderr
    assert "less than 10 minutes" in done.stdout
    assert (workflow.repo / ".local" / "workflow").is_dir()


def test_a_tick_with_no_state_folder_starts_the_cloud_ticket(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 7, "web")
    moment = _start_now()
    shutil.rmtree(workflow.repo / ".local" / "workflow", ignore_errors=True)
    workflow.loadavg_file.write_text(_OVERLOADED)

    _tick(workflow, moment, "auto")

    assert _labelled(workflow) == ["7"]
