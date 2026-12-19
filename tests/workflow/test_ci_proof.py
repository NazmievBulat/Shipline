"""`ci_proof.py` writes the notes the merge gate reads from a CI run, runs a repository's own test
command, and reads the `Workflow-Proof` line of a squash on main the way the gate writes it."""

import base64
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import textwrap
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from workflow_harness import Workflow
from workflow.test_workflow_commands import _ended, _pid, _TESTS

_API = "repos/example-org/example-app"
_NOTICE = re.compile(r"::notice title=([^:]*)::(.*)")


def annotations(printed: str) -> list[dict[str, str]]:
    """The annotations GitHub makes of the notices a job printed, as its API lists them."""
    found = []
    for line in printed.splitlines():
        if notice := _NOTICE.fullmatch(line):
            title, message = (urllib.parse.unquote(part) for part in notice.groups())
            found.append({"title": title, "message": message})
    return found


def _proof(
    workflow: Workflow, *args: str, cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(workflow.script.parent / "ci_proof.py"), *args],
        cwd=cwd or workflow.repo,
        env={**workflow.env, **(env or {})},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _python(workflow: Workflow, code: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Runs `code` with `ci_proof` imported as `p` and the gate as `g`."""
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import ci_proof as p\n"
            + textwrap.dedent(code),
            str(workflow.script.parent),
            *args,
        ],
        cwd=workflow.repo,
        env=workflow.env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _tested_merge(workflow: Workflow) -> tuple[str, str, str]:
    """A pull request's branch and GitHub's merge of it with main, checked out as CI checks it
    out; the merge, its tree and the branch's head."""
    workflow.git("checkout", "--quiet", "-b", "ticket/seven")
    (workflow.repo / "app.txt").write_text("changed\n")
    workflow.git("add", "app.txt")
    workflow.git("commit", "--quiet", "-m", "feat: seven")
    head = workflow.git("rev-parse", "HEAD")
    workflow.git("checkout", "--quiet", "main")
    workflow.git("commit", "--quiet", "--allow-empty", "-m", "fix: main moved")
    workflow.git("merge", "--quiet", "--no-ff", "-m", "Merge seven into main", head)
    merge = workflow.git("rev-parse", "HEAD")
    workflow.git("checkout", "--quiet", "--detach", merge)
    return merge, workflow.git("rev-parse", "HEAD^{tree}"), head


@pytest.mark.parametrize("group", ["images", "browser_whole", "server_whole"])
@pytest.mark.parametrize("event", ["pull_request", "workflow_dispatch", "push"])
@pytest.mark.parametrize("configured", [False, True])
def test_prefix_only_output_defers_only_configured_needed_pr_groups(
    workflow: Workflow, group: str, event: str, configured: bool,
) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({
        "checks": {"prefix_only": [group] if configured else []}
    }))
    output = workflow.root / "outputs"
    done = _proof(workflow, "prefix-only", "--needed", group,
                  env={"GITHUB_EVENT_NAME": event, "GITHUB_OUTPUT": str(output)})
    assert done.returncode == 0, done.stderr
    expected = [group] if configured and event == "pull_request" else []
    assert json.loads(output.read_text().split("=", 1)[1]) == expected
    assert annotations(done.stdout) == [{"title": "Prefix-only groups", "message": json.dumps(expected)}]


def test_a_group_no_path_filter_needs_is_not_deferred(workflow: Workflow) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({
        "checks": {"prefix_only": ["images", "browser_whole", "server_whole"]}
    }))
    done = _proof(workflow, "prefix-only", env={"GITHUB_EVENT_NAME": "pull_request"})
    assert done.returncode == 0, done.stderr
    assert annotations(done.stdout) == [{"title": "Prefix-only groups", "message": "[]"}]


def test_a_whole_run_notes_its_tested_merge_its_files_and_whole_suites(
    workflow: Workflow,
) -> None:
    merge, tree, _ = _tested_merge(workflow)

    done = _proof(workflow, "notes", "--whole", "server_tests", "--whole", "web_suite")

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        f"::notice title=Merge tested::{merge}",
        f"::notice title=Files tested::{tree}",
        "::notice title=Server tests::whole",
        "::notice title=Web suite::whole",
    ]


def test_a_selected_run_notes_how_many_of_its_suite_ran(workflow: Workflow) -> None:
    _tested_merge(workflow)

    done = _proof(workflow, "notes", "--selected", "server_tests", "3", "40", "files")

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[2:] == ["::notice title=Server tests::selected: 3 of 40 files"]


@pytest.mark.parametrize(("numbers", "detail", "whole"), [
    ([4], "shard 4 of 9", False),
    ([1, 4, 9], "shards 1, 4, 9 of 9", False),
    (list(range(1, 10)), "shards 1, 2, 3, 4, 5, 6, 7, 8, 9 of 9", True),
])
def test_shard_notes_and_job_names_do_not_give_the_gate_false_whole_proof(
    workflow: Workflow, numbers: list[int], detail: str, whole: bool,
) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({"checks": {"server_tests": "sweeps"}}))
    merge, _, _ = _tested_merge(workflow)
    written = _proof(workflow, "notes", "--whole", "server_tests",
                     "--shards", "sweeps", "9", json.dumps(numbers))

    assert written.returncode == 0, written.stderr
    notes = annotations(written.stdout)
    assert notes[2:] == [
        {"title": "Server tests", "message": "whole" if whole else f"sampled: {detail}"},
        {"title": "Shards tested", "message": f"sweeps: {detail}"},
    ]
    done = _python(workflow, """
        import json
        import merge_gate as g
        merge, notes, numbers, whole = json.loads(sys.argv[2])
        g.api = lambda *args, **kwargs: notes
        ok = {"status": "completed", "conclusion": "success"}
        label = "" if whole else "sampled shard "
        raw = [{"id": 1, "name": "CI: what to run", **ok},
               {"id": 2, "name": "CI result", **ok},
               *({"id": 10 + number, "name": f"sweeps ({label}{number} of 9)", **ok}
                 for number in numbers)]
        run = {"id": 20, **ok}
        parts = g.checks(raw)
        receipt = p.receipt(g.squash_proof("a" * 40, "b" * 40, {"ci": (run, parts)}))
        print(json.dumps([g.verdict(run, parts)[0], g.server_tests_selected(parts),
                          g.whole_server_tests(run, parts, merge), receipt["sources"][0]["jobs"],
                          receipt["sources"][0].get("sampled")]))
    """, json.dumps([merge, notes, numbers, whole]))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [
        "green", not whole, whole, ["CI result", "CI: what to run"] + (["sweeps"] if whole else []),
        None if whole else [f"sweeps: {detail}"],
    ]


@pytest.mark.parametrize(("names", "selected"), [
    (["sweeps (sampled shard 4 of 9)"], True),
    ([f"sweeps ({number} of 9)" for number in range(1, 10)], False),
    ([*(f"sweeps ({number} of 9)" for number in range(1, 10)), "fuzz (sampled shard 2 of 3)"], False),
])
def test_a_sampled_server_check_needs_the_whole_suite_even_when_its_notes_say_whole(
    workflow: Workflow, names: list[str], selected: bool,
) -> None:
    # A planner that leaves out `--shards` still notes the server suite whole.
    (workflow.repo / "shipline.json").write_text(json.dumps({"checks": {"server_tests": "sweeps"}}))
    _tested_merge(workflow)
    written = _proof(workflow, "notes", "--whole", "server_tests")
    assert written.returncode == 0, written.stderr
    done = _python(workflow, """
        import json
        import merge_gate as g
        notes, names = json.loads(sys.argv[2])
        g.api = lambda *args, **kwargs: notes
        ok = {"status": "completed", "conclusion": "success"}
        raw = [{"id": 1, "name": "CI: what to run", **ok},
               *({"id": 10 + index, "name": name, **ok} for index, name in enumerate(names))]
        print(json.dumps(g.server_tests_selected(g.checks(raw))))
    """, json.dumps([annotations(written.stdout), names]))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) is selected


def test_main_receipt_holds_a_sampled_check_unproven_as_main_names_it(workflow: Workflow) -> None:
    done = _python(workflow, """
        import json
        import merge_gate as g
        ok = {"status": "completed", "conclusion": "success"}
        print(json.dumps([[job["name"], job["conclusion"]] for job in g._whole_unproven([
            {"name": "CI result", **ok},
            {"name": "CI: sweeps (sampled shard 4 of 9)", **ok},
            {"name": "CI: sweeps (sampled shard 7 of 9)", **ok},
            {"name": "fuzz (sampled shard 2 of 3)", **ok},
            {"name": "CI: huge (sampled shard 1 of 999999999)", **ok},
            {"name": "CI: empty (sampled shard 1 of 0)", **ok},
            {"name": "CI: past (sampled shard 5 of 3)", **ok},
            {"name": "CI: long (sampled shard " + "9" * 5000 + " of 9)", **ok},
        ])]))
    """)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [
        ["CI result", "success"],
        ["CI: huge", "sampled"],
        ["CI: empty", "sampled"],
        ["CI: past", "sampled"],
        ["CI: long", "sampled"],
        ["CI: sweeps", "sampled"],
        ["fuzz (1 of 3)", "sampled"],
        ["fuzz (2 of 3)", "sampled"],
        ["fuzz (3 of 3)", "sampled"],
    ]


