"""Breaking tests for pull request 135: sampled shards of a long sharded CI job.

Each test tries to make the change lie or fail at an edge: the shard choice across commits,
events and two planners at once, a shard total out of range, a planner step that cannot hand
its outputs over, settings the config must refuse or keep, notes that fail halfway, and the
gate's `Workflow-Proof` line naming the shards each source run really ran.

The stand-ins are those of tests/workflow/test_ci_proof.py and test_ci_tests_for_changes.py.
"""

import json
import os
import resource
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from workflow_harness import Workflow
from workflow.test_ci_proof import _proof, _python, _tested_merge, annotations
from workflow.test_ci_tests_for_changes import _change, _run, _shard_plan
from workflow.test_workflow_config import _repository as _config_repository

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "workflow"
sys.path.insert(0, str(_SCRIPTS))

import sampled_shards  # noqa: E402
import workflow_config  # noqa: E402


def _config(settings: dict[str, Any], server_tests: str = "CI: server tests") -> Any:
    """What `sampled_shards.choose` reads of a config."""
    return SimpleNamespace(
        path="shipline.json",
        sampled_shards={
            job: workflow_config.ShardSampling(**given) for job, given in settings.items()
        },
        merge=SimpleNamespace(scratch_prefix="workflow/merge-batch-"),
        checks=SimpleNamespace(server_tests=server_tests),
    )


def _commits(count: int) -> list[str]:
    return [f"{number:040x}" for number in range(1, count + 1)]


# The shard choice.


def test_different_commits_cover_every_shard_about_evenly() -> None:
    config = _config({"sweeps": {}})
    chosen = Counter()
    for commit in _commits(900):
        picked = sampled_shards.choose(config, "sweeps", 9, commit, "pull_request", "")
        assert len(picked) == 1
        chosen[picked[0]] += 1
    assert sorted(chosen) == list(range(1, 10))
    assert all(50 <= count <= 150 for count in chosen.values()), chosen


@pytest.mark.parametrize("count", [1, 2, 5, 8])
def test_a_sample_is_distinct_sorted_original_numbers(count: int) -> None:
    config = _config({"sweeps": {"pull_request": count}})
    for commit in _commits(200):
        picked = sampled_shards.choose(config, "sweeps", 9, commit, "pull_request", "")
        assert len(picked) == count
        assert picked == sorted(set(picked))
        assert all(1 <= number <= 9 for number in picked)
        # Same commit, same shards, whatever pull request ref it was tested under.
        again = sampled_shards.choose(config, "sweeps", 9, commit, "pull_request", "refs/pull/8/merge")
        assert again == picked


@pytest.mark.parametrize(("event", "ref"), [
    ("push", "refs/heads/main"),
    ("schedule", "refs/heads/main"),
    ("workflow_dispatch", "refs/heads/main"),
    ("workflow_dispatch", "refs/heads/feature/workflow/merge-batch-1"),
    ("workflow_dispatch", "refs/heads/workflow/merge-batch-1"),
    ("merge_group", "refs/heads/gh-readonly-queue/main/pr-7"),
    ("pull_request_target", "refs/heads/main"),
    ("", ""),
])
def test_every_event_but_a_pull_request_plans_every_shard(event: str, ref: str) -> None:
    # whole_on_gate is true by default, so the gate's own dispatch runs every shard as well.
    config = _config({"sweeps": {"pull_request": 2}})
    for commit in _commits(20):
        assert sampled_shards.choose(config, "sweeps", 9, commit, event, ref) == list(range(1, 10))


def test_a_one_shard_job_is_never_sampled_to_nothing() -> None:
    config = _config({"sweeps": {}})
    assert sampled_shards.choose(config, "sweeps", 1, "a" * 40, "pull_request", "") == [1]


