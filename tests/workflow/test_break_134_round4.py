"""Breaking tests for pull request 134, round four.

Round four changes how a data file's readers are found: the scan reads every tracked file
except documentation and the config, and "a data file that names another passes the change
to its own readers". It also decides which selector claims a file by one rule, follows
stylesheets and assets as edges, runs whole for computed loaders, and writes one planner
notice that lists every skipped row.

These tests push on:

- a code file that a `data.paths` glob sweeps in (a fixture loader beside its JSON, a Go
  scenario package beside its scenarios): it used to be a reader, and is now "data";
- the chain of data files naming one another, a cycle, and controls the round must keep;
- a reader that is CI configuration, an unreadable graph and a spec no job covers in the
  job matrix;
- the one skip notice, written by the real planner and read back by the gate;
- two selections at once.

Fixture repositories come from `selection_break_134.py`; Go and TypeScript run for real.
"""

from __future__ import annotations

import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from workflow.selection_break_134 import GO_FILES, TS_FILES, Repo, _names, _pull_request_merge, needs_go

needs_ts = pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("node")),
                              reason="TypeScript is not installed")

REPOSITORY = "example-org/example-app"
BROWSER = {"CI: browser (1 of 3)", "CI: browser (2 of 3)", "CI: browser (3 of 3)"}


# 1. A code file inside a data glob is no longer a reader.


def _ts_loader_repo(tmp_path: Path) -> Repo:
    """`web/fixtures/` holds the scenario `basic.json` and the module that loads it at run time,
    `load.ts`. The data glob `web/fixtures/**` sweeps both in. `loader.spec.ts` imports the
    loader; `named.spec.ts` names the scenario itself."""
    files = {
        **TS_FILES,
        "web/fixtures/basic.json": '{"a":1}\n',
        "web/fixtures/load.ts": ('import {readFileSync} from "node:fs";\n'
                                 'export const load = () => readFileSync(__dirname + "/basic.json", "utf8");\n'),
        "web/specs/loader.spec.ts": 'import {load} from "../fixtures/load";\nexport const seen = load;\n',
        "web/specs/named.spec.ts": 'export const file = "basic.json";\n',
        "web/node.d.ts": ('declare module "node:fs" { export function readFileSync(p: string, e: string): string; }\n'
                          'declare const __dirname: string;\n'),
    }
    return Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json", "whole": ["web/node.d.ts"]},
        "data": {"paths": ["web/fixtures/**"]},
        "jobs": {
            "CI: browser": {"shards": [{"ts": ["web/specs/loader.spec.ts"]},
                                      {"ts": ["web/specs/named.spec.ts"]},
                                      {"ts": ["web/specs/reader.spec.ts", "web/specs/page.spec.ts"]}]},
            "CI: image": {"paths": ["image/**"], "image": "example-app"},
        },
    })


@needs_ts
def test_a_loader_inside_the_data_glob_changed_alone_selects_its_spec(tmp_path: Path) -> None:
    """The control: the loader, changed, is in the import graph and selects the spec that
    imports it."""
    made = _ts_loader_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/fixtures/load.ts": made.repo.joinpath("web/fixtures/load.ts").read_text() + "// x\n"})
    answer = made.answer("ts", base)
    assert answer["whole"] or "web/specs/loader.spec.ts" in answer["tests"], answer


@needs_ts
def test_a_loader_inside_the_data_glob_still_reads_the_data_it_names(tmp_path: Path) -> None:
    """Round four: "a data file that names another passes the change to its own readers".
    `load.ts` names `basic.json`, but the glob makes it data, so its readers are files that name
    `load.ts`. `loader.spec.ts` imports `../fixtures/load` without the suffix, so it is not one.
    In round three `load.ts` was a reader and `loader.spec.ts` was selected; now a change to
    the scenario selects only `named.spec.ts` and the spec that runs the loader is skipped."""
    made = _ts_loader_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/fixtures/basic.json": '{"a":2}\n'})
    answer = made.answer("ts", base)
    assert answer["whole"] or "web/specs/loader.spec.ts" in answer["tests"], (
        f"the spec that runs the loader of basic.json was not selected: {answer}")


@needs_ts
def test_a_loader_inside_the_data_glob_keeps_its_browser_shard(tmp_path: Path) -> None:
    made = _ts_loader_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/fixtures/basic.json": '{"a":2}\n'})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: browser (1 of 3)" in _names(plan), (
        f"the shard of the spec that runs the loader of basic.json was skipped: "
        f"{sorted(_names(plan))}, skipped {plan['skipped']}")


