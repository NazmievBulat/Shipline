"""Cloud room is measured from this installation's own records: the routing of `auto`, the
ceiling and the moves, with stand-in records, pull request states and a movable clock."""

import importlib
import json
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from workflow_harness import Workflow

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "workflow"
sys.path.insert(0, str(SCRIPTS))
cloud = importlib.import_module("cloud_workers")

_NOW = 1792432800
_URL = "https://claude.ai/code/session_01Cloud?from=cli&m=0"
_HEAD = "a" * 40
_PUSHED = "b" * 40
_MINUTE = 60
_MARKER = "<!-- cloud-worker -->"
_REAL_SLEEP = shutil.which("sleep", path="/usr/bin:/bin")


def _worker(started: int = _NOW, **more: object) -> dict[str, object]:
    return {
        "url": _URL,
        "started_at": started,
        "status": "working",
        "last_comment_id": 0,
        "last_comment_at": None,
        "launch_head": _HEAD,
        **more,
    }


def _reviewer(started: int = _NOW, **more: object) -> dict[str, object]:
    return _worker(started, **{"role": "review", "round_before": 0, **more})


def _pull(draft: bool = True, head: str = _HEAD, state: str = "OPEN") -> dict[str, object]:
    return {"state": state, "isDraft": draft, "headRefOid": head, "baseRefName": "main"}


# In flight: a worker until its pull request is ready, a reviewer until it publishes a round.


def test_a_worker_is_in_flight_until_its_pull_request_is_ready() -> None:
    assert cloud.in_flight(_worker(), _pull(draft=True))
    assert not cloud.in_flight(_worker(), _pull(draft=False))
    assert not cloud.in_flight(_worker(), _pull(state="MERGED"))
    assert not cloud.in_flight(_worker(), None)


def test_a_reviewer_is_in_flight_until_it_publishes_a_round() -> None:
    assert cloud.in_flight(_reviewer(), _pull(draft=False))
    assert not cloud.in_flight(_reviewer(round_at=_NOW), _pull(draft=False))
    # A reviewer that sent the pull request back has published its round.
    assert not cloud.in_flight(_reviewer(round_at=_NOW), _pull(draft=True))


def test_a_launch_refused_before_claude_ran_is_no_session() -> None:
    refused = _worker(url="", status="retryable")
    assert not cloud.in_flight(refused, _pull())
    # Launched, but its address is still being recovered: it may be a session.
    assert cloud.in_flight(_worker(url="", status="starting"), _pull())


# Life: the first report comment or the first push.


def test_life_is_the_first_report_or_the_first_push() -> None:
    quiet = _worker()
    cloud.note_life(quiet, _pull(), _NOW + 5 * _MINUTE)
    assert not quiet.get("life_at")

    reported = _worker(first_report_at=_NOW + 4 * _MINUTE)
    cloud.note_life(reported, _pull(), _NOW + 6 * _MINUTE)
    assert reported["life_at"] == _NOW + 4 * _MINUTE

    pushed = _worker()
    cloud.note_life(pushed, _pull(head=_PUSHED), _NOW + 7 * _MINUTE)
    assert pushed["life_at"] == _NOW + 7 * _MINUTE


def test_a_record_from_before_first_reports_were_kept_shows_life_by_its_last_report() -> None:
    older = _worker(_NOW - 180 * _MINUTE, last_comment_at=_NOW - 5 * _MINUTE)
    del older["launch_head"]
    cloud.note_life(older, _pull(), _NOW)
    assert older["life_at"] == _NOW - 5 * _MINUTE
    assert not cloud.waiting(older, _NOW)


def test_a_record_without_its_start_is_never_judged_waiting() -> None:
    record = {"url": "", "status": "starting", "last_comment_at": None}
    assert not cloud.waiting(record, _NOW)
    state = cloud.update_ceiling({}, [("cloud-8", record, True)], 20, _NOW)
    assert state["ceiling"] == 20
    assert state["launches"] == []


def test_a_record_without_its_launch_head_takes_the_first_head_it_sees() -> None:
    older = _worker()
    del older["launch_head"]
    cloud.note_life(older, _pull(), _NOW + _MINUTE)
    assert older["launch_head"] == _HEAD
    assert not older.get("life_at")


# The ceiling.


def _flights(*records: dict[str, object], draft: bool = True) -> list[tuple[str, dict, bool]]:
    return [
        (f"cloud-{number}", record, cloud.in_flight(record, _pull(draft=draft)))
        for number, record in enumerate(records, start=1)
    ]


def test_the_ceiling_starts_at_the_setting() -> None:
    state = cloud.update_ceiling({}, [], 20, _NOW)
    assert state["ceiling"] == 20
    assert cloud.room(state, 3, 20) == 17


def test_a_launch_without_life_sets_the_ceiling_to_those_in_flight() -> None:
    early = _NOW - 60 * _MINUTE
    running = [_worker(early, life_at=early + 2 * _MINUTE) for _ in range(4)]
    queued = _worker(_NOW - 20 * _MINUTE)

    state = cloud.update_ceiling({}, _flights(*running, queued), 20, _NOW)

    assert state["ceiling"] == 4
    assert queued["queue_noted"] == _NOW
    # Noted once: the same launch does not lower it again.
    again = cloud.update_ceiling(state, _flights(*running[:2], queued), 20, _NOW + 3 * _MINUTE)
    assert again["ceiling"] == 4


def test_a_launch_waits_20_minutes_before_it_counts_as_queued() -> None:
    queued = _worker(_NOW - 20 * _MINUTE + 1)
    assert cloud.update_ceiling({}, _flights(queued), 20, _NOW)["ceiling"] == 20
    assert not cloud.waiting(queued, _NOW)
    assert cloud.waiting(queued, _NOW + 1)


def test_the_ceiling_never_falls_below_one() -> None:
    queued = _worker(_NOW - 30 * _MINUTE)
    assert cloud.update_ceiling({}, _flights(queued), 20, _NOW)["ceiling"] == 1


def test_a_launch_without_life_never_raises_the_ceiling() -> None:
    early = _NOW - 60 * _MINUTE
    running = [_worker(early, life_at=early + 2 * _MINUTE) for _ in range(6)]
    queued = _worker(_NOW - 20 * _MINUTE)
    assert cloud.update_ceiling({"ceiling": 4}, _flights(*running, queued), 20, _NOW)["ceiling"] == 4


def test_a_setting_of_no_cloud_sessions_still_keeps_one_place() -> None:
    state = cloud.update_ceiling({}, [], 0, _NOW)
    assert state["ceiling"] == 1
    assert cloud.room(state, 0, 0) == 1


def _launched(minutes_ago: int, life_after: int | None) -> dict[str, object]:
    started = _NOW - minutes_ago * _MINUTE
    life = None if life_after is None else started + life_after * _MINUTE
    return _worker(started, life_at=life)


def test_the_ceiling_rises_by_two_when_every_launch_of_the_hour_showed_life_quickly() -> None:
    launches = [_launched(50, 3), _launched(30, 15), _launched(10, 1)]
    state = cloud.update_ceiling({"ceiling": 3}, _flights(*launches), 20, _NOW)
    assert state["ceiling"] == 5
    # Once an hour at most.
    assert cloud.update_ceiling(state, _flights(*launches), 20, _NOW + 59 * _MINUTE)["ceiling"] == 5
    later = [_launched(-50 + minutes, 2) for minutes in range(5)]
    assert cloud.update_ceiling(state, _flights(*later), 20, _NOW + 60 * _MINUTE)["ceiling"] == 7


def test_the_ceiling_rises_only_while_the_cloud_is_full_by_it() -> None:
    launches = [_launched(50, 3), _launched(30, 15)]
    assert cloud.update_ceiling({"ceiling": 3}, _flights(*launches), 20, _NOW)["ceiling"] == 3
    # Two in flight and one that finished this hour do not fill a ceiling of 3 either.
    done = _flights(*launches, draft=False) + _flights(_launched(10, 1))
    assert cloud.update_ceiling({"ceiling": 3}, done, 20, _NOW)["ceiling"] == 3


@pytest.mark.parametrize(
    "launches",
    [
        pytest.param([_launched(50, 3), _launched(30, 16)], id="one-slow"),
        pytest.param([_launched(50, 3), _launched(10, None)], id="one-not-yet"),
        pytest.param([], id="none"),
        pytest.param([_launched(70, 3), _launched(80, 3)], id="none-this-hour"),
    ],
)
def test_the_ceiling_holds_unless_every_launch_of_the_hour_showed_life_within_15_minutes(
    launches: list[dict[str, object]],
) -> None:
    state = cloud.update_ceiling({"ceiling": 2}, _flights(*launches), 20, _NOW)
    assert state["ceiling"] == 2


def test_the_ceiling_rises_to_twice_the_setting_at_most() -> None:
    launches = [_launched(5, 1), _launched(6, 1), _launched(7, 1)]
    state = cloud.update_ceiling({"ceiling": 3}, _flights(*launches), 2, _NOW)
    assert state["ceiling"] == 4
    later = [_launched(-115 - minutes, 1) for minutes in range(4)]
    state = cloud.update_ceiling(state, _flights(*later), 2, _NOW + 2 * 3600)
    assert state["ceiling"] == 4
    # A smaller setting caps a ceiling kept from a larger one.
    assert cloud.update_ceiling(state, [], 1, _NOW + 3 * 3600)["ceiling"] == 2


def test_the_ceiling_remembers_launches_whose_records_are_gone() -> None:
    slow = _launched(40, 18)
    state = cloud.update_ceiling({"ceiling": 1}, _flights(slow), 20, _NOW)
    # The slow launch finished and its record went, but it still holds the rise this hour.
    assert cloud.update_ceiling(state, _flights(_launched(5, 1)), 20, _NOW)["ceiling"] == 1


def test_a_launch_kept_ahead_of_the_clock_is_one_launch_with_its_record() -> None:
    # Kept by a tick before the clock was set back an hour; this tick clamped the record's start.
    launch = {"name": "cloud-1", "started_at": _NOW + 3600, "life_at": None}
    record = _worker(_NOW + 3600, life_at=_NOW)
    cloud.note_life(record, _pull(), _NOW)

    state = cloud.update_ceiling({"ceiling": 1, "launches": [launch]}, _flights(record), 20, _NOW)

    assert state["launches"] == [{"name": "cloud-1", "started_at": _NOW, "life_at": _NOW}]


def test_an_unreadable_ceiling_starts_again_at_the_setting() -> None:
    for kept in ({"ceiling": "x"}, {"ceiling": 0}, {"ceiling": True}, [], {"launches": "x"}):
        assert cloud.update_ceiling(kept, [], 20, _NOW)["ceiling"] == 20


# Stalls.


def test_a_worker_that_showed_life_and_then_stands_still_90_minutes_is_stalled() -> None:
    worker = _worker(_NOW, life_at=_NOW + 5 * _MINUTE)
    assert not cloud.stalled(worker, _NOW + 95 * _MINUTE - 1)
    assert cloud.stalled(worker, _NOW + 95 * _MINUTE)
    worker["last_comment_at"] = _NOW + 60 * _MINUTE
    assert not cloud.stalled(worker, _NOW + 95 * _MINUTE)
    assert cloud.stalled(worker, _NOW + 150 * _MINUTE)


def test_a_reviewer_is_stalled_after_60_minutes() -> None:
    reviewer = _reviewer(_NOW, life_at=_NOW + 5 * _MINUTE)
    assert not cloud.stalled(reviewer, _NOW + 65 * _MINUTE - 1)
    assert cloud.stalled(reviewer, _NOW + 65 * _MINUTE)


def test_a_session_waiting_for_the_owner_or_blocked_or_without_life_is_not_stalled() -> None:
    later = _NOW + 300 * _MINUTE
    asking = _worker(life_at=_NOW, status="asking")
    assert not cloud.stalled(asking, later)
    asking["answer_id"] = 9
    asking["answered_at"] = _NOW + _MINUTE
    assert cloud.stalled(asking, later)
    assert not cloud.stalled(_worker(life_at=_NOW, status="blocked"), later)
    assert not cloud.stalled(_worker(), later)


def test_a_change_of_the_pull_request_begins_a_new_stretch() -> None:
    worker = _worker(_NOW, life_at=_NOW + _MINUTE)
    cloud.note_life(worker, _pull(), _NOW + 2 * _MINUTE)
    cloud.note_life(worker, _pull(head=_PUSHED), _NOW + 80 * _MINUTE)
    assert worker["changed_at"] == _NOW + 80 * _MINUTE
    assert not cloud.stalled(worker, _NOW + 160 * _MINUTE)
    assert cloud.stalled(worker, _NOW + 170 * _MINUTE)