def test_two_planners_at_once_on_one_commit_agree(workflow: Workflow) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({
        "sampled_shards": {"sweeps": {"pull_request": 3}},
    }))
    _change(workflow, "app.txt")
    env = {**workflow.env, "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/pull/7/merge"}
    started = [
        subprocess.Popen(
            ["bash", str(workflow.script.parent / "ci-tests-for-changes"),
             "--sampled-shards", "sweeps", "9"],
            cwd=workflow.repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(4)
    ]
    plans = []
    for process in started:
        out, err = process.communicate(timeout=60)
        assert process.returncode == 0, err
        plans.append(out)
    assert len(set(plans)) == 1
    shards = json.loads(dict(line.split("=", 1) for line in plans[0].splitlines())["shards"])
    assert len(shards) == 3


# The planner's settings at their edges.


@pytest.mark.parametrize("total", ["0", "-1", "9.0", "", " 9", "\u0669", "0x9"])
def test_a_wrong_total_is_a_usage_error(workflow: Workflow, total: str) -> None:
    done = _run(workflow, "--sampled-shards", "sweeps", total, env={"GITHUB_EVENT_NAME": "pull_request"})
    assert done.returncode == 2, done.stdout + done.stderr
    assert "shards=" not in done.stdout


def _limited() -> None:
    limit = 2 * 1024 ** 3
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


@pytest.mark.parametrize("job", ["sweeps", "not configured"])
def test_an_absurd_total_is_refused_not_a_crash(workflow: Workflow, job: str) -> None:
    # A typo in the matrix's total (no matrix holds more than 256 jobs) must be refused as a
    # wrong call, promptly, not end in a MemoryError traceback or a planner that runs for hours.
    (workflow.repo / "shipline.json").write_text(json.dumps({"sampled_shards": {"sweeps": {}}}))
    done = subprocess.run(
        ["bash", str(workflow.script.parent / "ci-tests-for-changes"),
         "--sampled-shards", job, "999999999999"],
        cwd=workflow.repo, env={**workflow.env, "GITHUB_EVENT_NAME": "pull_request"},
        capture_output=True, text=True, timeout=60, check=False, preexec_fn=_limited,
    )
    assert "Traceback" not in done.stderr, done.stderr[-400:]
    assert done.returncode == 2, done.stderr[-400:]


def test_a_sample_as_large_as_the_job_is_a_whole_run(workflow: Workflow) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({
        "sampled_shards": {"sweeps": {"pull_request": 4}},
    }))
    done = _run(workflow, "--sampled-shards", "sweeps", "4", env={"GITHUB_EVENT_NAME": "pull_request"})
    assert _shard_plan(done) == ([1, 2, 3, 4], False)


def test_planning_with_a_folder_as_the_output_file_fails_without_a_plan(workflow: Workflow) -> None:
    # A step that cannot hand its outputs over must fail, never pass with nothing handed over.
    folder = workflow.root / "outputs-folder"
    folder.mkdir()
    done = _run(workflow, "--sampled-shards", "sweeps", "9", env={
        "GITHUB_EVENT_NAME": "pull_request", "GITHUB_OUTPUT": str(folder),
    })
    assert done.returncode != 0
    assert "shards=" not in done.stdout


