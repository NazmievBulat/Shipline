"""Breaking tests for pull request 134: built-in test selection and the job matrix.

Each test tries to make a selection narrower than the change needs, or the gate accept a
skipped job it should not: a whole-suite request that CI's merge checkout hides, a Go root
package a documented glob cannot reach, a test-only import, settings that are missing or out
of range, runs at once, a backtest with a miss and unverified evidence together, and skip
notes the gate must not trust.

The repositories are small fixtures built here; Go and TypeScript run for real when installed.
"""

import json
import os
import shutil
import subprocess
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "workflow"
WHOLE_REQUEST = "Workflow-Whole-Suites: true"

needs_go = pytest.mark.skipif(not shutil.which("go"), reason="Go is not installed")


def _env(root: Path, **extra: str) -> dict[str, str]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "XDG_CONFIG_HOME": str(root / "home" / ".config"),
        "GIT_AUTHOR_NAME": "example", "GIT_AUTHOR_EMAIL": "example@example.invalid",
        "GIT_COMMITTER_NAME": "example", "GIT_COMMITTER_EMAIL": "example@example.invalid",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GOCACHE": str(root / "gocache"), "GOPATH": str(root / "gopath"),
    }
    env.update(extra)
    return env


class Repo:
    def __init__(self, root: Path, files: dict[str, str], config: dict):
        self.root = root
        self.repo = root / "repo"
        self.repo.mkdir(parents=True)
        (root / "home").mkdir()
        self.env = _env(root)
        self.git("init", "--quiet", "--initial-branch=main")
        self.write({**files, "shipline.json": json.dumps(config)})
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", "Base")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True,
                              text=True, check=True).stdout.strip()

    def write(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def commit(self, files: dict[str, str], message: str = "Change") -> str:
        self.write(files)
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", message)
        return self.git("rev-parse", "HEAD")

    def select(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-B", str(SCRIPTS / "select_jobs.py"), *args],
                              cwd=self.repo, env={**self.env, **(env or {})},
                              capture_output=True, text=True, timeout=300)

    def answer(self, *args: str, env: dict[str, str] | None = None) -> dict:
        done = self.select(*args, env=env)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    def python(self, code: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", "-c",
             "import sys; sys.path.insert(0, sys.argv[1])\n" + textwrap.dedent(code),
             str(SCRIPTS), *args],
            cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=300,
        )


GO_FILES = {
    "server/go.mod": "module example-app\n\ngo 1.21\n",
    "server/main.go": 'package main\nimport "example-app/leaf"\nfunc main() { _ = leaf.V }\n',
    "server/leaf/leaf.go": "package leaf\nconst V = 1\n",
    "server/shared/shared.go": "package shared\nconst S = 2\n",
    "server/user/user.go": "package user\n",
    # Only the test of `user` imports `shared`.
    "server/user/user_test.go": textwrap.dedent("""\
        package user
        import (
            "testing"
            "example-app/shared"
        )
        func TestS(t *testing.T) { _ = shared.S }
        """),
    "server/ext/ext.go": "package ext\n",
    "server/ext/ext_test.go": textwrap.dedent("""\
        package ext_test
        import (
            "testing"
            "example-app/leaf"
        )
        func TestL(t *testing.T) { _ = leaf.V }
        """),
    "image/Dockerfile": "FROM scratch\n",
    "docs/readme.md": "docs\n",
}


def _go_config(**jobs: dict) -> dict:
    return {
        "repository": "example-org/example-app",
        "go": {"module": "server"},
        "jobs": jobs or {
            "CI: server tests": {"go": ["**"]},
            "CI: image": {"paths": ["image/**", "server/**"], "image": "example-app"},
            "CI: docs": {"paths": ["docs/**"]},
        },
    }


@pytest.fixture
def go_repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path, GO_FILES, _go_config())


