"""Breaking tests for pull request 134, round two: the fixes for the first breaker's findings.

The round-two builder (1) reads a whole-suite request on the pull request head in CI's merge
checkout, (2) runs a selector whole when a mapped source, or one of a data file's readers,
reaches no test, and (3) lets a Go job glob ending in `/**` cover its own package. These tests
push on the edges of each: a data reader outside the graph beside one inside it, the documented
`HEAD^1` base for every selector, the gate's real refresh merge, bases that are not commits,
glob neighbours that must stay apart, and every job of a selector kept for an untested source.

The fixture repositories come from `selection_break_134.py`; Go and TypeScript run for real.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from workflow.selection_break_134 import (
    GO_FILES, SCRIPTS, TS_FILES, WHOLE_REQUEST, Repo, _go_config, _names, go_repo, needs_go,
)

needs_ts = pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("node")),
                              reason="TypeScript is not installed")
sys.path.insert(0, str(SCRIPTS))
import select_go  # noqa: E402

__all__ = ["go_repo"]

PR = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/pull/7/merge"}


def _ts_data_repo(tmp_path: Path, extra: dict[str, str]) -> Repo:
    files = {**TS_FILES, "web/data/conf.json": '{"a":1}\n', **extra}
    files["web/src/reader.ts"] = 'export {value} from "@/value";\nexport const file = "conf.json";\n'
    return Repo(tmp_path, files, {
        "repository": "example-org/example-app",
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
        "data": {"paths": ["web/data/**"]},
        "jobs": {
            "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/page.spec.ts"]}]},
            "CI: image": {"paths": ["image/**"], "image": "example-app"},
        },
    })


# 1. A data reader that is outside the import graph, beside one inside it.

SEED = {"tools/seed.ts": 'export const seed = "conf.json";\n'}


@needs_ts
def test_a_changed_reader_outside_the_graph_runs_whole(tmp_path: Path) -> None:
    """The control: the reader itself, changed, is unmapped and runs whole."""
    made = _ts_data_repo(tmp_path, SEED)
    base = made.git("rev-parse", "HEAD")
    made.commit({"tools/seed.ts": 'export const seed = "conf.json"; // v2\n'})
    assert made.answer("ts", base)["whole"]
    assert made.answer("jobs", base)["whole"]


@needs_ts
def test_a_data_reader_outside_the_graph_is_not_dropped_beside_one_inside_it(tmp_path: Path) -> None:
    """Round two: "each of a data file's readers ... if any reaches no test target, the answer
    is whole". A reader the graph does not hold at all (here a seed script outside the
    TypeScript roots) reaches no test either, and changing it alone runs whole. The same reader
    reached through the data file it reads must not be dropped because another reader maps."""
    made = _ts_data_repo(tmp_path, SEED)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/data/conf.json": '{"a":2}\n'})
    answer = made.answer("ts", base)
    assert answer["whole"], f"the seed reader of conf.json was dropped: {answer}"


@needs_ts
def test_a_data_reader_outside_the_graph_keeps_the_job_matrix_whole(tmp_path: Path) -> None:
    made = _ts_data_repo(tmp_path, SEED)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/data/conf.json": '{"a":2}\n'})
    plan = made.answer("jobs", base)
    assert plan["whole"] or not plan["skipped"], (
        f"conf.json is read by tools/seed.ts, which no job maps, yet jobs were skipped: {plan}"
    )


@needs_ts
def test_two_readers_inside_the_graph_select_only_their_specs(tmp_path: Path) -> None:
    """The control for the round-two data fix: every reader reaches a spec, so it narrows."""
    made = _ts_data_repo(tmp_path, {
        "web/specs/page.spec.ts": 'export const url = "/";\nexport const f = "conf.json";\n',
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/data/conf.json": '{"a":2}\n'})
    answer = made.answer("ts", base)
    assert not answer["whole"], answer
    assert answer["tests"] == ["web/specs/page.spec.ts", "web/specs/reader.spec.ts"]


@needs_go
def test_a_go_data_reader_outside_the_module_is_not_dropped_beside_one_inside_it(tmp_path: Path) -> None:
    """The same in Go: a generator outside the module reads the scenario, so does a package."""
    files = {**GO_FILES, "data/basic.json": "{}\n",
             "server/leaf/leaf.go": 'package leaf\nconst V = 1\nconst F = "basic.json"\n',
             "tools/gen/main.go": 'package main\nconst F = "basic.json"\nfunc main() {}\n'}
    made = Repo(tmp_path, files, {**_go_config(), "data": {"paths": ["data/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"tools/gen/main.go": 'package main\nconst F = "basic.json"\nfunc main() { _ = F }\n'})
    assert made.answer("go", base)["whole"], "the control: the generator alone is unmapped"
    made.git("reset", "--quiet", "--hard", base)
    made.commit({"data/basic.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert answer["whole"], f"the generator reading basic.json was dropped: {answer}"


# 2. An untested source keeps every job of its selector, and names itself.


@needs_ts
def test_an_untested_source_keeps_every_shard_and_names_the_source(tmp_path: Path) -> None:
    made = Repo(tmp_path, {**TS_FILES, "docs/readme.md": "x\n"}, {
        "repository": "example-org/example-app",
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
        "jobs": {
            "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/page.spec.ts"]}]},
            "CI: docs": {"paths": ["docs/**"]},
        },
    })
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/main.ts": 'import {value} from "./value";\ndocument.title = "y" + value;\n'})
    answer = made.answer("ts", base)
    assert answer["whole"] and answer["reasons"] == ["no ts test imports web/src/main.ts"], answer
    plan = made.answer("jobs", base)
    assert {"CI: browser (1 of 2)", "CI: browser (2 of 2)"} <= _names(plan), plan


# 3. The whole-suite request in CI's merge checkout, in the documented form.


def _merge_checkout(made: Repo, head_files: dict[str, str], message: str, *, refresh: bool) -> str:
    """GitHub's refs/pull/N/merge: HEAD^1 is the base, HEAD^2 the pull request head. With
    `refresh`, the head is the gate's refresh commit: main merged into the branch."""
    start = made.git("rev-parse", "HEAD")
    made.git("checkout", "--quiet", "-b", "topic")
    made.commit(head_files, "work")
    made.git("checkout", "--quiet", "--detach", start)
    base = made.commit({"docs/other.md": "other\n"}, "main moves on")
    if refresh:
        made.git("checkout", "--quiet", "topic")
        made.git("merge", "--quiet", "--no-ff", "-m", message, base)
    else:
        made.git("checkout", "--quiet", "topic")
        made.commit({"docs/third.md": "third\n"}, message)
    head = made.git("rev-parse", "HEAD")
    made.git("checkout", "--quiet", "--detach", base)
    made.git("merge", "--quiet", "--no-ff", "-m", f"Merge {head} into {base}", head)
    assert made.git("rev-parse", "HEAD^1") == base and made.git("rev-parse", "HEAD^2") == head
    return base