def _go_scenarios_repo(tmp_path: Path) -> Repo:
    """`server/scenarios/` holds the scenario `basic.json` and the Go package that loads it at
    run time; `server/user` imports that package. `server/leaf` names the scenario as well."""
    files = {
        **GO_FILES,
        "server/scenarios/basic.json": "{}\n",
        "server/scenarios/scenarios.go": 'package scenarios\nconst File = "basic.json"\n',
        "server/user/user.go": 'package user\nimport "example-app/scenarios"\nconst F = scenarios.File\n',
        "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "basic.json"\n',
    }
    return Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "go": {"module": "server"},
        "data": {"paths": ["server/scenarios/**"]},
        "jobs": {
            "CI: go": {"shards": [{"go": ["./leaf", "./ext", "."]}, {"go": ["./user", "./scenarios"]},
                                 {"go": ["./shared"]}]},
            "CI: image": {"paths": ["image/**"], "image": "example-app"},
        },
    })


@needs_go
def test_a_go_loader_inside_the_data_glob_changed_alone_selects_its_importers(tmp_path: Path) -> None:
    made = _go_scenarios_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/scenarios/scenarios.go": 'package scenarios\nconst File = "basic.json"\n// x\n'})
    answer = made.answer("go", base)
    assert answer["whole"] or {"./scenarios", "./user"} <= set(answer["tests"]), answer


@needs_go
def test_a_go_loader_inside_the_data_glob_still_reads_the_data_it_names(tmp_path: Path) -> None:
    """The same in Go: `scenarios.go` names `basic.json` and is swept into the data glob. Go
    imports a package by its path, never by `scenarios.go`, so no file names it, and a change
    to the scenario selects only the other reader's packages."""
    made = _go_scenarios_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/scenarios/basic.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert answer["whole"] or {"./scenarios", "./user"} <= set(answer["tests"]), (
        f"the package that loads basic.json and its importer were not selected: {answer}")


@needs_go
def test_a_go_loader_inside_the_data_glob_keeps_its_go_shard(tmp_path: Path) -> None:
    made = _go_scenarios_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/scenarios/basic.json": '{"a":1}\n'})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: go (2 of 3)" in _names(plan), (
        f"the shard of the package that loads basic.json was skipped: {sorted(_names(plan))}")


# 2. The chain of data files, and controls this round must keep.


def _chain_repo(tmp_path: Path, extra: dict[str, str] | None = None) -> Repo:
    files = {
        **TS_FILES,
        "data/index.json": '["a.json"]\n',
        "data/a.json": '{"next":"b.json"}\n',
        "data/b.json": '{"next":"a.json"}\n',
        "web/specs/reader.spec.ts": 'import {value} from "../src/reader";\nexport const f = "index.json";\n',
        **(extra or {}),
    }
    return Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
        "data": {"paths": ["data/**"]},
        "jobs": {
            "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/page.spec.ts"]}]},
            "CI: image": {"paths": ["image/**"], "image": "example-app"},
            "CI: lint": {"paths": [".github/**"]},
        },
    })


@needs_ts
def test_a_scenario_named_by_an_index_reaches_the_index_readers_through_a_cycle(tmp_path: Path) -> None:
    made = _chain_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/b.json": '{"next":"a.json","x":1}\n'})
    answer = made.answer("ts", base)
    assert not answer["whole"] and answer["tests"] == ["web/specs/reader.spec.ts"], answer
    plan = made.answer("jobs", base)
    assert _names(plan) == {"CI: browser (1 of 2)"}, plan


@needs_ts
def test_a_ci_workflow_that_names_the_data_runs_the_whole_matrix(tmp_path: Path) -> None:
    made = _chain_repo(tmp_path, {".github/workflows/ci.yml": "steps:\n  - run: check data/a.json\n"})
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/a.json": '{"next":"b.json","x":1}\n'})
    plan = made.answer("jobs", base)
    assert plan["whole"], plan


@needs_ts
def test_an_unreadable_typescript_graph_runs_every_browser_shard_for_an_image_change(tmp_path: Path) -> None:
    made = _chain_repo(tmp_path, {"web/src/dynamic.ts": 'export const load = (n: string) => import(n);\n'})
    base = made.git("rev-parse", "HEAD")
    made.commit({"image/Dockerfile": "FROM scratch\nLABEL x=1\n"})
    plan = made.answer("jobs", base)
    assert {"CI: image", "CI: browser (1 of 2)", "CI: browser (2 of 2)"} <= _names(plan), plan