def _names(plan: dict) -> set[str]:
    return {row["job"] + (f" ({row['shard']} of {row['shards']})" if "shard" in row else "")
            for row in plan["matrix"]["include"]}


def _pull_request_merge(made: Repo, head_files: dict[str, str], head_message: str) -> tuple[str, str]:
    """GitHub's checkout of a pull request: a merge of the head into main, HEAD^1 being main."""
    base = made.git("rev-parse", "HEAD")
    made.git("checkout", "--quiet", "-b", "topic")
    head = made.commit(head_files, head_message)
    made.git("checkout", "--quiet", "--detach", base)
    # A later main commit, so the merge is a real two-parent merge as on GitHub.
    base = made.commit({"docs/other.md": "other\n"}, "Main moves on")
    made.git("merge", "--quiet", "--no-ff", "-m", f"Merge {head} into {base}", head)
    return base, head


# 1. Done 4 and the gate: a whole-suite request must not be narrowed.


@needs_go
def test_a_whole_request_on_the_pull_request_head_runs_every_job_in_ci(go_repo: Repo) -> None:
    """The gate asks for whole suites with a commit whose message carries the request.
    CI's pull_request checkout is GitHub's merge commit, whose own message never does."""
    base, _ = _pull_request_merge(go_repo, {"server/leaf/leaf.go": "package leaf\nconst V = 3\n"},
                                  f"merge main\n\n{WHOLE_REQUEST}")
    output = go_repo.root / "github-output"
    output.touch()
    done = go_repo.select("jobs", base, "--github", env={
        "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/pull/7/merge",
        "GITHUB_OUTPUT": str(output),
    })
    assert done.returncode == 0, done.stderr
    matrix = json.loads(output.read_text().split("matrix=", 1)[1])
    assert len(matrix["include"]) == 3, (
        "the pull request head asks for whole suites, yet CI's matrix was narrowed to "
        f"{matrix['include']} with skip notices:\n{done.stdout}"
    )
    assert "Shipline job skipped" not in done.stdout


@needs_go
def test_a_whole_request_on_the_pull_request_head_runs_the_go_suite_whole(go_repo: Repo) -> None:
    base, _ = _pull_request_merge(go_repo, {"server/leaf/leaf.go": "package leaf\nconst V = 3\n"},
                                  f"merge main\n\n{WHOLE_REQUEST}")
    answer = go_repo.answer("go", base, env={"GITHUB_EVENT_NAME": "pull_request"})
    assert answer["whole"], answer


@needs_go
def test_a_whole_request_on_the_checked_out_commit_is_honoured(go_repo: Repo) -> None:
    """The control: the request on HEAD itself (a local run on the branch) is seen."""
    base = go_repo.git("rev-parse", "HEAD")
    go_repo.commit({"server/leaf/leaf.go": "package leaf\nconst V = 3\n"}, f"x\n\n{WHOLE_REQUEST}")
    assert go_repo.answer("jobs", base)["whole"]


# 2. Done 1 and 8 at their edges.


@needs_go
def test_a_change_to_the_root_package_reaches_a_job_whose_go_glob_is_dot_slash_all(tmp_path: Path) -> None:
    """The docs write Go inputs as module-relative package globs such as `./internal/**`.
    `./**` must then reach every package, the module's root package `.` included."""
    made = Repo(tmp_path, GO_FILES, _go_config(**{
        "CI: server tests": {"go": ["./**"]},
        "CI: image": {"paths": ["image/**", "server/**"], "image": "example-app"},
    }))
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/main.go": GO_FILES["server/main.go"] + "// changed\n"})
    assert made.answer("go", base)["tests"] == ["."]
    plan = made.answer("jobs", base)
    assert "CI: server tests" in _names(plan) or plan["whole"], (
        f"the root package changed but its tests were skipped: {plan}"
    )


@needs_go
def test_a_test_only_import_selects_the_importing_package(go_repo: Repo) -> None:
    base = go_repo.git("rev-parse", "HEAD")
    go_repo.commit({"server/shared/shared.go": "package shared\nconst S = 4\n"})
    assert go_repo.answer("go", base)["tests"] == ["./shared", "./user"]


