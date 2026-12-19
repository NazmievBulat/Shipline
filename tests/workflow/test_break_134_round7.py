"""Breaking tests for pull request 134, round seven.

Round seven fixed the sixth breaker's two findings:

- Kind 8: a test is `EARLIER` only when every attempt of the check on main's parent failed and
  named it. These tests push on what "named it" means: a Go failure is named by its test file,
  and two test files of one package are two failures, not one; and GitHub's own note on every
  failed job ("Process completed with exit code 1.") names no test;
- Kind 7: a job's specs named by its runner's own convention are read by the graph and placed
  as that job's specs. These tests push on the files such a runner loads without any spec
  importing them (a Cypress support file, its config), on specs in CommonJS, on a fixture a
  spec reads by name, and on two selections at once.

Fixture repositories come from `selection_break_134.py`; Go and TypeScript run for real.
"""

from __future__ import annotations

import json
import shutil
import textwrap
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from workflow.selection_break_134 import Repo, _names

needs_go = pytest.mark.skipif(not shutil.which("go"), reason="Go is not installed")
needs_ts = pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("node")),
                              reason="TypeScript is not installed")
REPOSITORY = "example-org/example-app"

# 1. Kind 8: what names a failing test on main's parent.

_GO = {
    "server/go.mod": "module example-app\n\ngo 1.21\n",
    "server/leaf/leaf.go": "package leaf\nconst V = 1\n",
    "server/leaf/leaf_test.go": 'package leaf\nimport "testing"\nfunc TestV(t *testing.T) {}\n',
    "server/leaf/extra_test.go": 'package leaf\nimport "testing"\nfunc TestW(t *testing.T) {}\n',
    "server/other/other.go": "package other\nconst V = 1\n",
    "server/other/other_test.go": 'package other\nimport "testing"\nfunc TestV(t *testing.T) {}\n',
}
LEAF_TEST = "server/leaf/leaf_test.go"
EXTRA_TEST = "server/leaf/extra_test.go"
# GitHub Actions writes this note, at the failure level, on every job whose step failed.
GITHUB_NOTE = {"path": ".github", "annotation_level": "failure", "title": "",
               "message": "Process completed with exit code 1."}

# Each run: the commit, its conclusion and the annotations of that attempt.
_RUNS = """\
    import json, sys
    import select_backtest as backtest, workflow_config
    pulls, runs = json.loads(sys.argv[2]), json.loads(sys.argv[3])
    def api(path, key=None):
        if "/check-runs?filter=all" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            return [{"id": at, "name": "CI: server tests", "conclusion": conclusion,
                     "check_suite": {"id": 7}} for at, (run, conclusion, _) in enumerate(runs) if run == sha]
        if "/annotations" in path:
            return runs[int(path.split("/check-runs/")[1].split("/")[0])][2]
        if path.endswith("/check-suites/7"):
            return {"head_branch": "main"}
        raise AssertionError(path)
    config = workflow_config.load(runner_settings=False)
    sys.exit(backtest.run(config, pulls, api, root=config.main))
    """


def _history(tmp_path: Path) -> tuple[Repo, list[str]]:
    made = Repo(tmp_path, _GO, {"repository": REPOSITORY, "go": {"module": "server"},
                                "jobs": {"CI: server tests": {"go": ["**"]}}})
    commits = [made.git("rev-parse", "HEAD")]
    commits.append(made.commit({"server/leaf/leaf.go": "package leaf\nconst V = 2\n"}, "Leaf"))
    commits.append(made.commit({"server/other/other.go": "package other\nconst V = 2\n"}, "Other"))
    return made, commits


def _failed(*paths: str) -> list[dict]:
    return [{"path": path, "annotation_level": "failure"} for path in paths]


def _run(made: Repo, pulls: list[list], runs: list) -> tuple[int, str]:
    done = made.python(textwrap.dedent(_RUNS), json.dumps(pulls), json.dumps(runs))
    return done.returncode, done.stdout + done.stderr


