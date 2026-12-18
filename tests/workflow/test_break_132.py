"""Breaking tests for pull request 132: running tickets may share a file up to `share_limit`,
hot paths keep a limit of one, and a blocker starts past both.

Each test tries a Done-means item at its edges: a limit reached through folders a holder named
(one level and several), the whole repository as a holder, holders numbered across a digit
boundary, a waiting train member that holds only its hot paths, a blocker with unknown files
around it or its own files unknown, a blocker held by the start plan, two blockers in one pick,
a pick that fails halfway and its re-run, the limit at its configuration edges, the delegated
start of a blocker, and the wake's reading of the wait lines with several holders.

The stand-ins are those of tests/workflow/test_cloud_start_pace.py and
tests/workflow/test_ticket_starts.py.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from workflow.test_workflow_config import _repository, _write, workflow_config
from workflow_harness import Workflow
from workflow.test_cloud_start_pace import (  # noqa: F401  (`_known_usage` is a fixture)
    _known_usage,
    _pick,
    _settings,
    _ticket,
)
from workflow.test_ticket_starts import _labelled, _model, _notes, _push_change, _start_now, _told
from workflow.test_wake import _at, _wake
from workflow.test_wake import night  # noqa: F401  (a fixture)


def _status(workflow: Workflow) -> dict[str, str]:
    return json.loads((_notes(workflow) / "start-status.json").read_text())


# The limit at its edges, through folders.


def test_a_folder_holder_counts_toward_the_limit_of_a_file_inside_it(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, share_limit=3)
    _ticket(workflow, 4, "src", labels=("workflow",))
    _ticket(workflow, 5, "src/app.py", labels=("workflow",))
    _ticket(workflow, 7, "src/app.py")
    _ticket(workflow, 8, "src/app.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == ["7"]
    assert _status(workflow)["8"] == "8 waits: shares src/app.py with 4, 5, 7"


def test_folders_at_several_levels_all_count_on_the_file_below(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, share_limit=3)
    _ticket(workflow, 4, "src", labels=("workflow",))
    _ticket(workflow, 5, "src/x", labels=("workflow",))
    _ticket(workflow, 6, "src/x/y.py", labels=("workflow",))
    _ticket(workflow, 7, "src/x/y.py")
    # A sibling file inside the folders: only 4 and 5 hold it, so a third may start.
    _ticket(workflow, 8, "src/x/z.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == ["8"]
    assert _status(workflow)["7"] == "7 waits: shares src/x/y.py with 4, 5, 6"


def test_a_folder_candidate_waits_only_where_a_file_inside_is_full(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, share_limit=2)
    _ticket(workflow, 4, "src/a.py", labels=("workflow",))
    _ticket(workflow, 5, "src/b.py", labels=("workflow",))
    # Each file inside has one holder: the folder takes the second place of each.
    _ticket(workflow, 7, "src")
    _ticket(workflow, 8, "src/a.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == ["7"]
    assert _status(workflow)["8"] == "8 waits: shares src/a.py with 4, 7"


def test_the_whole_repository_as_a_holder_counts_on_every_file(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, share_limit=2)
    _ticket(workflow, 4, ".", labels=("workflow",))
    _ticket(workflow, 5, "docs/a.md", labels=("workflow",))
    _ticket(workflow, 7, "docs/a.md")
    _ticket(workflow, 8, "web/b.tsx")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == ["8"]
    assert _status(workflow)["7"] == "7 waits: shares docs/a.md with 4, 5"


def test_holders_are_named_in_number_order_across_a_digit_boundary(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, share_limit=3)
    for number in (9, 10, 11):
        _ticket(workflow, number, "src/app.py", labels=("workflow",))
    _ticket(workflow, 12, "src/app.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == []
    assert _status(workflow)["12"] == "12 waits: shares src/app.py with 9, 10, 11"


def test_the_default_limit_keeps_todays_exclusive_starts(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 5, "src/app.py", labels=("workflow",))
    _ticket(workflow, 7, "src/app.py")
    _ticket(workflow, 8, "src/other.py")
    _ticket(workflow, 9, "src/other.py")

    _pick(workflow, _start_now(), "auto")

    # 8 starts and then holds its file against 9, as one holder at a limit of one.
    assert _labelled(workflow) == ["8"]
    assert _status(workflow)["7"] == "7 waits: shares src/app.py with 5"
    assert _status(workflow)["9"] == "9 waits: shares src/other.py with 8"


# Hot paths keep their limit of one.


def test_a_hot_path_waits_at_one_even_at_a_large_share_limit(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, share_limit=50, hot_paths=["src/engine.py"])
    _ticket(workflow, 5, "src/engine.py", labels=("workflow",))
    _ticket(workflow, 7, "src/engine.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == []
    assert _status(workflow)["7"] == "7 waits: hot path src/engine.py with 5"


def test_a_waiting_train_member_holds_its_hot_path_but_not_its_other_files(
    workflow: Workflow,
) -> None:
    _model(workflow)
    _settings(workflow, share_limit=2, hot_paths=["web/src/pages/**"])
    workflow.add_pull_request(6, draft=False, labels=())
    _push_change(workflow, 6, "web/src/pages/a.tsx")
    clone = workflow.root / "clone-6"
    (clone / "src").mkdir(exist_ok=True)
    (clone / "src/app.py").write_text("changed\n")
    workflow.git("add", "src/app.py", cwd=clone)
    workflow.git("commit", "--quiet", "-m", "feat: a second change", cwd=clone)
    workflow.git("push", "--quiet", "origin", workflow.branch(6), cwd=clone)
    workflow.set_pull_request(6, "OPEN", workflow.git("rev-parse", "HEAD", cwd=clone))
    (_notes(workflow) / "merge-train.json").write_text(json.dumps({"waiting": ["6"]}))
    _ticket(workflow, 7, "web/src/pages/b.tsx")
    _ticket(workflow, 8, "src/app.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == ["8"]
    assert _status(workflow)["7"] == "7 waits: hot path web/src/pages/** with 6"


# A blocker starts past both limits; its own checks still apply.


def test_a_blocker_starts_past_a_full_limit_and_the_next_names_every_holder(
    workflow: Workflow,
) -> None:
    _model(workflow)
    _settings(workflow, share_limit=3)
    for number in (4, 5, 6):
        _ticket(workflow, number, "src/app.py", labels=("workflow",))
    _ticket(workflow, 7, "src/app.py", labels=("priority:+blocker",))
    _ticket(workflow, 8, "src/app.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == ["7"]
    assert _status(workflow)["8"] == "8 waits: shares src/app.py with 4, 5, 6, 7"


def test_two_blockers_on_one_hot_file_both_start_in_one_pick(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, hot_paths=["src/engine.py"])
    _ticket(workflow, 5, "src/engine.py", labels=("workflow",))
    _ticket(workflow, 7, "src/engine.py", labels=("priority:+blocker",))
    _ticket(workflow, 8, "src/engine.py", labels=("priority:+blocker",))
    _ticket(workflow, 9, "src/engine.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == ["7", "8"]
    assert _status(workflow)["9"] == "9 waits: hot path src/engine.py with 5, 7, 8"


def test_a_blocker_starts_while_a_holders_files_are_unknown(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 5, "docs", labels=("workflow",))
    (workflow.state / "answer-5").unlink()
    (workflow.state / "body-5").write_text("Change TICKET-5.")
    workflow.running("ticket-5")
    _ticket(workflow, 7, "src/app.py", labels=("priority:+blocker",))
    _ticket(workflow, 8, "src/other.py")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == ["7"]
    assert _status(workflow)["8"] == "8 waits: the files of 5 are not known yet"


def test_a_blocker_whose_own_files_are_unknown_waits(workflow: Workflow) -> None:
    _model(workflow)
    _ticket(workflow, 7, "src/app.py", labels=("priority:+blocker",))
    (workflow.state / "answer-7").unlink()
    (workflow.state / "body-7").write_text("Change TICKET-7.")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == []
    assert _status(workflow)["7"] == "7 waits: its files are not known yet"


@pytest.mark.parametrize("line", ["hold 7", "7 after 5"])
def test_a_blocker_still_follows_the_start_plan(workflow: Workflow, line: str) -> None:
    _model(workflow)
    _ticket(workflow, 5, "src/app.py", labels=("workflow",))
    _ticket(workflow, 7, "src/app.py", labels=("priority:+blocker",))
    (_notes(workflow) / "start-plan").write_text(line + "\n")

    _pick(workflow, _start_now(), "auto")

    assert _labelled(workflow) == []
    assert _status(workflow)["7"].startswith("7 waits: ")
    assert "in start-plan" in _status(workflow)["7"]


# A pick that fails halfway, and its re-run.


def test_a_failed_label_then_a_rerun_never_passes_the_limit(workflow: Workflow) -> None:
    _model(workflow)
    _settings(workflow, share_limit=3)
    _ticket(workflow, 5, "src/app.py", labels=("workflow",))
    for number in (7, 8, 9):
        _ticket(workflow, number, "src/app.py")
    (workflow.state / "fail-gh-label").touch()
    moment = _start_now()
    snapshot = workflow.root / "snapshot.json"

    scripts = workflow.script.parent
    for arguments in (
        ["tick_snapshot.py", "create", str(snapshot)],
        ["ticket_starts.py", "pick", str(workflow.repo), str(snapshot), "auto", "0"],
    ):
        done = subprocess.run(
            [sys.executable, "-B", str(scripts / arguments[0]), *arguments[1:]],
            cwd=workflow.repo,
            env={**workflow.env, "WORKFLOW_NOW": str(moment)},
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    assert done.returncode != 0
    assert _labelled(workflow) == []

    (workflow.state / "fail-gh-label").unlink()
    _pick(workflow, moment + 60, "auto")
    # A second re-run after the starts: the labelled ones hold their places.
    _pick(workflow, moment + 120, "auto")

    assert _labelled(workflow) == ["7", "8"]
    assert _status(workflow)["9"] == "9 waits: shares src/app.py with 5, 7, 8"


# The setting at its edges.


@pytest.mark.parametrize("value", [1, 2, 6, 10**6])
def test_share_limit_accepts_any_positive_whole_number(tmp_path: Path, value: int) -> None:
    (tmp_path / "config").mkdir()
    repo = _repository(tmp_path / "config")
    _write(repo, {"share_limit": value})
    assert workflow_config.load(repo).share_limit == value


@pytest.mark.parametrize("value", [3.0, [3], {"limit": 3}, False, "", -10**6])
def test_share_limit_refuses_other_shapes(tmp_path: Path, value: Any) -> None:
    (tmp_path / "config").mkdir()
    repo = _repository(tmp_path / "config")
    _write(repo, {"share_limit": value})
    with pytest.raises(workflow_config.ConfigError, match="share_limit must be a positive integer"):
        workflow_config.load(repo)


# The delegated start.


def _team(workflow: Workflow) -> Workflow:
    from workflow.test_decisions import _GH, _usage

    workflow.orchestrator("idle", name="orchestrator-1")
    _usage(workflow, 40)
    usual = workflow.bin / "gh"
    (workflow.state / "gh-usual").write_text(usual.read_text())
    workflow.fake("gh", _GH)
    return workflow


def test_a_delegated_blocker_start_passes_a_full_hot_path(workflow: Workflow) -> None:
    from workflow.test_decisions import _decide
    from workflow.test_decisions import _ticket as ticket

    team = _team(workflow)
    _settings(team, hot_paths=["src/engine.py"])
    ticket(team, 7, "src/engine.py", labels=("workflow",))
    ticket(team, 8, "src/engine.py", labels=("priority:+blocker",))
    ticket(team, 9, "src/engine.py")

    started = _decide(team, "start", "8")
    assert started.returncode == 0, started.stderr
    assert _labelled(team) == ["8"]

    refused = _decide(team, "start", "9")
    assert refused.returncode == 1
    assert "hot path src/engine.py with 7, 8" in refused.stderr


def test_a_delegated_hold_after_a_holder_of_another_full_file(workflow: Workflow) -> None:
    from workflow.test_decisions import _decide, _records
    from workflow.test_decisions import _ticket as ticket

    team = _team(workflow)
    _settings(team, share_limit=2)
    ticket(team, 5, "src/a.py", labels=("workflow",))
    ticket(team, 6, "src/a.py docs/b.md", labels=("workflow",))
    ticket(team, 4, "docs/b.md", labels=("workflow",))
    ticket(team, 9, "src/a.py docs/b.md")

    # 4 holds docs/b.md, which is full beside 6: a hold after it is a hold on a shared file.
    held = _decide(team, "start", "9", "--after", "4")
    assert held.returncode == 0, held.stderr
    assert _records(team)[-1]["details"]["after"] == 4
    # 3 holds nothing: the hold is refused.
    ticket(team, 3, "web/c.tsx", labels=("workflow",))
    refused = _decide(team, "start", "9", "--after", "3")
    assert refused.returncode == 1


# The wake's line naming why a start waited.


def _idle(workflow: Workflow, number: int, hour: int = 10) -> None:
    if number != 7:
        # The night already has the worktree and session of 7.
        workflow.add_worktree(number)
        workflow.running(f"ticket-{number}")
    notes = workflow.notes(number)
    notes.mkdir(parents=True, exist_ok=True)
    idle = notes / f"ticket-{number}.idle"
    idle.touch()
    moment = int(_at(hour)["WORKFLOW_NOW"])
    os.utime(idle, (moment, moment))


def test_the_wake_names_each_idle_holder_of_several_waits(night: Workflow) -> None:  # noqa: F811
    night.orchestrator("busy")
    _idle(night, 8)
    _idle(night, 10)
    (night.repo / ".local/workflow/start-status.json").write_text(json.dumps({
        "12": "12 waits: shares src/app.py with 7, 8, 10",
        "13": "13 waits: shares src/other.py with 10",
        "14": "14 waits: hot path src/engine.py with 8, 10",
        "next": "15 waits: the machine (a start needs 10 minutes of room)",
    }))

    done = _wake(night, at=_at(11))

    assert done.returncode == 0, done.stderr
    [prompt] = night.sent()
    assert "\nidle and holding: ticket-8 (60 min) holds 12\n" in prompt
    assert "\nidle and holding: ticket-10 (60 min) holds 12, 13\n" in prompt


def test_the_wake_still_reads_a_single_holder_line(night: Workflow) -> None:  # noqa: F811
    night.orchestrator("busy")
    _idle(night, 7)
    (night.repo / ".local/workflow/start-status.json").write_text(json.dumps({
        "9": "9 waits: shares tests/workflow/test_wake.py with 7",
    }))

    done = _wake(night, at=_at(11))

    assert done.returncode == 0, done.stderr
    [prompt] = night.sent()
    assert "\nidle and holding: ticket-7 (60 min) holds 9\n" in prompt


def test_nothing_waits_on_time_when_the_status_file_is_absent(night: Workflow) -> None:  # noqa: F811
    night.orchestrator("busy")
    _idle(night, 7)
    done = _wake(night, at=_at(11))
    assert done.returncode == 0, done.stderr
    assert all("idle and holding" not in prompt for prompt in night.sent())



def test_two_delegated_starts_at_once_take_one_free_place(workflow: Workflow) -> None:
    from workflow.test_decisions import _ticket as ticket

    team = _team(workflow)
    _settings(team, share_limit=2)
    ticket(team, 7, "src/app.py", labels=("workflow",))
    ticket(team, 8, "src/app.py")
    ticket(team, 9, "src/app.py")
    env = {**team.env, "WORKFLOW_NOW": str(_start_now())}
    decide = team.repo / "scripts/workflow/decide"
    calls = [
        subprocess.Popen(
            ["bash", str(decide), *words],
            cwd=team.repo,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for words in (("start", "8"), ("start", "9", "--after", "7"))
    ]
    for call in calls:
        call.communicate(timeout=120)

    # One place was free beside 7: at most one of the two took it.
    assert len(_labelled(team)) == 1
    assert _labelled(team) == ["8"]