# Routing under `auto`.


@pytest.mark.parametrize(
    ("kind", "eligible", "codex", "room", "moved", "expected"),
    [
        # No screen work: Codex on the machine while it has room, then the cloud.
        ("worker", True, 0, 5, False, "codex"),
        ("worker", True, 7, 5, False, "codex"),
        ("worker", True, 8, 5, False, "cloud"),
        ("worker", True, 8, 0, False, "wait"),
        # Screen work: the cloud while it has room, then local Claude.
        ("worker", False, 0, 1, False, "cloud"),
        ("worker", False, 0, 0, False, "claude"),
        # Moved from the cloud's queue: the machine, within its limits.
        ("worker", True, 0, 5, True, "codex"),
        ("worker", True, 8, 5, True, "wait"),
        ("worker", False, 0, 5, True, "claude"),
        # Reviews: the cloud while it has room, then local Claude.
        ("review", True, 0, 1, False, "cloud"),
        ("review", False, 0, 0, False, "claude"),
        ("review", False, 0, 5, True, "claude"),
    ],
)
def test_auto_routes_each_start(
    kind: str, eligible: bool, codex: int, room: int, moved: bool, expected: str
) -> None:
    assert cloud.route(kind, eligible, codex, 8, room, moved) == expected


# The tick's pass over the records, with stand-in GitHub answers.

_GH_PATCH = """#!/bin/bash
if [[ "$1 $2 $3 $5" == "api -X PATCH -F" && $4 == repos/*/pulls/* && $6 == body=@* ]]; then
  echo "gh $*" >> "@STATE@/calls.log"
  [ ! -e "@STATE@/fail-gh-patch" ] || exit 1
  number=${4##*/}
  cp "${6#body=@}" "@STATE@/body-$number"
  exit 0
fi
exec bash "@STATE@/gh-usual" "$@"
"""


@pytest.fixture
def notes(workflow: Workflow) -> Path:
    usual = workflow.bin / "gh"
    (workflow.state / "gh-usual").write_text(usual.read_text())
    workflow.fake("gh", _GH_PATCH)
    folder = workflow.repo / ".local/workflow"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _snapshot(workflow: Workflow, pulls: dict[int, dict[str, object]]) -> Path:
    path = workflow.root / "pulls.json"
    path.write_text(
        json.dumps({str(number): {"number": number, **pull} for number, pull in pulls.items()})
    )
    return path


def _watch(
    workflow: Workflow, snapshot: Path, at: int, program: str = "auto"
) -> tuple[int, str, str]:
    done = workflow.run_python(
        "cloud_workers.py",
        "watch",
        str(workflow.repo),
        str(snapshot),
        program,
        env={"WORKFLOW_NOW": str(at), "TZ": "UTC"},
    )
    return done.returncode, done.stdout, done.stderr


def _watch_and_hand_off(
    workflow: Workflow, snapshot: Path, at: int, program: str = "auto", **env: str
) -> tuple[int, str, str]:
    """The tick's two passes: `watch` under the lock of decide, then `handoffs` after it."""
    watched = _watch(workflow, snapshot, at, program)
    if watched[0]:
        return watched
    done = workflow.run_python(
        "cloud_workers.py",
        "handoffs",
        str(workflow.repo),
        str(snapshot),
        env={"WORKFLOW_NOW": str(at), "TZ": "UTC", **env},
    )
    return done.returncode, done.stdout, done.stderr


def _keep(notes: Path, number: int, record: dict[str, object]) -> Path:
    path = notes / f"cloud-{number}"
    path.write_text(json.dumps(record) + "\n")
    return path


def _stuck(notes: Path) -> list[str]:
    folder = notes / "stuck.pending"
    if not folder.exists():
        return []
    return sorted(json.loads(event.read_text())["line"] for event in folder.iterdir())


def test_a_launch_without_life_is_moved_to_the_machine(workflow: Workflow, notes: Path) -> None:
    head = workflow.add_pull_request(7)
    (workflow.state / "body-7").write_text("## Task\n\nBackend workflow maintenance.")
    _keep(notes, 7, _worker(_NOW, launch_head=head))
    snapshot = _snapshot(workflow, {7: _pull(head=head)})

    early = _watch(workflow, snapshot, _NOW + 20 * _MINUTE - 1)
    assert early[0] == 0, early[2]
    assert (notes / "cloud-7").exists()

    done = _watch(workflow, snapshot, _NOW + 20 * _MINUTE)

    assert done[0] == 0, done[2]
    assert not (notes / "cloud-7").exists()
    [moved] = notes.glob("cloud-moved-7-*")
    record = json.loads(moved.read_text())
    assert record["moved_at"] == _NOW + 20 * _MINUTE
    assert record["url"] == _URL
    body = (workflow.state / "body-7").read_text()
    first = body.splitlines()[0]
    assert first.startswith("Moved to the machine at ")
    assert "stops now, without pushing or commenting" in first
    assert body.endswith("Backend workflow maintenance.")
    assert _stuck(notes) == ["moved cloud-7 to the machine: no life 20 min after its launch"]
    ceiling = json.loads((notes / "cloud-ceiling.json").read_text())
    assert ceiling["ceiling"] == 1
    assert ceiling["in_flight"] == 0
    # The machine takes it now, and a later look moves nothing again.
    assert cloud.moved_for(notes, "7", True)
    again = _watch(workflow, snapshot, _NOW + 25 * _MINUTE)
    assert again[0] == 0, again[2]
    assert len(workflow.calls("gh api -X PATCH")) == 1
    assert len(_stuck(notes)) == 1


def test_a_second_move_replaces_the_first_line(workflow: Workflow, notes: Path) -> None:
    head = workflow.add_pull_request(7)
    (workflow.state / "body-7").write_text(
        "Moved to the machine at 2026-10-19 10:00 UTC: an older line.\n\n## Task\n\nWork."
    )
    _keep(notes, 7, _worker(_NOW, launch_head=head))

    done = _watch(workflow, _snapshot(workflow, {7: _pull(head=head)}), _NOW + 30 * _MINUTE)

    assert done[0] == 0, done[2]
    lines = (workflow.state / "body-7").read_text().splitlines()
    assert lines[0].startswith("Moved to the machine at ")
    assert "older line" not in "\n".join(lines)
    assert lines[1:] == ["", "## Task", "", "Work."]


def test_nothing_moves_unless_the_program_is_auto(workflow: Workflow, notes: Path) -> None:
    head = workflow.add_pull_request(7)
    _keep(notes, 7, _worker(_NOW, launch_head=head))

    done = _watch(workflow, _snapshot(workflow, {7: _pull(head=head)}), _NOW + 30 * _MINUTE, "cloud")

    assert done[0] == 0, done[2]
    assert (notes / "cloud-7").exists()
    assert not workflow.calls("gh api -X PATCH")
    # Only `auto` measures the cloud's room.
    assert not (notes / "cloud-ceiling.json").exists()


@pytest.mark.parametrize("program", ["claude", "codex", "cloud"])
def test_other_programs_leave_the_records_as_they_are(
    workflow: Workflow, notes: Path, program: str
) -> None:
    head = workflow.add_pull_request(7)
    path = _keep(notes, 7, _worker(_NOW, launch_head=head))
    kept = path.read_text()

    done = _watch(workflow, _snapshot(workflow, {7: _pull(head=_PUSHED)}), _NOW + 30 * _MINUTE, program)

    assert done[0] == 0, done[2]
    assert path.read_text() == kept
    assert not (notes / "cloud-ceiling.json").exists()


def test_a_failed_description_edit_keeps_the_record_for_the_next_tick(
    workflow: Workflow, notes: Path
) -> None:
    head = workflow.add_pull_request(7)
    _keep(notes, 7, _worker(_NOW, launch_head=head))
    (workflow.state / "fail-gh-patch").touch()
    snapshot = _snapshot(workflow, {7: _pull(head=head)})

    failed = _watch(workflow, snapshot, _NOW + 30 * _MINUTE)

    assert failed[0] != 0
    assert (notes / "cloud-7").exists()
    assert not list(notes.glob("cloud-moved-7-*"))
    (workflow.state / "fail-gh-patch").unlink()
    done = _watch(workflow, snapshot, _NOW + 33 * _MINUTE)
    assert done[0] == 0, done[2]
    assert list(notes.glob("cloud-moved-7-*"))
    assert len(_stuck(notes)) == 1


def test_a_stalled_worker_gets_one_fresh_session_for_its_state(
    workflow: Workflow, notes: Path
) -> None:
    head = workflow.add_pull_request(7)
    _keep(notes, 7, _worker(_NOW, launch_head=head, first_report_at=_NOW + 2 * _MINUTE))
    snapshot = _snapshot(workflow, {7: _pull(head=head)})

    assert _watch(workflow, snapshot, _NOW + 3 * _MINUTE)[0] == 0
    assert _watch(workflow, snapshot, _NOW + 92 * _MINUTE - 1)[0] == 0
    assert (notes / "cloud-7").exists()
    done = _watch(workflow, snapshot, _NOW + 92 * _MINUTE)

    assert done[0] == 0, done[2]
    assert not (notes / "cloud-7").exists()
    assert _stuck(notes) == ["moved cloud-7 to the machine: stalled, no change for 90 min"]
    # A stall is no sign of a full cloud.
    assert json.loads((notes / "cloud-ceiling.json").read_text())["ceiling"] == 20
    # Once for this state: a new cloud record in the same state is not moved again.
    _keep(notes, 7, _worker(_NOW, launch_head=head, first_report_at=_NOW + 2 * _MINUTE))
    again = _watch(workflow, snapshot, _NOW + 200 * _MINUTE)
    assert again[0] == 0, again[2]
    assert (notes / "cloud-7").exists()
    assert len(_stuck(notes)) == 1


def test_a_moved_record_stops_routing_once_its_pull_request_changes_state(
    workflow: Workflow, notes: Path
) -> None:
    head = workflow.add_pull_request(7)
    _keep(notes, 7, _worker(_NOW, launch_head=head))
    assert _watch(workflow, _snapshot(workflow, {7: _pull(head=head)}), _NOW + 30 * _MINUTE)[0] == 0
    assert cloud.moved_for(notes, "7", True)
    assert not cloud.moved_for(notes, "7", False)

    ready = _snapshot(workflow, {7: _pull(draft=False, head=head)})
    assert _watch(workflow, ready, _NOW + 60 * _MINUTE)[0] == 0
    # Sent back later, its fix round may take the cloud again.
    assert not cloud.moved_for(notes, "7", True)
    [moved] = notes.glob("cloud-moved-7-*")
    assert json.loads(moved.read_text())["spent"] is True


def _review(round_number: int, result: str, head: str) -> dict[str, object]:
    return {
        "body": f"<!-- workflow-review round={round_number} result={result} -->\nEvidence.",
        "commit_id": head,
    }


def test_a_reviewer_leaves_flight_when_it_publishes_its_round(
    workflow: Workflow, notes: Path
) -> None:
    head = workflow.add_pull_request(7, draft=False)
    _keep(notes, 7, _reviewer(_NOW, launch_head=head, first_report_at=_NOW + _MINUTE))
    snapshot = _snapshot(workflow, {7: _pull(draft=False, head=head)})
    assert _watch(workflow, snapshot, _NOW + 5 * _MINUTE)[0] == 0
    assert json.loads((notes / "cloud-ceiling.json").read_text())["in_flight"] == 1

    (workflow.state / "reviews-7.json").write_text(json.dumps([_review(1, "passed", head)]))
    done = _watch(workflow, snapshot, _NOW + 30 * _MINUTE)

    assert done[0] == 0, done[2]
    record = json.loads((notes / "cloud-7").read_text())
    assert record["round_at"] == _NOW + 30 * _MINUTE
    assert json.loads((notes / "cloud-ceiling.json").read_text())["in_flight"] == 0
    # Its round is a change: it is not moved for 60 minutes after it.
    assert _watch(workflow, snapshot, _NOW + 89 * _MINUTE)[0] == 0
    assert (notes / "cloud-7").exists()


def test_a_round_published_before_the_review_started_is_not_its_round(
    workflow: Workflow, notes: Path
) -> None:
    head = workflow.add_pull_request(7, draft=False)
    (workflow.state / "reviews-7.json").write_text(json.dumps([_review(1, "sent-back", head)]))
    _keep(notes, 7, _reviewer(_NOW, launch_head=head, round_before=1))

    done = _watch(workflow, _snapshot(workflow, {7: _pull(draft=False, head=head)}), _NOW + 60)

    assert done[0] == 0, done[2]
    assert "round_at" not in json.loads((notes / "cloud-7").read_text())