@needs_go
def test_a_new_failing_test_file_in_a_package_the_parent_failed_is_the_merge_s(tmp_path: Path) -> None:
    """Main's parent (the first merge) failed `leaf_test.go` in both attempts. The second
    merge's check failed `extra_test.go`, a test file the parent never failed, in the same
    package. That failure is new on the second merge, and its selection (`./other` only) did not
    run `./leaf`: a miss, exit 1. Counting the failure by its package makes it `EARLIER`, so
    the miss is hidden and the backtest exits 0."""
    made, commits = _history(tmp_path)
    runs = [(commits[1], "failure", _failed(LEAF_TEST)), (commits[1], "failure", _failed(LEAF_TEST)),
            (commits[2], "failure", _failed(EXTRA_TEST))]
    code, out = _run(made, [[2, commits[2], commits[2]]], runs)
    assert "EARLIER PR #2" not in out, out
    assert code == 1 and out.startswith("MISS PR #2"), out


@needs_go
def test_the_same_test_file_the_parent_failed_in_every_attempt_is_earlier(tmp_path: Path) -> None:
    """The control: the parent failed `leaf_test.go` in both attempts, and so did the merge."""
    made, commits = _history(tmp_path)
    runs = [(commits[1], "failure", _failed(LEAF_TEST)), (commits[1], "failure", _failed(LEAF_TEST)),
            (commits[2], "failure", _failed(LEAF_TEST))]
    code, out = _run(made, [[2, commits[2], commits[2]]], runs)
    assert code == 0 and out.startswith("EARLIER PR #2"), out


@needs_go
def test_github_s_own_exit_code_note_does_not_unverify_a_named_hit(tmp_path: Path) -> None:
    """Every failed GitHub Actions job carries GitHub's note "Process completed with exit code
    1." at the failure level, beside the note naming the test. The note names no test. The
    first merge changed `./leaf`, its parent passed, and the check failed `leaf_test.go`: a hit,
    exit 0. Counting GitHub's note as unidentified failure evidence makes every real failure
    `UNVERIFIED`, exit 2, so no real window can ever pass. A safe-side decision: no miss is
    hidden."""
    made, commits = _history(tmp_path)
    runs = [(commits[0], "success", []),
            (commits[1], "failure", [*_failed(LEAF_TEST), GITHUB_NOTE])]
    code, out = _run(made, [[1, commits[1], commits[1]]], runs)
    assert "HIT PR #1" in out, out
    assert code == 0, out


@needs_go
def test_github_s_own_exit_code_note_does_not_hide_a_miss(tmp_path: Path) -> None:
    """The safety control: with GitHub's note beside it, a miss is still a miss, exit 1."""
    made, commits = _history(tmp_path)
    runs = [(commits[1], "success", []),
            (commits[2], "failure", [*_failed(LEAF_TEST), GITHUB_NOTE])]
    code, out = _run(made, [[2, commits[2], commits[2]]], runs)
    assert code == 1 and out.startswith("MISS PR #2"), out


@needs_go
def test_github_s_own_exit_code_note_does_not_hide_an_earlier_failure(tmp_path: Path) -> None:
    """Round seven's rule, on GitHub's real notes: the parent failed `leaf_test.go` in both
    attempts and so did the merge, each attempt beside GitHub's exit code note. That is
    `EARLIER`, exit 0, as without the note. Counting the note as unidentified evidence makes
    it `UNVERIFIED`, exit 2, so on GitHub Actions `EARLIER` can never be printed. A safe-side
    decision: no miss is hidden."""
    made, commits = _history(tmp_path)
    noted = [*_failed(LEAF_TEST), GITHUB_NOTE]
    runs = [(commits[1], "failure", noted), (commits[1], "failure", noted), (commits[2], "failure", noted)]
    code, out = _run(made, [[2, commits[2], commits[2]]], runs)
    assert code == 0 and out.startswith("EARLIER PR #2"), out


@needs_go
def test_two_backtests_at_once_agree(tmp_path: Path) -> None:
    made, commits = _history(tmp_path)
    runs = [(commits[1], "failure", _failed(LEAF_TEST)), (commits[1], "success", []),
            (commits[2], "failure", _failed(LEAF_TEST))]
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda _: _run(made, [[2, commits[2], commits[2]]], runs), range(3)))
    assert all(result == results[0] for result in results), results
    assert results[0][0] == 1, results[0]


