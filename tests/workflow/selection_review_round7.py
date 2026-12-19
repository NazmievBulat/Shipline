"""Round seven: property-style tests for the two kinds the round-six breakers found again.

- Kind 7, a configured test the graph does not hold: a job's `ts` input names its specs by its
  runner's own convention (Cypress's `*.cy.ts`, Jest's `__tests__` folders, `*.e2e.ts`, a
  story file), inside the roots or outside them. Every layout, changed through a module its
  spec imports, directly or through a helper, keeps the job; a module only the unit tests
  import stays narrow; a file no graph can read runs whole.
- Kind 8, a failure charged to the wrong merge: for every sequence of up to three attempts on
  main's parent, a test is `EARLIER` exactly when every attempt failed and named it.

Collected by `test_ci_proof.py`, like the earlier rounds.
"""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from workflow.selection_break_134 import SCRIPTS, Repo
from workflow.selection_properties import _evaluate, _names, needs_both

REPOSITORY = "example-org/example-app"

# Kind 7.

_TS = {
    "web/tsconfig.json": '{"compilerOptions":{"strict":true}}',
    "web/src/shared.ts": "export const shared = 1;\n",
    "web/src/deep.ts": "export const deep = 1;\n",
    "web/src/other.ts": "export const other = 1;\n",
    "web/src/shared.test.ts": 'import {shared} from "./shared";\nexport const seen = shared;\n',
    "web/src/other.test.ts": 'import {other} from "./other";\nexport const seen = other;\n',
}

# Each layout: the spec, the job's `ts` glob, and whether the spec reaches `deep.ts` through a
# helper beside it that the glob does not name.
LAYOUTS = {
    "cypress": ("web/cypress/e2e/login.cy.ts", "web/cypress/**/*.cy.ts"),
    "jest-folder": ("web/src/__tests__/login.ts", "web/src/**/__tests__/**"),
    "e2e-suffix": ("web/e2e/login.e2e.ts", "web/e2e/**/*.e2e.ts"),
    "story": ("web/stories/button.stories.tsx", "web/stories/**/*.stories.tsx"),
    "folder-glob": ("web/e2e/flows/login.ts", "web/e2e/**"),
}
ROOTS = {"inside": ["web"], "outside": ["web/src"]}


def _import(source: str, target: str) -> str:
    rel = os.path.relpath(target, Path(source).parent).removesuffix(".ts")
    return rel if rel.startswith("..") else f"./{rel}"


def _layout_repo(tmp_path: Path, layout: str, where: str) -> tuple[Repo, str]:
    spec, glob = LAYOUTS[layout]
    helper = (Path(spec).parent / "support.ts").as_posix()
    files = {
        **_TS,
        helper: f'import {{deep}} from "{_import(helper, "web/src/deep.ts")}";\nexport const help = deep;\n',
        spec: (f'import {{shared}} from "{_import(spec, "web/src/shared.ts")}";\n'
               'import {help} from "./support";\nexport const seen = shared + help;\n'),
    }
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ROOTS[where], "tsconfig": "web/tsconfig.json"},
        "jobs": {"CI: unit": {"ts": ["web/src/**/*.test.ts"]}, "CI: e2e": {"ts": [glob]}},
    })
    return made, spec


@needs_both
@pytest.mark.parametrize("where", sorted(ROOTS))
@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_a_job_s_runner_named_specs_are_reached_by_what_they_import(
        tmp_path: Path, layout: str, where: str) -> None:
    made, spec = _layout_repo(tmp_path, layout, where)
    if where == "outside" and spec.startswith("web/src/"):
        pytest.skip("the spec is inside the roots in this layout")
    shared, deep, other, itself = _evaluate(
        made, [{"web/src/shared.ts"}, {"web/src/deep.ts"}, {"web/src/other.ts"}, {spec}])
    # A module the spec imports, directly or through a helper, and the spec itself keep the job.
    for answer in (shared, deep, itself):
        assert answer["jobs"]["whole"] or "CI: e2e" in _names(answer["jobs"]), answer["jobs"]
    # A module only a unit test imports stays narrow.
    assert not other["jobs"]["whole"] and _names(other["jobs"]) == {"CI: unit"}, other["jobs"]
    # A suite's runner never takes a job's runner-named spec.
    for answer in (shared, deep, other, itself):
        assert spec not in answer["ts"]["tests"], answer["ts"]
    assert shared["ts"]["whole"] or shared["ts"]["tests"] == ["web/src/shared.test.ts"], shared["ts"]


