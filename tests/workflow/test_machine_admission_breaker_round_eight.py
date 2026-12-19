"""Eighth pass: a selected worker whose ticket has no `worker-program-N` record.

The orchestrator writes `worker-program-N` only when it overrides a ticket's program, so a
selected Codex worker normally has none. Every probe here is that ordinary case. Each probe
with a `record` parameter also runs with the record present, as a control.
"""

import subprocess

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

RECORD = pytest.mark.parametrize("record", [False, True], ids=["no-record", "record-codex"])


def _pick_without_record(workflow: Workflow, *numbers: int, record: bool) -> None:
    for number in numbers:
        ticket(workflow, number)
    pick(workflow)
    assert labelled(workflow) == [str(n) for n in numbers]
    for number in numbers:
        assert (notes(workflow) / f"machine-pick-{number}").read_text() == "medium\n"
        if record:
            (notes(workflow) / f"worker-program-{number}").write_text("codex\n")
        else:
            assert not (notes(workflow) / f"worker-program-{number}").exists()


def _bash_version() -> str:
    return subprocess.run(["bash", "-c", "echo $BASH_VERSION"], capture_output=True,
                          text=True, check=True).stdout.strip()


@RECORD
def test_occupancy_counts_selected_workers_without_a_program_record(
    workflow: Workflow, record: bool,
) -> None:
    settings(workflow, codex_workers=4, codex_review_reserve=1)
    high_load(workflow)
    _pick_without_record(workflow, 21, 22, record=record)

    other = workflow.run("codex-worker-occupancy", "23")
    own = workflow.run("codex-worker-occupancy", "21")

    assert (other.returncode, other.stdout.strip()) == (0, "2"), (
        f"bash {_bash_version()}: occupancy for an unselected ticket died silently "
        f"(status {other.returncode}, output {other.stdout!r}, error {other.stderr!r})"
    )
    # A selected ticket's own probe leaves the other picks out by design.
    assert (own.returncode, own.stdout.strip()) == (0, "0"), (
        f"bash {_bash_version()}: occupancy for a selected ticket died silently "
        f"(status {own.returncode}, output {own.stdout!r}, error {own.stderr!r})"
    )


@RECORD
def test_room_for_another_worker_counts_the_selected_places(
    workflow: Workflow, record: bool,
) -> None:
    settings(workflow, codex_workers=2, codex_review_reserve=0)
    high_load(workflow)
    _pick_without_record(workflow, 21, 22, record=record)

    room = workflow.run("room", "codex", "--worker", "23")

    assert room.returncode != 0, "two picks fill both places, yet room says another worker fits"
    assert "Codex count full (2/2)" in room.stdout, room.stdout + room.stderr


@RECORD
def test_a_direct_start_waits_while_selected_workers_hold_every_place(
    workflow: Workflow, record: bool,
) -> None:
    settings(workflow, codex_workers=2, codex_review_reserve=0)
    high_load(workflow)
    _pick_without_record(workflow, 21, 22, record=record)
    ticket(workflow, 23, labelled=True)

    done = start(workflow, 23)

    assert not workflow.is_running("codex-23"), (
        "a direct start took a place both selected workers hold: " + done.stderr
    )
    assert done.returncode == 75, done.stderr


@RECORD
def test_a_review_waits_while_selected_workers_hold_every_place(
    workflow: Workflow, record: bool,
) -> None:
    settings(workflow, codex_workers=2, codex_review_reserve=0)
    high_load(workflow)
    _pick_without_record(workflow, 21, 22, record=record)

    room = workflow.run("room", "codex", "--review")

    assert room.returncode != 0, "a review would take a place both selected workers hold"
    assert "Codex count full (2/2)" in room.stdout, room.stdout + room.stderr


@RECORD
def test_an_auto_tick_launches_a_selected_worker(workflow: Workflow, record: bool) -> None:
    from workflow.test_usage import _ANSWER, _usage_answer

    settings(workflow, codex_workers=3, codex_review_reserve=1)
    high_load(workflow)
    _usage_answer(workflow, _ANSWER, "cache")
    _pick_without_record(workflow, 21, record=record)
    workflow.orchestrator("idle")

    done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "auto"})

    assert workflow.is_running("codex-21"), (
        f"bash {_bash_version()}: the selected worker did not launch\n" + done.stdout
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "step exited with status 1 without an error line" not in done.stdout


def test_an_auto_tick_does_not_stall_behind_a_selected_worker(workflow: Workflow) -> None:
    from workflow.test_usage import _ANSWER, _usage_answer

    settings(workflow, codex_workers=4, codex_review_reserve=1)
    high_load(workflow)
    _usage_answer(workflow, _ANSWER, "cache")
    _pick_without_record(workflow, 21, record=False)
    ticket(workflow, 22, labelled=True)
    workflow.orchestrator("idle")

    outputs = []
    for hour in (21, 22, 23):
        done = workflow.run_script("tick", env={**_at(hour), "WORKFLOW_WORKER_PROGRAM": "auto"})
        outputs.append(f"status {done.returncode}: {done.stdout.strip()}")

    started = [n for n in (21, 22) if workflow.is_running(f"codex-{n}")
               or workflow.is_running(f"ticket-{n}")]
    assert 21 in started, (
        f"bash {_bash_version()}: three auto ticks never launched the selected worker 21 "
        f"with places free (started: {started})\n"
        + "\n".join(outputs)
    )