# 2. Kind 7: files a spec runner loads that no spec imports.

_TS = {
    "web/tsconfig.json": '{"compilerOptions":{"strict":true,"allowJs":true}}',
    "web/src/shared.ts": "export const shared = 1;\n",
    "web/src/other.ts": "export const other = 1;\n",
    "web/src/shared.test.ts": 'import {shared} from "./shared";\nexport const seen = shared;\n',
    "web/src/other.test.ts": 'import {other} from "./other";\nexport const seen = other;\n',
    "web/cypress/e2e/login.cy.ts": 'import {shared} from "../../src/shared";\nexport const seen = shared;\n',
    # Cypress loads its support file before every spec; no spec imports it.
    "web/cypress/support/e2e.ts": 'import {other} from "../../src/other";\nexport const loaded = other;\n',
    "web/cypress.config.ts": "export default {e2e: {}};\n",
    "docs/guide.txt": "guide\n",
}


def _cypress(tmp_path: Path, roots: list[str], extra: dict[str, str] | None = None,
             config: dict | None = None) -> Repo:
    return Repo(tmp_path, {**_TS, **(extra or {})}, {
        "repository": REPOSITORY,
        "ts": {"roots": roots, "tsconfig": "web/tsconfig.json"},
        "jobs": {
            "CI: unit": {"ts": ["web/src/**/*.test.ts"]},
            "CI: e2e": {"ts": ["web/cypress/**/*.cy.ts", "web/cypress/**/*.cy.js"]},
            "CI: docs": {"paths": ["docs/**"]},
        },
        **(config or {}),
    })


def _e2e_runs(plan: dict) -> bool:
    return plan["whole"] or any(name.startswith("CI: e2e") for name in _names(plan))


@needs_ts
@pytest.mark.parametrize("roots", [["web/src"], ["web"]], ids=["outside-roots", "inside-roots"])
@pytest.mark.parametrize("changed", ["web/cypress/support/e2e.ts", "web/cypress.config.ts"])
def test_a_file_cypress_loads_without_an_import_runs_the_e2e_job(
        tmp_path: Path, roots: list[str], changed: str) -> None:
    """Cypress loads `cypress/support/e2e.ts` before every spec and reads `cypress.config.ts`
    for the run; no spec imports either. A change to one must run the e2e job, or the whole
    matrix."""
    made = _cypress(tmp_path, roots)
    base = made.git("rev-parse", "HEAD")
    made.commit({changed: (made.repo / changed).read_text() + "export const again = 1;\n"})
    plan = made.answer("jobs", base)
    assert _e2e_runs(plan), plan


@needs_ts
@pytest.mark.parametrize("roots", [["web/src"], ["web"]], ids=["outside-roots", "inside-roots"])
def test_a_module_the_configured_support_file_imports_runs_the_e2e_job(tmp_path: Path, roots: list[str]) -> None:
    """`web/src/other.ts` is imported by a unit test and by Cypress's support file, which runs
    before every e2e spec without any spec importing it. The docs ask for such implicit inputs
    in `ts.whole`; so configured, a change to a module it imports reaches the e2e job, or the
    whole matrix. (Left out of `ts.whole`, the e2e job is skipped: the documented trade-off.)"""
    made = _cypress(tmp_path, roots)
    made.commit({"shipline.json": json.dumps({
        **json.loads((made.repo / "shipline.json").read_text()),
        "ts": {"roots": roots, "tsconfig": "web/tsconfig.json",
               "whole": ["web/cypress/support/**", "web/cypress.config.ts"]}})})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    plan = made.answer("jobs", base)
    assert _e2e_runs(plan), plan


