"""Property-style tests for the built-in selection, one per kind of mistake the breaker found.

Each kind is checked over a generated set of cases rather than one example, so a sibling of a
fixed case fails here first:

1. A reader dropped. A file that reads a changed data file, whatever its kind, wherever it sits
   and however it is found, must keep everything it keeps when it changes itself.
2. A whole-suite request read from the wrong commit. Every selector honours the request on the
   pull request head in every checkout shape CI and the gate use.
3. A narrow answer with nothing behind it. No single changed file gives an empty narrow answer.
4. A Go glob that means something else than Go's package pattern.
5. A selector claiming another language's files by folder. A change in one language runs no
   job that only the other language's inputs feed, in every layout.

Fixture repositories come from `selection_break_134.py`. Go and TypeScript run for real when
installed; many selections are evaluated in one process, with each graph read once.
"""

from __future__ import annotations

import itertools
import json
import shutil
import sys
import time
from pathlib import Path

import pytest

from workflow.selection_break_134 import (
    GO_FILES, SCRIPTS, TS_FILES, WHOLE_REQUEST, Repo, _go_config, _pull_request_merge, needs_go,
)
from workflow.selection_break_134_round3 import FOLDER_GO, ROOT_GO

REPOSITORY = "example-org/example-app"
needs_both = pytest.mark.skipif(not (shutil.which("go") and shutil.which("tsc") and shutil.which("node")),
                                reason="Go and TypeScript are not both installed")

# Evaluates `Selection` for each changed set in one process. The Go and TypeScript graphs depend
# only on the checkout, so each is read once.
_EVALUATE = """
import json
from pathlib import Path

import select_go, select_jobs, select_ts, workflow_config

def once(module, name, memo={}):
    original = module.graph
    def graph(*args):
        if name not in memo:
            try:
                memo[name] = (True, original(*args))
            except Exception as error:
                memo[name] = (False, error)
        ok, value = memo[name]
        if not ok:
            raise value
        return value
    module.graph = graph

once(select_go, "go")
once(select_ts, "ts")
config = workflow_config.load(runner_settings=False)
root = Path.cwd().resolve()
kinds = [kind for kind in ("go", "ts", "data") if getattr(config, kind)]
answers = []
for changed in json.loads(sys.argv[2]):
    selection = select_jobs.Selection(root, config, set(changed))
    answers.append({"jobs": selection.jobs(), **{kind: selection.suite(kind).json() for kind in kinds}})
print(json.dumps(answers))
"""


def _evaluate(made: Repo, changes: list[set[str]]) -> list[dict]:
    done = made.python(_EVALUATE, json.dumps([sorted(changed) for changed in changes]))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _names(plan: dict) -> set[str]:
    return {row["job"] + (f" ({row['shard']} of {row['shards']})" if "shard" in row else "")
            for row in plan["matrix"]["include"]}


# 1. A reader dropped.

# Every kind of file that can name a data file. `{name}` is the data file's name.
READER_KINDS = {
    "seed.sh": "load {name}\n",
    "seed.sql": "-- loads {name}\nselect 1;\n",
    "Makefile": "seed:\n\tload {name}\n",
    "Dockerfile": "FROM scratch\nCOPY {name} /data/\n",
    "run": "#!/bin/sh\nload {name}\n",
    "compose.yml": "services:\n  db:\n    volumes: ['./{name}:/seed']\n",
    "conf.toml": 'file = "{name}"\n',
    "conf.xml": "<file>{name}</file>\n",
    "load.py": 'FILE = "{name}"\n',
    "load.rb": 'FILE = "{name}"\n',
    "load.ts": 'export const file = "{name}";\n',
    "load.mjs": 'export const file = "{name}";\n',
    "load.go": 'package {package}\nconst F = "{name}"\n',
    "seed.unknown": "{name}\n",
    # Build files in a plain format run what they name.
    "CMakeLists.txt": "add_test(NAME t COMMAND runner {name})\n",
    "package.json": '{{"scripts": {{"seed": "load {name}"}}}}\n',
    # Plain data: it names the file but reads nothing; inside a data glob it passes the change on.
    "notes.txt": "{name}\n",
    "index.json": '["{name}"]\n',
    "basic.feature": "Given {name}\n",
    "out.golden": "{name}\n",
    "index.md": "![scenario]({name})\n",
}
PLAIN = {"notes.txt", "index.json", "basic.feature", "out.golden", "index.md"}
# Inside the data glob, outside every tree, and inside the Go module.
PLACES = {"inside": "fixtures", "outside": "tools", "module": "server"}
FOUND = ("named", "declared")
READER_CASES = [(index, kind, place, found) for index, (kind, place, found) in enumerate(
    itertools.product(sorted(READER_KINDS), PLACES, FOUND))]