def test_a_whole_run_on_the_tree_keeps_its_proof_over_a_sample(workflow: Workflow) -> None:
    done = _python(workflow, """
        import json
        import merge_gate as g
        ok = {"status": "completed", "conclusion": "success"}
        print(json.dumps([[job["name"], job["conclusion"]] for job in g._whole_unproven([
            {"name": "CI: sweeps (sampled shard 4 of 9)", **ok},
            {"name": "CI: sweeps", **ok},
        ])]))
    """)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [["CI: sweeps", "success"]]


def test_main_runs_a_configured_sampled_job_itself_after_a_whole_gate_run(
    workflow: Workflow,
) -> None:
    # Main's own CI plans every shard of a configured job, so its receipt never inherits it.
    (workflow.repo / "shipline.json").write_text(
        json.dumps({"sampled_shards": {"CI: sweeps": {}, "fuzz": {}}})
    )
    done = _python(workflow, """
        import json
        import merge_gate as g
        ok = {"status": "completed", "conclusion": "success"}
        print(json.dumps([[job["name"], job["conclusion"]] for job in g._whole_unproven([
            {"name": "CI result", **ok},
            {"name": "CI: sweeps", **ok},
            {"name": "fuzz (1 of 2)", **ok},
        ])]))
    """)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [
        ["CI result", "success"], ["CI: sweeps", "sampled"], ["fuzz (1 of 2)", "sampled"],
    ]


def test_each_proof_source_names_only_the_shards_of_its_own_run(workflow: Workflow) -> None:
    # On the prefix-only path the pull request's checks also carry the gate run's checks.
    done = _python(workflow, """
        import json
        import merge_gate as g
        g.api = lambda *args, **kwargs: []
        ok = {"status": "completed", "conclusion": "success"}
        plan = {"id": 1, "name": "CI: what to run", **ok}
        gate = [plan, {"id": 7, "name": "sweeps (sampled shard 7 of 9)", **ok}]
        pull = [*gate, {"id": 4, "name": "sweeps (sampled shard 4 of 9)", **ok}]
        proof = p.receipt(g.squash_proof("a" * 40, "b" * 40, {
            "ci": ({"id": 20}, pull), "ci_suite": ({"id": 30}, gate),
        }))
        print(json.dumps([source["sampled"] for source in proof["sources"]]))
    """)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [["sweeps: shard 4 of 9"], ["sweeps: shard 7 of 9"]]


def test_a_source_keeps_its_own_shard_that_the_gate_also_sampled(workflow: Workflow) -> None:
    # Off the prefix-only path the pull request's checks are its own run's only. A sampling gate
    # run may pick a shard the pull request also ran: two jobs of two runs, with one name.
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
        print(json.dumps([source["sampled"] for source in proof["sources"]]))
    """)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [["sweeps: shards 4, 7 of 9"], ["sweeps: shard 7 of 9"]]


def test_the_proof_never_lists_a_sampled_check_as_a_job(workflow: Workflow) -> None:
    # A repository's own `run_proof` may not know the sampled suffix.
    done = _python(workflow, """
        import json
        import merge_gate as g
        g.passed_jobs = lambda parts: {job["name"] for job in parts}
        g.api = lambda *args, **kwargs: []
        ok = {"status": "completed", "conclusion": "success"}
        parts = [{"id": 1, "name": "CI: what to run", **ok}, {"id": 2, "name": "CI result", **ok},
                 {"id": 3, "name": "sweeps (sampled shard 4 of 9)", **ok}]
        source = p.receipt(g.squash_proof("a" * 40, "b" * 40, {"ci": ({"id": 20}, parts)}))
        print(json.dumps(source["sources"][0]))
    """)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {
        "workflow": "ci", "run": 20, "jobs": ["CI result", "CI: what to run"],
        "sampled": ["sweeps: shard 4 of 9"],
    }


def test_the_proof_names_only_shards_a_matrix_can_hold(workflow: Workflow) -> None:
    # The same bound as main's receipt: no matrix holds more than 256 jobs.
    done = _python(workflow, """
        import json
        import merge_gate as g
        g.api = lambda *args, **kwargs: []
        ok = {"status": "completed", "conclusion": "success"}
        parts = [{"id": 1, "name": "CI: what to run", **ok}, {"id": 8, "name": "CI result", **ok},
                 {"id": 2, "name": "sweeps (sampled shard 4 of 9)", **ok},
                 {"id": 3, "name": "fuzz (sampled shard 256 of 256)", **ok},
                 {"id": 4, "name": "huge (sampled shard 257 of 257)", **ok},
                 {"id": 5, "name": "empty (sampled shard 1 of 0)", **ok},
                 {"id": 6, "name": "zero (sampled shard 0 of 9)", **ok},
                 {"id": 7, "name": "past (sampled shard 5 of 3)", **ok},
                 {"id": 9, "name": "long (sampled shard 1 of " + "9" * 5000 + ")", **ok}]
        source = p.receipt(g.squash_proof("a" * 40, "b" * 40, {"ci": ({"id": 20}, parts)}))
        print(json.dumps(source["sources"][0]))
    """)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {
        "workflow": "ci", "run": 20, "jobs": ["CI result", "CI: what to run"],
        "sampled": ["fuzz: shard 256 of 256", "sweeps: shard 4 of 9"],
    }


@pytest.mark.parametrize("numbers",["[]", "[4, 4]", "[0]", "[10]", "[true]", "[4.0]", '"4"', "1,4"])
def test_invalid_shard_notes_do_not_emit_a_proof(workflow: Workflow, numbers: str) -> None:
    done = _proof(workflow, "notes", "--whole", "server_tests", "--shards", "sweeps", "9", numbers)

    assert done.returncode == 2
    assert done.stdout == ""
    assert "distinct shard numbers" in done.stderr


@pytest.mark.parametrize("total", ["0", "257", "999999999999"])
def test_shard_notes_refuse_a_total_beyond_a_matrix(workflow: Workflow, total: str) -> None:
    done = _proof(workflow, "notes", "--whole", "server_tests", "--shards", "sweeps", total, "[1]")

    assert done.returncode == 2
    assert done.stdout == ""
    assert "--shards needs a total from 1 to 256" in done.stderr


def test_a_skipped_suite_is_noted_as_none(workflow: Workflow) -> None:
    _tested_merge(workflow)

    done = _proof(workflow, "notes", "--whole", "server_tests", "--none", "browser_suite")

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[2:] == [
        "::notice title=Server tests::whole",
        "::notice title=Browser suite::none",
    ]


def test_the_notes_carry_the_titles_the_config_names(workflow: Workflow) -> None:
    (workflow.repo / "shipline.json").write_text(
        json.dumps({"annotations": {"merge_tested": "Merge: built, here", "server_tests": "Suite"}})
    )
    merge, _, _ = _tested_merge(workflow)

    done = _proof(workflow, "notes", "--whole", "server_tests")

    assert done.returncode == 0, done.stderr
    # A title is a property of the workflow command: its `:` and `,` are written escaped.
    assert done.stdout.splitlines()[0] == f"::notice title=Merge%3A built%2C here::{merge}"
    assert done.stdout.splitlines()[2] == "::notice title=Suite::whole"


@pytest.mark.parametrize(
    "args",
    [
        ["--whole", "unit_tests"],
        ["--whole", "server_tests", "--none", "server_tests"],
        ["--selected", "server_tests", "41", "40", "files"],
        ["--selected", "server_tests", "three", "40", "files"],
        ["--selected", "server_tests", "²", "40", "files"],
        ["--selected", "server_tests", "3", "40", ""],
        ["--selected", "server_tests", "3", "40", "files\n::error::forged"],
    ],
)
def test_a_note_that_cannot_be_read_back_is_refused(workflow: Workflow, args: list[str]) -> None:
    _tested_merge(workflow)

    done = _proof(workflow, "notes", *args)

    assert done.returncode == 2
    assert done.stdout == ""
    assert "usage: ci_proof.py notes" in done.stderr


def test_the_gate_reads_the_notes_as_written(workflow: Workflow) -> None:
    """What the gate takes from a planner's annotations, once GitHub holds the notes."""
    merge, tree, head = _tested_merge(workflow)
    written = _proof(workflow, "notes", "--whole", "server_tests", "--whole", "browser_suite")
    notes = annotations(written.stdout)

    done = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            textwrap.dedent(
                """\
                import json, sys
                sys.path.insert(0, sys.argv[1])
                import merge_gate as g
                notes, merge, head, tree = json.loads(sys.argv[2])
                base = "b" * 40
                g.api = lambda path, key=None, **given: (
                    {"parents": [{"sha": base}, {"sha": head}]} if path.endswith(merge) else notes
                )
                run = {"id": 5, "status": "completed", "conclusion": "success"}
                done = {"status": "completed", "conclusion": "success"}
                ci = [{"id": 1, "name": "CI: what to run", **done},
                      {"id": 2, "name": "CI result", **done},
                      {"id": 3, "name": "CI: server tests", **done}]
                e2e = [{"id": 4, "name": "E2E: what to run", **done},
                       {"id": 6, "name": "playwright", **done}]
                print(json.dumps([g.tested_merge(ci, base, head),
                                  g.whole_server_tests(run, ci, merge),
                                  g.whole_suite(run, e2e, tree), g.server_tests_selected(ci)]))
                """
            ),
            str(workflow.script.parent),
            json.dumps([notes, merge, head, tree]),
        ],
        cwd=workflow.repo,
        env=workflow.env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert json.loads(done.stdout) == [merge, True, True, False], done.stderr


