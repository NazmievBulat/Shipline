"""Selection cases found in the builder's review of the breaker's round."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from workflow.selection_break_134 import (
    GO_FILES, SCRIPTS, TS_FILES, WHOLE_REQUEST, Repo, _go_config, _names, go_repo, needs_go,
)

needs_ts = pytest.mark.skipif(not __import__("shutil").which("tsc"), reason="TypeScript is not installed")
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


@needs_go
def test_a_reader_in_another_language_inside_a_root_module_leaves_go_narrow(tmp_path: Path) -> None:
    """With the module at the checkout root every file is under it, yet a TypeScript reader is
    still not a Go input."""
    files = {"go.mod": "module example-app\n\ngo 1.21\n", "data/a.json": "{}\n",
             "pkg/r.go": 'package pkg\nconst F = "a.json"\n',
             "pkg/r_test.go": 'package pkg\nimport "testing"\nfunc TestF(t *testing.T) { _ = F }\n',
             "web/r.ts": 'export const f = "a.json";\n'}
    made = Repo(tmp_path, files, {"repository": "example-org/example-app", "go": {"module": "."},
                                  "data": {"paths": ["data/**"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/a.json": '{"a":1}\n'})
    answer = made.answer("go", base)
    assert not answer["whole"], answer
    assert answer["tests"] == ["./pkg"], answer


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