def _reader_case(index: int, kind: str, place: str, found: str) -> tuple[str, str, str]:
    """The data file, its reader and the reader's content for one case."""
    number = f"{index:03d}"
    data = f"fixtures/d{number}.json"
    reader = f"{PLACES[place]}/r{number}/{kind}"
    text = READER_KINDS[kind].format(name=f"d{number}.json" if found == "named" else "nothing",
                                     package=f"r{number}")
    return data, reader, text


@pytest.fixture(scope="module")
def reader_answers(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """One repository holds every case. Each case has its own data file, read by its reader and
    by `server/leaf/leaf.go`, which every case shares. Each reader has a job whose `paths` name
    it, and a wrapper outside every tree names each reader and has a job of its own."""
    files = dict(GO_FILES)
    names = []
    readers: dict[str, list[str]] = {}
    jobs: dict[str, dict] = {"leaf": {"go": ["./leaf", "."]}, "ext": {"go": ["./ext"]},
                             "user": {"go": ["./user"]}, "shared": {"go": ["./shared"]}}
    for index, kind, place, found in READER_CASES:
        data, reader, text = _reader_case(index, kind, place, found)
        files[data] = "{}\n"
        files[reader] = text
        files[f"ci/w{index:03d}.txt"] = f"run {reader}\n"
        files[f"ci/v{index:03d}.txt"] = f"run ci/w{index:03d}.txt\n"
        names.append(Path(data).name)
        jobs[f"own {index:03d}"] = {"paths": [reader]}
        if kind == "load.go" and place == "module":
            jobs[f"own {index:03d}"]["go"] = [f"./r{index:03d}"]
        jobs[f"wrap {index:03d}"] = {"paths": [f"ci/w{index:03d}.txt"]}
        jobs[f"outer {index:03d}"] = {"paths": [f"ci/v{index:03d}.txt"]}
        if found == "declared":
            readers[data] = [reader]
    files["server/leaf/leaf.go"] = f'package leaf\nconst V = 1\nconst F = "{" ".join(names)}"\n'
    made = Repo(tmp_path_factory.mktemp("readers"), files, {
        **_go_config(**jobs), "data": {"paths": ["fixtures/**"], "readers": readers}})
    changes = []
    for case in READER_CASES:
        data, reader, _ = _reader_case(*case)
        changes += [{data}, {reader}]
    answers = _evaluate(made, changes)
    return {case: (answers[2 * at], answers[2 * at + 1]) for at, case in enumerate(READER_CASES)}


def _covers(data: dict, reader: dict, picks: str) -> bool:
    """Whether the data's answer keeps everything the reader's own answer keeps."""
    if data["whole"]:
        return True
    if reader["whole"]:
        return False
    if picks == "matrix":
        return _names(data) >= _names(reader)
    return set(data["tests"]) >= set(reader["tests"])


@needs_go
@pytest.mark.parametrize("case", READER_CASES, ids=[f"{kind}-{place}-{found}"
                                                    for _, kind, place, found in READER_CASES])
def test_a_reader_keeps_what_it_keeps_when_it_changes_itself(reader_answers: dict, case: tuple) -> None:
    """Rounds two to five: a reader outside the graph, a seed inside a module, a loader inside a
    data glob, a declared reader or a Dockerfile inside a data glob. Each was dropped beside
    another reader. Here every kind of reader, in every place, found by name or declared, must
    keep the jobs and tests it keeps when it changes itself, or the data change runs whole."""
    index, kind, place, found = case
    data_path, reader_path, _ = _reader_case(*case)
    data, reader = reader_answers[case]
    own = {f"own {index:03d}", f"wrap {index:03d}", f"outer {index:03d}"}
    if kind in PLAIN and place == "inside" and found == "named":
        # Plain data reads nothing. It passes the change on: the jobs whose paths cover it, and
        # the files that name it and the files naming those, still run.
        assert data["jobs"]["whole"] or own <= _names(data["jobs"]), data["jobs"]
        assert reader_path not in data["data"]["tests"], data["data"]
        return
    if kind == "index.md" and found == "named":
        # Documentation outside a data glob names files without reading them.
        return
    assert _covers(data["jobs"], reader["jobs"], "matrix"), (data["jobs"], reader["jobs"])
    # A suite runs whole for any change its graph does not hold, but a reader that another
    # selector claims, a TypeScript file outside the Go module, is left to that selector.
    if not (Path(reader_path).suffix in {".ts", ".mjs"} and place != "module"):
        assert _covers(data["go"], reader["go"], "tests"), (data["go"], reader["go"])
    assert data["data"]["whole"] or reader_path in data["data"]["tests"], data["data"]
    # The reader's own job, the wrapper that runs it and the one that runs the wrapper are never
    # skipped.
    assert data["jobs"]["whole"] or own <= _names(data["jobs"]), (data_path, data["jobs"])


@needs_go
def test_the_reader_property_is_not_vacuous(reader_answers: dict) -> None:
    """Most cases must stay narrow, or the property above proves nothing."""
    narrow = [case for case, (data, _) in reader_answers.items() if not data["jobs"]["whole"]]
    assert len(narrow) >= len(READER_CASES) // 2, len(narrow)


def _read(package: str, name: str) -> str:
    return (f'package {package}\nimport ("testing"; "os")\n'
            f'func TestRead(t *testing.T) {{ _, _ = os.ReadFile("{name}") }}\n')


_TESTDATA = {**_go_config(leaf={"go": ["./leaf", ".", "./ext"]}, user={"go": ["./user"]},
                          shared={"go": ["./shared"]}), "data": {"paths": ["server/**/testdata/**"]}}


@needs_go
def test_data_that_reads_is_placed_by_its_own_readers(tmp_path: Path) -> None:
    """A manifest in `testdata` that includes another fixture is data and a reader at once.
    A change to the included fixture is placed by the manifest's readers, as the manifest's own
    change is, rather than running every job."""
    files = {**GO_FILES, "server/leaf/testdata/base.yaml": "kind: x\n",
             "server/leaf/testdata/kustomization.yaml": "resources: [base.yaml]\n",
             "server/leaf/leaf_test.go": _read("leaf", "testdata/kustomization.yaml")}
    made = Repo(tmp_path, files, _TESTDATA)
    answers = _evaluate(made, [{"server/leaf/testdata/base.yaml"},
                               {"server/leaf/testdata/kustomization.yaml"}])
    for answer in answers:
        assert not answer["jobs"]["whole"] and _names(answer["jobs"]) == {"leaf"}, answer["jobs"]
        assert answer["go"]["tests"] == [".", "./ext", "./leaf"], answer["go"]


@needs_go
def test_the_readers_of_a_reader_are_followed(tmp_path: Path) -> None:
    """A migration is run by a script, and a Go test runs the script. The migration's change
    reaches the test's job, as the script's own change does."""
    files = {**GO_FILES, "db/001.sql": "select 1;\n", "scripts/migrate.sh": "psql -f db/001.sql\n",
             "server/leaf/leaf_test.go": _read("leaf", "../../scripts/migrate.sh")}
    made = Repo(tmp_path, files, _go_config(leaf={"go": ["./leaf"]}, rest={"go": ["./user", "./ext", "./shared", "."]},
                                            db={"paths": ["db/**"]}, scripts={"paths": ["scripts/**"]}))
    migration, script = _evaluate(made, [{"db/001.sql"}, {"scripts/migrate.sh"}])
    assert _names(migration["jobs"]) == _names(script["jobs"]) | {"db"} == {"db", "scripts", "leaf", "rest"}, (
        migration["jobs"], script["jobs"])


@needs_go
def test_a_test_that_names_an_embedded_file_is_selected_in_the_suite_and_the_matrix(tmp_path: Path) -> None:
    files = {**GO_FILES, "server/leaf/seed.sql": "select 1;\n",
             "server/leaf/leaf.go": 'package leaf\nimport _ "embed"\n//go:embed seed.sql\nvar Seed string\nconst V = 1\n',
             "server/user/seed_test.go": _read("user", "../leaf/seed.sql")}
    made = Repo(tmp_path, files, {key: value for key, value in _TESTDATA.items() if key != "data"})
    [answer] = _evaluate(made, [{"server/leaf/seed.sql"}])
    assert answer["go"]["tests"] == [".", "./ext", "./leaf", "./user"], answer["go"]
    assert _names(answer["jobs"]) == {"leaf", "user"}, answer["jobs"]


@needs_go
def test_documentation_and_a_link_inside_a_data_glob_pass_a_change_on(tmp_path: Path) -> None:
    """A page of fixtures that shows an image, and a tracked link to the current version of a
    fixture, each name a file. Tests read the page and the link, not the file."""
    files = {**GO_FILES, "server/leaf/testdata/a.png": "png\n", "server/leaf/testdata/v2.json": "{}\n",
             "server/leaf/testdata/index.md": "![logo](a.png)\n",
             "server/leaf/leaf_test.go": ('package leaf\nconst Page, Current = '
                                          '"testdata/index.md", "testdata/current.json"\n'),
             "server/user/user_test.go": GO_FILES["server/user/user_test.go"]
             + "// ../leaf/testdata/a.png ../leaf/testdata/v2.json\n"}
    made = Repo(tmp_path, files, _TESTDATA)
    made.git("rm", "--quiet", "--cached", "server/leaf/testdata/v2.json")
    (made.repo / "server/leaf/testdata/current.json").symlink_to("v2.json")
    made.git("add", "-A")
    made.git("commit", "--quiet", "-m", "Link")
    for answer in _evaluate(made, [{"server/leaf/testdata/a.png"}, {"server/leaf/testdata/v2.json"}]):
        assert {"leaf", "user"} <= _names(answer["jobs"]) and not answer["jobs"]["whole"], answer["jobs"]
        assert {"./leaf", "./user"} <= set(answer["go"]["tests"]), answer["go"]


def test_a_long_chain_of_data_is_read_once(tmp_path: Path) -> None:
    """Each file is read once however long a chain of data files naming each other is."""
    files = {f"data/c{at:04d}.json": f'["c{at + 1:04d}.json"]\n' for at in range(300)}
    files.update({f"other/f{at:04d}.txt": "x" * 2000 + "\n" for at in range(2000)})
    files["tools/check.sh"] = "load data/c0000.json\n"
    made = Repo(tmp_path, files, {"repository": REPOSITORY, "data": {"paths": ["data/**"]},
                                  "jobs": {"check": {"paths": ["tools/**"]}, "other": {"paths": ["other/**"]}}})
    started = time.monotonic()
    [answer] = _evaluate(made, [{"data/c0299.json"}])
    assert time.monotonic() - started < 20
    assert _names(answer["jobs"]) == {"check"} and answer["data"]["tests"] == ["tools/check.sh"], answer


def test_a_schema_that_names_a_file_runs_the_whole_matrix(tmp_path: Path) -> None:
    """A schema that refers to a shared file reads it: the shared file's change runs whole, as
    the schema's own change does."""
    files = {"schemas/order.json": '{"$ref": "../shared/common.json"}\n', "shared/common.json": "{}\n",
             "data/a.json": "{}\n", "tools/check.sh": "validate data/a.json\n"}
    made = Repo(tmp_path, files, {"repository": REPOSITORY,
                                  "data": {"paths": ["data/**"], "schemas": ["schemas/**"]},
                                  "jobs": {"shared": {"paths": ["shared/**"]}, "check": {"paths": ["tools/**"]}}})
    [answer] = _evaluate(made, [{"shared/common.json"}])
    assert answer["jobs"]["whole"], answer["jobs"]
    assert answer["jobs"]["reasons"] == ["data schema changed: schemas/order.json reads shared/common.json"]


@needs_both
def test_a_long_chain_of_data_that_reads_is_placed_once(tmp_path: Path) -> None:
    """Each YAML file includes the one before it: each is placed once, not once per path to it."""
    files = {f"data/c{at:02d}.yaml": f"include: c{at - 1:02d}.yaml\n" for at in range(1, 30)}
    files.update({"data/c00.yaml": "a: 1\n", "tools/check.sh": "load data/c29.yaml\n"})
    made = Repo(tmp_path, files, {"repository": REPOSITORY, "data": {"paths": ["data/**"]},
                                  "jobs": {"check": {"paths": ["tools/**"]}, "data": {"paths": ["data/**"]}}})
    started = time.monotonic()
    [answer] = _evaluate(made, [{"data/c00.yaml"}])
    assert time.monotonic() - started < 20
    assert _names(answer["jobs"]) == {"check", "data"}, answer["jobs"]


TS_SETUP = {"web/tsconfig.json": '{"compilerOptions":{"strict":true},"include":["**/*.ts"]}',
            "web/test/setup.ts": 'import "./mocks";\nexport {};\n',
            "web/test/mocks.ts": "export const m = 1;\n(globalThis as any).answer = 42;\n",
            "web/types/api.ts": "export interface Api { a: number }\n",
            "web/src/env.d.ts": 'declare const API: import("../types/api").Api;\n',
            "web/a.spec.ts": 'import {m} from "./test/mocks";\nimport "./types/api";\nexport const s = m;\n',
            "web/b.spec.ts": "export const s: number = API.a + (globalThis as any).answer;\n"}


@needs_both
@pytest.mark.parametrize("changed", ["web/test/mocks.ts", "web/types/api.ts"])
def test_a_module_that_typescript_setup_imports_runs_every_spec(tmp_path: Path, changed: str) -> None:
    """A module a `ts.whole` file imports, or a type a global declaration imports, reaches every
    spec, as the setup file or the declaration does."""
    made = Repo(tmp_path, TS_SETUP, {"repository": REPOSITORY,
                                     "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json",
                                            "whole": ["web/test/setup.ts"]},
                                     "jobs": {"a": {"ts": ["web/a.spec.ts"]}, "b": {"ts": ["web/b.spec.ts"]}}})
    [answer] = _evaluate(made, [{changed}])
    assert answer["ts"]["whole"], answer["ts"]
    assert _names(answer["jobs"]) == {"a", "b"}, answer["jobs"]


