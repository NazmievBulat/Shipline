"""The merge fast lane: a pull request whose CI passed with a main that has since changed none
of its files merges as it is, and main's own CI checks the result right after."""

import json
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest
from workflow_harness import Workflow

from workflow.merge_gate_fixtures import (
    GitHub,
    _REPO,
    _batch_call,
    _batch_setup,
    _finish_prefix,
    _numbers,
    github,
)

__all__ = ["github"]

_PASSED = "<!-- workflow-review round=1 result=passed -->\nReviewed."


def _passed(github: GitHub, number: str, head: str) -> None:
    github.api[f"{_REPO}/pulls/{number}/reviews"] = [{"body": _PASSED, "commit_id": head}]


def _change(workflow: Workflow, checkout: Path, path: str, text: str, message: str) -> str:
    (checkout / path).parent.mkdir(parents=True, exist_ok=True)
    (checkout / path).write_text(text)
    workflow.git("add", path, cwd=checkout)
    workflow.git("commit", "--quiet", "-m", message, cwd=checkout)
    return workflow.git("rev-parse", "HEAD", cwd=checkout)


@pytest.fixture(autouse=True)
def _fast_lane_on(request: pytest.FixtureRequest) -> None:
    """The harness's `shipline.json` turns the fast lane off for the tests of the usual path:
    here it is on, as it is by default."""
    if "github" in request.fixturenames:
        _config(request.getfixturevalue("github"), merge_fast_lane=True)


def _seven_changes(github: GitHub, path: str) -> None:
    """Pull request 7 changes `path`, and a reviewer passed it on its head."""
    workflow = github.workflow
    github.head = _change(workflow, workflow.repo, path, "changed by seven\n", "feat: seven")
    workflow.git("push", "--quiet", "origin", "HEAD:ticket/seven")
    github.pulls["7"]["headRefOid"] = github.head
    github.ci(github.base, github.head)
    _passed(github, "7", github.head)
    github.save()


def _main_moves(github: GitHub, path: str, text: str = "changed on main\n") -> str:
    """Another pull request's squash lands on main and changes `path`; the pull request's CI
    tested the main before it. Returns that older main."""
    workflow = github.workflow
    old = github.base
    workflow.git("checkout", "--quiet", "main")
    github.base = _change(workflow, workflow.repo, path, text, "feat: another")
    workflow.git("push", "--quiet", "origin", "main")
    workflow.git("checkout", "--quiet", "ticket/seven")
    github.main()
    github.ci(github.base, github.head, tested_base=old)
    github.save()
    return old


def _config(github: GitHub, **values: object) -> None:
    """Main's `shipline.json` holds `values`, and the pull request has merged that main."""
    workflow = github.workflow
    workflow.git("checkout", "--quiet", "main")
    path = workflow.repo / "shipline.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **values}))
    workflow.git("add", "shipline.json")
    workflow.git("commit", "--quiet", "-m", "chore: configure")
    workflow.git("push", "--quiet", "origin", "main")
    github.base = workflow.git("rev-parse", "main")
    workflow.git("checkout", "--quiet", "ticket/seven")
    workflow.git("merge", "--quiet", "--no-edit", "main")
    github.head = workflow.git("rev-parse", "HEAD")
    workflow.git("push", "--quiet", "origin", "HEAD:ticket/seven")
    github.pulls["7"]["headRefOid"] = github.head
    github.main()
    github.ci(github.base, github.head)
    github.save()


def _squash_messages(workflow: Workflow, since: str) -> list[str]:
    origin = workflow.root / "origin.git"
    listed = subprocess.run(
        ["git", "--git-dir", str(origin), "log", "--format=%B%x00", f"{since}..main"],
        capture_output=True, text=True, check=True,
    ).stdout
    return [message.strip() for message in listed.split("\0") if message.strip()]


