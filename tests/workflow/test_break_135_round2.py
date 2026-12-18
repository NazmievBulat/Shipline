"""Breaking tests for pull request 135, second round: sampled shards after the round-2 fixes.

They aim at what round 2 changed (the 256-shard bound in the planner, the notes and the gate;
a shard credited to its own run by job id) and at edges the first round left: a shard total at
the bound and one past it, a re-run attempt of a sampled shard, a sampled shard of another
workflow, a repository that forgot `--shards` in its notes, a missing config, a custom scratch
prefix, and the planner's hand-over of its outputs next to an earlier step's.

The stand-ins are those of tests/workflow/test_ci_proof.py and test_ci_tests_for_changes.py.
"""

import json

import pytest
from workflow_harness import Workflow
from workflow.test_ci_proof import _proof, _python, _tested_merge, annotations
from workflow.test_ci_tests_for_changes import _change, _run, _shard_plan

# The planner's bound, at it and one past it.


@pytest.mark.parametrize("event", ["pull_request", "push"])
@pytest.mark.parametrize("job", ["sweeps", "not configured"])
def test_a_total_of_256_plans_and_257_is_a_usage_error(
    workflow: Workflow, event: str, job: str,
) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({
        "sampled_shards": {"sweeps": {"pull_request": 2}},
    }))
    _change(workflow, "app.txt")
    env = {"GITHUB_EVENT_NAME": event, "GITHUB_REF": "refs/heads/main"}
    shards, sampled = _shard_plan(_run(workflow, "--sampled-shards", job, "256", env=env))
    if event == "pull_request" and job == "sweeps":
        assert len(shards) == 2 and sampled is True
        assert all(1 <= number <= 256 for number in shards)
    else:
        assert shards == list(range(1, 257)) and sampled is False
    done = _run(workflow, "--sampled-shards", job, "257", env=env)
    assert done.returncode == 2, done.stdout + done.stderr
    assert "shards=" not in done.stdout
    assert "Traceback" not in done.stderr


def test_a_sample_of_every_one_of_256_shards_is_a_whole_run(workflow: Workflow) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({
        "sampled_shards": {"sweeps": {"pull_request": 256}},
    }))
    _change(workflow, "app.txt")
    done = _run(workflow, "--sampled-shards", "sweeps", "256", env={"GITHUB_EVENT_NAME": "pull_request"})
    assert _shard_plan(done) == (list(range(1, 257)), False)


def test_a_sample_setting_past_the_bound_is_refused_by_name_not_a_traceback(
    workflow: Workflow,
) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({
        "sampled_shards": {"sweeps": {"pull_request": 257}},
    }))
    _change(workflow, "app.txt")
    for event in ("pull_request", "push"):
        done = _run(workflow, "--sampled-shards", "sweeps", "256", env={"GITHUB_EVENT_NAME": event})
        assert done.returncode == 1, done.stdout + done.stderr
        assert "shards=" not in done.stdout
        assert "Traceback" not in done.stderr
        assert "pull_request" in done.stderr


def test_the_plan_is_appended_after_an_earlier_steps_outputs(workflow: Workflow) -> None:
    # GITHUB_OUTPUT may already hold lines: the plan must add to them, never replace them.
    _change(workflow, "app.txt")
    output = workflow.root / "outputs"
    output.write_text("earlier=kept\n")
    done = _run(workflow, "--sampled-shards", "sweeps", "3", env={
        "GITHUB_EVENT_NAME": "push", "GITHUB_OUTPUT": str(output),
    })
    assert done.returncode == 0, done.stderr
    assert done.stdout == ""
    assert output.read_text() == "earlier=kept\nshards=[1, 2, 3]\nsampled=false\n"


# Missing settings and a custom scratch prefix.


@pytest.mark.parametrize("config", [None, {}, {"sampled_shards": {}}])
def test_without_any_sampled_setting_every_shard_runs_on_a_pull_request(
    workflow: Workflow, config: dict | None,
) -> None:
    path = workflow.repo / "shipline.json"
    if config is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(json.dumps(config))
    _change(workflow, "app.txt")
    done = _run(workflow, "--sampled-shards", "CI: sweeps", "9", env={"GITHUB_EVENT_NAME": "pull_request"})
    assert _shard_plan(done) == (list(range(1, 10)), False)


