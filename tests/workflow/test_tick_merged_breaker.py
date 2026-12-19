"""Breaking tests for #122: the tick starts no reviewer for a pull request that GitHub's own
reading shows merged or closed, while the labelled listing still shows it open and ready.

The stand-in's `pr-now/N` is what GitHub says of the pull request now; the listing keeps the
older state, as GitHub's labelled listing lagged in the reported ticks."""

import fcntl
import json
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from workflow_harness import Workflow

_NOW = 1792432800
_HOUR = 3600


def _notes(workflow: Workflow) -> Path:
    folder = workflow.repo / ".local" / "workflow"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _started(workflow: Workflow) -> list[str]:
    return [call.split()[1] for call in workflow.calls("tmux") if " new-session " in call]


def _now(workflow: Workflow, number: int, state: str) -> None:
    """GitHub's own reading of the pull request changed after the listing: `state` now."""
    _, branch, head = (workflow.state / "pr" / str(number)).read_text().split()
    folder = workflow.state / "pr-now"
    folder.mkdir(exist_ok=True)
    (folder / str(number)).write_text(f"{state} {branch} {head}\n")


def _auto(workflow: Workflow, claude: int) -> dict[str, str]:
    """The worker program `auto`, Claude's 5-hour window at `claude` percent for two hours."""
    workflow.usage(claude, datetime.fromtimestamp(_NOW + 2 * _HOUR, UTC).isoformat())
    return {"WORKFLOW_NOW": str(_NOW), "TZ": "UTC", "WORKFLOW_WORKER_PROGRAM": "auto"}


def _quiet(done_text: str, number: int = 7) -> None:
    assert "reviewer start refused" not in done_text
    assert f"pull request {number} is closed" not in done_text
    assert "needs the owner's allowance" not in done_text


def _no_review_notes(workflow: Workflow, number: int = 7) -> None:
    notes = _notes(workflow)
    for suffix in ("start-refused", "allowance-notice"):
        assert not (notes / f"review-{number}.{suffix}").exists(), suffix
    pending = notes / "merge-handbacks.pending"
    assert not pending.exists() or not any(pending.iterdir())


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_a_ready_pull_request_github_now_shows_not_open_gets_no_reviewer(
    workflow: Workflow, state: str
) -> None:
    workflow.add_pull_request(7, draft=False)
    _now(workflow, 7, state)

    done = workflow.run_script("tick")

    assert done.returncode == 0, done.stdout + done.stderr
    assert _started(workflow) == []
    assert not workflow.is_running("review-7")
    _quiet(done.stdout + done.stderr)
    _no_review_notes(workflow)


def test_an_open_ready_pull_request_still_gets_its_reviewer(workflow: Workflow) -> None:
    """The guard reads the same state word an open pull request has: it must not hold one."""
    workflow.add_pull_request(7, draft=False)
    _now(workflow, 7, "OPEN")

    done = workflow.run_script("tick")

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("review-7")


def test_a_merged_one_does_not_hold_the_next_ready_pull_request(workflow: Workflow) -> None:
    """A skipped pull request continues the loop; the open one after it still gets its start."""
    workflow.add_pull_request(7, draft=False)
    workflow.add_pull_request(8, draft=False)
    _now(workflow, 7, "MERGED")

    done = workflow.run_script("tick")

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("review-7")
    assert workflow.is_running("review-8")
    _quiet(done.stdout + done.stderr)


def test_a_merged_one_with_two_send_backs_gets_no_allowance_notice(workflow: Workflow) -> None:
    """Two rounds sent back: an open one would wait for the owner's allowance. A merged one is
    past any round, and the wake must not ask the owner for it."""
    workflow.add_pull_request(7, draft=False)
    reviews = [
        {"body": f"<!-- workflow-review round={n} result=sent-back -->\nAgain."} for n in (1, 2)
    ]
    (workflow.state / "reviews-7.json").write_text(json.dumps(reviews))
    _now(workflow, 7, "MERGED")

    done = workflow.run_script("tick")

    assert done.returncode == 0, done.stdout + done.stderr
    assert _started(workflow) == []
    _quiet(done.stdout + done.stderr)
    _no_review_notes(workflow)


def test_a_merged_one_based_on_another_branch_gets_no_reviewer(workflow: Workflow) -> None:
    """A stacked pull request goes by its head mark, not the main path: the guard comes first."""
    workflow.add_pull_request(7, draft=False)
    (workflow.state / "base-branch-7").write_text("ticket/six")
    _now(workflow, 7, "MERGED")

    done = workflow.run_script("tick")

    assert done.returncode == 0, done.stdout + done.stderr
    assert _started(workflow) == []
    _quiet(done.stdout + done.stderr)
    _no_review_notes(workflow)


