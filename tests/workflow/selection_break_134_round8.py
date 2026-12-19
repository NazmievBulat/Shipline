"""Breaking tests for pull request 134, round eight.

Round eight fixed the seventh breaker's findings:

- Kind 9: a script `ts.whole` matches, or that a `ts.whole` file names by its file name, with or
  without its extension, is read by the graph wherever it is and counts as setup. These tests
  push on names a runner resolves that are not a file name: a setup folder resolved to its
  `index.ts` (`setupFiles: ["./test/setup"]`), on a CommonJS setup script, on two selections at
  once and on the backtest's historical trees;
- Kind 8: a failure on main's parent is the same failure only when the note is the same. A
  `Shipline failing test` note without a name, at no file, matches nothing. These tests push on
  the same note at its test file, as GitHub's `::error file=...` command writes it (line 1):
  it is the same for every failing case of that file too.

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
from workflow.selection_review_round8 import _backtests, _history

needs_go = pytest.mark.skipif(not shutil.which("go"), reason="Go is not installed")
needs_ts = pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("node")),
                              reason="TypeScript is not installed")
REPOSITORY = "example-org/example-app"


# 1. Kind 9: a setup script a runner config names by its folder.

def _base_files() -> dict[str, str]:
    return {
        "web/tsconfig.json": '{"compilerOptions":{"strict":true,"allowJs":true},"include":["**/*.ts","**/*.js"]}',
        "web/src/other.ts": "export const other = 1;\n",
        "web/src/plain.ts": "export const plain = 1;\n",
        # A test imports the module too, so without setup the change would select it alone.
        "web/src/other.test.ts": 'import {other} from "./other";\nexport const seen = other;\n',
        "web/src/plain.test.ts": 'import {plain} from "./plain";\nexport const seen = plain;\n',
    }


def _config(whole: list[str]) -> dict:
    return {
        "repository": REPOSITORY,
        "ts": {"roots": ["web/src"], "tsconfig": "web/tsconfig.json", "whole": whole},
        "jobs": {"CI: unit": {"shards": [{"ts": ["web/src/other.test.ts"]},
                                         {"ts": ["web/src/plain.test.ts"]}]},
                 "CI: docs": {"paths": ["docs/**"]}},
    }


# Where the setup folder is, relative to `web/`: inside the roots or beside them.
FOLDERS = ["src/test/setup", "test/setup"]
# Jest and Vitest both resolve a setup path that names a folder to its `index` script, as
# Node.js resolves `require("./test/setup")`.
FOLDER_CONFIGS = {
    "jest": ("web/jest.config.ts", 'export default {{setupFilesAfterEnv: ["<rootDir>/{folder}"]}};\n'),
    "vitest": ("web/vitest.config.ts", 'export default {{test: {{setupFiles: ["./{folder}"]}}}};\n'),
}


def _folder_repo(tmp_path: Path, folder: str, runner: str) -> Repo:
    config, text = FOLDER_CONFIGS[runner]
    index = f"web/{folder}/index.ts"
    depth = len(Path(index).parent.parts) - 1  # up to web/
    files = {**_base_files(),
             config: text.format(folder=folder),
             index: f'import {{other}} from "{"../" * depth}src/other";\nexport const ready = other;\n'}
    return Repo(tmp_path, files, _config([config]))


@needs_ts
@pytest.mark.parametrize("runner", sorted(FOLDER_CONFIGS))
@pytest.mark.parametrize("folder", FOLDERS)
def test_a_module_a_setup_folder_s_index_imports_runs_everything(tmp_path: Path, folder: str, runner: str) -> None:
    """`setupFiles: ["./test/setup"]` runs `test/setup/index.ts` before every test. A change to
    a module it imports reaches every test: the suite runs whole and the matrix runs every
    unit shard. A narrow answer drops `plain.test.ts`, which the changed setup runs before."""
    made = _folder_repo(tmp_path, folder, runner)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    suite = made.answer("ts", base)
    assert suite["whole"], suite
    plan = made.answer("jobs", base)
    assert plan["whole"] or {"CI: unit (1 of 2)", "CI: unit (2 of 2)"} <= _names(plan), plan


@needs_ts
@pytest.mark.parametrize("folder", FOLDERS)
def test_a_module_no_setup_imports_stays_narrow_beside_a_setup_folder(tmp_path: Path, folder: str) -> None:
    """The control: a module neither setup nor another test imports stays narrow."""
    made = _folder_repo(tmp_path, folder, "jest")
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/plain.ts": "export const plain = 2;\n"})
    suite = made.answer("ts", base)
    assert not suite["whole"] and suite["tests"] == ["web/src/plain.test.ts"], suite


# 2. Kind 9: a CommonJS setup script a config names, beside the roots.

def _cjs_repo(tmp_path: Path) -> Repo:
    files = {**_base_files(),
             "web/jest.config.js": 'module.exports = {setupFiles: ["<rootDir>/test/setup.js"]};\n',
             "web/test/setup.js": 'const {other} = require("../src/other");\nmodule.exports = {ready: other};\n'}
    return Repo(tmp_path, files, _config(["web/jest.config.js"]))


@needs_ts
def test_a_module_a_commonjs_setup_script_requires_runs_everything(tmp_path: Path) -> None:
    """Jest's `setupFiles` names `test/setup.js`, which `require`s the module. A change to it
    runs before every test: whole, or every unit shard."""
    made = _cjs_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    suite = made.answer("ts", base)
    assert suite["whole"], suite
    plan = made.answer("jobs", base)
    assert plan["whole"] or {"CI: unit (1 of 2)", "CI: unit (2 of 2)"} <= _names(plan), plan


# 3. Two selections at once over a named setup script.

@needs_ts
def test_four_selections_at_once_agree_on_a_named_setup(tmp_path: Path) -> None:
    """Four `select ts` and four `select jobs` at once on one checkout give the same answers,
    and each is whole."""
    made = _folder_repo(tmp_path, "test/setup", "vitest")
    made.write({"web/test/setup/index.ts": 'import {other} from "../../src/other";\nexport const ready = other;\n',
                "web/test/setup.ts": 'import {other} from "../src/other";\nexport const ready = other;\n'})
    made.commit({"web/vitest.config.ts": 'export default {test: {setupFiles: ["./test/setup.ts"]}};\n'})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    with ThreadPoolExecutor(8) as pool:
        suites = list(pool.map(lambda _: made.answer("ts", base), range(4)))
        plans = list(pool.map(lambda _: made.answer("jobs", base), range(4)))
    assert all(suite == suites[0] for suite in suites), suites
    assert all(plan == plans[0] for plan in plans), plans
    assert suites[0]["whole"], suites[0]


# 4. Kind 8: a nameless selector note at its test file.

def _file_note(path: str, test: str) -> dict:
    """The selector's own note as `::error file=<path>,title=Shipline failing test::<json>`
    writes it: at the file, on line 1, with no test name."""
    return {"path": path, "start_line": 1, "end_line": 1, "start_column": None, "end_column": None,
            "annotation_level": "failure", "title": "Shipline failing test",
            "message": json.dumps({"selector": "go", "test": test})}


@needs_go
@pytest.mark.parametrize("attempts", [1, 2])
def test_a_nameless_note_at_its_test_file_is_never_earlier(tmp_path: Path, attempts: int) -> None:
    """Main's parent (which changed `./leaf`) failed `TestV` in `leaf_test.go`; the next merge
    changed `./other` only and broke `TestV2`, another test of the same file. The CI writes the
    selector's note without a name, at the file. Both notes read the same, as they would for
    any failing case of that file, so they cannot show that the parent already failed it: the
    merge's failure is its own and `./leaf` was not selected, a miss (exit 1), not `EARLIER`."""
    made, commits = _history(tmp_path)
    note = _file_note("server/leaf/leaf_test.go", "./leaf")
    case = [*[(commits[1], "failure", [dict(note)])] * attempts, (commits[2], "failure", [dict(note)])]
    [(code, out)] = _backtests(made, [[2, commits[2], commits[2]]], [case])
    assert code == 1 and out.startswith("MISS PR #2"), out


