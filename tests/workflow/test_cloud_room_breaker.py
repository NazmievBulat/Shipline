"""Breaking tests for the cloud-first routing (pull request 124), written by a session that did
not build it. Each test states the attack in its name; a failing test is a hole the change left.

The attacks: `auto` giving screen work to Codex; the learned ceiling leaving 1 to twice the
setting; a launch judged waiting although it showed life, or live although it never started; a
ticket moved to the machine while its cloud session may still push; a cloud and a local reviewer
for one pull request; a stall replacement looping; another installation's records or sessions
counted; the clock jumping; the state folder missing; the lock of `decide` held too long."""

import importlib
import itertools
import json
import random
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from workflow_harness import Workflow

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "workflow"
sys.path.insert(0, str(SCRIPTS))
cloud = importlib.import_module("cloud_workers")
decisions = importlib.import_module("decisions")

_NOW = 1792432800
_URL = "https://claude.ai/code/session_01Cloud?from=cli&m=0"
_HEAD = "a" * 40
_MINUTE = 60
_HOUR = 3600
_MARKER = "<!-- cloud-worker -->"
_SCREEN_DIFF = (
    "diff --git a/ui/src/screen.tsx b/ui/src/screen.tsx\n"
    "--- a/screen.tsx\n+++ b/screen.tsx\n@@ -1 +1 @@\n"
    "-<button>Old</button>\n+<button>New</button>\n"
)
_GH_PATCH = """#!/bin/bash
if [[ "$1 $2 $3 $5" == "api -X PATCH -F" && $4 == repos/*/pulls/* && $6 == body=@* ]]; then
  echo "gh $*" >> "@STATE@/calls.log"
  number=${4##*/}
  cp "${6#body=@}" "@STATE@/body-$number"
  exit 0
fi
exec bash "@STATE@/gh-usual" "$@"
"""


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


def _pull(
    draft: bool = True, head: str = _HEAD, state: str = "OPEN"
) -> dict[str, object]:
    return {"state": state, "isDraft": draft, "headRefOid": head, "baseRefName": "main"}


def _notes(workflow: Workflow) -> Path:
    folder = workflow.repo / ".local/workflow"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _patching(workflow: Workflow) -> Path:
    """GitHub stand-in that also takes description edits, as the PR's own tests use."""
    usual = workflow.bin / "gh"
    if not (workflow.state / "gh-usual").exists():
        (workflow.state / "gh-usual").write_text(usual.read_text())
        workflow.fake("gh", _GH_PATCH)
    return _notes(workflow)


def _keep(notes: Path, number: int, record: dict[str, object]) -> Path:
    path = notes / f"cloud-{number}"
    path.write_text(json.dumps(record) + "\n")
    return path


def _snapshot(workflow: Workflow, pulls: dict[int, dict[str, object]]) -> Path:
    path = workflow.root / "pulls.json"
    path.write_text(
        json.dumps(
            {str(number): {"number": number, **pull} for number, pull in pulls.items()}
        )
    )
    return path


def _watch(
    workflow: Workflow, snapshot: Path, at: int, program: str = "auto", **env: str
):
    return workflow.run_python(
        "cloud_workers.py",
        "watch",
        str(workflow.repo),
        str(snapshot),
        program,
        env={"WORKFLOW_NOW": str(at), "TZ": "UTC", **env},
    )


def _stuck(notes: Path) -> list[str]:
    folder = notes / "stuck.pending"
    if not folder.exists():
        return []
    return sorted(json.loads(event.read_text())["line"] for event in folder.iterdir())


def _auto(workflow: Workflow, at: int = _NOW, **settings: int) -> dict[str, str]:
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), **settings}))
    workflow.usage(20, datetime.fromtimestamp(at + 7200, UTC).isoformat())
    return {"WORKFLOW_NOW": str(at), "TZ": "UTC", "WORKFLOW_WORKER_PROGRAM": "auto"}


