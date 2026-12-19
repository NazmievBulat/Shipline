"""Ninth pass: the tick's launch counter and the file reads that a `set -e` shell makes.

Round nine changed how `session` reads the tick's launch counter and the pick records: a
counter without a trailing newline, an installation with no state folder yet, a pick record
cut short. Each probe asks only whether a start goes ahead or waits, which is what the
counter and the records decide.
"""

import subprocess
import time

import pytest
from workflow.test_machine_admission_breaker import (
    high_load,
    known_usage,
    labelled,
    notes,
    pick,
    settings,
    start,
    ticket,
)
from workflow.test_wake import _at
from workflow_harness import Workflow


def _bash_version() -> str:
    return subprocess.run(["bash", "-c", "echo $BASH_VERSION"], capture_output=True,
                          text=True, check=True).stdout.strip()


def _tick_folder(workflow: Workflow) -> tuple[str, object]:
    folder = workflow.root / "breaker-tick"
    folder.mkdir(exist_ok=True)
    return str(folder / "sessions"), folder / "sessions.codex-starts"


# A counter the tick wrote is "N\n"; one cut short or written by another tool has no newline.
@pytest.mark.parametrize("written,goes_ahead,after", [
    ("0", True, "1"),
    ("3", True, "4"),
    ("3\n", True, "4"),
    ("4", False, "4"),
    ("4\n", False, "4\n"),
    ("9", False, "9"),
], ids=["0-bare", "3-bare", "3-line", "4-bare", "4-line", "9-bare"])
def test_the_launch_counter_decides_with_or_without_a_newline(
    workflow: Workflow, written: str, goes_ahead: bool, after: str,
) -> None:
    settings(workflow, codex_workers=8, codex_review_reserve=0, machine_starts_per_tick=4)
    high_load(workflow)
    ticket(workflow, 21, labelled=True)
    snapshot, counter = _tick_folder(workflow)
    counter.write_text(written)

    done = start(workflow, 21, WORKFLOW_SESSION_SNAPSHOT=snapshot)

    assert workflow.is_running("codex-21") == goes_ahead, (
        f"bash {_bash_version()}: counter {written!r} with 4 a tick: status {done.returncode}\n"
        + done.stderr
    )
    if goes_ahead:
        assert done.returncode == 0, done.stderr
        assert counter.read_text().strip() == after
    else:
        assert done.returncode == 75, done.stderr
        assert "4 machine starts a tick at most" in done.stderr
        assert counter.read_text() == (after if after.endswith("\n") else written)


@pytest.mark.parametrize("written", ["3", "3\n"], ids=["bare", "line"])
def test_room_reads_the_counter_as_the_launch_does(workflow: Workflow, written: str) -> None:
    settings(workflow, codex_workers=8, codex_review_reserve=0, machine_starts_per_tick=4)
    high_load(workflow)
    snapshot, counter = _tick_folder(workflow)
    counter.write_text(written)

    room = workflow.run("room", "codex", "--launch", "21",
                        env={"WORKFLOW_SESSION_SNAPSHOT": snapshot})
    assert (room.returncode, room.stdout.strip()) == (0, "room for a start"), (
        f"bash {_bash_version()}: " + room.stdout + room.stderr
    )

    counter.write_text(written.replace("3", "4"))
    room = workflow.run("room", "codex", "--launch", "21",
                        env={"WORKFLOW_SESSION_SNAPSHOT": snapshot})
    assert room.returncode == 1, room.stdout + room.stderr
    assert "4 machine starts a tick at most" in room.stdout