@needs_both
@pytest.mark.parametrize("spec", ["web/e2e/login.feature", "web/e2e/login.vue", "web/e2e/login.spec.ts"])
def test_a_job_s_file_the_graph_cannot_hold_runs_whole(tmp_path: Path, spec: str) -> None:
    """A spec no graph reads (a Gherkin feature, a Vue file), or one that looks like a test but
    is outside the roots, is reached by no change: every change runs the whole matrix."""
    files = {**_TS, spec: 'import {shared} from "../src/shared";\n'}
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web/src"], "tsconfig": "web/tsconfig.json"},
        "jobs": {"CI: unit": {"ts": ["web/src/**/*.test.ts"]}, "CI: e2e": {"ts": ["web/e2e/**"]}},
    })
    for answer in _evaluate(made, [{"web/src/shared.ts"}, {"web/src/other.ts"}]):
        assert answer["jobs"]["whole"], answer["jobs"]
        assert any("does not hold" in reason for reason in answer["jobs"]["reasons"]), answer["jobs"]


@needs_both
def test_files_no_runner_runs_beside_a_job_s_specs_stay_narrow(tmp_path: Path) -> None:
    """Snapshots, images, fixtures, pages, declarations and other files that are not scripts
    are not specs."""
    files = {**_TS,
             "web/e2e/login.e2e.ts": 'import {shared} from "../src/shared";\nexport const seen = shared;\n',
             "web/e2e/__snapshots__/login.e2e.ts.snap": "exports[`a`] = 1;\n",
             "web/e2e/fixtures/user.json": "{}\n", "web/e2e/screen.png": "png\n",
             "web/e2e/README.md": "specs\n", "web/e2e/globals.d.ts": "declare const flag: boolean;\n",
             "web/e2e/.gitkeep": "", "web/e2e/fixtures/users.yml": "- name: a\n",
             "web/e2e/fixtures/page.html": "<p>a</p>\n", "web/e2e/fixtures/run.har": "{}\n"}
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web/src"], "tsconfig": "web/tsconfig.json"},
        "jobs": {"CI: unit": {"ts": ["web/src/**/*.test.ts"]}, "CI: e2e": {"ts": ["web/e2e/**"]}},
    })
    shared, other = _evaluate(made, [{"web/src/shared.ts"}, {"web/src/other.ts"}])
    assert shared["jobs"]["whole"] or "CI: e2e" in _names(shared["jobs"]), shared["jobs"]
    assert not other["jobs"]["whole"] and _names(other["jobs"]) == {"CI: unit"}, other["jobs"]


# Kind 8.

_PARENT = """
import json, sys
from types import SimpleNamespace
import select_backtest as backtest

ATTEMPTS = json.loads(sys.argv[2])
out = []
for attempts in ATTEMPTS:
    def api(path, key=None, attempts=attempts):
        if "/check-runs?filter=all" in path:
            return [{"id": at, "name": "CI: tests", "conclusion": conclusion,
                     "check_suite": {"id": 8 if branch is None else 7}}
                    for at, (conclusion, _, branch) in enumerate(attempts)]
        if "/annotations" in path:
            named = attempts[int(path.split("/check-runs/")[1].split("/")[0])][1]
            if named is None:
                return [{"annotation_level": "failure", "message": "exit status 1"}]
            return [{"title": "Shipline failing test", "annotation_level": "failure",
                     "message": json.dumps({"selector": "go", "test": test, "name": "TestV"})} for test in named]
        if path.endswith("/check-suites/7"):
            return {"head_branch": "main"}
        if path.endswith("/check-suites/8"):
            return {"head_branch": None}
        raise AssertionError(path)
    found = backtest._parent(SimpleNamespace(api="api"), "parent", None, api, {}, "CI: tests")
    out.append(None if found is None else [found[0], sorted(test for _, test, _ in found[1])])
print(json.dumps(out))
"""

