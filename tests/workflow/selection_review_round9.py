"""Property-style tests for round nine's kinds of mistake.

- Kind 9, a configured setup file the graph does not read: a name a runner resolves that is
  not the script's file name. A `ts.whole` config's `setupFiles` names a script by its file
  name, without its extension, with another script extension (`./setup.js` for `setup.ts`),
  by its folder (`./setup` for `setup/index.ts`) or by a folder whose `package.json` names it.
  In each form, wherever the script sits, a module it imports runs the suite and the matrix
  whole, and the backtest counts a failure that change caused as a hit.
- Kind 8, the failure's identity: a `Shipline failing test` note without the test's name is
  the same for every failure of its package or spec wherever it sits, so it never matches the
  parent's; with the name, the same note does.

Fixture repositories come from `selection_break_134.py`; Go and TypeScript run for real.
"""

from __future__ import annotations

import json
import os
import shutil
import textwrap
from pathlib import Path, PurePosixPath

import pytest

from workflow.selection_break_134 import Repo, _names
from workflow.selection_break_134_round8 import _TS_RUNS
from workflow.selection_review_round8 import _backtests, _history

needs_go = pytest.mark.skipif(not shutil.which("go"), reason="Go is not installed")
needs_ts = pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("node")),
                              reason="TypeScript is not installed")
REPOSITORY = "example-org/example-app"

# 1. Kind 9: every name a runner resolves to a setup script.

# Each form: the name the config gives, relative to its folder, and the script it resolves to.
FORMS = {
    "file": ("setup.ts", "setup.ts"),
    "no-extension": ("setup", "setup.ts"),
    "js-for-ts": ("setup.js", "setup.ts"),
    "mjs-for-mts": ("setup.mjs", "setup.mts"),
    "folder": ("setup", "setup/index.ts"),
    "folder-slash": ("setup/", "setup/index.ts"),
    "folder-index-js": ("setup", "setup/index.js"),
    "folder-package": ("setup", "setup/lib/main.ts"),
}
# The folder that holds the setup, relative to `web/`: inside `ts.roots` (`web/src`), beside
# them and at the top of the repository.
PLACES = ["src/test", "test", "../tools/test"]
RUNNERS = {
    "jest": ("web/jest.config.ts", 'export default {{setupFilesAfterEnv: ["<rootDir>/{name}"]}};\n'),
    "vitest": ("web/vitest.config.ts", 'export default {{test: {{setupFiles: ["./{name}"]}}}};\n'),
}


def _config(whole: list[str]) -> dict:
    return {
        "repository": REPOSITORY,
        "ts": {"roots": ["web/src"], "tsconfig": "web/tsconfig.json", "whole": whole},
        "jobs": {"CI: unit": {"shards": [{"ts": ["web/src/other.test.ts"]},
                                         {"ts": ["web/src/plain.test.ts"]}]},
                 "CI: docs": {"paths": ["docs/**"]}},
    }


def _repo(tmp_path: Path, form: str, place: str, runner: str) -> Repo:
    name, script = FORMS[form]
    folder = os.path.normpath(f"web/{place}")
    path = f"{folder}/{script}"
    target = os.path.relpath("web/src/other", os.path.dirname(path))
    config, text = RUNNERS[runner]
    files = {
        "web/tsconfig.json": '{"compilerOptions":{"strict":true,"allowJs":true},'
                             '"include":["**/*.ts","**/*.mts","**/*.js"]}',
        "web/src/other.ts": "export const other = 1;\n",
        "web/src/plain.ts": "export const plain = 1;\n",
        # A test imports the module too, so without setup the change would select it alone.
        "web/src/other.test.ts": 'import {other} from "./other";\nexport const seen = other;\n',
        "web/src/plain.test.ts": 'import {plain} from "./plain";\nexport const seen = plain;\n',
        config: text.format(name=os.path.relpath(f"{folder}/{name}", "web") + ("/" if name.endswith("/") else "")),
        path: f'import {{other}} from "{target}";\nexport const ready = other;\n',
    }
    if form == "folder-package":
        files[f"{folder}/setup/package.json"] = '{"name": "example-setup", "main": "lib/main.ts"}\n'
    return Repo(tmp_path, files, _config([config]))


@needs_ts
@pytest.mark.parametrize("runner", sorted(RUNNERS))
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("form", sorted(FORMS))
def test_a_module_any_resolved_setup_imports_runs_everything(
        tmp_path: Path, form: str, place: str, runner: str) -> None:
    """A change to a module the setup imports reaches every test: whole, and every unit shard."""
    made = _repo(tmp_path, form, place, runner)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    suite = made.answer("ts", base)
    assert suite["whole"], suite
    plan = made.answer("jobs", base)
    assert plan["whole"] or {"CI: unit (1 of 2)", "CI: unit (2 of 2)"} <= _names(plan), plan