def _comment(number: int, comment_id: int, at: int, body: str) -> dict[str, object]:
    return {
        "id": comment_id,
        "body": body,
        "created_at": datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "html_url": f"https://github.com/example-org/example-app/pull/{number}#issuecomment-{comment_id}",
        "user": {"login": "example-owner"},
    }


def _minute(at: int) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M")


# 1. The worker program `auto` never gives screen work to Codex.


@pytest.mark.parametrize("kind", ["worker", "review"])
def test_auto_never_routes_screen_work_to_codex(kind: str) -> None:
    for codex_running in range(12):
        for limit in range(12):
            for free in range(4):
                for moved in (False, True):
                    where = cloud.route(kind, False, codex_running, limit, free, moved)
                    assert where != "codex", (kind, codex_running, limit, free, moved)
                    # Reviews never go to Codex either, whatever the screen routing says.
                    if kind == "review":
                        assert (
                            cloud.route(kind, True, codex_running, limit, free, moved)
                            != "codex"
                        )


def test_auto_keeps_codex_within_codex_workers_across_ticks(workflow: Workflow) -> None:
    """The PR tests only `codex_workers: 0`; here one Codex worker runs and the limit is 1."""
    workflow.add_pull_request(7)
    first = workflow.run_script("tick", env=_auto(workflow, codex_workers=1, codex_review_reserve=0))
    assert first.returncode == 0, first.stderr
    assert workflow.is_running("codex-7")

    workflow.add_pull_request(9)
    second = workflow.run_script(
        "tick", env=_auto(workflow, _NOW + 600, codex_workers=1, codex_review_reserve=0)
    )

    assert second.returncode == 0, second.stderr
    assert not workflow.is_running("codex-9"), (
        "a second Codex worker beyond codex_workers=1"
    )
    assert (workflow.repo / ".local/workflow/cloud-9").exists()


def test_auto_gives_moved_screen_work_to_local_claude_even_with_codex_free(
    workflow: Workflow,
) -> None:
    head = workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    notes = _patching(workflow)
    _keep(notes, 7, _worker(_NOW - 25 * _MINUTE, launch_head=head))

    done = workflow.run_script("tick", env=_auto(workflow, codex_workers=50))

    assert done.returncode == 0, done.stderr
    assert not workflow.is_running("codex-7")
    assert workflow.is_running("ticket-7")


# 2. The learned ceiling stays from 1 to twice the setting, and rises at most 2 an hour.


def test_the_ceiling_stays_between_one_and_twice_the_setting_under_random_traffic() -> (
    None
):
    chance = random.Random(124)
    for _ in range(40):
        setting = chance.choice([0, 1, 2, 3, 5, 20, 1000])
        bound = 2 * max(1, setting)
        state: object = chance.choice(
            [{}, {"ceiling": chance.randint(-50, 5000)}, "junk", None]
        )
        now = _NOW
        rises: list[tuple[int, int]] = []
        previous = None
        for step in range(150):
            now += chance.choice([0, 30, 180, 600, 3600, -120])
            flights = []
            for index in range(chance.randint(0, 2 * bound + 3)):
                started = now - chance.randint(0, 3 * _HOUR)
                life = chance.choice([None, started + chance.randint(0, 40 * _MINUTE)])
                record = _worker(started)
                if life is not None and life <= now:
                    record["life_at"] = life
                flights.append((f"cloud-{index}", record, chance.random() < 0.8))
            state = cloud.update_ceiling(state, flights, setting, now)
            ceiling = state["ceiling"]
            assert 1 <= ceiling <= bound, (setting, step, ceiling)
            if previous is not None and ceiling > previous:
                assert ceiling - previous <= 2
                rises.append((now, ceiling))
            previous = ceiling
            free = cloud.room(state, chance.randint(0, 3 * bound), setting)
            assert 0 <= free <= bound
        for (earlier, _), (later, _) in itertools.pairwise(rises):
            assert later - earlier >= _HOUR or later < earlier