@needs_go
def test_an_external_test_import_selects_the_tested_package(go_repo: Repo) -> None:
    base = go_repo.git("rev-parse", "HEAD")
    go_repo.commit({"server/leaf/leaf.go": "package leaf\nconst V = 5\n"})
    assert go_repo.answer("go", base)["tests"] == [".", "./ext", "./leaf"]


@needs_go
def test_a_non_go_file_inside_the_module_runs_every_go_job(go_repo: Repo) -> None:
    """A file `go list` does not know (testdata, a README) is unmapped: Go jobs run."""
    base = go_repo.git("rev-parse", "HEAD")
    go_repo.commit({"server/leaf/testdata/golden.txt": "golden\n"})
    assert go_repo.answer("go", base)["whole"]
    assert "CI: server tests" in _names(go_repo.answer("jobs", base))


@needs_go
def test_a_file_for_another_platform_is_unmapped(go_repo: Repo) -> None:
    base = go_repo.git("rev-parse", "HEAD")
    go_repo.commit({"server/leaf/leaf_plan9.go": "package leaf\nconst P = 1\n"})
    assert go_repo.answer("go", base)["whole"]


@needs_go
def test_a_deleted_package_is_unmapped(go_repo: Repo) -> None:
    base = go_repo.git("rev-parse", "HEAD")
    go_repo.git("rm", "--quiet", "-r", "server/ext")
    go_repo.git("commit", "--quiet", "-m", "Remove ext")
    assert go_repo.answer("go", base)["whole"]
    assert "CI: server tests" in _names(go_repo.answer("jobs", base))


@needs_go
def test_a_go_mod_change_runs_every_go_job_even_when_a_path_job_matches(go_repo: Repo) -> None:
    base = go_repo.git("rev-parse", "HEAD")
    go_repo.commit({"server/go.mod": GO_FILES["server/go.mod"] + "\n"})
    plan = go_repo.answer("jobs", base)
    assert {"CI: server tests", "CI: image"} <= _names(plan)


@needs_go
def test_a_broken_module_gives_whole_with_a_reason(go_repo: Repo) -> None:
    base = go_repo.git("rev-parse", "HEAD")
    go_repo.commit({"server/leaf/leaf.go": "package leaf\nimport \"example-app/missing\"\n"})
    answer = go_repo.answer("go", base)
    assert answer["whole"] and answer["reasons"] and answer["reasons"][0]
    assert "CI: server tests" in _names(go_repo.answer("jobs", base))


@pytest.mark.parametrize("event,ref", [
    ("push", "refs/heads/main"), ("workflow_dispatch", "refs/heads/main"),
    ("schedule", "refs/heads/main"), ("pull_request", "refs/heads/main"),
])
@needs_go
def test_main_and_manual_runs_are_whole_for_every_selector(go_repo: Repo, event: str, ref: str) -> None:
    base = go_repo.git("rev-parse", "HEAD")
    go_repo.commit({"server/leaf/leaf.go": "package leaf\nconst V = 6\n"})
    env = {"GITHUB_EVENT_NAME": event, "GITHUB_REF": ref}
    for kind in ("go", "jobs"):
        answer = go_repo.answer(kind, base, env=env)
        assert answer["whole"] and answer["reasons"][0], (kind, answer)
    assert len(go_repo.answer("jobs", base, env=env)["matrix"]["include"]) == 3


@pytest.mark.parametrize("name", ["-leaf.go", "server/leaf/new\nline.go", "server/leaf/tab\t.go"])
@needs_go
def test_an_unrepresentable_changed_name_runs_whole(go_repo: Repo, name: str) -> None:
    base = go_repo.git("rev-parse", "HEAD")
    go_repo.commit({name: "package leaf\n"})
    assert go_repo.answer("jobs", base)["whole"]
    assert go_repo.answer("go", base)["whole"]