@needs_ts
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("form", sorted(FORMS))
def test_a_module_no_setup_imports_stays_narrow(tmp_path: Path, form: str, place: str) -> None:
    """The control: a module neither setup nor another test imports stays narrow."""
    made = _repo(tmp_path, form, place, "jest")
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/plain.ts": "export const plain = 2;\n"})
    suite = made.answer("ts", base)
    assert not suite["whole"] and suite["tests"] == ["web/src/plain.test.ts"], suite


@needs_ts
@pytest.mark.parametrize("form", sorted(FORMS))
def test_the_backtest_counts_a_failure_any_resolved_setup_change_caused_as_a_hit(
        tmp_path: Path, form: str) -> None:
    """The backtest replays the historical tree with the same reading: a failure of a test
    that does not import the changed module, which the setup imports, is a hit (exit 0)."""
    made = _repo(tmp_path, form, "test", "vitest")
    parent = made.git("rev-parse", "HEAD")
    merged = made.commit({"web/src/other.ts": "export const other = 2;\n"})
    note = {"path": "web/src/plain.test.ts", "start_line": 1, "end_line": 1, "annotation_level": "failure",
            "title": "plain", "message": "expected 1"}
    runs = [(parent, "success", []), (merged, "failure", [note])]
    done = made.python(textwrap.dedent(_TS_RUNS), json.dumps([[3, merged, merged]]), json.dumps(runs))
    assert done.returncode == 0, done.stderr
    code = int(done.stdout.rsplit("@@ ", 1)[1].split()[0])
    assert code == 0 and "MISS" not in done.stdout, done.stdout


# 2. Kind 8: a selector note without the test's name matches nothing, wherever it sits.

def _note(path: str | None, line: int | None, **extra) -> dict:
    return {"path": path, "start_line": line, "end_line": line, "start_column": None, "end_column": None,
            "annotation_level": "failure", "title": "Shipline failing test",
            "message": json.dumps({"selector": "go", "test": "./leaf", **extra})}


NOTE_PLACES = [(None, None), (".github", 1), ("server/leaf/leaf_test.go", 1),
               ("server/leaf/leaf_test.go", 7), ("server/leaf/leaf.go", 1)]
NAMES = [{}, {"name": ""}, {"name": "  "}, {"name": None}, {"name": 3}, {"name": "TestV"}]


@needs_go
def test_a_selector_note_is_earlier_exactly_when_it_names_its_test(tmp_path: Path) -> None:
    """Main's parent failed `./leaf` and the next merge changed `./other` only. The same note on
    both, in one or two parent attempts, is `EARLIER` (exit 0) exactly when it carries a
    non-empty test name; otherwise the merge's failure is its own, a miss (exit 1)."""
    made, commits = _history(tmp_path)
    cases, expected = [], []
    for path, line in NOTE_PLACES:
        for extra in NAMES:
            note = _note(path, line, **extra)
            for attempts in (1, 2):
                cases.append([*[(commits[1], "failure", [dict(note)])] * attempts,
                              (commits[2], "failure", [dict(note)])])
                named = isinstance(extra.get("name"), str) and bool(extra["name"].strip())
                expected.append(((path, line, json.dumps(extra), attempts), named))
    found = _backtests(made, [[2, commits[2], commits[2]]], cases)
    wrong = [(label, code, out.splitlines()[:1]) for (label, earlier), (code, out) in zip(expected, found)
             if not ((code == 0 and out.startswith("EARLIER PR #2")) if earlier
                     else (code == 1 and out.startswith("MISS PR #2")))]
    assert not wrong, wrong


# 3. Kind 9: every other way a runner config names its setup.

_SETUP = 'import {{other}} from "{target}";\nexport const ready = other;\n'


def _setup(path: str) -> str:
    target = os.path.relpath("web/src/other", os.path.dirname(path))
    return _SETUP.format(target=target if target.startswith(".") else f"./{target}")