def test_a_reviewer_that_sent_the_pull_request_back_gives_its_place_to_the_worker(
    workflow: Workflow, notes: Path
) -> None:
    head = workflow.add_pull_request(7)
    (workflow.state / "reviews-7.json").write_text(json.dumps([_review(1, "sent-back", head)]))
    _keep(
        notes,
        7,
        _reviewer(_NOW, launch_head=head, first_report_at=_NOW + _MINUTE, status="sent-back"),
    )

    done = _watch(workflow, _snapshot(workflow, {7: _pull(draft=True, head=head)}), _NOW + 600)

    assert done[0] == 0, done[2]
    assert not (notes / "cloud-7").exists()
    assert not (notes / "cloud-built-7").exists()


def test_a_finished_reviewer_of_a_stacked_pull_request_leaves_its_head_noted(
    workflow: Workflow, notes: Path
) -> None:
    head = workflow.add_pull_request(7, draft=False)
    (workflow.state / "reviews-7.json").write_text(json.dumps([_review(1, "passed", head)]))
    _keep(notes, 7, _reviewer(_NOW, launch_head=head, first_report_at=_NOW, status="finished"))
    stacked = {**_pull(draft=False, head=head), "baseRefName": "ticket/base"}

    done = _watch(workflow, _snapshot(workflow, {7: stacked}), _NOW + 600)

    assert done[0] == 0, done[2]
    assert not (notes / "cloud-7").exists()
    assert (notes / "review-7.head").read_text().strip() == head


def _handoff_stand_in(workflow: Workflow, refuse: bool = False) -> None:
    """`merge-when-current` of the installation, which only notes where it was called."""
    gate = workflow.script.parent / "merge-when-current"
    gate.write_text(
        '#!/bin/bash\necho "merge-when-current $* in $PWD" >> "%s/calls.log"\n'
        % workflow.state
        + ('echo "merge refused: checks failed" >&2\nexit 1\n' if refuse else "")
    )


def test_a_finished_reviewer_of_a_pull_request_on_main_has_its_merge_handed_off(
    workflow: Workflow, notes: Path
) -> None:
    head = workflow.add_pull_request(7, draft=False)
    (workflow.state / "reviews-7.json").write_text(json.dumps([_review(1, "passed", head)]))
    _keep(notes, 7, _reviewer(_NOW, launch_head=head, first_report_at=_NOW, status="finished"))
    _handoff_stand_in(workflow)
    snapshot = _snapshot(workflow, {7: _pull(draft=False, head=head)})

    # The watch leaves the handoff to its own pass, outside the lock of decide.
    assert _watch(workflow, snapshot, _NOW + 600)[0] == 0
    assert workflow.calls("merge-when-current") == []
    assert (notes / "cloud-7").exists()
    done = _watch_and_hand_off(workflow, snapshot, _NOW + 600)

    assert done[0] == 0, done[2]
    # From the clean worktree of the pull request, at its published head.
    assert workflow.calls("merge-when-current") == [
        f"merge-when-current --handoff 7 in {workflow.worktree(7)}"
    ]
    assert workflow.git("rev-parse", "HEAD", cwd=workflow.worktree(7)) == head
    assert not (notes / "cloud-7").exists()
    assert _stuck(notes) == []


@pytest.mark.parametrize("program", ["claude", "codex", "cloud"])
def test_a_cloud_reviewer_started_by_auto_is_handed_off_under_any_program(
    workflow: Workflow, notes: Path, program: str
) -> None:
    # Started under `auto`, for the ticket or before a switch; its round is published since.
    head = workflow.add_pull_request(7, draft=False)
    (workflow.state / "reviews-7.json").write_text(json.dumps([_review(1, "passed", head)]))
    _keep(notes, 7, _reviewer(_NOW, launch_head=head, first_report_at=_NOW, status="finished"))
    _handoff_stand_in(workflow)

    snapshot = _snapshot(workflow, {7: _pull(draft=False, head=head)})
    done = _watch_and_hand_off(workflow, snapshot, _NOW + 600, program)

    assert done[0] == 0, done[2]
    assert workflow.calls("merge-when-current") == [
        f"merge-when-current --handoff 7 in {workflow.worktree(7)}"
    ]
    assert not (notes / "cloud-7").exists()


def test_a_refused_handoff_is_named_once_and_leaves_the_round_to_a_fresh_reviewer(
    workflow: Workflow, notes: Path
) -> None:
    head = workflow.add_pull_request(7, draft=False)
    (workflow.state / "reviews-7.json").write_text(json.dumps([_review(1, "passed", head)]))
    _keep(notes, 7, _reviewer(_NOW, launch_head=head, first_report_at=_NOW, status="finished"))
    _handoff_stand_in(workflow, refuse=True)

    done = _watch_and_hand_off(
        workflow, _snapshot(workflow, {7: _pull(draft=False, head=head)}), _NOW + 600
    )

    assert done[0] == 0, done[2]
    assert not (notes / "cloud-7").exists()
    assert _stuck(notes) == [
        "cloud-7 review finished, but its handoff was refused: merge refused: checks failed"
    ]


def test_a_handoff_that_takes_too_long_is_stopped_whole_and_tried_again(
    workflow: Workflow, notes: Path
) -> None:
    head = workflow.add_pull_request(7, draft=False)
    (workflow.state / "reviews-7.json").write_text(json.dumps([_review(1, "passed", head)]))
    _keep(notes, 7, _reviewer(_NOW, launch_head=head, first_report_at=_NOW, status="finished"))
    gate = workflow.script.parent / "merge-when-current"
    # The harness's own `sleep` returns at once.
    # A child that would still be waiting for the merge lock after the handoff was given up.
    gate.write_text(
        '#!/bin/bash\n(%s 3; echo late >> "%s/late") &\nwait\n' % (_REAL_SLEEP, workflow.state)
    )
    snapshot = _snapshot(workflow, {7: _pull(draft=False, head=head)})

    done = _watch_and_hand_off(workflow, snapshot, _NOW + 600, WORKFLOW_HANDOFF_SECONDS="1")

    assert done[0] == 0, done[2]
    # Kept for the next tick's handoff: no fresh reviewer beside a late one.
    assert (notes / "cloud-7").exists()
    assert _stuck(notes) == [
        "cloud-7 review finished, but its handoff took over 1 s; the next tick tries it again"
    ]
    time.sleep(4)
    assert not (workflow.state / "late").exists()


def test_a_reviewer_that_published_its_round_but_never_ended_is_stalled(
    workflow: Workflow, notes: Path
) -> None:
    head = workflow.add_pull_request(7, draft=False)
    (workflow.state / "body-7").write_text("## Task\n\nBackend workflow maintenance.")
    _keep(
        notes,
        7,
        _reviewer(_NOW, launch_head=head, first_report_at=_NOW + _MINUTE, round_at=_NOW + 9 * _MINUTE),
    )
    snapshot = _snapshot(workflow, {7: _pull(draft=False, head=head)})

    assert _watch(workflow, snapshot, _NOW + 68 * _MINUTE)[0] == 0
    assert (notes / "cloud-7").exists()
    done = _watch(workflow, snapshot, _NOW + 69 * _MINUTE)

    assert done[0] == 0, done[2]
    assert not (notes / "cloud-7").exists()
    assert _stuck(notes) == ["moved cloud-7 to the machine: stalled, no change for 60 min"]


def test_a_session_whose_reports_are_unread_is_not_moved(workflow: Workflow, notes: Path) -> None:
    head = workflow.add_pull_request(7)
    _keep(notes, 7, _worker(_NOW, launch_head=head))
    (notes / "cloud-7.unread").write_text("1\n")

    done = _watch(workflow, _snapshot(workflow, {7: _pull(head=head)}), _NOW + 30 * _MINUTE)

    assert done[0] == 0, done[2]
    assert (notes / "cloud-7").exists()
    assert not list(notes.glob("cloud-moved-7-*"))


def test_room_counts_this_installations_records_against_the_ceiling(
    workflow: Workflow, notes: Path
) -> None:
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "cloud_sessions": 3}))
    pulls = {}
    for number in (7, 8, 9):
        head = workflow.add_pull_request(number, draft=number != 9)
        pulls[number] = _pull(draft=number != 9, head=head)
    _keep(notes, 7, _worker(_NOW))
    _keep(notes, 8, _worker(_NOW, url="", status="retryable"))
    _keep(notes, 9, _worker(_NOW))
    snapshot = _snapshot(workflow, pulls)

    done = workflow.run_python(
        "cloud_workers.py", "room", str(workflow.repo), str(snapshot),
        env={"WORKFLOW_NOW": str(_NOW)},
    )  # fmt: skip

    assert done.returncode == 0, done.stderr
    # 7 is in flight; 8 never launched; 9's pull request is ready.
    assert done.stdout.strip() == "2"


def test_session_list_shows_the_ceiling_with_the_number_in_flight(
    workflow: Workflow, notes: Path
) -> None:
    head = workflow.add_pull_request(7)
    _keep(notes, 7, _worker(_NOW, launch_head=head))
    assert _watch(workflow, _snapshot(workflow, {7: _pull(head=head)}), _NOW + 60)[0] == 0

    done = workflow.run("list", env={"WORKFLOW_NOW": str(_NOW + 60)})

    assert done.returncode == 0, done.stderr
    assert "cloud-places  1 in flight, ceiling 20" in done.stdout.splitlines()


def test_session_list_shows_an_empty_cloud_too(workflow: Workflow, notes: Path) -> None:
    assert _watch(workflow, _snapshot(workflow, {}), _NOW)[0] == 0

    done = workflow.run("list", env={"WORKFLOW_NOW": str(_NOW)})

    assert done.returncode == 0, done.stderr
    assert "cloud-places  0 in flight, ceiling 20" in done.stdout.splitlines()


@pytest.mark.parametrize("program", ["claude", "codex", "cloud"])
def test_other_programs_show_no_cloud_places(
    workflow: Workflow, notes: Path, program: str
) -> None:
    head = workflow.add_pull_request(7)
    _keep(notes, 7, _worker(_NOW, launch_head=head))
    assert _watch(workflow, _snapshot(workflow, {7: _pull(head=head)}), _NOW + 60, program)[0] == 0

    done = workflow.run("list", env={"WORKFLOW_NOW": str(_NOW + 60)})

    assert done.returncode == 0, done.stderr
    assert "cloud-places" not in done.stdout


def test_the_first_report_is_kept_as_life(workflow: Workflow, notes: Path) -> None:
    workflow.add_pull_request(7)
    _keep(notes, 7, _worker(_NOW))
    at = _NOW + 3 * _MINUTE
    comment = {
        "id": 5,
        "body": f"{_MARKER}\nStarted.",
        "created_at": datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "html_url": "https://github.com/example-org/example-app/pull/7#issuecomment-5",
        "user": {"login": "example-owner"},
    }
    (workflow.state / "comments-7.json").write_text(json.dumps([[comment]]))

    done = workflow.run_python(
        "cloud_workers.py", "poll", str(workflow.repo), env={"WORKFLOW_NOW": str(at + 60)}
    )

    assert done.returncode == 0, done.stderr
    assert json.loads((notes / "cloud-7").read_text())["first_report_at"] == at


def test_another_roles_late_end_leaves_the_open_question_and_its_answer(
    workflow: Workflow, notes: Path
) -> None:
    workflow.add_pull_request(7, draft=False)
    question = f"{_MARKER}\nWhich head should the review read, the old or the new one?"
    _keep(
        notes,
        7,
        _reviewer(_NOW, status="asking", message=question, last_comment_id=5, first_report_at=_NOW),
    )
    at = _NOW + 3 * _MINUTE

    def comment(number: int, body: str) -> dict[str, object]:
        return {
            "id": number,
            "body": body,
            "created_at": datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "html_url": f"https://github.com/example-org/example-app/pull/7#issuecomment-{number}",
            "user": {"login": "example-owner"},
        }

    comments = [
        comment(5, question),
        comment(6, "The new one."),
        comment(7, f"{_MARKER}\nDone.\n\nworker finished"),
    ]
    (workflow.state / "comments-7.json").write_text(json.dumps([comments]))

    done = workflow.run_python(
        "cloud_workers.py", "poll", str(workflow.repo), env={"WORKFLOW_NOW": str(at + 60)}
    )

    assert done.returncode == 0, done.stderr
    record = json.loads((notes / "cloud-7").read_text())
    # The worker's end is passed over, the question stays the session's, and its answer counts.
    assert record["last_comment_id"] == 5
    assert record["answer_id"] == 6
    assert "ends another session's work" in done.stdout


