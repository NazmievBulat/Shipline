"""Breaking tests for pull request 134, round three: each data reader counts as if it changed.

The round-three builder states that "each reader of a changed data file counts as if it had
changed itself", that a reader in another language is left to that language's selector, and
that language is decided by the file suffix, "not by the module or root folder, so a module at
the checkout root does not pull TypeScript readers into Go". These tests push on both:

- a reader with no selector of its own (an SQL seed or a shell script) that sits inside the Go
  module or the TypeScript roots, and that runs the selector whole when it changes itself;
- a Go module at the checkout root (and TypeScript roots of `.`), compared with the same
  repository laid out in folders, for the job matrix;
- controls that must keep passing: readers outside the graph in the selector's language, a Go
  reader excluded by a build constraint, two selections at once, and a reader that is shared
  setup of the other selector.

The fixture repositories come from `selection_break_134.py`; Go and TypeScript run for real.
"""

from __future__ import annotations

import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from workflow.selection_break_134 import GO_FILES, TS_FILES, Repo, _go_config, _names, needs_go

needs_ts = pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("node")),
                              reason="TypeScript is not installed")
needs_both = pytest.mark.skipif(not (shutil.which("go") and shutil.which("tsc") and shutil.which("node")),
                                reason="Go and TypeScript are not both installed")

REPOSITORY = "example-org/example-app"


# 1. A reader with no selector of its own, inside the selector's tree.


def _go_seed_repo(tmp_path: Path) -> Repo:
    """`server/db/seed.sql` names the scenario and Go code loads it at run time (not embedded).
    `server/leaf/leaf.go` names it too, so one reader maps and one does not."""
    files = {**GO_FILES, "data/basic.json": "{}\n",
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "basic.json"\n',
             "server/db/seed.sql": "-- loads basic.json\nselect 1;\n"}
    return Repo(tmp_path, files, {**_go_config(), "data": {"paths": ["data/**"]}})


@needs_go
def test_a_seed_inside_the_go_module_changed_alone_runs_go_whole(tmp_path: Path) -> None:
    """The control: the seed itself, changed, is an unmapped Go input and runs whole."""
    made = _go_seed_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/db/seed.sql": "-- loads basic.json\nselect 2;\n"})
    answer = made.answer("go", base)
    assert answer["whole"], answer


@needs_go
def test_a_seed_inside_the_go_module_that_reads_the_data_is_not_dropped(tmp_path: Path) -> None:
    """Round three: "each reader of a changed data file counts as if it had changed itself".
    The seed is inside the Go module and runs Go whole when it changes; through the data file
    it reads, it must not be dropped because its suffix is not `.go`. No other selector owns
    an SQL file, so "left to that language's selector" leaves it to nobody."""
    made = _go_seed_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/basic.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert answer["whole"], f"the seed reader of basic.json inside the module was dropped: {answer}"


@needs_go
def test_a_seed_inside_the_go_module_keeps_the_job_matrix_safe(tmp_path: Path) -> None:
    """The job matrix already treats an in-module reader as Go's: every Go job or the whole
    matrix runs. Here the suite and the matrix must agree."""
    made = _go_seed_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/basic.json": '{"a":1}\n'})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: server tests" in _names(plan), plan


def _ts_script_repo(tmp_path: Path) -> Repo:
    files = {**TS_FILES, "web/data/conf.json": '{"a":1}\n',
             "web/scripts/seed.sh": "#!/bin/sh\ncat conf.json\n"}
    files["web/src/reader.ts"] = 'export {value} from "@/value";\nexport const file = "conf.json";\n'
    return Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
        "data": {"paths": ["web/data/**"]},
        "jobs": {
            "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/page.spec.ts"]}]},
            "CI: image": {"paths": ["image/**"], "image": "example-app"},
        },
    })


@needs_ts
def test_a_script_inside_the_ts_roots_changed_alone_runs_ts_whole(tmp_path: Path) -> None:
    made = _ts_script_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/scripts/seed.sh": "#!/bin/sh\ncat conf.json >/dev/null\n"})
    assert made.answer("ts", base)["whole"]


@needs_ts
def test_a_script_inside_the_ts_roots_that_reads_the_data_is_not_dropped(tmp_path: Path) -> None:
    made = _ts_script_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/data/conf.json": '{"a":2}\n'})
    answer = made.answer("ts", base)
    assert answer["whole"], f"the script reader of conf.json inside the roots was dropped: {answer}"


# 2. A Go module at the checkout root, or TypeScript roots of `.`, in the job matrix.


ROOT_GO = {
    "go.mod": "module example-app\n\ngo 1.21\n",
    "leaf/leaf.go": "package leaf\nconst V = 1\n",
    "leaf/leaf_test.go": 'package leaf\nimport "testing"\nfunc TestV(t *testing.T) { _ = V }\n',
    "shared/shared.go": "package shared\nconst S = 2\n",
    "shared/shared_test.go": 'package shared\nimport "testing"\nfunc TestS(t *testing.T) { _ = S }\n',
}
FOLDER_GO = {f"server/{name}": text for name, text in ROOT_GO.items()}


def _mixed(tmp_path: Path, go_files: dict[str, str], module: str, extra: dict[str, str]) -> Repo:
    files = {**TS_FILES, **go_files, "data/conf.json": '{"a":1}\n', **extra}
    return Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "go": {"module": module},
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
        "data": {"paths": ["data/**"]},
        "jobs": {
            "CI: go": {"shards": [{"go": ["./leaf"]}, {"go": ["./shared"]}]},
            "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/page.spec.ts"]}]},
        },
    })


GO_SHARDS = {"CI: go (1 of 2)", "CI: go (2 of 2)"}


