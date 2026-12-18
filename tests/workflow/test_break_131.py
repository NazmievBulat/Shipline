"""Breaking tests for `review_program` (pull request 131), written by a session that did not
build it. Each test states the attack in its name; a failing test is a hole the change left.

The attacks: the usage switch's edges (a 5-hour window that resets within the hour, a custom
`tight_percent`, both programs tight, Codex tight alone); a conflicting or screen pull request; a
full Codex count; a reserve larger than `codex_workers`; `review_program claude` keeping the old
worker places; two Codex reviewer starts at once; the round named in the wake after a Codex start
that never published; and the wake line naming why a start waited."""

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from workflow_harness import Workflow

_NOW = 1792432800
_MINUTE = 60
_HOUR = 3600
_SCREEN_DIFF = (
    "diff --git a/ui/src/screen.tsx b/ui/src/screen.tsx\n"
    "--- a/screen.tsx\n+++ b/screen.tsx\n@@ -1 +1 @@\n"
    "-<button>Old</button>\n+<button>New</button>\n"
)


def _config(workflow: Workflow, **settings: object) -> None:
    path = workflow.repo / "shipline.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **settings}))


def _env(worker_program: str = "auto") -> dict[str, str]:
    return {"WORKFLOW_NOW": str(_NOW), "TZ": "UTC", "WORKFLOW_WORKER_PROGRAM": worker_program}


def _claude(workflow: Workflow, five: int, resets_in: int = 2 * _HOUR, seven: int = 20) -> None:
    workflow.usage(
        five,
        datetime.fromtimestamp(_NOW + resets_in, UTC).isoformat(),
        seven=seven,
        seven_resets=datetime.fromtimestamp(_NOW + 3 * 86400, UTC).isoformat(),
    )


def _codex_tight(workflow: Workflow) -> None:
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "codex-quota").write_text(f"{_NOW + 3 * _HOUR}\n")


def _codex_worker(workflow: Workflow, number: int) -> None:
    workflow.add_worktree(number)
    workflow.running(f"ticket-{number}")
    workflow.notes(number).mkdir(parents=True, exist_ok=True)
    (workflow.notes(number) / f"ticket-{number}.codex").touch()


def _full_cloud(workflow: Workflow) -> None:
    """Another ticket's cloud worker in flight, filling a ceiling of one for over an hour."""
    head = workflow.add_pull_request(8)
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "cloud-8").write_text(json.dumps({
        "status": "running",
        "started_at": _NOW - 70 * _MINUTE, "launch_head": head, "role": "worker",
        "first_report_at": _NOW - 69 * _MINUTE, "last_comment_id": 0, "last_comment_at": None,
    }) + "\n")


# Done means 2: the usage switch's edges decide, as for workers.


