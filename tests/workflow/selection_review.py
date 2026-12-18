"""Selection cases found in the builder's review of the breaker's round."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from workflow.selection_break_134 import (
    GO_FILES, SCRIPTS, TS_FILES, WHOLE_REQUEST, Repo, _go_config, _names, go_repo, needs_go,
)

needs_ts = pytest.mark.skipif(not __import__("shutil").which("tsc"), reason="TypeScript is not installed")
needs_both = pytest.mark.skipif(
    not (__import__("shutil").which("go") and __import__("shutil").which("tsc")),
    reason="Go and TypeScript are not both installed")
sys.path.insert(0, str(SCRIPTS))
import select_go  # noqa: E402

__all__ = ["go_repo"]


@needs_ts
def test_a_data_reader_no_test_imports_is_not_dropped_beside_one_that_is(tmp_path: Path) -> None:
    files = dict(TS_FILES)
    files["web/data/conf.json"] = '{"a":1}\n'
    files["web/src/main.ts"] = 'import {value} from "./value";\nfetch("conf.json");\ndocument.title = String(value);\n'
    files["web/specs/reader.spec.ts"] = (
        'import {value} from "../src/reader";\nexport const f = "conf.json";\nexport const seen = value;\n'
    )
    made = Repo(tmp_path, files, {
        "repository": "example-org/example-app",
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
        "data": {"paths": ["web/data/**"]},
        "jobs": {"CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                            {"ts": ["web/specs/page.spec.ts"]}]}},
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/data/conf.json": '{"a":2}\n'})
    assert made.answer("ts", base)["whole"]
    plan = made.answer("jobs", base)
    assert plan["whole"] or not plan["skipped"], plan


@pytest.mark.parametrize(("package", "globs", "expected"), [
    (".", ["./**"], True),
    ("./internal", ["./internal/**"], True),
    ("./internal/a", ["./internal/**"], True),
    (".", ["./*"], False),
    ("./internal", ["./internal/*"], False),
    ("./internal", ["./other/**"], False),
])
def test_a_go_glob_covers_its_own_package_only_through_a_trailing_double_star(
    package: str, globs: list[str], expected: bool,
) -> None:
    assert select_go.package_matches(package, globs) is expected


@needs_go
def test_a_whole_request_on_main_merged_into_a_local_branch_does_not_widen_it(go_repo: Repo) -> None:
    start = go_repo.git("rev-parse", "HEAD")
    main = go_repo.commit({"docs/other.md": "other\n"}, f"main\n\n{WHOLE_REQUEST}")
    go_repo.git("checkout", "--quiet", "-b", "topic", start)
    go_repo.commit({"server/leaf/leaf.go": "package leaf\nconst V = 3\n"})
    go_repo.git("merge", "--quiet", "--no-ff", "-m", "merge main", main)
    answer = go_repo.answer("go", main)
    assert not answer["whole"], answer
    assert go_repo.answer("go", main, env={"GITHUB_EVENT_NAME": "pull_request"})["whole"] is False


@needs_go
def test_a_whole_request_on_a_pull_request_head_needs_the_base_as_first_parent(go_repo: Repo) -> None:
    start = go_repo.git("rev-parse", "HEAD")
    go_repo.git("checkout", "--quiet", "-b", "topic")
    head = go_repo.commit({"server/leaf/leaf.go": "package leaf\nconst V = 3\n"}, f"x\n\n{WHOLE_REQUEST}")
    go_repo.git("checkout", "--quiet", "--detach", start)
    base = go_repo.commit({"docs/other.md": "other\n"}, "main moves on")
    go_repo.git("merge", "--quiet", "--no-ff", "-m", "merge", head)
    assert go_repo.answer("go", base, env={"GITHUB_EVENT_NAME": "pull_request"})["whole"]


def _seeded_ts_repo(tmp_path: Path) -> Repo:
    files = {**TS_FILES, "web/data/conf.json": '{"a":1}\n',
             "web/src/reader.ts": 'export {value} from "@/value";\nexport const file = "conf.json";\n',
             "tools/seed.ts": 'export const seed = "conf.json";\n'}
    return Repo(tmp_path, files, {
        "repository": "example-org/example-app",
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
        "data": {"paths": ["web/data/**"]},
        "jobs": {
            "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/page.spec.ts"]}]},
            "CI: tools": {"paths": ["tools/**"]},
            "CI: image": {"paths": ["image/**"], "image": "example-app"},
        },
    })


@needs_ts
def test_a_data_reader_outside_the_graph_that_a_job_covers_keeps_that_job_and_its_selector(
    tmp_path: Path,
) -> None:
    """The seed script is outside the TypeScript roots but a job's paths name it. The data file
    reaches that job, and every job of the selector whose graph does not hold the script."""
    made = _seeded_ts_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/data/conf.json": '{"a":2}\n'})
    plan = made.answer("jobs", base)
    assert not plan["whole"], plan
    assert _names(plan) == {"CI: browser (1 of 2)", "CI: browser (2 of 2)", "CI: tools"}, plan
    assert [row["name"] for row in plan["skipped"]] == ["CI: image"], plan
    answer = made.answer("ts", base)
    assert answer["whole"] and answer["reasons"] == [
        "unmapped ts input: tools/seed.ts reads web/data/conf.json"], answer


@needs_go
def test_a_data_reader_in_another_language_leaves_the_go_selection_narrow(tmp_path: Path) -> None:
    files = {**GO_FILES, "data/basic.json": "{}\n",
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "basic.json"\n',
             "web/seed.ts": 'export const seed = "basic.json";\n'}
    made = Repo(tmp_path, files, {**_go_config(), "data": {"paths": ["data/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/basic.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert not answer["whole"], answer
    assert "./leaf" in answer["tests"], answer


@needs_both
@pytest.mark.parametrize("with_ts", [True, False], ids=["ts-roots-hold-it", "no-ts-selector"])
def test_a_reader_in_another_language_inside_a_root_module_leaves_go_narrow(tmp_path: Path, with_ts: bool) -> None:
    """With the module at the checkout root every file is under it, yet a TypeScript reader
    that TypeScript's roots hold is still not a Go input. With no TypeScript selector to place
    it, the module that holds it counts it (round four)."""
    files = {"go.mod": "module example-app\n\ngo 1.21\n", "data/a.json": "{}\n",
             "pkg/r.go": 'package pkg\nconst F = "a.json"\n',
             "pkg/r_test.go": 'package pkg\nimport "testing"\nfunc TestF(t *testing.T) { _ = F }\n',
             "web/r.ts": 'export const f = "a.json";\n', "web/tsconfig.json": "{}\n"}
    config = {"repository": "example-org/example-app", "go": {"module": "."}, "data": {"paths": ["data/**"]}}
    if with_ts:
        config["ts"] = {"roots": ["web"], "tsconfig": "web/tsconfig.json"}
    made = Repo(tmp_path, files, config)
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/a.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    if with_ts:
        assert not answer["whole"], answer
        assert answer["tests"] == ["./pkg"], answer
    else:
        assert answer["whole"] and answer["reasons"] == ["unmapped go input: web/r.ts reads data/a.json"], answer


@needs_go
def test_a_data_reader_that_is_shared_setup_runs_go_whole(tmp_path: Path) -> None:
    files = {**GO_FILES, "data/basic.json": "{}\n",
             "server/shared/load.go": 'package shared\nconst F = "basic.json"\n'}
    config = {**_go_config(), "data": {"paths": ["data/**"]}}
    config["go"] = {"module": "server", "whole": ["server/shared/**"]}
    made = Repo(tmp_path, files, config)
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/basic.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert answer["whole"], answer


@needs_ts
def test_a_data_path_in_the_selector_s_language_outside_its_graph_runs_whole(tmp_path: Path) -> None:
    files = {**TS_FILES, "fixtures/gen.ts": "export const g = 1;\n",
             "web/specs/page.spec.ts": 'export const url = "/";\nexport const f = "gen.ts";\n'}
    made = Repo(tmp_path, files, {
        "repository": "example-org/example-app",
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
        "data": {"paths": ["fixtures/**"]},
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"fixtures/gen.ts": "export const g = 2;\n"})
    answer = made.answer("ts", base)
    assert answer["whole"], answer


# Round four: one rule decides which selector claims a file, in suites and in the job matrix.


def _claims_repo(tmp_path: Path, module: str, roots: list[str], extra: dict[str, str],
                 jobs: dict | None = None) -> Repo:
    go = {(name if module == "." else f"{module}/{name}"): text for name, text in {
        "go.mod": "module example-app\n\ngo 1.21\n",
        "leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "conf.json"\n',
        "leaf/leaf_test.go": 'package leaf\nimport "testing"\nfunc TestV(t *testing.T) { _ = V }\n',
        "shared/shared.go": "package shared\nconst S = 2\n",
        "shared/shared_test.go": 'package shared\nimport "testing"\nfunc TestS(t *testing.T) { _ = S }\n',
    }.items()}
    return Repo(tmp_path, {**TS_FILES, **go, "data/conf.json": '{"a":1}\n', **extra}, {
        "repository": "example-org/example-app",
        "go": {"module": module},
        "ts": {"roots": roots, "tsconfig": "web/tsconfig.json"},
        "data": {"paths": ["data/**"]},
        "jobs": jobs or {
            "CI: go": {"shards": [{"go": ["./leaf"]}, {"go": ["./shared"]}]},
            "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/page.spec.ts"]}]},
        },
    })


READERS = {"web/src/reader.ts": 'export {value} from "@/value";\nexport const file = "conf.json";\n'}


@needs_both
def test_a_reader_no_selector_claims_runs_each_suite_whole(tmp_path: Path) -> None:
    """A Python script outside every module and root reads the data. No selector claims it, so
    each suite counts it as it would if it changed alone: whole. The Go and TypeScript readers
    beside it do not narrow either suite."""
    made = _claims_repo(tmp_path, "server", ["web"], {**READERS, "tools/seed.py": 'open("conf.json")\n'})
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/conf.json": '{"a":2}\n'})
    for kind in ("go", "ts"):
        answer = made.answer(kind, base)
        assert answer["whole"], f"{kind}: the unclaimed seed reader was dropped: {answer}"
        assert answer["reasons"] == [f"unmapped {kind} input: tools/seed.py reads data/conf.json"], answer


@needs_both
@pytest.mark.parametrize("covered", [True, False])
def test_a_reader_no_selector_claims_reaches_jobs_through_paths_only(tmp_path: Path, covered: bool) -> None:
    """In the job matrix the unclaimed reader must reach a job through `paths`, as it would if it
    changed alone. It does not pull in any selector's other shards."""
    jobs = {
        "CI: go": {"shards": [{"go": ["./leaf"]}, {"go": ["./shared"]}]},
        "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                  {"ts": ["web/specs/page.spec.ts"]}]},
        **({"CI: tools": {"paths": ["tools/**"]}} if covered else {}),
    }
    made = _claims_repo(tmp_path, "server", ["web"], {**READERS, "tools/seed.py": 'open("conf.json")\n'}, jobs)
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/conf.json": '{"a":2}\n'})
    plan = made.answer("jobs", base)
    if covered:
        assert not plan["whole"], plan
        assert _names(plan) == {"CI: tools", "CI: go (1 of 2)", "CI: browser (1 of 2)"}, plan
    else:
        assert plan["whole"], plan
        assert plan["reasons"] == ["change reaches no configured job: tools/seed.py reads data/conf.json"], plan


