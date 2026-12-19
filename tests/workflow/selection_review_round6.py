"""Selection cases from the builder's review of round six, as properties where a kind allows.

Kind 1, a reader dropped, again: a file that names a source and is shared setup, such as a
`ts.whole` test config naming a global setup module, was left out as "the language's own
configuration". Kind 6, new: a file a graph's module resolution reads but does not list, such
as a workspace package's `package.json` outside `ts.roots`, steered a spec without being one
of its inputs. Kind 7, new: a configured test outside the selector's tree was dropped from the
selection and the total. Kind 8, new: the backtest charged a failure to the merge it was seen
on, whatever main's parent showed.
"""

from __future__ import annotations

import json
import shutil
import textwrap
from pathlib import Path

import pytest

from workflow.selection_break_134 import Repo
from workflow.selection_properties import _evaluate, _names

needs_both = pytest.mark.skipif(not (shutil.which("go") and shutil.which("tsc") and shutil.which("node")),
                                reason="Go and TypeScript are not both installed")
REPOSITORY = "example-org/example-app"


# Kind 1: every kind of file that names a source keeps, for that source, what it keeps when it
# changes itself.

# Each kind: where the reader sits, how it names the source, and the config that makes it what
# it is. `{rel}` is the source's path from the reader's folder; `{name}` its file name.
SOURCE_READERS = {
    "ts-whole-config": ("web/config/r{i}.config.ts", 'export default {{globalSetup: "{rel}"}};\n',
                        {"ts_whole": True}),
    "ts-whole-json": ("web/config/r{i}.json", '{{"setupFiles": ["{rel}"]}}\n', {"ts_whole": True}),
    "mock": ("web/src/__mocks__/r{i}.ts", 'export const real = "{name}";\n', {}),
    "go-whole": ("server/testenv/r{i}.yml", "setup: {rel}\n", {"go_whole": True}),
    "script": ("tools/r{i}.sh", "run {rel}\n", {}),
    "yaml": ("deploy/r{i}.yml", "entry: {rel}\n", {}),
    # The language's own manifests: they name a source without reading its content, so only
    # the jobs whose paths name them must run.
    "package-json": ("web/r{i}/package.json", '{{"scripts": {{"seed": "node {rel}"}}}}\n',
                     {"manifest": True}),
    "go-mod": ("server/r{i}/go.mod", "// {rel}\nmodule example-app/r{i}\n\ngo 1.21\n",
               {"manifest": True}),
}
SOURCE_KINDS = ("ts", "go")
SOURCE_CASES = [(index, reader, source) for index, (reader, source) in enumerate(
    (reader, source) for reader in sorted(SOURCE_READERS) for source in SOURCE_KINDS)]


def _source_case(index: int, reader: str, source: str) -> tuple[str, str, str, dict]:
    where, text, traits = SOURCE_READERS[reader]
    path = (f"web/src/s{index:02d}.ts" if source == "ts" else f"server/p{index:02d}/p.go")
    reader_path = where.format(i=f"{index:02d}")
    rel = Path(*[".."] * len(Path(reader_path).parent.parts), path).as_posix()
    return path, reader_path, text.format(rel=rel, name=Path(path).name, i=f"{index:02d}"), traits