@needs_ts
@pytest.mark.parametrize("roots", [["web/src"], ["web"]], ids=["outside-roots", "inside-roots"])
def test_a_commonjs_spec_that_requires_a_changed_module_keeps_its_job(tmp_path: Path, roots: list[str]) -> None:
    """A Cypress spec written in CommonJS (`*.cy.js`) requires the changed module."""
    extra = {"web/src/third.ts": "export const third = 1;\n",
             "web/cypress/e2e/cart.cy.js": 'const {third} = require("../../src/third");\nmodule.exports = third;\n'}
    made = _cypress(tmp_path, roots, extra)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/third.ts": "export const third = 2;\n"})
    plan = made.answer("jobs", base)
    assert _e2e_runs(plan), plan


@needs_ts
def test_a_fixture_a_spec_reads_by_name_keeps_its_job(tmp_path: Path) -> None:
    """A data file a Cypress spec reads by its name, `cy.fixture("users.json")`."""
    extra = {"web/cypress/fixtures/users.json": '{"name": "example"}\n',
             "web/cypress/e2e/users.cy.ts": 'declare const cy: any;\nexport const users = cy.fixture("users.json");\n'}
    made = _cypress(tmp_path, ["web/src"], extra, {"data": {"paths": ["web/cypress/fixtures/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/cypress/fixtures/users.json": '{"name": "example-two"}\n'})
    plan = made.answer("jobs", base)
    assert _e2e_runs(plan), plan


@needs_ts
def test_a_module_no_e2e_spec_reaches_stays_narrow(tmp_path: Path) -> None:
    """The control: with no support file, a module only a unit test imports runs the unit job
    alone."""
    made = _cypress(tmp_path, ["web/src"])
    made.commit({"web/cypress/support/e2e.ts": "export const loaded = 1;\n"})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    plan = made.answer("jobs", base)
    assert not plan["whole"] and _names(plan) == {"CI: unit"}, plan


@needs_ts
def test_two_selections_at_once_agree_on_a_support_file(tmp_path: Path) -> None:
    made = _cypress(tmp_path, ["web"])
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/cypress/support/e2e.ts": "export const loaded = 2;\n"})
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda _: made.answer("jobs", base), range(4)))
    assert all(answer == answers[0] for answer in answers), answers


# 3. A `ts.whole` setup file outside `ts.roots`: the docs say every module it imports runs whole.

_VITEST = {
    "web/tsconfig.json": '{"compilerOptions":{"strict":true}}',
    "web/src/shared.ts": "export const shared = 1;\n",
    "web/src/other.ts": "export const other = 1;\n",
    "web/src/shared.test.ts": 'import {shared} from "./shared";\nexport const seen = shared;\n',
    "web/src/other.test.ts": 'import {other} from "./other";\nexport const seen = other;\n',
    # Vitest runs `setupFiles` before every test file; it sits beside the roots, not in them.
    "web/vitest.setup.ts": 'import {other} from "./src/other";\nexport const ready = other;\n',
    "web/vitest.config.ts": 'export default {test: {setupFiles: ["./vitest.setup.ts"]}};\n',
}


@needs_ts
@pytest.mark.parametrize("roots", [["web/src"], ["web"]], ids=["outside-roots", "inside-roots"])
def test_a_module_a_whole_setup_file_imports_runs_the_suite_whole(tmp_path: Path, roots: list[str]) -> None:
    """`web/vitest.setup.ts` is in `ts.whole` and imports `web/src/other.ts`, so every test
    file runs it. The docs: "every module that setup, a `ts.whole` file or a global source
    imports, directly or in turn" causes a whole run. A change to `other.ts` must run the suite
    whole, wherever the setup file is."""
    made = Repo(tmp_path, _VITEST, {
        "repository": REPOSITORY,
        "ts": {"roots": roots, "tsconfig": "web/tsconfig.json",
               "whole": ["web/vitest.setup.ts", "web/vitest.config.ts"]},
        "jobs": {"CI: unit": {"shards": [{"ts": ["web/src/shared.test.ts"]},
                                         {"ts": ["web/src/other.test.ts"]}]}},
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    suite = made.answer("ts", base)
    assert suite["whole"], suite
    plan = made.answer("jobs", base)
    assert plan["whole"] or len(_names(plan)) == 2, plan