# The tick under `auto` starts the right program for each case.

_SCREEN_DIFF = (
    "diff --git a/ui/src/screen.tsx b/ui/src/screen.tsx\n"
    "--- a/screen.tsx\n+++ b/screen.tsx\n@@ -1 +1 @@\n"
    "-<button>Old</button>\n+<button>New</button>\n"
)


def _auto(workflow: Workflow, **settings: int) -> dict[str, str]:
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), **settings}))
    workflow.usage(20, datetime.fromtimestamp(_NOW + 7200, UTC).isoformat())
    return {"WORKFLOW_NOW": str(_NOW), "TZ": "UTC", "WORKFLOW_WORKER_PROGRAM": "auto"}


def _cloud_args(workflow: Workflow) -> list[str]:
    return (workflow.state / "cloud-args").read_bytes().decode().split("\0")[:-1]


def _full_cloud(workflow: Workflow) -> None:
    """Another ticket's cloud worker in flight, which fills a ceiling of one. It started over an
    hour ago, so no launch of the last hour raises the ceiling."""
    head = workflow.add_pull_request(8)
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    _keep(notes, 8, _worker(_NOW - 70 * _MINUTE, launch_head=head, first_report_at=_NOW - 69 * _MINUTE))


@pytest.mark.parametrize(
    ("review_program", "tight", "full", "screen", "reviewer"),
    [
        ("auto", "weekly", False, False, "codex"),
        ("auto", "five-hour", False, False, "codex"),
        ("auto", "", False, False, "cloud"),
        ("auto", "", True, False, "codex"),
        ("auto", "weekly", False, True, "wait"),
        ("auto", "", True, True, "claude"),
        ("claude", "weekly", False, False, "wait"),
    ],
)
def test_review_program_routes_the_independent_reviewer(
    workflow: Workflow, review_program: str, tight: str, full: bool, screen: bool, reviewer: str,
) -> None:
    workflow.add_pull_request(7, draft=False)
    env = _auto(workflow, cloud_sessions=1)
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": review_program}))
    workflow.usage(
        90 if tight == "five-hour" else 20,
        datetime.fromtimestamp(_NOW + 7200, UTC).isoformat(),
        seven=95 if tight == "weekly" else 20,
        seven_resets=datetime.fromtimestamp(_NOW + 3 * 86400, UTC).isoformat(),
    )
    if screen:
        (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
        (workflow.state / "body-7").write_text("Worker: Codex (a bug fix with no new UI)\n")
    if full:
        _full_cloud(workflow)

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7") == (reviewer == "codex")
    assert workflow.is_running("review-7") == (reviewer in {"codex", "claude"})
    assert (workflow.repo / ".local/workflow/cloud-7").exists() == (reviewer == "cloud")
    if reviewer == "codex":
        assert (workflow.notes(7) / "review-7.started").exists()
        assert not (workflow.repo / ".local/workflow/codex-resolved-7").exists()


@pytest.mark.parametrize("review_program", ["auto", "claude"])
@pytest.mark.parametrize("route", ["codex", "cloud", "wait", "released"])
def test_a_pull_request_the_tick_merged_gets_no_reviewer_under_either_review_program(
    workflow: Workflow, review_program: str, route: str,
) -> None:
    """The listing still shows 7 open and ready, its own reading says merged. Whatever its
    reviewer would have been, a Codex one, a cloud one, a wait for Claude's usage or a local one
    after a refused cloud launch, it gets none, no wait line and no release, and the tick passes.
    `review_program claude` routes no review to Codex: its "codex" case waits for Claude."""
    workflow.add_pull_request(7, draft=False)
    env = _auto(workflow, cloud_sessions=1)
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": review_program}))
    record = None
    if route in {"codex", "wait"}:
        workflow.usage(20, datetime.fromtimestamp(_NOW + 7200, UTC).isoformat(), seven=95,
                       seven_resets=datetime.fromtimestamp(_NOW + 3 * 86400, UTC).isoformat())
    if route == "wait":
        (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    if route == "released":
        record = _refused(workflow, 7, "review")
        _full_cloud(workflow)
    _, branch, head = (workflow.state / "pr" / "7").read_text().split()
    (workflow.state / "pr-now").mkdir(exist_ok=True)
    (workflow.state / "pr-now" / "7").write_text(f"MERGED {branch} {head}\n")

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert "7 waits" not in done.stdout
    assert not workflow.is_running("codex-7")
    assert not workflow.is_running("review-7")
    assert not (workflow.notes(7) / "review-7.started").exists()
    assert not workflow.calls("tmux cloud-7 new-session")
    if record is not None:
        assert json.loads(record.read_text())["status"] == "retryable"
    else:
        assert not (workflow.repo / ".local/workflow/cloud-7").exists()


@pytest.mark.parametrize(("review_program", "tight", "program", "manual"), [
    ("auto", False, "Claude (cloud)", False), ("auto", True, "Codex", False),
    ("claude", False, "Claude", False), ("claude", False, "Claude", True),
])
def test_review_program_names_the_published_round_once(
    workflow: Workflow, review_program: str, tight: bool, program: str, manual: bool,
) -> None:
    head = workflow.add_pull_request(7, draft=False)
    env = _auto(workflow)
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": review_program}))
    if review_program == "claude":
        env["WORKFLOW_WORKER_PROGRAM"] = "claude"
    if tight:
        workflow.usage(90, datetime.fromtimestamp(_NOW + 7200, UTC).isoformat())
    workflow.orchestrator("idle")
    history = workflow.state / "reviews-7.json"
    previous = {"body": "<!-- workflow-review round=1 result=sent-back -->", "commit_id": head}
    history.write_text(json.dumps([previous]))
    started = (workflow.run("start", "review", "7", env=env) if manual
               else workflow.run_script("tick", env=env))
    assert started.returncode == 0, started.stdout + started.stderr
    line = f"review-7 round 2: {program}"
    assert not any(line in message for message in workflow.sent())
    history.write_text(json.dumps([previous, {
        "body": "<!-- workflow-review round=2 result=passed -->", "commit_id": head,
        "submitted_at": datetime.fromtimestamp(_NOW + 120, UTC).isoformat(),
    }]))

    for elapsed in (180, 360):
        done = workflow.run_script("tick", env={**env, "WORKFLOW_NOW": str(_NOW + elapsed)})
        assert done.returncode == 0, done.stdout + done.stderr

    assert sum(line in message for message in workflow.sent()) == 1
    assert not any("review-7 round 1:" in message for message in workflow.sent())


def test_cloud_round_names_its_program_before_the_launch_address_is_known(
    workflow: Workflow, notes: Path,
) -> None:
    head = workflow.add_pull_request(7, draft=False)
    _keep(notes, 7, _reviewer(_NOW, launch_head=head, url="", status="starting"))
    (workflow.state / "reviews-7.json").write_text(json.dumps([_review(1, "passed", head)]))
    snapshot = _snapshot(workflow, {7: _pull(draft=False, head=head)})

    done = _watch(workflow, snapshot, _NOW + 180)

    assert done[0] == 0, done[2]
    pending = notes / "review-rounds.pending/review-round-7-1.json"
    assert json.loads(pending.read_text())["line"] == "review-7 round 1: Claude (cloud)"


def test_cloud_send_back_keeps_round_attribution_when_reviews_are_late(
    workflow: Workflow, notes: Path,
) -> None:
    head = workflow.add_pull_request(7)
    _keep(notes, 7, _reviewer(_NOW, launch_head=head, status="sent-back"))
    snapshot = _snapshot(workflow, {7: _pull(draft=True, head=head)})
    assert _watch(workflow, snapshot, _NOW + 180)[0] == 0
    assert not (notes / "cloud-7").exists()
    (workflow.state / "reviews-7.json").write_text(json.dumps([{
        **_review(1, "sent-back", head), "submitted_at": datetime.fromtimestamp(_NOW + 120, UTC).isoformat(),
    }]))

    reported = workflow.run_python("reviewer_start.py", "--report-rounds", str(notes), str(snapshot))

    assert reported.returncode == 0, reported.stdout + reported.stderr
    pending = notes / "review-rounds.pending/review-round-7-1.json"
    assert json.loads(pending.read_text())["line"] == "review-7 round 1: Claude (cloud)"


@pytest.mark.parametrize("program", ["auto", "claude"])
def test_a_cloud_review_launch_outranks_an_earlier_codex_start_after_a_merge(
    workflow: Workflow, notes: Path, program: str,
) -> None:
    """A Codex start kept for round 1 never published; a cloud reviewer started later did, and
    the pull request merged before a tick saw it in flight. The round is Claude's."""
    head = workflow.add_pull_request(7, draft=False)
    runs = notes / "review-runs/7-1.json"
    runs.parent.mkdir(parents=True, exist_ok=True)
    runs.write_text(json.dumps([{"program": "Codex", "head": head, "at": _NOW}]))
    _keep(notes, 7, _reviewer(_NOW + 600, launch_head=head, first_report_at=_NOW + 660))
    (workflow.state / "reviews-7.json").write_text(json.dumps([{
        **_review(1, "passed", head), "submitted_at": datetime.fromtimestamp(_NOW + 900, UTC).isoformat(),
    }]))
    snapshot = _snapshot(workflow, {7: _pull(draft=False, head=head, state="MERGED")})
    assert _watch(workflow, snapshot, _NOW + 1200, program)[0] == 0
    assert _watch(workflow, snapshot, _NOW + 1380, program)[0] == 0
    snapshot.write_text("{}")

    reported = workflow.run_python("reviewer_start.py", "--report-rounds", str(notes), str(snapshot))

    assert reported.returncode == 0, reported.stdout + reported.stderr
    pending = notes / "review-rounds.pending/review-round-7-1.json"
    assert json.loads(pending.read_text())["line"] == "review-7 round 1: Claude (cloud)"
    assert not runs.exists()
    # The record of the merged pull request stays; its launch is kept once, not every tick.
    assert _watch(workflow, snapshot, _NOW + 1560, program)[0] == 0
    assert not runs.exists()


def test_a_cloud_launch_kept_out_of_order_still_loses_to_a_later_start(
    workflow: Workflow, notes: Path,
) -> None:
    head = workflow.add_pull_request(7, draft=False)
    runs = notes / "review-runs/7-1.json"
    runs.parent.mkdir(parents=True, exist_ok=True)
    runs.write_text(json.dumps([{"program": "Codex", "head": head, "at": _NOW + 300}]))
    _keep(notes, 7, _reviewer(_NOW, launch_head=head, first_report_at=_NOW + 60))
    assert _watch(workflow, _snapshot(workflow, {7: _pull(draft=False, head=head)}), _NOW + 120)[0] == 0
    (workflow.state / "reviews-7.json").write_text(json.dumps([{
        **_review(1, "passed", head), "submitted_at": datetime.fromtimestamp(_NOW + 900, UTC).isoformat(),
    }]))
    snapshot = _snapshot(workflow, {})

    reported = workflow.run_python("reviewer_start.py", "--report-rounds", str(notes), str(snapshot))

    assert reported.returncode == 0, reported.stdout + reported.stderr
    pending = notes / "review-rounds.pending/review-round-7-1.json"
    assert json.loads(pending.read_text())["line"] == "review-7 round 1: Codex"


def test_a_reserved_cloud_review_keeps_its_launch_before_any_watch(
    workflow: Workflow, notes: Path,
) -> None:
    """A Codex start kept for round 1 never published. A cloud reviewer reserved later published
    round 1 before any watch ran; the round is still Claude's."""
    head = workflow.add_pull_request(7, draft=False)
    runs = notes / "review-runs/7-1.json"
    runs.parent.mkdir(parents=True, exist_ok=True)
    runs.write_text(json.dumps([{"program": "Codex", "head": head, "at": _NOW}]))
    reserved = workflow.run_python(
        "cloud_workers.py", "reserve", str(workflow.repo), "7", "--role", "review", "--head", head,
        env={"WORKFLOW_NOW": str(_NOW + 600)},
    )
    assert reserved.returncode == 0, reserved.stdout + reserved.stderr
    (workflow.state / "reviews-7.json").write_text(json.dumps([{
        **_review(1, "passed", head), "submitted_at": datetime.fromtimestamp(_NOW + 900, UTC).isoformat(),
    }]))

    reported = workflow.run_python("reviewer_start.py", "--report-rounds", str(notes),
                                   str(_snapshot(workflow, {})))

    assert reported.returncode == 0, reported.stdout + reported.stderr
    pending = notes / "review-rounds.pending/review-round-7-1.json"
    assert json.loads(pending.read_text())["line"] == "review-7 round 1: Claude (cloud)"


def test_one_unreadable_run_file_does_not_stop_other_round_reports(
    workflow: Workflow, notes: Path,
) -> None:
    workflow.add_pull_request(5, draft=False)
    head = workflow.add_pull_request(7, draft=False)
    runs = notes / "review-runs"
    runs.mkdir(parents=True, exist_ok=True)
    (runs / "5-1.json").write_text("{not json")
    (runs / "7-1.json").write_text(json.dumps([{"program": "Codex", "head": head, "at": _NOW}]))
    (workflow.state / "reviews-7.json").write_text(json.dumps([{
        **_review(1, "passed", head), "submitted_at": datetime.fromtimestamp(_NOW + 60, UTC).isoformat(),
    }]))

    reported = workflow.run_python("reviewer_start.py", "--report-rounds", str(notes),
                                   str(_snapshot(workflow, {})))

    assert reported.returncode == 1
    assert "pull request 5" in reported.stderr
    pending = notes / "review-rounds.pending/review-round-7-1.json"
    assert json.loads(pending.read_text())["line"] == "review-7 round 1: Codex"


def _full_disk(monkeypatch: pytest.MonkeyPatch) -> object:
    """`reviewer_start` in this process, its new run files refused as on a full disk."""
    starts = importlib.import_module("reviewer_start")

    def refused(*_: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(starts, "write_json", refused)
    return starts


def _published_round(workflow: Workflow, head: str, at: int, round_number: int = 1) -> None:
    (workflow.state / "reviews-7.json").write_text(json.dumps([{
        **_review(round_number, "passed", head),
        "submitted_at": datetime.fromtimestamp(at, UTC).isoformat(),
    }]))


def _reported_line(workflow: Workflow, notes: Path, round_number: int = 1) -> str | None:
    reported = workflow.run_python("reviewer_start.py", "--report-rounds", str(notes),
                                   str(_snapshot(workflow, {7: _pull(draft=False)})))
    assert reported.returncode == 0, reported.stdout + reported.stderr
    pending = notes / f"review-rounds.pending/review-round-7-{round_number}.json"
    return json.loads(pending.read_text())["line"] if pending.exists() else None


def test_a_start_that_cannot_be_kept_leaves_no_earlier_program_to_name(
    workflow: Workflow, notes: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Codex start of round 1 was kept and never published. A later start cannot be kept: no
    program is named for the round rather than Codex, and a start kept after it is named."""
    head = workflow.add_pull_request(7, draft=False)
    runs = notes / "review-runs/7-1.json"
    runs.parent.mkdir(parents=True, exist_ok=True)
    runs.write_text(json.dumps([{"program": "Codex", "head": head, "at": _NOW}]))
    starts = _full_disk(monkeypatch)

    with pytest.raises(OSError):
        starts.record_run(notes, "7", "1", head, "Claude", at=_NOW + 600)  # type: ignore[attr-defined]
    _published_round(workflow, head, _NOW + 900)

    assert _reported_line(workflow, notes) is None
    assert not runs.exists()
    monkeypatch.undo()
    _published_round(workflow, head, _NOW + 1500)
    starts.record_run(notes, "7", "1", head, "Claude", at=_NOW + 1200)  # type: ignore[attr-defined]
    assert _reported_line(workflow, notes) == "review-7 round 1: Claude"


def test_a_manual_start_whose_round_cannot_be_read_names_no_earlier_program(
    workflow: Workflow, notes: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manual start whose round cannot be read keeps no start: the kept starts of the pull
    request's rounds name none of them, and other pull requests keep theirs."""
    head = workflow.add_pull_request(7, draft=False)
    runs = notes / "review-runs"
    runs.mkdir(parents=True, exist_ok=True)
    kept = json.dumps([{"program": "Codex", "head": head, "at": _NOW}])
    for name in ("7-1.json", "7-2.json", "17-1.json"):
        (runs / name).write_text(kept)
    starts = importlib.import_module("reviewer_start")

    def unreadable(*_: object) -> None:
        raise starts.gate.Refused("the reviews cannot be read")

    monkeypatch.setattr(starts.gate, "api", unreadable)

    assert starts.record_run(notes, "7", "", head, "Claude") is None
    monkeypatch.undo()
    _published_round(workflow, head, _NOW + 900)

    assert _reported_line(workflow, notes) is None
    assert (runs / "17-1.json").read_text() == kept


def test_a_cloud_launch_that_cannot_be_kept_leaves_no_earlier_program_to_name(
    workflow: Workflow, notes: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cloud reviewer's launch that cannot be kept leaves no earlier Codex start to name its
    round, even if the pull request merges before a tick sees the round in flight."""
    head = workflow.add_pull_request(7, draft=False)
    runs = notes / "review-runs/7-1.json"
    runs.parent.mkdir(parents=True, exist_ok=True)
    runs.write_text(json.dumps([{"program": "Codex", "head": head, "at": _NOW}]))
    _full_disk(monkeypatch)
    record = _reviewer(_NOW + 600, launch_head=head, first_report_at=_NOW + 660)

    assert cloud._keep_launch(notes, record, "7") is False  # pyright: ignore[reportPrivateUsage]
    assert "launch_kept" not in record
    _published_round(workflow, head, _NOW + 900)

    assert _reported_line(workflow, notes) is None


def test_an_emptied_run_file_goes_without_a_reviews_read(workflow: Workflow, notes: Path) -> None:
    """Starts emptied in place, where their folder kept the file, name no round: the reporter
    drops the file and reads no reviews for it."""
    workflow.add_pull_request(7, draft=False)
    runs = notes / "review-runs/7-1.json"
    runs.parent.mkdir(parents=True, exist_ok=True)
    runs.write_text("")

    assert _reported_line(workflow, notes) is None
    assert not runs.exists()
    assert not [call for call in workflow.calls("gh") if "pulls/7/reviews" in call]


def test_an_unreadable_run_file_is_emptied_by_the_next_start(workflow: Workflow, notes: Path) -> None:
    """A start finds its round's file unreadable: it keeps no start beside it, and the file then
    reads as no starts, so the reporter stops failing on it."""
    head = workflow.add_pull_request(7, draft=False)
    runs = notes / "review-runs/7-1.json"
    runs.parent.mkdir(parents=True, exist_ok=True)
    runs.write_text("{not json")
    starts = importlib.import_module("reviewer_start")

    with pytest.raises(ValueError):
        starts.record_run(notes, "7", "1", head, "Claude", at=_NOW)

    _published_round(workflow, head, _NOW + 900)
    assert _reported_line(workflow, notes) is None


def test_a_launch_kept_again_after_a_lost_mark_is_one_start(workflow: Workflow, notes: Path) -> None:
    """A pass kept the launch, then failed before it could save its mark: the next pass keeps
    the same start again, and it is still one start."""
    head = workflow.add_pull_request(7, draft=False)
    reserved = workflow.run_python(
        "cloud_workers.py", "reserve", str(workflow.repo), "7", "--role", "review", "--head", head,
        env={"WORKFLOW_NOW": str(_NOW)},
    )
    assert reserved.returncode == 0, reserved.stdout + reserved.stderr
    record = json.loads((notes / "cloud-7").read_text())
    record.pop("launch_kept")
    _keep(notes, 7, record)

    assert _watch(workflow, _snapshot(workflow, {7: _pull(draft=False, head=head)}), _NOW + 60)[0] == 0

    assert len(json.loads((notes / "review-runs/7-1.json").read_text())) == 1


def test_an_unreadable_run_file_goes_with_its_closed_pull_request(
    workflow: Workflow, notes: Path,
) -> None:
    head = workflow.add_pull_request(7, draft=False)
    workflow.set_pull_request(7, "MERGED", head)
    runs = notes / "review-runs/7-1.json"
    runs.parent.mkdir(parents=True, exist_ok=True)
    runs.write_text("{not json")

    reported = workflow.run_python("reviewer_start.py", "--report-rounds", str(notes),
                                   str(_snapshot(workflow, {})))

    assert reported.returncode == 0, reported.stdout + reported.stderr
    assert not runs.exists()


def test_a_sent_back_cloud_launch_is_kept_on_its_launch_head(workflow: Workflow, notes: Path) -> None:
    """The handoff pass, which runs without the watch, keeps the launch of a reviewer whose start
    was not kept on the head it reviewed, not on a head the worker pushed since."""
    head = workflow.add_pull_request(7)
    _keep(notes, 7, _reviewer(_NOW, launch_head=head, status="sent-back"))
    snapshot = _snapshot(workflow, {7: _pull(draft=True, head="b" * 40)})

    done = workflow.run_python("cloud_workers.py", "handoffs", str(workflow.repo), str(snapshot),
                               env={"WORKFLOW_NOW": str(_NOW + 180), "TZ": "UTC"})

    assert done.returncode == 0, done.stdout + done.stderr
    assert not (notes / "cloud-7").exists()
    runs = json.loads((notes / "review-runs/7-1.json").read_text())
    assert [run["head"] for run in runs] == [head]


def test_an_unreadable_run_file_does_not_stop_a_cloud_reviewer_watch(
    workflow: Workflow, notes: Path,
) -> None:
    head = workflow.add_pull_request(7)
    runs = notes / "review-runs/7-1.json"
    runs.parent.mkdir(parents=True, exist_ok=True)
    runs.write_text("{not json")
    _keep(notes, 7, _reviewer(_NOW, launch_head=head, status="sent-back"))

    watched = _watch(workflow, _snapshot(workflow, {7: _pull(draft=True, head=head)}), _NOW + 180)

    assert watched[0] == 0, watched
    assert "cloud-7: cannot keep its launch" in watched[2]
    assert not (notes / "cloud-7").exists()


def test_review_program_reads_a_codex_send_back_without_the_bridge(workflow: Workflow) -> None:
    head = workflow.add_pull_request(7, draft=False)
    env = _auto(workflow)
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": "auto"}))
    workflow.usage(90, datetime.fromtimestamp(_NOW + 7200, UTC).isoformat())
    started = workflow.run_script("tick", env=env)
    assert started.returncode == 0, started.stdout + started.stderr
    assert workflow.is_running("codex-7")
    (workflow.state / "reviews-7.json").write_text(json.dumps([{
        "body": "<!-- workflow-review round=1 result=sent-back -->", "commit_id": head,
    }]))
    (workflow.notes(7) / "review-7.codex-turn.json").write_text(json.dumps({
        "last-assistant-message": "Findings published.\n\nreview sent back",
    }))
    before_draft = workflow.run_script("tick", env=env)
    assert before_draft.returncode == 0, before_draft.stdout + before_draft.stderr
    assert workflow.is_running("review-7")
    workflow.list_pull_request(7, draft=True)
    (workflow.state / "tmux/review-7").unlink()

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert "review-7 stopped" in done.stdout
    assert workflow.is_running("ticket-7")


def test_review_program_uses_reserved_places_before_worker_places(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    workflow.add_pull_request(8)
    workflow.add_pull_request(9)
    workflow.add_pull_request(10, draft=False)
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": "auto",
                                  "codex_review_reserve": 1, "codex_workers": 2}))
    defer = {"WORKFLOW_DEFER_START": "1", "WORKFLOW_WORKER_PROGRAM": "auto"}
    assert workflow.run("start", "review", "7", "codex", env=defer).returncode == 0
    worker = workflow.run("start", "worker", "8", "medium", "codex", env=defer)
    assert worker.returncode == 0, worker.stdout + worker.stderr
    for args in (("worker", "9", "medium", "codex"), ("review", "10", "codex")):
        held = workflow.run("start", *args, env=defer)
        assert held.returncode == 75, held.stdout + held.stderr
        assert "Codex count full (2/2)" in held.stderr
    assert workflow.run("stop", "ticket-8").returncode == 0
    overflow = workflow.run("start", "review", "10", "codex", env=defer)
    assert overflow.returncode == 0, overflow.stdout + overflow.stderr


@pytest.mark.parametrize(("workers", "reserve", "kept"), [(2, 2, 1), (2, 5, 1), (1, 2, 0), (3, 1, 1)])
def test_review_reserve_always_leaves_a_codex_worker_place(
    workflow: Workflow, workers: int, reserve: int, kept: int,
) -> None:
    workflow.add_pull_request(8)
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": "auto",
                                  "codex_review_reserve": reserve, "codex_workers": workers}))

    assert workflow.run("codex-worker-occupancy").stdout.strip() == str(kept)
    started = workflow.run("start", "worker", "8", "medium", "codex",
                           env={"WORKFLOW_DEFER_START": "1", "WORKFLOW_WORKER_PROGRAM": "auto"})
    assert started.returncode == 0, started.stdout + started.stderr


def test_review_program_does_not_start_a_codex_reviewer_on_a_draft(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": "auto"}))

    done = workflow.run("start", "review", "7", "codex")

    assert done.returncode == 1, done.stdout + done.stderr
    assert not workflow.is_running("codex-7")


@pytest.mark.parametrize("retryable", [False, True])
def test_review_program_routes_a_hand_back_to_a_fresh_reviewer(
    workflow: Workflow, retryable: bool,
) -> None:
    workflow.add_pull_request(7, draft=False)
    env = _auto(workflow)
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": "auto"}))
    workflow.usage(90, datetime.fromtimestamp(_NOW + 7200, UTC).isoformat())
    folder = workflow.repo / ".local/workflow"
    folder.mkdir(parents=True, exist_ok=True)
    hand_back = folder / "merge-review-7"
    hand_back.write_text(json.dumps({"reason": "checks failed"}))
    if retryable:
        _refused(workflow, 7, "review")

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7")
    assert not hand_back.exists()


@pytest.mark.parametrize("held", ["tight", "local starts held"])
def test_review_program_claude_holds_a_review_of_an_open_pull_request(
    workflow: Workflow, held: str,
) -> None:
    """Under the default `review_program claude`, a review that waits, for Claude's usage or for
    held local starts, starts nothing. One that waits for Claude reads its pull request first,
    once, so that one the tick merged gets no wait line. One held with the local starts outside
    `auto` is left at the top of the loop, before any read."""
    workflow.add_pull_request(7, draft=False)
    env = _auto(workflow)
    if held == "tight":
        workflow.usage(90, datetime.fromtimestamp(_NOW + 7200, UTC).isoformat())
    else:
        # A draft's start ahead of it waits for memory, which holds the later local starts.
        env["WORKFLOW_WORKER_PROGRAM"] = "claude"
        workflow.add_pull_request(6)
        workflow.pressure_file.write_text("some avg10=90.00 avg60=90.00 avg300=90.00 total=1\n")

    done = workflow.run_script("tick", env=env)

    # A start deferred for memory fails the tick, as on main.
    assert done.returncode == (0 if held == "tight" else 1), done.stdout + done.stderr
    assert not workflow.is_running("review-7")
    assert ("7 waits" in done.stdout) == (held == "tight"), done.stdout
    reads = workflow.calls("gh pr view 7")
    assert len(reads) == (1 if held == "tight" else 0), workflow.calls("gh pr view")


def test_review_program_keeps_cloud_room_with_local_workers(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    env = {**_auto(workflow), "WORKFLOW_WORKER_PROGRAM": "claude"}
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": "auto"}))

    first = workflow.run_script("tick", env=env)
    later = workflow.run_script("tick", env={**env, "WORKFLOW_NOW": str(_NOW + 180)})

    assert first.returncode == later.returncode == 0, first.stderr + later.stderr
    listed = workflow.run("list", env=env).stdout
    # The reviewer runs in the cloud; only the worker program `auto` measures its ceiling.
    assert "cloud-7  working" in listed
    assert "cloud-places" not in listed


def _automatic_review(workflow: Workflow, **settings: int) -> dict[str, str]:
    env = _auto(workflow, **settings)
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": "auto"}))
    return env


@pytest.mark.parametrize("shadow", [False, True])
def test_review_reserve_leaves_a_draft_eligible_for_the_cloud(workflow: Workflow, shadow: bool) -> None:
    workflow.add_worktree(7)
    workflow.running("ticket-7")
    workflow.notes(7).mkdir(parents=True, exist_ok=True)
    (workflow.notes(7) / "ticket-7.codex").touch()
    workflow.add_pull_request(8)

    args = ("--shadow",) if shadow else ()
    done = workflow.run_script("tick", *args, env=_automatic_review(workflow, codex_workers=2,
                                                                   codex_review_reserve=1))

    assert done.returncode == 0, done.stdout + done.stderr
    if shadow:
        assert "cloud-8 started" in (workflow.repo / ".local/shipline/shadow.log").read_text()
    else:
        assert (workflow.repo / ".local/workflow/cloud-8").exists()


def test_full_codex_count_does_not_hold_a_local_claude_review(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    workflow.add_pull_request(9, draft=False)
    (workflow.state / "diff-9").write_text(_SCREEN_DIFF)
    _full_cloud(workflow)

    done = workflow.run_script("tick", env=_automatic_review(workflow, cloud_sessions=1,
                                                            codex_workers=0))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("review-9")
    assert workflow.is_running("review-7")
    assert not workflow.is_running("codex-7")


def test_hand_back_with_kept_commits_recovers_in_local_claude(workflow: Workflow) -> None:
    worktree = workflow.add_worktree(7, draft=False)
    workflow.git("commit", "--allow-empty", "-m", "fix: kept for another push", cwd=worktree)
    _full_cloud(workflow)
    notes = workflow.repo / ".local/workflow"
    (notes / "merge-review-7").write_text(json.dumps({"reason": "the last push failed"}))

    done = workflow.run_script("tick", env=_automatic_review(workflow, cloud_sessions=1))

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("review-7")
    assert not workflow.is_running("codex-7")


def test_a_moved_review_keeps_claude_with_room_in_the_cloud(workflow: Workflow, notes: Path) -> None:
    head = workflow.add_pull_request(7, draft=False)
    _keep(notes, 7, _reviewer(_NOW, launch_head=head))
    snapshot = _snapshot(workflow, {7: _pull(draft=False, head=head)})
    now = _NOW + 30 * _MINUTE
    assert _watch(workflow, snapshot, now)[0] == 0
    env = {**_automatic_review(workflow), "WORKFLOW_NOW": str(now)}

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("review-7")
    assert not workflow.is_running("codex-7")


def test_auto_gives_work_without_screen_changes_to_codex(workflow: Workflow) -> None:
    workflow.add_pull_request(7)

    done = workflow.run_script("tick", env=_auto(workflow))

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("codex-7")
    assert not workflow.calls("tmux cloud-7 new-session")


def test_auto_sends_work_without_screen_changes_to_the_cloud_once_codex_is_full(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)

    done = workflow.run_script("tick", env=_auto(workflow, codex_workers=0))

    assert done.returncode == 0, done.stderr
    record = json.loads((workflow.repo / ".local/workflow/cloud-7").read_text())
    assert record["url"] == _URL
    assert record["role"] == "worker"
    assert not workflow.is_running("ticket-7")
    assert not workflow.is_running("codex-7")


def test_auto_lets_work_without_screen_changes_wait_when_codex_and_the_cloud_are_full(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)
    _full_cloud(workflow)

    done = workflow.run_script("tick", env=_auto(workflow, codex_workers=0, cloud_sessions=1))

    assert done.returncode == 0, done.stderr
    assert "7 waits: no room for Codex on the machine nor in the cloud" in done.stdout
    assert not (workflow.repo / ".local/workflow/cloud-7").exists()
    assert not workflow.is_running("ticket-7")


def test_auto_sends_screen_work_to_the_cloud_while_it_has_room(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)

    done = workflow.run_script("tick", env=_auto(workflow))

    assert done.returncode == 0, done.stderr
    assert json.loads((workflow.repo / ".local/workflow/cloud-7").read_text())["url"] == _URL
    assert (workflow.repo / ".local/workflow/cloud-built-7").exists()
    assert not workflow.is_running("ticket-7")
    sentence = _cloud_args(workflow)[3]
    assert sentence.startswith("Implement pull request 7")
    assert (
        "Never end your turn to wait for checks or answers: check every three minutes instead, "
        "with one GitHub call per check." in sentence
    )


def test_auto_gives_screen_work_to_local_claude_while_the_cloud_is_full(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    _full_cloud(workflow)

    done = workflow.run_script("tick", env=_auto(workflow, cloud_sessions=1))

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("ticket-7")
    assert not workflow.is_running("codex-7")
    assert not (workflow.repo / ".local/workflow/cloud-7").exists()


def test_auto_starts_an_independent_review_in_the_cloud(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    (workflow.state / "reviews-7.json").write_text(
        '[{"body":"<!-- workflow-review round=1 result=sent-back --> Fix it"}]'
    )

    done = workflow.run_script("tick", env=_auto(workflow))

    assert done.returncode == 0, done.stderr
    record = json.loads((workflow.repo / ".local/workflow/cloud-7").read_text())
    assert record["role"] == "review"
    assert record["round_before"] == 1
    assert not (workflow.repo / ".local/workflow/cloud-built-7").exists()
    assert not workflow.is_running("review-7")
    arguments = _cloud_args(workflow)
    # At the level a local reviewer would get.
    effort = workflow.run_script("review-effort", "7").stdout.split()[0]
    assert arguments[:3] == ["--effort", effort, "--cloud"]
    sentence = arguments[3]
    assert sentence.startswith("Review pull request 7")
    assert "report review finished on the last line" in sentence
    assert "never run merge-when-current" in sentence
    assert "check every three minutes instead, with one GitHub call per check" in sentence
    # The record keeps the tick from starting a local reviewer beside it.
    again = workflow.run_script("tick", env={**_auto(workflow), "WORKFLOW_NOW": str(_NOW + 180)})
    assert again.returncode == 0, again.stderr
    assert not workflow.is_running("review-7")
    assert len(workflow.calls(f"claude --effort {effort}")) == 1


def _refused(workflow: Workflow, number: int, role: str) -> Path:
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    return _keep(
        notes, number, {"url": "", "status": "retryable", "started_at": _NOW - 600, "role": role}
    )


def test_a_cloud_review_refused_before_claude_ran_is_tried_again(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    record = _refused(workflow, 7, "review")

    done = workflow.run_script("tick", env=_auto(workflow))

    assert done.returncode == 0, done.stderr
    kept = json.loads(record.read_text())
    assert kept["url"] == _URL
    assert kept["role"] == "review"
    assert not workflow.is_running("review-7")


def test_a_refused_cloud_review_starts_locally_while_the_cloud_is_full(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    record = _refused(workflow, 7, "review")
    _full_cloud(workflow)

    done = workflow.run_script("tick", env=_auto(workflow, cloud_sessions=1))

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("review-7")
    assert not record.exists()


def test_refused_screen_work_goes_to_local_claude_while_the_cloud_is_full(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    record = _refused(workflow, 7, "worker")
    _full_cloud(workflow)

    done = workflow.run_script("tick", env=_auto(workflow, cloud_sessions=1))

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("ticket-7")
    assert not record.exists()


def test_refused_work_without_screen_changes_waits_for_room_in_the_cloud(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)
    record = _refused(workflow, 7, "worker")
    _full_cloud(workflow)

    done = workflow.run_script("tick", env=_auto(workflow, codex_workers=0, cloud_sessions=1))

    assert done.returncode == 0, done.stderr
    assert "7 waits: no room for Codex on the machine nor in the cloud" in done.stdout
    assert json.loads(record.read_text())["status"] == "retryable"
    assert not workflow.calls("tmux cloud-7 new-session")


def test_a_cloud_prompt_names_its_launch_time_for_the_moved_line(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)

    done = workflow.run_script("tick", env=_auto(workflow))

    assert done.returncode == 0, done.stderr
    sentence = _cloud_args(workflow)[3]
    launched = datetime.fromtimestamp(_NOW, UTC).strftime("%Y-%m-%d %H:%M")
    assert (
        f"This session was launched at {launched} UTC. Read the description again before each "
        "push and each report: when its first line says the ticket moved to the machine at "
        f"{launched} UTC or later, stop at once without pushing or commenting." in sentence
    )


def test_auto_starts_a_local_review_while_the_cloud_is_full(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    _full_cloud(workflow)

    done = workflow.run_script("tick", env=_auto(workflow, cloud_sessions=1))

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("review-7")
    assert not (workflow.repo / ".local/workflow/cloud-7").exists()


def test_a_review_takes_the_free_cloud_place_before_a_new_build(workflow: Workflow) -> None:
    # The draft is the older ticket, which the merge train's order would start first.
    workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    workflow.add_pull_request(9, draft=False)

    done = workflow.run_script("tick", env=_auto(workflow, cloud_sessions=1))

    assert done.returncode == 0, done.stderr
    notes = workflow.repo / ".local/workflow"
    assert json.loads((notes / "cloud-9").read_text())["role"] == "review"
    assert not (notes / "cloud-7").exists()
    assert workflow.is_running("ticket-7")


def test_a_ticket_moved_from_the_cloud_starts_on_the_machine(workflow: Workflow) -> None:
    head = workflow.add_pull_request(7)
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    usual = workflow.bin / "gh"
    (workflow.state / "gh-usual").write_text(usual.read_text())
    workflow.fake("gh", _GH_PATCH)
    _keep(notes, 7, _worker(_NOW - 25 * _MINUTE, launch_head=head))

    done = workflow.run_script("tick", env=_auto(workflow))

    assert done.returncode == 0, done.stderr
    assert not (notes / "cloud-7").exists()
    assert list(notes.glob("cloud-moved-7-*"))
    # No screen work: Codex, never the cloud again in this state.
    assert workflow.is_running("codex-7")
    assert not workflow.calls("tmux cloud-7 new-session")
    assert (workflow.state / "body-7").read_text().startswith("Moved to the machine at ")


def _moving(workflow: Workflow) -> Path:
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    usual = workflow.bin / "gh"
    (workflow.state / "gh-usual").write_text(usual.read_text())
    workflow.fake("gh", _GH_PATCH)
    return notes


def test_moved_screen_work_starts_with_local_claude(workflow: Workflow) -> None:
    head = workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    notes = _moving(workflow)
    _keep(notes, 7, _worker(_NOW - 25 * _MINUTE, launch_head=head))

    done = workflow.run_script("tick", env=_auto(workflow))

    assert done.returncode == 0, done.stderr
    assert list(notes.glob("cloud-moved-7-*"))
    assert workflow.is_running("ticket-7")
    assert not workflow.is_running("codex-7")
    assert not workflow.calls("tmux cloud-7 new-session")


def test_a_moved_review_starts_a_local_reviewer(workflow: Workflow) -> None:
    head = workflow.add_pull_request(7, draft=False)
    notes = _moving(workflow)
    _keep(notes, 7, _reviewer(_NOW - 25 * _MINUTE, launch_head=head))

    done = workflow.run_script("tick", env=_auto(workflow))

    assert done.returncode == 0, done.stderr
    assert list(notes.glob("cloud-moved-7-*"))
    assert workflow.is_running("review-7")
    assert not (notes / "cloud-7").exists()


def test_other_programs_keep_their_meaning_beside_auto(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    env = _auto(workflow)
    env["WORKFLOW_WORKER_PROGRAM"] = "cloud"

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stderr
    # Reviewers stay local unless the program is auto.
    assert workflow.is_running("review-7")
    assert not (workflow.repo / ".local/workflow/cloud-7").exists()


def test_the_wake_shows_the_ceiling_with_the_number_in_flight(workflow: Workflow) -> None:
    head = workflow.add_pull_request(7)
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    _keep(notes, 7, _worker(_NOW, launch_head=head))
    assert _watch(workflow, _snapshot(workflow, {7: _pull(head=head)}), _NOW + 60)[0] == 0
    workflow.orchestrator("idle")

    # The routine look runs at night: 18:00 UTC is 03:00 in Tokyo.
    done = workflow.run_script("wake", env={"WORKFLOW_NOW": str(_NOW + 60), "TZ": "Asia/Tokyo"})

    assert done.returncode == 0, done.stderr
    [message] = workflow.sent()
    assert "Cloud: 1 in flight, ceiling 20." in message
    assert "cloud-places" not in message


# The line of the cloud's places that `session list` ends with is no session.

_LISTED = "ticket-7  busy\ncloud-8  working  https://example.invalid  3 min\ncloud-places  1 in flight, ceiling 20\n"


def test_the_metrics_do_not_count_the_cloud_places_as_a_session() -> None:
    metrics = importlib.import_module("workflow_metrics")
    assert metrics._states(_LISTED) == {"ticket-7": "busy", "cloud-8": "working"}


def test_decide_does_not_count_the_cloud_places_as_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decisions = importlib.import_module("decisions")
    listed = subprocess.CompletedProcess([], 0, stdout=_LISTED, stderr="")
    monkeypatch.setattr(decisions.subprocess, "run", lambda *args, **kwargs: listed)
    assert decisions.sessions() == {"ticket-7", "cloud-8"}


def test_the_merge_driver_does_not_count_the_cloud_places_as_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = importlib.import_module("merge_driver")
    listed = subprocess.CompletedProcess([], 0, stdout=_LISTED, stderr="")
    monkeypatch.setattr(driver.gate, "command", lambda *args, **kwargs: listed)
    assert driver._sessions() == {"7", "8"}


def _running_codex_worker(workflow: Workflow, number: int) -> None:
    workflow.add_worktree(number)
    workflow.running(f"ticket-{number}")
    workflow.notes(number).mkdir(parents=True, exist_ok=True)
    (workflow.notes(number) / f"ticket-{number}.codex").touch()


@pytest.mark.parametrize("review_program", ["claude", "auto"])
@pytest.mark.parametrize("shadow", [False, True])
def test_review_program_leaves_the_worker_program_codex_uncounted(
    workflow: Workflow, review_program: str, shadow: bool,
) -> None:
    """`codex_workers` and its reserve count the worker program auto's builds only."""
    _running_codex_worker(workflow, 5)
    workflow.add_pull_request(8)
    env = {**_auto(workflow, codex_workers=1), "WORKFLOW_WORKER_PROGRAM": "codex"}
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": review_program}))

    done = workflow.run_script("tick", *(("--shadow",) if shadow else ()), env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert "Codex" not in done.stdout + done.stderr
    if shadow:
        log = (workflow.repo / ".local/shipline/shadow.log").read_text()
        assert "ticket-8 started" in log, log
    else:
        assert workflow.is_running("codex-8"), done.stdout + done.stderr


def test_review_program_default_reserve_leaves_a_seventh_codex_build(workflow: Workflow) -> None:
    for number in range(1, 7):
        _running_codex_worker(workflow, number)
    workflow.add_pull_request(8)
    env = {**_automatic_review(workflow), "WORKFLOW_WORKER_PROGRAM": "codex"}

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-8"), done.stdout + done.stderr


@pytest.mark.parametrize(("default", "recorded", "held"), [
    ("auto", None, True), ("codex", None, False), ("claude", None, False),
    ("auto", "codex", False), ("codex", "auto", True), ("auto", "  auto\n", True),
])
def test_review_program_counts_a_codex_build_by_its_worker_program(
    workflow: Workflow, default: str, recorded: str | None, held: bool,
) -> None:
    _running_codex_worker(workflow, 5)
    workflow.add_pull_request(8)
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": "auto",
                                  "codex_workers": 2, "codex_review_reserve": 1}))
    if recorded is not None:
        notes = workflow.repo / ".local/workflow"
        notes.mkdir(parents=True, exist_ok=True)
        (notes / "worker-program-8").write_text(recorded)

    done = workflow.run("start", "worker", "8", "medium", "codex",
                        env={"WORKFLOW_DEFER_START": "1", "WORKFLOW_WORKER_PROGRAM": default})

    if held:
        assert done.returncode == 75, done.stdout + done.stderr
        assert "Codex review reserve (1 places of 2)" in done.stderr
    else:
        assert done.returncode == 0, done.stdout + done.stderr
        assert workflow.is_running("codex-8")


def test_review_program_reads_the_default_worker_program_from_its_file(workflow: Workflow) -> None:
    _running_codex_worker(workflow, 5)
    workflow.add_pull_request(8)
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "review_program": "auto",
                                  "codex_workers": 2, "codex_review_reserve": 1}))
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "worker-program").write_text("auto\n")

    done = workflow.run("start", "worker", "8", "medium", "codex", env={"WORKFLOW_DEFER_START": "1"})

    assert done.returncode == 75, done.stdout + done.stderr
    assert "Codex review reserve (1 places of 2)" in done.stderr