@pytest.fixture(scope="module")
def source_answers(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """One repository per case, so a whole answer that one reader causes hides no other."""
    answers = {}
    for case in SOURCE_CASES:
        index, _, _ = case
        source, reader, text, traits = _source_case(*case)
        files = {
            "web/tsconfig.json": '{"compilerOptions":{"strict":true}}',
            "web/src/other.ts": "export const other = 1;\n",
            "web/specs/other.spec.ts": 'import {other} from "../src/other";\nexport const seen = other;\n',
            "server/go.mod": "module example-app\n\ngo 1.21\n",
            "server/other/other.go": "package other\nconst V = 1\n",
            "server/other/other_test.go": 'package other\nimport "testing"\nfunc TestV(t *testing.T) {}\n',
            reader: text,
        }
        if source.endswith(".ts"):
            files[source] = "export const value = 1;\n"
            files[f"web/specs/s{index:02d}.spec.ts"] = (
                f'import {{value}} from "../src/s{index:02d}";\nexport const seen = value;\n')
        else:
            files[source] = f"package p{index:02d}\nconst V = 1\n"
            files[str(Path(source).parent / "p_test.go")] = (
                f'package p{index:02d}\nimport "testing"\nfunc TestV(t *testing.T) {{}}\n')
        ts = {"roots": ["web"], "tsconfig": "web/tsconfig.json"}
        go = {"module": "server"}
        if traits.get("ts_whole"):
            ts["whole"] = [reader]
        if traits.get("go_whole"):
            go["whole"] = [reader]
        made = Repo(tmp_path_factory.mktemp(f"source{index:02d}"), files, {
            "repository": REPOSITORY, "go": go, "ts": ts,
            "jobs": {
                "CI: browser": {"shards": [{"ts": ["web/specs/other.spec.ts"]},
                                          {"ts": [f"web/specs/s{index:02d}.spec.ts"]}]},
                "CI: go": {"shards": [{"go": ["./other"]}, {"go": [f"./p{index:02d}"]}]},
                "CI: own": {"paths": [reader]},
            },
        })
        source_answer, reader_answer = _evaluate(made, [{source}, {reader}])
        answers[case] = (source_answer, reader_answer)
    return answers


def _keeps(source: dict, reader: dict, *, matrix: bool) -> bool:
    if source["whole"]:
        return True
    if reader["whole"]:
        return False
    return _names(source) >= _names(reader) if matrix else set(source["tests"]) >= set(reader["tests"])


@needs_both
@pytest.mark.parametrize("case", SOURCE_CASES, ids=[f"{reader}-{source}" for _, reader, source in SOURCE_CASES])
def test_a_file_naming_a_source_keeps_what_it_keeps_when_it_changes_itself(source_answers: dict,
                                                                           case: tuple) -> None:
    """A `ts.whole` config naming its global setup module, a mock or a `go.whole` file naming a
    source: changing the source keeps every job and test the file keeps when it changes itself,
    or runs whole. A language manifest naming a source keeps the jobs whose paths name it."""
    _, reader_kind, _ = case
    source, reader = source_answers[case]
    if SOURCE_READERS[reader_kind][2].get("manifest"):
        assert source["jobs"]["whole"] or "CI: own" in _names(source["jobs"]), source["jobs"]
        return
    assert _keeps(source["jobs"], reader["jobs"], matrix=True), (source["jobs"], reader["jobs"])
    for kind in ("go", "ts"):
        # A suite runs whole for a change it cannot place; only setup is kept that way.
        if reader[kind]["whole"] and "shared setup" not in reader[kind]["reasons"][0]:
            continue
        assert _keeps(source[kind], reader[kind], matrix=False), (kind, source[kind], reader[kind])


@needs_both
def test_the_source_reader_property_is_not_vacuous(source_answers: dict) -> None:
    narrow = [case for case, (source, _) in source_answers.items() if not source["jobs"]["whole"]]
    assert len(narrow) >= len(SOURCE_CASES) // 3, len(narrow)


# Kind 6: a file the module resolution reads but the graph does not list.

_MANIFEST_FILES = {
    "web/tsconfig.json": '{"compilerOptions":{"strict":true}}',
    "web/src/value.ts": "export const value = 1;\n",
    "web/specs/value.spec.ts": 'import {value} from "../src/value";\nexport const seen = value;\n',
    "packages/lib/package.json": '{"name": "lib", "main": "a.ts", "types": "a.ts"}\n',
    "packages/lib/a.ts": "export const v = 1;\n",
    "packages/lib/b.ts": "export const v = 2;\n",
    "packages/group/deep/package.json": '{"name": "deep", "main": "src/a.ts", "types": "src/a.ts"}\n',
    "packages/group/deep/src/a.ts": "export const d = 1;\n",
    "packages/group/package.json": '{"name": "group", "private": true}\n',
    "web/specs/lib.spec.ts": 'import {v} from "../../packages/lib";\nexport const seen = v;\n',
    "web/specs/deep.spec.ts": 'import {d} from "../../packages/group/deep";\nexport const seen = d;\n',
    "web/vendor/thing/package.json": '{"name": "thing", "main": "index.ts", "types": "index.ts"}\n',
    "web/vendor/thing/index.ts": "export const t = 1;\n",
    "web/specs/thing.spec.ts": 'import {t} from "../vendor/thing";\nexport const seen = t;\n',
}
_SPECS = {"web/specs/value.spec.ts": 1, "web/specs/lib.spec.ts": 2, "web/specs/deep.spec.ts": 3,
          "web/specs/thing.spec.ts": 4}


@needs_both
def test_every_manifest_above_a_source_the_graph_holds_reaches_the_specs_of_that_source(tmp_path: Path) -> None:
    """A spec imports a workspace package outside `ts.roots`; that package's `package.json`
    decides which file the import runs. Every tracked manifest in a folder above a file the
    graph holds, changed alone, runs whole or every browser shard of a spec importing a file
    below it, even when a `paths` job also covers the manifest."""
    made = Repo(tmp_path, _MANIFEST_FILES, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
        "jobs": {
            "CI: browser": {"shards": [{"ts": [spec]} for spec in _SPECS]},
            "CI: packages": {"paths": ["packages/**"]},
        },
    })
    imports = {"packages/lib/package.json": {"web/specs/lib.spec.ts"},
               "packages/group/deep/package.json": {"web/specs/deep.spec.ts"},
               "packages/group/package.json": {"web/specs/deep.spec.ts"},
               "web/vendor/thing/package.json": {"web/specs/thing.spec.ts"}}
    answers = _evaluate(made, [{manifest} for manifest in imports])
    for (manifest, specs), answer in zip(imports.items(), answers, strict=True):
        plan = answer["jobs"]
        assert plan["whole"] or {f"CI: browser ({_SPECS[spec]} of 4)" for spec in specs} <= _names(plan), (
            manifest, plan)
        assert answer["ts"]["whole"] or specs <= set(answer["ts"]["tests"]), (manifest, answer["ts"])
    # A source below a manifest still narrows.
    narrow, = _evaluate(made, [{"packages/lib/b.ts"}])
    assert not narrow["jobs"]["whole"], narrow["jobs"]