def test_a_five_hour_window_that_resets_within_the_hour_is_not_tight(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto", cloud_sessions=1)
    _claude(workflow, 95, resets_in=30 * _MINUTE)

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("codex-7")
    assert (workflow.repo / ".local/workflow/cloud-7").exists()


def test_a_lower_tight_percent_sends_the_review_to_codex(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto", tight_percent=50)
    _claude(workflow, 60)

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7")
    assert not (workflow.repo / ".local/workflow/cloud-7").exists()


def test_both_programs_tight_start_no_reviewer_and_say_why(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto")
    _claude(workflow, 95)
    _codex_tight(workflow)

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("review-7")
    assert not (workflow.repo / ".local/workflow/cloud-7").exists()
    assert "7 waits: Claude and Codex are both tight" in done.stdout


def test_codex_tight_with_a_full_cloud_keeps_a_local_claude_reviewer(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    _full_cloud(workflow)
    _config(workflow, review_program="auto", cloud_sessions=1)
    _claude(workflow, 20)
    _codex_tight(workflow)

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("review-7")
    assert not workflow.is_running("codex-7")


def test_a_conflicting_pull_request_waits_for_claude(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto")
    _claude(workflow, 95)
    (workflow.state / "mergeability-7").write_text("CONFLICTING DIRTY\n")

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("codex-7")
    assert "7 waits for Claude: its usage is tight" in done.stdout


def test_a_screen_pull_request_says_it_waits_for_claude(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto")
    _claude(workflow, 95)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("review-7")
    assert "7 waits for Claude: its usage is tight" in done.stdout


def test_a_full_codex_count_names_the_machine_as_the_wait(workflow: Workflow) -> None:
    _codex_worker(workflow, 5)
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto", codex_workers=1, codex_review_reserve=0)
    _claude(workflow, 95)

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("review-7")
    assert "7 waits: no room for Codex on the machine" in done.stdout


def test_review_program_auto_under_a_claude_worker_program_still_routes_to_codex(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto")
    _claude(workflow, 95)

    done = workflow.run_script("tick", env=_env("claude"))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7")


def test_review_program_claude_keeps_a_local_claude_review_under_a_claude_worker_program(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7, draft=False)
    _claude(workflow, 95)

    done = workflow.run_script("tick", env=_env("claude"))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("review-7")
    assert not workflow.is_running("codex-7")


# Done means 3: the reserve and `codex_workers`.


def test_a_codex_reviewer_start_is_refused_under_review_program_claude(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)

    done = workflow.run("start", "review", "7", "codex")

    assert done.returncode != 0
    assert not workflow.is_running("codex-7")


def test_review_program_claude_does_not_take_worker_places_for_a_reserve(
    workflow: Workflow,
) -> None:
    _codex_worker(workflow, 5)
    workflow.add_pull_request(8)
    _config(workflow, codex_workers=2, codex_review_reserve=2)

    done = workflow.run("start", "worker", "8", "medium", "codex", env={"WORKFLOW_DEFER_START": "1"})

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-8")


@pytest.mark.parametrize(("workers", "reserve"), [(2, None), (2, 3)])
def test_a_reserve_of_every_codex_place_is_refused_or_leaves_a_worker_place(
    workflow: Workflow, workers: int, reserve: int | None,
) -> None:
    """The default reserve (2) with `codex_workers` 2, or a reserve above `codex_workers`, takes
    every place from Codex workers under `review_program auto`. The setting is accepted without a
    word, so eligible tickets wait for Codex for ever."""
    workflow.add_pull_request(8)
    settings = {} if reserve is None else {"codex_review_reserve": reserve}
    _config(workflow, review_program="auto", codex_workers=workers, **settings)

    done = workflow.run("start", "worker", "8", "medium", "codex", env={"WORKFLOW_DEFER_START": "1"})

    refused = "codex_review_reserve" in (done.stdout + done.stderr) and done.returncode not in (0, 75)
    assert refused or done.returncode == 0, done.stdout + done.stderr


def test_a_reviewer_overflowing_the_reserve_still_fits_codex_workers(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    workflow.add_pull_request(9, draft=False)
    _config(workflow, review_program="auto", codex_workers=3, codex_review_reserve=1)
    defer = {"WORKFLOW_DEFER_START": "1"}

    first = workflow.run("start", "review", "7", "codex", env=defer)
    second = workflow.run("start", "review", "9", "codex", env=defer)

    assert first.returncode == 0, first.stdout + first.stderr
    assert second.returncode == 0, second.stdout + second.stderr
    assert workflow.run("codex-worker-occupancy").stdout.strip() == "2"


# Two runs at once.


def test_two_codex_reviewer_starts_at_once_never_exceed_codex_workers(workflow: Workflow) -> None:
    for number in (7, 9, 11):
        workflow.add_pull_request(number, draft=False)
    _config(workflow, review_program="auto", codex_workers=1, codex_review_reserve=1)
    results: dict[int, int] = {}

    def start(number: int) -> None:
        results[number] = workflow.run(
            "start", "review", str(number), "codex", env={"WORKFLOW_DEFER_START": "1"}
        ).returncode

    threads = [threading.Thread(target=start, args=(number,)) for number in (7, 9, 11)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    running = [number for number in (7, 9, 11) if workflow.is_running(f"codex-{number}")]
    assert len(running) <= 1, (results, running)
    assert all(code in (0, 75) for code in results.values()), results


# Done means 4: the wake names which program reviewed each round.


def _report(workflow: Workflow, number: int = 7) -> tuple[int, Path]:
    notes = workflow.repo / ".local/workflow"
    snapshot = workflow.root / "pulls.json"
    snapshot.write_text("{}")
    done = workflow.run_python("reviewer_start.py", "--report-rounds", str(notes), str(snapshot))
    return done.returncode, notes / f"review-rounds.pending/review-round-{number}-1.json"


def _run_record(notes: Path, number: int, program: str, head: str, at: int) -> None:
    path = notes / "review-runs" / f"{number}-1.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    runs = json.loads(path.read_text()) if path.exists() else []
    path.write_text(json.dumps([*runs, {"program": program, "head": head, "at": at}]))


def _published(workflow: Workflow, head: str, at: int) -> None:
    (workflow.state / "reviews-7.json").write_text(json.dumps([{
        "body": "<!-- workflow-review round=1 result=passed -->\nEvidence.", "commit_id": head,
        "state": "COMMENTED", "submitted_at": datetime.fromtimestamp(at, UTC).isoformat(),
    }]))


def test_a_later_local_claude_start_names_the_round_claude(workflow: Workflow) -> None:
    head = workflow.add_pull_request(7, draft=False)
    notes = workflow.repo / ".local/workflow"
    _run_record(notes, 7, "Codex", head, _NOW)
    _run_record(notes, 7, "Claude", head, _NOW + 600)
    _published(workflow, head, _NOW + 900)

    code, pending = _report(workflow)

    assert code == 0
    assert json.loads(pending.read_text())["line"] == "review-7 round 1: Claude"


def test_a_codex_start_that_never_published_does_not_name_a_cloud_round(workflow: Workflow) -> None:
    """A Codex reviewer was recorded for round 1 and ended without publishing. Claude then had
    room and a cloud reviewer published round 1, and the merge line merged it before a tick saw
    the cloud reviewer's round. The wake must not name Codex for Claude's round."""
    head = workflow.add_pull_request(7, draft=False)
    notes = workflow.repo / ".local/workflow"
    _run_record(notes, 7, "Codex", head, _NOW)
    (notes / "cloud-7").write_text(json.dumps({
        "status": "running",
        "started_at": _NOW + 600, "launch_head": head, "role": "review", "round_before": 0,
        "first_report_at": _NOW + 660, "last_comment_id": 0, "last_comment_at": None,
    }) + "\n")
    _published(workflow, head, _NOW + 900)
    snapshot = workflow.root / "pulls.json"
    snapshot.write_text(json.dumps({"7": {"number": 7, "state": "MERGED", "isDraft": False,
                                          "headRefOid": head, "baseRefName": "main"}}))
    watched = workflow.run_python("cloud_workers.py", "watch", str(workflow.repo), str(snapshot),
                                  "auto", env={"WORKFLOW_NOW": str(_NOW + 1200), "TZ": "UTC"})
    assert watched.returncode == 0, watched.stdout + watched.stderr

    code, pending = _report(workflow)

    assert code == 0
    if pending.exists():
        assert json.loads(pending.read_text())["line"] != "review-7 round 1: Codex"


def test_a_pending_review_round_is_not_named(workflow: Workflow) -> None:
    head = workflow.add_pull_request(7, draft=False)
    notes = workflow.repo / ".local/workflow"
    _run_record(notes, 7, "Codex", head, _NOW)
    (workflow.state / "reviews-7.json").write_text(json.dumps([{
        "body": "<!-- workflow-review round=1 result=passed -->", "commit_id": head,
        "state": "PENDING", "submitted_at": datetime.fromtimestamp(_NOW + 60, UTC).isoformat(),
    }]))

    code, pending = _report(workflow)

    assert code == 0
    assert not pending.exists()
    assert (notes / "review-runs/7-1.json").exists()


def test_a_round_on_an_unrelated_head_is_not_named(workflow: Workflow) -> None:
    head = workflow.add_pull_request(7, draft=False)
    notes = workflow.repo / ".local/workflow"
    _run_record(notes, 7, "Codex", head, _NOW)
    _published(workflow, "f" * 40, _NOW + 60)

    code, pending = _report(workflow)

    assert code == 0
    assert not pending.exists()


def test_a_round_line_is_told_once_and_moved_to_sent(workflow: Workflow) -> None:
    head = workflow.add_pull_request(7, draft=False)
    notes = workflow.repo / ".local/workflow"
    _run_record(notes, 7, "Codex", head, _NOW)
    _published(workflow, head, _NOW + 60)
    workflow.orchestrator("idle")
    assert _report(workflow)[0] == 0

    for elapsed in (180, 360, 540):
        done = workflow.run_script("wake", env={"WORKFLOW_NOW": str(_NOW + elapsed), "TZ": "UTC"})
        assert done.returncode == 0, done.stdout + done.stderr
    _run_record(notes, 7, "Codex", head, _NOW)
    assert _report(workflow)[0] == 0
    for elapsed in (720, 900):
        workflow.run_script("wake", env={"WORKFLOW_NOW": str(_NOW + elapsed), "TZ": "UTC"})

    told = sum("review-7 round 1: Codex" in message for message in workflow.sent())
    assert told == 1, workflow.sent()
    assert (notes / "review-rounds.sent/review-round-7-1.json").exists()