def test_review_program_gives_a_codex_reviewer_its_reserve_beside_uncounted_builds(
    workflow: Workflow,
) -> None:
    """Builds of the worker program codex may fill `codex_workers`; a review still takes a
    reserved place."""
    for number in (3, 4):
        _running_codex_worker(workflow, number)
    workflow.add_pull_request(7, draft=False)
    env = {**_automatic_review(workflow, codex_workers=2, codex_review_reserve=1),
           "WORKFLOW_WORKER_PROGRAM": "codex"}
    workflow.usage(90, datetime.fromtimestamp(_NOW + 7200, UTC).isoformat())

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7"), done.stdout + done.stderr
    workflow.add_pull_request(9, draft=False)
    held = workflow.run("start", "review", "9", "codex", env={"WORKFLOW_DEFER_START": "1"})
    assert held.returncode == 75, held.stdout + held.stderr
    assert "Codex count full (3/2)" in held.stderr


@pytest.mark.parametrize("left_by", ["same", "auto"])
@pytest.mark.parametrize("program", ["cloud", "claude", "codex"])
def test_review_program_leaves_the_ceiling_of_other_worker_programs_alone(
    workflow: Workflow, program: str, left_by: str,
) -> None:
    """Under a worker program other than `auto`, the cloud's ceiling stays as it was: the pick
    reads it for builds, whose count `review_program` does not change."""
    _automatic_review(workflow, cloud_sessions=20)
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    pulls = {}
    for number, minutes in ((7, 25), (8, 10), (9, 5)):
        head = workflow.add_pull_request(number)
        _keep(notes, number, _worker(_NOW - minutes * _MINUTE, launch_head=head))
        pulls[number] = _pull(head=head)
    kept = {"ceiling": 12, "changed_at": _NOW - 7200, "launches": [], "in_flight": 2,
            "program": program if left_by == "same" else "auto"}
    (notes / "cloud-ceiling.json").write_text(json.dumps(kept))
    if left_by == "auto":
        assert cloud.places(notes) == "2 in flight, ceiling 12"

    watched = _watch(workflow, _snapshot(workflow, pulls), _NOW, program)

    assert watched[0] == 0, watched
    state = json.loads((notes / "cloud-ceiling.json").read_text())
    assert state == {**kept, "program": program}
    assert cloud.places(notes) == ""