# Kind 7: a configured test outside the selector's tree.

# Where a job's test sits and what `ts.tests` says. Each test imports the changed module.
_STRAY = {
    # `ts.tests` names a test outside the roots.
    "ts.tests": ("e2e/value.spec.ts", ["web/**/*.spec.ts", "e2e/**/*.spec.ts"]),
    # A job names a test outside the roots.
    "job": ("e2e/value.spec.ts", None),
    "job-beside-ts.tests": ("e2e/value.spec.ts", ["web/**/*.spec.ts"]),
    # A job names a test inside the roots that `ts.tests` leaves out.
    "job-inside-roots": ("web/e2e/value.spec.ts", ["web/specs/**/*.spec.ts"]),
    "unit-inside-roots": ("web/unit/value.test.ts", ["web/specs/**/*.spec.ts"]),
}


@needs_both
@pytest.mark.parametrize("where", sorted(_STRAY))
def test_a_configured_test_outside_the_graph_is_never_dropped(tmp_path: Path, where: str) -> None:
    """A test that `ts.tests` or a job's `ts` input names is in the graph, or the selection
    runs whole: a test the graph does not hold is reached by no change."""
    test, globs = _STRAY[where]
    rel = "../" * (len(Path(test).parts) - 1)
    files = {"web/tsconfig.json": '{"compilerOptions":{"strict":true}}',
             "web/src/value.ts": "export const value = 1;\n",
             "web/specs/value.spec.ts": 'import {value} from "../src/value";\nexport const seen = value;\n',
             test: f'import {{value}} from "{rel}web/src/value";\nexport const seen = value;\n'}
    ts = {"roots": ["web"], "tsconfig": "web/tsconfig.json"}
    if globs:
        ts["tests"] = globs
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY, "ts": ts,
        "jobs": {"CI: browser": {"ts": ["web/specs/**"]}, "CI: other": {"ts": [f"{Path(test).parent}/**"]}},
    })
    answer, = _evaluate(made, [{"web/src/value.ts"}])
    assert answer["jobs"]["whole"] or "CI: other" in _names(answer["jobs"]), answer["jobs"]
    if globs and test.startswith("e2e/") and "e2e/**/*.spec.ts" in globs:
        assert answer["ts"]["whole"] or test in answer["ts"]["tests"], answer["ts"]