@needs_go
def test_no_base_and_a_bad_base_run_whole(go_repo: Repo) -> None:
    for args in ((), ("no-such-ref",), ("--end-of-options",)):
        done = go_repo.select("go", *args)
        if done.returncode == 0:
            assert json.loads(done.stdout)["whole"], args
        else:
            assert done.returncode == 2 and not done.stdout, args


@needs_go
def test_the_github_form_refuses_a_file_list_that_differs_from_the_merge(go_repo: Repo) -> None:
    base, _ = _pull_request_merge(go_repo, {"server/leaf/leaf.go": "package leaf\nconst V = 3\n"},
                                  "Topic")
    listing = go_repo.root / "changed"
    listing.write_text("docs/readme.md\n")
    output = go_repo.root / "github-output"
    done = go_repo.select("jobs", base, "--files-from", str(listing), "--github", env={
        "GITHUB_EVENT_NAME": "pull_request", "GITHUB_OUTPUT": str(output)})
    assert done.returncode == 0, done.stderr
    matrix = json.loads(output.read_text().split("matrix=", 1)[1])
    assert len(matrix["include"]) == 3 and "Shipline job skipped" not in done.stdout


@needs_go
def test_the_github_form_with_a_wrong_base_skips_nothing(go_repo: Repo) -> None:
    _pull_request_merge(go_repo, {"server/leaf/leaf.go": "package leaf\nconst V = 3\n"}, "Topic")
    first = go_repo.git("rev-list", "--max-parents=0", "HEAD")
    output = go_repo.root / "github-output"
    done = go_repo.select("jobs", first, "--github", env={
        "GITHUB_EVENT_NAME": "pull_request", "GITHUB_OUTPUT": str(output)})
    assert done.returncode == 0, done.stderr
    matrix = json.loads(output.read_text().split("matrix=", 1)[1])
    assert len(matrix["include"]) == 3 and "Shipline job skipped" not in done.stdout


@needs_go
def test_the_github_form_on_a_dirty_checkout_skips_nothing(go_repo: Repo) -> None:
    base, _ = _pull_request_merge(go_repo, {"server/leaf/leaf.go": "package leaf\nconst V = 3\n"},
                                  "Topic")
    (go_repo.repo / "server/shared/shared.go").write_text("package shared\nconst S = 9\n")
    output = go_repo.root / "github-output"
    done = go_repo.select("jobs", base, "--github", env={
        "GITHUB_EVENT_NAME": "pull_request", "GITHUB_OUTPUT": str(output)})
    assert done.returncode == 0, done.stderr
    matrix = json.loads(output.read_text().split("matrix=", 1)[1])
    assert len(matrix["include"]) == 3 and "Shipline job skipped" not in done.stdout


@needs_go
def test_the_github_form_without_an_output_writes_nothing(go_repo: Repo) -> None:
    base = go_repo.git("rev-parse", "HEAD")
    done = go_repo.select("jobs", base, "--github", env={"GITHUB_EVENT_NAME": "pull_request"})
    assert done.returncode == 2 and "Shipline job skipped" not in done.stdout


@needs_go
def test_an_unwritable_output_fails_the_planner_step(go_repo: Repo) -> None:
    """A step that fails halfway: the matrix cannot be written. The step must fail, so the
    gate never takes the planner's skip notices as proof."""
    base, _ = _pull_request_merge(go_repo, {"server/leaf/leaf.go": "package leaf\nconst V = 3\n"},
                                  "Topic")
    done = go_repo.select("jobs", base, "--github", env={
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_OUTPUT": str(go_repo.root / "missing" / "output")})
    assert done.returncode != 0


@needs_go
def test_four_selections_at_once_agree(go_repo: Repo) -> None:
    base = go_repo.git("rev-parse", "HEAD")
    go_repo.commit({"server/shared/shared.go": "package shared\nconst S = 7\n"})
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda kind: go_repo.select(kind, base),
                                ["jobs", "go", "jobs", "go", "jobs", "go"]))
    assert all(done.returncode == 0 for done in answers), [done.stderr for done in answers]
    assert len({done.stdout for done in answers[0::2]}) == 1
    assert len({done.stdout for done in answers[1::2]}) == 1