def _refused_cloud(workflow: Workflow, notes: Path) -> dict[int, dict[str, object]]:
    """`cloud_sessions` 2: cloud reviewer 9 came to life and runs, and cloud reviewer 8 was
    launched 20 minutes ago and never came to life. The cloud is full."""
    pulls: dict[int, dict[str, object]] = {}
    for number, started, life in ((9, _NOW - 10 * _MINUTE, _NOW - 9 * _MINUTE),
                                  (8, _NOW - 20 * _MINUTE, None)):
        head = workflow.add_pull_request(number, draft=False)
        (workflow.state / f"body-{number}").write_text("## Task\n\nBackend maintenance.")
        more: dict[str, object] = {"launch_head": head}
        if life:
            more["first_report_at"] = life
        _keep(notes, number, _reviewer(started, **more))
        pulls[number] = _pull(draft=False, head=head)
    pulls[7] = _pull(draft=False, head=workflow.add_pull_request(7, draft=False))
    return pulls


def _review_room(workflow: Workflow, snapshot: Path) -> tuple[str, str]:
    """What the tick's `review_route` reads: the route of a review, then the room."""
    env = {"WORKFLOW_NOW": str(_NOW), "TZ": "UTC"}
    routed = workflow.run_python(
        "cloud_workers.py", "route", str(workflow.repo), str(snapshot), "7", "review", "0", "0",
        "0", "0", "-", env=env,
    )
    room = workflow.run_python("cloud_workers.py", "room", str(workflow.repo), str(snapshot), env=env)
    assert routed.returncode == room.returncode == 0, routed.stderr + room.stderr
    return routed.stdout.strip(), room.stdout.strip()