@needs_go
@pytest.mark.parametrize("selector", ["go", "data", "jobs"])
@pytest.mark.parametrize("refresh", [True, False], ids=["refresh-merge", "plain-head"])
def test_the_head_request_is_honoured_with_the_documented_base(tmp_path: Path, selector: str,
                                                              refresh: bool) -> None:
    """The docs give `HEAD^1` as CI's base. Every selector must then see the head's request."""
    made = Repo(tmp_path, {**GO_FILES, "data/a.json": "{}\n"},
                {**_go_config(), "data": {"paths": ["data/**"]}})
    _merge_checkout(made, {"server/leaf/leaf.go": "package leaf\nconst V = 4\n"},
                    f"Refresh\n\n{WHOLE_REQUEST}", refresh=refresh)
    answer = made.answer(selector, "HEAD^1", env=PR)
    assert answer["whole"], answer
    assert answer["reasons"] == ["the commit requests whole suites"], answer


@needs_go
def test_the_head_request_reaches_the_github_matrix_through_a_refresh_merge(tmp_path: Path) -> None:
    made = Repo(tmp_path, GO_FILES, _go_config())
    base = _merge_checkout(made, {"server/leaf/leaf.go": "package leaf\nconst V = 4\n"},
                           f"Refresh\n\n{WHOLE_REQUEST}", refresh=True)
    output = tmp_path / "out"
    output.touch()
    done = made.select("jobs", base, "--github", env={**PR, "GITHUB_OUTPUT": str(output)})
    assert done.returncode == 0, done.stderr
    matrix = json.loads(output.read_text().split("matrix=", 1)[1])
    assert len(matrix["include"]) == 3, matrix
    assert "Shipline job skipped" not in done.stdout