@needs_ts
def test_a_spec_no_job_covers_runs_the_whole_matrix(tmp_path: Path) -> None:
    made = _chain_repo(tmp_path, {"web/specs/extra.spec.ts": 'import {value} from "../src/value";\n'})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 3;\n"})
    plan = made.answer("jobs", base)
    assert plan["whole"], plan


@needs_ts
def test_two_planners_at_once_agree(tmp_path: Path) -> None:
    made = _ts_loader_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 3;\n"})
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda kind: json.dumps(made.answer(kind, base), sort_keys=True),
                                ["jobs", "ts", "jobs", "ts"]))
    assert answers[0] == answers[2] and answers[1] == answers[3], answers


# 3. The one skip notice, from the real planner to the gate.


def _github_unescape(text: str, *, prop: bool = False) -> str:
    """What GitHub stores for an escaped workflow command value."""
    pairs = [("%0D", "\r"), ("%0A", "\n")] + ([("%3A", ":"), ("%2C", ",")] if prop else [])
    for escaped, plain in pairs:
        text = text.replace(escaped, plain)
    return text.replace("%25", "%")


def _annotations(stdout: str) -> list[dict]:
    notes = []
    for line in stdout.splitlines():
        if not line.startswith("::notice title="):
            continue
        head, message = line[len("::notice title="):].split("::", 1)
        notes.append({"title": _github_unescape(head, prop=True), "message": _github_unescape(message)})
    return notes


@needs_ts
def test_the_planner_skip_notice_excuses_exactly_the_skipped_rows_at_the_gate(tmp_path: Path) -> None:
    made = _chain_repo(tmp_path)
    base, _ = _pull_request_merge(made, {"web/src/value.ts": "export const value = 4;\n"}, "Change")
    output = tmp_path / "github-output"
    env = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/pull/1/merge",
           "GITHUB_OUTPUT": str(output)}
    done = made.select("jobs", base, "--github", env=env)
    assert done.returncode == 0, done.stderr
    notes = _annotations(done.stdout)
    skips = [note for note in notes if note["title"] == "Shipline job skipped"]
    assert len(skips) == 1, done.stdout
    skipped = {entry["name"] for entry in json.loads(skips[0]["message"])}
    assert skipped == {"CI: browser (2 of 2)", "CI: image", "CI: lint"}, skipped
    merge = made.git("rev-parse", "HEAD")
    tree = made.git("rev-parse", "HEAD^{tree}")
    head = made.git("rev-parse", "HEAD^2")
    ran = [{"name": "CI: browser (1 of 2)", "status": "completed", "conclusion": "success"}]
    gate = made.python("""\
        import json
        import merge_gate as g
        from merge_checks import matrix_unproven
        notes, merge, tree, head, ran = (json.loads(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5],
                                         json.loads(sys.argv[6]))
        g.job_notes = lambda job: notes
        g.api = lambda *args: {"tree": {"sha": tree}, "parents": [{"sha": "d" * 40}, {"sha": head}]}
        parts = [{"name": g.CI_PLAN, "status": "completed", "conclusion": "success"}, *ran]
        print(json.dumps(matrix_unproven({"event": "pull_request", "head_sha": head}, parts)))
        """, json.dumps(notes), merge, tree, head, json.dumps(ran))
    assert gate.returncode == 0, gate.stderr
    assert json.loads(gate.stdout) == [], gate.stdout
    # The same notice does not excuse a row it does not list.
    gate = made.python("""\
        import json
        import merge_gate as g
        from merge_checks import matrix_unproven
        notes, tree, head = json.loads(sys.argv[2]), sys.argv[3], sys.argv[4]
        g.job_notes = lambda job: notes
        g.api = lambda *args: {"tree": {"sha": tree}, "parents": [{"sha": "d" * 40}, {"sha": head}]}
        parts = [{"name": g.CI_PLAN, "status": "completed", "conclusion": "success"}]
        print(json.dumps(matrix_unproven({"event": "pull_request", "head_sha": head}, parts)))
        """, json.dumps(notes), tree, head)
    assert gate.returncode == 0, gate.stderr
    assert json.loads(gate.stdout) == ["CI: browser (1 of 2)"], gate.stdout
    assert os.path.getsize(output) > 0
