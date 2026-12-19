"""Breaking tests for pull request 134, round six.

Round six fixed the fifth breaker's unsafe skips by kind and added three kinds of its own. These
tests push on two of the new ones at their edges:

- Kind 8, a failure charged to the wrong merge: "a test main's parent failed in every attempt is
  `EARLIER` and charged to no merge", while "one the parent passed on a re-run is still the
  merge's". A parent whose attempts failed different tests did not fail either test in every
  attempt;
- Kind 7, a configured test the graph does not hold: "a job whose `ts` input names a file that
  looks like a test ... but is not one of the graph's tests makes the matrix whole". A job's
  specs named by a common runner convention other than `*.test.*` and `*.spec.*`, such as
  Cypress's `*.cy.ts` or Jest's `__tests__` folders, are specs the graph does not hold either;
- controls that must keep passing, and two selections at once.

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
from workflow.selection_review_round6 import _ATTEMPTS, LEAF_TEST, _history

needs_go = pytest.mark.skipif(not shutil.which("go"), reason="Go is not installed")
needs_ts = pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("node")),
                              reason="TypeScript is not installed")
REPOSITORY = "example-org/example-app"
OTHER_TEST = "server/other/other_test.go"


# 1. Kind 8: a parent whose attempts failed different tests.


def _attempts(made: Repo, merge: str, runs: list[tuple[str, str, str | None]]):
    done = made.python(textwrap.dedent(_ATTEMPTS), json.dumps([[2, merge, merge]]), json.dumps(runs))
    return done.returncode, done.stdout + done.stderr


@needs_go
def test_a_test_the_parent_failed_in_one_attempt_only_is_still_the_merge_s(tmp_path: Path) -> None:
    """Main's parent (the first merge) failed `./leaf` in its first attempt and, in its
    re-run, failed only `./other`: `./leaf` passed there. Neither test failed in every attempt,
    so the second merge's failure of `./leaf`, which it changed nothing of, is its own, and its
    selection (`./other` only) left it out: a miss, exit 1. Before, the parent's attempts were
    pooled, and the miss was printed as `EARLIER` with exit 0."""
    made, commits = _history(tmp_path)
    runs = [(commits[1], "failure", LEAF_TEST), (commits[1], "failure", OTHER_TEST),
            (commits[2], "failure", LEAF_TEST)]
    code, out = _attempts(made, commits[2], runs)
    assert "EARLIER PR #2" not in out, out
    assert code == 1 and out.startswith("MISS PR #2"), out


@needs_go
def test_a_test_the_parent_failed_in_every_attempt_is_earlier(tmp_path: Path) -> None:
    """The control: the parent failed `./leaf` in both attempts, once beside `./other`."""
    made, commits = _history(tmp_path)
    runs = [(commits[1], "failure", LEAF_TEST), (commits[1], "failure", LEAF_TEST),
            (commits[2], "failure", LEAF_TEST)]
    code, out = _attempts(made, commits[2], runs)
    assert code == 0 and out.startswith("EARLIER PR #2"), out


# 2. Kind 7: specs a job names by a runner convention the default test names leave out.


_TS = {
    "web/tsconfig.json": '{"compilerOptions":{"strict":true}}',
    "web/src/shared.ts": "export const shared = 1;\n",
    "web/src/other.ts": "export const other = 1;\n",
    "web/src/shared.test.ts": 'import {shared} from "./shared";\nexport const seen = shared;\n',
    "web/src/other.test.ts": 'import {other} from "./other";\nexport const seen = other;\n',
    "docs/guide.txt": "guide\n",
}

# Where the job's specs are, by the runner's own default naming, and the job's `ts` glob.
SPECS = {
    # Cypress 10 and later: `cypress/e2e/**/*.cy.ts`.
    "cypress-outside-roots": ("web/cypress/e2e/login.cy.ts", ["web/src"], ["web/cypress/**/*.cy.ts"]),
    "cypress-inside-roots": ("web/cypress/e2e/login.cy.ts", ["web"], ["web/cypress/**/*.cy.ts"]),
    # Jest's default `testMatch` includes every file under `__tests__`.
    "jest-tests-folder": ("web/src/__tests__/login.ts", ["web/src"], ["web/src/**/__tests__/**"]),
}


def _spec_repo(tmp_path: Path, case: str) -> Repo:
    spec, roots, globs = SPECS[case]
    depth = len(Path(spec).parent.relative_to("web").parts)
    source = "../" * depth + "src/shared" if not spec.startswith("web/src/") else "../shared"
    files = {**_TS, spec: f'import {{shared}} from "{source}";\nexport const seen = shared;\n'}
    return Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": roots, "tsconfig": "web/tsconfig.json"},
        "jobs": {
            "CI: unit": {"ts": ["web/src/**/*.test.ts"]},
            "CI: e2e": {"ts": globs},
            "CI: docs": {"paths": ["docs/**"]},
        },
    })


@needs_ts
@pytest.mark.parametrize("case", sorted(SPECS))
def test_a_job_s_specs_that_import_a_changed_module_keep_that_job(tmp_path: Path, case: str) -> None:
    """`web/src/shared.ts` is imported by a unit test and by the e2e job's spec. The e2e job
    names its specs in `ts`, as the docs ask, but by the runner's own naming. A change to
    `shared.ts` must run the e2e job, or the whole matrix: the graph does not hold its spec as
    a test, so no change could ever reach it otherwise."""
    made = _spec_repo(tmp_path, case)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/shared.ts": "export const shared = 2;\n"})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: e2e" in _names(plan), plan


@needs_ts
@pytest.mark.parametrize("case", sorted(SPECS))
def test_a_job_s_spec_that_changes_itself_keeps_that_job(tmp_path: Path, case: str) -> None:
    """The control: a change to the spec itself runs its job or the whole matrix."""
    made = _spec_repo(tmp_path, case)
    base = made.git("rev-parse", "HEAD")
    spec = SPECS[case][0]
    made.commit({spec: (made.repo / spec).read_text() + "export const again = 1;\n"})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: e2e" in _names(plan), plan


@needs_ts
def test_a_module_only_unit_tests_import_stays_narrow(tmp_path: Path) -> None:
    """The control: `other.ts`, which no e2e spec imports, runs the unit job alone."""
    made = _spec_repo(tmp_path, "cypress-outside-roots")
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    plan = made.answer("jobs", base)
    assert not plan["whole"] and _names(plan) == {"CI: unit"}, plan


@needs_ts
def test_two_selections_at_once_agree_on_a_job_s_specs(tmp_path: Path) -> None:
    made = _spec_repo(tmp_path, "cypress-inside-roots")
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/shared.ts": "export const shared = 2;\n"})
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda _: made.answer("jobs", base), range(4)))
    assert all(answer == answers[0] for answer in answers), answers
