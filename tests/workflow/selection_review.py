"""Selection cases found in the builder's review of the breaker's round."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from workflow.selection_break_134 import SCRIPTS, TS_FILES, WHOLE_REQUEST, Repo, _go_config, go_repo, needs_go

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