@needs_both
def test_a_file_named_like_a_source_does_not_read_it(tmp_path: Path) -> None:
    """A `package.json` that names its own `src/index.ts` does not read another package's
    `index.ts`: the import graph places a TypeScript source."""
    files = {"web/tsconfig.json": '{"compilerOptions":{"strict":true}}',
             "web/a/src/index.ts": "export const a = 1;\n",
             "web/a/a.spec.ts": 'import {a} from "./src/index";\nexport const s = a;\n',
             "web/b/src/index.ts": "export const b = 1;\n",
             "web/b/b.spec.ts": 'import {b} from "./src/index";\nexport const s = b;\n',
             "web/b/package.json": '{"name":"b","main":"src/index.ts"}\n'}
    made = Repo(tmp_path, files, {"repository": REPOSITORY,
                                  "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
                                  "jobs": {"a": {"ts": ["web/a/**"]}, "b": {"ts": ["web/b/**"]}}})
    [answer] = _evaluate(made, [{"web/a/src/index.ts"}])
    assert answer["ts"]["tests"] == ["web/a/a.spec.ts"] and _names(answer["jobs"]) == {"a"}, answer


@needs_go
def test_a_go_source_is_read_by_a_script_or_test_that_names_it(tmp_path: Path) -> None:
    """A lint script and a test that reads source text name `leaf.go`: the graph holds it, and
    they read it too."""
    files = {**GO_FILES, "server/gen/gen.go": "package gen\n",
             "server/gen/gen_test.go": _read("gen", "../leaf/leaf.go"),
             "scripts/check.sh": "gofmt -l server/leaf/leaf.go\n"}
    made = Repo(tmp_path, files, _go_config(**{"CI: server tests": {"go": ["**"]},
                                               "CI: lint": {"paths": ["scripts/**"]}}))
    [answer] = _evaluate(made, [{"server/leaf/leaf.go"}])
    assert "./gen" in answer["go"]["tests"] or answer["go"]["whole"], answer["go"]
    assert _names(answer["jobs"]) == {"CI: server tests", "CI: lint"}, answer["jobs"]