@needs_go
def test_a_named_note_at_its_test_file_is_still_earlier(tmp_path: Path) -> None:
    """The control: the same note naming its case is one failure, `EARLIER`, exit 0."""
    made, commits = _history(tmp_path)
    note = _file_note("server/leaf/leaf_test.go", "./leaf")
    note["message"] = json.dumps({"selector": "go", "test": "./leaf", "name": "TestV"})
    case = [(commits[1], "failure", [dict(note)]), (commits[2], "failure", [dict(note)])]
    [(code, out)] = _backtests(made, [[2, commits[2], commits[2]]], [case])
    assert code == 0 and out.startswith("EARLIER PR #2"), out


# 5. Kind 9 in the backtest: the historical tree's named setup.

_TS_RUNS = """\
    import json, sys
    import select_backtest as backtest, workflow_config
    pulls, runs = json.loads(sys.argv[2]), json.loads(sys.argv[3])
    def api(path, key=None):
        if "/check-runs?filter=all" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            return [{"id": at, "name": "CI: unit", "conclusion": conclusion,
                     "check_suite": {"id": 7}} for at, (run, conclusion, _) in enumerate(runs) if run == sha]
        if "/annotations" in path:
            return runs[int(path.split("/check-runs/")[1].split("/")[0])][2]
        if path.endswith("/check-suites/7"):
            return {"head_branch": "main"}
        raise AssertionError(path)
    config = workflow_config.load(runner_settings=False)
    print("@@", backtest.run(config, pulls, api, root=config.main), flush=True)
    """


@needs_ts
@pytest.mark.parametrize("named", ["file", "folder"])
def test_the_backtest_counts_a_failure_a_named_setup_change_caused_as_a_hit(tmp_path: Path, named: str) -> None:
    """A merge changes `web/src/other.ts`, which the setup script a `ts.whole` config names
    imports; `plain.test.ts`, which does not import it, fails. Setup runs before it, so the
    selection runs whole and the replay is a hit (exit 0), never a miss."""
    if named == "file":
        made = Repo(tmp_path, {**_base_files(),
                               "web/vitest.config.ts": 'export default {test: {setupFiles: ["./test/setup.ts"]}};\n',
                               "web/test/setup.ts": 'import {other} from "../src/other";\nexport const ready = other;\n'},
                    _config(["web/vitest.config.ts"]))
    else:
        made = _folder_repo(tmp_path, "test/setup", "vitest")
    parent = made.git("rev-parse", "HEAD")
    merged = made.commit({"web/src/other.ts": "export const other = 2;\n"})
    note = {"path": "web/src/plain.test.ts", "start_line": 1, "end_line": 1, "annotation_level": "failure",
            "title": "plain", "message": "expected 1"}
    runs = [(parent, "success", []), (merged, "failure", [note])]
    done = made.python(textwrap.dedent(_TS_RUNS), json.dumps([[3, merged, merged]]), json.dumps(runs))
    assert done.returncode == 0, done.stderr
    out = done.stdout
    code = int(out.rsplit("@@ ", 1)[1].split()[0])
    assert code == 0 and "MISS" not in out, out
