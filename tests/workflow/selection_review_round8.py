"""Property-style tests for round eight's kinds of mistake.

- Kind 9: a configured setup file the graph does not read. A `ts.whole` script, or a script a
  `ts.whole` file names, runs before every test wherever it sits, so a module it imports,
  directly or in turn, runs the suite and the matrix whole, whether the script is inside
  `ts.roots` or not.
- Kind 8, the failure's identity: a failure on main's parent is the merge's own unless the
  parent showed the very same note. A Go test file names a package, and two notes in one
  package, or one file, are two failures; a note naming only a package matches none.
- Kind 8, evidence that is none: GitHub's own note on every failed job ("Process completed
  with exit code N.") repeats the check's conclusion and changes no outcome.

Fixture repositories come from `selection_break_134.py`; Go and TypeScript run for real.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from workflow.selection_break_134 import SCRIPTS, Repo, _names

needs_go = pytest.mark.skipif(not shutil.which("go"), reason="Go is not installed")
needs_ts = pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("node")),
                              reason="TypeScript is not installed")
REPOSITORY = "example-org/example-app"

# 1. Kind 9: a `ts.whole` script wherever it is.

# Where the setup script sits, with `ts.roots` at `web/src`: inside the roots, beside them,
# at the top of the repository and in a folder of its own.
SETUP_PLACES = ["web/src/setup.ts", "web/setup.ts", "setup.ts", "tools/test/setup.ts"]
# How it reaches the module: directly, through a helper beside it, or through a helper in the
# roots. The changed module is in the roots or outside them.
CHAINS = ["direct", "helper-beside", "helper-in-roots"]
TARGETS = ["web/src/other.ts", "web/lib/other.ts"]


def _import(source: str, target: str) -> str:
    relative = Path(*[".."] * (len(Path(source).parent.parts)), Path(target).with_suffix("")).as_posix()
    return relative if relative.startswith(".") else "./" + relative


def _setup_repo(tmp_path: Path, place: str, chain: str, target: str, glob: bool) -> Repo:
    files = {
        "web/tsconfig.json": '{"compilerOptions":{"strict":true},"include":["**/*.ts"]}',
        "web/src/shared.ts": "export const shared = 1;\n",
        "web/src/shared.test.ts": 'import {shared} from "./shared";\nexport const seen = shared;\n',
        "web/src/plain.ts": "export const plain = 1;\n",
        "web/src/plain.test.ts": 'import {plain} from "./plain";\nexport const seen = plain;\n',
        target: "export const other = 1;\n",
        # A test imports the module too, so the graph holds it and only setup makes it whole.
        "web/src/other.test.ts": f'import {{other}} from "{_import("web/src/other.test.ts", target)}";\n'
                                 'export const seen = other;\n',
    }
    if chain == "direct":
        files[place] = f'import {{other}} from "{_import(place, target)}";\nexport const ready = other;\n'
    else:
        helper = (Path(place).parent / "helper.ts").as_posix() if chain == "helper-beside" else "web/src/setup_helper.ts"
        files[helper] = f'import {{other}} from "{_import(helper, target)}";\nexport const helped = other;\n'
        files[place] = f'import {{helped}} from "{_import(place, helper)}";\nexport const ready = helped;\n'
    folder = Path(place).parent.as_posix()
    whole = [("" if folder == "." else folder + "/") + "**/setup.ts"] if glob else [place]
    return Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web/src"], "tsconfig": "web/tsconfig.json", "whole": whole},
        "jobs": {"CI: unit": {"shards": [{"ts": ["web/src/shared.test.ts"]},
                                         {"ts": ["web/src/plain.test.ts"]},
                                         {"ts": ["web/src/other.test.ts"]}]},
                 "CI: docs": {"paths": ["docs/**"]}},
    })


@needs_ts
@pytest.mark.parametrize("glob", [False, True], ids=["named", "glob"])
@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("chain", CHAINS)
@pytest.mark.parametrize("place", SETUP_PLACES)
def test_a_module_any_whole_script_imports_runs_everything(
        tmp_path: Path, place: str, chain: str, target: str, glob: bool) -> None:
    """A change to a module the `ts.whole` script imports, directly or in turn, runs the
    suite whole and the matrix whole or every unit shard, wherever the script is. A test
    imports the module too, so without the script it would select that test alone."""
    made = _setup_repo(tmp_path, place, chain, target, glob)
    base = made.git("rev-parse", "HEAD")
    made.commit({target: "export const other = 2;\n"})
    suite = made.answer("ts", base)
    assert suite["whole"], suite
    plan = made.answer("jobs", base)
    assert plan["whole"] or {f"CI: unit ({shard} of 3)" for shard in (1, 2, 3)} <= _names(plan), plan


@needs_ts
@pytest.mark.parametrize("place", SETUP_PLACES)
def test_a_module_no_whole_script_imports_stays_narrow(tmp_path: Path, place: str) -> None:
    """The control: reading the setup script, wherever it is, keeps a module it does not
    import narrow, in the suite and in the matrix."""
    made = _setup_repo(tmp_path, place, "direct", "web/src/other.ts", False)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/plain.ts": "export const plain = 2;\n"})
    suite = made.answer("ts", base)
    assert not suite["whole"] and suite["tests"] == ["web/src/plain.test.ts"], suite
    plan = made.answer("jobs", base)
    assert not plan["whole"] and _names(plan) == {"CI: unit (2 of 3)"}, plan


# 2. Kind 8: what a failure on main's parent is.

_GO = {
    "server/go.mod": "module example-app\n\ngo 1.21\n",
    "server/leaf/leaf.go": "package leaf\nconst V = 1\n",
    "server/leaf/leaf_test.go": 'package leaf\nimport "testing"\nfunc TestV(t *testing.T) {}\n',
    "server/leaf/extra_test.go": 'package leaf\nimport "testing"\nfunc TestW(t *testing.T) {}\n',
    "server/other/other.go": "package other\nconst V = 1\n",
    "server/other/other_test.go": 'package other\nimport "testing"\nfunc TestV(t *testing.T) {}\n',
}

_RUNS = """\
    import json, sys
    import select_backtest as backtest, workflow_config
    pulls, cases = json.loads(sys.argv[2]), json.loads(sys.argv[3])
    for runs in cases:
        def api(path, key=None, runs=runs):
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
        code = backtest.run(config, pulls, api, root=config.main)
        print("@@", code, flush=True)
    """


def _history(tmp_path: Path) -> tuple[Repo, list[str]]:
    made = Repo(tmp_path, _GO, {"repository": REPOSITORY, "go": {"module": "server"},
                                "jobs": {"CI: server tests": {"go": ["**"]}}})
    commits = [made.git("rev-parse", "HEAD")]
    commits.append(made.commit({"server/leaf/leaf.go": "package leaf\nconst V = 2\n"}, "Leaf"))
    commits.append(made.commit({"server/other/other.go": "package other\nconst V = 2\n"}, "Other"))
    return made, commits


def _backtests(made: Repo, pulls: list[list], cases: list) -> list[tuple[int, str]]:
    """Each case's exit code and output, from one process."""
    done = made.python(textwrap.dedent(_RUNS), json.dumps(pulls), json.dumps(cases))
    assert done.returncode == 0, done.stderr
    found, lines = [], []
    for line in done.stdout.splitlines():
        if line.startswith("@@ "):
            found.append((int(line.split()[1]), "\n".join(lines)))
            lines = []
        else:
            lines.append(line)
    assert len(found) == len(cases), done.stdout + done.stderr
    return found


