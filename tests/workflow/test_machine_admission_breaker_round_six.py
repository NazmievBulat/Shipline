"""Sixth pass: reserved places on a shrunk ceiling, and who the wake says started a pick."""

import fcntl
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
from workflow.test_wake import _at


def tick_env(hour: int, minute: int = 0) -> dict[str, str]:
    return {**_at(hour, minute), "WORKFLOW_WORKER_PROGRAM": "codex"}


@pytest.mark.parametrize("picks", ["kept", "control-without-picks"])
def test_picks_stranded_by_a_shrunk_ceiling_do_not_take_the_review_reserve(
    workflow: Workflow, picks: str,
) -> None:
    """Two picks fit 4 places with 2 kept for reviews. The owner then lowers the count to 2.

    The picks can never launch (both places are the reserve), so the places kept free for
    reviews must still go to a review; nothing running will end to free them.
    """
    from workflow.test_conflict_review import _codex_conflict

    settings(workflow, codex_workers=4, codex_review_reserve=2)
    high_load(workflow)
    for number in (21, 22):
        ticket(workflow, number)
    pick(workflow)
    assert labelled(workflow) == ["21", "22"]
    settings(workflow, codex_workers=2, codex_review_reserve=2)

    ticked = workflow.run_script("tick", env=tick_env(23))
    assert ticked.returncode == 0, ticked.stderr
    assert not workflow.is_running("codex-21") and not workflow.is_running("codex-22")
    assert "Codex review reserve (2 places of 2)" in ticked.stdout + ticked.stderr
    # The tick keeps both picks: their pull requests are still labelled drafts.
    assert (notes(workflow) / "machine-pick-21").is_file()
    assert (notes(workflow) / "machine-pick-22").is_file()

    if picks != "kept":
        for number in (21, 22):
            (notes(workflow) / f"machine-pick-{number}").unlink()
    _codex_conflict(workflow)
    review = workflow.run("start", "review", "7", env={"WORKFLOW_DEFER_START": "1"})

    assert workflow.is_running("codex-7"), (
        "a review found no Codex place although nothing runs and both places are its reserve: "
        + review.stderr.strip()
    )


def test_a_failed_start_elsewhere_does_not_leave_the_ticks_own_start_reported_as_elsewhere(
    workflow: Workflow,
) -> None:
    """Another start holds the pick's lock during one tick, then gives up without launching.

    The next tick launches the worker itself. The check-in must not tell the orchestrator that
    the ticket started elsewhere.
    """
    high_load(workflow)
    ticket(workflow, 21)
    pick(workflow)
    assert labelled(workflow) == ["21"]

    with (notes(workflow) / "start-21.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        held = workflow.run_script("tick", env=tick_env(23))
    assert held.returncode == 0, held.stderr
    assert not workflow.is_running("codex-21")
    assert not workflow.sent()

    workflow.orchestrator("idle")
    ticked = workflow.run_script("tick", env=tick_env(23, 30))

    assert ticked.returncode == 0, ticked.stderr
    assert workflow.is_running("codex-21")
    [check_in] = workflow.sent()
    assert "started 21 (priority medium)" in check_in
    assert "21 started elsewhere" not in check_in, (
        "the tick launched 21 itself, yet the check-in says it started elsewhere"
    )


def test_a_manual_launch_that_fails_after_noting_itself_leaves_the_tick_its_own_start(
    workflow: Workflow,
) -> None:
    """A manual start notes itself, then its launch fails. The tick launches the pick and is
    interrupted before it records the launch. The next tick reports the tick's start."""
    high_load(workflow)
    ticket(workflow, 21)
    pick(workflow)
    assert labelled(workflow) == ["21"]
    original = workflow.state / "breaker-original-tmux"
    original.write_text((workflow.bin / "tmux").read_text())
    flag = workflow.state / "breaker-fail-launch"
    flag.touch()
    workflow.fake(
        "tmux",
        "#!/bin/bash\n"
        f'if [[ -e {shlex.quote(str(flag))} && " $* " == *" new-session "* &&'
        ' " $* " == *codex-21* ]]; then\n'
        f"  rm -f {shlex.quote(str(flag))}; exit 1\n"
        "fi\n"
        f'exec bash {shlex.quote(str(original))} "$@"\n',
    )

    manual = workflow.run("start", "worker", "21", "medium", "codex")
    assert manual.returncode != 0, manual.stdout + manual.stderr
    assert not workflow.is_running("codex-21")

    workflow.fake(
        "python3",
        "#!/bin/bash\n"
        'if [[ $2 == */ticket_starts.py && $3 == confirm-worker-launch ]]; then exit 42; fi\n'
        f'exec {shlex.quote(sys.executable)} "$@"\n',
    )
    interrupted = workflow.run_script("tick", env=tick_env(23))
    assert workflow.is_running("codex-21"), interrupted.stdout + interrupted.stderr
    (workflow.bin / "python3").unlink()

    workflow.orchestrator("idle")
    ticked = workflow.run_script("tick", env=tick_env(23, 30))

    assert ticked.returncode == 0, ticked.stderr
    assert len(workflow.calls("tmux codex-21 new-session")) >= 1
    told = "\n".join(workflow.sent())
    assert "started 21 (priority medium)" in told, told
    assert "21 started elsewhere" not in told