# 3. Missing or out-of-range settings: refused, never a silent narrow run.


@pytest.mark.parametrize("change", [
    {"go": {}},
    {"go": {"module": "../server"}},
    {"go": {"module": "/server"}},
    {"go": {"module": "server", "whole": "server/**"}},
    {"go": {"module": "server", "extra": 1}},
    {"data": {"paths": []}},
    {"data": {"paths": ["data/**"], "readers": {"data/**": []}}},
    {"jobs": {"CI: x": {}}},
    {"jobs": {"CI: x": {"shards": []}}},
    {"jobs": {"CI: x": {"shards": [{"paths": []}]}}},
    {"jobs": {"CI: x (1 of 2)": {"paths": ["a/**"]}}},
    {"jobs": {"CI: x": {"jobs": ["CI: missing"]}}},
    {"jobs": {"CI: x": {"jobs": ["CI: y"]}, "CI: y": {"jobs": ["CI: x"]}}},
    {"jobs": {"CI: x": {"paths": ["a/**"], "shards": [{"jobs": ["CI: x"]}]}}},
    {"jobs": {"CI: x": {"ts": ["web/**"]}}},
    {"jobs": {"CI: x": {"paths": ["../a"]}}},
    {"jobs": {"CI: x": {"paths": ["a/**"], "image": ""}}},
    {"jobs": {"CI: x": {"paths": ["a/**"], "unknown": 1}}},
])
@needs_go
def test_a_bad_setting_is_refused(tmp_path: Path, change: dict) -> None:
    made = Repo(tmp_path, GO_FILES, {**_go_config(), **change})
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/leaf/leaf.go": "package leaf\nconst V = 8\n"})
    done = made.select("jobs", base)
    assert done.returncode == 2 and not done.stdout, (change, done.stdout, done.stderr)


@needs_go
def test_a_job_named_as_the_planner_is_refused(tmp_path: Path) -> None:
    made = Repo(tmp_path, GO_FILES, {**_go_config(), "jobs": {}})
    plan = made.python("import workflow_config as c; print(c.load(runner_settings=False).checks.ci_plan)")
    assert plan.returncode == 0, plan.stderr
    name = plan.stdout.strip()
    made.write({"shipline.json": json.dumps({**_go_config(), "jobs": {name: {"paths": ["a/**"]}}})})
    made.git("commit", "--quiet", "-am", "Planner in matrix")
    done = made.select("jobs", "HEAD")
    assert done.returncode == 2 and not done.stdout