@needs_go
def test_a_request_on_an_earlier_commit_of_the_head_is_not_read(tmp_path: Path) -> None:
    """Only the head's own message counts: a later push replaces the gate's request."""
    made = Repo(tmp_path, GO_FILES, _go_config())
    start = made.git("rev-parse", "HEAD")
    made.git("checkout", "--quiet", "-b", "topic")
    made.commit({"server/leaf/leaf.go": "package leaf\nconst V = 3\n"}, f"Refresh\n\n{WHOLE_REQUEST}")
    head = made.commit({"server/leaf/leaf.go": "package leaf\nconst V = 4\n"}, "later work")
    made.git("checkout", "--quiet", "--detach", start)
    made.commit({"docs/other.md": "other\n"}, "main moves on")
    made.git("merge", "--quiet", "--no-ff", "-m", "Merge", head)
    answer = made.answer("go", "HEAD^1", env=PR)
    assert not answer["whole"], answer


@needs_go
@pytest.mark.parametrize("kind", ["tree", "blob", "range", "option"])
def test_a_base_that_is_not_a_commit_runs_whole(go_repo: Repo, kind: str) -> None:
    go_repo.commit({"server/leaf/leaf.go": "package leaf\nconst V = 4\n"})
    base = {
        "tree": go_repo.git("rev-parse", "HEAD^1^{tree}"),
        "blob": go_repo.git("rev-parse", "HEAD^1:server/go.mod"),
        "range": "HEAD^1..HEAD",
        "option": "--all",
    }[kind]
    for selector in ("go", "jobs"):
        done = go_repo.select(selector, "--", base) if kind == "option" else go_repo.select(selector, base)
        assert done.returncode == 0, done.stderr
        answer = json.loads(done.stdout)
        assert answer["whole"], (kind, selector, answer)


# 4. Go globs: `/**` covers its own package and nothing next to it.


@pytest.mark.parametrize(("package", "globs", "expected"), [
    ("./internal2", ["./internal/**"], False),
    ("./internal-x/a", ["./internal/**"], False),
    ("./internalx", ["./internal/**"], False),
    ("./a/internal", ["**/internal/**"], True),
    ("./a/b/c", ["./**"], True),
    (".", ["**"], True),
    ("./x", ["./x/**", "./y/*"], True),
    ("./y", ["./x/**", "./y/*"], False),
    ("./cmd/tool", ["./cmd/*/**"], True),
    ("./cmd", ["./cmd/*/**"], False),
])
def test_a_go_glob_covers_exactly_its_packages(package: str, globs: list[str], expected: bool) -> None:
    assert select_go.package_matches(package, globs) is expected


@needs_go
def test_a_change_in_a_glob_s_own_package_selects_that_job_only(tmp_path: Path) -> None:
    files = {**GO_FILES, "server/internal/core.go": "package internal\nconst C = 1\n",
             "server/internal2/two.go": "package internal2\nconst D = 1\n"}
    made = Repo(tmp_path, files, _go_config(**{
        "CI: internal": {"go": ["./internal/**"]},
        "CI: internal2": {"go": ["./internal2/**"]},
        "CI: rest": {"go": ["./leaf", "./user", "./ext", "./shared", "."]},
    }))
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/internal/core.go": "package internal\nconst C = 2\n"})
    plan = made.answer("jobs", base)
    assert _names(plan) == {"CI: internal"}, plan
    assert {row["name"] for row in plan["skipped"]} == {"CI: internal2", "CI: rest"}


# 5. Settings at their edges.


@pytest.mark.parametrize("jobs", [
    {"CI: a": {"go": []}},
    {"CI: a": {"shards": [{}]}},
    {"CI: a": {"jobs": ["CI: missing"]}},
    {"CI: a": {"jobs": ["CI: a"]}},
    {"CI: a": {"paths": ["../x/**"]}},
    {"CI: a": {"paths": ["!x/**"]}},
    {"CI: a": {"go": ["./x/**"], "image": ""}},
], ids=["empty-go", "empty-shard", "unknown-job", "self-cycle", "parent-path", "negation", "blank-image"])
def test_a_job_setting_out_of_range_is_refused(tmp_path: Path, jobs: dict) -> None:
    made = Repo(tmp_path, GO_FILES, _go_config(**jobs))
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/leaf/leaf.go": "package leaf\nconst V = 4\n"})
    done = made.select("jobs", base)
    assert done.returncode == 2 and "shipline.json" in done.stderr, (done.returncode, done.stdout)