@pytest.mark.parametrize(
    "stored", [0, -5, 10**12, "40", True, None, 1.5, [3], {"x": 1}], ids=repr
)
def test_a_hostile_ceiling_file_gives_room_within_bounds(stored: object) -> None:
    for setting in (0, 1, 20):
        bound = 2 * max(1, setting)
        for flying in (0, 1, bound, bound + 5):
            free = cloud.room({"ceiling": stored}, flying, setting)
            assert 0 <= free <= bound
        state = cloud.update_ceiling(
            {"ceiling": stored, "changed_at": stored}, [], setting, _NOW
        )
        assert 1 <= state["ceiling"] <= bound


def test_ten_quick_hours_raise_the_ceiling_to_twice_the_setting_and_no_further() -> (
    None
):
    state: object = {}
    for hour in range(10):
        now = _NOW + hour * _HOUR
        ceiling = (
            state["ceiling"] if isinstance(state, dict) and "ceiling" in state else 3
        )
        flights = [
            (f"cloud-{n}", _worker(now - 10 * _MINUTE, life_at=now - 8 * _MINUTE), True)
            for n in range(ceiling)
        ]
        state = cloud.update_ceiling(state, flights, 3, now)
    assert state["ceiling"] == 6


# 3. Life: a launch that showed life is not waiting; one that never started is not live.