@pytest.mark.parametrize(("ref", "sampled"), [
    ("refs/heads/ship/batch/1f2e", True),
    # The default prefix is not the gate's once the repository names its own.
    ("refs/heads/workflow/merge-batch-1f2e", False),
    ("refs/heads/main", False),
])
def test_the_gate_dispatch_is_known_by_the_configured_scratch_prefix(
    workflow: Workflow, ref: str, sampled: bool,
) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({
        "merge": {"scratch_prefix": "ship/batch/"},
        "sampled_shards": {"sweeps": {"pull_request": 1, "whole_on_gate": False}},
    }))
    _change(workflow, "app.txt")
    done = _run(workflow, "--sampled-shards", "sweeps", "9", env={
        "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": ref,
    })
    shards, was_sampled = _shard_plan(done)
    assert was_sampled is sampled
    assert len(shards) == (1 if sampled else 9)


# Notes at the bound, and the suites a sample must never call whole.


def test_notes_take_256_shards_and_refuse_257(workflow: Workflow) -> None:
    _tested_merge(workflow)
    done = _proof(workflow, "notes", "--shards", "CI: sweeps", "256", "[256]")
    assert done.returncode == 0, done.stderr
    assert annotations(done.stdout)[-1] == {
        "title": "Shards tested", "message": "CI: sweeps: shard 256 of 256",
    }
    done = _proof(workflow, "notes", "--shards", "CI: sweeps", "257", "[1]")
    assert done.returncode == 2
    assert done.stdout == ""


@pytest.mark.parametrize(("suite", "job", "config"), [
    ("browser_suite", "playwright", {}),
    ("web_suite", "CI: web", {"checks": {"web": "CI: web"}}),
    ("server_tests", "CI: server", {"checks": {"server_tests": "CI: server"}}),
])
def test_a_partial_shard_plan_never_leaves_a_suite_whole(
    workflow: Workflow, suite: str, job: str, config: dict,
) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps(config))
    _tested_merge(workflow)
    done = _proof(workflow, "notes", "--whole", suite, "--shards", job, "4", "[2]")
    assert done.returncode == 0, done.stderr
    messages = [note["message"] for note in annotations(done.stdout)]
    assert "whole" not in messages
    assert "sampled: shard 2 of 4" in messages


# The gate's judgement of whole proof.


def test_the_gate_reads_a_downgraded_server_note_as_not_whole(workflow: Workflow) -> None:
    done = _python(workflow, """
        import merge_gate as g
        import merge_checks as m
        g.job_notes = lambda job: job.get("notes", [])
        def parts(message):
            return [{"name": g.CI_PLAN, "status": "completed", "conclusion": "success",
                     "notes": [{"title": g.NOTES.server_tests, "message": message}]}]
        print(m.server_tests_selected(parts("sampled: shard 4 of 9")),
              m.server_tests_selected(parts("whole")))
    """)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["True", "False"]


def test_a_sampled_server_suite_is_never_whole_even_when_its_notes_say_whole(
    workflow: Workflow,
) -> None:
    # A repository that forgot `--shards` in its notes call still says "whole": the gate must
    # look at the completed jobs and find no whole server check among them.
    done = _python(workflow, """
        import merge_gate as g
        import merge_checks as m
        g.job_notes = lambda job: job.get("notes", [])
        head = "c" * 40
        ok = {"status": "completed", "conclusion": "success"}
        server = g.CONFIG.checks.server_tests
        plan = {"name": g.CI_PLAN, **ok, "notes": [
            {"title": g.NOTES.merge_tested, "message": head},
            {"title": g.NOTES.server_tests, "message": "whole"}]}
        run = {"id": 5, "status": "completed", "conclusion": "success", "head_sha": head}
        result = {"name": g.CI_RESULT, **ok}
        sampled = [plan, result, {"name": f"{server} (sampled shard 2 of 4)", **ok}]
        whole = [plan, result] + [{"name": f"{server} ({n} of 4)", **ok} for n in range(1, 5)]
        print(m.whole_server_tests(run, sampled, head), m.whole_server_tests(run, whole, head))
    """)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["False", "True"]


# The gate's proof after round 2: a shard credited to its own run by job id.