@needs_both
@pytest.mark.parametrize("changed", ["web/src/reader.ts", "web/src/value.ts"])
def test_a_script_that_bundles_an_entry_point_reads_what_it_imports(tmp_path: Path, changed: str) -> None:
    files = {**TS_FILES, "scripts/bundle.sh": "esbuild web/src/reader.ts --bundle\n"}
    made = Repo(tmp_path, files, {"repository": REPOSITORY,
                                  "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
                                  "jobs": {"CI: browser": {"ts": ["web/specs/**"]},
                                           "CI: bundle": {"paths": ["scripts/**"]}}})
    [answer] = _evaluate(made, [{changed}])
    assert _names(answer["jobs"]) == {"CI: browser", "CI: bundle"}, answer["jobs"]


_BACKTEST = """
import json, sys, tempfile
from pathlib import Path
import select_backtest, select_jobs, workflow_config
config = workflow_config.load(runner_settings=False)
root = Path.cwd().resolve()
changed = {"server/leaf/testdata/v2.json"}
answers = [select_jobs.Selection(root, config, changed).suite("go").json()]
with tempfile.TemporaryDirectory() as folder:
    checkout, inventory, links = select_backtest._snapshot(root, "HEAD", Path(folder).resolve())
    answers.append(select_jobs.Selection(checkout, config, changed, inventory=inventory,
                                         live_checkout=root, links=links).suite("go").json())
print(json.dumps(answers))
"""