@needs_both
@pytest.mark.parametrize("module,go_whole", [("server", False), (".", True)])
def test_a_reader_in_neither_language_is_claimed_by_each_tree_that_holds_it(
        tmp_path: Path, module: str, go_whole: bool) -> None:
    """A shell script under `ts.roots` is TypeScript's. Go claims it too only when its module
    also holds it, here when the module is at the checkout root."""
    made = _claims_repo(tmp_path, module, ["web"], {**READERS, "web/scripts/seed.sh": "cat conf.json\n"})
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/conf.json": '{"a":2}\n'})
    ts = made.answer("ts", base)
    assert ts["whole"] and ts["reasons"] == [
        "unmapped ts input: web/scripts/seed.sh reads data/conf.json"], ts
    go = made.answer("go", base)
    assert go["whole"] == go_whole, go
    if not go_whole:
        assert go["tests"] == ["./leaf"], go


# Round four, review one: the same kinds, found in the matrix, the TypeScript graph and the
# reader scan.

BROWSER3 = {"CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/page.spec.ts"]},
                                      {"ts": ["web/specs/glob.spec.ts"]}]}}


def _browser_repo(tmp_path: Path, extra: dict[str, str], jobs: dict | None = None) -> Repo:
    return Repo(tmp_path, {**TS_FILES, **extra}, {
        "repository": "example-org/example-app",
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
        "jobs": jobs or BROWSER3,
    })