NOTE = {"path": "server/leaf/leaf_test.go", "annotation_level": "failure", "start_line": 3,
        "end_line": 3, "start_column": 1, "end_column": 9, "title": "TestV", "message": "want 1, got 2"}
SHIPLINE_NOTE = {"title": "Shipline failing test", "annotation_level": "failure",
                 "message": json.dumps({"selector": "go", "test": "./leaf", "name": "TestV"})}
# Each field of a note changed alone: another file of the package, another line or column, another
# test, another message; and the selector's own note naming another test of the package.
CHANGED = [
    ("path", "server/leaf/extra_test.go"), ("start_line", 9), ("end_line", 9), ("start_column", 4),
    ("end_column", 2), ("title", "TestW"), ("message", "want 1, got 3"),
]


def _variants() -> list[tuple[str, dict, dict]]:
    found = [(f"{field}", NOTE, {**NOTE, field: value}) for field, value in CHANGED]
    found.append(("shipline-name", SHIPLINE_NOTE,
                  {**SHIPLINE_NOTE, "message": json.dumps({"selector": "go", "test": "./leaf", "name": "TestW"})}))
    return found


@needs_go
def test_a_failure_is_earlier_only_when_the_parent_showed_the_very_same_note(tmp_path: Path) -> None:
    """Main's parent (the first merge, which changed `./leaf`) failed a note in each of one or
    two attempts. The second merge changed `./other` only and failed a note in `./leaf`. With
    the same note it is `EARLIER`, exit 0; with any field of the note changed it is a new
    failure the selection missed, exit 1."""
    made, commits = _history(tmp_path)
    cases, expected = [], []
    for label, before, after in [("same", NOTE, NOTE), ("same-shipline", SHIPLINE_NOTE, SHIPLINE_NOTE),
                                 *_variants()]:
        for attempts in (1, 2):
            cases.append([*[(commits[1], "failure", [before])] * attempts, (commits[2], "failure", [after])])
            expected.append((label, attempts, label.startswith("same")))
    found = _backtests(made, [[2, commits[2], commits[2]]], cases)
    wrong = []
    for (label, attempts, earlier), (code, out) in zip(expected, found):
        good = (code == 0 and out.startswith("EARLIER PR #2")) if earlier else (code == 1 and out.startswith("MISS PR #2"))
        if not good:
            wrong.append((label, attempts, code, out.splitlines()[:2]))
    assert not wrong, wrong