def test_planning_outside_a_checkout_is_refused(workflow: Workflow, tmp_path: Path) -> None:
    outside = tmp_path / "not-a-checkout"
    outside.mkdir()
    done = subprocess.run(
        ["bash", str(workflow.script.parent / "ci-tests-for-changes"), "--sampled-shards", "sweeps", "9"],
        cwd=outside, env={**workflow.env, "GITHUB_EVENT_NAME": "pull_request", "GIT_CEILING_DIRECTORIES": str(tmp_path)},
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert done.returncode != 0
    assert "shards=" not in done.stdout


# Config.


def _repository(tmp_path: Path, config: Any) -> Path:
    repo = _config_repository(tmp_path)
    (repo / "shipline.json").write_text(json.dumps(config))
    return repo


@pytest.mark.parametrize("value", [
    None,
    {"Sweeps": None},
    {"Sweeps": {"pull_request": None}},
    {"Sweeps": {"pull_request": -3}},
    {"Sweeps": {"pull_request": "2"}},
    {"Sweeps": {"whole_on_gate": None}},
    {"Sweeps": {"whole_on_gate": "false"}},
    {"Sweeps": {"whole_on_gate": 0}},
    {"Sweeps": {"pull_request": 1, "whole_on_gate": True, "pull_requests": 2}},
    {"": {}},
    {"Sweeps\t": {}},
    {"Sweeps (1 of 2)": {}},
    {"Sweeps (sampled shard 1 of 2)": {}},
])
def test_out_of_range_settings_are_refused(tmp_path: Path, value: Any) -> None:
    repo = _repository(tmp_path, {"sampled_shards": value})
    with pytest.raises(workflow_config.ConfigError):
        workflow_config.load(repo)


def test_settings_survive_a_round_trip_through_the_written_config(tmp_path: Path) -> None:
    given = {"CI: sweeps": {"pull_request": 3, "whole_on_gate": False}, "fuzz": {}}
    repo = _repository(tmp_path, {"sampled_shards": given})
    values = workflow_config.as_dict(workflow_config.load(repo))
    (repo / "shipline.json").write_text(json.dumps({"sampled_shards": values["sampled_shards"]}))
    again = workflow_config.load(repo).sampled_shards
    assert again == {
        "CI: sweeps": workflow_config.ShardSampling(3, False),
        "fuzz": workflow_config.ShardSampling(1, True),
    }


def test_a_sample_larger_than_the_job_is_refused_on_every_event_it_would_sample(
    workflow: Workflow,
) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({
        "sampled_shards": {"sweeps": {"pull_request": 99999999999999999999}},
    }))
    done = _run(workflow, "--sampled-shards", "sweeps", "9", env={"GITHUB_EVENT_NAME": "pull_request"})
    assert done.returncode == 1
    assert "shards=" not in done.stdout


# Notes.


def test_notes_that_fail_halfway_print_nothing(workflow: Workflow) -> None:
    _tested_merge(workflow)
    done = _proof(workflow, "notes", "--whole", "server_tests",
                  "--shards", "CI: sweeps", "9", "[4]",
                  "--shards", "fuzz", "3", "[4]")
    assert done.returncode == 2
    assert done.stdout == ""


def test_a_whole_shard_list_in_any_order_keeps_the_suite_whole(workflow: Workflow) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({"checks": {"server_tests": "sweeps"}}))
    _tested_merge(workflow)
    done = _proof(workflow, "notes", "--whole", "server_tests",
                  "--shards", "sweeps", "4", "[3, 1, 4, 2]")
    assert done.returncode == 0, done.stderr
    assert annotations(done.stdout)[2:] == [
        {"title": "Server tests", "message": "whole"},
        {"title": "Shards tested", "message": "sweeps: shards 1, 2, 3, 4 of 4"},
    ]


def test_a_selected_suite_in_sampled_shards_stays_selected(workflow: Workflow) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({"checks": {"server_tests": "sweeps"}}))
    _tested_merge(workflow)
    done = _proof(workflow, "notes", "--selected", "server_tests", "3", "40", "files",
                  "--shards", "sweeps", "9", "[2]")
    assert done.returncode == 0, done.stderr
    assert annotations(done.stdout)[2:] == [
        {"title": "Server tests", "message": "selected: 3 of 40 files"},
        {"title": "Shards tested", "message": "sweeps: shard 2 of 9"},
    ]


def test_a_job_name_with_workflow_command_characters_round_trips(workflow: Workflow) -> None:
    _tested_merge(workflow)
    name = "CI: a,b%c::d"
    done = _proof(workflow, "notes", "--shards", name, "9", "[4]")
    assert done.returncode == 0, done.stderr
    assert len(done.stdout.splitlines()) == len(annotations(done.stdout))
    assert annotations(done.stdout)[-1] == {"title": "Shards tested", "message": f"{name}: shard 4 of 9"}


# The gate's proof.


