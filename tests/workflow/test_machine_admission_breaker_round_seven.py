"""Check recovery and wait reporting when several admission limits interact."""

import fcntl

import pytest
from workflow.test_machine_admission_breaker import (
    high_load,
    known_usage,
    labelled,
    notes,
    pick,
    seed_codex,
    settings,
    ticket,
)
from workflow.test_machine_admission_breaker_round_six import tick_env
from workflow_harness import Workflow


@pytest.mark.parametrize("retry", ["bridge-refused", "memory-wait"])
def test_the_wake_drops_a_provisional_starter_when_the_retry_does_not_launch(
    workflow: Workflow, retry: str,
) -> None:
    high_load(workflow)
    ticket(workflow, 21)
    pick(workflow)
    assert labelled(workflow) == ["21"]

    provisional = "21 started elsewhere (start in progress)"
    with (notes(workflow) / "start-21.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        held = workflow.run_script("tick", env=tick_env(23))
    assert held.returncode == 0, held.stderr
    assert any(provisional in event.read_text()
               for event in (notes(workflow) / "ticket-starts.pending").glob("*.json"))
    assert not workflow.sent()

    if retry == "bridge-refused":
        (workflow.state / "refuse-launch-ticket-21").touch()
    else:
        workflow.pressure_file.write_text("some avg10=0 avg60=10.001 avg300=0 total=1\n")
    retried = workflow.run_script("tick", env=tick_env(23, 15))
    if retry == "bridge-refused":
        assert retried.returncode == 1
        assert workflow.calls("tmux codex-21 new-session")
        assert workflow.calls("tmux ticket-21 new-session")
    else:
        assert retried.returncode == 0, retried.stderr
        assert "memory is short" in retried.stderr
    assert not workflow.is_running("codex-21")
    assert not workflow.is_running("ticket-21")

    workflow.orchestrator("idle")
    wake = workflow.run_script("wake", env=tick_env(23, 30))
    assert wake.returncode == 0, wake.stderr
    told = "\n".join(workflow.sent())
    assert provisional not in told, "wake still says the finished attempt is in progress"
    if retry == "memory-wait":
        assert "21 waits: the machine (memory is short)" in told


@pytest.mark.parametrize("reserve", [0, 1], ids=["count-full", "review-reserve"])
def test_pick_reports_the_same_wait_as_room_when_memory_and_count_both_hold(
    workflow: Workflow, reserve: int,
) -> None:
    settings(workflow, codex_workers=1 + reserve, codex_review_reserve=reserve)
    high_load(workflow)
    seed_codex(workflow, 11)
    ticket(workflow, 21)
    workflow.pressure_file.write_text("some avg10=0 avg60=10.001 avg300=0 total=1\n")

    room = workflow.run("room", "codex", "--worker", "21")
    assert room.returncode == 1
    assert room.stdout.strip() == "memory is short"
    pick(workflow)
    assert labelled(workflow) == []

    workflow.orchestrator("idle")
    wake = workflow.run_script("wake", env=tick_env(23))
    assert wake.returncode == 0, wake.stderr
    [check_in] = workflow.sent()
    _, separator, starts = check_in.partition("Ticket starts by the tick: ")
    assert separator, "wake omitted the pending start"
    reported = starts.splitlines()[0]
    assert reported == f"21 waits: the machine ({room.stdout.strip()})."


def test_a_pick_rerouted_to_claude_releases_its_codex_place(workflow: Workflow) -> None:
    settings(workflow, codex_workers=2, codex_review_reserve=1)
    high_load(workflow)
    ticket(workflow, 21)
    pick(workflow)
    assert labelled(workflow) == ["21"]
    (notes(workflow) / "worker-program-21").write_text("claude\n")
    ticket(workflow, 22)

    tick = workflow.run_script("tick", env=tick_env(23))

    assert tick.returncode == 0, tick.stderr
    # Gone to local Claude, the pick waits on Claude's pacing, which the load holds.
    assert "21 waits: memory or load is over the ceilings" in tick.stdout
    assert not workflow.is_running("ticket-21")
    assert not workflow.is_running("codex-21")
    assert workflow.run("room", "codex").returncode == 0
    selected = labelled(workflow)
    assert "22" in selected, "the Claude pick still holds the only Codex worker place"


def test_a_bridge_refusal_during_a_hot_tick_leaves_the_batch_slot_for_another_pick(
    workflow: Workflow,
) -> None:
    settings(workflow, codex_workers=5, codex_review_reserve=2, machine_starts_per_tick=3)
    high_load(workflow)
    workflow.pressure_file.write_text("some avg10=0 avg60=9.999 avg300=0 total=1\n")
    for number in range(21, 26):
        ticket(workflow, number, labelled=True)
    (workflow.state / "refuse-launch-ticket-22").touch()

    tick = workflow.run_script("tick", env=tick_env(23))

    assert tick.returncode == 1
    assert workflow.calls("tmux ticket-22 new-session")
    assert [number for number in range(21, 26) if workflow.is_running(f"codex-{number}")] == [21, 23, 24]
    assert not workflow.is_running("ticket-22")