@needs_both
def test_jobs_that_name_only_tests_the_graph_holds_stay_narrow(tmp_path: Path) -> None:
    files = {"web/tsconfig.json": '{"compilerOptions":{"strict":true}}',
             "web/src/value.ts": "export const value = 1;\n",
             "web/src/other.ts": "export const other = 1;\n",
             "web/specs/value.spec.ts": 'import {value} from "../src/value";\nexport const seen = value;\n',
             "web/specs/other.spec.ts": 'import {other} from "../src/other";\nexport const seen = other;\n'}
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json", "tests": ["web/specs/**/*.spec.ts"]},
        "jobs": {"CI: browser": {"shards": [{"ts": ["web/specs/value.spec.ts"]},
                                          {"ts": ["web/specs/other.spec.ts"]}]},
                 "CI: everything": {"paths": ["**"]}},
    })
    answer, = _evaluate(made, [{"web/src/value.ts"}])
    assert _names(answer["jobs"]) == {"CI: browser (1 of 2)", "CI: everything"}, answer["jobs"]


# Kind 1, over-selection: a manifest names a source without reading it, so the files that name
# the manifest do not read the source either.

@needs_both
@pytest.mark.parametrize("namer", ["image", "setup"])
def test_the_readers_of_a_manifest_do_not_read_the_sources_it_names(tmp_path: Path, namer: str) -> None:
    files = {"web/tsconfig.json": '{"compilerOptions":{"strict":true}}',
             "web/src/value.ts": "export const value = 1;\n",
             "web/specs/value.spec.ts": 'import {value} from "../src/value";\nexport const seen = value;\n',
             "web/src/index.ts": "export const i = 1;\n",
             "web/specs/index.spec.ts": 'import {i} from "../src/index";\nexport const seen = i;\n',
             "web/package.json": '{"name": "web", "main": "src/index.ts"}\n',
             "Dockerfile": "FROM scratch\nCOPY web/package.json /app/\n",
             "web/vitest.config.ts": 'export default {define: {version: "package.json"}};\n'}
    ts = {"roots": ["web"], "tsconfig": "web/tsconfig.json"}
    if namer == "setup":
        ts["whole"] = ["web/vitest.config.ts"]
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY, "ts": ts,
        "jobs": {"CI: browser": {"shards": [{"ts": ["web/specs/value.spec.ts"]},
                                          {"ts": ["web/specs/index.spec.ts"]}]},
                 "CI: image": {"paths": ["Dockerfile"], "image": "example-app"},
                 "CI: manifest": {"paths": ["web/package.json"]}},
    })
    answer, = _evaluate(made, [{"web/src/index.ts"}])
    assert not answer["ts"]["whole"], answer["ts"]
    assert _names(answer["jobs"]) == {"CI: browser (2 of 2)", "CI: manifest"}, answer["jobs"]