# Each layout: the `ts.whole` config and the files beside the base fixture that name and hold
# the setup.
LAYOUTS = {
    **{f"name-{label}": {"web/vitest.config.ts": f'export default {{test: {{setupFiles: ["./test/{name}"]}}}};\n',
                         f"web/test/{name}": _setup(f"web/test/{name}")}
       for label, name in [("at", "@setup.ts"), ("plus", "setup+env.ts"), ("tilde", "~setup.ts"),
                           ("space", "global setup.ts"), ("accent", "réglage.ts"),
                           ("marked", "setup.e2e.ts")]},
    "folder-at": {"web/vitest.config.ts": 'export default {test: {setupFiles: ["./test/@setup"]}};\n',
                  "web/test/@setup/index.ts": _setup("web/test/@setup/index.ts")},
    "base-config": {"web/jest.config.ts": 'import base from "./jest.base";\nexport default {...base};\n',
                    "web/jest.base.ts": 'export default {setupFilesAfterEnv: ["<rootDir>/test/setup.ts"]};\n',
                    "web/test/setup.ts": _setup("web/test/setup.ts")},
    "preset-folder": {"web/jest.config.ts": 'export default {preset: "<rootDir>/presets/app"};\n',
                      "web/presets/app/jest-preset.js": 'module.exports = {setupFiles: ["<rootDir>/test/boot.ts"]};\n',
                      "web/test/boot.ts": _setup("web/test/boot.ts")},
    "package-name": {"web/jest.config.ts": 'export default {setupFilesAfterEnv: ["@example/jest-setup"]};\n',
                     "tools/setup-kit/package.json": '{"name": "@example/jest-setup", "main": "index.ts"}\n',
                     "tools/setup-kit/index.ts": _setup("tools/setup-kit/index.ts")},
    "package-main-outside": {"web/vitest.config.ts": 'export default {test: {setupFiles: ["./test/kit"]}};\n',
                             "web/test/kit/package.json": '{"main": "../shared/boot.ts"}\n',
                             "web/test/shared/boot.ts": _setup("web/test/shared/boot.ts")},
    "imported-options": {"web/vitest.config.ts": 'import {options} from "./shared-options";\n'
                                                 'export default {test: options};\n',
                         "web/shared-options.ts": 'export const options = {setupFiles: ["./test/setup.ts"]};\n',
                         "web/test/setup.ts": _setup("web/test/setup.ts")},
    "imported-twice": {"web/vitest.config.ts": 'import {options} from "./vitest.shared";\n'
                                               'export default {test: options};\n',
                       "web/vitest.shared.ts": 'import {files} from "./test-files";\n'
                                               'export const options = {setupFiles: files};\n',
                       "web/test-files.ts": 'export const files = ["./test/setup.ts"];\n',
                       "web/test/setup.ts": _setup("web/test/setup.ts")},
    "own-folder": {"web/jest.config.ts": 'export default {setupFiles: ["<rootDir>"]};\n',
                   "web/index.ts": _setup("web/index.ts")},
}


def _layout_repo(tmp_path: Path, layout: str) -> Repo:
    files = dict(LAYOUTS[layout])
    config = next(path for path in files if PurePosixPath(path).name.startswith(("jest.config", "vitest.config")))
    base = {
        "web/tsconfig.json": '{"compilerOptions":{"strict":true,"allowJs":true},"include":["**/*.ts","**/*.js"]}',
        "web/src/other.ts": "export const other = 1;\n",
        "web/src/plain.ts": "export const plain = 1;\n",
        "web/src/other.test.ts": 'import {other} from "./other";\nexport const seen = other;\n',
        "web/src/plain.test.ts": 'import {plain} from "./plain";\nexport const seen = plain;\n',
    }
    return Repo(tmp_path, {**base, **files}, _config([config]))


@needs_ts
@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_a_module_a_setup_named_in_any_way_imports_runs_everything(tmp_path: Path, layout: str) -> None:
    """A setup script named with any character, through a base config or a preset, by a
    package's name or a `main` outside its folder, or as the runner's own folder: a change to a
    module it imports runs whole and every unit shard."""
    made = _layout_repo(tmp_path, layout)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    suite = made.answer("ts", base)
    assert suite["whole"], suite
    plan = made.answer("jobs", base)
    assert plan["whole"] or {"CI: unit (1 of 2)", "CI: unit (2 of 2)"} <= _names(plan), plan


@needs_ts
@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_a_module_no_setup_named_in_any_way_imports_stays_narrow(tmp_path: Path, layout: str) -> None:
    """The control: a module no setup imports stays narrow in each layout."""
    made = _layout_repo(tmp_path, layout)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/plain.ts": "export const plain = 2;\n"})
    suite = made.answer("ts", base)
    assert not suite["whole"] and suite["tests"] == ["web/src/plain.test.ts"], suite


# 4. Kind 8, report accuracy: a named selector note is its selector, test and name.

@needs_go
def test_a_named_note_is_earlier_however_its_message_is_spelled(tmp_path: Path) -> None:
    """The same named failure, with its message's keys reordered, spaced or extended, or at
    another place, is `EARLIER`; another name is still a miss."""
    made, commits = _history(tmp_path)
    before = _note(None, None, name="TestV")
    afters = [({**before, "message": json.dumps({"name": "TestV", "test": "./leaf", "selector": "go"})}, True),
              ({**before, "message": '{"selector": "go",  "test": "./leaf", "name": "TestV"}'}, True),
              ({**before, "message": json.dumps({"selector": "go", "test": "./leaf", "name": "TestV",
                                                  "seconds": 0.2})}, True),
              ({**before, "path": "server/leaf/leaf_test.go", "start_line": 4, "end_line": 4}, True),
              (_note(None, None, name="TestW"), False)]
    cases = [[(commits[1], "failure", [before]), (commits[2], "failure", [after])] for after, _ in afters]
    found = _backtests(made, [[2, commits[2], commits[2]]], cases)
    wrong = [(index, code, out.splitlines()[:1]) for index, ((_, earlier), (code, out)) in enumerate(zip(afters, found))
             if not ((code == 0 and out.startswith("EARLIER PR #2")) if earlier
                     else (code == 1 and out.startswith("MISS PR #2")))]
    assert not wrong, wrong