@pytest.mark.parametrize(
    ("shards", "whole"), [
        (list(range(1, 9)), True),
        (list(range(1, 8)), False),
        ([*range(1, 9), 8], False),
    ]
)
def test_the_gate_takes_server_tests_in_parts_as_ci_proof_does(
    workflow: Workflow, shards: list[int], whole: bool
) -> None:
    """Shipline's own CI runs `CI: server tests (N of 8)`: the gate's whole-suite proof takes
    the parts as the one job, as `passed_jobs` does, and only when each part ran once."""
    done = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            textwrap.dedent(
                """\
                import json, sys
                sys.path.insert(0, sys.argv[1])
                import merge_gate as g
                import ci_proof as p
                merge, shards = sys.argv[2], json.loads(sys.argv[3])
                notes = [{"title": "Merge tested", "message": merge},
                         {"title": "Server tests", "message": "whole"}]
                g.api = lambda path, key=None, **given: notes
                ok = {"status": "completed", "conclusion": "success"}
                parts = [{"id": 1, "name": "CI: what to run", **ok},
                         *({"id": 10 + n, "name": f"CI: server tests ({n} of 8)", **ok}
                           for n in shards),
                         {"id": 2, "name": "CI result", **ok}]
                print(json.dumps(["CI: server tests" in p.passed_jobs(parts),
                                  g.whole_server_tests({"id": 5, **ok}, parts, merge)]))
                """
            ),
            str(workflow.script.parent),
            _MERGE,
            json.dumps(shards),
        ],
        cwd=workflow.repo,
        env=workflow.env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert json.loads(done.stdout) == [whole, whole], done.stderr


def test_a_whole_suites_request_is_its_own_line(workflow: Workflow) -> None:
    done = _python(
        workflow,
        """
        print([p.whole_requested(message) for message in (
            "chore: test against current main\\n\\nWorkflow-Whole-Suites: true\\n",
            "chore: test against current main\\n\\nWorkflow-Whole-Suites: true, please\\n",
            "chore: test against current main\\n",
        )])
        """,
    )

    assert done.stdout == "[True, False, False]\n", done.stderr


def test_a_job_in_parts_passed_once_every_part_passed(workflow: Workflow) -> None:
    done = _python(
        workflow,
        """
        ok = {"status": "completed", "conclusion": "success"}
        parts = [
            {"name": "CI: server tests (1 of 2)", **ok},
            {"name": "CI: server tests (2 of 2)", **ok},
            {"name": "CI: web (1 of 2)", **ok},
            {"name": "CI: lint", "status": "completed", "conclusion": "skipped"},
            {"name": "CI: audit", "status": "completed", "conclusion": "failure"},
            {"name": "CI result", **ok},
        ]
        print(sorted(p.passed_jobs(parts)))
        """,
    )

    assert done.stdout == "['CI result', 'CI: server tests']\n", done.stderr


def test_only_explicitly_sampled_check_names_are_excluded_from_proof(workflow: Workflow) -> None:
    done = _python(workflow, """
        ok = {"status": "completed", "conclusion": "success"}
        parts = [{"name": "sweeps (sampled shard 1 of 2)", **ok},
                 {"name": "other tests (shard 1 of 2)", **ok}]
        print(sorted(p.passed_jobs(parts)))
    """)

    assert done.stdout == "['other tests (shard 1 of 2)']\n", done.stderr


# What GitHub holds for a squash on main and the runs its proof names: the pull request's CI
# run 20 on its head, whose planner (job 21) noted the merge it tested, and E2E run 30, whose
# planner (job 31) noted its files.
_BASE, _HEAD, _TREE, _SQUASH, _MERGE = "a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40


def _github(proof: str) -> dict[str, Any]:
    done = {"status": "completed", "conclusion": "success"}
    run = {"head_sha": _HEAD, "head_repository": {"full_name": "example-org/example-app"}, **done}
    return {
        f"{_API}/git/commits/{_SQUASH}": {
            "message": f"feat: seven (#7)\n\n* feat: seven\n\n{proof}\n",
            "tree": {"sha": _TREE},
            "parents": [{"sha": _BASE}],
        },
        f"{_API}/actions/runs/20": {"id": 20, "path": ".github/workflows/ci.yml", **run},
        f"{_API}/actions/runs/20/jobs?per_page=100": {
            "jobs": [
                {"id": 21, "name": "CI: what to run", **done},
                {"id": 22, "name": "CI: server tests (1 of 2)", **done},
                {"id": 23, "name": "CI: server tests (2 of 2)", **done},
                {"id": 24, "name": "CI: web", **done},
                {"id": 25, "name": "CI: lint", "status": "completed", "conclusion": "failure"},
                {"id": 26, "name": "CI result", **done},
            ]
        },
        f"{_API}/check-runs/21/annotations?per_page=100": [
            {"title": "Merge tested", "message": _MERGE},
            {"title": "Server tests", "message": "whole"},
            {"title": "Web suite", "message": "whole"},
        ],
        f"{_API}/git/commits/{_MERGE}": {
            "tree": {"sha": _TREE},
            "parents": [{"sha": "9" * 40}, {"sha": _HEAD}],
        },
        f"{_API}/actions/runs/30": {"id": 30, "path": ".github/workflows/e2e.yml", **run},
        f"{_API}/actions/runs/30/jobs?per_page=100": {
            "jobs": [
                {"id": 31, "name": "E2E: what to run", **done},
                {"id": 32, "name": "playwright", **done},
            ]
        },
        f"{_API}/check-runs/31/annotations?per_page=100": [
            {"title": "Files tested", "message": _TREE},
            {"title": "Browser suite", "message": "whole"},
        ],
    }


def _receipt(**changed: Any) -> str:
    proof = {
        "base": _BASE,
        "tree": _TREE,
        "sources": [
            {"workflow": "ci", "run": 20, "jobs": ["CI result", "CI: server tests", "CI: web"]},
            {"workflow": "e2e", "run": 30, "jobs": ["E2E: what to run", "playwright"]},
        ],
        **changed,
    }
    return "Workflow-Proof: " + json.dumps(proof, separators=(",", ":"))


def _inherited(workflow: Workflow, github: dict[str, Any], name: str = "ci") -> dict[str, int]:
    done = _python(
        workflow,
        """
        import json
        github = json.loads(sys.argv[2])
        def read(path, key=None):
            reply = github[path]
            if reply is None:
                raise p.Unreadable(path)
            return reply[key] if key else reply
        print(json.dumps(p.inherited(sys.argv[3], sys.argv[4], read)))
        """,
        json.dumps(github),
        _SQUASH,
        name,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_proof_on_the_identical_tree_lets_main_inherit_the_jobs_that_passed(
    workflow: Workflow,
) -> None:
    github = _github(_receipt())

    assert _inherited(workflow, github) == {"CI result": 20, "CI: server tests": 20, "CI: web": 20}
    assert _inherited(workflow, github, "e2e") == {"E2E: what to run": 30, "playwright": 30}


@pytest.mark.parametrize("invalid", [None, "missing", "duplicate", "failure", "cancelled", "skipped"])
def test_main_inherits_eight_server_shards_only_when_each_passed_once(
    workflow: Workflow, invalid: str | None,
) -> None:
    github = _github(_receipt())
    jobs = github[f"{_API}/actions/runs/20/jobs?per_page=100"]["jobs"]
    jobs[:] = [job for job in jobs if not job["name"].startswith("CI: server tests (")]
    shards = [
        {"id": 100 + n, "name": f"CI: server tests ({n} of 8)",
         "status": "completed", "conclusion": "success"}
        for n in range(1, 9)
    ]
    if invalid == "missing":
        shards.pop()
    elif invalid == "duplicate":
        shards.append({**shards[-1], "id": 200})
    elif invalid is not None:
        shards[-1]["conclusion"] = invalid
    jobs.extend(shards)

    inherited = _inherited(workflow, github)

    assert ("CI: server tests" in inherited) == (invalid is None)
    assert inherited["CI result"] == 20
    assert inherited["CI: web"] == 20


@pytest.mark.parametrize("suite,key,name", [
    ("Server tests", "server_tests", "X"), ("Web suite", "web", "Web tests"),
])
@pytest.mark.parametrize("note", ["whole", "selected: 1 of 3 files", "none", None])
def test_renamed_jobs_are_inherited_only_when_their_whole_suite_is_proven(
    workflow: Workflow, suite: str, key: str, name: str, note: str | None,
) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({"checks": {key: name}}))
    github = _github(_receipt(sources=[{"workflow": "ci", "run": 20, "jobs": [name]}]))
    ok = {"status": "completed", "conclusion": "success"}
    github[f"{_API}/actions/runs/20/jobs?per_page=100"]["jobs"] = [
        {"id": 21, "name": "CI: what to run", **ok},
        *({"id": 30 + n, "name": f"{name} ({n} of 3)", **ok} for n in (1, 2, 3)),
    ]
    notes = [{"title": "Merge tested", "message": _MERGE}]
    if note is not None:
        notes.append({"title": suite, "message": note})
    github[f"{_API}/check-runs/21/annotations?per_page=100"] = notes

    assert _inherited(workflow, github) == ({name: 20} if note == "whole" else {})


