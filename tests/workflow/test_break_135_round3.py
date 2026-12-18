"""Breaking tests for pull request 135, third round: sampled shards after the round-3 fixes.

Round 3 bounded the shards the squash proof names (`_in_a_matrix`) and read a number longer
than three digits in a sampled check's name as no shard. These tests aim at that reading at its
edges (leading zeros, a number past Python's integer-string limit, a zero), at a mix of a good
and an unreadable shard of one job, at settings of the wrong JSON type, at a planner with no
commit or an unreadable config, and at what the merge from main must keep: the config
documentation and the tick's wake line that names why a start waited (`After #N`).

The stand-ins are those of tests/workflow/test_ci_proof.py, test_ci_tests_for_changes.py and
test_ticket_starts.py.
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from workflow_harness import Workflow
from workflow.test_break_135 import _repository
from workflow.test_break_135_round2 import _sources
from workflow.test_ci_proof import _python
from workflow.test_ci_tests_for_changes import _change, _run, _shard_plan
from workflow.test_ticket_starts import (  # noqa: F401  (`_known_usage` is a fixture)
    _draft,
    _known_usage,
    _labelled,
    _notes,
    _room_since,
    _start_now,
    _tick,
    _told,
)

_WORKFLOW = Path(__file__).resolve().parents[2] / "scripts/workflow"
sys.path.insert(0, str(_WORKFLOW))

import workflow_config  # noqa: E402

# Names no matrix gives: a number past three digits, past Python's 4300-digit int() limit, or 0.
_UNREADABLE = [
    "sweeps (sampled shard 0004 of 9)",
    "sweeps (sampled shard 4 of 0009)",
    "sweeps (sampled shard " + "4" * 5000 + " of 9)",
    "sweeps (sampled shard 4 of " + "9" * 5000 + ")",
    "sweeps (sampled shard 000 of 9)",
    "sweeps (sampled shard 4 of 000)",
    "sweeps (sampled shard 300 of 300)",
]


def _unproven(workflow: Workflow, names: list[str]) -> dict[str, str]:
    done = _python(workflow, f"""
        import json
        import merge_gate as g
        ok = {{"status": "completed", "conclusion": "success"}}
        jobs = [{{"name": "CI result", **ok}}] + [{{"name": name, **ok}} for name in {names!r}]
        kept = g._whole_unproven(jobs)
        print(json.dumps([[job["name"], job["conclusion"]] for job in kept]))
    """)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout)


@pytest.mark.parametrize("name", _UNREADABLE, ids=range(len(_UNREADABLE)))
def test_a_shard_no_matrix_holds_is_named_by_no_proof(workflow: Workflow, name: str) -> None:
    sources = _sources(workflow, '{"ci": ({"id": 20}, [{"id": 10, **plan}, '
                                 '{"id": 4, "name": %s, **ok}])}' % json.dumps(name))
    [[workflow_name, run, sampled, jobs]] = sources
    assert (workflow_name, run, sampled) == ("ci", 20, None)
    assert not any("sweeps" in job for job in jobs)


@pytest.mark.parametrize("name", _UNREADABLE, ids=range(len(_UNREADABLE)))
def test_main_receipt_keeps_a_job_with_an_unreadable_shard_unproven(
    workflow: Workflow, name: str,
) -> None:
    kept = _unproven(workflow, ["CI: " + name])
    assert kept == [["CI result", "success"], ["CI: sweeps", "sampled"]]


def test_a_zero_padded_shard_a_matrix_can_hold_is_read_as_that_shard(workflow: Workflow) -> None:
    sources = _sources(workflow, """{
        "ci": ({"id": 20}, [{"id": 10, **plan}, {"id": 4, "name": "sweeps (sampled shard 004 of 009)", **ok}]),
    }""")
    assert sources[0][2] == ["sweeps: shard 4 of 9"]
    kept = _unproven(workflow, ["CI: sweeps (sampled shard 004 of 009)"])
    assert kept == [["CI result", "success"], ["CI: sweeps", "sampled"]]


def test_a_good_and_an_unreadable_shard_of_one_job_name_the_good_one_once(
    workflow: Workflow,
) -> None:
    sources = _sources(workflow, """{
        "ci": ({"id": 20}, [{"id": 10, **plan}, {"id": 4, "name": "sweeps (sampled shard 4 of 9)", **ok},
                            {"id": 5, "name": "sweeps (sampled shard 0007 of 9)", **ok}]),
    }""")
    assert sources[0][2] == ["sweeps: shard 4 of 9"]
    kept = _unproven(workflow, ["CI: sweeps (sampled shard 4 of 9)",
                                "CI: sweeps (sampled shard 0007 of 9)"])
    assert kept == [["CI result", "success"], ["CI: sweeps", "sampled"]]


def test_the_proof_of_an_unreadable_shard_is_still_a_proof_main_reads(workflow: Workflow) -> None:
    # A source with no sampled key and one with it: both are read whole as a proof.
    done = _python(workflow, """
        import merge_gate as g
        ok = {"status": "completed", "conclusion": "success"}
        plan = {"name": g.CI_PLAN, **ok}
        evidence = {
            "ci": ({"id": 20}, [{"id": 10, **plan}, {"id": 4, "name": "s (sampled shard 99999 of 9)", **ok}]),
            "ci_suite": ({"id": 30}, [{"id": 11, **plan}, {"id": 5, "name": "s (sampled shard 2 of 9)", **ok}]),
        }
        line = g.squash_proof("a" * 40, "b" * 40, evidence)
        print(p.receipt("feat: x\\n\\n" + line) is not None)
    """)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "True"


def _own(tmp_path: Path) -> Path:
    """A folder apart from the `workflow` fixture's checkout, which the tick fixture makes."""
    folder = tmp_path / "config"
    folder.mkdir()
    return folder


