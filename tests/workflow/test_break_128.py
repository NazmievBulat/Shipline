"""Breaking tests for pull request 128, the merge fast lane, written by a session that did not
build it. Each test tries one way the fast lane could merge what it must not, or change the
usual path it must leave alone."""

import json
import subprocess
import sys
import textwrap
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from workflow_harness import Workflow

from workflow.merge_gate_fixtures import (
    GitHub,
    _REPO,
    _batch_call,
    _batch_setup,
    _batch_state,
    _finish_prefix,
    _merges,
    _numbers,
    github,
)
from workflow.test_merge_fast_lane import (
    _change,
    _config,
    _hand_off,
    _main_moves,
    _passed,
    _seven_changes,
    _squash_messages,
)

__all__ = ["github"]

_STATE = ".local/workflow"


@pytest.fixture(autouse=True)
def _fast_lane_on(request: pytest.FixtureRequest) -> None:
    """The harness's own `shipline.json` turns the lane off; here it is on, as by default."""
    if "github" in request.fixturenames:
        _config(request.getfixturevalue("github"), merge_fast_lane=True)


def _reload(github: GitHub) -> None:
    """Take back what the stand-in changed on GitHub (merges, main's new runs)."""
    saved = json.loads((github.workflow.state / "github.json").read_text())
    github.api, github.pulls = saved["api"], saved["pulls"]