@pytest.mark.parametrize("whole", [True, False])
def test_the_gate_records_a_renamed_web_job_only_with_whole_suite_notes(
    workflow: Workflow, whole: bool,
) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({"checks": {"web": "Web tests"}}))
    done = _python(workflow, """
        import merge_gate as g
        g.api = lambda *args, **kwargs: (
            [{"title": "Web suite", "message": "whole"}] if sys.argv[2] == "True" else []
        )
        ok = {"status": "completed", "conclusion": "success"}
        parts = [{"id": 1, "name": "CI: what to run", **ok},
                 {"id": 2, "name": "Web tests", **ok}]
        print(g.squash_proof("a" * 40, "b" * 40, {"ci": ({"id": 20}, parts)}))
    """, str(whole))
    assert done.returncode == 0, done.stderr
    proof = json.loads(done.stdout.removeprefix("Workflow-Proof: "))
    assert ("Web tests" in proof["sources"][0]["jobs"]) == whole


def test_main_runs_a_configured_sampled_job_even_with_full_gate_proof(workflow: Workflow) -> None:
    name = "CI: sweeps"
    (workflow.repo / "shipline.json").write_text(json.dumps({"sampled_shards": {name: {}}}))
    github = _github(_receipt(sources=[{"workflow": "ci", "run": 20, "jobs": [name, "CI result"]}]))
    ok = {"status": "completed", "conclusion": "success"}
    github[f"{_API}/actions/runs/20/jobs?per_page=100"]["jobs"].extend(
        {"id": 30 + number, "name": f"{name} ({number} of 3)", **ok} for number in (1, 2, 3)
    )

    assert _inherited(workflow, github) == {"CI result": 20}


@pytest.mark.parametrize("invalid", [None, "tree", "failed", "fork", "missing part", "carried planner"])
def test_main_inherits_image_parts_only_from_valid_scratch_proof(
    workflow: Workflow, invalid: str | None,
) -> None:
    (workflow.repo / "shipline.json").write_text(json.dumps({"checks": {"prefix_only": ["images"]}}))
    github = _github(_receipt(sources=[{
        "workflow": "images", "run": 40, "jobs": ["Docker images: browser tests"]
    }]))
    ok = {"status": "completed", "conclusion": "success"}
    github[f"{_API}/actions/runs/40"] = {
        "id": 40, "event": "workflow_dispatch", "head_sha": _MERGE,
        "head_repository": {"full_name": "example-org/example-app"},
        "path": ".github/workflows/images.yml", **ok,
    }
    planner = {"id": 41, "name": "Docker images: what to run", **ok}
    parts = [planner, *({"id": 41 + n, "name": f"Docker images: browser tests ({n} of 3)", **ok}
                         for n in (1, 2, 3))]
    github[f"{_API}/actions/runs/40/jobs?per_page=100"] = {"jobs": parts}
    notes = [{"title": "Files tested", "message": _TREE}]
    github[f"{_API}/check-runs/41/annotations?per_page=100"] = notes
    if invalid == "tree":
        notes[0]["message"] = "0" * 40
    elif invalid == "failed":
        parts[-1]["conclusion"] = "failure"
    elif invalid == "fork":
        github[f"{_API}/actions/runs/40"]["head_repository"]["full_name"] = "example-other/example-app"
    elif invalid == "missing part":
        parts.pop()
    elif invalid == "carried planner":
        planner.update(run_id=40, run_attempt=2, head_sha=_MERGE,
                       created_at="2026-10-12T12:00:00Z", started_at="2026-10-12T10:00:00Z",
                       completed_at="2026-10-12T10:01:00Z")
        github[f"{_API}/check-runs/41/annotations?per_page=100"] = []
        github[f"{_API}/actions/runs/40/attempts/1/jobs?per_page=100"] = {"jobs": [
            {**planner, "id": 45, "run_attempt": 1, "created_at": "2026-10-12T09:59:00Z"}
        ]}
        github[f"{_API}/check-runs/45/annotations?per_page=100"] = notes
    expected = {"Docker images: browser tests": 40} if invalid in (None, "carried planner") else {}
    assert _inherited(workflow, github, "images") == expected


@pytest.mark.parametrize("difference", ["neutral", "excluded", "image", "rename", "mode", "workflow", "truncated", "unreadable"])
def test_image_inheritance_checks_the_complete_tree_difference(
    workflow: Workflow, difference: str,
) -> None:
    github = _github(_receipt(sources=[{
        "workflow": "images", "run": 40, "jobs": ["Docker images: image tests"]
    }]))
    old_tree, blob = "1" * 40, "2" * 40
    ok = {"status": "completed", "conclusion": "success"}
    github[f"{_API}/actions/runs/40"] = {
        "id": 40, "event": "workflow_dispatch", "head_sha": _MERGE,
        "head_repository": {"full_name": "example-org/example-app"},
        "path": ".github/workflows/images.yml", **ok,
    }
    github[f"{_API}/actions/runs/40/jobs?per_page=100"] = {"jobs": [
        {"id": 41, "name": "Docker images: what to run", **ok},
        {"id": 42, "name": "Docker images: image tests", **ok},
    ]}
    github[f"{_API}/check-runs/41/annotations?per_page=100"] = [
        {"title": "Files tested", "message": old_tree}
    ]
    image_workflow = {"path": ".github/workflows/images.yml", "type": "blob", "mode": "100644", "sha": blob}
    before = [image_workflow]
    after = [image_workflow.copy()]
    path = {"neutral": "docs/change.md", "excluded": "docker/README.md"}.get(difference, "docker/input")
    after.append({"path": path, "type": "blob", "mode": "100644", "sha": "3" * 40})
    if difference == "rename":
        before.append({**after.pop(), "path": "docker/old"})
        after.append({"path": "docs/old", "type": "blob", "mode": "100644", "sha": "3" * 40})
    if difference == "mode":
        before.append({**after[-1], "mode": "100755"})
    if difference == "workflow":
        after[:] = [{**image_workflow, "sha": "4" * 40}]
    github[f"{_API}/git/trees/{old_tree}?recursive=1"] = {"tree": before, "truncated": False}
    github[f"{_API}/git/trees/{_TREE}?recursive=1"] = {"tree": after, "truncated": difference == "truncated"}
    text = 'on:\n  pull_request:\n    paths:\n      - "docker/**"\n      - "!docker/**/*.md"\n'
    github[f"{_API}/git/blobs/{blob}"] = {
        "encoding": "base64", "content": base64.b64encode(text.encode()).decode()
    }
    if difference == "unreadable":
        github[f"{_API}/git/trees/{old_tree}?recursive=1"] = None
    expected = {"Docker images: image tests": 40} if difference in ("neutral", "excluded") else {}
    assert _inherited(workflow, github, "images") == expected


def test_the_gate_s_own_proof_is_read_back(workflow: Workflow) -> None:
    done = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            textwrap.dedent(
                """\
                import json, sys
                sys.path.insert(0, sys.argv[1])
                import merge_gate as g
                g.api = lambda path, key=None, **given: [{"title": "Web suite", "message": "whole"}]
                ok = {"status": "completed", "conclusion": "success"}
                ci = [{"id": 21, "name": "CI: what to run", **ok},
                      {"id": 22, "name": "CI: web", **ok}]
                print(g.squash_proof(sys.argv[2], sys.argv[3], {"ci": ({"id": 20}, ci)}))
                """
            ),
            str(workflow.script.parent),
            _BASE,
            _TREE,
        ],
        cwd=workflow.repo,
        env=workflow.env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.stdout.startswith("Workflow-Proof: {"), done.stderr

    assert _inherited(workflow, _github(done.stdout.strip())) == {
        "CI: what to run": 20,
        "CI: web": 20,
    }


