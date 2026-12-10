"""Independent admission, interruption and concurrency probes for machine starts."""

import fcntl
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from workflow_harness import Workflow
from workflow.test_usage import _ANSWER, _answering, _credentials


@pytest.fixture(autouse=True)
def known_usage(workflow: Workflow) -> None:
    _credentials(workflow)
    _answering(workflow, json.dumps(_ANSWER))


def settings(workflow: Workflow, **values: object) -> None:
    file = workflow.repo / "shipline.json"
    file.write_text(json.dumps({**json.loads(file.read_text()), **values}))


def notes(workflow: Workflow) -> Path:
    folder = workflow.repo / ".local/workflow"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def ticket(workflow: Workflow, number: int, *, labelled: bool = False) -> None:
    workflow.add_pull_request(number, labels=("workflow",) if labelled else ())
    (workflow.state / f"body-{number}").write_text(
        f"Change backend scripts.\n\n## Files\nscripts/example-{number}.py\n"
    )


def high_load(workflow: Workflow) -> None:
    workflow.fake("nproc", "#!/bin/bash\necho 4\n")
    workflow.loadavg_file.write_text("10.00 10.00 10.00 1/100 1234\n")


def pick(workflow: Workflow, *, program: str = "codex") -> subprocess.CompletedProcess[str]:
    snapshot = workflow.root / "breaker-snapshot.json"
    env = {**workflow.env, "WORKFLOW_NOW": str(int(time.time()))}
    scripts = workflow.script.parent
    made = subprocess.run(
        [sys.executable, str(scripts / "tick_snapshot.py"), "create", str(snapshot)],
        cwd=workflow.repo, env=env, capture_output=True, text=True, timeout=30,
    )
    assert made.returncode == 0, made.stderr
    done = subprocess.run(
        [sys.executable, str(scripts / "ticket_starts.py"), "pick", str(workflow.repo),
         str(snapshot), program, "0"],
        cwd=workflow.repo, env=env, capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return done


def labelled(workflow: Workflow) -> list[str]:
    file = workflow.state / "labelled"
    return file.read_text().splitlines() if file.exists() else []


def start(workflow: Workflow, number: int, **env: str) -> subprocess.CompletedProcess[str]:
    return workflow.run("start", "worker", str(number), "medium", "codex",
                        env={"WORKFLOW_DEFER_START": "1", **env})


def seed_codex(workflow: Workflow, number: int, *, review: bool = False,
               bridge: bool = True) -> None:
    workflow.add_worktree(number, draft=not review)
    workflow.notes(number).mkdir(parents=True, exist_ok=True)
    name = f"{'review' if review else 'ticket'}-{number}"
    (workflow.notes(number) / f"{name}.codex").touch()
    workflow.running(f"codex-{number}")
    if bridge:
        workflow.running(name)


@pytest.mark.parametrize("backlog", [4, 6])
def test_one_tick_launches_four_at_two_point_five_load_per_processor(
    workflow: Workflow, backlog: int
) -> None:
    high_load(workflow)
    for number in range(21, 21 + backlog):
        ticket(workflow, number, labelled=True)
    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})
    assert [n for n in range(21, 21 + backlog) if workflow.is_running(f"codex-{n}")] == [21, 22, 23, 24]
    for number in range(21, 25):
        for name in (f"codex-{number}", f"ticket-{number}"):
            assert "CPUQuota=400%" in (workflow.state / "args" / name).read_text().splitlines()
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("bridge", [False, True], ids=["lost-bridge", "paired"])
@pytest.mark.parametrize("reserve,occupied,allowed", [(0, 2, 1), (0, 3, 0), (1, 1, 1),
                                                     (1, 2, 0), (3, 0, 0), (4, 0, 0)])
def test_real_sessions_and_reserve_edges(workflow: Workflow, bridge: bool,
                                         reserve: int, occupied: int, allowed: int) -> None:
    settings(workflow, codex_workers=3, codex_review_reserve=reserve)
    high_load(workflow)
    for number in range(11, 11 + occupied):
        seed_codex(workflow, number, review=number == 11, bridge=bridge)
    for number in (21, 22):
        ticket(workflow, number)
    pick(workflow)
    assert len(labelled(workflow)) == allowed
    # A later pick must count pending selections as well as running sessions.
    pick(workflow)
    assert len(labelled(workflow)) == allowed
    room = workflow.run("room", "codex")
    assert room.returncode == (0 if occupied < 3 - reserve else 1)