def test_a_disjoint_pull_request_on_a_moved_main_merges_without_a_refresh(github: GitHub) -> None:
    workflow = github.workflow
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")
    github.batch_mode = True
    base = github.base

    done = github.run()

    assert done.returncode == 0, done.stdout + done.stderr
    assert "fast lane" in done.stdout
    assert any(
        f"--squash --match-head-commit {github.head}" in call
        for call in workflow.calls("gh pr merge")
    )
    # No refresh: the branch is as it was reviewed, and nothing was pushed to it.
    assert workflow.git("ls-remote", "origin", "refs/heads/ticket/seven").split()[0] == github.head
    [squash] = _squash_messages(workflow, base)
    # The gate proved nothing of the merged tree: main's CI runs whole.
    assert "Workflow-Proof" not in squash
    record = json.loads((workflow.repo / ".local/workflow/fast-lane-merges.json").read_text())
    assert [entry["number"] for entry in record["merges"]] == ["7"]


def test_a_pull_request_sharing_a_file_with_main_is_refreshed(github: GitHub) -> None:
    workflow = github.workflow
    _seven_changes(github, "shared.txt")
    # Main changed the same file, to the same text: the merge is clean, the file still shared.
    _main_moves(github, "shared.txt", "changed by seven\n")

    done = github.run()

    assert done.returncode == 2, done.stdout + done.stderr
    assert "fast lane" not in done.stdout
    assert not (workflow.state / "merged").exists()
    assert workflow.git("rev-parse", "HEAD^2") == github.base


def test_a_pull_request_touching_a_hot_path_is_refreshed(github: GitHub) -> None:
    workflow = github.workflow
    _config(github, hot_paths=["web/src/pages/**"])
    _seven_changes(github, "web/src/pages/seven.tsx")
    _main_moves(github, "other.txt")

    done = github.run()

    assert done.returncode == 2, done.stdout + done.stderr
    assert not (workflow.state / "merged").exists()
    assert workflow.git("rev-parse", "HEAD^2") == github.base


def test_a_main_whose_newer_commit_touched_a_hot_path_refreshes_the_pull_request(
    github: GitHub,
) -> None:
    workflow = github.workflow
    _config(github, hot_paths=["web/src/pages/**"])
    _seven_changes(github, "seven.txt")
    _main_moves(github, "web/src/pages/other.tsx")

    done = github.run()

    assert done.returncode == 2, done.stdout + done.stderr
    assert not (workflow.state / "merged").exists()


def test_a_red_main_stops_the_fast_lane(github: GitHub) -> None:
    workflow = github.workflow
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")
    github.main("failure")
    github.save()

    done = github.run()

    assert not (workflow.state / "merged").exists(), done.stdout + done.stderr
    assert "fast lane" not in done.stdout


def test_a_pull_request_without_a_passed_review_on_its_head_takes_the_usual_path(
    github: GitHub,
) -> None:
    workflow = github.workflow
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")
    _passed(github, "7", github.base)
    github.save()

    done = github.run()

    assert done.returncode == 2, done.stdout + done.stderr
    assert not (workflow.state / "merged").exists()


def test_a_pull_request_github_says_is_behind_takes_the_usual_path(github: GitHub) -> None:
    """A repository whose branch protection wants branches up to date refuses the squash of a
    pull request behind main: it is refreshed, not handed back."""
    workflow = github.workflow
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")
    github.pulls["7"]["mergeStateStatus"] = "BEHIND"
    github.save()

    done = github.run()

    assert done.returncode == 2, done.stdout + done.stderr
    assert not (workflow.state / "merged").exists()


def test_the_fast_lane_turned_off_refreshes_the_pull_request(github: GitHub) -> None:
    workflow = github.workflow
    _config(github, merge_fast_lane=False)
    _seven_changes(github, "seven.txt")
    _main_moves(github, "other.txt")

    done = github.run()

    assert done.returncode == 2, done.stdout + done.stderr
    assert not (workflow.state / "merged").exists()
    assert workflow.git("rev-parse", "HEAD^2") == github.base


# The tick: three handed-off members, each changing its own file, all tested on an older main.