def test_a_pull_request_source_names_its_own_shards_when_the_gate_ran_one_of_them(
    workflow: Workflow,
) -> None:
    # Not on the prefix-only path: the pull request's checks are its own run's only. With
    # whole_on_gate false the gate's dispatch samples too, and may pick a shard the pull
    # request also ran (two different jobs of two different runs, with the same name).
    done = _python(workflow, """
        import json
        import merge_gate as g
        g.api = lambda *args, **kwargs: []
        ok = {"status": "completed", "conclusion": "success"}
        pull = [{"id": 1, "name": "CI: what to run", **ok},
                {"id": 4, "name": "sweeps (sampled shard 4 of 9)", **ok},
                {"id": 7, "name": "sweeps (sampled shard 7 of 9)", **ok}]
        gate = [{"id": 101, "name": "CI: what to run", **ok},
                {"id": 107, "name": "sweeps (sampled shard 7 of 9)", **ok}]
        proof = p.receipt(g.squash_proof("a" * 40, "b" * 40, {
            "ci": ({"id": 20}, pull), "ci_suite": ({"id": 30}, gate),
        }))
        print(json.dumps([[source["run"], source.get("sampled")] for source in proof["sources"]]))
    """)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [
        [20, ["sweeps: shards 4, 7 of 9"]],
        [30, ["sweeps: shard 7 of 9"]],
    ]


def test_a_failed_sampled_shard_is_never_named_as_run(workflow: Workflow) -> None:
    done = _python(workflow, """
        import json
        import merge_gate as g
        g.api = lambda *args, **kwargs: []
        ok = {"status": "completed", "conclusion": "success"}
        pull = [{"id": 1, "name": "CI: what to run", **ok},
                {"id": 4, "name": "sweeps (sampled shard 4 of 9)", **ok},
                {"id": 5, "name": "sweeps (sampled shard 5 of 9)", "status": "completed",
                 "conclusion": "failure"}]
        proof = p.receipt(g.squash_proof("a" * 40, "b" * 40, {"ci": ({"id": 20}, pull)}))
        print(json.dumps(proof["sources"][0]))
    """)
    assert done.returncode == 0, done.stderr
    source = json.loads(done.stdout)
    assert source["sampled"] == ["sweeps: shard 4 of 9"]
    assert "sweeps" not in source["jobs"]


def test_main_receipt_never_proves_a_sampled_job_from_its_shards_alone(workflow: Workflow) -> None:
    # Every shard of nine passed as a sample (nine pull requests' worth): still not a whole run.
    done = _python(workflow, """
        import json
        import merge_gate as g
        ok = {"status": "completed", "conclusion": "success"}
        jobs = [{"name": "CI result", **ok}] + [
            {"name": f"CI: sweeps (sampled shard {n} of 9)", **ok} for n in range(1, 10)]
        print(json.dumps({job["name"]: job["conclusion"] for job in g._whole_unproven(jobs)}))
    """)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"CI result": "success", "CI: sweeps": "sampled"}


def test_inheritance_ignores_sampled_checks_even_when_every_shard_passed(workflow: Workflow) -> None:
    done = _python(workflow, """
        ok = {"status": "completed", "conclusion": "success"}
        parts = [{"name": f"CI: sweeps (sampled shard {n} of 3)", **ok} for n in (1, 2, 3)]
        parts += [{"name": f"CI: sweeps ({n} of 3)", **ok} for n in (1, 2, 3)]
        print(sorted(p.passed_jobs(parts)))
    """)
    assert done.returncode == 0, done.stderr
    assert done.stdout == "[]\n"


def test_the_example_config_loads_with_its_sampled_job(tmp_path: Path) -> None:
    example = json.loads((_SCRIPTS.parents[1] / "examples" / "shipline.json").read_text())
    repo = _repository(tmp_path, {"sampled_shards": example["sampled_shards"]})
    loaded = workflow_config.load(repo)
    assert loaded.sampled_shards == {"CI: sweeps": workflow_config.ShardSampling(1, True)}
    assert os.path.exists(_SCRIPTS / "sampled_shards.py")