@pytest.mark.parametrize("program", ["auto", "claude", "codex", "cloud"])
def test_review_program_measures_the_review_room_whatever_the_worker_program(
    workflow: Workflow, notes: Path, program: str,
) -> None:
    """Done means 2 holds under every worker program: a cloud that refused a reviewer has no room
    for the next review, in the route and in the room `review_route` reads. Only the worker
    program `auto` writes the ceiling the pick reads for builds."""
    _automatic_review(workflow, cloud_sessions=2)
    snapshot = _snapshot(workflow, _refused_cloud(workflow, notes))

    watched = _watch(workflow, snapshot, _NOW, program)

    assert watched[0] == 0, watched
    assert not (notes / "cloud-8").exists(), "the reviewer with no life was not moved"
    assert _review_room(workflow, snapshot) == ("claude", "0")
    assert (notes / "cloud-ceiling.json").exists() == (program == "auto")


@pytest.mark.parametrize("program", ["claude", "codex", "cloud"])
def test_review_program_review_room_leaves_the_builds_queue_mark(
    workflow: Workflow, notes: Path, program: str,
) -> None:
    """The review room's own measurement marks a waiting launch under its own name: when the
    worker program becomes `auto`, its ceiling still drops for that launch once."""
    _automatic_review(workflow, cloud_sessions=4)
    pulls = {}
    for number, minutes, life in ((7, 25, None), (8, 10, 9), (9, 5, 4)):
        head = workflow.add_pull_request(number)
        (workflow.state / f"body-{number}").write_text("## Task\n\nBackend maintenance.")
        more: dict[str, object] = {"launch_head": head}
        if life:
            more["first_report_at"] = _NOW - life * _MINUTE
        _keep(notes, number, _worker(_NOW - minutes * _MINUTE, **more))
        pulls[number] = _pull(head=head)
    snapshot = _snapshot(workflow, pulls)

    assert _watch(workflow, snapshot, _NOW, program)[0] == 0
    assert "queue_noted" not in json.loads((notes / "cloud-7").read_text())
    assert _review_room(workflow, snapshot)[1] == "0"
    assert not (notes / "cloud-ceiling.json").exists()

    assert _watch(workflow, snapshot, _NOW + _MINUTE, "auto")[0] == 0
    assert json.loads((notes / "cloud-ceiling.json").read_text())["ceiling"] == 2
    assert not (notes / "cloud-review-ceiling.json").exists()