def _hand_off(github: GitHub, number: str, branch: str, path: str) -> None:
    workflow = github.workflow
    worktree = workflow.worktree(int(number))
    if number == "7":
        workflow.git("checkout", "--quiet", "main")
        workflow.git("worktree", "add", "--quiet", str(worktree), branch)
    else:
        workflow.git("worktree", "add", "--quiet", "-b", branch, str(worktree), github.base)
    head = _change(workflow, worktree, path, f"changed by {number}\n", f"feat: {number}")
    workflow.git("push", "--quiet", "origin", f"HEAD:{branch}", cwd=worktree)
    github.pulls[number] = {
        **deepcopy(github.pulls["7"]),
        "headRefOid": head,
        "headRefName": branch,
        "labels": [{"name": "workflow"}],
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


def test_three_disjoint_members_merge_in_one_tick(github: GitHub) -> None:
    workflow = github.workflow
    members = {"7": ("ticket/seven", "seven.txt"), "8": ("ticket/eight", "eight.txt"),
               "9": ("ticket/nine", "nine.txt"), "10": ("ticket/ten", "other.txt")}
    for number in ("8", "9", "10"):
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
    base = github.base

    done = workflow.run_script("tick")

    assert done.returncode == 0, done.stdout + done.stderr
    data = json.loads((workflow.state / "github.json").read_text())
    # Ten shares other.txt with main's newer commit: it keeps its place, handed off, untouched.
    assert {number: data["pulls"][number]["state"] for number in members} == {
        "7": "MERGED", "8": "MERGED", "9": "MERGED", "10": "OPEN",
    }, done.stdout + done.stderr
    folder = workflow.repo / ".local/workflow"
    assert (folder / "merge-wanted-10").exists()
    assert not (folder / "merge-review-10").exists()
    assert "10" in json.loads((folder / "merge-train.json").read_text())["waiting"]
    squashes = _squash_messages(workflow, base)
    assert len(squashes) == 3
    assert not any("Workflow-Proof" in squash for squash in squashes)
    # No member's branch was refreshed by the fast lane.
    for number, (branch, _) in members.items():
        listed = workflow.git("ls-remote", "origin", f"refs/heads/{branch}").split()[0]
        assert listed == data["pulls"][number]["headRefOid"]
    # The wake's check-in counts them.
    pending = workflow.repo / ".local/workflow/fast-lane.pending"
    assert sorted(json.loads(path.read_text())["number"] for path in pending.iterdir()) == [
        "7", "8", "9",
    ]


@pytest.mark.parametrize("refusals", [1, 3])
def test_a_squash_github_refuses_right_after_another_is_retried(
    github: GitHub, refusals: int
) -> None:
    """GitHub refuses a merge for a short while after its base moved: the second fast-lane squash
    of a tick is tried again, as a batch member's is; after the last it keeps its place."""
    workflow = github.workflow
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
    github.refuse_merge = {"9": refusals}
    github.save()

    done = workflow.run_script("tick")

    assert done.returncode == 0, done.stdout + done.stderr
    data = json.loads((workflow.state / "github.json").read_text())
    states = {number: data["pulls"][number]["state"] for number in members}
    if refusals == 1:
        assert states == {"7": "MERGED", "8": "MERGED", "9": "MERGED"}, done.stdout + done.stderr
        assert len(workflow.calls("sleep 10")) == 1
    else:
        assert states == {"7": "MERGED", "8": "MERGED", "9": "OPEN"}, done.stdout + done.stderr
        assert len(workflow.calls("sleep 10")) == 2
        assert "could not merge pull request 9" in done.stdout
        # It keeps its place, handed off: its turn at the front judges it.
        assert (workflow.repo / ".local/workflow/merge-wanted-9").exists()


def test_a_member_behind_the_first_whose_worktree_is_gone_keeps_its_place(github: GitHub) -> None:
    """The fast-lane pass leaves a member it cannot judge untouched, as the line does today."""
    workflow = github.workflow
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

    assert (workflow.repo / ".local/workflow/merge-wanted-8").exists(), done.stdout + done.stderr


# The usual path is not starved.


def _gate_call(github: GitHub, number: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """A session's own gate call from its worktree, with GitHub's state read back after it."""
    github.save()
    done = github.workflow.run_script("merge-when-current", number, cwd=cwd)
    saved = json.loads((github.workflow.state / "github.json").read_text())
    github.api, github.pulls = saved["api"], saved["pulls"]
    return done


def _line_and_ten(github: GitHub) -> Path:
    """7 and 8 wait in the line, tested in prefixes on main; 10, disjoint, reviewed and green
    with the main before, arrives with its session running."""
    workflow = github.workflow
    for number in ("7", "8"):
        # The members of the line carry no passed review: they take the usual path.
        github.api[f"{_REPO}/pulls/{number}/reviews"] = []
    _batch_setup(github, count=2)
    assert _batch_call(github).returncode == 3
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
    return tenth


@pytest.mark.parametrize("lane", [False, True], ids=["lane-off", "lane-on"])
def test_a_first_member_whose_prefix_passed_merges_before_the_fast_lane(
    github: GitHub, lane: bool
) -> None:
    """7's prefix passed: 10's call merges 7 first, then 10 in the fast lane, so 7 is not sent
    back to retest. With the lane off, 10 waits and 7 merges at its next call."""
    if not lane:
        _config(github, merge_fast_lane=False)
    tenth = _line_and_ten(github)
    _finish_prefix(github, "7")

    tenth_call = _gate_call(github, "10", tenth)
    github.workflow.git("checkout", "--quiet", "ticket/seven")
    first = _batch_call(github)

    told = tenth_call.stdout + tenth_call.stderr + first.stdout + first.stderr
    assert ("fast lane" in tenth_call.stdout) is lane, told
    assert github.pulls["7"]["state"] == "MERGED", told
    assert (github.pulls["10"]["state"] == "MERGED") is lane, told


def test_a_first_member_overtaken_once_is_not_overtaken_again_after_its_turn(
    github: GitHub,
) -> None:
    """7 touches a hot path and takes the usual path. In one tick 8 overtakes it in the fast
    lane and 7 has its turn, a refresh on the new main. At the next tick 9, as independent as 8,
    keeps its place: else each arrival would send 7 back to refresh, and 7 would never merge."""
    workflow = github.workflow
    _config(github, hot_paths=["web/src/pages/**"])
    for number in ("8", "9"):
        workflow.running(f"review-{number}")
    for number, (branch, path) in {
        "7": ("ticket/seven", "web/src/pages/seven.tsx"), "8": ("ticket/eight", "eight.txt"),
    }.items():
        _hand_off(github, number, branch, path)
    for number in ("7", "8"):
        workflow.run("stop", f"review-{number}")
    old = github.base
    github.base = _change(workflow, workflow.repo, "other.txt", "main\n", "feat: another")
    workflow.git("push", "--quiet", "origin", "main")
    github.main()
    for number in ("7", "8"):
        head = github.pulls[number]["headRefOid"]
        github.ci(github.base, head, tested_base=old, run_id=20 + 10 * int(number))
    github.batch_mode = True
    github.driver_mode = True
    github.save()

    first = workflow.run_script("tick")

    told = first.stdout + first.stderr
    saved = json.loads((workflow.state / "github.json").read_text())
    github.api, github.pulls = saved["api"], saved["pulls"]
    assert github.pulls["8"]["state"] == "MERGED", told
    assert github.pulls["7"]["state"] == "OPEN", told
    # GitHub shows 7's refreshed head, whose CI on the new main has not finished.
    refreshed = workflow.git("ls-remote", "origin", "refs/heads/ticket/seven").split()[0]
    assert refreshed != github.pulls["7"]["headRefOid"], told
    github.pulls["7"]["headRefOid"] = refreshed
    (workflow.state / "pr" / "7").write_text(f"OPEN ticket/seven {refreshed}\n")
    worktree = workflow.worktree(9)
    workflow.git("worktree", "add", "--quiet", "-b", "ticket/nine", str(worktree), old)
    head = _change(workflow, worktree, "nine.txt", "nine\n", "feat: nine")
    workflow.git("push", "--quiet", "origin", "HEAD:ticket/nine", cwd=worktree)
    github.pulls["9"] = {**deepcopy(github.pulls["8"]), "state": "OPEN", "headRefOid": head,
                         "headRefName": "ticket/nine", "labels": [{"name": "workflow"}]}
    github.ci(github.base, head, tested_base=old, run_id=90)
    _passed(github, "9", head)
    workflow.list_pull_request(9, draft=False)
    (workflow.state / "pr" / "9").write_text(f"OPEN ticket/nine {head}\n")
    github.save()
    handed = workflow.run_script("merge-when-current", "--handoff", "9", cwd=worktree)
    assert handed.returncode == 0, handed.stdout + handed.stderr
    workflow.run("stop", "review-9")

    second = workflow.run_script("tick")

    told += second.stdout + second.stderr
    data = json.loads((workflow.state / "github.json").read_text())
    assert data["pulls"]["9"]["state"] == "OPEN", told
    assert "pull request 7 was overtaken once" in second.stdout, told
    assert (workflow.repo / ".local/workflow/merge-wanted-9").exists(), told


def test_a_tick_merges_a_first_member_whose_prefix_passed_before_the_fast_lane(
    github: GitHub,
) -> None:
    """The tick's fast-lane pass runs before the first member's turn: a first member whose
    prefix passed merges in it first, and is not sent back to retest."""
    workflow = github.workflow
    for number in ("7", "8"):
        github.api[f"{_REPO}/pulls/{number}/reviews"] = []
    _batch_setup(github, count=2)
    assert _batch_call(github).returncode == 3
    _finish_prefix(github, "7")
    original = workflow.git("rev-parse", f"{github.base}^")
    worktree = workflow.worktree(10)
    workflow.git("worktree", "add", "--quiet", "-b", "ticket/ten", str(worktree), original)
    head = _change(workflow, worktree, "ten.txt", "ten\n", "feat: ten")
    workflow.git("push", "--quiet", "origin", "HEAD:ticket/ten", cwd=worktree)
    github.pulls["10"] = {**deepcopy(github.pulls["8"]), "headRefOid": head,
                          "headRefName": "ticket/ten", "labels": [{"name": "workflow"}]}
    github.ci(github.base, head, tested_base=original, run_id=10_000)
    _passed(github, "10", head)
    workflow.running("review-10")
    workflow.list_pull_request(10, draft=False)
    (workflow.state / "pr" / "10").write_text(f"OPEN ticket/ten {head}\n")
    github.save()
    handed = workflow.run_script("merge-when-current", "--handoff", "10", cwd=worktree)
    assert handed.returncode == 0, handed.stdout + handed.stderr
    workflow.run("stop", "review-10")
    workflow.git("checkout", "--quiet", "ticket/seven")
    github.driver_mode = True
    github.save()

    done = workflow.run_script("tick")

    told = done.stdout + done.stderr
    data = json.loads((workflow.state / "github.json").read_text())
    assert data["pulls"]["7"]["state"] == "MERGED", told
    assert data["pulls"]["10"]["state"] == "MERGED", told


# The wake.


def test_the_wake_check_in_counts_fast_lane_merges_once(workflow: Workflow) -> None:
    workflow.orchestrator("idle")
    pending = workflow.repo / ".local/workflow/fast-lane.pending"
    pending.mkdir(parents=True)
    for event, number in (("a" * 32, "7"), ("b" * 32, "9")):
        (pending / f"{event}.json").write_text(json.dumps({"number": number}))
    night = {"WORKFLOW_NOW": "1791932400", "TZ": "UTC"}

    done = workflow.run_script("wake", env=night)
    again = workflow.run_script("wake", env={"WORKFLOW_NOW": "1791934200", "TZ": "UTC"})

    assert done.returncode == 0, done.stderr
    assert again.returncode == 0, again.stderr
    [prompt] = workflow.sent()
    assert "Fast-lane merges since the last check-in: 2 (7, 9)." in prompt
    assert not list(pending.iterdir())