@needs_go
def test_a_module_that_is_not_there_gives_whole(tmp_path: Path) -> None:
    made = Repo(tmp_path, GO_FILES, {**_go_config(), "go": {"module": "nowhere"}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/leaf/leaf.go": "package leaf\nconst V = 8\n"})
    answer = made.answer("go", base)
    assert answer["whole"] and answer["reasons"][0]
    assert "CI: server tests" in _names(made.answer("jobs", base))


# 4. Data: readers and schemas.


@needs_go
def test_a_data_file_without_a_reader_and_a_schema_run_whole(tmp_path: Path) -> None:
    files = {**GO_FILES, "data/scenarios/a.json": "{}", "data/schema.json": "{}",
             "server/leaf/reader.go": 'package leaf\nconst Name = "a.json"\n'}
    made = Repo(tmp_path, files, {**_go_config(), "data": {
        "paths": ["data/**"], "schemas": ["data/schema.json"]}})
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/scenarios/a.json": '{"x": 1}'})
    assert made.answer("go", base)["tests"] == [".", "./ext", "./leaf"]
    assert made.answer("data", base)["tests"] == ["server/leaf/reader.go"]
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/scenarios/b.json": "{}"})
    assert made.answer("go", base)["whole"] and made.answer("jobs", base)["whole"]
    base = made.git("rev-parse", "HEAD")
    made.commit({"data/schema.json": '{"type": "object"}'})
    assert made.answer("go", base)["whole"] and made.answer("jobs", base)["whole"]


# 5. The backtest: a miss first, its exit code, and unverified evidence beside it.


@needs_go
def test_the_backtest_prints_a_miss_before_unverified_evidence_and_exits_1(go_repo: Repo) -> None:
    base = go_repo.git("rev-parse", "HEAD")
    merged = go_repo.commit({"docs/readme.md": "changed\n"}, "Docs")
    done = go_repo.python("""\
        import json, select_backtest as backtest, workflow_config
        base, merged = sys.argv[2:]
        def api(path, key=None):
            if "/check-runs?" in path:
                return [
                    {"id": 1, "name": "CI: lint", "conclusion": "failure", "check_suite": {"id": 5}},
                    {"id": 2, "name": "CI: server tests", "conclusion": "failure", "check_suite": {"id": 5}},
                ]
            if path.endswith("/check-suites/5"):
                return {"head_branch": "main"}
            if "/annotations" in path:
                return []
            raise AssertionError(path)
        config = workflow_config.load(runner_settings=False)
        sys.exit(backtest.run(config, [(3, merged, "c" * 40)], api, root=config.main))
        """, base, merged)
    lines = done.stdout.splitlines()
    assert done.returncode == 1, (done.stdout, done.stderr)
    assert lines[0].startswith("MISS PR #3") and "CI: server tests" in lines[0]
    assert any(line.startswith("UNVERIFIED PR #3") and "CI: lint" in line for line in lines)


@needs_go
def test_the_backtest_rejects_a_zero_window(go_repo: Repo) -> None:
    for count in ("0", "-1"):
        done = go_repo.select("backtest", "--merged", count)
        assert done.returncode == 2 and not done.stdout


# 6. The gate never counts a skip it cannot tie to the tested tree as not needed.


def _gate(made: Repo, notes: list[dict], planner: dict | None = None, parts_extra=()) -> list:
    done = made.python("""\
        import json
        import merge_gate as g
        from merge_checks import matrix_unproven
        notes, planner, extra = json.loads(sys.argv[2]), json.loads(sys.argv[3]), json.loads(sys.argv[4])
        tree, head = "a" * 40, "c" * 40
        g.job_notes = lambda job: notes
        g.api = lambda *args: {"tree": {"sha": tree}, "parents": [{"sha": "d" * 40}, {"sha": head}]}
        parts = [{"name": g.CI_PLAN, **planner}, *extra]
        print(json.dumps(matrix_unproven({"event": "pull_request", "head_sha": head}, parts)))
        """, json.dumps(notes), json.dumps(planner or {"status": "completed", "conclusion": "success"}),
        json.dumps(list(parts_extra)))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _skip(name: str) -> dict:
    return {"title": "Shipline job skipped", "message": json.dumps({"name": name, "reason": "none"})}


TREE_NOTES = [{"title": "Merge tested", "message": "b" * 40}, {"title": "Files tested", "message": "a" * 40}]
ALL_SKIPPED = ["CI: server tests", "CI: image", "CI: docs"]


@needs_go
def test_the_gate_takes_well_formed_skips_on_the_noted_tree(go_repo: Repo) -> None:
    assert _gate(go_repo, TREE_NOTES + [_skip(name) for name in ALL_SKIPPED]) == []


@needs_go
def test_the_gate_refuses_a_skip_noted_twice(go_repo: Repo) -> None:
    notes = TREE_NOTES + [_skip(name) for name in ALL_SKIPPED] + [_skip("CI: docs")]
    assert _gate(go_repo, notes) == ["CI: docs"]


@needs_go
def test_the_gate_refuses_skips_from_a_failed_planner(go_repo: Repo) -> None:
    notes = TREE_NOTES + [_skip(name) for name in ALL_SKIPPED]
    assert sorted(_gate(go_repo, notes, {"status": "completed", "conclusion": "failure"})) == sorted(ALL_SKIPPED)


@needs_go
def test_the_gate_refuses_skips_under_two_different_trees(go_repo: Repo) -> None:
    notes = TREE_NOTES + [{"title": "Files tested", "message": "e" * 40}] + [_skip(n) for n in ALL_SKIPPED]
    assert sorted(_gate(go_repo, notes)) == sorted(ALL_SKIPPED)


@needs_go
def test_the_gate_never_excuses_a_job_that_ran_and_failed(go_repo: Repo) -> None:
    notes = TREE_NOTES + [_skip(name) for name in ALL_SKIPPED]
    failed = [{"name": "CI: docs", "status": "completed", "conclusion": "failure"}]
    assert _gate(go_repo, notes, parts_extra=failed) == ["CI: docs"]


@needs_go
def test_the_gate_refuses_a_skip_without_a_reason(go_repo: Repo) -> None:
    blank = {"title": "Shipline job skipped", "message": json.dumps({"name": "CI: docs", "reason": " "})}
    notes = TREE_NOTES + [_skip("CI: server tests"), _skip("CI: image"), blank]
    assert _gate(go_repo, notes) == ["CI: docs"]


# 7. TypeScript with the installed compiler.

needs_ts = pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("node")),
                              reason="TypeScript is not installed")