def _sources(workflow: Workflow, evidence: str) -> list[list]:
    done = _python(workflow, f"""
        import json
        import merge_gate as g
        g.api = lambda *args, **kwargs: []
        ok = {{"status": "completed", "conclusion": "success"}}
        bad = {{"status": "completed", "conclusion": "failure"}}
        plan = {{"name": g.CI_PLAN, **ok}}
        evidence = {" ".join(evidence.split())}
        proof = p.receipt(g.squash_proof("a" * 40, "b" * 40, evidence))
        print(json.dumps([[s["workflow"], s["run"], s.get("sampled"), s["jobs"]]
                          for s in proof["sources"]]))
    """)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_the_same_shard_in_two_runs_is_named_by_both(workflow: Workflow) -> None:
    sources = _sources(workflow, """{
        "ci": ({"id": 20}, [{"id": 10, **plan}, {"id": 4, "name": "sweeps (sampled shard 4 of 9)", **ok}]),
        "ci_suite": ({"id": 30}, [{"id": 110, **plan}, {"id": 104, "name": "sweeps (sampled shard 4 of 9)", **ok}]),
    }""")
    assert [source[:3] for source in sources] == [
        ["ci", 20, ["sweeps: shard 4 of 9"]],
        ["ci", 30, ["sweeps: shard 4 of 9"]],
    ]


def test_a_job_shared_by_id_is_credited_to_the_gate_run_only(workflow: Workflow) -> None:
    # The prefix-only path joins the gate's very jobs to the pull request's: one job, one run.
    # An id of 0 is still an id.
    sources = _sources(workflow, """{
        "ci": ({"id": 20}, [{"id": 10, **plan}, {"id": 4, "name": "sweeps (sampled shard 4 of 9)", **ok},
                            {"id": 0, "name": "sweeps (sampled shard 7 of 9)", **ok}]),
        "ci_suite": ({"id": 30}, [{"id": 110, **plan}, {"id": 0, "name": "sweeps (sampled shard 7 of 9)", **ok}]),
    }""")
    assert [source[:3] for source in sources] == [
        ["ci", 20, ["sweeps: shard 4 of 9"]],
        ["ci", 30, ["sweeps: shard 7 of 9"]],
    ]


def test_a_shard_that_failed_then_passed_on_a_partial_rerun_is_named_once(
    workflow: Workflow,
) -> None:
    # A re-run of failed jobs keeps the planner's shards: the job list can hold both attempts.
    sources = _sources(workflow, """{
        "ci": ({"id": 20}, [{"id": 10, **plan}, {"id": 4, "name": "sweeps (sampled shard 4 of 9)", **bad},
                            {"id": 44, "name": "sweeps (sampled shard 4 of 9)", **ok}]),
    }""")
    assert sources[0][:3] == ["ci", 20, ["sweeps: shard 4 of 9"]]
    assert not any("sweeps" in job for job in sources[0][3])


def test_a_sampled_shard_of_another_workflow_is_credited_to_that_workflow(
    workflow: Workflow,
) -> None:
    sources = _sources(workflow, """{
        "ci": ({"id": 20}, [{"id": 10, **plan}, {"id": 1, "name": "CI: lint", **ok}]),
        "e2e": ({"id": 40}, [{"id": 2, "name": "playwright (sampled shard 2 of 4)", **ok}]),
    }""")
    assert [source[:3] for source in sources] == [
        ["ci", 20, None],
        ["e2e", 40, ["playwright: shard 2 of 4"]],
    ]
    assert all("playwright" not in source[3] for source in sources)


def test_shards_of_two_jobs_with_different_totals_are_named_apart(workflow: Workflow) -> None:
    # No matrix holds 257 jobs: the gate's receipt refuses to believe such a name
    # (`MOST_SHARDS`), so its proof must not name it as a shard that ran either.
    sources = _sources(workflow, """{
        "ci": ({"id": 20}, [{"id": 10, **plan}, {"id": 1, "name": "sweeps (sampled shard 4 of 9)", **ok},
                            {"id": 2, "name": "fuzz (sampled shard 256 of 256)", **ok},
                            {"id": 3, "name": "fuzz (sampled shard 257 of 257)", **ok}]),
    }""")
    assert sources[0][2] == ["fuzz: shard 256 of 256", "sweeps: shard 4 of 9"]


# Main's receipt at the bound.


def test_main_receipt_at_and_past_the_bound_keeps_the_job_unproven(workflow: Workflow) -> None:
    done = _python(workflow, """
        import json
        import merge_gate as g
        ok = {"status": "completed", "conclusion": "success"}
        jobs = [{"name": "CI result", **ok},
                {"name": "CI: sweeps (sampled shard 256 of 256)", **ok},
                {"name": "CI: fuzz (sampled shard 3 of 257)", **ok}]
        print(json.dumps({job["name"]: job["conclusion"] for job in g._whole_unproven(jobs)}))
    """)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {
        "CI result": "success", "CI: fuzz": "sampled", "CI: sweeps": "sampled",
    }