@pytest.mark.parametrize(
    "change",
    [
        "another tree",
        "another parent",
        "a merge",
        "two proofs",
        "no proof",
        "not json",
        "a run by name",
        "a nested proof",
    ],
)
def test_a_proof_that_does_not_match_the_squash_is_never_inherited(
    workflow: Workflow, change: str
) -> None:
    github = _github(_receipt())
    squash = github[f"{_API}/git/commits/{_SQUASH}"]
    if change == "another tree":
        squash["tree"]["sha"] = "f" * 40
    elif change == "another parent":
        squash["parents"] = [{"sha": "f" * 40}]
    elif change == "a merge":
        squash["parents"].append({"sha": "f" * 40})
    elif change == "two proofs":
        # A branch's commit carried a line of its own, which the squash lists before the gate's.
        listed = "* feat: seven\n\n" + _receipt()
        squash["message"] = squash["message"].replace("* feat: seven", listed)
    elif change == "no proof":
        squash["message"] = "feat: seven (#7)\n"
    elif change == "not json":
        squash["message"] = "feat: seven (#7)\n\nWorkflow-Proof: {\"base\":\n"
    elif change == "a run by name":
        squash["message"] = squash["message"].replace('"run":20', '"run":"20"')
    elif change == "a nested proof":
        # Deeper than Python's JSON reader goes.
        squash["message"] = "feat: seven (#7)\n\nWorkflow-Proof: " + "[" * 100_000 + "\n"

    assert _inherited(workflow, github) == {}


@pytest.mark.parametrize(
    "change",
    [
        "failed",
        "running",
        "another workflow",
        "another merge tree",
        "a merge without parents",
        "another run's merge",
        "a fork's run",
        "no planner",
        "unreadable",
    ],
)
def test_a_source_run_that_does_not_prove_the_tree_is_never_inherited(
    workflow: Workflow, change: str
) -> None:
    github = _github(_receipt())
    run = github[f"{_API}/actions/runs/20"]
    if change == "failed":
        run["conclusion"] = "failure"
    elif change == "running":
        run.update(status="in_progress", conclusion=None)
    elif change == "another workflow":
        run["path"] = ".github/workflows/images.yml"
    elif change == "another merge tree":
        github[f"{_API}/git/commits/{_MERGE}"]["tree"]["sha"] = "f" * 40
    elif change == "a merge without parents":
        github[f"{_API}/git/commits/{_MERGE}"]["parents"] = []
    elif change == "another run's merge":
        # The run noted a merge of another head: its notes do not speak for what it ran.
        run["head_sha"] = "f" * 40
    elif change == "a fork's run":
        run["head_repository"] = {"full_name": "example-fork/example-app"}
    elif change == "no planner":
        github[f"{_API}/actions/runs/20/jobs?per_page=100"]["jobs"].pop(0)
    elif change == "unreadable":
        github[f"{_API}/check-runs/21/annotations?per_page=100"] = None

    assert _inherited(workflow, github) == {}
    # The other source still proves its own jobs.
    assert _inherited(workflow, github, "e2e") == {"E2E: what to run": 30, "playwright": 30}


def test_a_dispatched_run_proves_the_commit_it_ran_on(workflow: Workflow) -> None:
    """The gate's run of a scratch branch notes that branch's own head as the merge it tested."""
    github = _github(_receipt())
    github[f"{_API}/actions/runs/20"]["head_sha"] = _MERGE
    github[f"{_API}/git/commits/{_MERGE}"]["parents"] = [{"sha": _BASE}]

    assert _inherited(workflow, github) == {"CI result": 20, "CI: server tests": 20, "CI: web": 20}


def test_a_browser_run_of_a_fork_is_never_inherited(workflow: Workflow) -> None:
    github = _github(_receipt())
    github[f"{_API}/actions/runs/30"]["head_repository"] = {"full_name": "example-fork/x"}

    assert _inherited(workflow, github, "e2e") == {}


def test_a_suite_job_is_inherited_only_when_its_suite_ran_whole(workflow: Workflow) -> None:
    github = _github(_receipt())
    github[f"{_API}/check-runs/21/annotations?per_page=100"] = [
        {"title": "Merge tested", "message": _MERGE},
        {"title": "Server tests", "message": "selected: 3 of 40 files"},
        {"title": "Web suite", "message": "whole"},
    ]

    assert _inherited(workflow, github) == {"CI result": 20, "CI: web": 20}


def test_a_job_the_proof_names_is_inherited_only_when_it_passed_in_its_run(
    workflow: Workflow,
) -> None:
    receipt = _receipt(
        sources=[{"workflow": "ci", "run": 20, "jobs": ["CI: lint", "CI: server tests"]}]
    )

    assert _inherited(workflow, _github(receipt)) == {"CI: server tests": 20}


@pytest.mark.parametrize("missing", ["Files tested", "Browser suite"])
def test_a_browser_run_proves_only_the_whole_suite_on_the_tree(
    workflow: Workflow, missing: str
) -> None:
    github = _github(_receipt())
    notes = github[f"{_API}/check-runs/31/annotations?per_page=100"]
    github[f"{_API}/check-runs/31/annotations?per_page=100"] = [
        note for note in notes if note["title"] != missing
    ]

    assert _inherited(workflow, github, "e2e") == {}


def test_any_other_workflow_is_never_inherited(workflow: Workflow) -> None:
    github = _github(_receipt(sources=[{"workflow": "images", "run": 20, "jobs": ["CI result"]}]))

    assert _inherited(workflow, github, "images") == {}