@pytest.mark.parametrize("pressure,allowed", [("9.999", True), ("10.000", True),
                                             ("10.001", False)])
def test_memory_pressure_line_controls_both_selection_and_launch(
    workflow: Workflow, pressure: str, allowed: bool
) -> None:
    high_load(workflow)
    workflow.pressure_file.write_text(f"some avg10=0.00 avg60={pressure} avg300=0.00 total=1\n")
    ticket(workflow, 21)
    pick(workflow)
    assert bool(labelled(workflow)) == allowed
    done = start(workflow, 21)
    assert done.returncode == (0 if allowed else 75), done.stderr
    assert workflow.is_running("codex-21") == allowed
    if not allowed:
        assert "memory is short" in done.stderr


@pytest.mark.parametrize("used,allowed", [(499999, True), (500000, True), (500001, False)])
def test_swap_line_controls_codex_admission(workflow: Workflow, used: int, allowed: bool) -> None:
    high_load(workflow)
    workflow.swaps_file.write_text(
        f"Filename Type Size Used Priority\nexample-swap file 1000000 {used} -2\n"
    )
    ticket(workflow, 21)
    done = start(workflow, 21)
    assert done.returncode == (0 if allowed else 75), done.stderr
    assert workflow.is_running("codex-21") == allowed


def test_claude_waits_for_load_while_codex_launches(workflow: Workflow) -> None:
    high_load(workflow)
    for number in (21, 22):
        ticket(workflow, number)
    claude = workflow.run("start", "worker", "21", "medium", "opus",
                          env={"WORKFLOW_DEFER_START": "1"})
    assert claude.returncode == 75
    assert "processors are overloaded" in claude.stderr
    assert not workflow.is_running("ticket-21")
    assert start(workflow, 22).returncode == 0


def test_two_ticks_share_one_batch_budget(workflow: Workflow) -> None:
    settings(workflow, codex_workers=8, codex_review_reserve=2, machine_starts_per_tick=2)
    high_load(workflow)
    for number in range(21, 27):
        ticket(workflow, number, labelled=True)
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


def test_review_uses_reserved_place_then_total_count_blocks_workers(workflow: Workflow) -> None:
    from workflow.test_conflict_review import _codex_conflict

    _codex_conflict(workflow)
    settings(workflow, codex_workers=2, codex_review_reserve=1)
    high_load(workflow)
    seed_codex(workflow, 11)
    workflow.add_worktree(21)
    worker = start(workflow, 21)
    assert worker.returncode == 75
    assert "review reserve" in worker.stderr
    review = workflow.run("start", "review", "7", env={"WORKFLOW_DEFER_START": "1"})
    assert review.returncode == 0, review.stderr
    assert workflow.is_running("codex-7")
    worker = start(workflow, 21)
    assert worker.returncode == 75
    assert "Codex count full (2/2)" in worker.stderr


def test_zero_batch_budget_selects_nothing(workflow: Workflow) -> None:
    settings(workflow, machine_starts_per_tick=0)
    high_load(workflow)
    ticket(workflow, 21)
    done = pick(workflow)
    assert labelled(workflow) == []
    assert "0 machine starts a tick at most" in done.stdout


@pytest.mark.parametrize("stage", ["codex-21", "ticket-21"])
def test_partial_launch_failure_does_not_spend_a_place_or_batch_budget(
    workflow: Workflow, stage: str
) -> None:
    settings(workflow, codex_workers=1, codex_review_reserve=0, machine_starts_per_tick=1)
    for number in (21, 22):
        workflow.add_worktree(number)
    snapshot = workflow.root / "breaker-sessions"
    (workflow.state / f"refuse-launch-{stage}").touch()
    failed = start(workflow, 21, WORKFLOW_SESSION_SNAPSHOT=str(snapshot))
    assert failed.returncode != 0
    assert not workflow.is_running("codex-21"), "failed start left its Codex process running"
    assert not workflow.is_running("ticket-21"), "failed start left its bridge running"
    good = start(workflow, 22, WORKFLOW_SESSION_SNAPSHOT=str(snapshot))
    assert good.returncode == 0, good.stderr
    assert snapshot.with_suffix(".codex-starts").read_text().strip() == "1"
    assert workflow.is_running("codex-22")