@needs_both
@pytest.mark.parametrize("layout", ["folder", "root"])
def test_a_typescript_change_runs_no_go_job_wherever_the_module_is(tmp_path: Path, layout: str) -> None:
    """Round three: language "is decided by the file suffix, not by the module or root
    folder". A change to a TypeScript module that a spec imports reaches its browser shard and
    no Go package, so the Go shards are skipped. With `go.mod` at the checkout root (a common
    layout for a Go server with a web folder) every Go shard runs instead."""
    go_files, module = (FOLDER_GO, "server") if layout == "folder" else (ROOT_GO, ".")
    made = _mixed(tmp_path, go_files, module, {})
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 2;\n"})
    plan = made.answer("jobs", base)
    assert not plan["whole"], plan
    assert "CI: browser (1 of 2)" in _names(plan), plan
    assert not (_names(plan) & GO_SHARDS), (
        f"a TypeScript-only change ran Go shards {sorted(_names(plan) & GO_SHARDS)} "
        f"with the module at {module!r}: {plan['reasons']}"
    )


@needs_both
@pytest.mark.parametrize("layout", ["folder", "root"])
def test_a_typescript_reader_does_not_pull_every_go_shard(tmp_path: Path, layout: str) -> None:
    """A data file read by one Go package and one TypeScript module. `select go` narrows to the
    Go reader's package in both layouts; the matrix must run that Go shard and the reader's
    browser shard, not every Go shard because the module is at the root."""
    go_files, module = (FOLDER_GO, "server") if layout == "folder" else (ROOT_GO, ".")
    prefix = "server/" if layout == "folder" else ""
    made = _mixed(tmp_path, go_files, module, {
        f"{prefix}leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "conf.json"\n',
        "web/src/reader.ts": 'export {value} from "@/value";\nexport const file = "conf.json";\n',
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/conf.json": '{"a":2}\n'})
    go = made.answer("go", base)
    assert not go["whole"] and go["tests"] == ["./leaf"], go
    plan = made.answer("jobs", base)
    assert not plan["whole"], plan
    assert {"CI: go (1 of 2)", "CI: browser (1 of 2)"} <= _names(plan), plan
    assert "CI: go (2 of 2)" not in _names(plan), (
        f"the TypeScript reader pulled the unrelated Go shard in with the module at {module!r}: "
        f"{sorted(_names(plan))}"
    )


@needs_both
@pytest.mark.parametrize("roots", [["web"], ["."]])
def test_a_go_change_runs_no_browser_shard_wherever_the_roots_are(tmp_path: Path, roots: list[str]) -> None:
    """The same from the other side: TypeScript roots of `.` must not pull every browser shard
    into a Go-only change."""
    made = Repo(tmp_path, {**TS_FILES, **FOLDER_GO}, {
        "repository": REPOSITORY,
        "go": {"module": "server"},
        "ts": {"roots": roots, "tsconfig": "web/tsconfig.json"},
        "jobs": {
            "CI: go": {"shards": [{"go": ["./leaf"]}, {"go": ["./shared"]}]},
            "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/page.spec.ts"]}]},
        },
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/leaf/leaf.go": "package leaf\nconst V = 3\n"})
    plan = made.answer("jobs", base)
    assert not plan["whole"], plan
    assert "CI: go (1 of 2)" in _names(plan), plan
    browser = {name for name in _names(plan) if name.startswith("CI: browser")}
    assert not browser, f"a Go-only change ran {sorted(browser)} with ts.roots {roots}"


# 3. Controls the round-three fix must keep.


@needs_go
def test_a_go_reader_excluded_by_a_build_constraint_is_not_dropped(tmp_path: Path) -> None:
    """A reader in the module that `go list` ignores under the default constraints is Go but
    not in the graph: whole, beside a reader that maps."""
    files = {**GO_FILES, "data/basic.json": "{}\n",
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "basic.json"\n',
             "server/leaf/load_integration.go":
                 '//go:build integration\n\npackage leaf\nconst G = "basic.json"\n'}
    made = Repo(tmp_path, files, {**_go_config(), "data": {"paths": ["data/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/basic.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert answer["whole"], answer


@needs_both
def test_a_reader_that_is_typescript_setup_keeps_every_browser_shard(tmp_path: Path) -> None:
    """A reader configured as `ts.whole` runs the browser shards, while Go stays narrow."""
    files = {**TS_FILES, **FOLDER_GO, "data/conf.json": '{"a":1}\n',
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "conf.json"\n',
             "web/specs/fixture.ts": 'export const file = "conf.json";\n'}
    made = Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "go": {"module": "server"},
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json", "whole": ["web/specs/fixture.ts"]},
        "data": {"paths": ["data/**"]},
        "jobs": {
            "CI: go": {"shards": [{"go": ["./leaf"]}, {"go": ["./shared"]}]},
            "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/page.spec.ts"]}]},
        },
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/conf.json": '{"a":2}\n'})
    assert made.answer("ts", base)["whole"]
    go = made.answer("go", base)
    assert go["tests"] == ["./leaf"] and not go["whole"], go
    plan = made.answer("jobs", base)
    assert {"CI: browser (1 of 2)", "CI: browser (2 of 2)", "CI: go (1 of 2)"} <= _names(plan), plan


@needs_go
def test_two_selections_at_once_agree(tmp_path: Path) -> None:
    made = _go_seed_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/leaf/leaf.go": 'package leaf\nconst V = 2\nconst F = "basic.json"\n'})
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda kind: json.dumps(made.answer(kind, base), sort_keys=True),
                                ["go", "jobs", "go", "jobs"]))
    assert answers[0] == answers[2] and answers[1] == answers[3], answers
    assert json.loads(answers[0])["tests"] == [".", "./ext", "./leaf"], answers[0]