@needs_ts
def test_an_unreadable_typescript_graph_runs_every_browser_job(tmp_path: Path) -> None:
    """A computed require makes the graph unreadable. A JSON file outside the roots that the
    graph would have shown is imported must not leave the browser jobs to a path job."""
    made = _browser_repo(tmp_path, {
        "web/tsconfig.json": '{"compilerOptions":{"baseUrl":".","resolveJsonModule":true,'
                             '"esModuleInterop":true,"module":"commonjs","paths":{"@/*":["./src/*"]}}}',
        "web/src/value.ts": 'import conf from "../../shared/conf.json";\nexport const value = conf.a;\n',
        "web/src/dyn.ts": 'const name = "x";\nexport const m = require(name);\n',
        "shared/conf.json": '{"a":1}\n',
    }, {"CI: browser": BROWSER3["CI: browser"], "CI: lint": {"paths": ["shared/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"shared/conf.json": '{"a":2}\n'})
    assert made.answer("ts", base)["whole"]
    plan = made.answer("jobs", base)
    browser = {f"CI: browser ({n} of 3)" for n in (1, 2, 3)}
    assert plan["whole"] or browser <= _names(plan), plan


@needs_go
def test_an_unreadable_go_graph_runs_every_go_job(tmp_path: Path) -> None:
    """A Go package that does not build makes `go list` fail. A file the module embeds through
    a local replacement must not leave the Go job to a path job."""
    files = {
        "server/go.mod": "module example-app\n\ngo 1.21\n\nrequire example-lib v0.0.0\n\nreplace example-lib => ../lib\n",
        "server/app/app.go": 'package app\nimport "example-lib"\nvar X = lib.Data\n',
        "server/app/app_test.go": 'package app\nimport "testing"\nfunc TestX(t *testing.T) { _ = X }\n',
        "server/broken/broken.go": 'package broken\nimport "example-app/missing"\nvar _ = missing.X\n',
        "lib/go.mod": "module example-lib\n\ngo 1.21\n",
        "lib/lib.go": 'package lib\nimport _ "embed"\n//go:embed assets/x.json\nvar Data string\n',
        "lib/assets/x.json": "{}\n",
    }
    made = Repo(tmp_path, files, {"repository": "example-org/example-app", "go": {"module": "server"},
                                  "jobs": {"CI: go": {"go": ["**"]}, "CI: lib lint": {"paths": ["lib/**"]}}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"lib/assets/x.json": '{"a":1}\n'})
    assert made.answer("go", base)["whole"]
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: go" in _names(plan), plan


@needs_ts
@pytest.mark.parametrize("loader", [
    'const pages = (import.meta as any).glob("../src/*.ts", {eager: true});\nexport const n = Object.keys(pages).length;\n',
    'declare const require: any;\nconst ctx = require.context("../src", false, /\\.ts$/);\nexport const keys = ctx.keys();\n',
], ids=["import-meta-glob", "require-context"])
def test_a_computed_loader_runs_the_typescript_suite_whole(tmp_path: Path, loader: str) -> None:
    made = _browser_repo(tmp_path, {"web/specs/glob.spec.ts": loader})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 5;\n"})
    answer = made.answer("ts", base)
    assert answer["whole"] and answer["reasons"] == ["a TypeScript import is computed at runtime"], answer
    assert made.answer("jobs", base)["whole"]


@needs_ts
@pytest.mark.parametrize("call", ["vi.importActual", "jest.requireActual", "vi.mock"])
def test_a_test_framework_loader_is_an_import(tmp_path: Path, call: str) -> None:
    made = _browser_repo(tmp_path, {"web/specs/glob.spec.ts":
                                    f'declare const vi: any, jest: any;\nexport const m = {call}("../src/value");\n'})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 5;\n"})
    answer = made.answer("ts", base)
    assert not answer["whole"], answer
    assert "web/specs/glob.spec.ts" in answer["tests"], answer


@needs_ts
def test_a_commonjs_module_is_not_global_setup(tmp_path: Path) -> None:
    made = _browser_repo(tmp_path, {"web/src/util.js": "module.exports = { a: 1 };\n",
                                    "web/specs/glob.spec.ts": 'const util = require("../src/util.js");\nexport const a = util.a;\n'})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/util.js": "module.exports = { a: 2 };\n"})
    answer = made.answer("ts", base)
    assert answer == {"whole": False, "tests": ["web/specs/glob.spec.ts"], "total": 3,
                      "reasons": ["selected by ts dependencies and data readers"]}, answer


@needs_go
def test_a_selected_package_no_job_covers_runs_the_matrix_whole(tmp_path: Path) -> None:
    """`./user` imports `shared` in its test. No shard covers `./user`, so a change to `shared`
    cannot drop it because `./shared` has a shard."""
    from workflow.selection_break_134_round3 import ROOT_GO
    made = Repo(tmp_path, {**ROOT_GO, "user/user.go": "package user\n",
                           "user/user_test.go": 'package user\nimport (\n"testing"\n"example-app/shared"\n)\n'
                                                'func TestS(t *testing.T) { _ = shared.S }\n'},
                {"repository": "example-org/example-app", "go": {"module": "."},
                 "jobs": {"CI: go": {"shards": [{"go": ["./leaf"]}, {"go": ["./shared"]}]}}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"shared/shared.go": "package shared\nconst S = 3\n"})
    assert made.answer("go", base)["tests"] == ["./shared", "./user"]
    plan = made.answer("jobs", base)
    assert plan["whole"] and plan["reasons"] == ["no go job covers ./user, which shared/shared.go reaches"], plan


@needs_go
@pytest.mark.parametrize("reader", [
    ("compose.test.yml", "services:\n  db:\n    volumes: ['./data/seed.sql:/seed.sql']\n"),
    ("Makefile", "seed:\n\tpsql < data/seed.sql\n"),
    ("tools/db.bash", "psql < data/seed.sql\n"),
], ids=["yaml", "makefile", "bash"])
def test_a_reader_of_any_text_kind_counts(tmp_path: Path, reader: tuple[str, str]) -> None:
    files = {**GO_FILES, "data/seed.sql": "select 1;\n",
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "seed.sql"\n',
             reader[0]: reader[1]}
    made = Repo(tmp_path, files, {**_go_config(), "data": {"paths": ["data/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/seed.sql": "select 2;\n"})
    answer = made.answer("go", base)
    assert answer["whole"] and answer["reasons"] == [f"unmapped go input: {reader[0]} reads data/seed.sql"], answer
    assert reader[0] in made.answer("data", base)["tests"]


@needs_go
def test_documentation_naming_a_data_file_is_not_a_reader(tmp_path: Path) -> None:
    files = {**GO_FILES, "data/seed.sql": "select 1;\n",
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "seed.sql"\n',
             "docs/data.md": "The seed is data/seed.sql.\n"}
    made = Repo(tmp_path, files, {**_go_config(), "data": {"paths": ["data/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/seed.sql": "select 2;\n"})
    answer = made.answer("go", base)
    assert not answer["whole"] and answer["tests"] == [".", "./ext", "./leaf"], answer


@needs_go
def test_a_data_file_named_by_another_data_file_reaches_that_file_s_readers(tmp_path: Path) -> None:
    """`index.json` lists `basic.json`, and `shared` loads the index. A change to `basic.json`
    reaches `shared` through the index, besides `leaf`, which names it directly."""
    files = {**GO_FILES, "data/basic.json": "{}\n", "data/index.json": '["basic.json"]\n',
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "basic.json"\n',
             "server/shared/shared.go": 'package shared\nconst S = 2\nconst F = "index.json"\n'}
    made = Repo(tmp_path, files, {**_go_config(), "data": {"paths": ["data/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/basic.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert not answer["whole"], answer
    assert {"./leaf", "./shared", "./user"} <= set(answer["tests"]), answer
    assert made.answer("data", base)["tests"] == ["server/leaf/leaf.go", "server/shared/shared.go"]


# Round four, review two.


@needs_go
@pytest.mark.parametrize("with_ts", [False, True], ids=["go-only", "ts-configured"])
def test_a_script_file_inside_the_go_module_outside_the_ts_roots_is_go_s(tmp_path: Path, with_ts: bool) -> None:
    """A JavaScript asset that a Go test reads at run time sits in the Go module. No TypeScript
    root holds it, so the TypeScript selector cannot place it: the Go jobs must not be skipped."""
    files = {**GO_FILES, "server/web/static/app.js": "console.log(1);\n",
             "server/web/web.go": "package web\n",
             "server/web/web_test.go": 'package web\nimport (\n"os"\n"testing"\n)\n'
                                       'func TestA(t *testing.T) { _, _ = os.ReadFile("static/app.js") }\n'}
    config = _go_config(**{"CI: go": {"go": ["./**"]}, "CI: image": {"paths": ["server/**"]}})
    if with_ts:
        files.update(TS_FILES)
        config["ts"] = {"roots": ["web"], "tsconfig": "web/tsconfig.json"}
        config["jobs"]["CI: browser"] = {"ts": ["web/specs/**"]}
    made = Repo(tmp_path, files, config)
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/web/static/app.js": "console.log(2);\n"})
    assert made.answer("go", base)["whole"]
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: go" in _names(plan), plan


@needs_both
def test_a_data_file_in_the_go_module_with_no_go_reader_runs_the_go_jobs(tmp_path: Path) -> None:
    """A Go test reads a testdata folder without naming its files. The data file's only named
    reader is a TypeScript spec. The Go suite runs whole, and so must the Go jobs."""
    files = {**GO_FILES, **TS_FILES, "server/testdata/scenarios/basic.json": "{}\n",
             "server/leaf/leaf_test.go": 'package leaf\nimport (\n"os"\n"testing"\n)\n'
                                         'func TestS(t *testing.T) { _, _ = os.ReadDir("../testdata/scenarios") }\n',
             "web/specs/page.spec.ts": 'export const url = "/";\nexport const f = "basic.json";\n'}
    config = _go_config(**{"CI: go": {"go": ["./**"]}, "CI: browser": {"ts": ["web/specs/**"]}})
    config.update(ts={"roots": ["web"], "tsconfig": "web/tsconfig.json"},
                  data={"paths": ["server/testdata/**"]})
    made = Repo(tmp_path, files, config)
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/testdata/scenarios/basic.json": '{"a":1}\n'})
    assert made.answer("go", base)["whole"]
    plan = made.answer("jobs", base)
    assert plan["whole"] or {"CI: go", "CI: browser"} <= _names(plan), plan


@needs_ts
def test_a_javascript_spec_is_a_test_by_default(tmp_path: Path) -> None:
    made = _browser_repo(tmp_path, {"web/specs/old.spec.js": 'const {value} = require("../src/value");\nexports.v = value;\n'})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 5;\n"})
    answer = made.answer("ts", base)
    assert answer["whole"] or "web/specs/old.spec.js" in answer["tests"], answer


@needs_ts
@pytest.mark.parametrize("loader", [
    'import {createRequire} from "node:module";\nconst load = createRequire(__filename);\nexport const v = load("../src/value");\n',
    'declare const require: any;\nconst r = require;\nexport const v = r("../src/value");\n',
    'export const w = new URL("../src/value.ts", import.meta.url);\n',
], ids=["create-require", "require-alias", "url-of-module"])
def test_more_computed_loaders_run_the_typescript_suite_whole(tmp_path: Path, loader: str) -> None:
    made = _browser_repo(tmp_path, {"web/specs/glob.spec.ts": loader})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 5;\n"})
    answer = made.answer("ts", base)
    assert answer["whole"] and answer["reasons"] == ["a TypeScript import is computed at runtime"], answer


@needs_ts
def test_a_tracked_symbolic_link_elsewhere_does_not_make_data_whole(tmp_path: Path) -> None:
    made = Repo(tmp_path, {**TS_FILES, "web/data/conf.json": '{"a":1}\n',
                           "web/specs/page.spec.ts": 'export const url = "/";\nexport const f = "conf.json";\n'},
                {"repository": "example-org/example-app",
                 "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"}, "data": {"paths": ["web/data/**"]}})
    (made.repo / "Dockerfile").symlink_to("image/Dockerfile")
    made.git("add", "Dockerfile")
    made.git("commit", "--quiet", "-m", "Link")
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/data/conf.json": '{"a":2}\n'})
    answer = made.answer("ts", base)
    assert answer == {"whole": False, "tests": ["web/specs/page.spec.ts"], "total": 2,
                      "reasons": ["selected by ts dependencies and data readers"]}, answer


@needs_ts
def test_an_image_import_is_an_edge_to_the_image(tmp_path: Path) -> None:
    made = _browser_repo(tmp_path, {
        "web/src/types.d.ts": 'declare module "*.png";\n',
        "web/src/logo.png": "png\n",
        "web/src/reader.ts": 'import logo from "./logo.png";\nexport const src = logo;\nexport {value} from "@/value";\n',
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/specs/page.spec.ts": 'export const url = "/x";\n'})
    assert made.answer("ts", base)["tests"] == ["web/specs/page.spec.ts"]
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/logo.png": "png2\n"})
    answer = made.answer("ts", base)
    assert answer["tests"] == ["web/specs/reader.spec.ts"] and not answer["whole"], answer


STYLE_TYPES = 'declare module "*.css";\ndeclare module "*.scss";\ndeclare module "*.less";\ndeclare module "*.svg";\n'


def _styled(tmp_path: Path, files: dict[str, str], entry: str) -> Repo:
    """`reader.ts`, which reader.spec imports, imports `entry`."""
    return _browser_repo(tmp_path, {
        "web/src/types.d.ts": STYLE_TYPES, **files,
        "web/src/reader.ts": f'import "./{entry}";\nexport {{value}} from "@/value";\n',
    })


@needs_ts
@pytest.mark.parametrize("files, entry, changed", [
    ({"web/src/app.css": 'body { font-family: "Inter", sans-serif; }\n'}, "app.css", "web/src/app.css"),
    ({"web/src/app.css": '@import "./theme.css";\n', "web/src/theme.css": "body {}\n"}, "app.css", "web/src/theme.css"),
    ({"web/src/app.css": "@import url(theme.css);\n", "web/src/theme.css": "body {}\n"}, "app.css", "web/src/theme.css"),
    ({"web/src/a.module.css": '@value primary from "./colors.css";\n.a { composes: b from "./b.css"; }\n',
      "web/src/colors.css": "@value primary: red;\n", "web/src/b.css": ".b {}\n"}, "a.module.css", "web/src/colors.css"),
    ({"web/src/a.module.css": '@value primary from "./colors.css";\n.a { composes: b from "./b.css"; }\n',
      "web/src/colors.css": "@value primary: red;\n", "web/src/b.css": ".b {}\n"}, "a.module.css", "web/src/b.css"),
    ({"web/src/app.scss": '@use "vars";\nbody { color: vars.$c; }\n', "web/src/_vars.scss": "$c: red;\n"},
     "app.scss", "web/src/_vars.scss"),
    ({"web/src/app.css": "body { background: url('./bg.png'); }\n", "web/src/bg.png": "png\n"},
     "app.css", "web/src/bg.png"),
    ({"web/src/a.less": '@plugin "./plug.js";\n', "web/src/plug.js": "module.exports = {};\n"}, "a.less", "web/src/plug.js"),
    ({"web/src/logo.svg": '<svg xmlns="http://www.w3.org/2000/svg"><defs><linearGradient id="g"/></defs>'
                          '<rect fill="url(#g)"/><use href="#g"/></svg>\n'}, "logo.svg", "web/src/logo.svg"),
], ids=["plain", "import", "import-url", "value-from", "composes-from", "scss-partial", "url-asset", "less-plugin", "svg"])
def test_a_stylesheet_or_svg_is_an_edge_with_its_own_references(
        tmp_path: Path, files: dict[str, str], entry: str, changed: str) -> None:
    """A stylesheet's references, followed as edges, carry a change to the spec that imports it.
    A change elsewhere stays narrow."""
    made = _styled(tmp_path, files, entry)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/specs/page.spec.ts": 'export const url = "/x";\n'})
    assert made.answer("ts", base)["tests"] == ["web/specs/page.spec.ts"]
    base = made.git("rev-parse", "HEAD")
    made.commit({changed: files[changed] + "\n"})
    answer = made.answer("ts", base)
    assert answer["tests"] == ["web/specs/reader.spec.ts"] and not answer["whole"], answer


@needs_ts
@pytest.mark.parametrize("name, text", [
    ("app.css", "body { background: image-set('a.png' 1x); }\n"),
    ("app.css", "body { background: url(/fonts/a.png); }\n"),
    ("app.css", "body { background: \\75 rl(a.png); }\n"),
    ("app.css", '@import "missing.css";\n'),
    ("app.scss", '@use "bootstrap/scss/bootstrap";\n'),
    ("app.less", "@w: image-width('a.png');\n"),
    ("app.less", "@x: `1 + 1`;\n"),
    ("a.module.css", ".a { composes: b from somewhere; }\n"),
    ("logo.svg", '<svg><image href="other.png"/></svg>\n'),
    ("logo.svg", '<?xml-stylesheet href="a.css"?><svg/>\n'),
], ids=["image-set", "root-url", "escape", "missing", "load-path", "less-function", "less-eval",
        "composes-unquoted", "svg-href", "svg-stylesheet"])
def test_a_stylesheet_or_svg_the_graph_cannot_read_runs_whole(tmp_path: Path, name: str, text: str) -> None:
    made = _styled(tmp_path, {f"web/src/{name}": text}, name)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/specs/page.spec.ts": 'export const url = "/x";\n'})
    answer = made.answer("ts", base)
    assert answer["whole"] and answer["reasons"] == ["a TypeScript import could not be resolved"], answer


@needs_ts
def test_a_worker_module_named_by_a_literal_is_an_import(tmp_path: Path) -> None:
    made = _browser_repo(tmp_path, {"web/src/worker.ts": 'import {value} from "./value";\nexport const w = value;\n',
                                    "web/specs/glob.spec.ts": 'export const w = new Worker("../src/worker.ts");\n'})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 5;\n"})
    answer = made.answer("ts", base)
    assert not answer["whole"] and "web/specs/glob.spec.ts" in answer["tests"], answer


@needs_ts
@pytest.mark.parametrize("loader", [
    'declare const path: any, __dirname: string;\nexport const w = new Worker(path.join(__dirname, "../src/worker.ts"));\n',
    'export const e = (globalThis as any).eval;\nexport const v = e("1");\n',
], ids=["worker-by-path", "eval-as-value"])
def test_a_worker_by_path_or_eval_as_a_value_runs_whole(tmp_path: Path, loader: str) -> None:
    made = _browser_repo(tmp_path, {"web/specs/glob.spec.ts": loader})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 5;\n"})
    answer = made.answer("ts", base)
    assert answer["whole"] and answer["reasons"] == ["a TypeScript import is computed at runtime"], answer


@needs_ts
@pytest.mark.parametrize("code", [
    'export class Store { _load() { return 1; } init() { return this._load(); } }\n',
    'export interface Loader { load(require: (id: string) => unknown): void }\nexport const x = 1;\n',
], ids=["method-named-load", "signature-parameter"])
def test_ordinary_code_named_like_a_loader_stays_narrow(tmp_path: Path, code: str) -> None:
    made = _browser_repo(tmp_path, {"web/specs/glob.spec.ts": code})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/specs/page.spec.ts": 'export const url = "/x";\n'})
    answer = made.answer("ts", base)
    assert not answer["whole"] and answer["tests"] == ["web/specs/page.spec.ts"], answer


@needs_ts
@pytest.mark.parametrize("loader", [
    'declare const module: any;\nexport const v = module["require"]("../src/value");\n',
    'declare const require: any;\nexport const v = require("node:module")["createRequire"](__filename)("../src/value");\n',
    'declare const require: any;\nexport const v = require("node:module")._load("../src/value", null);\n',
    'export const v = eval("require")("../src/value");\n',
    'export const v = new Function("return require")()("../src/value");\n',
    'declare const require: any;\nconst {require: load} = {require};\nexport const v = load("../src/value");\n',
    'export function f({require}: any) { return require("../src/value"); }\n',
    'declare const createModule: any;\nconst require = createModule();\nexport const v = require("../src/value");\n',
], ids=["element-require", "element-create-require", "module-load", "eval", "function", "shorthand",
        "binding-parameter", "initialised-require"])
def test_computed_require_forms_run_the_typescript_suite_whole(tmp_path: Path, loader: str) -> None:
    made = _browser_repo(tmp_path, {"web/specs/glob.spec.ts": loader})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 5;\n"})
    answer = made.answer("ts", base)
    assert answer["whole"] and answer["reasons"] == ["a TypeScript import is computed at runtime"], answer


@needs_both
def test_a_go_file_under_a_deeper_typescript_root_is_go_s_only(tmp_path: Path) -> None:
    """TypeScript cannot import a Go file, so a deeper TypeScript root adds no claim on it."""
    made = Repo(tmp_path, {**TS_FILES, "go.mod": "module example-app\n\ngo 1.21\n",
                           "web/handler.go": "package web\nconst H = 1\n",
                           "web/handler_test.go": 'package web\nimport "testing"\nfunc TestH(t *testing.T) { _ = H }\n'},
                {"repository": "example-org/example-app", "go": {"module": "."},
                 "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
                 "jobs": {"CI: go": {"go": ["./**"]}, "CI: browser": {"ts": ["web/specs/**"]}}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/handler.go": "package web\nconst H = 2\n"})
    plan = made.answer("jobs", base)
    assert not plan["whole"] and _names(plan) == {"CI: go"}, plan


# Round four, review three.


@needs_ts
@pytest.mark.parametrize("asset", [
    ("web/src/Comp.vue", '<script lang="ts">\nimport {value} from "./value";\nexport default {value};\n</script>\n',
     "../src/Comp.vue"),
], ids=["vue"])
def test_an_asset_that_can_import_runs_the_typescript_suite_whole(tmp_path: Path, asset: tuple) -> None:
    name, text, specifier = asset
    made = _browser_repo(tmp_path, {
        "web/src/types.d.ts": 'declare module "*.vue";\ndeclare module "*.css";\n',
        name: text, "web/src/theme.css": "body {}\n",
        "web/specs/glob.spec.ts": f'import "{specifier}";\nexport const ok = 1;\n',
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 5;\n", "web/src/theme.css": "body { color: red }\n"})
    answer = made.answer("ts", base)
    assert answer["whole"] and answer["reasons"] == ["a TypeScript import could not be resolved"], answer


@needs_ts
@pytest.mark.parametrize("loader", [
    'declare const module: any;\nexport const v = module.require("../src/value");\n',
    'declare const require: any;\nexport const v = require.main.require("../src/value");\n',
    'export const v = (globalThis as any).require("../src/value");\n',
    'import {createRequire as cr} from "node:module";\nconst load = cr(__filename);\nexport const v = load("../src/value");\n',
], ids=["module-require", "main-require", "global-require", "create-require-alias"])
def test_any_other_require_runs_the_typescript_suite_whole(tmp_path: Path, loader: str) -> None:
    made = _browser_repo(tmp_path, {"web/specs/glob.spec.ts": loader})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 5;\n"})
    answer = made.answer("ts", base)
    assert answer["whole"] and answer["reasons"] == ["a TypeScript import is computed at runtime"], answer


@needs_ts
def test_require_in_a_type_query_is_not_a_loader(tmp_path: Path) -> None:
    made = _browser_repo(tmp_path, {"web/specs/glob.spec.ts":
                                    'declare const require: any;\ntype R = typeof require.resolve;\nexport const r: R | null = null;\n'})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/specs/page.spec.ts": 'export const url = "/x";\n'})
    assert made.answer("ts", base)["tests"] == ["web/specs/page.spec.ts"]


@needs_go
def test_a_reader_that_is_ci_configuration_runs_the_whole_matrix(tmp_path: Path) -> None:
    workflow = "on: pull_request\njobs:\n  db:\n    runs-on: ubuntu-latest\n    steps:\n      - run: psql < data/seed.sql\n"
    files = {**GO_FILES, "data/seed.sql": "select 1;\n", ".github/workflows/db.yml": workflow,
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "seed.sql"\n'}
    config = _go_config(**{"CI: go": {"go": ["./**"]}, "CI: integration": {"paths": ["integration/**"]},
                           "CI: meta": {"paths": [".github/**"]}})
    config["data"] = {"paths": ["data/**"]}
    made = Repo(tmp_path, files, config)
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/seed.sql": "select 2;\n"})
    plan = made.answer("jobs", base)
    assert plan["whole"] and plan["reasons"] == [
        "selection or CI configuration changed: .github/workflows/db.yml reads data/seed.sql"], plan


@needs_both
def test_a_script_file_in_the_go_module_under_a_root_ts_tree_keeps_the_go_jobs(tmp_path: Path) -> None:
    """`ts.roots` of `.` holds everything, but the Go module is the nearer tree."""
    files = {**GO_FILES, **TS_FILES, "server/web/static/app.js": "console.log(1);\n",
             "server/web/web.go": "package web\n",
             "server/web/web_test.go": 'package web\nimport (\n"os"\n"testing"\n)\n'
                                       'func TestA(t *testing.T) { _, _ = os.ReadFile("static/app.js") }\n'}
    config = _go_config(**{"CI: go": {"go": ["./**"]}, "CI: browser": {"ts": ["web/specs/**"]}})
    config["ts"] = {"roots": ["."], "tsconfig": "web/tsconfig.json"}
    made = Repo(tmp_path, files, config)
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/web/static/app.js": "console.log(2);\n"})
    assert made.answer("go", base)["whole"]
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: go" in _names(plan), plan


@needs_both
def test_typescript_roots_inside_the_go_module_keep_typescript_files_typescript_s(tmp_path: Path) -> None:
    """The nearer tree decides: roots inside the module leave a TypeScript change to the
    browser jobs."""
    files = {**GO_FILES, **{f"server/{name}": text for name, text in TS_FILES.items()}}
    config = _go_config(**{"CI: go": {"go": ["./**"]}, "CI: browser": {"ts": ["server/web/specs/**"]}})
    config["ts"] = {"roots": ["server/web"], "tsconfig": "server/web/tsconfig.json"}
    made = Repo(tmp_path, files, config)
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/web/src/value.ts": "export const value = 9;\n"})
    plan = made.answer("jobs", base)
    assert not plan["whole"] and _names(plan) == {"CI: browser"}, plan


# Round four, review six: forms a stylesheet, an SVG or a loader can take. The changed file
# is also imported directly by page.spec, so it is in the graph; reader.spec reaches it only
# through the form under test.

READER_SPEC = "web/specs/reader.spec.ts"
GLOB_SPEC = "web/specs/glob.spec.ts"
CJS_TSCONFIG = '{"compilerOptions":{"baseUrl":".","module":"commonjs","paths":{"@/*":["./src/*"]}}}'

STYLE_REACH = [
    ("scss-import",
     {"web/src/app.scss": "@import \"other\";\nbody { color: red; }\n",
      "web/src/_other.scss": "$c: red;\n"}, "app.scss", "web/src/_other.scss"),
    ("css-url-svg",
     {"web/src/app.css": ".b { background: url(./bg.svg); }\n",
      "web/src/bg.svg": '<svg xmlns="http://www.w3.org/2000/svg"/>\n'}, "app.css", "web/src/bg.svg"),
    ("scss-line-comment-hides-import",
     {"web/src/app.scss": "// see partials/*\n@import \"other\";\n// end of list */\nbody { color: red; }\n",
      "web/src/_other.scss": "$c: red;\n"}, "app.scss", "web/src/_other.scss"),
    ("css-string-hides-url",
     {"web/src/app.css": '.a::before { content: "/*"; }\n.b { background: url(./bg.svg); }\n.c::after { content: "*/"; }\n',
      "web/src/bg.svg": '<svg xmlns="http://www.w3.org/2000/svg"/>\n'}, "app.css", "web/src/bg.svg"),
    ("tilde-alias-vue-cli",
     {"web/src/app.scss": '@import "~@/styles/vars";\nbody { color: $c; }\n',
      "web/src/styles/_vars.scss": "$c: red;\n"}, "app.scss", "web/src/styles/_vars.scss"),
    ("tilde-nuxt",
     {"web/src/app.scss": '@import "~/styles/vars";\n',
      "web/src/styles/_vars.scss": "$c: red;\n"}, "app.scss", "web/src/styles/_vars.scss"),
    ("tilde-url",
     {"web/src/app.css": '.a { background: url("~@/assets/bg.png"); }\n',
      "web/src/assets/bg.png": "png\n"}, "app.css", "web/src/assets/bg.png"),
    ("sass-interpolated-url",
     {"web/src/app.scss": '$base: "./icons";\n.a { background: url(#{$base}/x.png); }\n',
      "web/src/icons/x.png": "png\n"}, "app.scss", "web/src/icons/x.png"),
    ("sass-interpolated-url-quoted",
     {"web/src/app.scss": '$base: "./icons";\n.a { background: url("#{$base}/x.png"); }\n',
      "web/src/icons/x.png": "png\n"}, "app.scss", "web/src/icons/x.png"),
    ("indented-sass-unquoted-import",
     {"web/src/app.sass": '@use "vars"\n@import other\n.a\n  color: red\n',
      "web/src/_vars.sass": "$c: red\n", "web/src/_other.sass": "$d: blue\n"}, "app.sass", "web/src/_other.sass"),
    ("sass-import-only-file",
     {"web/src/app.scss": '@import "theme";\n',
      "web/src/_theme.scss": "$c: red;\n", "web/src/_theme.import.scss": '@forward "theme";\n$d: 1;\n'},
     "app.scss", "web/src/_theme.import.scss"),
    ("tailwind-config-directive",
     {"web/src/app.css": '@config "./tailwind.config.ts";\n@tailwind base;\n@tailwind utilities;\n',
      "web/src/tailwind.config.ts": "export default { theme: {} };\n"}, "app.css", "web/src/tailwind.config.ts"),
    ("tailwind-reference-directive",
     {"web/src/btn.module.css": '@reference "./app.css";\n.btn { @apply bg-blue-500; }\n',
      "web/src/app.css": "@theme { --color-blue-500: #00f; }\n"}, "btn.module.css", "web/src/app.css"),
    ("tailwind-source-directive",
     {"web/src/app.css": '@source "./widgets";\n@tailwind utilities;\n',
      "web/src/widgets/w.ts": 'export const c = "p-4";\n'}, "app.css", "web/src/widgets/w.ts"),
    ("svg-char-ref-url",
     {"web/src/logo.svg": '<svg xmlns="http://www.w3.org/2000/svg"><style>.a{fill:&#117;rl(./other.svg#p)}</style><rect class="a"/></svg>\n',
      "web/src/other.svg": '<svg xmlns="http://www.w3.org/2000/svg"/>\n'}, "logo.svg", "web/src/other.svg"),
    ("css-typed-module-dts",
     {"web/src/a.module.css": ".a { color: red; }\n",
      "web/src/a.module.css.d.ts": "declare const s: {a: string};\nexport default s;\n"}, "a.module.css", "web/src/a.module.css"),
    ("icss-import",
     {"web/src/a.module.css": ':import("./colors.css") { primary: primary; }\n.a { color: primary; }\n',
      "web/src/colors.css": ":export { primary: red; }\n"}, "a.module.css", "web/src/colors.css"),
    # Review seven: a reference inside a string, an indented-syntax comment, SMIL.
    ("less-escaped-url",
     {"web/src/a.less": '.a { background: ~"url(bg.png)"; }\n', "web/src/bg.png": "png\n"}, "a.less", "web/src/bg.png"),
    ("scss-unquote-url",
     {"web/src/a.scss": '.a { background: unquote("url(bg.png)"); }\n', "web/src/bg.png": "png\n"}, "a.scss", "web/src/bg.png"),
    ("scss-string-import",
     {"web/src/a.scss": '$x: "@import \'other\'";\n', "web/src/_other.scss": "$c: red;\n"}, "a.scss", "web/src/_other.scss"),
    ("sass-indented-open-comment",
     {"web/src/app.sass": '/* Section: theme\n@use "vars"\n.a\n  color: vars.$c\n// end */\n',
      "web/src/_vars.sass": "$c: red\n"}, "app.sass", "web/src/_vars.sass"),
    ("svg-smil-set-href",
     {"web/src/logo.svg": '<svg xmlns="http://www.w3.org/2000/svg"><image width="1" height="1"><set attributeName="href" to="other.png"/></image></svg>\n',
      "web/src/other.png": "png\n"}, "logo.svg", "web/src/other.png"),
    ("svg-smil-animate-values",
     {"web/src/logo.svg": '<svg xmlns="http://www.w3.org/2000/svg"><use><animate attributeName="xlink:href" values="other.svg#a" dur="1s"/></use></svg>\n',
      "web/src/other.svg": '<svg xmlns="http://www.w3.org/2000/svg"/>\n'}, "logo.svg", "web/src/other.svg"),
]

STYLE_NARROW = [
    ("cra-index", {"web/src/index.css": "body {\n  margin: 0;\n  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;\n}\ncode {\n  font-family: source-code-pro, Menlo, monospace;\n}\n"}, "index.css"),
    ("vite-index", {"web/src/index.css": ":root {\n  font-family: Inter, system-ui, Avenir, Helvetica, Arial, sans-serif;\n  color-scheme: light dark;\n}\na { color: #646cff; }\n@media (prefers-color-scheme: light) { :root { color: #213547; } }\n"}, "index.css"),
    ("tailwind3", {"web/src/index.css": "@tailwind base;\n@tailwind components;\n@tailwind utilities;\n.btn { @apply px-4 py-2; }\n"}, "index.css"),
    ("use-with-string", {"web/src/app.scss": '@use "vars" with ($font: "Inter");\n', "web/src/_vars.scss": '$font: "x" !default;\n'}, "app.scss"),
    ("font-iefix", {"web/src/app.css": "@font-face { font-family: X; src: url('./x.eot?#iefix') format('embedded-opentype'); }\n", "web/src/x.eot": "x\n"}, "app.css"),
    ("data-svg-nested-url", {"web/src/app.css": ".a { background: url(\"data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg'><rect fill='url(%23g)'/></svg>\"); }\n"}, "app.css"),
    ("namespace", {"web/src/app.css": "@namespace svg url(http://www.w3.org/2000/svg);\n"}, "app.css"),
    ("scss-line-comment-apostrophe", {"web/src/app.scss": "// don't touch\n.a { color: red; }\n"}, "app.scss"),
    ("svg-xlink-ns", {"web/src/logo.svg": '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"><use xlink:href="#a"/></svg>\n'}, "logo.svg"),
    ("svg-xml-decl", {"web/src/logo.svg": '<?xml version="1.0" encoding="UTF-8"?>\n<!-- Generator: Adobe Illustrator -->\n<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><path d="M0 0"/></svg>\n'}, "logo.svg"),
    ("svg-sodipodi", {"web/src/logo.svg": '<svg xmlns="http://www.w3.org/2000/svg" xmlns:sodipodi="http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd" sodipodi:docname="logo.svg"><path d="M0 0"/></svg>\n'}, "logo.svg"),
    # Review seven: strings and at-rules that name no file.
    ("breadcrumb-slash", {"web/src/app.css": '.crumb + .crumb::before { content: "/"; padding: 0 .5rem; }\n'}, "app.css"),
    ("namespace-quoted", {"web/src/app.css": '@namespace svg "http://www.w3.org/2000/svg";\n'}, "app.css"),
    ("less-var-source-prefix", {"web/src/a.less": '@source-color: #333;\n.a { color: @source-color; }\n'}, "a.less"),
    ("less-var-config-prefix", {"web/src/a.less": '@config-gutter: 8px;\n.a { margin: @config-gutter; }\n'}, "a.less"),
    ("less-var-value-prefix", {"web/src/a.less": '@value-gap: 8px;\n.a { margin: @value-gap; }\n'}, "a.less"),
    ("tailwind4-theme-font", {"web/src/app.css": '@theme {\n  --font-display: "Satoshi", "sans-serif";\n}\n'}, "app.css"),
    ("charset", {"web/src/app.css": '@charset "UTF-8";\nbody { margin: 0; }\n'}, "app.css"),
    ("aspect-string-ratio", {"web/src/app.scss": '$ratios: ("16/9": 56.25%, "4/3": 75%);\n'}, "app.scss"),
    ("grid-areas", {"web/src/app.css": '.g { grid-template-areas: "head head" "side main"; }\n'}, "app.css"),
    ("sass-indented-comment", {"web/src/app.sass": '// colours\n  of the theme\n.a\n  color: red // main\n', }, "app.sass"),
    ("tailwind3-theme-fn", {"web/src/app.css": '@media (min-width: theme("screens.md")) { .a { font-family: theme("fontFamily.sans"); } }\n'}, "app.css"),
]

LOADER_REACH = [
    ("require-computed", 'declare const require: any;\nconst n = "../src/value";\nexport const v = require(n);\n', None),
    ("globalThis-eval-call", 'export const v = globalThis.eval("import(\'../src/value.js\')");\n', None),
    ("window-eval-call", 'declare const window: any;\nexport const v = window.eval("import(\'../src/value.js\')");\n', None),
    ("globalThis-Function-call", 'export const v = (globalThis as any).Function("return import(\'../src/value.js\')")();\n', None),
    ("new-globalThis-Worker-literal", 'export const w = new (globalThis as any).Worker("../src/value.ts");\n', None),
    ("new-wt-Worker-computed", 'import * as wt from "node:worker_threads";\nconst f = "../src/value.js";\nexport const w = new wt.Worker(f);\n', None),
    ("worker-alias", 'const W = Worker;\nconst f = "../src/value.js";\nexport const w = new W(f);\n', None),
    ("module-alias-load", 'import nodeModule from "node:module";\nexport const v = (nodeModule as any)._load("../src/value", null, false);\n', None),
    ("module-destructure-load", 'declare const require: any;\nconst {_load} = require("node:module");\nexport const v = _load("../src/value", null, false);\n', None),
    ("module-constructor-load", 'declare const module: any;\nexport const v = module.constructor._load("../src/value", null, false);\n', None),
    ("esm-syntax-cjs-module-computed", 'declare const module: any;\nconst k = "req" + "uire";\nexport const v = module[k]("../src/value");\n', CJS_TSCONFIG),
    ("esm-syntax-module-computed-default", 'declare const module: any;\nconst k = "req" + "uire";\nexport const v = module[k]("../src/value");\n', None),
    # Review seven: a loader under another name, by a string or computed key, through a host
    # object or a constructor, and the runtimes that run a file by path.
    ("import-alias-worker", 'import {Worker as W} from "node:worker_threads";\nconst f = "../src/value.js";\nexport const w = new W(f);\n', None),
    ("export-alias-worker", 'const f = "../src/value.js";\nexport {Worker as W};\nexport const w = new Worker(f);\n', None),
    ("destructure-string-key-eval", 'const {"eval": e} = globalThis as any;\nexport const v = e("import(\'../src/value.js\')");\n', None),
    ("destructure-computed-key-function", 'const {["Function"]: F} = globalThis as any;\nexport const v = F("return import(\'../src/value.js\')")();\n', None),
    ("destructure-string-key-require", 'declare const module: any;\nconst {"require": r} = module;\nexport const v = r("../src/value");\n', None),
    ("reflect-get-eval", 'const e = Reflect.get(globalThis, "eval");\nexport const v = e("import(\'../src/value.js\')");\n', None),
    ("global-computed-key", 'const k = "ev" + "al";\nexport const v = (globalThis as any)[k]("import(\'../src/value.js\')");\n', None),
    ("global-alias", 'const g: any = globalThis;\nexport const v = g.eval("import(\'../src/value.js\')");\n', None),
    ("global-comma", 'export const v = (0, globalThis as any).eval("import(\'../src/value.js\')");\n', None),
    ("global-argument", 'const run = (g: any) => g.eval("import(\'../src/value.js\')");\nexport const v = run(globalThis);\n', None),
    ("window-top-alias", 'declare const window: any;\nconst t = window.top;\nexport const v = t.eval("import(\'../src/value.js\')");\n', None),
    ("window-window-eval", 'declare const window: any;\nexport const v = window.window.eval("import(\'../src/value.js\')");\n', None),
    ("eval-call-member", 'export const v = eval.call(null, "import(\'../src/value.js\')");\n', None),
    ("constructor-function", 'export const v = (() => 0).constructor("return import(\'../src/value.js\')")();\n', None),
    ("constructor-element", 'export const v = (() => 0)["constructor"]("return import(\'../src/value.js\')")();\n', None),
    ("constructor-alias", 'const F = Object.getPrototypeOf(async () => 0).constructor;\nexport const v = F("return import(\'../src/value.js\')")();\n', None),
    ("class-extends-worker", 'class W extends Worker {}\nconst f = "../src/value.js";\nexport const w = new W(f);\n', None),
    ("import-equals-eval", 'import e = globalThis.eval;\nexport const v = e("import(\'../src/value.js\')");\n', None),
    ("import-equals-worker", 'import W = globalThis.Worker;\nconst f = "../src/value.js";\nexport const w = new W(f);\n', None),
    ("import-equals-function", 'import F = globalThis.Function;\nexport const v = F("return import(\'../src/value.js\')")();\n', None),
    ("builtin-module-computed", 'import Module from "node:module";\nconst k = "_lo" + "ad";\nexport const v = (Module as any)[k]("../src/value", null, false);\n', None),
    ("module-constructor-computed", 'declare const module: any;\nconst k = "_lo" + "ad";\nexport const v = module.constructor[k]("../src/value", null, false);\n', None),
    ("vm-run", 'import vm from "node:vm";\nexport const v = vm.runInThisContext("1");\n', None),
    ("vm-require", 'declare const require: any;\nexport const v = require("vm").runInThisContext("1");\n', None),
    ("child-process-fork", 'import {fork} from "node:child_process";\nimport path from "node:path";\nexport const c = fork(path.join(__dirname, "../src/value.js"));\n', None),
    ("child-process-dynamic", 'export const c = import("child_process");\n', None),
    ("cluster-fork", 'import cluster from "node:cluster";\nexport const c = cluster.fork();\n', None),
    ("jest-alias-require-actual", 'import {jest as j} from "@jest/globals";\nexport const v = j.requireActual("../src/value");\n', None),
    ("jest-destructure-require-actual", 'declare const jest: any;\nconst {requireActual} = jest;\nexport const v = requireActual("../src/value");\n', None),
    ("jest-element-require-actual", 'declare const jest: any;\nexport const v = jest["requireActual"]("../src/value");\n', None),
    ("jest-alias-value", 'declare const jest: any;\nconst j = jest;\nexport const v = j.requireActual("../src/value");\n', None),
    ("vi-alias-import", 'declare const vi: any;\nconst {importActual} = vi;\nexport const v = importActual("../src/value");\n', None),
    ("jest-loader-value", 'declare const jest: any;\nconst load = jest.requireActual;\nexport const v = load("../src/value");\n', None),
    # The whole-diff review: more names of the global object, locals by scope, calls that
    # return their target, a spy on a loader, getBuiltinModule, a string timer, a namespace
    # import of the framework.
    ("default-view-eval", 'declare const document: any;\nexport const v = document.defaultView.eval("import(\'../src/value.js\')");\n', None),
    ("bare-top-eval", 'export const v = (top as any).eval("import(\'../src/value.js\')");\n', None),
    ("bare-parent-eval", 'export const v = (parent as any).eval("import(\'../src/value.js\')");\n', None),
    ("bare-frames-eval", 'export const v = (frames as any).eval("import(\'../src/value.js\')");\n', None),
    ("self-local-elsewhere", 'export function bind(this: unknown) { const self = this; return self; }\nexport const v = (self as any).eval("import(\'../src/value.js\')");\n', None),
    ("window-local-elsewhere", 'export const size = (window: {innerWidth: number}) => window.innerWidth;\nexport const v = (window as any).eval("import(\'../src/value.js\')");\n', None),
    ("object-assign-return", 'const g: any = Object.assign(globalThis, {});\nexport const v = g.eval("import(\'../src/value.js\')");\n', None),
    ("define-property-return", 'const g: any = Object.defineProperty(globalThis, "x", {value: 1});\nexport const v = g.eval("import(\'../src/value.js\')");\n', None),
    ("spyon-eval", 'declare const jest: any;\nconst e = jest.spyOn(globalThis, "eval");\nexport const v = e("import(\'../src/value.js\')");\n', None),
    ("destructure-constructor", 'const {constructor: F} = (() => 0) as any;\nexport const v = F("return import(\'../src/value.js\')")();\n', None),
    ("getBuiltinModule-vm", 'export const v = (process as any).getBuiltinModule("vm").runInThisContext("import(\'../src/value.js\')");\n', None),
    ("getBuiltinModule-load", 'export const v = (process as any).getBuiltinModule("module")._load("../src/value", null, false);\n', None),
    ("getBuiltinModule-fork", 'import path from "node:path";\nexport const c = (process as any).getBuiltinModule("child_process").fork(path.join(__dirname, "../src/value.js"));\n', None),
    ("settimeout-string", 'export const t = (setTimeout as any)("import(\'../src/value.js\')", 0);\n', None),
    ("vi-namespace-import-actual", 'import * as V from "vitest";\nexport const v = (V as any).vi.importActual("../src/value");\n', None),
]

LOADER_NARROW = [
    ("declare-fn-require-param", 'declare function wrap(require: (id: string) => unknown): void;\nexport const x = 1;\n'),
    ("fn-type-require-param", 'export type Loader = (require: (id: string) => unknown) => void;\n'),
    # Review seven: ordinary code that names a loader without running one.
    ("instanceof-function", 'export function next<T>(value: T | ((p: T) => T), prev: T): T {\n  return value instanceof Function ? value(prev) : value;\n}\n'),
    ("function-prototype", 'export const call = Function.prototype.call.bind(Object.prototype.hasOwnProperty);\n'),
    ("ioredis-eval", 'declare const redis: {eval(s: string, n: number): Promise<unknown>};\nexport const r = () => redis.eval("return 1", 0);\n'),
    ("jexl-eval", 'declare const jexl: any;\nexport const r = () => jexl.eval("a + 1", {a: 1});\n'),
    ("temporal-worker-create", 'declare const Worker: {create(o: object): Promise<unknown>};\nexport const w = () => Worker.create({taskQueue: "q"});\n'),
    ("interface-extends-worker", 'export interface TypedWorker extends Worker { post(n: number): void }\nexport const x = 1;\n'),
    ("interface-extends-function", 'export interface Callable extends Function { tag: string }\nexport const x = 1;\n'),
    ("feature-detect-worker", 'export const ok = typeof window !== "undefined" && !!window.Worker;\n'),
    ("super-load", 'class A { _load() { return 1; } }\nexport class B extends A { _load() { return super._load() + 1; } }\n'),
    ("define-window-property", 'Object.defineProperty(window, "matchMedia", {writable: true, value: () => ({matches: false})});\nexport const x = 1;\n'),
    ("spy-on-window", 'declare const jest: any;\nexport const spy = jest.spyOn(window, "alert");\n'),
    ("global-member", 'globalThis.fetch = async () => new Response("{}");\nexport const href = window.location.href;\n'),
    ("jest-mock-call", 'declare const jest: any;\njest.mock("../src/value");\nexport const f = jest.fn();\n'),
    ("this-constructor-name", 'export class AppError extends Error {\n  constructor(m: string) { super(m); this.name = this.constructor.name; }\n}\n'),
    ("constructor-compare", 'export const plain = (o: object) => o.constructor === Object;\n'),
    ("element-access", 'const table: Record<string, () => number> = {a: () => 1};\nconst k = "a";\nexport const v = table[k]();\n'),
    ("declare-global", 'declare global { interface Window { appVersion: string } }\nexport const x = 1;\n'),
    ("member-module", 'export const rules = (config: {module: {rules: string[]}}) => config.module.rules;\n'),
    ("member-self-links", 'export const href = (links: {self: string}) => links.self;\n'),
    ("member-global-opt", 'export const g = (o: {global: boolean}) => o.global;\n'),
    ("member-window", 'export class A { window = 1; get w() { return this.window; } }\n'),
    ("shorthand-local", 'const module = 1;\nexport const o = {module};\n'),
    ("binding-self", 'export const f = (l: {self: string}) => { const {self: href} = l; return href; };\n'),
    ("storybook-main", 'export default {\n  webpackFinal: async (config: any) => {\n    config.module.rules.push({test: /\\.svg$/});\n    return config;\n  },\n};\n'),
    ("vi-mock-import", 'declare const vi: any;\nvi.mock(import("../src/value"), () => ({value: 2}));\nexport const x = 1;\n'),
    ("vi-mock-child-process", 'declare const vi: any;\nvi.mock("node:child_process");\nexport const x = 1;\n'),
    ("settimeout-function", 'export const t = setTimeout(() => 1, 0);\n'),
    ("fire-event-window", 'declare const fireEvent: any;\nfireEvent.scroll(window, {target: {scrollY: 100}});\nexport const x = 1;\n'),
    ("fetch-mock", 'declare const fetchMock: any;\nfetchMock.mock("/api", 200);\nexport const x = 1;\n'),
    ("calendar-default-view", 'declare const props: {defaultView: string};\nexport const view = props.defaultView;\nconst options: any = {};\noptions.defaultView = "timeGridWeek";\n'),
    ("import-top", 'import {value as top} from "../src/value";\nexport const p = {placement: top};\n'),
    ("import-parent-default", 'import parent from "../src/value";\nexport const p = parent;\n'),
    ("define-property-in-callback", 'declare const beforeEach: any;\nbeforeEach(() => Object.defineProperty(window, "innerWidth", {value: 500, writable: true}));\nexport const x = 1;\n'),
    ("define-property-computed-key", 'const m: Record<string, number> = {a: 1};\nObject.entries(m).forEach(([key, value]) => { Object.defineProperty(window, key, {value}); });\nexport const x = 1;\n'),
    ("define-properties", 'Object.defineProperties(window, {innerWidth: {value: 500}});\nexport const x = 1;\n'),
    ("prototype-clone", 'export function Foo(this: any) {}\nFoo.prototype.clone = function (this: any) { return new this.constructor(); };\n'),
]


@needs_ts
@pytest.mark.parametrize("files, entry, changed", [c[1:] for c in STYLE_REACH], ids=[c[0] for c in STYLE_REACH])
def test_every_stylesheet_or_svg_reference_is_followed_or_runs_whole(
        tmp_path: Path, files: dict[str, str], entry: str, changed: str) -> None:
    files = {**files, "web/specs/page.spec.ts": f'import "../{changed[4:]}";\nexport const url = "/";\n'}
    made = _styled(tmp_path, files, entry)
    base = made.git("rev-parse", "HEAD")
    made.commit({changed: files[changed] + "\n"})
    answer = made.answer("ts", base)
    assert answer["whole"] or READER_SPEC in answer["tests"], answer


@needs_ts
@pytest.mark.parametrize("files, entry", [c[1:] for c in STYLE_NARROW], ids=[c[0] for c in STYLE_NARROW])
def test_a_common_stylesheet_or_svg_stays_narrow(tmp_path: Path, files: dict[str, str], entry: str) -> None:
    made = _styled(tmp_path, files, entry)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/specs/page.spec.ts": 'export const url = "/x";\n'})
    answer = made.answer("ts", base)
    assert not answer["whole"], answer


@needs_ts
@pytest.mark.parametrize("text, tsconfig", [c[1:] for c in LOADER_REACH], ids=[c[0] for c in LOADER_REACH])
def test_every_loader_form_is_followed_or_runs_whole(tmp_path: Path, text: str, tsconfig: str | None) -> None:
    extra = {GLOB_SPEC: text}
    if tsconfig:
        extra["web/tsconfig.json"] = tsconfig
    made = _browser_repo(tmp_path, extra)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 5;\n"})
    answer = made.answer("ts", base)
    assert answer["whole"] or GLOB_SPEC in answer["tests"], answer


@needs_ts
@pytest.mark.parametrize("text", [c[1] for c in LOADER_NARROW], ids=[c[0] for c in LOADER_NARROW])
def test_a_declaration_named_like_a_loader_stays_narrow(tmp_path: Path, text: str) -> None:
    made = _browser_repo(tmp_path, {GLOB_SPEC: text})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/specs/page.spec.ts": 'export const url = "/x";\n'})
    answer = made.answer("ts", base)
    assert not answer["whole"], answer


@needs_ts
def test_a_script_a_followed_worker_imports_is_followed_or_runs_whole(tmp_path: Path) -> None:
    helper = ('(function (root) { var api = {x: 1};\n'
              '  if (typeof module === "object" && module.exports) module.exports = api; else root.helper = api;\n'
              '})(this);\n')
    made = _browser_repo(tmp_path, {
        "web/src/worker.js": ('importScripts("./helper.js");\n'
                              'self.onmessage = function () { postMessage(self.helper.x); };\n'
                              'if (typeof module === "object") module.exports = {};\n'),
        "web/src/helper.js": helper,
        "web/specs/page.spec.ts": 'import "../src/helper.js";\nexport const url = "/";\n',
        GLOB_SPEC: 'export const w = new Worker("../src/worker.js");\n',
        "web/tsconfig.json": '{"compilerOptions":{"baseUrl":".","allowJs":true,"paths":{"@/*":["./src/*"]}}}',
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/helper.js": helper.replace("x: 1", "x: 2")})
    answer = made.answer("ts", base)
    assert answer["whole"] or GLOB_SPEC in answer["tests"], answer


@needs_ts
def test_a_component_named_like_a_loader_stays_narrow(tmp_path: Path) -> None:
    made = _browser_repo(tmp_path, {
        "web/tsconfig.json": '{"compilerOptions":{"baseUrl":".","jsx":"preserve","paths":{"@/*":["./src/*"]}}}',
        "web/src/Worker.tsx": 'export function Worker(p: {name: string}) { return <li>{p.name}</li>; }\n',
        "web/src/List.tsx": 'import {Worker} from "./Worker";\nexport const List = () => <ul><Worker name="a"/></ul>;\n',
        GLOB_SPEC: 'import {List} from "../src/List";\nexport const l = List;\n',
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/specs/page.spec.ts": 'export const url = "/x";\n'})
    answer = made.answer("ts", base)
    assert not answer["whole"], answer


@needs_ts
@pytest.mark.parametrize("text", [
    'export function bind(this: unknown) {\n  const self = this;\n  return [self].map(item => String(item));\n}\n',
    'const modules = ["a", "b"];\nexport const names = modules.map(module => module.toUpperCase());\n',
], ids=["self-variable", "module-parameter"])
def test_a_local_named_like_the_global_object_stays_narrow(tmp_path: Path, text: str) -> None:
    made = _browser_repo(tmp_path, {GLOB_SPEC: text})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/specs/page.spec.ts": 'export const url = "/x";\n'})
    answer = made.answer("ts", base)
    assert not answer["whole"], answer


# Round four, the whole-diff review: a changed file that no selector claims, and a pull request
# that changes the job layout.

@needs_go
def test_a_file_outside_every_tree_that_go_reads_keeps_the_go_jobs_beside_a_path_job(tmp_path: Path) -> None:
    files = {**GO_FILES, "migrations/0001.sql": "create table a(x int);\n",
             "server/db/db.go": ('package db\nimport "os"\n'
                                 'func Load() ([]byte, error) { return os.ReadFile("../../migrations/0001.sql") }\n'),
             "server/db/db_test.go": ('package db\nimport "testing"\n'
                                      'func TestLoad(t *testing.T) { if _, err := Load(); err != nil { t.Fatal(err) } }\n')}
    made = Repo(tmp_path, files, _go_config(**{
        "CI: server tests": {"go": ["./**"]},
        "CI: image": {"paths": ["image/**", "migrations/**"], "image": "example-app"}}))
    base = made.git("rev-parse", "HEAD")
    made.commit({"migrations/0001.sql": "create table a(y int);\n"})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: server tests" in _names(plan), plan
    assert made.answer("go", base)["whole"]


@needs_go
def test_a_file_outside_every_tree_that_nothing_names_runs_its_path_jobs_only(tmp_path: Path) -> None:
    made = Repo(tmp_path, {**GO_FILES, "docs/guide.txt": "guide\n"}, _go_config(**{
        "CI: server tests": {"go": ["./**"]}, "CI: docs": {"paths": ["docs/**"]}}))
    base = made.git("rev-parse", "HEAD")
    made.commit({"docs/guide.txt": "guide, again\n"})
    plan = made.answer("jobs", base)
    assert not plan["whole"] and _names(plan) == {"CI: docs"}, plan


def _gate(made: Repo, rows: list[tuple[str, str]]) -> list[str]:
    done = made.python(
        "import json\nimport merge_gate as g\nfrom merge_checks import matrix_unproven, checks\n"
        "g.job_notes = lambda job: []\n"
        "raw = [{'name': g.CI_PLAN, 'status': 'completed', 'conclusion': 'success'}]\n"
        "raw += [{'name': n, 'status': 'completed', 'conclusion': c} for n, c in json.loads(sys.argv[2])]\n"
        "print(json.dumps(matrix_unproven({'event': 'pull_request', 'head_sha': 'c' * 40}, checks(raw))))\n",
        json.dumps(rows))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("rows, unproven", [
    ([("CI: server tests (1 of 3)", "success"), ("CI: server tests (2 of 3)", "success"),
      ("CI: server tests (3 of 3)", "success")], []),
    ([("CI: server tests", "success")], []),
    ([("CI: server tests (1 of 3)", "success"), ("CI: server tests (2 of 3)", "failure"),
      ("CI: server tests (3 of 3)", "success")], None),
    ([("CI: server tests (1 of 3)", "success"), ("CI: server tests (2 of 3)", "success")], None),
    ([("CI: server tests (1 of 2)", "success"), ("CI: server tests (1 of 3)", "success"),
      ("CI: server tests (2 of 3)", "success"), ("CI: server tests (3 of 3)", "success")], None),
    ([], None),
], ids=["three-shards", "unsharded", "one-failed", "one-missing", "mixed-layouts", "none"])
def test_the_gate_proves_a_job_by_every_row_of_the_layout_its_run_used(
        tmp_path: Path, rows: list[tuple[str, str]], unproven: list[str] | None) -> None:
    config = _go_config(**{"CI: server tests": {"shards": [{"go": ["./leaf/**"]}, {"go": ["./**"]}]},
                           "CI: docs": {"paths": ["docs/**"]}})
    made = Repo(tmp_path, GO_FILES, config)
    answer = _gate(made, [*rows, ("CI: docs", "success")])
    if unproven is None:
        assert answer, answer
    else:
        assert answer == unproven, answer


@needs_ts
@pytest.mark.parametrize("extra", [
    {"web/src/env.d.ts": 'export {};\ndeclare global { interface Window { appVersion: string } }\n'},
    {"web/tsconfig.json": '{"compilerOptions":{"baseUrl":".","jsx":"preserve","paths":{"@/*":["./src/*"]}}}',
     "web/src/P.tsx": 'declare const Popover: any;\nexport const P = () => <Popover global open />;\n'},
    {"web/src/a.module.css": ".a { color: red; }\n",
     "web/src/a.module.css.d.ts": "declare const s: {a: string};\nexport default s;\n",
     "web/src/b.ts": 'import s from "./a.module.css";\nexport const c = s.a;\n'},
], ids=["global-declaration", "jsx-attribute", "typed-css-module"])
def test_a_file_in_the_roots_that_names_the_global_object_only_as_a_name_stays_narrow(
        tmp_path: Path, extra: dict[str, str]) -> None:
    made = _browser_repo(tmp_path, extra)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 5;\n"})
    answer = made.answer("ts", base)
    assert not answer["whole"], answer


@needs_ts
def test_a_manual_mock_reaches_every_spec_or_runs_whole(tmp_path: Path) -> None:
    made = _browser_repo(tmp_path, {
        "web/src/__mocks__/value.ts": "export const value = 99;\n",
        GLOB_SPEC: ('declare const jest: any;\njest.mock("../src/value");\n'
                    'import {value} from "../src/value";\nexport const v = value;\n'),
        "web/specs/page.spec.ts": 'import {value} from "../src/__mocks__/value";\nexport const v = value;\n',
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/__mocks__/value.ts": "export const value = 100;\n"})
    answer = made.answer("ts", base)
    assert answer["whole"] or GLOB_SPEC in answer["tests"], answer


@needs_ts
def test_a_folder_import_reaches_the_javascript_file_node_would_load(tmp_path: Path) -> None:
    made = _browser_repo(tmp_path, {
        "web/src/dir/index.ts": "export const d = 1;\n",
        "web/src/dir.js": "module.exports = {d: 2};\n",
        GLOB_SPEC: 'import {d} from "../src/dir";\nexport const v = d;\n',
        "web/specs/page.spec.ts": 'import "../src/dir.js";\nexport const url = "/";\n',
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/dir.js": "module.exports = {d: 3};\n"})
    answer = made.answer("ts", base)
    assert answer["whole"] or GLOB_SPEC in answer["tests"], answer


@needs_go
def test_a_module_that_vendors_its_dependencies_is_read_from_the_vendor_folder(tmp_path: Path) -> None:
    files = {**GO_FILES,
             "server/go.mod": "module example-app\n\ngo 1.21\n\nrequire example.com/dep v0.0.0\n",
             "server/vendor/modules.txt": "# example.com/dep v0.0.0\n## explicit\nexample.com/dep\n",
             "server/vendor/example.com/dep/dep.go": "package dep\nconst D = 3\n",
             "server/leaf/leaf.go": 'package leaf\nimport "example.com/dep"\nconst V = dep.D\n'}
    made = Repo(tmp_path, files, _go_config())
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/shared/shared.go": "package shared\nconst S = 3\n"})
    answer = made.answer("go", base)
    assert not answer["whole"] and "./user" in answer["tests"], answer


# Round four, the regression review of the whole-diff fixes.

@needs_go
@pytest.mark.parametrize("namer, text, changed", [
    (".github/workflows/ci.yml",
     "on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: ./scripts/check.sh\n",
     "scripts/check.sh"),
    ("Makefile", "check:\n\t./scripts/check.sh\n", "scripts/check.sh"),
    ("mkdocs.yml", "site_name: x\nnav:\n  - guide.md\n", "scripts/guide.md"),
], ids=["ci-config", "makefile", "mkdocs"])
def test_a_loose_file_named_by_a_file_no_job_runs_keeps_its_path_jobs(
        tmp_path: Path, namer: str, text: str, changed: str) -> None:
    made = Repo(tmp_path, {**GO_FILES, changed: "x\n", namer: text}, _go_config(**{
        "CI: server tests": {"go": ["./**"]}, "CI: scripts": {"paths": ["scripts/**"]}}))
    base = made.git("rev-parse", "HEAD")
    made.commit({changed: "y\n"})
    plan = made.answer("jobs", base)
    assert not plan["whole"] and _names(plan) == {"CI: scripts"}, plan


@needs_go
def test_a_loose_file_its_path_jobs_miss_runs_the_whole_matrix_whoever_names_it(tmp_path: Path) -> None:
    files = {**GO_FILES, "config/settings.yaml": "a: 1\n",
             "image/Dockerfile": "FROM scratch\nCOPY config/settings.yaml /app/settings.yaml\n"}
    made = Repo(tmp_path, files, _go_config(**{
        "CI: server tests": {"go": ["./**"]},
        "CI: image": {"paths": ["image/**"], "image": "example-app"}}))
    base = made.git("rev-parse", "HEAD")
    made.commit({"config/settings.yaml": "a: 2\n"})
    assert made.answer("jobs", base)["whole"]


def test_the_gate_answers_at_once_for_a_huge_shard_count(tmp_path: Path) -> None:
    config = _go_config(**{"CI: server tests": {"shards": [{"go": ["./leaf/**"]}, {"go": ["./**"]}]}})
    made = Repo(tmp_path, GO_FILES, config)
    __import__("time").perf_counter()
    started = __import__("time").perf_counter()
    answer = _gate(made, [("CI: server tests (1 of 999999999999)", "success")])
    assert answer and __import__("time").perf_counter() - started < 5, answer


# Round five.


def test_code_inside_a_data_glob_is_a_reader_of_the_data_it_names(tmp_path: Path) -> None:
    """`scenarios/` holds the scenario, the TypeScript and Go code that loads it, and an index
    of scenarios. The code is read through the import graph, never by its own name, so it reads
    the scenario itself; the index is data and passes the change on to whatever names it."""
    files = {"scenarios/basic.json": "{}\n", "scenarios/index.json": '["basic.json"]\n',
             "scenarios/load.ts": 'export const file = "basic.json";\n',
             "scenarios/load.go": 'package scenarios\nconst File = "basic.json"\n',
             "tools/list.sh": "cat scenarios/index.json\n"}
    made = Repo(tmp_path, files, {"repository": "example-org/example-app",
                                  "data": {"paths": ["scenarios/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"scenarios/basic.json": '{"a":1}\n'})
    answer = made.answer("data", base)
    assert answer["tests"] == ["scenarios/load.go", "scenarios/load.ts", "tools/list.sh"], answer


def test_code_of_another_language_inside_a_data_glob_is_not_dropped(tmp_path: Path) -> None:
    """A Python loader inside the data glob is imported by module, as `data.loader`, so nothing
    names `loader.py`. It reads the data itself: its tests must run, or the whole matrix."""
    files = {"data/x.json": "{}\n", "data/__init__.py": "", "data/loader.py": 'FILE = "x.json"\n',
             "tests/test_loader.py": "from data.loader import FILE\n",
             "tools/check.sh": "jq . data/x.json\n"}
    made = Repo(tmp_path, files, {"repository": "example-org/example-app",
                                  "data": {"paths": ["data/**"]},
                                  "jobs": {"pytests": {"paths": ["tests/**"]},
                                           "lint": {"paths": ["tools/**"]}}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/x.json": '{"a":1}\n'})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "pytests" in _names(plan), plan
    assert made.answer("data", base)["tests"] == ["data/loader.py", "tools/check.sh"]


_PACKAGE_JOBS = {"leaf": {"go": ["./leaf"]}, "user": {"go": ["./user"]}, "ext": {"go": ["./ext"]},
                 "root": {"go": ["."]}, "shared": {"go": ["./shared"]}}


@needs_go
def test_a_go_fixture_in_testdata_that_names_data_is_a_reader(tmp_path: Path) -> None:
    """Go skips `testdata`, but a test behind a build tag can still import a package there, and
    the default graph cannot tell. A `.go` file that names the data is a reader, so Go runs
    whole rather than risk dropping it."""
    files = {**GO_FILES,
             "server/leaf/leaf_test.go": ('package leaf\nimport "testing"\n'
                                          'func TestG(t *testing.T) { _ = "testdata/golden.json" }\n'),
             "server/leaf/testdata/golden.json": "{}\n",
             "server/leaf/testdata/input.go": "package input\n// expected output: golden.json\n"}
    made = Repo(tmp_path, files, {**_go_config(**_PACKAGE_JOBS),
                                  "data": {"paths": ["server/**/testdata/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/leaf/testdata/golden.json": '{"a":1}\n'})
    assert made.answer("go", base)["whole"]
    assert "server/leaf/testdata/input.go" in made.answer("data", base)["tests"]


@needs_go
def test_a_testdata_helper_only_a_tagged_test_imports_is_not_dropped(tmp_path: Path) -> None:
    files = {**GO_FILES, "fixtures/a.json": "{}\n",
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "a.json"\n',
             "server/e2e/e2e.go": "package e2e\n",
             "server/e2e/e2e_test.go": ('//go:build integration\n\npackage e2e\nimport (\n\t"testing"\n'
                                        '\t"example-app/e2e/testdata/helpers"\n)\n'
                                        'func TestE(t *testing.T) { _ = helpers.F }\n'),
             "server/e2e/testdata/helpers/h.go": 'package helpers\nconst F = "a.json"\n'}
    made = Repo(tmp_path, files, {**_go_config(**_PACKAGE_JOBS, e2e={"go": ["./e2e"]}),
                                  "data": {"paths": ["fixtures/**", "server/**/testdata/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"fixtures/a.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert answer["whole"] or "./e2e" in answer["tests"], answer
    plan = made.answer("jobs", base)
    assert plan["whole"] or "e2e" in _names(plan), plan


@needs_go
def test_a_changed_go_loader_inside_a_data_glob_is_placed_by_its_package(tmp_path: Path) -> None:
    """Nothing names `load.go`, but the module builds it: its package's job runs, not every job."""
    files = {**GO_FILES, "server/leaf/scen/basic.json": "{}\n",
             "server/leaf/scen/load.go": 'package scen\nconst F = "basic.json"\n',
             "server/leaf/scen/load_test.go": ('package scen\nimport "testing"\n'
                                               'func TestF(t *testing.T) { _ = F }\n')}
    made = Repo(tmp_path, files, {**_go_config(**_PACKAGE_JOBS, scen={"go": ["./leaf/scen"]}),
                                  "data": {"paths": ["server/leaf/scen/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/leaf/scen/load.go": 'package scen\nconst F = "basic.json"\nconst G = 1\n'})
    assert made.answer("go", base)["tests"] == ["./leaf/scen"]
    plan = made.answer("jobs", base)
    assert not plan["whole"] and _names(plan) == {"scen"}, plan


@needs_go
@pytest.mark.parametrize("note", ["server/scenarios/README", "server/scenarios/basic.feature",
                                  "server/scenarios/basic.golden"])
def test_a_note_or_fixture_inside_a_data_glob_stays_data(tmp_path: Path, note: str) -> None:
    files = {**GO_FILES, "server/scenarios/basic.json": "{}\n", note: "uses basic.json\n",
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "basic.json"\n'}
    made = Repo(tmp_path, files, {**_go_config(**_PACKAGE_JOBS), "data": {"paths": ["server/scenarios/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/scenarios/basic.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert not answer["whole"] and answer["tests"] == [".", "./ext", "./leaf"], answer
    plan = made.answer("jobs", base)
    assert not plan["whole"] and _names(plan) == {"leaf", "ext", "root"}, plan


@needs_go
def test_data_a_go_glob_embeds_is_placed_by_its_package_in_the_matrix(tmp_path: Path) -> None:
    files = {**GO_FILES, "server/scenarios/other.json": "{}\n",
             "server/scenarios/scenarios.go": 'package scenarios\nimport "embed"\n//go:embed *.json\nvar F embed.FS\n'}
    made = Repo(tmp_path, files, {**_go_config(**_PACKAGE_JOBS, scenarios={"go": ["./scenarios"]}),
                                  "data": {"paths": ["server/scenarios/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/scenarios/other.json": '{"a":1}\n'})
    assert made.answer("go", base)["tests"] == ["./scenarios"]
    plan = made.answer("jobs", base)
    assert not plan["whole"] and _names(plan) == {"scenarios"}, plan


def test_a_ci_workflow_a_data_glob_matches_still_runs_the_whole_matrix(tmp_path: Path) -> None:
    files = {"data/x.yml": "a: 1\n", "tools/check.sh": "cat data/x.yml\n",
             ".github/workflows/ci.yml": "on: push\n# reads x.yml\n"}
    made = Repo(tmp_path, files, {"repository": "example-org/example-app",
                                  "data": {"paths": ["**/*.yml"]},
                                  "jobs": {"lint": {"paths": ["tools/**"]},
                                           "docs": {"paths": ["docs/**"]}}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/x.yml": "a: 2\n"})
    assert made.answer("jobs", base)["whole"]


@needs_go
def test_a_go_test_a_build_constraint_excludes_inside_a_data_glob_still_reads_the_data(tmp_path: Path) -> None:
    """`go list` leaves out a test behind `//go:build e2e`, but it is code that runs: it reads
    the scenario it names, so the change cannot skip the job that runs it."""
    files = {**GO_FILES, "server/scenarios/a.json": "{}\n",
             "server/scenarios/scenarios.go": "package scenarios\n",
             "server/scenarios/e2e_test.go": ('//go:build e2e\n\npackage scenarios\nimport "testing"\n'
                                              'func TestA(t *testing.T) { _ = "a.json" }\n'),
             "server/leaf/reader_test.go": ('package leaf\nimport "testing"\n'
                                            'func TestR(t *testing.T) { _ = "a.json" }\n')}
    made = Repo(tmp_path, files, {**_go_config(unit={"go": ["./leaf", "./ext", "."]},
                                               e2e={"go": ["./scenarios"]}),
                                  "data": {"paths": ["server/scenarios/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/scenarios/a.json": '{"a":1}\n'})
    assert made.answer("go", base)["whole"]
    plan = made.answer("jobs", base)
    assert plan["whole"] or "e2e" in _names(plan), plan
    assert "server/scenarios/e2e_test.go" in made.answer("data", base)["tests"]


@needs_go
def test_go_ignores_only_names_inside_the_module(tmp_path: Path) -> None:
    """A module under `_example/` still builds its files: the loader there reads the scenario."""
    files = {"_example/server/go.mod": "module example-app\n\ngo 1.22\n",
             "_example/server/scenarios/a.json": "{}\n",
             "_example/server/scenarios/loader.go": 'package scenarios\nconst F = "a.json"\n',
             "_example/server/scenarios/loader_test.go": ('package scenarios\nimport "testing"\n'
                                                          'func TestF(t *testing.T) { _ = F }\n'),
             "_example/server/other/other_test.go": ('package other\nimport "testing"\n'
                                                     'func TestO(t *testing.T) { _ = "a.json" }\n')}
    made = Repo(tmp_path, files, {"repository": "example-org/example-app",
                                  "go": {"module": "_example/server"},
                                  "data": {"paths": ["_example/server/scenarios/**"]},
                                  "jobs": {"s": {"go": ["./scenarios"]}, "o": {"go": ["./other"]}}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"_example/server/scenarios/a.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert answer["whole"] or "./scenarios" in answer["tests"], answer
    plan = made.answer("jobs", base)
    assert plan["whole"] or "s" in _names(plan), plan


@needs_go
@pytest.mark.parametrize("header", ["//go:build ignore\n\n", "/*\n//go:build ignore\n*/\n\n"])
def test_a_go_file_beside_the_data_is_a_reader_whatever_its_header_says(tmp_path: Path, header: str) -> None:
    """A generator behind `//go:build ignore` is never built, but a header Go reads otherwise is:
    Shipline does not parse headers, so either one is a reader and Go runs whole."""
    files = {**GO_FILES, "server/scenarios/a.json": "{}\n",
             "server/scenarios/gen.go": header + 'package scenarios\nconst F = "a.json"\n',
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "a.json"\n'}
    made = Repo(tmp_path, files, {**_go_config(**_PACKAGE_JOBS), "data": {"paths": ["server/scenarios/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/scenarios/a.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert answer["whole"] or "./scenarios" in answer["tests"], answer


@needs_go
@pytest.mark.parametrize("folder", ["_u", "testdata/u"])
def test_a_package_go_would_skip_is_a_reader_once_imported(tmp_path: Path, folder: str) -> None:
    files = {**GO_FILES, "fixtures/a.json": "{}\n",
             f"server/{folder}/u.go": 'package u\nconst F = "a.json"\n',
             "server/user/user.go": f'package user\nimport "example-app/{folder}"\nconst U = u.F\n',
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "a.json"\n'}
    made = Repo(tmp_path, files, {**_go_config(**_PACKAGE_JOBS),
                                  "data": {"paths": ["fixtures/**", f"server/{folder}/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"fixtures/a.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert answer["whole"] or "./user" in answer["tests"], answer
    plan = made.answer("jobs", base)
    assert plan["whole"] or "user" in _names(plan), plan
