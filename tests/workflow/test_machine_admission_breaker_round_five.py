"""Exercise Codex admission and wake recovery across interrupted ticks."""

import json
import shlex
import sys

import pytest
from workflow_harness import Workflow
from workflow.test_machine_admission_breaker import (
    high_load,
    known_usage,
    labelled,
    notes,
    pick,
    settings,
    ticket,
)
from workflow.test_usage import _ANSWER, _usage_answer
from workflow.test_wake import _at


def tick_env(hour: int, minute: int = 0, *, program: str = "codex") -> dict[str, str]:
    return {**_at(hour, minute), "WORKFLOW_WORKER_PROGRAM": program}


def pressure(workflow: Workflow, avg60: str) -> None:
    workflow.pressure_file.write_text(f"some avg10=0 avg60={avg60} avg300=0 total=1\n")


def test_a_high_load_batch_refills_after_a_memory_wait_up_to_the_review_reserve(
    workflow: Workflow,
) -> None:
    settings(workflow, codex_workers=7, codex_review_reserve=2, machine_starts_per_tick=4)
    high_load(workflow)
    for number in range(21, 27):
        ticket(workflow, number)
    pick(workflow)
    assert labelled(workflow) == ["21", "22", "23", "24"]
    workflow.orchestrator("idle")

    first = workflow.run_script("tick", env=tick_env(23))

    assert first.returncode == 0, first.stderr
    assert all(workflow.is_running(f"codex-{number}") for number in range(21, 25))
    assert labelled(workflow) == ["21", "22", "23", "24", "25"]
    assert (notes(workflow) / "machine-pick-25").is_file()

    pressure(workflow, "10.001")
    blocked = workflow.run_script("tick", env=tick_env(23, 20))

    assert blocked.returncode == 0, blocked.stderr
    assert not workflow.is_running("codex-25")
    assert (notes(workflow) / "machine-pick-25").is_file()
    assert any("25 waits: the machine (memory is short)" in message for message in workflow.sent())

    pressure(workflow, "9.999")
    retried = workflow.run_script("tick", env=tick_env(23, 40))

    assert retried.returncode == 0, retried.stderr
    assert workflow.is_running("codex-25")
    assert not workflow.is_running("codex-26")
    assert "26" not in labelled(workflow)
    assert any("26 waits: the machine (Codex review reserve (2 places of 7))" in message
               for message in workflow.sent())


@pytest.mark.parametrize("selection", ["codex", "cloud"])
def test_wake_recovers_a_manual_launch_interrupted_before_confirmation(
    workflow: Workflow, selection: str,
) -> None:
    settings(workflow, codex_workers=4, codex_review_reserve=1)
    high_load(workflow)
    _usage_answer(workflow, _ANSWER, "cache")
    ticket(workflow, 21)
    pick(workflow, program=selection)
    assert labelled(workflow) == ["21"]
    reservation = notes(workflow) / f"{'machine' if selection == 'codex' else 'cloud'}-pick-21"
    initial_reservation = reservation.read_text()
    workflow.fake(
        "python3",
        '#!/bin/bash\n'
        'if [[ $2 == */ticket_starts.py && $3 == confirm-worker-launch ]]; then exit 42; fi\n'
        f'exec {shlex.quote(sys.executable)} "$@"\n',
    )

    manual = workflow.run("start", "worker", "21", "medium", "codex")

    assert manual.returncode == 42, manual.stdout + manual.stderr
    assert workflow.is_running("codex-21")
    assert workflow.is_running("ticket-21")
    assert reservation.read_text() == initial_reservation

    workflow.orchestrator("idle")
    done = workflow.run_script("tick", env=tick_env(23, program="auto"))

    assert done.returncode == 0, done.stderr
    assert len(workflow.calls("tmux codex-21 new-session")) == 1
    [check_in] = workflow.sent()
    start_notices = check_in.partition("Ticket starts by the tick: ")[2].partition("\n")[0]
    assert "21 started elsewhere" in start_notices
    assert "in the cloud: 21" not in start_notices
    assert not reservation.exists()


def test_wake_replaces_an_undelivered_memory_wait_when_manual_start_succeeds(
    workflow: Workflow,
) -> None:
    high_load(workflow)
    ticket(workflow, 21)
    pick(workflow)
    assert labelled(workflow) == ["21"]
    pressure(workflow, "10.001")
    wait_line = "21 waits: the machine (memory is short)"

    blocked = workflow.run_script("tick", env=tick_env(23))

    assert blocked.returncode == 0, blocked.stderr
    assert not workflow.is_running("codex-21")
    assert not workflow.sent()
    pending = notes(workflow) / "ticket-starts.pending"
    assert any(wait_line in json.loads(event.read_text())["lines"] for event in pending.glob("*.json"))

    pressure(workflow, "9.999")
    manual = workflow.run("start", "worker", "21", "medium", "codex")
    assert manual.returncode == 0, manual.stderr
    workflow.orchestrator("idle")
    retried = workflow.run_script("tick", env=tick_env(23, 30))

    assert retried.returncode == 0, retried.stderr
    [check_in] = workflow.sent()
    assert "21 started elsewhere (priority medium)" in check_in
    assert wait_line not in check_in, "the check-in also says the running worker waits for memory"