# Kind 8: the backtest charges a failure only to the change main's parent shows caused it.

_BACKTEST = """\
    import json, sys
    import select_backtest as backtest, workflow_config
    pulls, results = json.loads(sys.argv[2]), json.loads(sys.argv[3])
    def api(path, key=None):
        for at, (sha, conclusion, test) in enumerate(results):
            if path.endswith(f"/commits/{sha}/check-runs?filter=all&per_page=100"):
                return [{"id": 10 + at, "name": "CI: server tests", "conclusion": conclusion,
                         "check_suite": {"id": 7}}]
            if path.endswith(f"/check-runs/{10 + at}/annotations?per_page=100"):
                return [{"path": test, "annotation_level": "failure"}] if test else []
        if "/check-runs?filter=all" in path:
            return []
        if path.endswith("/check-suites/7"):
            return {"head_branch": "main"}
        raise AssertionError(path)
    config = workflow_config.load(runner_settings=False)
    sys.exit(backtest.run(config, pulls, api, root=config.main))
    """

_GO = {
    "server/go.mod": "module example-app\n\ngo 1.21\n",
    "server/leaf/leaf.go": "package leaf\nconst V = 1\n",
    "server/leaf/leaf_test.go": 'package leaf\nimport "testing"\nfunc TestV(t *testing.T) {}\n',
    "server/other/other.go": "package other\nconst V = 1\n",
    "server/other/other_test.go": 'package other\nimport "testing"\nfunc TestV(t *testing.T) {}\n',
}


def _history(tmp_path: Path) -> tuple[Repo, list[str]]:
    made = Repo(tmp_path, _GO, {"repository": REPOSITORY, "go": {"module": "server"},
                                "jobs": {"CI: server tests": {"go": ["**"]}}})
    commits = [made.git("rev-parse", "HEAD")]
    commits.append(made.commit({"server/leaf/leaf.go": "package leaf\nconst V = 2\n"}, "Leaf"))
    commits.append(made.commit({"server/other/other.go": "package other\nconst V = 2\n"}, "Other"))
    return made, commits


def _backtest(made: Repo, commits: list[str], results: list[tuple[str, str, str | None]]):
    pulls = [[number, sha, sha] for number, sha in enumerate(commits[1:], 1)]
    done = made.python(textwrap.dedent(_BACKTEST), json.dumps(pulls), json.dumps(results))
    return done.returncode, done.stdout


LEAF_TEST = "server/leaf/leaf_test.go"


@needs_both
@pytest.mark.parametrize(("parent", "expected"), [
    # Main's parent passed: the first merge caused the failure, and its selection ran ./leaf.
    ("success", 0),
    # Main's parent shows no result for the check: the cause is not established.
    (None, 2),
    # Main's parent already failed the same test: no merge in the window caused it.
    ("failure", 0),
])
def test_the_backtest_charges_a_failure_only_to_a_merge_that_caused_it(
        tmp_path: Path, parent: str | None, expected: int) -> None:
    made, commits = _history(tmp_path)
    results = [(commits[1], "failure", LEAF_TEST), (commits[2], "failure", LEAF_TEST)]
    if parent:
        results.append((commits[0], parent, LEAF_TEST if parent == "failure" else None))
    code, out = _backtest(made, commits, results)
    # The second merge changed `./other` alone, but main's parent, the first merge, already
    # failed the same test: it is never a miss of the second change.
    assert "MISS PR #2" not in out, out
    assert code == expected, out
    if parent == "success":
        assert "HIT PR #1" in out, out
    else:
        assert "HIT PR #1" not in out, out
    assert "EARLIER PR #2" in out, out
    assert ("EARLIER PR #1" in out) == (parent == "failure"), out