def test_a_cloud_worker_that_pushed_before_the_first_look_is_not_taken_as_waiting(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    notes = _patching(workflow)
    done = workflow.run_script("tick", env=_auto(workflow))
    assert done.returncode == 0, done.stderr
    record = json.loads((notes / "cloud-7").read_text())
    launch_head = record.get("launch_head")
    # The session pushes before the tick ever looks at the pull request again.
    pushed = workflow.push_from_elsewhere(7)
    assert pushed != launch_head

    moved = _watch(
        workflow, _snapshot(workflow, {7: _pull(head=pushed)}), _NOW + 25 * _MINUTE
    )

    assert moved.returncode == 0, moved.stderr
    assert (notes / "cloud-7").exists(), "a session that pushed was moved as waiting"
    assert not list(notes.glob("cloud-moved-7-*"))


def test_a_late_report_of_the_reviewer_that_sent_back_is_not_life_of_the_new_cloud_worker(
    workflow: Workflow,
) -> None:
    """The cloud reviewer's prompt has it undo ready first and report `review sent back` after.
    A tick between the two ends the reviewer's record and reserves the fix round's worker; the
    reviewer's report then lands under the worker's record. The worker's launch, still waiting
    in the cloud's queue, must still be moved after 20 minutes."""
    head = workflow.add_pull_request(7)
    notes = _patching(workflow)
    (workflow.state / "body-7").write_text("## Task\n\nWork.")
    # The reviewer's start report, already read.
    (workflow.state / "comments-7.json").write_text(
        json.dumps(
            [[_comment(7, 5, _NOW - 50 * _MINUTE, f"{_MARKER}\nReview started.")]]
        )
    )
    reserved = workflow.run_python(
        "cloud_workers.py",
        "reserve",
        str(workflow.repo),
        "7",
        "--role",
        "worker",
        "--head",
        head,
        env={"WORKFLOW_NOW": str(_NOW)},
    )
    assert reserved.returncode == 0, reserved.stderr
    record = json.loads((notes / "cloud-7").read_text())
    record.update(url=_URL, status="working")
    _keep(notes, 7, record)
    # The reviewer's own report, posted a minute after the fix round's reservation.
    (workflow.state / "comments-7.json").write_text(
        json.dumps(
            [
                [
                    _comment(7, 5, _NOW - 50 * _MINUTE, f"{_MARKER}\nReview started."),
                    _comment(
                        7,
                        6,
                        _NOW + _MINUTE,
                        f"{_MARKER}\nRound 1 sent back.\n\nreview sent back",
                    ),
                ]
            ]
        )
    )
    polled = workflow.run_python(
        "cloud_workers.py",
        "poll",
        str(workflow.repo),
        env={"WORKFLOW_NOW": str(_NOW + 2 * _MINUTE)},
    )
    assert polled.returncode == 0, polled.stderr

    done = _watch(
        workflow, _snapshot(workflow, {7: _pull(head=head)}), _NOW + 25 * _MINUTE
    )

    assert done.returncode == 0, done.stderr
    kept = (
        json.loads((notes / "cloud-7").read_text())
        if (notes / "cloud-7").exists()
        else {}
    )
    assert list(notes.glob("cloud-moved-7-*")), (
        "a worker launch that never started was counted live by another session's report: "
        f"{kept}"
    )


def test_a_cloud_reviewer_without_a_round_is_not_ended_by_another_sessions_finished_report(
    workflow: Workflow,
) -> None:
    """A finished cloud worker keeps checking every three minutes (its prompt says never to end
    its turn) and reports `worker finished` again after a fix. That report lands after the
    reviewer's reservation. The reviewer has published no round, so it has not ended: its
    record must stay, or the next tick starts a second reviewer beside it."""
    head = workflow.add_pull_request(7, draft=False)
    notes = _patching(workflow)
    (workflow.state / "comments-7.json").write_text(
        json.dumps(
            [
                [
                    _comment(
                        7,
                        5,
                        _NOW - 30 * _MINUTE,
                        f"{_MARKER}\nReady.\n\nworker finished",
                    )
                ]
            ]
        )
    )
    reserved = workflow.run_python(
        "cloud_workers.py",
        "reserve",
        str(workflow.repo),
        "7",
        "--role",
        "review",
        "--head",
        head,
        env={"WORKFLOW_NOW": str(_NOW)},
    )
    assert reserved.returncode == 0, reserved.stderr
    record = json.loads((notes / "cloud-7").read_text())
    record.update(url=_URL, status="working")
    _keep(notes, 7, record)
    (workflow.state / "comments-7.json").write_text(
        json.dumps(
            [
                [
                    _comment(
                        7,
                        5,
                        _NOW - 30 * _MINUTE,
                        f"{_MARKER}\nReady.\n\nworker finished",
                    ),
                    _comment(
                        7,
                        6,
                        _NOW + 4 * _MINUTE,
                        f"{_MARKER}\nFixed CI.\n\nworker finished",
                    ),
                ]
            ]
        )
    )
    polled = workflow.run_python(
        "cloud_workers.py",
        "poll",
        str(workflow.repo),
        env={"WORKFLOW_NOW": str(_NOW + 5 * _MINUTE)},
    )
    assert polled.returncode == 0, polled.stderr
    gate = workflow.script.parent / "merge-when-current"
    gate.write_text(
        f'#!/bin/bash\necho "merge-when-current $*" >> "{workflow.state}/calls.log"\n'
        'echo "the latest independent round must have passed on the current head" >&2\nexit 1\n'
    )

    done = _watch(
        workflow,
        _snapshot(workflow, {7: _pull(draft=False, head=head)}),
        _NOW + 6 * _MINUTE,
    )

    assert done.returncode == 0, done.stderr
    assert (notes / "cloud-7").exists(), (
        "the reviewer's record went: the next tick starts a second reviewer beside it; "
        f"handoffs: {workflow.calls('merge-when-current')}; stuck: {_stuck(notes)}"
    )
    assert not workflow.calls("merge-when-current"), (
        "a reviewer with no round was handed off"
    )


# 4. A ticket moved to the machine: the old cloud session must be told to stop.


@pytest.mark.parametrize(
    "jump", [0, -2 * _HOUR, 3 * _HOUR], ids=["steady", "back", "ahead"]
)
def test_every_move_names_a_minute_at_or_after_its_launch_minute(
    workflow: Workflow, jump: int
) -> None:
    """The session stops only when the moved line names its launch minute or later."""
    notes = _patching(workflow)
    pulls = {}
    for number, record in (
        (7, _worker(_NOW + 59)),
        (8, _worker(_NOW + 1, first_report_at=_NOW + 2 * _MINUTE)),
        (
            9,
            _reviewer(
                _NOW + 30, first_report_at=_NOW + _MINUTE, round_at=_NOW + 3 * _MINUTE
            ),
        ),
    ):
        head = workflow.add_pull_request(number, draft=record.get("role") != "review")
        record["launch_head"] = head
        (workflow.state / f"body-{number}").write_text("## Task\n\nWork.")
        _keep(notes, number, record)
        pulls[number] = _pull(draft=record.get("role") != "review", head=head)
    snapshot = _snapshot(workflow, pulls)
    at = _NOW + 2 * _MINUTE
    while at < _NOW + 6 * _HOUR:
        assert _watch(workflow, snapshot, at + jump).returncode == 0
        at += 3 * _MINUTE
    for number, launched in ((7, _NOW + 59), (8, _NOW + 1), (9, _NOW + 30)):
        if not list(notes.glob(f"cloud-moved-{number}-*")):
            continue
        first = (workflow.state / f"body-{number}").read_text().splitlines()[0]
        found = re.match(
            r"Moved to the machine at (\d{4}-\d\d-\d\d \d\d:\d\d) UTC", first
        )
        assert found, first
        assert found[1] >= _minute(launched), (number, found[1], _minute(launched))


def test_the_moved_line_stays_the_first_line_through_decide() -> None:
    body = cloud.with_moved_line(
        "## Task\n\nWork.\n\n## Answers given for the owner\n\n- a", _NOW
    )
    first = body.splitlines()[0]
    for program in ("claude", "codex", "cloud", "auto"):
        changed = decisions.with_program(body, decisions.PROGRAMS[program])
        assert changed.splitlines()[0] == first
    answered = decisions.with_entry(body, '- Q: "x" -> answer')
    assert answered.splitlines()[0] == first


def test_a_moved_ticket_never_returns_to_the_cloud_while_its_draft_stands(
    workflow: Workflow,
) -> None:
    """After a move, ticks for hours, with the old session's late push: never a cloud start."""
    head = workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    notes = _patching(workflow)
    _keep(notes, 7, _worker(_NOW - 25 * _MINUTE, launch_head=head))
    first = workflow.run_script("tick", env=_auto(workflow))
    assert first.returncode == 0, first.stderr
    assert workflow.is_running("ticket-7")
    # The queued cloud session wakes and pushes anyway; the local session ends.
    workflow.push_from_elsewhere(7)
    (workflow.state / "tmux" / "ticket-7").unlink()
    for step in range(1, 4):
        again = workflow.run_script(
            "tick", env=_auto(workflow, _NOW + step * 20 * _MINUTE)
        )
        assert again.returncode == 0, again.stderr
    assert not workflow.calls("tmux cloud-7 new-session")
    assert not (notes / "cloud-7").exists()


# 5. One reviewer per pull request.


def test_the_lock_of_decide_is_not_held_while_a_cloud_reviewers_handoff_runs(
    workflow: Workflow,
) -> None:
    """`decide` waits 300 s for its lock and then fails; a handoff may take 15 minutes, one
    reviewer after another. The tick's other long step, a panel, holds no tick or decide lock."""
    head = workflow.add_pull_request(7, draft=False)
    notes = _patching(workflow)
    (workflow.state / "reviews-7.json").write_text(
        json.dumps(
            [
                {
                    "body": "<!-- workflow-review round=1 result=passed -->\nEvidence.",
                    "commit_id": head,
                }
            ]
        )
    )
    _keep(
        notes,
        7,
        _reviewer(
            _NOW - 40 * _MINUTE,
            launch_head=head,
            first_report_at=_NOW - 39 * _MINUTE,
            status="finished",
        ),
    )
    common = workflow.git("rev-parse", "--path-format=absolute", "--git-common-dir")
    gate = workflow.script.parent / "merge-when-current"
    # The tick also asks the merge line for its state (`--train-status`); only a handoff counts.
    gate.write_text(
        "#!/bin/bash\n"
        '[[ $1 == --handoff ]] || exit 0\n'
        f'if flock --nonblock "{common}/shipline-decide.lock" true; then w=free; else w=held; fi\n'
        f'echo "handoff with decide lock $w" >> "{workflow.state}/calls.log"\n'
    )

    done = workflow.run_script("tick", env=_auto(workflow))

    assert done.returncode == 0, done.stderr
    calls = workflow.calls("handoff with decide lock")
    assert calls, done.stdout + done.stderr
    assert calls == ["handoff with decide lock free"], (
        "decide is locked out for the handoff"
    )


# 6. A stall replacement does not loop.


def test_a_stalled_session_is_moved_once_over_ten_hours_of_ticks(
    workflow: Workflow,
) -> None:
    notes = _patching(workflow)
    pulls = {}
    for number, record, draft in (
        (7, _worker(_NOW, first_report_at=_NOW + _MINUTE), True),
        (
            9,
            _reviewer(
                _NOW, first_report_at=_NOW + _MINUTE, round_at=_NOW + 5 * _MINUTE
            ),
            False,
        ),
    ):
        head = workflow.add_pull_request(number, draft=draft)
        record["launch_head"] = head
        (workflow.state / f"body-{number}").write_text("## Task\n\nWork.")
        _keep(notes, number, record)
        pulls[number] = _pull(draft=draft, head=head)
    snapshot = _snapshot(workflow, pulls)
    for step in range(200):
        assert (
            _watch(
                workflow, snapshot, _NOW + 2 * _MINUTE + step * 3 * _MINUTE
            ).returncode
            == 0
        )
        free = cloud.room(
            cloud._ceiling_state(notes), cloud._flights_now(notes, pulls), 20
        )
        # Once moved, the pull request in the same state is routed to the machine.
        if list(notes.glob("cloud-moved-7-*")):
            assert (
                cloud.route(
                    "worker", False, 0, 8, free, cloud.moved_for(notes, "7", True)
                )
                == "claude"
            )
        if list(notes.glob("cloud-moved-9-*")):
            assert (
                cloud.route(
                    "review", False, 0, 8, free, cloud.moved_for(notes, "9", False)
                )
                == "claude"
            )
    assert len(list(notes.glob("cloud-moved-7-*"))) == 1
    assert len(list(notes.glob("cloud-moved-9-*"))) == 1
    assert len(workflow.calls("gh api -X PATCH")) == 2
    assert len(_stuck(notes)) == 2


# 7. Another installation on the same machine.


def test_another_installations_codex_workers_are_not_counted(
    workflow: Workflow,
) -> None:
    """Its sessions carry its own prefix; this installation has none."""
    for number in (3, 4, 5):
        workflow.running(f"exampleapp-codex-{number}")
        workflow.running(f"exampleapp-ticket-{number}")
    workflow.add_pull_request(7)

    done = workflow.run_script("tick", env=_auto(workflow, codex_workers=1, codex_review_reserve=0))

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("codex-7")


def test_a_prefixed_installation_counts_its_own_codex_workers(
    workflow: Workflow,
) -> None:
    workflow.prefixed("exampleapp")
    workflow.add_pull_request(7)
    first = workflow.run_script("tick", env=_auto(workflow, codex_workers=1, codex_review_reserve=0))
    assert first.returncode == 0, first.stderr
    assert workflow.is_running("exampleapp-codex-7"), workflow.calls("tmux")

    workflow.add_pull_request(9)
    second = workflow.run_script(
        "tick", env=_auto(workflow, _NOW + 600, codex_workers=1, codex_review_reserve=0)
    )

    assert second.returncode == 0, second.stderr
    assert not workflow.is_running("exampleapp-codex-9")
    assert (workflow.repo / ".local/workflow/cloud-9").exists()


def test_leftover_and_foreign_files_in_the_state_folder_are_not_counted(
    workflow: Workflow,
) -> None:
    notes = _notes(workflow)
    head = workflow.add_pull_request(7)
    for name in (
        "cloud-7.new",
        "cloud-07x",
        "cloud-7.bak",
        "cloud-moved-7-1.new",
        "cloud-built-8",
    ):
        (notes / name).write_text(json.dumps(_worker()) + "\n")
    pulls = {"7": _pull(head=head), "8": _pull()}
    assert cloud._flights_now(notes, pulls) == 0
    assert not cloud.moved_for(notes, "7", True)


# 8. The clock jumping and the state folder missing.


def test_a_clock_set_back_two_hours_does_not_hold_a_queued_launch_as_live(
    workflow: Workflow,
) -> None:
    """A launch recorded while the clock ran two hours ahead; the clock is then set right. The
    launch never shows life: it should still be moved within the hour, not after two."""
    head = workflow.add_pull_request(7)
    notes = _patching(workflow)
    (workflow.state / "body-7").write_text("## Task\n\nWork.")
    _keep(notes, 7, _worker(_NOW + 2 * _HOUR, launch_head=head))
    snapshot = _snapshot(workflow, {7: _pull(head=head)})
    at = _NOW
    while at <= _NOW + _HOUR:
        assert _watch(workflow, snapshot, at).returncode == 0
        at += 3 * _MINUTE
    assert list(notes.glob("cloud-moved-7-*")), (
        "a launch never seen alive held its ticket an hour"
    )


def test_a_clock_set_back_does_not_freeze_the_ceiling() -> None:
    ahead = _NOW + 6 * _HOUR
    queued = _worker(ahead - 30 * _MINUTE)
    state = cloud.update_ceiling({}, [("cloud-1", queued, True)], 4, ahead)
    assert state["ceiling"] == 1
    # The clock is set right. Every launch shows life at once for three hours, the cloud full.
    for hour in range(1, 4):
        now = _NOW + hour * _HOUR
        flights = [
            (f"cloud-{n}", _worker(now - 10 * _MINUTE, life_at=now - 9 * _MINUTE), True)
            for n in range(state["ceiling"])
        ]
        state = cloud.update_ceiling(state, flights, 4, now)
    assert state["ceiling"] > 1, (
        "the ceiling stayed at 1 for hours after the clock was set right"
    )


@pytest.mark.parametrize(
    "command",
    [
        # The bare command makes the folder for its ceiling too.
        "watch",
        "room",
        "route",
        "moved",
        "list",
    ],
)
def test_a_missing_state_folder_is_no_crash(workflow: Workflow, command: str) -> None:
    head = workflow.add_pull_request(7)
    snapshot = _snapshot(workflow, {7: _pull(head=head)})
    folder = workflow.repo / ".local/workflow"
    if folder.exists():
        import shutil

        shutil.rmtree(folder)
    words = {
        "watch": [str(snapshot), "auto"],
        "room": [str(snapshot)],
        "route": [str(snapshot), "7", "worker", "1", "0"],
        "moved": ["7", "true"],
        "list": [],
    }[command]

    done = workflow.run_python(
        "cloud_workers.py",
        command,
        str(workflow.repo),
        *words,
        env={"WORKFLOW_NOW": str(_NOW)},
    )

    assert "Traceback" not in done.stderr, done.stderr
    assert done.returncode in ((0, 1) if command == "moved" else (0,)), done.stderr


def test_a_tick_under_auto_with_its_state_folder_removed_starts_cleanly(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    env = _auto(workflow)
    folder = workflow.repo / ".local/workflow"
    if folder.exists():
        import shutil

        shutil.rmtree(folder)

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stderr
    assert "Traceback" not in done.stderr, done.stderr
    assert (folder / "cloud-7").exists() or workflow.is_running("ticket-7")