# One attempt each: what it concluded, the tests it named (None: a failure naming none), and
# its suite's branch (None: no recorded branch, which may be main's).
ATTEMPT_KINDS = [
    ("failure", ["./leaf"], "main"), ("failure", ["./other"], "main"),
    ("failure", ["./leaf", "./other"], "main"), ("failure", None, "main"),
    ("timed_out", ["./leaf"], "main"), ("cancelled", [], "main"), ("success", [], "main"),
    ("success", [], None), ("failure", ["./leaf"], None), ("cancelled", [], None),
]
FAILED = {"failure", "timed_out", "action_required", "startup_failure"}


def _expected(attempts: tuple) -> list | None:
    if any(conclusion == "success" for conclusion, _, _ in attempts):
        return ["success", []]
    if not any(conclusion in FAILED and branch for conclusion, _, branch in attempts):
        return None
    every = {"./leaf", "./other"}
    for conclusion, named, branch in attempts:
        every &= set(named or []) if conclusion in FAILED and branch else set()
    return ["failure", sorted(every)]


def test_a_test_is_earlier_exactly_when_every_parent_attempt_failed_it() -> None:
    sequences = [attempts for size in (1, 2, 3) for attempts in itertools.product(ATTEMPT_KINDS, repeat=size)]
    done = subprocess.run([sys.executable, "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1])\n"
                           + textwrap.dedent(_PARENT), str(SCRIPTS), json.dumps(sequences)],
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    wrong = [(attempts, got, _expected(attempts)) for attempts, got in zip(sequences, found)
             if got != _expected(attempts)]
    assert not wrong, wrong[:5]


@needs_both
@pytest.mark.parametrize("where", sorted(ROOTS))
def test_a_job_s_spec_that_is_a_script_and_not_a_module_keeps_its_job(tmp_path: Path, where: str) -> None:
    """A Cypress spec without imports or exports is a script: its declarations are global to
    the type checker. Its own change keeps its job, and a module only unit tests import stays
    narrow when the spec is outside the roots."""
    files = {**_TS, "web/cypress/e2e/login.cy.ts": 'describe("login", () => {});\n'}
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ROOTS[where], "tsconfig": "web/tsconfig.json"},
        "jobs": {"CI: unit": {"ts": ["web/src/**/*.test.ts"]}, "CI: e2e": {"ts": ["web/cypress/**/*.cy.ts"]}},
    })
    itself, other = _evaluate(made, [{"web/cypress/e2e/login.cy.ts"}, {"web/src/other.ts"}])
    assert itself["jobs"]["whole"] or "CI: e2e" in _names(itself["jobs"]), itself["jobs"]
    assert other["jobs"]["whole"] or _names(other["jobs"]) >= {"CI: unit"}, other["jobs"]


@needs_both
def test_a_source_a_folder_glob_matches_is_not_its_own_spec(tmp_path: Path) -> None:
    """A job's folder glob over app components matches `header.ts`, which only the app entry
    imports. It is a source, not a spec: no test imports it, so the matrix runs whole rather
    than only the components job."""
    files = {**_TS,
             "web/src/main.ts": 'import {h} from "./components/header";\nexport const m = h;\n',
             "web/src/components/header.ts": "export const h = 1;\n",
             "web/src/components/button.ts": "export const b = 1;\n",
             "web/src/components/button.test.ts": 'import {b} from "./button";\nexport const seen = b;\n',
             "web/e2e/header.e2e.ts": "export const visit = 1;\n"}
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json",
               "tests": ["web/src/**/*.test.ts", "web/e2e/**/*.e2e.ts"]},
        "jobs": {"CI: unit": {"ts": ["web/src/**/*.test.ts"]},
                 "CI: components": {"ts": ["web/src/components/**"]},
                 "CI: browser": {"ts": ["web/e2e/**/*.e2e.ts"]}},
    })
    header, = _evaluate(made, [{"web/src/components/header.ts"}])
    assert header["jobs"]["whole"], header["jobs"]
    assert header["ts"]["whole"], header["ts"]


