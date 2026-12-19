"""Breaking tests for pull request 134, round six, second breaker.

The head is unchanged since the first round-six breaker (`6423cd5`). These tests push on the
same two new kinds from other sides, and on runs at once:

- Kind 8, the backtest's `EARLIER`: "a test main's parent failed in every attempt". A parent
  with three attempts whose last one passed the test did not fail it in every attempt; an
  attempt without a test identifier leaves the cause open;
- Kind 7, a job's specs the graph does not hold: Playwright projects often name their specs
  `*.e2e.ts`, which is neither `*.test.*` nor `*.spec.*`;
- two backtests of the same window at once must agree.

Fixture repositories come from `selection_break_134.py` and `selection_review_round6.py`; Go
and TypeScript run for real.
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


def _attempts(made: Repo, merge: str, runs: list[tuple[str, str, str | None]]):
    done = made.python(textwrap.dedent(_ATTEMPTS), json.dumps([[2, merge, merge]]), json.dumps(runs))
    return done.returncode, done.stdout + done.stderr


# 1. Kind 8: what "every attempt" means on main's parent.


@needs_go
def test_a_test_the_parent_s_last_attempt_did_not_fail_is_the_merge_s(tmp_path: Path) -> None:
    """Main's parent failed `./leaf` twice, then a third attempt failed only `./other`: `./leaf`
    passed there. The second merge changed `./other` alone, selected `./other` only, and failed
    `./leaf`. Not every parent attempt failed `./leaf`, so this is the merge's miss (exit 1), not
    `EARLIER` (exit 0)."""
    made, commits = _history(tmp_path)
    runs = [(commits[1], "failure", LEAF_TEST), (commits[1], "failure", LEAF_TEST),
            (commits[1], "failure", OTHER_TEST), (commits[2], "failure", LEAF_TEST)]
    code, out = _attempts(made, commits[2], runs)
    assert "EARLIER PR #2" not in out, out
    assert code == 1 and out.startswith("MISS PR #2"), out


@needs_go
def test_a_parent_attempt_without_a_test_identifier_leaves_the_miss(tmp_path: Path) -> None:
    """The control: one parent attempt failed `./leaf`, the other failed without naming a test.
    What the second attempt failed is unknown, so the merge's failure of `./leaf` stays a miss."""
    made, commits = _history(tmp_path)
    runs = [(commits[1], "failure", LEAF_TEST), (commits[1], "failure", None),
            (commits[2], "failure", LEAF_TEST)]
    code, out = _attempts(made, commits[2], runs)
    assert "EARLIER PR #2" not in out, out
    assert code == 1 and out.startswith("MISS PR #2"), out


@needs_go
def test_a_parent_that_timed_out_and_failed_the_test_is_earlier(tmp_path: Path) -> None:
    """The control: the parent's attempts failed `./leaf` and timed out naming `./leaf`. Both
    count as failing attempts, so `./leaf` failed in every attempt: `EARLIER`, exit 0."""
    made, commits = _history(tmp_path)
    runs = [(commits[1], "failure", LEAF_TEST), (commits[1], "timed_out", LEAF_TEST),
            (commits[2], "failure", LEAF_TEST)]
    code, out = _attempts(made, commits[2], runs)
    assert code == 0 and out.startswith("EARLIER PR #2"), out


@needs_go
def test_two_backtests_at_once_agree(tmp_path: Path) -> None:
    """Two backtests of the same window at once, each with its own snapshot of the merges,
    print the same report and exit the same way."""
    made, commits = _history(tmp_path)
    runs = [(commits[1], "success", None), (commits[2], "failure", LEAF_TEST)]
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: _attempts(made, commits[2], runs), range(2)))
    assert results[0] == results[1], results
    assert results[0][0] == 1 and results[0][1].startswith("MISS PR #2"), results[0]


# 2. Kind 7: a job's specs named `*.e2e.ts`.


_TS = {
    "web/tsconfig.json": '{"compilerOptions":{"strict":true}}',
    "web/src/shared.ts": "export const shared = 1;\n",
    "web/src/other.ts": "export const other = 1;\n",
    "web/src/shared.test.ts": 'import {shared} from "./shared";\nexport const seen = shared;\n',
    "web/src/other.test.ts": 'import {other} from "./other";\nexport const seen = other;\n',
}


def _e2e_repo(tmp_path: Path, spec: str, roots: list[str], globs: list[str]) -> Repo:
    depth = len(Path(spec).parent.relative_to("web").parts)
    files = {**_TS, spec: f'import {{shared}} from "{"../" * depth}src/shared";\n'
                          "export const seen = shared;\n"}
    return Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": roots, "tsconfig": "web/tsconfig.json"},
        "jobs": {
            "CI: unit": {"ts": ["web/src/**/*.test.ts"]},
            "CI: e2e": {"ts": globs},
        },
    })


@needs_ts
def test_a_job_s_e2e_specs_that_import_a_changed_module_keep_that_job(tmp_path: Path) -> None:
    """The e2e job names its specs `web/e2e/**/*.e2e.ts`, inside `ts.roots`. Its spec imports
    `web/src/shared.ts`. A change to `shared.ts` must run the e2e job or the whole matrix."""
    made = _e2e_repo(tmp_path, "web/e2e/login.e2e.ts", ["web"], ["web/e2e/**/*.e2e.ts"])
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/shared.ts": "export const shared = 2;\n"})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: e2e" in _names(plan), plan


@needs_ts
def test_a_job_s_spec_outside_the_roots_runs_whole(tmp_path: Path) -> None:
    """The control, the case round six fixed: the e2e job's spec is `*.spec.ts` outside
    `ts.roots`. The matrix runs whole."""
    made = _e2e_repo(tmp_path, "web/e2e/login.spec.ts", ["web/src"], ["web/e2e/**/*.spec.ts"])
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/shared.ts": "export const shared = 2;\n"})
    plan = made.answer("jobs", base)
    assert plan["whole"], plan
    assert any("does not hold" in reason for reason in plan["reasons"]), plan