def _gh(workflow: Workflow, github: dict[str, Any]) -> None:
    """A `gh` that answers `gh api --paginate PATH` from `github`, and fails on any other path."""
    (workflow.state / "github.json").write_text(json.dumps(github))
    workflow.fake(
        "gh",
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, sys
            print("gh " + " ".join(sys.argv[1:]), file=open("@STATE@/calls.log", "a"))
            github = json.load(open("@STATE@/github.json"))
            if sys.argv[1:3] != ["api", "--paginate"] or sys.argv[3] not in github:
                sys.exit("HTTP 404: Not Found")
            reply = github[sys.argv[3]]
            paged = isinstance(reply, dict) and "_pages" in reply
            for page in reply["_pages"] if paged else [reply]:
                print(json.dumps(page))
            """
        ),
    )


def test_main_s_planner_names_each_inherited_job_and_hands_them_on(workflow: Workflow) -> None:
    _gh(workflow, _github(_receipt()))
    output = workflow.root / "github-output"

    done = _proof(
        workflow, "inherited", "ci", env={"GITHUB_SHA": _SQUASH, "GITHUB_OUTPUT": str(output)}
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        "::notice title=Inherited job::CI result: run 20",
        "::notice title=Inherited job::CI: server tests: run 20",
        "::notice title=Inherited job::CI: web: run 20",
    ]
    assert output.read_text() == (
        'inherited=["CI result", "CI: server tests", "CI: web"]\n'
    )


def test_main_s_planner_reads_every_page_of_a_run_s_jobs(workflow: Workflow) -> None:
    github = _github(_receipt())
    jobs = github[f"{_API}/actions/runs/20/jobs?per_page=100"]["jobs"]
    github[f"{_API}/actions/runs/20/jobs?per_page=100"] = {
        "_pages": [{"jobs": jobs[:2]}, {"jobs": jobs[2:]}]
    }
    _gh(workflow, github)

    done = _proof(workflow, "inherited", "ci", env={"GITHUB_SHA": _SQUASH})

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-1] == (
        'inherited=["CI result", "CI: server tests", "CI: web"]'
    )


def test_main_s_planner_inherits_nothing_when_github_cannot_be_read(workflow: Workflow) -> None:
    _gh(workflow, {})
    output = workflow.root / "github-output"

    done = _proof(
        workflow, "inherited", "ci", env={"GITHUB_SHA": _SQUASH, "GITHUB_OUTPUT": str(output)}
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout == ""
    assert "every job runs" in done.stderr
    assert output.read_text() == "inherited=[]\n"


def test_main_s_planner_inherits_nothing_when_github_answers_too_deep_to_read(
    workflow: Workflow,
) -> None:
    # Deeper than Python's JSON reader goes.
    workflow.fake("gh", "#!/usr/bin/env python3\nprint('[' * 100_000)\n")

    done = _proof(workflow, "inherited", "ci", env={"GITHUB_SHA": _SQUASH})

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["inherited=[]"]
    assert "every job runs" in done.stderr


# The test job's command and the browser job's: each runs the command of its own name.
_COMMANDS = ["test", "browser"]


@pytest.mark.parametrize("command", _COMMANDS)
@pytest.mark.parametrize("checkout", ["main", "worktree"])
def test_the_test_command_is_the_one_the_config_names(
    workflow: Workflow, checkout: str, command: str
) -> None:
    """It runs from the root of the checkout it is called in."""
    other = next(name for name in _COMMANDS if name != command)
    (workflow.repo / "shipline.json").write_text(
        json.dumps(
            {
                "commands": {
                    command: "echo \"ran in $PWD\" > ran.txt; sh -c 'exit 3'",
                    other: "echo other > ran.txt",
                }
            }
        )
    )
    root = workflow.repo
    if checkout == "worktree":
        root = workflow.root / "worktree"
        workflow.git("worktree", "add", "--quiet", "--detach", str(root))

    done = subprocess.run(
        [sys.executable, "-B", str(root / "scripts/workflow/ci_proof.py"), command],
        cwd=root / "scripts",
        env=workflow.env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 3, done.stderr
    assert (root / "ran.txt").read_text() == f"ran in {root}\n"


@pytest.mark.parametrize("command", _COMMANDS)
def test_the_test_command_is_given_the_job_s_own_arguments(
    workflow: Workflow, command: str
) -> None:
    (workflow.repo / "shipline.json").write_text(
        json.dumps({"commands": {command: "printf '[%s]' run"}})
    )

    done = _proof(workflow, command, "--fast", "tests/a test.py")

    assert done.returncode == 0, done.stderr
    assert done.stdout == "[run][--fast][tests/a test.py]"


@pytest.mark.parametrize("command", _COMMANDS)
def test_stopping_a_wait_enabled_command_stops_its_separate_sessions(
    workflow: Workflow, command: str,
) -> None:
    test, detached = workflow.state / "test-pid", workflow.state / "detached-pid"
    source = workflow.repo / "example-tests.py"
    source.write_text(_TESTS)
    (workflow.repo / "shipline.json").write_text(json.dumps({"commands": {command: {
        "run": f"{sys.executable} example-tests.py", "form": "exit", "wait_exit": [75],
    }}}))
    proof = subprocess.Popen(
        [sys.executable, "-B", str(workflow.script.parent / "ci_proof.py"), command,
         str(test), str(detached)],
        cwd=workflow.repo, env=workflow.env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    pids = []
    try:
        pids = [_pid(test), _pid(detached)]
        os.killpg(proof.pid, signal.SIGTERM)
        proof.wait(timeout=20)
        assert [pid for pid in pids if not _ended(pid)] == []
        assert proof.returncode == 128 + signal.SIGTERM
    finally:
        for path in (test, detached):
            if path.exists() and path.read_text().strip():
                try:
                    os.kill(int(path.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if proof.poll() is None:
            os.killpg(proof.pid, signal.SIGKILL)
        proof.wait(timeout=20)


@pytest.mark.parametrize(
    "command,tests", [("test", "tests"), ("browser", "browser tests")], ids=_COMMANDS
)
def test_a_repository_without_a_test_command_fails_its_test_job_saying_so(
    workflow: Workflow, command: str, tests: str
) -> None:
    done = _proof(workflow, command)

    assert done.returncode == 1
    assert done.stderr == (
        f"{workflow.repo / 'shipline.json'} names no commands.{command}, "
        f"the command that runs this repository's {tests}\n"
    )


def _lane(workflow: Workflow, home: Path, note: str | None) -> subprocess.CompletedProcess[str]:
    """`main-lane` with the lender's note in `home`, as the pool's planner sees it."""
    if note is not None:
        path = home / ".local/state/ci-overflow/home/first.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(note)
    return _proof(workflow, "main-lane", env={"HOME": str(home), "GITHUB_OUTPUT": ""})


def _note(free: object, seconds_ago: float = 5) -> str:
    at = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    return json.dumps(
        {"number": None, "batch": None, "batch_free": free, "updated_at": at.isoformat()}
    )


@pytest.mark.parametrize(
    "note,lane",
    [
        # The lender saw one of main's runners online and idle with the merge line's lane.
        (lambda: _note(1), "true"),
        (lambda: _note(2), "true"),
        # None free: the prefix takes the ordinary choice and never waits on main's runners.
        (lambda: _note(0), "false"),
        # An old note: nobody labels main's runners now.
        (lambda: _note(1, seconds_ago=300), "false"),
        # On GitHub's own runners there is no note; nor is a broken one read as free.
        (lambda: None, "false"),
        (lambda: "{", "false"),
        (lambda: _note("1"), "false"),
        (lambda: _note(True), "false"),
        (lambda: json.dumps({"batch_free": 1}), "false"),
        (lambda: json.dumps({"batch_free": 1, "updated_at": "yesterday"}), "false"),
        (lambda: json.dumps([1]), "false"),
    ],
    ids=[
        "one free",
        "two free",
        "none free",
        "an old note",
        "no note",
        "a broken note",
        "a count as text",
        "a count as true",
        "no time",
        "a time that is none",
        "not an object",
    ],
)
def test_the_planner_takes_main_s_lane_only_when_the_lender_saw_it_free(
    workflow: Workflow, tmp_path: Path, note: Callable[[], str | None], lane: str
) -> None:
    # Written when the test runs: a note is fresh for a minute only.
    done = _lane(workflow, tmp_path / "home", note())

    assert done.returncode == 0, done.stderr
    assert done.stdout == f"main_lane={lane}\n"


def test_planners_reading_one_note_take_no_more_lane_than_it_names_free(
    workflow: Workflow, tmp_path: Path
) -> None:
    """The gate dispatches several prefixes at once: their planners read the same note, and
    only as many as it names free take main's lane; a later note admits again."""
    home = tmp_path / "home"

    note = _note(2)

    taken = [_lane(workflow, home, note).stdout for _ in range(3)]

    assert taken == ["main_lane=true\n", "main_lane=true\n", "main_lane=false\n"]

    assert _lane(workflow, home, _note(1, seconds_ago=1)).stdout == "main_lane=true\n"


def test_a_planner_that_cannot_claim_the_lane_does_not_take_it(
    workflow: Workflow, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    (home / ".local/state/ci-overflow").mkdir(parents=True)
    # The ledger is a file, not a folder: nothing can be claimed there.
    (home / ".local/state/ci-overflow/ledger").write_text("")

    assert _lane(workflow, home, _note(2)).stdout == "main_lane=false\n"


def test_old_claims_are_cleared(workflow: Workflow, tmp_path: Path) -> None:
    home = tmp_path / "home"
    ledger = home / ".local/state/ci-overflow/ledger"
    ledger.mkdir(parents=True)
    old = ledger / "main-lane-old-0"
    old.write_text("")
    os.utime(old, (0, 0))
    other = ledger / "another-planner-file"
    other.write_text("")
    os.utime(other, (0, 0))

    assert _lane(workflow, home, _note(1)).stdout == "main_lane=true\n"
    assert not old.exists() and other.exists()


@pytest.mark.parametrize(
    "updated_at",
    [
        # A note from the future, as a clock set wrong would write it.
        (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        # A time without its zone.
        datetime.now(UTC).replace(tzinfo=None).isoformat(),
    ],
    ids=["from the future", "without its zone"],
)
def test_a_note_of_a_time_that_cannot_be_now_is_not_taken(
    workflow: Workflow, tmp_path: Path, updated_at: str
) -> None:
    note = json.dumps({"batch_free": 1, "updated_at": updated_at})

    assert _lane(workflow, tmp_path / "home", note).stdout == "main_lane=false\n"


@pytest.fixture
def selection_repo(workflow: Workflow) -> Workflow:
    from workflow_harness import install_shipline

    install_shipline(workflow)
    files = {
        ".gitattributes": "web/** export-ignore\n",
        "server/go.mod": "module example-app\n\ngo 1.22\n",
        "server/shared/shared.go": "package shared\nconst Value = 1\n",
        "server/leaf/leaf.go": 'package leaf\nimport "example-app/shared"\nvar Value = shared.Value\n',
        "server/other/other.go": "package other\n",
        "server/leaf/leaf_test.go": "package leaf\n",
        "server/helpers/setup.txt": "setup",
        "web/tsconfig.json": '{"compilerOptions":{"paths":{"@/*":["./src/*"]}}}',
        "web/src/value.ts": "export const value = 1",
        "web/src/reader.ts": 'export {value} from "@/value"; export const data = "one.json";',
        "web/src/runtime.d.ts": "export declare const data: string;",
        "web/src/runtime.js": 'export const data = "runtime";',
        "web/src/implementation.ts": "export const value = 1;",
        "web/src/implementation.js": "export const value = 2;",
        "web/specs/reader.spec.ts": 'import "../src/reader";',
        "web/specs/other.spec.ts": 'import "../src/runtime.js"; import "../src/implementation.js";',
        "web/setup.ts": "export {};",
        "data/one.json": "{}",
        "data/two.json": "{}",
        "data/unread.json": "{}",
        "data/schema.json": "{}",
        "image/Dockerfile": "FROM scratch",
        "deploy/check.txt": "",
        "unmapped.txt": "",
    }
    for name, source in files.items():
        path = workflow.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    (workflow.repo / "shipline.json").write_text(json.dumps({
        "repository": "example-org/example-app",
        "go": {"module": "server", "whole": ["server/helpers/**"]},
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json", "whole": ["web/setup.ts"]},
        "data": {
            "paths": ["data/*.json"], "schemas": ["data/schema.json"],
            "readers": {"data/two.json": ["web/specs/other.spec.ts"]},
        },
        "jobs": {
            "CI: sweep": {"shards": [{"paths": ["data/one.json", "data/unread.json"]},
                                    {"paths": ["data/two.json"]}]},
            "CI: server tests": {"go": ["**"]},
            "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/other.spec.ts"]}]},
            "CI: image": {"paths": ["image/**"], "image": "example-app"},
            "CI: deploy": {"paths": ["deploy/**"], "jobs": ["CI: image"]},
        },
        "commands": {"server_tests_for_changes": "shipline select go"},
    }))
    workflow.git("add", "-A")
    workflow.git("commit", "--quiet", "-m", "Add selection fixture")
    if not shutil.which("go", path=workflow.env["PATH"]):
        workflow.fake("go", textwrap.dedent("""\
            #!/usr/bin/env python3
            import json
            from pathlib import Path
            prefix = "example-app/"
            for package in ("shared", "leaf", "other"):
                spec = {"ImportPath": prefix + package, "Dir": str(Path.cwd() / package),
                        "GoFiles": [package + ".go"]}
                if package == "leaf":
                    spec.update(Imports=[prefix + "shared"], TestGoFiles=["leaf_test.go"])
                print(json.dumps(spec))
            """))
    if not shutil.which("tsc", path=workflow.env["PATH"]):
        # The compiler integration runs when tsc is installed. On other runners the
        # recorded graph still tests matching, propagation and matrix behavior.
        compiler = workflow.root / "compiler.js"
        compiler.touch()
        workflow.env["SHIPLINE_TYPESCRIPT"] = str(compiler)
        edges = {
            "web/src/value.ts": [],
            "web/src/reader.ts": ["web/src/value.ts"],
            "web/specs/reader.spec.ts": ["web/src/reader.ts"],
            "web/src/runtime.js": [],
            "web/src/implementation.js": [],
            "web/specs/other.spec.ts": ["web/src/runtime.js", "web/src/implementation.js"],
        }
        workflow.fake("node", "#!/bin/sh\ncat >/dev/null\ncat <<'GRAPH'\n"
                      + json.dumps({"imports": edges, "setup": []}) + "\nGRAPH\n")
    return workflow