@needs_go
def test_a_note_failing_beside_the_parent_s_note_is_still_the_merge_s(tmp_path: Path) -> None:
    """The parent failed one note in every attempt; the merge failed that note and one more of
    the same package. The second is the merge's own and its package was not selected: a miss."""
    made, commits = _history(tmp_path)
    cases = [[(commits[1], "failure", [NOTE]), (commits[2], "failure", [NOTE, {**NOTE, field: value}])]
             for field, value in CHANGED]
    found = _backtests(made, [[2, commits[2], commits[2]]], cases)
    wrong = [(field, code, out.splitlines()[:2]) for (field, _), (code, out) in zip(CHANGED, found)
             if not (code == 1 and out.startswith("MISS PR #2"))]
    assert not wrong, wrong


# 3. Kind 8: GitHub's own note is no evidence.

def _github(code: int) -> dict:
    return {"path": ".github", "annotation_level": "failure", "title": "",
            "message": f"Process completed with exit code {code}."}


# GitHub's runner notes on a failed step, for a shell step and a container action, with
# Windows' negative exit codes too.
GITHUB_NOTES = [*(_github(code) for code in (1, 2, 127, 255, -1073741819)),
                *({"path": ".github", "annotation_level": "failure", "title": "",
                   "message": f"Docker run failed with exit code {code}"} for code in (1, 125))]


@needs_go
def test_github_s_exit_code_note_never_changes_an_outcome(tmp_path: Path) -> None:
    """Five scenarios, with and without GitHub's own notes: a hit (the
    parent passed, the merge changed and failed `./leaf`), a miss (the merge changed `./other`
    and failed `./leaf`), an earlier failure, a failure naming no test (unverified, exit 2) and
    a failure the parent has no result for (a miss: a test left out is still one), each with
    each of GitHub's runner notes. Each gives the same exit code and the
    same first line with the note as without it."""
    made, commits = _history(tmp_path)
    leaf = [dict(NOTE)]
    scenarios = {
        "hit": ([1, commits[1], commits[1]], [(commits[0], "success", [])], (commits[1], leaf)),
        "miss": ([2, commits[2], commits[2]], [(commits[1], "success", [])], (commits[2], leaf)),
        "earlier": ([2, commits[2], commits[2]], [(commits[1], "failure", leaf)], (commits[2], leaf)),
        "unnamed": ([1, commits[1], commits[1]], [(commits[0], "success", [])], (commits[1], [])),
        "no-parent": ([2, commits[2], commits[2]], [], (commits[2], leaf)),
    }
    wanted = {"hit": 0, "miss": 1, "earlier": 0, "unnamed": 2, "no-parent": 1}
    wrong = []
    for name, (pull, parent, (sha, notes)) in scenarios.items():
        cases = [[*parent, (sha, "failure", notes)]]
        cases += [[*parent, (sha, "failure", [*notes, note])] for note in GITHUB_NOTES]
        found = _backtests(made, [pull], cases)
        if found[0][0] != wanted[name]:
            wrong.append((name, "without the note", found[0][0], found[0][1].splitlines()[:1]))
        for code, out in found[1:]:
            if code != found[0][0] or out.splitlines()[:1] != found[0][1].splitlines()[:1]:
                wrong.append((name, code, out.splitlines()[:1], found[0][1].splitlines()[:1]))
    assert not wrong, wrong