def test_held_launch_lock_defers_without_leaking_capacity(workflow: Workflow) -> None:
    settings(workflow, codex_workers=1, codex_review_reserve=0)
    workflow.add_worktree(21)
    with (notes(workflow) / "codex-start.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        done = start(workflow, 21)
        assert done.returncode == 75
        assert "another Codex start is under way" in done.stderr
    assert start(workflow, 21).returncode == 0


@pytest.mark.parametrize("reason", ["count", "reserve", "memory"])
def test_actual_pick_wait_reason_reaches_wake(workflow: Workflow, reason: str) -> None:
    high_load(workflow)
    expected = {"count": "Codex count full (0/0)",
                "reserve": "Codex review reserve (2 places of 2)",
                "memory": "memory is short"}[reason]
    if reason == "count":
        settings(workflow, codex_workers=0, codex_review_reserve=0)
    elif reason == "reserve":
        settings(workflow, codex_workers=2, codex_review_reserve=2)
    else:
        workflow.pressure_file.write_text("some avg10=0 avg60=10.001 avg300=0 total=1\n")
    ticket(workflow, 21)
    pick(workflow)
    assert labelled(workflow) == []
    workflow.orchestrator("idle")
    done = workflow.run_script("wake", env={"WORKFLOW_WORKER_PROGRAM": "codex"})
    assert done.returncode == 0, done.stderr
    assert any(f"21 waits: the machine ({expected})" in message for message in workflow.sent())


def config_json(workflow: Workflow) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(workflow.script.parent / "workflow_config.py"), "json",
         str(workflow.repo)], cwd=workflow.repo, env=workflow.env,
        capture_output=True, text=True, timeout=15,
    )


def test_missing_settings_keep_documented_defaults(workflow: Workflow) -> None:
    file = workflow.repo / "shipline.json"
    values = json.loads(file.read_text())
    for key in ("codex_workers", "codex_review_reserve", "machine_starts_per_tick", "session_cpu_percent"):
        values.pop(key, None)
    file.write_text(json.dumps(values))
    done = subprocess.run(
        [sys.executable, str(workflow.script.parent / "workflow_config.py"), "shell",
         str(workflow.repo)], cwd=workflow.repo, env=workflow.env,
        capture_output=True, text=True, timeout=15,
    )
    assert done.returncode == 0, done.stderr
    for assignment in ("SHIPLINE_CODEX_WORKERS=8", "SHIPLINE_CODEX_REVIEW_RESERVE=2",
                       "SHIPLINE_MACHINE_STARTS_PER_TICK=4", "SHIPLINE_SESSION_CPU_PERCENT=400"):
        assert assignment in done.stdout.splitlines()


@pytest.mark.parametrize("key,value", [
    (key, value)
    for key in ("codex_workers", "codex_review_reserve", "machine_starts_per_tick")
    for value in (-1, 1001, False, None, 4.0, "4")
] + [("session_cpu_percent", value) for value in (0, -1, 10001, True, None, 400.0, "400")])
def test_out_of_range_or_wrong_type_settings_fail_closed(
    workflow: Workflow, key: str, value: object
) -> None:
    settings(workflow, **{key: value})
    done = config_json(workflow)
    assert done.returncode != 0
    assert key in done.stderr
    assert "whole number" in done.stderr


@pytest.mark.parametrize("percent", [1, 333, 10000])
def test_cpu_quota_edges_reach_both_scopes(workflow: Workflow, percent: int) -> None:
    settings(workflow, session_cpu_percent=percent)
    ticket(workflow, 21)
    done = start(workflow, 21)
    assert done.returncode == 0, done.stderr
    for name in ("codex-21", "ticket-21"):
        assert f"CPUQuota={percent}%" in (workflow.state / "args" / name).read_text().splitlines()