@needs_go
def test_a_backtest_reads_a_link_as_the_live_selection_does(tmp_path: Path) -> None:
    files = {**GO_FILES, "server/leaf/testdata/v2.json": "{}\n",
             "server/leaf/leaf_test.go": 'package leaf\nconst Current = "testdata/current.json"\n'}
    made = Repo(tmp_path, files, _TESTDATA)
    (made.repo / "server/leaf/testdata/current.json").symlink_to("v2.json")
    made.git("add", "-A")
    made.git("commit", "--quiet", "-m", "Link")
    done = made.python(_BACKTEST)
    assert done.returncode == 0, done.stderr
    live, backtest = json.loads(done.stdout)
    assert live == backtest and "./leaf" in live["tests"], (live, backtest)


# 2. A whole-suite request read from the wrong commit.


def _requested(made: Repo, shape: str) -> tuple[str, dict[str, str]]:
    """Put the whole-suite request on the pull request head and check out the shape. Returns the
    base and the environment."""
    change = {"server/leaf/leaf.go": "package leaf\nconst V = 3\n"}
    message = f"Change\n\n{WHOLE_REQUEST}"
    if shape == "head":
        base = made.git("rev-parse", "HEAD")
        made.commit(change, message)
        return base, {}
    if shape == "refresh":
        # The gate's refresh: main merged into the branch, the merge carrying the request.
        made.git("checkout", "--quiet", "-b", "topic")
        made.commit(change, "Change")
        made.git("checkout", "--quiet", "main")
        made.commit({"docs/other.md": "other\n"}, "Main moves on")
        made.git("checkout", "--quiet", "topic")
        made.git("merge", "--quiet", "--no-ff", "-m", message, "main")
        return made.git("rev-parse", "HEAD^1"), {}
    base, _ = _pull_request_merge(made, change, message)
    return base, {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/pull/7/merge"}


@needs_go
@pytest.mark.parametrize("shape", ["head", "refresh", "pull_request"])
@pytest.mark.parametrize("kind", ["go", "data", "jobs"])
def test_a_whole_request_on_the_head_is_honoured_by_every_selector_in_every_shape(
        tmp_path: Path, shape: str, kind: str) -> None:
    """Round one: CI's merge checkout hid the request. Every selector, in every checkout shape."""
    made = Repo(tmp_path, {**GO_FILES, "data/basic.json": "{}\n"},
                {**_go_config(), "data": {"paths": ["data/**"]}})
    base, env = _requested(made, shape)
    answer = made.answer(kind, base, env=env)
    assert answer["whole"] and answer["reasons"] == ["the commit requests whole suites"], answer


# 3. A narrow answer with nothing behind it.


def _every_file(made: Repo) -> list[str]:
    return sorted(set(made.git("ls-files").splitlines()) - {"shipline.json"})


def _never_empty(made: Repo) -> None:
    files = _every_file(made)
    for path, answer in zip(files, _evaluate(made, [{path} for path in files]), strict=True):
        plan = answer["jobs"]
        assert plan["whole"] or plan["matrix"]["include"], (path, plan)
        for kind in answer.keys() - {"jobs"}:
            assert answer[kind]["whole"] or answer[kind]["tests"], (path, kind, answer[kind])


@needs_go
def test_no_single_change_gives_an_empty_narrow_answer_in_go(tmp_path: Path) -> None:
    """Round one: an app entry point no spec imports gave `tests: []` without `whole`. No file
    of a Go and data fixture, changed alone, may give an empty narrow answer."""
    files = {**GO_FILES, "data/basic.json": "{}\n", "data/index.json": '["basic.json"]\n',
             "data/notes.txt": "basic.json\n", "tools/seed.sh": "load data/basic.json\n",
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "index.json"\n',
             "server/db/seed.sql": "-- basic.json\n"}
    _never_empty(Repo(tmp_path, files, {**_go_config(), "data": {"paths": ["data/**"]}}))


@needs_both
def test_no_single_change_gives_an_empty_narrow_answer_in_typescript(tmp_path: Path) -> None:
    files = {**TS_FILES, **FOLDER_GO, "data/conf.json": "{}\n",
             "web/src/reader.ts": 'export {value} from "@/value";\nexport const file = "conf.json";\n'}
    _never_empty(Repo(tmp_path, files, _layout_config("server", ["web"])))


# 4. A Go glob that means something else than Go's package pattern.


_SEGMENTS = ["internal", "internal2", "internal-x", "cmd", "a"]
PACKAGES = ["."] + ["./" + "/".join(parts) for depth in (1, 2, 3)
                    for parts in itertools.product(_SEGMENTS, repeat=depth)]
GLOBS = ["**", "./**", "*", "./*", "."] + [
    form.format(segment) for segment in _SEGMENTS
    for form in ("./{}/**", "./{}", "./{}/*", "**/{}/**", "./*/{}/**", "./{}/*/**")]


def test_a_go_glob_matches_packages_as_go_s_pattern_would() -> None:
    """Round one: `./**` did not reach the root package. A glob that ends in `/**` covers a
    package exactly when it covers the package's own files, as `./x/...` does in Go; every
    other glob matches the package path as written."""
    sys.path.insert(0, str(SCRIPTS))
    try:
        import select_go
        from selection import matches
    finally:
        sys.path.remove(str(SCRIPTS))
    wrong = []
    for package, glob in itertools.product(PACKAGES, GLOBS):
        if glob.endswith("/**") or glob == "**":
            expected = matches(f"{package}/file.go", [glob]) or matches(package, [glob])
        else:
            expected = matches(package, [glob])
        if select_go.package_matches(package, [glob]) != expected:
            wrong.append((package, glob, expected))
    assert not wrong, wrong[:20]


# 5. A selector claiming another language's files by folder.


def _layout_config(module: str, roots: list[str]) -> dict:
    return {
        "repository": REPOSITORY,
        "go": {"module": module},
        "ts": {"roots": roots, "tsconfig": "web/tsconfig.json"},
        "data": {"paths": ["data/**"]},
        "jobs": {
            "CI: go": {"shards": [{"go": ["./leaf"]}, {"go": ["./shared"]}]},
            "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/page.spec.ts"]}]},
        },
    }