@needs_go
@pytest.mark.parametrize("note", [
    {"path": ".github", "annotation_level": "failure", "title": "",
     "message": "The job running on runner example-runner has exceeded the maximum execution time of 360 minutes."},
    {"path": ".github", "annotation_level": "failure", "title": "",
     "message": "Process completed with exit code 1. Tests failed."},
    {"path": "server/leaf/leaf_test.go", "annotation_level": "failure", "title": "",
     "message": "Process completed with exit code 1."},
    {"path": ".github", "annotation_level": "failure", "title": "TestV",
     "message": "Process completed with exit code 1."},
], ids=["timeout", "more-text", "test-path", "titled"])
def test_any_other_failure_note_still_counts_as_evidence(tmp_path: Path, note: dict) -> None:
    """Only GitHub's exact exit-code note at `.github`, untitled, is left out. Any other
    failure note beside a named hit still leaves an unidentified failure: unverified, exit 2."""
    made, commits = _history(tmp_path)
    case = [(commits[0], "success", []), (commits[1], "failure", [dict(NOTE), note])]
    [(code, out)] = _backtests(made, [[1, commits[1], commits[1]]], [case])
    if note["path"] == "server/leaf/leaf_test.go":
        # A note on the test file names `./leaf` itself: a hit.
        assert code == 0 and "HIT PR #1" in out, out
    else:
        assert code == 2 and out.startswith("UNVERIFIED PR #1"), out


def _package_note(**extra) -> dict:
    """The selector's own note in the documented form: a package and nothing finer, at the
    path GitHub gives a note without a file."""
    return {"path": ".github", "start_line": 1, "end_line": 1, "annotation_level": "failure",
            "title": "Shipline failing test", "message": json.dumps({"selector": "go", "test": "./leaf", **extra})}


@needs_go
def test_a_note_naming_only_a_package_is_never_earlier(tmp_path: Path) -> None:
    """A Go note without the test's name (none, empty, null, or only another key) is the same
    note for every failure in its package, so it never matches the parent's, in one or two
    attempts: the merge's failure is its own, a miss, at its test file too. With the test's
    name the same note is `EARLIER`, and another name is not."""
    made, commits = _history(tmp_path)
    named = _package_note(name="TestV")
    at_file = {**_package_note(), "path": "server/leaf/leaf_test.go", "start_line": 3, "end_line": 3}
    pairs = [("package-only", _package_note(), _package_note(), False),
             ("empty-name", _package_note(name=""), _package_note(name=""), False),
             ("null-name", _package_note(name=None), _package_note(name=None), False),
             ("other-key", _package_note(attempt=1), _package_note(attempt=1), False),
             ("named", named, named, True),
             ("another-name", named, _package_note(name="TestW"), False),
             ("at-file", at_file, at_file, False),
             ("another-file", at_file, {**at_file, "path": "server/leaf/extra_test.go"}, False)]
    cases, expected = [], []
    for label, before, after, earlier in pairs:
        for attempts in (1, 2):
            cases.append([*[(commits[1], "failure", [before])] * attempts, (commits[2], "failure", [after])])
            expected.append((label, attempts, earlier))
    found = _backtests(made, [[2, commits[2], commits[2]]], cases)
    wrong = [(label, attempts, code, out.splitlines()[:1])
             for (label, attempts, earlier), (code, out) in zip(expected, found)
             if not ((code == 0 and out.startswith("EARLIER PR #2")) if earlier
                     else (code == 1 and out.startswith("MISS PR #2")))]
    assert not wrong, wrong


# 4. Kind 9: a script a `ts.whole` file names, wherever it is.

NAMED_PLACES = ["web/src/test/setup.ts", "web/test/setup.ts", "test/setup.ts"]
CONFIGS = {
    "jest": ("web/jest.config.ts", 'export default {{setupFilesAfterEnv: ["<rootDir>/{relative}"]}};\n'),
    "vitest": ("web/vitest.config.ts", 'export default {{test: {{setupFiles: ["./{relative}"]}}}};\n'),
    "json": ("web/jest.config.json", '{{"setupFiles": ["<rootDir>/{relative}"]}}\n'),
    # Jest and Vitest resolve a setup file named without its extension.
    "extensionless": ("web/jest.config.ts", 'export default {{setupFilesAfterEnv: ["<rootDir>/{bare}"]}};\n'),
}