@needs_both
def test_a_job_s_spec_the_graph_cannot_read_leaves_the_suite_narrow(tmp_path: Path) -> None:
    """A Cypress spec imports an alias only Cypress's own tsconfig defines. The graph cannot
    read it, so the matrix runs whole; the suite, which never takes that spec, stays narrow."""
    files = {**_TS, "web/cypress/e2e/login.cy.ts": 'import {h} from "@cy/helpers";\nexport const seen = h;\n'}
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web/src"], "tsconfig": "web/tsconfig.json"},
        "jobs": {"CI: unit": {"ts": ["web/src/**/*.test.ts"]}, "CI: e2e": {"ts": ["web/cypress/**/*.cy.ts"]}},
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    jobs, suite = made.answer("jobs", base), made.answer("ts", base)
    assert jobs["whole"] and "could not be read" in jobs["reasons"][0], jobs
    assert not suite["whole"] and suite["tests"] == ["web/src/other.test.ts"], suite


@needs_both
@pytest.mark.parametrize("where", sorted(ROOTS))
def test_a_spec_a_source_imports_still_runs_its_job(tmp_path: Path, where: str) -> None:
    """A Cypress spec that an app module imports is not a leaf. A change it imports, and its
    own change, still run its job or the whole matrix."""
    files = {**_TS,
             "web/cypress/e2e/login.cy.ts": 'import {deep} from "../../src/deep";\nexport const steps = deep;\n',
             "web/src/app.ts": 'import {steps} from "../cypress/e2e/login.cy";\nexport const app = steps;\n',
             "web/src/app.test.ts": 'import {app} from "./app";\nexport const seen = app;\n'}
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ROOTS[where], "tsconfig": "web/tsconfig.json"},
        "jobs": {"CI: unit": {"ts": ["web/src/**/*.test.ts"]}, "CI: e2e": {"ts": ["web/cypress/**/*.cy.ts"]}},
    })
    for answer in _evaluate(made, [{"web/src/deep.ts"}, {"web/cypress/e2e/login.cy.ts"}]):
        assert answer["jobs"]["whole"] or "CI: e2e" in _names(answer["jobs"]), answer["jobs"]


@needs_both
def test_a_story_an_untested_page_imports_still_runs_its_job(tmp_path: Path) -> None:
    files = {"web/tsconfig.json": '{"compilerOptions":{"strict":true,"jsx":"react-jsx"}}',
             "web/src/Button.tsx": "export const Button = 1;\n",
             "web/src/Button.test.tsx": 'import {Button} from "./Button";\nexport const seen = Button;\n',
             "web/src/Button.stories.tsx": 'import {Button} from "./Button";\nexport const Primary = Button;\n',
             "web/src/playground.tsx": 'import {Primary} from "./Button.stories";\nexport const page = Primary;\n'}
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
        "jobs": {"CI: unit": {"ts": ["web/src/**/*.test.tsx"]},
                 "CI: stories": {"ts": ["web/src/**/*.stories.tsx"]}},
    })
    button, = _evaluate(made, [{"web/src/Button.tsx"}])
    assert button["jobs"]["whole"] or "CI: stories" in _names(button["jobs"]), button["jobs"]


@needs_both
@pytest.mark.parametrize(("spec", "glob", "whole"), [
    # An HTML test page, by its name or by the suffix the job's glob names.
    ("web/test/login.test.html", "web/test/**", True),
    ("web/test/login.html", "web/test/**/*.html", True),
    # A page a folder glob matches by no name of a spec is a fixture.
    ("web/test/login.html", "web/test/**", False),
])
def test_a_job_s_spec_page_runs_whole(tmp_path: Path, spec: str, glob: str, whole: bool) -> None:
    files = {**_TS, spec: '<script type="module">import {other} from "../src/other.js";</script>\n',
             "web/test/login.e2e.ts": 'import {other} from "../src/other";\nexport const seen = other;\n'}
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web/src"], "tsconfig": "web/tsconfig.json"},
        "jobs": {"CI: unit": {"ts": ["web/src/**/*.test.ts"]}, "CI: browser": {"ts": [glob]}},
    })
    for answer in _evaluate(made, [{"web/src/other.ts"}, {"web/src/shared.ts"}]):
        assert answer["jobs"]["whole"] == whole, answer["jobs"]
    other, = _evaluate(made, [{"web/src/other.ts"}])
    assert other["jobs"]["whole"] or "CI: browser" in _names(other["jobs"]), other["jobs"]