# Settings of the wrong JSON type, which Python reads as a number or a truth value.


@pytest.mark.parametrize("value", [
    {"Sweeps": {"pull_request": True}},
    {"Sweeps": {"pull_request": 1.0}},
    {"Sweeps": {"pull_request": 0}},
    {"Sweeps": {"pull_request": [1]}},
    {"Sweeps": {"whole_on_gate": 1}},
    {"Sweeps": {"whole_on_gate": "true"}},
    {"Sweeps": {"whole_on_gate": []}},
    {"Sweeps": []},
    {"Sweeps": "1"},
    [],
    "CI: sweeps",
    {" Sweeps": {}},
    {"Sweeps\u00a0": {}},
    {"Sweeps\u200b": {}},
    {"Sweeps (12 of 34)": {}},
])
def test_settings_of_the_wrong_type_are_refused(tmp_path: Path, value: Any) -> None:
    repo = _repository(_own(tmp_path), {"sampled_shards": value})
    with pytest.raises(workflow_config.ConfigError) as refused:
        workflow_config.load(repo)
    assert "\n" not in str(refused.value)


# The planner when its inputs are missing or broken.


def test_the_planner_without_a_commit_refuses_without_a_plan(tmp_path: Path, workflow: Workflow) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    subprocess.run(["git", "init", "--quiet", str(empty)], check=True)
    done = subprocess.run(
        [sys.executable, "-B", str(_WORKFLOW / "ci_tests_for_changes.py"),
         "--sampled-shards", "sweeps", "9"],
        cwd=empty, env={**workflow.env, "GITHUB_EVENT_NAME": "pull_request"},
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert done.returncode != 0
    assert "shards=" not in done.stdout
    assert "Traceback" not in done.stderr


@pytest.mark.parametrize("text", ["{", '{"sampled_shards": {"sweeps": {"pull_request": 0}}}'])
@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_the_planner_with_a_broken_config_plans_nothing(
    workflow: Workflow, text: str, event: str,
) -> None:
    (workflow.repo / "shipline.json").write_text(text)
    _change(workflow, "app.txt")
    output = workflow.root / "outputs"
    output.write_text("")
    done = _run(workflow, "--sampled-shards", "sweeps", "9",
                env={"GITHUB_EVENT_NAME": event, "GITHUB_OUTPUT": str(output)})
    assert done.returncode == 1, done.stdout + done.stderr
    assert output.read_text() == ""
    assert "Traceback" not in done.stderr


def test_the_planner_picks_by_commit_not_by_ref_or_event_detail(workflow: Workflow) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({
        "sampled_shards": {"sweeps": {"pull_request": 2}},
    }))
    _change(workflow, "app.txt")
    plans = {
        tuple(_shard_plan(_run(workflow, "--sampled-shards", "sweeps", "9", env={
            "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": ref,
        }))[0])
        for ref in ("refs/pull/7/merge", "refs/pull/8/merge", "")
    }
    assert len(plans) == 1
    [plan] = plans
    assert len(plan) == 2