def test_a_fresh_installation_has_room_and_starts_codex(workflow: Workflow) -> None:
    settings(workflow, codex_workers=4, codex_review_reserve=1)
    high_load(workflow)
    folder = workflow.repo / ".local/workflow"
    if folder.exists():
        for path in sorted(folder.rglob("*"), reverse=True):
            path.unlink() if not path.is_dir() else path.rmdir()
        folder.rmdir()

    occupancy = workflow.run("codex-worker-occupancy", "21")
    room_worker = workflow.run("room", "codex", "--worker", "21")
    room_review = workflow.run("room", "codex", "--review")

    assert (occupancy.returncode, occupancy.stdout.strip()) == (0, "0"), (
        f"bash {_bash_version()}: {occupancy.returncode} {occupancy.stdout!r} {occupancy.stderr!r}"
    )
    assert room_worker.returncode == 0, room_worker.stdout + room_worker.stderr
    assert room_review.returncode == 0, room_review.stdout + room_review.stderr

    ticket(workflow, 21, labelled=True)
    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})
    assert workflow.is_running("codex-21"), done.stdout + done.stderr


def test_back_to_back_ticks_each_launch_a_batch_with_no_spacing(workflow: Workflow) -> None:
    settings(workflow, codex_workers=8, codex_review_reserve=0, machine_starts_per_tick=2)
    high_load(workflow)
    for number in range(21, 27):
        ticket(workflow, number, labelled=True)
    now = int(time.time())
    # A start a moment ago, here and by another installation on the machine.
    (notes(workflow) / "last-start").write_text(f"{now}\n")
    machine = workflow.root / "home/.local/state/workflow"
    home = workflow.env.get("HOME")
    if home:
        machine = type(workflow.root)(home) / ".local/state/workflow"
    machine.mkdir(parents=True, exist_ok=True)
    (machine / "last-start").write_text(f"{now} example-app\n")

    outputs = []
    counts = []
    for offset in (0, 60):
        done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex",
                                                "WORKFLOW_NOW": str(now + offset)})
        outputs.append(f"status {done.returncode}: {done.stdout.strip()} {done.stderr.strip()}")
        counts.append(sum(workflow.is_running(f"codex-{n}") for n in range(21, 27)))

    assert counts == [2, 4], "\n".join(outputs)


def test_a_cut_short_pick_record_does_not_hold_a_place_forever(workflow: Workflow) -> None:
    """A pick record emptied by an interrupted write either launches or frees its place."""
    settings(workflow, codex_workers=1, codex_review_reserve=0)
    high_load(workflow)
    ticket(workflow, 21)
    pick(workflow)
    assert labelled(workflow) == ["21"]
    (notes(workflow) / "machine-pick-21").write_text("")

    outputs = []
    for hour in (21, 22):
        done = workflow.run_script("tick", env={**_at(hour), "WORKFLOW_WORKER_PROGRAM": "codex"})
        outputs.append(f"status {done.returncode}: {done.stdout.strip()} {done.stderr.strip()}")
        if workflow.is_running("codex-21"):
            break

    if not workflow.is_running("codex-21"):
        room = workflow.run("room", "codex", "--worker", "22")
        assert room.returncode == 0, (
            "an emptied pick record neither launched nor freed the only place: "
            + room.stdout + "\n" + "\n".join(outputs)
        )


@pytest.mark.parametrize("reason,holds", [
    ("count", False), ("reserve", False), ("memory", True),
])
def test_only_a_memory_wait_holds_a_later_claude_review(
    workflow: Workflow, reason: str, holds: bool,
) -> None:
    """A Codex worker that waits on its count or the reserve leaves a later local review alone."""
    if reason == "count":
        settings(workflow, codex_workers=0, codex_review_reserve=0)
    elif reason == "reserve":
        settings(workflow, codex_workers=2, codex_review_reserve=2)
    else:
        workflow.pressure_file.write_text("some avg10=0 avg60=10.001 avg300=0 total=1\n")
    # The processors are idle: a Claude start waits on nothing but memory here.
    workflow.loadavg_file.write_text("0.10 0.10 0.10 1/100 1234\n")
    ticket(workflow, 8, labelled=True)
    workflow.add_pull_request(9, draft=False)

    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})

    assert not workflow.is_running("codex-8"), done.stdout
    assert workflow.is_running("review-9") != holds, (
        f"a Codex {reason} wait {'did not hold' if holds else 'held'} the later review\n"
        + done.stdout + done.stderr
    )