def test_a_shadow_tick_logs_no_review_start_for_a_merged_one(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    _now(workflow, 7, "MERGED")

    done = workflow.run_script("tick", "--shadow")

    assert done.returncode == 0, done.stdout + done.stderr
    log = workflow.repo / ".local/shipline/shadow.log"
    assert "review-7 started" not in (log.read_text() if log.exists() else "")
    assert _started(workflow) == []
    _quiet(done.stdout + done.stderr)


def test_a_shadow_tick_still_logs_the_review_start_of_an_open_one(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    _now(workflow, 7, "OPEN")

    done = workflow.run_script("tick", "--shadow")

    assert done.returncode == 0, done.stdout + done.stderr
    log = workflow.repo / ".local/shipline/shadow.log"
    assert "review-7 started" in log.read_text()


def test_a_reading_that_fails_still_fails_the_tick_and_starts_nothing(workflow: Workflow) -> None:
    """The guard reads the reading's result: a failed reading is no `OPEN` and no `continue`."""
    workflow.add_pull_request(7, draft=False)
    (workflow.state / "fail-gh-view-7").touch()

    done = workflow.run_script("tick")

    assert done.returncode != 0
    assert _started(workflow) == []


def test_auto_with_room_starts_no_reviewer_nor_reserves_the_cloud_for_a_merged_one(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7, draft=False)
    _now(workflow, 7, "MERGED")

    done = workflow.run_script("tick", env=_auto(workflow, 20))

    assert done.returncode == 0, done.stdout + done.stderr
    assert _started(workflow) == []
    assert not (_notes(workflow) / "cloud-7").exists()
    assert not workflow.is_running("review-7")
    _quiet(done.stdout + done.stderr)
    _no_review_notes(workflow)


def test_auto_with_room_still_starts_the_reviewer_of_an_open_one(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    _now(workflow, 7, "OPEN")

    done = workflow.run_script("tick", env=_auto(workflow, 20))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("review-7") or (_notes(workflow) / "cloud-7").exists()


def test_auto_with_claude_tight_still_names_why_an_open_ones_review_waits(
    workflow: Workflow,
) -> None:
    """What the change must not break: the wake line naming why an open one's start waited."""
    workflow.add_pull_request(7, draft=False)
    _now(workflow, 7, "OPEN")

    done = workflow.run_script("tick", env=_auto(workflow, 95))

    assert done.returncode == 0, done.stdout + done.stderr
    assert "7 waits for Claude: its usage is tight" in done.stdout
    assert not workflow.is_running("review-7")


def test_auto_with_claude_tight_names_no_wait_for_a_merged_one(workflow: Workflow) -> None:
    """Under `auto`, the route is asked before the state is read: a merged pull request the
    listing still shows open is named as waiting for Claude in the tick's output, which the wake
    carries. The pull request will never start; the line is about a pull request that is gone."""
    workflow.add_pull_request(7, draft=False)
    _now(workflow, 7, "MERGED")

    done = workflow.run_script("tick", env=_auto(workflow, 95))

    assert done.returncode == 0, done.stdout + done.stderr
    assert _started(workflow) == []
    _quiet(done.stdout + done.stderr)
    assert "7 waits" not in done.stdout


def test_a_real_and_a_shadow_tick_at_once_start_nothing_for_a_merged_one(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7, draft=False)
    _now(workflow, 7, "MERGED")
    results: dict[str, object] = {}

    def run(name: str, *args: str) -> None:
        results[name] = workflow.run_script("tick", *args)

    threads = [
        threading.Thread(target=run, args=("real",)),
        threading.Thread(target=run, args=("shadow", "--shadow")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=300)

    for name in ("real", "shadow"):
        done = results[name]
        assert done.returncode == 0, (name, done.stdout + done.stderr)  # type: ignore[attr-defined]
        _quiet(done.stdout + done.stderr)  # type: ignore[attr-defined]
    assert _started(workflow) == []
    log = workflow.repo / ".local/shipline/shadow.log"
    assert "review-7 started" not in (log.read_text() if log.exists() else "")


def _moved_with_a_refused_launch(workflow: Workflow) -> None:
    """Under `auto`: ticket 7's cloud launch was refused before Claude ran (`cloud-7`,
    retryable), and its reviewer has left the cloud (`cloud-moved-7-1`), so its review routes to
    the machine and the tick first releases that record (`release_refused`), before it reads the
    pull request's state."""
    notes = _notes(workflow)
    (notes / "cloud-7").write_text(json.dumps({"status": "retryable", "role": "review"}) + "\n")
    (notes / "cloud-moved-7-1").write_text(json.dumps({"role": "review"}) + "\n")


def test_auto_routed_to_the_machine_releases_and_starts_nothing_for_a_merged_one(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7, draft=False)
    _moved_with_a_refused_launch(workflow)
    _now(workflow, 7, "MERGED")

    done = workflow.run_script("tick", env=_auto(workflow, 20))

    assert done.returncode == 0, done.stdout + done.stderr
    assert _started(workflow) == []
    _quiet(done.stdout + done.stderr)


def test_auto_routed_to_the_machine_with_its_start_lock_held_does_not_fail_for_a_merged_one(
    workflow: Workflow,
) -> None:
    """Two calls at once: another start holds ticket 7's start lock while the tick releases the
    refused launch of a pull request GitHub already shows merged. The release refuses and the
    tick fails, exit 1, the symptom the ticket is about, for a pull request that is gone."""
    workflow.add_pull_request(7, draft=False)
    _moved_with_a_refused_launch(workflow)
    _now(workflow, 7, "MERGED")
    env = _auto(workflow, 20)

    with (_notes(workflow) / "start-7.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = workflow.run_script("tick", env=env)

    assert _started(workflow) == []
    _quiet(done.stdout + done.stderr)
    assert done.returncode == 0, done.stdout + done.stderr
