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


# Round 2: attacks on the round-2 head (a capped reserve, cloud launches kept at reservation),
# and edges the first round did not try.


def _tree(folder: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*")) if path.is_file()
    }


@pytest.mark.parametrize(("seven", "settings"), [(95, {}), (60, {"weekly_tight_percent": 50})])
def test_r2_a_tight_weekly_window_alone_sends_the_review_to_codex(
    workflow: Workflow, seven: int, settings: dict[str, int],
) -> None:
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto", **settings)
    _claude(workflow, 10, seven=seven)

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7")
    assert not (workflow.repo / ".local/workflow/cloud-7").exists()


def test_r2_a_screen_pull_request_with_the_worker_override_line_still_waits_for_claude(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto")
    _claude(workflow, 95)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    (workflow.state / "body-7").write_text(
        "A bug fix.\n\nWorker: Codex (a bug fix with no new UI)\n"
    )

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("codex-7")
    assert not workflow.is_running("review-7")
    assert "7 waits for Claude: its usage is tight" in done.stdout


def test_r2_a_screen_file_renamed_out_of_the_ui_folder_still_waits_for_claude(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto")
    _claude(workflow, 95)
    (workflow.state / "diff-7").write_text(
        "diff --git a/ui/src/screen.tsx b/scripts/screen.tsx\n"
        "similarity index 90%\nrename from ui/src/screen.tsx\nrename to scripts/screen.tsx\n"
        "--- a/ui/src/screen.tsx\n+++ b/scripts/screen.tsx\n@@ -1 +1 @@\n"
        "-<button>Old</button>\n+<button>New</button>\n"
    )

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("codex-7")


def test_r2_a_shadow_tick_under_review_program_auto_changes_no_live_state(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto")
    _claude(workflow, 95)
    # A first real tick leaves the usual notes; the shadow tick after it must add none.
    first = workflow.run_script("tick", "--shadow", env=_env())
    assert first.returncode == 0, first.stdout + first.stderr
    folder = workflow.repo / ".local/workflow"
    folder.mkdir(parents=True, exist_ok=True)
    before = _tree(folder)

    done = workflow.run_script("tick", "--shadow", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("codex-7")
    assert not workflow.is_running("review-7")
    after = _tree(folder)
    assert not [name for name in after if name.startswith(("review-runs", "review-rounds"))]
    assert not (folder / "codex-start.lock").exists()
    assert after == before, sorted(set(after) ^ set(before))


def test_r2_a_head_pushed_between_routing_and_start_reviews_the_new_head_next_tick(
    workflow: Workflow,
) -> None:
    """A step that fails halfway: the tick routed a Codex reviewer on the old head, and the
    worker pushed before the session started. The start refuses, keeps no round run for the old
    head, and the next tick reviews the new head."""
    old = workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto")
    _claude(workflow, 95)
    new = workflow.push_from_elsewhere(7)
    folder = workflow.repo / ".local/workflow"
    folder.mkdir(parents=True, exist_ok=True)

    refused = workflow.run_python(
        "reviewer_start.py", str(folder), "7", old, "1", "0", workflow.branch(7), "codex",
        env={**_env(), "WORKFLOW_DEFER_START": "1"},
    )

    assert refused.returncode != 0
    assert not workflow.is_running("codex-7")
    runs = folder / "review-runs/7-1.json"
    assert not runs.exists() or all(run["head"] != old for run in json.loads(runs.read_text()))

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7")
    kept = json.loads(runs.read_text())
    assert kept[-1]["program"] == "Codex" and kept[-1]["head"] == new, kept


def test_r2_codex_workers_zero_names_no_room_for_codex_and_starts_nothing(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto", codex_workers=0)
    _claude(workflow, 95)

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("codex-7")
    assert not workflow.is_running("review-7")
    assert "7 waits: no room for Codex on the machine" in done.stdout


def test_r2_codex_workers_one_with_the_default_reserve_still_builds_with_codex(
    workflow: Workflow,
) -> None:
    """The default reserve (2) is capped to 0 with one Codex place: the tick's routing and the
    start must agree that the one place is open to a Codex worker."""
    workflow.add_pull_request(8)
    _config(workflow, review_program="auto", codex_workers=1)
    _claude(workflow, 95)

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-8"), done.stdout
    assert workflow.run("codex-worker-occupancy").stdout.strip() == "1"


def test_r2_a_running_codex_reviewer_on_the_only_place_holds_the_worker_without_failing(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7, draft=False)
    workflow.add_pull_request(8)
    _config(workflow, review_program="auto", codex_workers=1)
    _claude(workflow, 95)

    done = workflow.run_script("tick", env=_env())

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7")
    assert not workflow.is_running("codex-8")


def _queue_codex_round(workflow: Workflow, number: int, review_id: int) -> None:
    folder = workflow.repo / ".local/workflow"
    folder.mkdir(parents=True, exist_ok=True)
    done = workflow.run_python(
        "reviewer_start.py", "--codex-published", str(folder), str(number), "1", str(review_id)
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_r2_two_rounds_are_told_in_one_check_in_and_both_moved(workflow: Workflow) -> None:
    _queue_codex_round(workflow, 7, 41)
    _queue_codex_round(workflow, 9, 42)
    workflow.orchestrator("idle")

    for elapsed in (180, 360):
        done = workflow.run_script("wake", env={"WORKFLOW_NOW": str(_NOW + elapsed), "TZ": "UTC"})
        assert done.returncode == 0, done.stdout + done.stderr

    messages = workflow.sent()
    assert sum("review-7 round 1: Codex" in message for message in messages) == 1, messages
    assert sum("review-9 round 1: Codex" in message for message in messages) == 1, messages
    sent = workflow.repo / ".local/workflow/review-rounds.sent"
    assert {path.name for path in sent.iterdir()} == {
        "review-round-7-1.json", "review-round-9-1.json"
    }
    assert not list((workflow.repo / ".local/workflow/review-rounds.pending").glob("*.json"))


def test_r2_two_wakes_at_once_tell_a_round_once(workflow: Workflow) -> None:
    _queue_codex_round(workflow, 7, 41)
    workflow.orchestrator("idle")
    results: list[int] = []

    def wake() -> None:
        results.append(workflow.run_script(
            "wake", env={"WORKFLOW_NOW": str(_NOW + 180), "TZ": "UTC"}
        ).returncode)

    threads = [threading.Thread(target=wake) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert all(code == 0 for code in results), results
    told = sum("review-7 round 1: Codex" in message for message in workflow.sent())
    assert told == 1, workflow.sent()


def test_r2_a_round_queued_at_publication_is_not_renamed_by_a_later_start_record(
    workflow: Workflow,
) -> None:
    """Codex's publication response named round 1. A Claude start kept for the same round
    afterwards (a lost race, a manual start) must not rename it or tell it twice."""
    head = workflow.add_pull_request(7, draft=False)
    notes = workflow.repo / ".local/workflow"
    _queue_codex_round(workflow, 7, 41)
    _run_record(notes, 7, "Claude", head, _NOW + 600)
    _published(workflow, head, _NOW + 900)

    code, pending = _report(workflow)

    assert code == 0
    assert json.loads(pending.read_text())["line"] == "review-7 round 1: Codex"
    assert not (notes / "review-runs/7-1.json").exists()


def test_r2_an_unreadable_runs_file_does_not_stop_another_round(workflow: Workflow) -> None:
    head = workflow.add_pull_request(9, draft=False)
    workflow.add_pull_request(7, draft=False)
    notes = workflow.repo / ".local/workflow"
    (notes / "review-runs").mkdir(parents=True, exist_ok=True)
    (notes / "review-runs/7-1.json").write_text("{not json")
    path = notes / "review-runs/9-1.json"
    path.write_text(json.dumps([{"program": "Codex", "head": head, "at": _NOW}]))
    (workflow.state / "reviews-9.json").write_text(json.dumps([{
        "body": "<!-- workflow-review round=1 result=passed -->", "commit_id": head,
        "state": "COMMENTED", "submitted_at": datetime.fromtimestamp(_NOW + 60, UTC).isoformat(),
    }]))
    snapshot = workflow.root / "pulls.json"
    snapshot.write_text(json.dumps({"7": {}, "9": {}}))

    done = workflow.run_python("reviewer_start.py", "--report-rounds", str(notes), str(snapshot))

    pending = notes / "review-rounds.pending/review-round-9-1.json"
    assert json.loads(pending.read_text())["line"] == "review-9 round 1: Codex", done.stderr


@pytest.mark.parametrize("review_program", ["claude", "auto"])
def test_r2_review_program_does_not_cap_the_worker_program_codex(
    workflow: Workflow, review_program: str,
) -> None:
    """Out of scope: who builds a ticket. Under the worker program `codex`, `codex_workers`
    never limited Codex workers (it is the worker program auto's count). Turning on
    `review_program auto` must not start holding Codex builds back under that program."""
    _codex_worker(workflow, 5)
    workflow.add_pull_request(8)
    _config(workflow, review_program=review_program, codex_workers=1)

    done = workflow.run_script("tick", env=_env("codex"))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-8"), done.stdout + done.stderr


def test_r2_the_default_reserve_holds_a_seventh_build_under_the_worker_program_codex(
    workflow: Workflow,
) -> None:
    """With default settings (`codex_workers` 8, `codex_review_reserve` 2) and no reviewer
    running, the worker program `codex` builds a seventh ticket under `review_program claude`;
    `review_program auto` must not hold it for a reserve of reviews."""
    for number in range(1, 7):
        _codex_worker(workflow, number)
    workflow.add_pull_request(8)
    _config(workflow, review_program="auto")

    done = workflow.run_script("tick", env=_env("codex"))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-8"), done.stdout + done.stderr


# Round 3: the builder counts only the worker program auto's Codex builds, takes the Codex start
# lock for every Codex start under `review_program auto`, and measures the cloud's ceiling only
# under the worker program auto.


def _lock_codex_starts(workflow: Workflow) -> int:
    import fcntl
    import os

    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    handle = os.open(notes / "codex-start.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return handle


@pytest.mark.parametrize("review_program", ["claude", "auto"])
def test_r3_a_ticket_recorded_codex_under_the_worker_program_auto_builds_uncounted(
    workflow: Workflow, review_program: str,
) -> None:
    """The default worker program is auto, but ticket 8 is recorded `codex`: its build is not the
    worker program auto's, so a full `codex_workers` must not hold it, through the tick."""
    _codex_worker(workflow, 5)
    workflow.add_pull_request(8)
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "worker-program-8").write_text("codex\n")
    _config(workflow, review_program=review_program, codex_workers=1, codex_review_reserve=0)

    done = workflow.run_script("tick", env=_env("auto"))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-8"), done.stdout + done.stderr


def test_r3_a_held_start_lock_defers_a_codex_build_one_tick_without_failing_it(
    workflow: Workflow,
) -> None:
    """Every Codex start under `review_program auto` now takes the start lock. A build of the
    worker program codex that meets another start's lock waits a tick, never fails the tick,
    and starts at the next one."""
    import os

    workflow.add_pull_request(8)
    _config(workflow, review_program="auto")
    handle = _lock_codex_starts(workflow)
    try:
        first = workflow.run_script("tick", env=_env("codex"))
    finally:
        os.close(handle)

    assert first.returncode == 0, first.stdout + first.stderr
    assert not workflow.is_running("codex-8"), first.stdout + first.stderr

    later = workflow.run_script("tick", env={**_env("codex"), "WORKFLOW_NOW": str(_NOW + 180)})

    assert later.returncode == 0, later.stdout + later.stderr
    assert workflow.is_running("codex-8"), later.stdout + later.stderr


def test_r3_a_codex_build_and_a_codex_review_at_once_both_start_within_the_rules(
    workflow: Workflow,
) -> None:
    """Under the worker program codex, a build (uncounted) and a review (counted, one place) start
    at once. Neither fails; the review never makes a second Codex review; the build starts, at
    the latest when tried again."""
    workflow.add_pull_request(7, draft=False)
    workflow.add_pull_request(8)
    _config(workflow, review_program="auto", codex_workers=1, codex_review_reserve=0)
    defer = {"WORKFLOW_DEFER_START": "1", "WORKFLOW_WORKER_PROGRAM": "codex"}
    results: dict[str, int] = {}

    def start(key: str, *args: str) -> None:
        results[key] = workflow.run("start", *args, env=defer).returncode

    threads = [
        threading.Thread(target=start, args=("review", "review", "7", "codex")),
        threading.Thread(target=start, args=("build", "worker", "8", "medium", "codex")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert all(code in (0, 75) for code in results.values()), results
    if results["build"] == 75:
        again = workflow.run("start", "worker", "8", "medium", "codex", env=defer)
        assert again.returncode == 0, again.stdout + again.stderr
    assert workflow.is_running("codex-8"), results


def test_r3_a_review_past_the_reserve_beside_uncounted_builds_names_the_machine(
    workflow: Workflow,
) -> None:
    """Under the worker program codex, one Codex review holds the one reserved place and a Codex
    build fills the rest: the next eligible review waits, and the tick says why."""
    workflow.add_pull_request(9, draft=False)
    _config(workflow, review_program="auto", codex_workers=2, codex_review_reserve=1)
    started = workflow.run("start", "review", "9", "codex",
                           env={"WORKFLOW_DEFER_START": "1", "WORKFLOW_WORKER_PROGRAM": "codex"})
    assert started.returncode == 0, started.stdout + started.stderr
    _codex_worker(workflow, 5)
    workflow.add_pull_request(7, draft=False)
    _claude(workflow, 95)

    done = workflow.run_script("tick", env=_env("codex"))

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("codex-7")
    assert not workflow.is_running("review-7")
    assert "7 waits: no room for Codex on the machine" in done.stdout


# The description edit of a move, as `test_cloud_room.py` stands it in.
_GH_PATCH = """#!/bin/bash
if [[ "$1 $2 $3 $5" == "api -X PATCH -F" && $4 == repos/*/pulls/* && $6 == body=@* ]]; then
  echo "gh $*" >> "@STATE@/calls.log"
  cp "${6#body=@}" "@STATE@/body-${4##*/}"
  exit 0
fi
exec bash "@STATE@/gh-usual" "$@"
"""


@pytest.mark.parametrize("worker_program", ["auto", "claude"])
def test_r3_a_cloud_that_refused_a_reviewer_has_no_room_whatever_the_worker_program(
    workflow: Workflow, worker_program: str,
) -> None:
    """Done means 2: an eligible review goes to Codex while the cloud has no room. With
    `cloud_sessions` 2, a cloud reviewer that came to life runs, and a second one launched 20
    minutes ago never came to life: the cloud is full, and the tick's watch moves it to the
    machine. Under the worker program auto the ceiling drops to 1 and the room the tick's
    `review_route` reads is 0, so pull request 7 gets Codex. Under the worker program claude the
    same cloud must read as full too, not as one free place to launch into again."""
    usual = workflow.bin / "gh"
    (workflow.state / "gh-usual").write_text(usual.read_text())
    workflow.fake("gh", _GH_PATCH)
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    pulls: dict[str, dict[str, object]] = {}
    for number, started, life in ((9, _NOW - 10 * _MINUTE, _NOW - 9 * _MINUTE),
                                  (8, _NOW - 20 * _MINUTE, None)):
        head = workflow.add_pull_request(number, draft=False)
        (workflow.state / f"body-{number}").write_text("## Task\n\nBackend maintenance.")
        record = {
            "url": f"https://example.invalid/session-{number}", "status": "working",
            "started_at": started, "launch_head": head, "role": "review", "round_before": 0,
            "last_comment_id": 0, "last_comment_at": None,
        }
        if life:
            record["first_report_at"] = life
        (notes / f"cloud-{number}").write_text(json.dumps(record) + "\n")
        pulls[str(number)] = {"number": number, "state": "OPEN", "isDraft": False,
                              "headRefOid": head, "baseRefName": "main"}
    head = workflow.add_pull_request(7, draft=False)
    pulls["7"] = {"number": 7, "state": "OPEN", "isDraft": False, "headRefOid": head,
                  "baseRefName": "main"}
    snapshot = workflow.root / "pulls.json"
    snapshot.write_text(json.dumps(pulls))
    _config(workflow, review_program="auto", cloud_sessions=2)
    env = {"WORKFLOW_NOW": str(_NOW), "TZ": "UTC"}

    watched = workflow.run_python(
        "cloud_workers.py", "watch", str(workflow.repo), str(snapshot), worker_program, env=env
    )
    assert watched.returncode == 0, watched.stdout + watched.stderr
    assert not (notes / "cloud-8").exists(), "the reviewer with no life was not moved"
    room = workflow.run_python("cloud_workers.py", "room", str(workflow.repo), str(snapshot), env=env)

    assert room.returncode == 0, room.stderr
    assert room.stdout.strip() == "0", (worker_program, room.stdout)


# Round 4: the review room is measured apart under worker programs other than `auto`, builds and
# conflict resolutions start as before, and a review start the runs cannot keep still starts a
# Claude reviewer.


@pytest.mark.parametrize("worker_program", ["codex", "cloud"])
def test_r4_a_cloud_that_refused_a_reviewer_has_no_room_under_codex_and_cloud(
    workflow: Workflow, worker_program: str,
) -> None:
    """Round 3's attack under the two worker programs it did not try, and the builds' ceiling as
    that program left it: the review room drops to 0, the pick's ceiling stays 2."""
    usual = workflow.bin / "gh"
    (workflow.state / "gh-usual").write_text(usual.read_text())
    workflow.fake("gh", _GH_PATCH)
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    builds = json.dumps({"ceiling": 2, "changed_at": _NOW - 3 * _HOUR, "program": worker_program})
    (notes / "cloud-ceiling.json").write_text(builds + "\n")
    pulls: dict[str, dict[str, object]] = {}
    for number, started, life in ((9, _NOW - 10 * _MINUTE, _NOW - 9 * _MINUTE),
                                  (8, _NOW - 20 * _MINUTE, None)):
        head = workflow.add_pull_request(number, draft=False)
        (workflow.state / f"body-{number}").write_text("## Task\n\nBackend maintenance.")
        record = {
            "url": f"https://example.invalid/session-{number}", "status": "working",
            "started_at": started, "launch_head": head, "role": "review", "round_before": 0,
            "last_comment_id": 0, "last_comment_at": None,
        }
        if life:
            record["first_report_at"] = life
        (notes / f"cloud-{number}").write_text(json.dumps(record) + "\n")
        pulls[str(number)] = {"number": number, "state": "OPEN", "isDraft": False,
                              "headRefOid": head, "baseRefName": "main"}
    snapshot = workflow.root / "pulls.json"
    snapshot.write_text(json.dumps(pulls))
    _config(workflow, review_program="auto", cloud_sessions=2)
    env = {"WORKFLOW_NOW": str(_NOW), "TZ": "UTC"}

    watched = workflow.run_python(
        "cloud_workers.py", "watch", str(workflow.repo), str(snapshot), worker_program, env=env
    )
    assert watched.returncode == 0, watched.stdout + watched.stderr
    room = workflow.run_python("cloud_workers.py", "room", str(workflow.repo), str(snapshot), env=env)

    assert room.stdout.strip() == "0", (worker_program, room.stdout, room.stderr)
    assert json.loads((notes / "cloud-ceiling.json").read_text())["ceiling"] == 2


def test_r4_a_refused_cloud_worker_sends_an_eligible_review_to_codex_under_the_worker_program_cloud(
    workflow: Workflow,
) -> None:
    """Through the tick, under the worker program `cloud`: build 8 runs in the cloud with life,
    build 6 was launched 25 minutes ago and never came to life. With `cloud_sessions` 2 the cloud
    is full and refused a launch: ready pull request 7 (no screen) gets a Codex reviewer, not a
    third cloud launch, and the queued build's record is left as the worker program left it."""
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    kept: dict[int, str] = {}
    for number, started, life in ((8, _NOW - 30 * _MINUTE, _NOW - 28 * _MINUTE),
                                  (6, _NOW - 25 * _MINUTE, None)):
        head = workflow.add_pull_request(number)
        record = {
            "url": f"https://example.invalid/session-{number}", "status": "working",
            "started_at": started, "launch_head": head, "role": "worker",
            "last_comment_id": 0, "last_comment_at": None,
        }
        if life:
            record["first_report_at"] = life
        kept[number] = json.dumps(record) + "\n"
        (notes / f"cloud-{number}").write_text(kept[number])
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program="auto", cloud_sessions=2)

    done = workflow.run_script("tick", env=_env("cloud"))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7"), done.stdout + done.stderr
    assert not (notes / "cloud-7").exists(), done.stdout + done.stderr
    # The wake dates a push on every record (as on main); the review room adds nothing to the
    # build's record and does not move it.
    left = json.loads((notes / "cloud-6").read_text())
    assert {key: value for key, value in left.items() if key not in ("head", "pushed_at")} == (
        json.loads(kept[6])
    )


def _conflict_hand_back(workflow: Workflow) -> None:
    import test_conflict_review as conflicts

    head, _ = conflicts._codex_conflict(workflow)
    workflow.set_pull_request(7, "OPEN", head)
    # The round that passed on the head the resolution extends.
    _published(workflow, head, _NOW - _HOUR)


@pytest.mark.parametrize("worker_program", ["claude", "codex"])
@pytest.mark.parametrize("review_program", ["claude", "auto"])
def test_r4_a_conflict_hand_back_conflict_review_gives_codex_is_not_held_by_claudes_usage(
    workflow: Workflow, worker_program: str, review_program: str,
) -> None:
    """`conflict_review` names Codex for this small conflict, so its reviewer needs no Claude.
    Under a worker program other than `auto`, `review_program claude` starts it while Claude is
    tight. `review_program auto`, whose point is a Codex review while Claude is tight, must not
    hold that same Codex reviewer for Claude's usage."""
    _conflict_hand_back(workflow)
    _config(workflow, review_program=review_program)
    _claude(workflow, 95)

    done = workflow.run_script("tick", env=_env(worker_program))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7"), (review_program, done.stdout, done.stderr)


def test_r4_a_claude_round_whose_start_could_not_be_kept_is_not_named_codex(
    workflow: Workflow,
) -> None:
    """Done means 4, after a step that fails halfway. A Codex start of round 1 was kept and never
    published. A local Claude reviewer then starts, and its start cannot be kept (the runs
    folder takes no new file, as on a full disk): round 4 starts it anyway. Claude publishes
    round 1; the wake must not name Codex for it."""
    import subprocess

    head = workflow.add_pull_request(7, draft=False)
    notes = workflow.repo / ".local/workflow"
    _run_record(notes, 7, "Codex", head, _NOW - 30 * _MINUTE)
    runs = notes / "review-runs"
    locked = subprocess.run(["chattr", "+i", str(runs)], capture_output=True, check=False)
    if locked.returncode != 0:
        pytest.skip("cannot make the runs folder refuse a new file here")
    try:
        started = workflow.run("start", "review", "7",
                               env={"WORKFLOW_DEFER_START": "1", "WORKFLOW_NOW": str(_NOW),
                                    "SHIPLINE_REVIEW_ROUND": "1"})
    finally:
        subprocess.run(["chattr", "-i", str(runs)], check=False)
    assert started.returncode == 0, started.stdout + started.stderr
    assert workflow.is_running("review-7")
    _published(workflow, head, _NOW + 10 * _MINUTE)

    code, pending = _report(workflow)

    assert code == 0
    told = pending.read_text() if pending.exists() else ""
    assert "Codex" not in told, told


# Round 5: the conflict resolution's Codex reviewer under `review_program auto` (63400a4), the
# hand-back prepared before routing, the shadow tick's measure, and the default setting's order.


@pytest.mark.parametrize("claude_percent", [20, 95])
@pytest.mark.parametrize("worker_program", ["claude", "codex"])
@pytest.mark.parametrize("review_program", ["claude", "auto"])
def test_r5_a_codex_conflict_reviewer_while_codex_is_tight_does_not_hang_on_claudes_usage(
    workflow: Workflow, review_program: str, worker_program: str, claude_percent: int,
) -> None:
    """`conflict_review` names Codex for this small conflict, and Codex's usage is tight. Under
    a worker program other than `auto`, `review_program claude` starts `codex-7` whatever
    Claude's usage. `review_program auto` must not decide that Codex reviewer's start by
    Claude's usage: it starts with Claude at 20%, so it starts with Claude at 95% too."""
    _conflict_hand_back(workflow)
    _config(workflow, review_program=review_program)
    _claude(workflow, claude_percent)
    _codex_tight(workflow)

    done = workflow.run_script("tick", env=_env(worker_program))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7"), (review_program, claude_percent, done.stdout)


# Round 6: neither program's usage holds a conflict resolution's Codex reviewer (60e2fd8), the
# wait names Claude when only Claude's usage holds a start, and a start's exit is judged as on
# `main` unless Codex's count or start lock held it (8375a63).


def _r6_conflict(workflow: Workflow, **conflict_review: object) -> None:
    """A small conflict's prepared hand-back on a head that passed round 1."""
    import test_conflict_review as conflicts

    head, _ = conflicts._codex_conflict(workflow)
    workflow.set_pull_request(7, "OPEN", head)
    _published(workflow, head, _NOW - _HOUR)
    if conflict_review:
        _config(workflow, conflict_review=conflict_review)


def _r6_both_usages(workflow: Workflow, claude_percent: int, codex_tight: bool) -> None:
    _claude(workflow, claude_percent)
    if codex_tight:
        _codex_tight(workflow)


@pytest.mark.parametrize("worker_program", ["auto", "claude", "codex", "cloud"])
def test_r6_codex_usage_does_not_hold_a_conflict_resolutions_claude_reviewer(
    workflow: Workflow, worker_program: str,
) -> None:
    """`conflict_review` names Claude. Claude has room and Codex is tight: Codex's usage must not
    decide this Claude reviewer's start, whatever the worker program."""
    _r6_conflict(workflow, program="claude")
    _config(workflow, review_program="auto")
    _r6_both_usages(workflow, 20, True)

    done = workflow.run_script("tick", env=_env(worker_program))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("review-7"), done.stdout + done.stderr
    assert not workflow.is_running("codex-7")
    assert " waits" not in done.stdout.replace("waits for the next tick", ""), done.stdout


@pytest.mark.parametrize("codex_tight", [False, True])
@pytest.mark.parametrize("worker_program", ["claude", "codex"])
def test_r6_a_claude_conflict_reviewer_waits_for_claude_whatever_codex_usage(
    workflow: Workflow, worker_program: str, codex_tight: bool,
) -> None:
    """With Claude tight, a conflict resolution's Claude reviewer waits, and the reason is the
    same whether Codex is tight or not: Codex's usage does not decide it or its wake line."""
    _r6_conflict(workflow, program="claude")
    _config(workflow, review_program="auto")
    _r6_both_usages(workflow, 95, codex_tight)

    done = workflow.run_script("tick", env=_env(worker_program))

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("review-7")
    assert not workflow.is_running("codex-7")
    assert "7 waits for Claude: its usage is tight" in done.stdout, done.stdout
    assert (workflow.repo / ".local/workflow/merge-review-7").exists()


@pytest.mark.parametrize("review_program", ["claude", "auto"])
def test_r6_a_codex_conflict_reviewer_held_by_the_start_lock_waits_a_tick_without_failing(
    workflow: Workflow, review_program: str,
) -> None:
    """Two runs at once: another Codex start holds the start lock while the tick starts a
    conflict resolution's Codex reviewer. The tick does not fail, the hand-back is kept, and the
    reviewer starts at the next tick."""
    import os

    _r6_conflict(workflow)
    _config(workflow, review_program=review_program)
    _r6_both_usages(workflow, 95, True)
    handle = _lock_codex_starts(workflow)
    try:
        first = workflow.run_script("tick", env=_env("claude"))
    finally:
        os.close(handle)

    assert first.returncode == 0, first.stdout + first.stderr
    if workflow.is_running("codex-7"):
        return
    assert (workflow.repo / ".local/workflow/merge-review-7").exists(), first.stdout
    later = workflow.run_script("tick", env={**_env("claude"), "WORKFLOW_NOW": str(_NOW + 180)})
    assert later.returncode == 0, later.stdout + later.stderr
    assert workflow.is_running("codex-7"), later.stdout + later.stderr


def test_r6_an_ordinary_codex_hand_back_held_by_the_start_lock_waits_a_tick_without_failing(
    workflow: Workflow,
) -> None:
    """A hand-back whose scope its start drops is an ordinary review, routed to Codex while
    Claude is tight. Another Codex start holds the lock: the tick must not fail, must keep the
    hand-back, must not hold later local starts, and starts the reviewer at the next tick."""
    import os

    _r6_conflict(workflow, program="claude")
    _config(workflow, review_program="auto")
    (workflow.state / "reviews-7.json").write_text("[]")
    _r6_both_usages(workflow, 95, False)
    handle = _lock_codex_starts(workflow)
    try:
        first = workflow.run_script("tick", env=_env("claude"))
    finally:
        os.close(handle)

    assert first.returncode == 0, first.stdout + first.stderr
    assert not workflow.is_running("codex-7"), first.stdout
    assert not workflow.is_running("review-7"), first.stdout
    assert (workflow.repo / ".local/workflow/merge-review-7").exists(), first.stdout

    later = workflow.run_script("tick", env={**_env("claude"), "WORKFLOW_NOW": str(_NOW + 180)})

    assert later.returncode == 0, later.stdout + later.stderr
    assert workflow.is_running("codex-7"), later.stdout + later.stderr


@pytest.mark.parametrize("review_program", ["claude", "auto"])
def test_r6_a_codex_conflict_reviewer_deferred_for_load_is_judged_as_on_main(
    workflow: Workflow, review_program: str,
) -> None:
    """A hand-back's reviewer held for the processors is no failure on `main` (75), whatever
    reviewer `conflict_review` names. The Codex one is judged the same under both settings."""
    _r6_conflict(workflow)
    _config(workflow, review_program=review_program)
    _r6_both_usages(workflow, 20, False)
    workflow.loadavg_file.write_text("1.00 9.00 1.00 1/100 1234\n")

    done = workflow.run_script("tick", env=_env("claude"))

    assert done.returncode == 0, (review_program, done.stdout + done.stderr)
    assert not workflow.is_running("codex-7")
    assert (workflow.repo / ".local/workflow/merge-review-7").exists()


@pytest.mark.parametrize("review_program", ["claude", "auto"])
def test_r6_an_ordinary_review_deferred_for_load_fails_the_tick_whichever_program_reviews(
    workflow: Workflow, review_program: str,
) -> None:
    """Claude is tight, so under `auto` the non-screen review goes to Codex; under `claude` it is
    local Claude. Held for the processors, both are judged as `main` judges a review start: the
    same exit, and no reviewer."""
    workflow.add_pull_request(7, draft=False)
    _config(workflow, review_program=review_program)
    _r6_both_usages(workflow, 95, False)
    workflow.loadavg_file.write_text("1.00 9.00 1.00 1/100 1234\n")

    done = workflow.run_script("tick", env=_env("claude"))

    assert "load 9.00 over 5 minutes" in done.stdout + done.stderr, done.stdout + done.stderr
    assert not workflow.is_running("review-7")
    assert not workflow.is_running("codex-7")
    assert done.returncode == 1, (review_program, done.stdout + done.stderr)


def test_r6_a_codex_wait_of_one_start_does_not_excuse_a_later_start_deferred_for_load(
    workflow: Workflow,
) -> None:
    """In one tick, pull request 7's Codex reviewer meets the start lock (a Codex wait, no
    failure), and pull request 9's local Claude reviewer (screen work, Claude has room, the cloud
    is full) is held for the processors. 7's Codex wait must not excuse 9's deferral: `main`
    fails the tick on a review start held for the load."""
    import os

    workflow.add_pull_request(7, draft=False)
    workflow.add_pull_request(9, draft=False)
    (workflow.state / "diff-9").write_text(_SCREEN_DIFF)
    _config(workflow, review_program="auto", cloud_sessions=1)
    _full_cloud(workflow)
    _r6_both_usages(workflow, 20, False)
    workflow.loadavg_file.write_text("1.00 9.00 1.00 1/100 1234\n")
    handle = _lock_codex_starts(workflow)
    try:
        done = workflow.run_script("tick", env=_env("claude"))
    finally:
        os.close(handle)

    assert "another Codex start is under way" in done.stdout + done.stderr, done.stdout + done.stderr
    assert "load 9.00 over 5 minutes" in done.stdout + done.stderr, done.stdout + done.stderr
    assert not workflow.is_running("review-9")
    assert not workflow.is_running("codex-7")
    assert done.returncode == 1, done.stdout + done.stderr


@pytest.mark.parametrize("claude_percent", [20, 95])
@pytest.mark.parametrize("codex_tight", [False, True])
@pytest.mark.parametrize("worker_program", ["auto", "claude", "codex", "cloud"])
def test_r6_a_codex_conflict_reviewer_starts_under_every_usage_and_worker_program(
    workflow: Workflow, worker_program: str, codex_tight: bool, claude_percent: int,
) -> None:
    """60e2fd8's rule at all four usage corners: `review_program auto` starts the Codex
    reviewer `conflict_review` names, never waiting on either program's usage."""
    _r6_conflict(workflow)
    _config(workflow, review_program="auto")
    _r6_both_usages(workflow, claude_percent, codex_tight)

    done = workflow.run_script("tick", env=_env(worker_program))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7"), done.stdout + done.stderr
    assert not (workflow.repo / ".local/workflow/merge-review-7").exists()


def test_r6_a_shadow_tick_names_the_same_wait_as_the_real_tick(workflow: Workflow) -> None:
    """Under both usages tight, a conflict resolution's Claude reviewer: the shadow tick reads
    the same route and the same reason as the real tick, and starts nothing."""
    _r6_conflict(workflow, program="claude")
    _config(workflow, review_program="auto")
    _r6_both_usages(workflow, 95, True)

    shadow = workflow.run_script("tick", "--shadow", env=_env("claude"))
    real = workflow.run_script("tick", env=_env("claude"))

    assert shadow.returncode == 0, shadow.stdout + shadow.stderr
    assert real.returncode == 0, real.stdout + real.stderr
    assert "7 waits for Claude: its usage is tight" in real.stdout, real.stdout
    assert "7 waits for Claude: its usage is tight" in shadow.stdout, shadow.stdout


@pytest.mark.parametrize("claude_percent", [20, 95])
@pytest.mark.parametrize("review_program", ["claude", "auto"])
def test_r6_a_codex_conflict_reviewer_restarted_after_it_stopped_is_not_held_by_usage(
    workflow: Workflow, review_program: str, claude_percent: int,
) -> None:
    """A step that fails halfway: the hand-back's Codex reviewer starts, then stops before it
    publishes. The next tick starts the pull request's reviewer again. `conflict_review` names
    Codex and Codex is now tight. Whatever Claude's usage, `review_program auto` makes the same
    start as `review_program claude`."""
    _r6_conflict(workflow)
    _config(workflow, review_program=review_program)
    _r6_both_usages(workflow, 20, False)
    first = workflow.run_script("tick", env=_env("claude"))
    assert first.returncode == 0, first.stdout + first.stderr
    assert workflow.is_running("codex-7"), first.stdout + first.stderr
    stopped = workflow.run("stop", "review-7")
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    assert not workflow.is_running("codex-7")
    # The resolution's merge is committed in the kept worktree, as the reviewer leaves it.
    worktree = workflow.repo / ".claude/worktrees/ticket-7"
    workflow.git("add", "-A", cwd=worktree)
    workflow.git("commit", "-q", "--no-edit", cwd=worktree)
    _r6_both_usages(workflow, claude_percent, True)

    done = workflow.run_script("tick", env={**_env("claude"), "WORKFLOW_NOW": str(_NOW + 600)})

    started = {name for name in ("codex-7", "review-7") if workflow.is_running(name)}
    assert done.returncode == 0, done.stdout + done.stderr
    assert "codex-7" in started, (review_program, claude_percent, done.stdout)