@needs_both
@pytest.mark.parametrize("module", [".", "server"])
@pytest.mark.parametrize("roots", [["web"], ["."]], ids=["web", "dot"])
def test_a_change_in_one_language_runs_no_job_of_the_other_in_any_layout(
        tmp_path: Path, module: str, roots: list[str]) -> None:
    """Round three: with `go.mod` or `ts.roots` at the checkout root, every change ran the
    other language's jobs. Every Go and TypeScript file, and a data file each language reads
    once, in all four layouts."""
    go_files = ROOT_GO if module == "." else FOLDER_GO
    prefix = "" if module == "." else "server/"
    files = {**TS_FILES, **go_files, "data/conf.json": "{}\n",
             f"{prefix}leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "conf.json"\n',
             "web/src/reader.ts": 'export {value} from "@/value";\nexport const file = "conf.json";\n'}
    made = Repo(tmp_path, files, _layout_config(module, roots))
    sources = [path for path in _every_file(made) if path.endswith((".go", ".ts"))]
    answers = _evaluate(made, [{path} for path in sources] + [{"data/conf.json"}])
    for path, answer in zip([*sources, "data/conf.json"], answers, strict=True):
        plan = answer["jobs"]
        if plan["whole"]:
            continue
        names = _names(plan)
        if path.endswith(".go"):
            assert not any(name.startswith("CI: browser") for name in names), (path, module, roots, plan)
        elif path.endswith(".ts"):
            assert not any(name.startswith("CI: go") for name in names), (path, module, roots, plan)
        else:
            assert names == {"CI: go (1 of 2)", "CI: browser (1 of 2)"}, (path, module, roots, plan)