# What the merge from main must keep.


def test_the_config_documentation_is_current_after_the_merge(workflow: Workflow) -> None:
    done = subprocess.run(
        [sys.executable, "-B", str(_WORKFLOW / "workflow_config.py"), "docs"],
        cwd=_WORKFLOW.parents[1], capture_output=True, text=True, timeout=60, check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_share_limit_keeps_its_place_and_value_beside_sampled_shards(tmp_path: Path) -> None:
    repo = _repository(_own(tmp_path), {"share_limit": 3, "sampled_shards": {"CI: sweeps": {}}})
    config = workflow_config.load(repo)
    assert config.share_limit == 3
    assert config.sampled_shards == {"CI: sweeps": workflow_config.ShardSampling(1, True)}
    values = workflow_config.as_dict(config)
    assert values["share_limit"] == 3
    assert values["sampled_shards"] == {"CI: sweeps": {"pull_request": 1, "whole_on_gate": True}}


def _with_sampled_shards(workflow: Workflow) -> None:
    path = workflow.repo / "shipline.json"
    config = json.loads(path.read_text())
    config["sampled_shards"] = {"CI: sweeps": {"pull_request": 1, "whole_on_gate": False}}
    path.write_text(json.dumps(config, indent=2) + "\n")


def test_the_tick_still_names_why_a_start_waited_with_sampled_shards_set(
    workflow: Workflow,
) -> None:
    _with_sampled_shards(workflow)
    _draft(workflow, 7, "web", body="## Files\nweb\n\nAfter #9\n")
    _draft(workflow, 8, "api", body="## Files\napi\n")
    workflow.add_pull_request(9, draft=False, labels=())
    moment = _start_now()
    _room_since(workflow, moment)

    _tick(workflow, moment)

    assert _labelled(workflow) == ["8"]
    assert "7 waits: 7 after 9 in description" in _told(workflow)


@pytest.mark.parametrize("sampled", [False, True])
def test_the_wake_tells_why_a_start_waited_with_sampled_shards_set(
    workflow: Workflow, sampled: bool,
) -> None:
    # The line as the tick above writes it for the wake, in the tick's own note folder.
    if sampled:
        _with_sampled_shards(workflow)
    pending = _notes(workflow) / "ticket-starts.pending"
    pending.mkdir()
    (pending / "1-1.json").write_text(
        json.dumps({"lines": ["started 8 (priority medium)", "7 waits: 7 after 9 in description"]})
    )
    workflow.orchestrator("idle")

    done = workflow.run_script("wake", env={"WORKFLOW_NOW": "1791932400", "TZ": "UTC"})

    assert done.returncode == 0, done.stdout + done.stderr
    [prompt] = workflow.sent()
    assert (
        "Ticket starts by the tick: started 8 (priority medium); "
        "7 waits: 7 after 9 in description." in prompt
    )
    assert not list(pending.glob("*.json"))