def _selection(workflow: Workflow, kind: str, changed: str, *, env=None, args=()) -> dict:
    listing = workflow.root / "changed"
    listing.write_text(changed + "\n")
    done = workflow.shipline("select", kind, "HEAD", "--files-from", str(listing), *args, env=env)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_selection_go_leaf_shared_and_setup(selection_repo: Workflow) -> None:
    assert _selection(selection_repo, "go", "server/leaf/leaf.go")["tests"] == ["./leaf"]
    shared = _selection(selection_repo, "go", "server/shared/shared.go")
    assert shared["tests"] == ["./leaf", "./shared"] and shared["total"] == 3
    for path in ("server/helpers/setup.txt", "server/go.mod", "server/no-package.go"):
        assert _selection(selection_repo, "go", path)["whole"]


def test_selection_ts_aliases_and_data_readers(selection_repo: Workflow) -> None:
    assert _selection(selection_repo, "ts", "web/src/value.ts")["tests"] == ["web/specs/reader.spec.ts"]
    assert _selection(selection_repo, "ts", "web/setup.ts")["whole"]
    assert _selection(selection_repo, "data", "data/one.json")["tests"] == ["web/src/reader.ts"]
    assert _selection(selection_repo, "ts", "data/one.json")["tests"] == ["web/specs/reader.spec.ts"]
    assert _selection(selection_repo, "ts", "data/two.json")["tests"] == ["web/specs/other.spec.ts"]
    assert _selection(selection_repo, "ts", "data/schema.json")["whole"]
    assert _selection(selection_repo, "ts", "web/src/runtime.js")["tests"] == ["web/specs/other.spec.ts"]
    assert _selection(selection_repo, "ts", "web/src/implementation.js")["tests"] == [
        "web/specs/other.spec.ts"
    ]


def test_selection_whole_for_main_manual_and_unmapped(selection_repo: Workflow) -> None:
    for event, ref, path in [
        ("push", "refs/heads/main", "web/src/value.ts"),
        ("workflow_dispatch", "", "web/src/value.ts"),
        ("pull_request", "", "unmapped.txt"),
    ]:
        result = _selection(selection_repo, "ts", path,
                            env={"GITHUB_EVENT_NAME": event, "GITHUB_REF": ref})
        assert result["whole"] and result["reasons"]


def test_selection_jobs_matrix(selection_repo: Workflow) -> None:
    plan = _selection(selection_repo, "jobs", "data/one.json")
    assert plan["matrix"] == {"include": [
        {"job": "CI: sweep", "shard": 1, "shards": 2},
        {"job": "CI: browser", "shard": 1, "shards": 2},
    ]}
    assert all(skip["reason"] for skip in plan["skipped"])
    plan = _selection(selection_repo, "jobs", "image/Dockerfile")
    assert plan["matrix"]["include"] == [
        {"job": "CI: image", "image": "example-app"}, {"job": "CI: deploy"},
    ]
    assert _selection(selection_repo, "jobs", "unmapped.txt")["whole"]
    assert _selection(selection_repo, "jobs", "data/unread.json")["whole"]


def test_selection_gate_proves_omitted_shards_only_on_the_noted_tree(selection_repo: Workflow) -> None:
    done = _python(selection_repo, textwrap.dedent("""\
        import json
        import merge_gate as g
        from merge_checks import matrix_unproven
        tree = "a" * 40
        merge = "b" * 40
        head = "c" * 40
        template = {"status": "completed", "conclusion": "success"}
        parts = [{"name": "CI: what to run", **template},
                 {"name": "CI: sweep (1 of 2)", **template}]
        plan = [{"title": "Merge tested", "message": merge}, {"title": "Files tested", "message": tree}]
        g.job_notes = lambda job: plan + plan + [
            {"title": "Shipline job skipped", "message": json.dumps({"name": name, "reason": "no matching inputs"})}
            for name in ("CI: sweep (2 of 2)", "CI: server tests", "CI: browser (1 of 2)",
                         "CI: browser (2 of 2)", "CI: image", "CI: deploy")
        ]
        g.api = lambda *args: {"tree": {"sha": tree}, "parents": [{"sha": "d" * 40}, {"sha": head}]}
        run = {"event": "pull_request", "head_sha": head}
        print(json.dumps([matrix_unproven(run, parts), matrix_unproven(run, parts, "e" * 40),
                          sorted(p.passed_jobs(parts))]))
        """))
    assert done.returncode == 0, done.stderr
    exact, other, passed = json.loads(done.stdout)
    assert exact == [] and "CI: sweep (2 of 2)" in other
    assert passed == ["CI: what to run"]


@pytest.mark.parametrize("listed, excused", [
    (["CI: sweep (2 of 2)", "CI: server tests", "CI: browser (1 of 2)", "CI: browser (2 of 2)",
      "CI: image", "CI: deploy"], True),
    (["CI: sweep (2 of 2)", "CI: sweep (2 of 2)", "CI: server tests", "CI: browser (1 of 2)",
      "CI: browser (2 of 2)", "CI: image", "CI: deploy"], False),
], ids=["each-once", "one-twice"])
def test_selection_gate_reads_one_notice_listing_every_skip(
    selection_repo: Workflow, listed: list[str], excused: bool
) -> None:
    done = _python(selection_repo, textwrap.dedent("""\
        import json
        import merge_gate as g
        from merge_checks import matrix_unproven
        tree, merge, head = "a" * 40, "b" * 40, "c" * 40
        template = {"status": "completed", "conclusion": "success"}
        parts = [{"name": "CI: what to run", **template}, {"name": "CI: sweep (1 of 2)", **template}]
        listed = json.loads(sys.argv[2])
        g.job_notes = lambda job: [
            {"title": "Merge tested", "message": merge}, {"title": "Files tested", "message": tree},
            {"title": "Shipline job skipped",
             "message": json.dumps([{"name": name, "reason": "no matching inputs"} for name in listed])},
        ]
        g.api = lambda *args: {"tree": {"sha": tree}, "parents": [{"sha": "d" * 40}, {"sha": head}]}
        print(json.dumps(matrix_unproven({"event": "pull_request", "head_sha": head}, parts)))
        """), json.dumps(listed))
    assert done.returncode == 0, done.stderr
    unproven = json.loads(done.stdout)
    assert unproven == ([] if excused else ["CI: sweep (2 of 2)"]), unproven


def test_selection_backtest_prints_a_miss_first(selection_repo: Workflow) -> None:
    base = selection_repo.git("rev-parse", "HEAD")
    (selection_repo.repo / "image/Dockerfile").write_text("FROM scratch\n# build\n")
    selection_repo.git("commit", "-am", "Adjust the image")
    head = selection_repo.git("rev-parse", "HEAD")
    done = _python(selection_repo, textwrap.dedent("""\
        import select_backtest as backtest, workflow_config
        base, head = sys.argv[2:]
        def api(path, key=None):
            if path.endswith('/commits/' + head + '/check-runs?filter=all&per_page=100'):
                return [{"id": 9, "name": "CI: browser (2 of 2)", "conclusion": "failure",
                         "check_suite": {"id": 7}}]
            if path.endswith('/commits/' + base + '/check-runs?filter=all&per_page=100'):
                # Main's parent passed: the merge caused the failure.
                return [{"id": 8, "name": "CI: browser (2 of 2)", "conclusion": "success",
                         "check_suite": {"id": 7}}]
            if path.endswith('/check-suites/7'):
                return {"head_branch": "main"}
            if path.endswith('/check-runs/9/annotations?per_page=100'):
                return [{"path": "web/specs/other.spec.ts", "annotation_level": "failure"}]
            raise AssertionError(path)
        sys.exit(backtest.run(workflow_config.current(), [(1, head, head)], api))
        """), base, head)
    assert done.returncode == 1, done.stderr
    assert done.stdout.splitlines()[0].startswith("MISS")
    assert "jobs 2 of 7" in done.stdout