@needs_both
def test_a_new_failure_on_a_red_main_is_still_charged_to_the_merge(tmp_path: Path) -> None:
    """Main's parent failed another test: the merge's own new failure is still its own."""
    made, commits = _history(tmp_path)
    results = [(commits[1], "failure", "server/other/other_test.go"), (commits[2], "failure", LEAF_TEST),
               (commits[0], "success", None)]
    code, out = _backtest(made, commits, results)
    # Merge 1 changed ./leaf and failed ./other: a miss. Merge 2 changed ./other and failed
    # ./leaf, which its parent did not fail: a miss too.
    assert code == 1, out
    assert out.startswith("MISS PR #1") and "MISS PR #2" in out, out


_ATTEMPTS = """\
    import json, sys
    import select_backtest as backtest, workflow_config
    pulls, runs = json.loads(sys.argv[2]), json.loads(sys.argv[3])
    def api(path, key=None):
        if "/check-runs?filter=all" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            return [{"id": at, "name": "CI: server tests", "conclusion": conclusion,
                     "check_suite": {"id": 7}} for at, (run, conclusion, _) in enumerate(runs) if run == sha]
        if "/annotations" in path:
            test = runs[int(path.split("/check-runs/")[1].split("/")[0])][2]
            return [{"path": test, "annotation_level": "failure"}] if test else []
        if path.endswith("/check-suites/7"):
            return {"head_branch": "main"}
        raise AssertionError(path)
    config = workflow_config.load(runner_settings=False)
    sys.exit(backtest.run(config, pulls, api, root=config.main))
    """


@needs_both
def test_a_failure_main_s_parent_passed_on_retry_is_still_the_merge_s(tmp_path: Path) -> None:
    """Main's parent failed a test once and passed it on a re-run: a flake there does not
    show that the merge's own failure of the test came from before it."""
    made, commits = _history(tmp_path)
    runs = [(commits[1], "failure", LEAF_TEST), (commits[1], "success", None),
            (commits[2], "failure", LEAF_TEST)]
    done = made.python(textwrap.dedent(_ATTEMPTS), json.dumps([[2, commits[2], commits[2]]]), json.dumps(runs))
    assert done.returncode == 1 and done.stdout.startswith("MISS PR #2"), done.stdout + done.stderr


# The documented trade-off: a runner config that mentions the app entry by its path makes the
# entry and its imports setup, as a global setup module's would be; a glob mentions no file.

_VITEST = {
    "web/tsconfig.json": '{"compilerOptions":{"strict":true}}',
    "web/src/util.ts": "export const u = 1;\n",
    "web/src/other.ts": "export const o = 1;\n",
    "web/src/app.ts": 'import {u} from "./util";\nimport {o} from "./other";\nexport const a = u + o;\n',
    "web/src/main.tsx": 'import {a} from "./app";\nexport const m = a;\n',
    "web/src/util.test.ts": 'import {u} from "./util";\nexport const seen = u;\n',
    "web/src/other.test.ts": 'import {o} from "./other";\nexport const seen = o;\n',
}


@needs_both
@pytest.mark.parametrize("mention", ["src/main.tsx", "src/main.*"])
def test_a_setup_config_naming_an_entry_runs_its_imports_for_every_spec(tmp_path: Path, mention: str) -> None:
    files = {**_VITEST, "web/vitest.config.ts":
             f'export default {{test: {{globalSetup: "{mention}"}}}};\n'}
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json", "whole": ["web/vitest.config.ts"]},
        "jobs": {"CI: unit": {"shards": [{"ts": ["web/src/util.test.ts"]}, {"ts": ["web/src/other.test.ts"]}]}},
    })
    answer, = _evaluate(made, [{"web/src/util.ts"}])
    if mention == "src/main.tsx":
        assert answer["ts"]["whole"] and len(_names(answer["jobs"])) == 2, answer
    else:
        assert answer["ts"]["tests"] == ["web/src/util.test.ts"], answer["ts"]
        assert _names(answer["jobs"]) == {"CI: unit (1 of 2)"}, answer["jobs"]
