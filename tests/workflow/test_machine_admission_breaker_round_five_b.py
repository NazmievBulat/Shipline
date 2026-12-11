"""Second pass on reserved Codex places: reviews, races, killed starts and CPU quotas."""

import os
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from workflow_harness import Workflow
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


def test_a_codex_review_does_not_take_a_selected_workers_reserved_place(
    workflow: Workflow,
) -> None:
    from workflow.test_conflict_review import _codex_conflict

    settings(workflow, codex_workers=1, codex_review_reserve=0)
    high_load(workflow)
    ticket(workflow, 21)
    pick(workflow)
    assert labelled(workflow) == ["21"]
    assert (notes(workflow) / "machine-pick-21").read_text() == "medium\n"
    _codex_conflict(workflow)

    review = workflow.run("start", "review", "7", env={"WORKFLOW_DEFER_START": "1"})
    worker = start(workflow, 21)

    launched = [name for name in ("codex-7", "codex-21") if workflow.is_running(name)]
    assert launched == ["codex-21"], (
        "the review took the only Codex place the pick had reserved for ticket 21: "
        + worker.stderr.strip()
    )
    assert review.returncode == 75, review.stderr
    assert "Codex count full (1/1)" in review.stderr


def _hold_setup_for(workflow: Workflow, number: int) -> None:
    original = workflow.state / "breaker-original-setup"
    original.write_text((workflow.bin / "worktree-setup").read_text())
    workflow.fake(
        "worktree-setup",
        '#!/bin/bash\n'
        f'if [[ $PWD == */ticket-{number} && ! -e "@STATE@/breaker-setup-free" ]]; then\n'
        '  touch "@STATE@/breaker-in-setup"\n'
        '  while :; do /bin/sleep 0.05; done\n'
        'fi\n'
        'exec bash "@STATE@/breaker-original-setup" "$@"\n',
    )


@pytest.mark.parametrize("program", ["codex", "auto"])
def test_a_manual_start_killed_in_setup_leaves_the_selected_worker_to_the_tick(
    workflow: Workflow, program: str,
) -> None:
    from workflow.test_usage import _ANSWER, _usage_answer

    settings(workflow, codex_workers=3, codex_review_reserve=1)
    high_load(workflow)
    _usage_answer(workflow, _ANSWER, "cache")
    ticket(workflow, 21)
    pick(workflow)
    assert labelled(workflow) == ["21"]
    _hold_setup_for(workflow, 21)
    manual = subprocess.Popen(
        ["bash", str(workflow.script.parent / "session"), "start", "worker", "21", "medium", "codex"],
        cwd=workflow.repo, env=workflow.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not (workflow.state / "breaker-in-setup").exists():
            assert manual.poll() is None, "the manual start ended before its setup"
            assert time.monotonic() < deadline, "the manual start never reached its setup"
            time.sleep(0.05)
    finally:
        os.killpg(manual.pid, signal.SIGKILL)
        manual.wait(timeout=10)
    (workflow.state / "breaker-setup-free").touch()
    assert not workflow.is_running("codex-21")
    assert (notes(workflow) / "machine-pick-21").read_text() == "medium\n"

    workflow.orchestrator("idle")
    done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": program})

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-21"), done.stdout + done.stderr
    assert len(workflow.calls("tmux codex-21 new-session")) == 1
    [check_in] = workflow.sent()
    assert "started 21 (priority medium)" in check_in
    assert "21 started elsewhere" not in check_in
    assert not (notes(workflow) / "machine-pick-21").exists()


def test_two_direct_starts_at_once_take_the_last_place_once(workflow: Workflow) -> None:
    settings(workflow, codex_workers=1, codex_review_reserve=0)
    high_load(workflow)
    for number in (21, 22):
        ticket(workflow, number)
    original = workflow.state / "breaker-original-setup"
    original.write_text((workflow.bin / "worktree-setup").read_text())
    # Both starts finish their setup together, then race for the one place.
    workflow.fake(
        "worktree-setup",
        '#!/bin/bash\n'
        'touch "@STATE@/breaker-ready-${PWD##*-}"\n'
        'for _ in $(seq 400); do\n'
        '  [[ -e "@STATE@/breaker-ready-21" && -e "@STATE@/breaker-ready-22" ]] && break\n'
        '  /bin/sleep 0.02\n'
        'done\n'
        'exec bash "@STATE@/breaker-original-setup" "$@"\n',
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda number: start(workflow, number), (21, 22))

    launched = [n for n in (21, 22) if workflow.is_running(f"codex-{n}")]
    assert len(launched) == 1, f"two starts at once launched {launched} in one place"
    assert sorted((first.returncode, second.returncode)) == [0, 75], first.stderr + second.stderr
    waited = first if first.returncode == 75 else second
    assert ("Codex count full (1/1)" in waited.stderr
            or "another Codex start is under way" in waited.stderr), waited.stderr


def test_a_local_claude_worker_scope_also_gets_the_cpu_quota(workflow: Workflow) -> None:
    settings(workflow, session_cpu_percent=250)
    ticket(workflow, 21)

    done = workflow.run("start", "worker", "21", "medium", "opus")

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("ticket-21")
    assert "CPUQuota=250%" in (workflow.state / "args" / "ticket-21").read_text().splitlines()


def test_a_codex_review_scope_gets_the_cpu_quota(workflow: Workflow) -> None:
    from workflow.test_conflict_review import _codex_conflict

    settings(workflow, session_cpu_percent=150)
    high_load(workflow)
    _codex_conflict(workflow)

    done = workflow.run("start", "review", "7", env={"WORKFLOW_DEFER_START": "1"})

    assert done.returncode == 0, done.stderr
    for name in ("codex-7", "review-7"):
        assert "CPUQuota=150%" in (workflow.state / "args" / name).read_text().splitlines()


def test_the_tick_does_not_give_a_selected_workers_place_to_a_codex_review(
    workflow: Workflow,
) -> None:
    from workflow.test_conflict_review import _codex_conflict

    settings(workflow, codex_workers=1, codex_review_reserve=0)
    high_load(workflow)
    ticket(workflow, 21)
    pick(workflow)
    assert labelled(workflow) == ["21"]
    _codex_conflict(workflow)
    workflow.orchestrator("idle")

    done = workflow.run_script("tick", env={**_at(23), "WORKFLOW_WORKER_PROGRAM": "codex"})

    assert done.returncode == 0, done.stdout + done.stderr
    launched = [name for name in ("codex-7", "codex-21") if workflow.is_running(name)]
    assert "codex-21" in launched, (
        f"the tick launched {launched}; ticket 21's reserved place went elsewhere: "
        + (done.stdout + done.stderr).strip().splitlines()[-1]
    )


@pytest.mark.parametrize("broken", ["garbage-load", "no-load-file", "nproc-fails"])
def test_codex_batch_launches_when_the_load_cannot_be_read(
    workflow: Workflow, broken: str,
) -> None:
    high_load(workflow)
    if broken == "garbage-load":
        workflow.loadavg_file.write_text("not a load\n")
    elif broken == "no-load-file":
        workflow.loadavg_file.unlink()
    else:
        workflow.fake("nproc", "#!/bin/bash\nexit 1\n")
    for number in range(21, 26):
        ticket(workflow, number, labelled=True)

    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "codex"})

    launched = [n for n in range(21, 26) if workflow.is_running(f"codex-{n}")]
    assert launched == [21, 22, 23, 24], (done.stdout + done.stderr)[-600:]
    assert done.returncode == 0, (done.stdout + done.stderr)[-600:]