def _origin(github: GitHub, *words: str) -> str:
    return subprocess.run(
        ["git", "--git-dir", str(github.workflow.root / "origin.git"), *words],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def _main_ci(github: GitHub, sha: str, conclusion: str | None, run_id: int) -> None:
    """Main's CI run on `sha`: completed with `conclusion`, or still running (None)."""
    status = "completed" if conclusion else "in_progress"
    github.api[f"{_REPO}/actions/workflows/ci.yml/runs?head_sha={sha}&per_page=100"] = {
        "workflow_runs": [{
            "id": run_id, "head_sha": sha, "event": "push", "head_branch": "main",
            "status": status, "conclusion": conclusion, "updated_at": "2026-10-16T09:30:00Z",
        }]
    }
    github.api[f"{_REPO}/actions/runs/{run_id}/jobs?per_page=100"] = {"jobs": [
        {"id": run_id + 1, "name": "CI result", "status": status, "conclusion": conclusion},
        {"id": run_id + 2, "name": "CI: web", "status": status, "conclusion": conclusion},
    ]}
    github.api[f"{_REPO}/actions/workflows/images.yml/runs?head_sha={sha}&per_page=100"] = {
        "workflow_runs": []
    }


def _merged(github: GitHub) -> bool:
    return (github.workflow.state / "merged").exists()


def _main_commit(github: GitHub, path: str, text: str, message: str) -> str:
    """Another push to main, not the gate's: it changes `path`."""
    workflow = github.workflow
    workflow.git("checkout", "--quiet", "main")
    sha = _change(workflow, workflow.repo, path, text, message)
    workflow.git("push", "--quiet", "origin", "main")
    workflow.git("checkout", "--quiet", "ticket/seven")
    return sha


def _seven_on_older_main(github: GitHub, old: str) -> None:
    """Pull request 7's CI passed with `old`, a main main has since moved past."""
    github.ci(github.base, github.head, tested_base=old)
    github.save()


# 1. Main changed a file of the pull request, a hot path, or a file only a prefix proves.


def test_main_changing_the_file_and_changing_it_back_still_shares_it(github: GitHub) -> None:
    """Every commit counts, not main's net change: a change made and undone on main since the
    tested main still shares the file."""
    _seven_changes(github, "seven.txt")
    old = github.base
    _main_commit(github, "seven.txt", "main's text\n", "feat: another")
    workflow = github.workflow
    workflow.git("checkout", "--quiet", "main")
    workflow.git("rm", "--quiet", "seven.txt")
    workflow.git("commit", "--quiet", "-m", "revert: another")
    workflow.git("push", "--quiet", "origin", "main")
    github.base = workflow.git("rev-parse", "main")
    workflow.git("checkout", "--quiet", "ticket/seven")
    github.main()
    _seven_on_older_main(github, old)

    done = github.run()

    assert "fast lane" not in done.stdout, done.stdout + done.stderr
    assert not _merged(github)


def test_main_renaming_the_pull_request_s_file_shares_it(github: GitHub) -> None:
    """Main renamed `shared.txt`, which the pull request edits: both names count."""
    workflow = github.workflow
    _seven_changes(github, "shared.txt")
    old = github.base
    workflow.git("checkout", "--quiet", "main")
    workflow.git("mv", "shared.txt", "renamed.txt")
    workflow.git("commit", "--quiet", "-m", "chore: rename")
    workflow.git("push", "--quiet", "origin", "main")
    github.base = workflow.git("rev-parse", "main")
    workflow.git("checkout", "--quiet", "ticket/seven")
    github.main()
    _seven_on_older_main(github, old)

    done = github.run()

    assert "fast lane" not in done.stdout, done.stdout + done.stderr
    assert not _merged(github)


def test_a_true_merge_on_main_whose_side_changed_the_file_shares_it(github: GitHub) -> None:
    """Main took a merge commit (not a squash) whose second parent changed the file."""
    workflow = github.workflow
    _seven_changes(github, "seven.txt")
    old = github.base
    workflow.git("checkout", "--quiet", "-b", "side", old)
    _change(workflow, workflow.repo, "seven.txt", "from the side\n", "feat: side")
    workflow.git("checkout", "--quiet", "main")
    _change(workflow, workflow.repo, "other.txt", "main\n", "feat: main")
    workflow.git("merge", "--quiet", "--no-ff", "--no-edit", "side")
    workflow.git("push", "--quiet", "origin", "main")
    github.base = workflow.git("rev-parse", "main")
    workflow.git("checkout", "--quiet", "ticket/seven")
    github.main()
    _seven_on_older_main(github, old)

    done = github.run()

    assert "fast lane" not in done.stdout, done.stdout + done.stderr
    assert not _merged(github)


def test_a_hot_path_named_by_a_glob_deep_below_takes_the_usual_path(github: GitHub) -> None:
    _config(github, hot_paths=["db/**"])
    _seven_changes(github, "db/migrations/versions/0002_seven.py")
    _main_moves(github, "other.txt")

    done = github.run()

    assert "fast lane" not in done.stdout, done.stdout + done.stderr
    assert not _merged(github)


@pytest.mark.parametrize(
    ("prefix_only", "server"),
    [(["server_whole"], "whole"), ([], "selected: 3 of 40 tests")],
    ids=["prefix-only-server-suite", "selected-server-tests"],
)
def test_a_pull_request_whose_merge_needs_a_whole_server_suite_takes_the_usual_path(
    github: GitHub, prefix_only: list[str], server: str
) -> None:
    """`checks.prefix_only` names a group proven only in a prefix, or its own CI ran only some of
    the server tests: its own CI does not prove its merge."""
    if prefix_only:
        _config(github, checks={"prefix_only": prefix_only})
    _seven_changes(github, "seven.txt")
    old = _main_moves(github, "other.txt")
    github.ci(github.base, github.head, tested_base=old, server=server)
    github.save()

    done = github.run()

    assert "fast lane" not in done.stdout, done.stdout + done.stderr
    assert not _merged(github)


def test_a_pull_request_needing_image_checks_takes_the_usual_path(github: GitHub) -> None:
    _seven_changes(github, "docker/app.txt")
    _main_moves(github, "other.txt")

    done = github.run()

    assert "fast lane" not in done.stdout, done.stdout + done.stderr
    assert not _merged(github)


# 2. Two disjoint pull requests whose combination breaks main, merged in one tick.


def _hand_off_with(github: GitHub, number: str, branch: str, path: str, text: str) -> None:
    """As `_hand_off` of the fast-lane tests, with the text the member writes to `path`."""
    workflow = github.workflow
    worktree = workflow.worktree(int(number))
    if number == "7":
        workflow.git("checkout", "--quiet", "main")
        workflow.git("worktree", "add", "--quiet", str(worktree), branch)
    else:
        workflow.git("worktree", "add", "--quiet", "-b", branch, str(worktree), github.base)
    head = _change(workflow, worktree, path, text, f"feat: {number}")
    workflow.git("push", "--quiet", "origin", f"HEAD:{branch}", cwd=worktree)
    github.pulls[number] = {
        **deepcopy(github.pulls["7"]),
        "headRefOid": head,
        "headRefName": branch,
        "labels": [{"name": "workflow"}],
        "state": "OPEN",
    }
    if number == "7":
        github.head = head
    github.ci(github.base, head, run_id=20 + 10 * int(number))
    _passed(github, number, head)
    workflow.list_pull_request(int(number), draft=False)
    (workflow.state / "pr" / number).write_text(f"OPEN {branch} {head}\n")
    github.save()
    done = workflow.run_script("merge-when-current", "--handoff", number, cwd=worktree)
    assert done.returncode == 0, done.stdout + done.stderr


def _semantic_pair(github: GitHub) -> tuple[dict[str, tuple[str, str]], str]:
    """Main holds `lib.py` with `helper`. Pull request 8 adds a caller of it in `eight.py`;
    pull request 9 removes it from `lib.py`. Each is green alone, on a main that has since
    changed only `other.txt`. Returns the members and the main they were tested on."""
    workflow = github.workflow
    workflow.git("checkout", "--quiet", "main")
    (workflow.repo / "lib.py").write_text("def helper():\n    return 1\n")
    # Staged, it lands on main with the configuration commit.
    workflow.git("add", "lib.py")
    _config(github, merge_fast_lane=True)
    members = {"7": ("ticket/seven", "seven.txt"), "8": ("ticket/eight", "eight.py"),
               "9": ("ticket/nine", "lib.py")}
    texts = {"7": "seven\n", "8": "from lib import helper\n\nVALUE = helper()\n",
             "9": "def other():\n    return 2\n"}
    # The harness numbers sessions by count: the later member's reviewer starts now too.
    for number in ("8", "9", "10"):
        workflow.running(f"review-{number}")
    for number, (branch, path) in members.items():
        _hand_off_with(github, number, branch, path, texts[number])
    for number in members:
        workflow.run("stop", f"review-{number}")
    old = github.base
    github.base = _change(workflow, workflow.repo, "other.txt", "main\n", "feat: another")
    workflow.git("push", "--quiet", "origin", "main")
    github.main()
    for number in members:
        head = github.pulls[number]["headRefOid"]
        github.ci(github.base, head, tested_base=old, run_id=20 + 10 * int(number))
    github.batch_mode = True
    github.driver_mode = True
    github.save()
    return members, old


def _import_on_main(github: GitHub, tmp: Path) -> subprocess.CompletedProcess[str]:
    """Import `eight` from main's tree, as main's CI would."""
    tree = tmp / "main-tree"
    tree.mkdir()
    archive = subprocess.run(
        ["git", "--git-dir", str(github.workflow.root / "origin.git"), "archive", "main"],
        capture_output=True, check=True,
    ).stdout
    subprocess.run(["tar", "-x", "-C", str(tree)], input=archive, check=True)
    return subprocess.run(
        [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, '.'); import eight"],
        cwd=tree, capture_output=True, text=True, check=False,
    )


def _another_member(github: GitHub, number: str, path: str, old: str) -> None:
    """A fresh disjoint member handed off after the merges, its CI on the older main `old`."""
    workflow = github.workflow
    _reload(github)
    tip, github.base = github.base, old
    # It left main at `old`, as every member did.
    _hand_off_with(github, number, f"ticket/m{number}", path, f"changed by {number}\n")
    github.base = tip
    workflow.run("stop", f"review-{number}")
    head = github.pulls[number]["headRefOid"]
    github.ci(github.base, head, tested_base=old, run_id=20 + 10 * int(number))
    github.save()


def test_disjoint_members_that_clash_merge_and_main_turning_red_stops_every_merge(
    github: GitHub, tmp_path: Path
) -> None:
    workflow = github.workflow
    _, old = _semantic_pair(github)

    done = workflow.run_script("tick")

    assert done.returncode == 0, done.stdout + done.stderr
    _reload(github)
    assert {n: github.pulls[n]["state"] for n in ("7", "8", "9")} == {
        "7": "MERGED", "8": "MERGED", "9": "MERGED"
    }, done.stdout + done.stderr
    # The hazard is real: main now holds a caller of what main no longer has, and only main's
    # own CI, run after the merges, can see it.
    broken = _import_on_main(github, tmp_path)
    assert broken.returncode != 0 and "helper" in broken.stderr
    # Main's CI on the latest squash comes back red.
    tip = _origin(github, "rev-parse", "main")
    github.base = tip
    _another_member(github, "10", "ten.txt", old)
    _main_ci(github, tip, "failure", run_id=700)
    github.save()

    after = workflow.run_script("tick")

    _reload(github)
    assert github.pulls["10"]["state"] == "OPEN", after.stdout + after.stderr
    assert _origin(github, "rev-parse", "main") == tip
    # A session's own call merges nothing either.
    worktree = workflow.worktree(10)
    own = workflow.run_script("merge-when-current", "10", cwd=worktree)
    _reload(github)
    assert github.pulls["10"]["state"] == "OPEN", own.stdout + own.stderr
    assert "fast lane" not in own.stdout
    assert _origin(github, "rev-parse", "main") == tip


@pytest.mark.parametrize(
    ("states", "merges"),
    [
        ({-2: "failure"}, False),  # an earlier fast-lane squash is red, the latest still running
        ({-1: "failure"}, False),  # the latest is red
        ({-3: "failure"}, False),  # the first is red, both later ones still running
        ({}, True),  # control: all still running, none red
    ],
    ids=["middle-red", "latest-red", "first-red", "control-all-pending"],
)
def test_a_red_fast_lane_squash_under_pending_ones_stops_the_next_one(
    github: GitHub, states: dict[int, str], merges: bool
) -> None:
    workflow = github.workflow
    _, old = _semantic_pair(github)
    assert workflow.run_script("tick").returncode == 0
    _reload(github)
    squashes = _origin(github, "rev-list", "--first-parent", "-3", "main").split()[::-1]
    record = json.loads((workflow.repo / _STATE / "fast-lane-merges.json").read_text())
    assert [entry["commit"] for entry in record["merges"]] == squashes
    tip = squashes[-1]
    github.base = tip
    _another_member(github, "10", "ten.txt", old)
    for index, conclusion in states.items():
        _main_ci(github, squashes[index], conclusion, run_id=700 + 10 * (3 + index))
    github.save()

    done = workflow.run_script("tick")

    _reload(github)
    assert (github.pulls["10"]["state"] == "MERGED") is merges, done.stdout + done.stderr


# 3. Main red, or pending on a push the fast lane did not make.


def test_main_pending_on_another_push_stops_the_fast_lane(github: GitHub) -> None:
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")
    _main_ci(github, github.base, None, run_id=700)
    github.save()

    done = github.run()

    assert "fast lane" not in done.stdout, done.stdout + done.stderr
    assert not _merged(github)


@pytest.mark.parametrize(
    ("under", "merges"),
    [(None, False), ("failure", False), ("success", True)],
    ids=["outside-push-pending", "outside-push-red", "control-outside-push-green"],
)
def test_a_fast_lane_squash_on_top_of_another_push_counts_only_that_push(
    github: GitHub, under: str | None, merges: bool
) -> None:
    """Main: the tested main, then another push P, then a fast-lane squash S (in the record),
    S still running. S counts as green only through P's own result."""
    workflow = github.workflow
    _seven_changes(github, "seven.txt")
    old = github.base
    outside = _main_commit(github, "other.txt", "outside\n", "feat: outside")
    squash = _main_commit(github, "eight.txt", "eight\n", "feat: eight (#8)")
    (workflow.repo / _STATE).mkdir(parents=True, exist_ok=True)
    (workflow.repo / _STATE / "fast-lane-merges.json").write_text(
        json.dumps({"merges": [{"number": "8", "commit": squash, "base": outside}]})
    )
    github.base = squash
    _main_ci(github, outside, under, run_id=700)
    _main_ci(github, squash, None, run_id=710)
    github.batch_mode = True
    _seven_on_older_main(github, old)

    done = github.run()

    assert _merged(github) is merges, done.stdout + done.stderr


@pytest.mark.parametrize("record", ["{not json", '{"merges": "all"}', '{"merges": [1, 2]}'])
def test_an_unreadable_fast_lane_record_counts_no_squash_as_green(
    github: GitHub, record: str
) -> None:
    workflow = github.workflow
    _seven_changes(github, "seven.txt")
    old = github.base
    squash = _main_commit(github, "eight.txt", "eight\n", "feat: eight (#8)")
    (workflow.repo / _STATE).mkdir(parents=True, exist_ok=True)
    (workflow.repo / _STATE / "fast-lane-merges.json").write_text(record)
    github.base = squash
    github.main()
    _main_ci(github, squash, None, run_id=710)
    _seven_on_older_main(github, old)

    done = github.run()

    assert "fast lane" not in done.stdout, done.stdout + done.stderr
    assert not _merged(github)


def test_a_push_landing_on_the_fast_lane_squash_is_not_recorded_as_the_gate_s(
    github: GitHub,
) -> None:
    """Another push lands right on top of the squash before the gate notes it: main's tip is
    not the gate's squash, so main pending on it must wait for main's CI."""
    workflow = github.workflow
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")
    github.batch_mode = True
    github.after_main = {"7": "pushed-over"}

    done = github.run()

    assert done.returncode == 0, done.stdout + done.stderr
    assert "fast lane" in done.stdout
    tip = _origin(github, "rev-parse", "main")
    path = workflow.repo / _STATE / "fast-lane-merges.json"
    recorded = json.loads(path.read_text())["merges"] if path.exists() else []
    assert tip not in [entry["commit"] for entry in recorded]


def test_an_unknown_main_stops_the_fast_lane(github: GitHub) -> None:
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")
    github.api[f"{_REPO}/actions/workflows/ci.yml/runs?head_sha={github.base}&per_page=100"] = None
    github.save()

    done = github.run()

    assert "fast lane" not in done.stdout, done.stdout + done.stderr
    assert not _merged(github)


# 4. `merge_fast_lane: false` keeps today's path.


def test_the_lane_off_reads_no_review_and_writes_no_record(github: GitHub) -> None:
    workflow = github.workflow
    _config(github, merge_fast_lane=False)
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")
    github.batch_mode = True

    done = github.run()

    assert done.returncode == 2, done.stdout + done.stderr
    assert "fast lane" not in done.stdout + done.stderr
    assert not any("/reviews" in call for call in workflow.calls("gh api"))
    assert not (workflow.repo / _STATE / "fast-lane-merges.json").exists()
    assert not (workflow.repo / _STATE / "fast-lane.pending").exists()
    assert workflow.git("rev-parse", "HEAD^2") == github.base


def test_the_lane_off_drives_only_the_first_member_in_a_tick(github: GitHub) -> None:
    workflow = github.workflow
    _config(github, merge_fast_lane=False)
    members = {"7": ("ticket/seven", "seven.txt"), "8": ("ticket/eight", "eight.txt"),
               "9": ("ticket/nine", "nine.txt")}
    for number in ("8", "9"):
        workflow.running(f"review-{number}")
    for number, (branch, path) in members.items():
        _hand_off(github, number, branch, path)
    for number in members:
        workflow.run("stop", f"review-{number}")
    old = github.base
    github.base = _change(workflow, workflow.repo, "other.txt", "main\n", "feat: another")
    workflow.git("push", "--quiet", "origin", "main")
    github.main()
    for number in members:
        head = github.pulls[number]["headRefOid"]
        github.ci(github.base, head, tested_base=old, run_id=20 + 10 * int(number))
    github.batch_mode = True
    github.driver_mode = True
    github.save()

    done = workflow.run_script("tick")

    _reload(github)
    assert "fast lane" not in done.stdout + done.stderr
    assert {n: github.pulls[n]["state"] for n in members} == {
        "7": "OPEN", "8": "OPEN", "9": "OPEN"
    }, done.stdout + done.stderr
    # No member merged out of turn; the train tests them in prefixes, as today.
    for number, (branch, _) in members.items():
        listed = workflow.git("ls-remote", "origin", f"refs/heads/{branch}").split()[0]
        assert listed == github.pulls[number]["headRefOid"], number
    assert not (workflow.repo / _STATE / "fast-lane-merges.json").exists()


# 5. `merge_window`.


@pytest.mark.parametrize("value", [0, -1, 33, True, 2.0, "4", None])
def test_a_merge_window_out_of_range_is_refused(workflow: Workflow, value: Any) -> None:
    path = workflow.repo / "shipline.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "merge_window": value}))

    done = workflow.run_script("merge-when-current", "--train-status")

    assert done.returncode != 0
    assert "merge_window" in done.stdout + done.stderr


@pytest.mark.parametrize(("window", "tested"), [(1, 1), (2, 2), (10, 3), (32, 3)])
def test_the_merge_window_bounds_the_prefixes_tested_at_once(
    github: GitHub, window: int, tested: int
) -> None:
    _config(github, merge_fast_lane=False, merge_window=window)
    _batch_setup(github, count=3)

    done = _batch_call(github)

    assert done.returncode == 3, done.stdout + done.stderr
    assert len(_numbers(github)) == tested
    assert 1 <= _batch_state(github)["window"] <= window


def test_a_saved_window_above_a_lowered_merge_window_is_cut_to_it(github: GitHub) -> None:
    _config(github, merge_fast_lane=False, merge_window=8)
    _batch_setup(github, count=3)
    assert _batch_call(github).returncode == 3
    state = _batch_state(github)
    state["window"] = 8
    (github.workflow.repo / _STATE / "merge-train.json").write_text(json.dumps(state))
    # The owner lowers the window; the train's saved state still says 8.
    path = github.workflow.repo / "shipline.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "merge_window": 1}))

    status = github.workflow.run_script("merge-when-current", "--train-status")

    assert status.returncode == 0, status.stderr
    assert json.loads(status.stdout)["window"] == 1


# 6. A review that is not on the head that merges.


def test_a_passed_review_on_an_older_head_does_not_open_the_lane(github: GitHub) -> None:
    workflow = github.workflow
    _seven_changes(github, "seven.txt")
    reviewed = github.head
    old = _main_moves(github, "other.txt")
    # The builder pushes again after the pass; CI on the new head is green on the older main.
    github.head = _change(workflow, workflow.repo, "seven.txt", "pushed after\n", "fix: more")
    workflow.git("push", "--quiet", "origin", "HEAD:ticket/seven")
    github.pulls["7"]["headRefOid"] = github.head
    github.ci(github.base, github.head, tested_base=old)
    _passed(github, "7", reviewed)
    github.batch_mode = True
    github.save()

    done = github.run()

    assert "fast lane" not in done.stdout, done.stdout + done.stderr
    assert not _merged(github)


@pytest.mark.parametrize(
    "reviews",
    [
        # A later round sent it back, on the same head.
        [("round=1 result=passed", "head"), ("round=2 result=sent-back", "head")],
        # A later round started and has no result yet.
        [("round=1 result=passed", "head"), ("round=2", "head")],
        # A passed round of a lower number posted after a higher sent-back one.
        [("round=3 result=sent-back", "head"), ("round=2 result=passed", "head")],
        # Not a round marker at its start.
        [("x <!-- workflow-review round=1 result=passed -->", "head")],
    ],
    ids=["sent-back-later", "round-without-result", "lower-round-after", "marker-not-first"],
)
def test_only_the_latest_round_passed_on_the_head_opens_the_lane(
    github: GitHub, reviews: list[tuple[str, str]]
) -> None:
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")
    github.api[f"{_REPO}/pulls/7/reviews"] = [
        {
            "body": body if body.startswith("x ") else f"<!-- workflow-review {body} -->\nText.",
            "commit_id": github.head,
        }
        for body, _ in reviews
    ]
    github.batch_mode = True
    github.save()

    done = github.run()

    assert "fast lane" not in done.stdout, done.stdout + done.stderr
    assert not _merged(github)


def test_a_head_that_moves_after_the_gate_read_it_is_not_merged(github: GitHub) -> None:
    """The builder pushes right after the gate read the pull request: GitHub's head is no longer
    the reviewed one, and the squash names the reviewed head, so GitHub refuses it."""
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")
    github.batch_mode = True
    github.after_view = {"7": {"headRefOid": "f" * 40}}
    base = github.base

    done = github.run()

    _reload(github)
    assert github.pulls["7"]["state"] == "OPEN", done.stdout + done.stderr
    assert _origin(github, "rev-parse", "main") == base


def test_a_tick_does_not_fast_lane_a_member_whose_head_moved_after_its_handoff(
    github: GitHub,
) -> None:
    """Member 8 was handed off on one head; its builder pushed another, which a review passed
    and whose CI is green on an older main. The handoff no longer covers it."""
    workflow = github.workflow
    members = {"7": ("ticket/seven", "shared.txt"), "8": ("ticket/eight", "eight.txt")}
    workflow.running("review-8")
    for number, (branch, path) in members.items():
        _hand_off(github, number, branch, path)
    for number in members:
        workflow.run("stop", f"review-{number}")
    worktree = workflow.worktree(8)
    head = _change(workflow, worktree, "eight.txt", "pushed after handoff\n", "fix: eight")
    workflow.git("push", "--quiet", "origin", "HEAD:ticket/eight", cwd=worktree)
    github.pulls["8"]["headRefOid"] = head
    _passed(github, "8", head)
    (workflow.state / "pr" / "8").write_text(f"OPEN ticket/eight {head}\n")
    old = github.base
    github.base = _change(workflow, workflow.repo, "other.txt", "main\n", "feat: another")
    workflow.git("push", "--quiet", "origin", "main")
    github.main()
    github.ci(github.base, github.pulls["7"]["headRefOid"], tested_base=old, run_id=90)
    github.ci(github.base, head, tested_base=old, run_id=100)
    github.batch_mode = True
    github.driver_mode = True
    github.save()

    done = workflow.run_script("tick")

    _reload(github)
    assert github.pulls["8"]["state"] == "OPEN", done.stdout + done.stderr


# 7. The Workflow-Proof line: nothing the fast lane did not prove.


def _inherited(github: GitHub, squash: str, api: dict[str, Any]) -> dict[str, int]:
    """What main's CI on `squash` inherits from its proof line, read as ci_proof reads it."""
    workflow = github.workflow
    done = subprocess.run(
        [
            sys.executable, "-B", "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import ci_proof as p\n"
            + textwrap.dedent(
                """
                import json
                github = json.loads(sys.argv[2])
                def read(path, key=None):
                    reply = github[path]
                    if reply is None:
                        raise p.Unreadable(path)
                    return reply[key] if key else reply
                print(json.dumps(p.inherited(sys.argv[3], "ci", read)))
                """
            ),
            str(workflow.script.parent), json.dumps(api), squash,
        ],
        cwd=workflow.repo, env=workflow.env, capture_output=True, text=True, timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _proof_api(github: GitHub, squash: str) -> dict[str, Any]:
    """GitHub's answers for main's commit `squash` and the pull request's own CI run 20."""
    message = _origin(github, "show", "-s", "--format=%B", squash)
    api = {
        f"{_REPO}/git/commits/{squash}": {
            "message": message,
            "tree": {"sha": _origin(github, "rev-parse", f"{squash}^{{tree}}")},
            "parents": [{"sha": p} for p in _origin(github, "show", "-s", "--format=%P", squash).split()],
        },
        f"{_REPO}/actions/runs/20": {
            "id": 20, "path": ".github/workflows/ci.yml", "status": "completed",
            "conclusion": "success", "head_sha": github.head,
            "head_repository": {"full_name": "example-org/example-app"},
        },
    }
    for key, value in github.api.items():
        if "/actions/runs/20/" in key or "/check-runs/21/" in key or "/git/commits/" in key:
            api.setdefault(key, value)
    return api


def test_a_proof_line_riding_in_from_a_branch_commit_proves_nothing(github: GitHub) -> None:
    """A branch commit carries a `Workflow-Proof` line naming the pull request's own CI run, the
    main the squash lands on and the squash's very tree. The fast-lane squash takes the line
    from the commit list; main must still inherit nothing, since that run tested another tree."""
    workflow = github.workflow
    old = github.base
    # Main moves first, so the squash's parent and tree are known in advance.
    _main_commit(github, "other.txt", "changed on main\n", "feat: another")
    base = workflow.git("rev-parse", "main")
    (workflow.repo / "seven.txt").write_text("changed by seven\n")
    workflow.git("add", "seven.txt")
    workflow.git("commit", "--quiet", "-m", "feat: seven")
    head = workflow.git("rev-parse", "HEAD")
    tree = workflow.git("merge-tree", "--write-tree", base, head).splitlines()[0]
    forged = "Workflow-Proof: " + json.dumps(
        {"base": base, "tree": tree,
         "sources": [{"workflow": "ci", "run": 20, "jobs": ["CI result", "CI: what to run"]}]},
        separators=(",", ":"),
    )
    workflow.git("commit", "--quiet", "--amend", "-m", f"feat: seven\n\n{forged}")
    github.head = workflow.git("rev-parse", "HEAD")
    assert workflow.git("rev-parse", "HEAD^{tree}") == workflow.git("rev-parse", f"{head}^{{tree}}")
    workflow.git("push", "--quiet", "origin", "HEAD:ticket/seven")
    github.pulls["7"]["headRefOid"] = github.head
    # GitHub's commit list, from which the squash body is made.
    github.pulls["7"]["commits"] = [{"messageHeadline": "feat: seven", "messageBody": forged}]
    github.base = base
    github.main()
    github.ci(github.base, github.head, tested_base=old)
    _passed(github, "7", github.head)
    github.batch_mode = True
    github.save()

    done = github.run()

    assert done.returncode == 0 and "fast lane" in done.stdout, done.stdout + done.stderr
    squash = _origin(github, "rev-parse", "main")
    assert _origin(github, "rev-parse", f"{squash}^{{tree}}") == tree
    [message] = _squash_messages(workflow, base)
    # The gate wrote no proof of its own; the branch's line is the only one.
    assert message.count("Workflow-Proof: ") == 1
    _reload(github)
    api = _proof_api(github, squash)
    assert _inherited(github, squash, api) == {}
    # Control: had that run tested this very tree, the same line would be inherited, so the
    # empty answer above is the tree check holding, not an unread proof.
    merge = next(
        note["message"] for note in api[f"{_REPO}/check-runs/21/annotations?per_page=100"]
        if note["title"] == "Merge tested"
    )
    api[f"{_REPO}/git/commits/{merge}"] = {**api[f"{_REPO}/git/commits/{merge}"],
                                           "tree": {"sha": tree}}
    assert _inherited(github, squash, api) != {}


def test_a_fast_lane_squash_leaves_main_pending_not_inherited_green(github: GitHub) -> None:
    """No receipt of a green tree is written for the squash: main is pending until its own CI
    ends, and the usual path's next merge waits for it."""
    workflow = github.workflow
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")
    github.batch_mode = True
    receipt = workflow.repo / _STATE / "main-tree-green.json"
    before = receipt.read_text() if receipt.exists() else None

    done = github.run()

    assert done.returncode == 0 and "fast lane" in done.stdout, done.stdout + done.stderr
    assert (receipt.read_text() if receipt.exists() else None) == before
    status = workflow.run_script("merge-when-current", "--main-status")
    assert status.stdout.startswith("main: pending"), status.stdout + status.stderr


def test_a_member_whose_ci_tested_the_current_main_keeps_its_proof_path(github: GitHub) -> None:
    """A pull request whose CI tested the current main merges with its proof, never through the
    fast lane, so main can inherit its green."""
    _seven_changes(github, "seven.txt")
    github.batch_mode = True
    base = github.base

    done = github.run()

    assert done.returncode == 0, done.stdout + done.stderr
    assert "fast lane" not in done.stdout
    [message] = _squash_messages(github.workflow, base)
    assert "Workflow-Proof: " in message


# 8. The usual path behind the fast lane: a first member whose prefix already passed.


def _gate_call(github: GitHub, number: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """A session's own gate call from its worktree, with GitHub's state read back after it."""
    github.save()
    done = github.workflow.run_script("merge-when-current", number, cwd=cwd)
    saved = json.loads((github.workflow.state / "github.json").read_text())
    github.api, github.pulls = saved["api"], saved["pulls"]
    return done


@pytest.mark.parametrize("lane", [False, True], ids=["control-lane-off", "lane-on"])
def test_a_first_member_whose_prefix_passed_is_not_overtaken_and_sent_back_to_retest(
    github: GitHub, lane: bool
) -> None:
    """7 and 8 wait in the line, tested in prefixes on main; 7's prefix has passed and it merges
    at its next call. Meanwhile 10, disjoint and reviewed, arrives and its session calls the
    gate. Today 10 waits behind 7. With the fast lane, 10 may merge first, but 7's passed
    prefix must not be thrown away for it: else every new disjoint arrival sends the first
    member back to retest, and a member that needs the usual path never merges."""
    workflow = github.workflow
    if not lane:
        _config(github, merge_fast_lane=False)
    for number in ("7", "8"):
        # The train's members here carry no review of the fast lane's kind: they take the line.
        github.api[f"{_REPO}/pulls/{number}/reviews"] = []
    _batch_setup(github, count=2)
    assert _batch_call(github).returncode == 3
    _finish_prefix(github, "7")
    original = workflow.git("rev-parse", f"{github.base}^")
    tenth = workflow.root / "tenth"
    workflow.git("worktree", "add", "--quiet", "-b", "ticket/ten", str(tenth), original)
    head = _change(workflow, tenth, "ten.txt", "ten\n", "feat: ten")
    workflow.git("push", "--quiet", "origin", "HEAD:ticket/ten", cwd=tenth)
    github.pulls["10"] = {**deepcopy(github.pulls["8"]), "headRefOid": head,
                          "headRefName": "ticket/ten"}
    github.ci(github.base, head, tested_base=original, run_id=10_000)
    _passed(github, "10", head)
    workflow.running("review-10")

    tenth_call = _gate_call(github, "10", tenth)
    workflow.git("checkout", "--quiet", "ticket/seven")
    first = _batch_call(github)

    told = tenth_call.stdout + tenth_call.stderr + first.stdout + first.stderr
    assert ("fast lane" in tenth_call.stdout) is lane, told
    assert github.pulls["7"]["state"] == "MERGED", told


# 9. A lost check, and a member behind the first whose worktree is gone.


def test_a_check_still_running_on_the_head_keeps_the_usual_path(github: GitHub) -> None:
    """A check GitHub still lists as running (perhaps lost) is no green check."""
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")
    github.pulls["7"]["statusCheckRollup"].append(
        {"name": "CI: web", "status": "IN_PROGRESS", "conclusion": None}
    )
    github.batch_mode = True
    github.save()

    done = github.run()

    assert "fast lane" not in done.stdout, done.stdout + done.stderr
    assert not _merged(github)


@pytest.mark.parametrize("lane", [False, True], ids=["control-lane-off", "lane-on"])
def test_a_member_behind_the_first_whose_worktree_is_gone_keeps_its_place(
    github: GitHub, lane: bool
) -> None:
    """The fast-lane pass leaves members it cannot merge untouched, as the line does today."""
    workflow = github.workflow
    if not lane:
        _config(github, merge_fast_lane=False)
    members = {"7": ("ticket/seven", "shared.txt"), "8": ("ticket/eight", "eight.txt")}
    workflow.running("review-8")
    for number, (branch, path) in members.items():
        _hand_off(github, number, branch, path)
    for number in members:
        workflow.run("stop", f"review-{number}")
    workflow.git("worktree", "remove", "--force", str(workflow.worktree(8)))
    old = github.base
    github.base = _change(workflow, workflow.repo, "other.txt", "main\n", "feat: another")
    workflow.git("push", "--quiet", "origin", "main")
    github.main()
    for number in members:
        head = github.pulls[number]["headRefOid"]
        github.ci(github.base, head, tested_base=old, run_id=20 + 10 * int(number))
    github.batch_mode = True
    github.driver_mode = True
    github.save()

    done = workflow.run_script("tick")

    assert (workflow.repo / _STATE / "merge-wanted-8").exists(), done.stdout + done.stderr