@pytest.mark.parametrize(("identified", "paths_only"), [(True, False), (False, False), (False, True)],
                         ids=["identified", "unidentified", "unidentified-path-job"])
def test_selection_backtest_eight_merges(
    selection_repo: Workflow, identified: bool, paths_only: bool
) -> None:
    paths = ("server/leaf/leaf.go", "server/shared/shared.go", "web/src/value.ts", "data/one.json",
             "data/two.json", "web/setup.ts", "image/Dockerfile", "data/schema.json")
    before = selection_repo.git("rev-parse", "HEAD")
    pulls = []
    for number, name in enumerate(paths, 1):
        changed = selection_repo.repo / name
        changed.write_text(changed.read_text() + "\n")
        selection_repo.git("commit", "--quiet", "-am", f"Change {number}")
        commit = selection_repo.git("rev-parse", "HEAD")
        pulls.append((number, commit, commit))

    if paths_only:
        config = selection_repo.repo / "shipline.json"
        given = json.loads(config.read_text())
        given["jobs"]["CI: server tests"] = {"paths": ["server/**"]}
        config.write_text(json.dumps(given))

    done = _python(selection_repo, """\
        import json
        import select_backtest as backtest
        import workflow_config

        pulls = json.loads(sys.argv[2])
        def api(path, key=None):
            if path.endswith(f"/commits/{pulls[0][1]}/check-runs?filter=all&per_page=100"):
                return [{"name": "CI: server tests", "conclusion": "failure", "id": 2,
                         "check_suite": {"id": 1}}]
            if path.endswith(f"/commits/{sys.argv[4]}/check-runs?filter=all&per_page=100"):
                # Main's parent passed: the first merge caused the failure.
                return [{"name": "CI: server tests", "conclusion": "success", "id": 1,
                         "check_suite": {"id": 1}}]
            if "/commits/" in path:
                return []
            if path.endswith("/check-suites/1"):
                return {"head_branch": "main"}
            if path.endswith("/check-runs/2/annotations?per_page=100"):
                if sys.argv[3] == "1":
                    return [{"annotation_level": "failure", "path": "server/leaf/leaf_test.go"}]
                return []
            raise AssertionError(path)

        sys.exit(backtest.run(workflow_config.current(), list(reversed(pulls)), api))
        """, json.dumps(pulls), str(int(identified)), before)

    if not identified:
        assert done.returncode == 2, done.stderr + done.stdout
        assert done.stdout.startswith("UNVERIFIED PR #1")
        return
    assert done.returncode == 0, done.stderr + done.stdout
    assert "HIT PR #1" in done.stdout
    assert "No misses found in 8 merged pull requests" in done.stdout
    results = {int(line.split()[1][1:]): line for line in done.stdout.splitlines()
               if line.startswith("PR #")}
    assert len(results) == 8
    assert "go 1 of 3" in results[1] and "jobs 1 of 7" in results[1]
    assert "go 2 of 3" in results[2] and "jobs 1 of 7" in results[2]
    assert "ts 1 of 2" in results[3] and "jobs 1 of 7" in results[3]
    assert all("ts 1 of 2" in results[n] and "jobs 2 of 7" in results[n] for n in (4, 5))
    assert "ts 2 of 2 (whole" in results[6] and "jobs 2 of 7" in results[6]
    assert "jobs 2 of 7" in results[7] and "jobs 7 of 7 (whole" in results[8]
    print(done.stdout, end="")


def test_selection_jobs_writes_github_matrix_and_notices(selection_repo: Workflow) -> None:
    selection_repo.git("checkout", "-b", "ticket/example")
    (selection_repo.repo / "image/Dockerfile").write_text("FROM scratch\n# rebuild\n")
    selection_repo.git("commit", "--quiet", "-am", "Change build inputs")
    selection_repo.git("checkout", "main")
    selection_repo.git("merge", "--quiet", "--no-ff", "ticket/example")
    output = selection_repo.root / "step-output"
    env = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_OUTPUT": str(output)}

    done = selection_repo.shipline("select", "jobs", "HEAD^1", "--github", env=env)

    assert done.returncode == 0, done.stderr
    assert json.loads(output.read_text().removeprefix("matrix="))["include"] == [
        {"job": "CI: image", "image": "example-app"}, {"job": "CI: deploy"},
    ]
    notes = annotations(done.stdout)
    assert {note["title"]: note["message"] for note in notes}["Files tested"] == selection_repo.git(
        "rev-parse", "HEAD^{tree}"
    )
    # One notice lists every skipped row, so a large matrix stays inside GitHub's per-step
    # annotation limits.
    skips = [note for note in notes if note["title"] == "Shipline job skipped"]
    assert len(skips) == 1 and len(json.loads(skips[0]["message"])) == 5, skips

    output.unlink()
    done = selection_repo.shipline("select", "jobs", "HEAD^2", "--github", env=env)
    assert done.returncode == 0, done.stderr
    assert len(json.loads(output.read_text().removeprefix("matrix="))["include"]) == 7
    assert all(note["title"] != "Shipline job skipped" for note in annotations(done.stdout))

    output.unlink()
    done = _python(selection_repo, """\
        import os
        from pathlib import Path
        from select_jobs import Selection, main

        original = Selection.jobs
        def changed_checkout(self):
            answer = original(self)
            Path("web/setup.ts").write_text("export const changed = true")
            return answer
        Selection.jobs = changed_checkout
        os.environ.update(GITHUB_EVENT_NAME="pull_request", GITHUB_OUTPUT=sys.argv[2])
        sys.exit(main(["jobs", "HEAD^1", "--github"]))
        """, str(output))
    assert done.returncode == 0, done.stderr
    assert len(json.loads(output.read_text().removeprefix("matrix="))["include"]) == 7
    assert all(note["title"] != "Shipline job skipped" for note in annotations(done.stdout))


def test_selection_reads_json_without_loading_runner_shell_settings(selection_repo: Workflow) -> None:
    settings = selection_repo.repo / ".github/runner/settings.sh"
    settings.write_text("repository=invalid\n")

    assert _selection(selection_repo, "ts", "web/src/value.ts")["tests"] == [
        "web/specs/reader.spec.ts"
    ]


def test_selection_does_not_turn_a_test_path_into_a_runner_option(selection_repo: Workflow) -> None:
    data_path = "data/one.json"
    reader = "-example.spec.ts"
    (selection_repo.repo / reader).write_text('export const scenario = "one.json";\n')
    selection_repo.git("add", "--", reader)

    result = _selection(selection_repo, "data", data_path)

    assert result["whole"]
    assert result["tests"] == []


def test_selection_requires_a_compiler_outside_the_target_checkout(selection_repo: Workflow) -> None:
    compiler = selection_repo.repo / "compiler.js"
    compiler.write_text("module.exports = {};")

    result = _selection(selection_repo, "ts", "web/src/value.ts",
                        env={"SHIPLINE_TYPESCRIPT": str(compiler)})

    assert result["whole"]
    assert result["reasons"] == ["the TypeScript compiler is inside the checkout"]


# The breaker's cases for the built-in selection and the builder's review cases. They live in
# modules CI's shard list does not name, and run here, in this file's shard.
from workflow import (  # noqa: E402
    selection_break_134, selection_break_134_round2, selection_break_134_round3,
    selection_break_134_round4, selection_break_134_round5, selection_break_134_round6,
    selection_break_134_round6b, selection_break_134_round7, selection_break_134_round8,
    selection_properties, selection_review, selection_review_round6, selection_review_round7,
    selection_review_round8, selection_review_round9)

go_repo = selection_break_134.go_repo
reader_answers = selection_properties.reader_answers
source_answers = selection_review_round6.source_answers
# A test whose name an earlier module already took is collected under its module's name too.
for _module in (
        selection_break_134, selection_break_134_round2, selection_break_134_round3,
        selection_break_134_round4, selection_break_134_round5, selection_break_134_round6,
        selection_break_134_round6b, selection_break_134_round7, selection_break_134_round8,
        selection_properties, selection_review, selection_review_round6, selection_review_round7,
        selection_review_round8, selection_review_round9):
    for _name, _value in vars(_module).items():
        if _name.startswith("test_"):
            globals()[_name if _name not in globals() else f"{_name}_{_module.__name__.rsplit('.', 1)[1]}"] = _value