def _named_repo(tmp_path: Path, place: str, config: str, chain: str, target: str) -> Repo:
    made = _setup_repo(tmp_path, place, chain, target, False)
    path, text = CONFIGS[config]
    relative = Path(*[".."] * (len(Path(path).parent.parts)), place).as_posix()
    settings = json.loads((made.repo / "shipline.json").read_text())
    settings["ts"]["whole"] = [path]
    made.commit({path: text.format(relative=relative, bare=relative.removesuffix(".ts")),
                 "shipline.json": json.dumps(settings)})
    return made


@needs_ts
@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("chain", CHAINS)
@pytest.mark.parametrize("config", sorted(CONFIGS))
@pytest.mark.parametrize("place", NAMED_PLACES)
def test_a_module_a_script_a_whole_file_names_imports_runs_everything(
        tmp_path: Path, place: str, config: str, chain: str, target: str) -> None:
    """A `ts.whole` runner config names its setup script by path; the script imports the
    module, directly or in turn. A change to the module runs the suite whole and every unit
    shard, wherever the script is."""
    made = _named_repo(tmp_path, place, config, chain, target)
    base = made.git("rev-parse", "HEAD")
    made.commit({target: "export const other = 2;\n"})
    suite = made.answer("ts", base)
    assert suite["whole"], suite
    plan = made.answer("jobs", base)
    assert plan["whole"] or {f"CI: unit ({shard} of 3)" for shard in (1, 2, 3)} <= _names(plan), plan


@needs_ts
@pytest.mark.parametrize("place", NAMED_PLACES)
def test_a_whole_file_naming_its_setup_keeps_the_rest_narrow(tmp_path: Path, place: str) -> None:
    """The control: reading the script the config names, wherever it is, keeps a module it
    does not import narrow. (A config naming a test or module itself makes that file setup,
    as round six chose.)"""
    made = _named_repo(tmp_path, place, "jest", "direct", "web/src/other.ts")
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/plain.ts": "export const plain = 2;\n"})
    suite = made.answer("ts", base)
    assert not suite["whole"] and suite["tests"] == ["web/src/plain.test.ts"], suite
    plan = made.answer("jobs", base)
    assert not plan["whole"] and _names(plan) == {"CI: unit (2 of 3)"}, plan


@pytest.mark.parametrize("selector, test", [("go", "./leaf"), ("ts", "web/specs/a.spec.ts")])
@pytest.mark.parametrize("extra, path, matches", [
    ({}, ".github", False), ({}, None, False), ({"name": ""}, ".github", False),
    ({"name": None}, ".github", False), ({"name": 3}, ".github", False), ({"attempt": 1}, ".github", False),
    ({"name": "lists items"}, ".github", True), ({}, "web/specs/a.spec.ts", False),
    ({"name": ""}, "web/specs/a.spec.ts", False), ({"name": "lists items"}, "web/specs/a.spec.ts", True),
])
def test_a_selector_note_matches_itself_only_when_it_names_a_case(
        selector: str, test: str, extra: dict, path: str | None, matches: bool) -> None:
    """For every selector: the same `Shipline failing test` note read twice is one failure only
    when it names the failing test, wherever it sits."""
    note = {"path": path, "annotation_level": "failure", "title": "Shipline failing test",
            "message": json.dumps({"selector": selector, "test": test, **extra})}
    done = subprocess.run([sys.executable, "-B", "-c", textwrap.dedent(_EVIDENCE), str(SCRIPTS), json.dumps(note)],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    kind, named, same = json.loads(done.stdout)
    assert (kind, named) == (selector, test)
    assert same is matches, done.stdout


_EVIDENCE = """\
    import json, sys
    sys.path.insert(0, sys.argv[1])
    from types import SimpleNamespace
    import select_backtest
    note = json.loads(sys.argv[2])
    selection = SimpleNamespace(config=SimpleNamespace(ts=None, go=None))
    first, second = (select_backtest._test_evidence(dict(note), selection) for _ in range(2))
    print(json.dumps([first[0], first[1], first == second]))
    """