def test_review_program_review_room_starts_from_the_ceiling_auto_measured(
    workflow: Workflow, notes: Path,
) -> None:
    """A switch from the worker program `auto` keeps the measured room for reviews; the
    builds' ceiling is left as it was."""
    _automatic_review(workflow, cloud_sessions=20)
    head = workflow.add_pull_request(9, draft=False)
    _keep(notes, 9, _reviewer(_NOW - 50 * _MINUTE, launch_head=head,
                              first_report_at=_NOW - 49 * _MINUTE))
    pulls = {9: _pull(draft=False, head=head),
             7: _pull(draft=False, head=workflow.add_pull_request(7, draft=False))}
    kept = {"ceiling": 1, "changed_at": _NOW - 600, "launches": [], "in_flight": 1,
            "program": "auto"}
    (notes / "cloud-ceiling.json").write_text(json.dumps(kept))
    snapshot = _snapshot(workflow, pulls)

    assert _watch(workflow, snapshot, _NOW, "claude")[0] == 0

    assert _review_room(workflow, snapshot) == ("claude", "0")
    assert json.loads((notes / "cloud-ceiling.json").read_text()) == {**kept, "program": "claude"}


def test_review_program_claude_reads_the_builds_ceiling_again(
    workflow: Workflow, notes: Path,
) -> None:
    """Back to `review_program` claude, the review room's measurement goes: a review of a
    ticket recorded `auto` reads the ceiling as before."""
    _auto(workflow, cloud_sessions=2)
    head = workflow.add_pull_request(9, draft=False)
    _keep(notes, 9, _reviewer(_NOW - 10 * _MINUTE, launch_head=head,
                              first_report_at=_NOW - 9 * _MINUTE))
    snapshot = _snapshot(workflow, {
        9: _pull(draft=False, head=head),
        7: _pull(draft=False, head=workflow.add_pull_request(7, draft=False)),
    })
    (notes / "cloud-review-ceiling.json").write_text(json.dumps({"ceiling": 1, "launches": []}))

    assert _watch(workflow, snapshot, _NOW, "claude")[0] == 0

    assert not (notes / "cloud-review-ceiling.json").exists()
    assert _review_room(workflow, snapshot) == ("cloud", "1")


def test_review_program_routes_past_a_refused_cloud_under_the_worker_program_claude(
    workflow: Workflow, notes: Path,
) -> None:
    """The tick reads the review room after its watch: an eligible review goes to Codex."""
    env = {**_automatic_review(workflow, cloud_sessions=2), "WORKFLOW_WORKER_PROGRAM": "claude"}
    _refused_cloud(workflow, notes)

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("codex-7"), done.stdout + done.stderr
    assert not (notes / "cloud-7").exists()


@pytest.mark.parametrize("program", ["claude", "codex", "cloud"])
def test_review_program_leaves_the_records_of_other_worker_programs_as_they_are(
    workflow: Workflow, notes: Path, program: str,
) -> None:
    """The review room looks at the cloud's workers without writing their records or spending
    their moves: under another worker program, builds see them as `review_program` claude
    leaves them. Its queue mark is kept with the review room, so the room stays measured."""
    _automatic_review(workflow, cloud_sessions=2)
    head = workflow.add_pull_request(7)
    path = _keep(notes, 7, _worker(_NOW + 5 * _MINUTE, launch_head=head))
    kept = path.read_text()
    moved = notes / "cloud-moved-8-100"
    moved.write_text(json.dumps({**_worker(_NOW - 90 * _MINUTE), "moved_at": _NOW - 60 * _MINUTE}))
    kept_moved = moved.read_text()
    snapshot = _snapshot(workflow, {7: _pull(head=_PUSHED)})

    for at in (_NOW + 30 * _MINUTE, _NOW + 40 * _MINUTE):
        done = _watch(workflow, snapshot, at, program)
        assert done[0] == 0, done[2]
        assert path.read_text() == kept
        assert moved.read_text() == kept_moved
    assert not (notes / "cloud-ceiling.json").exists()
    assert (notes / "cloud-review-ceiling.json").exists()


@pytest.mark.parametrize("program", ["claude", "codex", "cloud"])
def test_review_program_keeps_the_review_room_queue_mark_between_ticks(
    workflow: Workflow, notes: Path, program: str,
) -> None:
    """A worker launch waiting in the queue lowers the review room once, and later ticks keep
    it lowered without lowering it again."""
    _automatic_review(workflow, cloud_sessions=4)
    pulls = {}
    for number, minutes, life in ((7, 25, None), (8, 10, 9), (9, 5, 4)):
        head = workflow.add_pull_request(number)
        more: dict[str, object] = {"launch_head": head}
        if life:
            more["first_report_at"] = _NOW - life * _MINUTE
        _keep(notes, number, _worker(_NOW - minutes * _MINUTE, **more))
        pulls[number] = _pull(head=head)
    snapshot = _snapshot(workflow, pulls)

    assert _watch(workflow, snapshot, _NOW, program)[0] == 0
    first = json.loads((notes / "cloud-review-ceiling.json").read_text())
    assert first["ceiling"] == 2
    assert first["queued"] == [f"cloud-7 {_NOW - 25 * _MINUTE}"]
    assert _watch(workflow, snapshot, _NOW + _MINUTE, program)[0] == 0
    later = json.loads((notes / "cloud-review-ceiling.json").read_text())
    assert later["ceiling"] == 2
    assert later["changed_at"] == first["changed_at"]
    assert _review_room(workflow, snapshot)[1] == "0"


def test_review_program_keeps_the_train_order_of_other_worker_programs(
    workflow: Workflow,
) -> None:
    """Only the worker program `auto` puts reviews before builds. Under `cloud`, the older draft
    takes the one cloud place as under `review_program` claude, and the review, with no room
    left, goes to Codex."""
    workflow.add_pull_request(7)
    workflow.add_pull_request(9, draft=False)
    env = {**_automatic_review(workflow, cloud_sessions=1), "WORKFLOW_WORKER_PROGRAM": "cloud"}

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    notes = workflow.repo / ".local/workflow"
    assert json.loads((notes / "cloud-7").read_text())["role"] == "worker", done.stdout
    assert not (notes / "cloud-9").exists()
    assert workflow.is_running("codex-9"), done.stdout + done.stderr


@pytest.mark.parametrize("program", ["claude", "codex", "cloud"])
def test_review_program_review_room_keeps_a_workers_first_life(
    workflow: Workflow, notes: Path, program: str,
) -> None:
    """A cloud worker that pushed 5 minutes after its launch, before any report, showed life
    quickly: the review room keeps that first life over later ticks, as the records keep it
    under `auto`, and rises once the hour since its last change has passed."""
    _automatic_review(workflow, cloud_sessions=1)
    workflow.add_pull_request(7)
    _keep(notes, 7, _worker(_NOW - 30 * _MINUTE, launch_head=_HEAD))
    (notes / "cloud-review-ceiling.json").write_text(json.dumps(
        {"ceiling": 1, "changed_at": _NOW - 50 * _MINUTE, "launches": [], "queued": [], "seen": {}}
    ))
    snapshot = _snapshot(workflow, {7: _pull(head=_PUSHED)})

    assert _watch(workflow, snapshot, _NOW - 25 * _MINUTE, program)[0] == 0
    assert json.loads((notes / "cloud-review-ceiling.json").read_text())["ceiling"] == 1
    assert _watch(workflow, snapshot, _NOW + 15 * _MINUTE, program)[0] == 0

    state = json.loads((notes / "cloud-review-ceiling.json").read_text())
    assert state["seen"] == {f"cloud-7 {_NOW - 30 * _MINUTE}": {
        "launch_head": _HEAD, "life_at": _NOW - 25 * _MINUTE, "started_at": _NOW - 30 * _MINUTE}}
    assert state["ceiling"] == 2


def test_review_program_codex_reviewer_waits_for_the_processors(workflow: Workflow) -> None:
    """A Codex reviewer is a start on the machine like any other: it waits while the processors
    are overloaded."""
    workflow.add_pull_request(7, draft=False)
    _automatic_review(workflow)
    workflow.loadavg_file.write_text("1.00 6.01 1.00 1/100 1234\n")

    done = workflow.run("start", "review", "7", "codex", env={"WORKFLOW_DEFER_START": "1"})

    assert done.returncode == 75, done.stdout + done.stderr
    assert "the processors are overloaded" in done.stderr
    assert not workflow.is_running("codex-7")


def test_a_claude_review_starts_when_its_runs_cannot_be_kept(workflow: Workflow) -> None:
    """An unreadable runs file names no program for the round; the Claude reviewer starts."""
    workflow.add_pull_request(7, draft=False)
    runs = workflow.repo / ".local/workflow/review-runs"
    runs.mkdir(parents=True, exist_ok=True)
    (runs / "7-1.json").write_text("{not json")

    done = workflow.run("start", "review", "7")

    assert done.returncode == 0, done.stdout + done.stderr
    assert workflow.is_running("review-7")
    assert "cannot keep the review start of pull request 7" in done.stderr


def test_review_program_spends_no_routing_reads_on_a_reviewed_stacked_head(
    workflow: Workflow,
) -> None:
    """A stacked pull request whose head was reviewed waits for its base without asking the
    screen check again, while Claude is tight."""
    head = workflow.add_pull_request(7, draft=False)
    (workflow.state / "base-branch-7").write_text("ticket/base")
    env = _automatic_review(workflow)
    workflow.usage(90, datetime.fromtimestamp(_NOW + 7200, UTC).isoformat())
    notes = workflow.repo / ".local/workflow"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "review-7.head").write_text(head)

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stdout + done.stderr
    assert not workflow.is_running("codex-7")
    assert not workflow.calls("gh pr diff 7")


@pytest.mark.parametrize("program", ["auto", "claude"])
def test_review_program_review_room_keeps_one_launch_after_the_clock_is_set_back(
    workflow: Workflow, notes: Path, program: str,
) -> None:
    """A launch kept ahead of the clock is one launch across ticks, in the review room as in
    the ceiling of `auto`."""
    _automatic_review(workflow, cloud_sessions=2)
    head = workflow.add_pull_request(7)
    _keep(notes, 7, _worker(_NOW + 10 * _MINUTE, launch_head=head))
    snapshot = _snapshot(workflow, {7: _pull(head=head)})

    for minute in range(5):
        assert _watch(workflow, snapshot, _NOW + minute * _MINUTE, program)[0] == 0

    name = "cloud-ceiling.json" if program == "auto" else "cloud-review-ceiling.json"
    launches = json.loads((notes / name).read_text())["launches"]
    assert [launch["started_at"] for launch in launches] == [_NOW]


@pytest.mark.parametrize("review_program", ["claude", "auto"])
def test_review_program_fails_the_tick_on_a_review_start_deferred_for_load_as_main_does(
    workflow: Workflow, review_program: str,
) -> None:
    """Only a start held by Codex's count or its start lock is no failure. A local Claude
    reviewer deferred for the load fails the tick, as on `main`, whatever `review_program`."""
    workflow.add_pull_request(7, draft=False)
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()),
                                  "review_program": review_program}))
    workflow.loadavg_file.write_text("1.00 9.00 1.00 1/100 1234\n")

    done = workflow.run_script("tick", env={"WORKFLOW_WORKER_PROGRAM": "claude"})

    assert "load 9.00 over 5 minutes" in done.stdout + done.stderr, done.stdout + done.stderr
    assert not workflow.is_running("review-7")
    assert done.returncode == 1, done.stdout + done.stderr