TS_FILES = {
    "web/tsconfig.json": '{"compilerOptions":{"baseUrl":".","paths":{"@/*":["./src/*"]}}}',
    "web/src/value.ts": "export const value = 1;\n",
    "web/src/reader.ts": 'export {value} from "@/value";\n',
    # The app's entry point: the browser loads it, no spec imports it.
    "web/src/main.ts": 'import {value} from "./value";\ndocument.title = String(value);\n',
    "web/specs/reader.spec.ts": 'import {value} from "../src/reader";\nexport const seen = value;\n',
    "web/specs/page.spec.ts": 'export const url = "/";\n',
    "image/Dockerfile": "FROM scratch\n",
}


def _ts_repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path, TS_FILES, {
        "repository": "example-org/example-app",
        "ts": {"roots": ["web"], "tsconfig": "web/tsconfig.json"},
        "jobs": {
            "CI: browser": {"shards": [{"ts": ["web/specs/reader.spec.ts"]},
                                      {"ts": ["web/specs/page.spec.ts"]}]},
            "CI: image": {"paths": ["image/**", "web/**"], "image": "example-app"},
        },
    })


@needs_ts
def test_an_aliased_module_selects_its_spec_only(tmp_path: Path) -> None:
    made = _ts_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/value.ts": "export const value = 2;\n"})
    assert made.answer("ts", base)["tests"] == ["web/specs/reader.spec.ts"]


@needs_ts
def test_a_source_no_spec_reaches_is_not_an_empty_narrow_selection(tmp_path: Path) -> None:
    """Done 4: anything the selector cannot place runs whole. The app's entry point is in the
    TypeScript roots but no spec imports it; browser specs reach it through the running app.
    An answer of `whole: false` with no tests tells the suite to run nothing."""
    made = _ts_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/main.ts": 'import {value} from "./value";\ndocument.title = "x" + value;\n'})
    answer = made.answer("ts", base)
    assert answer["whole"] or answer["tests"], f"a changed app source selects no spec: {answer}"
    plan = made.answer("jobs", base)
    assert plan["whole"] or any(row["job"] == "CI: browser" for row in plan["matrix"]["include"]), (
        f"every browser shard was skipped for a change to the app: {plan}"
    )
