"""One file, `shipline.json` at the root of the main checkout, names what differs between the
repositories that use Shipline; `workflow_config.py` reads it, key by key over its defaults."""

import ast
import hashlib
import importlib.util
import fcntl
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from workflow_harness import Workflow, install_shipline

_WORKFLOW = Path(__file__).resolve().parents[2] / "scripts/workflow"
# Loaded from its file, so the scripts' folder is not put on the path of every other test.
_SPEC = importlib.util.spec_from_file_location("workflow_config", _WORKFLOW / "workflow_config.py")
assert _SPEC and _SPEC.loader
workflow_config = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(workflow_config)

_GIT_ENV = {
    "PATH": os.environ["PATH"],
    "HOME": "/nonexistent",
    "LANG": "C.UTF-8",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "Tester",
    "GIT_AUTHOR_EMAIL": "tester@example.com",
    "GIT_COMMITTER_NAME": "Tester",
    "GIT_COMMITTER_EMAIL": "tester@example.com",
}

_DEFAULTS = {
    "repository": "example-owner/example-app",
    "install_folder": None,
    "state_folder": ".local/workflow",
    "worktree_setup": "scripts/setup-worktree",
    "refresh": {"clear_generated": []},
    "checks": {
        "ci_result": "CI result",
        "ci_plan": "CI: what to run",
        "e2e_plan": "E2E: what to run",
        "images": "Docker images",
        "server_tests": "CI: server tests",
        "web": "CI: web",
        "older_version": "CI: older version on new tables",
        "dependency_audit": None,
        "advisory_annotation": None,
        "prefix_only": [],
    },
    "annotations": {
        "merge_tested": "Merge tested",
        "files_tested": "Files tested",
        "server_tests": "Server tests",
        "web_suite": "Web suite",
        "browser_suite": "Browser suite",
    },
    "workflows": {
        "ci": "ci.yml", "e2e": "e2e.yml", "images": "images.yml",
        "ci_name": "CI", "images_name": "Images",
    },
    "labels": {
        "workflow": "workflow",
        "audited": "audited",
        "priority": {
            "blocker": "priority: blocker",
            "high": "priority: high",
            "medium": "priority: medium",
            "low": "priority: low",
        },
    },
    "runner": {
        "labels": [],
        "identity_folder": "~/.config/shipline-runner",
        "prefix": None,
        "label": None,
        "planner_label": None,
        "image_build": None,
        "hub_cache": None,
    },
    "parity": {"workflow_tests": "tests/workflow", "runner_tests": "tests/runner", "known": None},
    "machines": [],
    # The branches the merge gate tests its prefixes on are named by this, then a random name.
    "merge": {"scratch_prefix": "workflow/merge-batch-"},
    "hunts": {"areas": {}, "plans": None, "settings": {}, "area_settings": {}},
    # A repository names its own; CI's test job fails without one (ci_proof.py).
    "commands": {
        name: None
        for name in (
            "test",
            "browser",
            "browser_tests_for_changes",
            "server_tests_for_changes",
            "pre_train_checks",
            "mechanical_conflicts",
            "browser_plan",
            "hunt_app",
            "hunt_browser",
            "hunt_cursor",
            "advisory_watch",
            "push_checkout",
            "push_checks",
        )
    },
    "review": {"high_effort_paths": []},
    "answer_for_owner_after_minutes": 15,
    "cloud_wake_after_minutes": 30,
    "cloud_sessions": 20,
    "codex_workers": 8,
    "codex_review_reserve": 2,
    "machine_starts_per_tick": 4,
    "session_cpu_percent": 400,
    "cloud_starts_per_tick": 6,
    # The fast lane is on, and four prefixes are tested at once.
    "merge_fast_lane": True,
    "merge_window": 4,
    "tight_percent": 85,
    "weekly_tight_percent": 92,
    "share_limit": 1,
    # No hot paths, and the conflict reviewer of today.
    "hot_paths": [],
    "conflict_review": None,
    "dependency_watch": None,
    "browser": None,
    "ticket_repository": None,
    "session_prefix": None,
    "merge_train": {"queued_limit_minutes": 20},
    "cloud_pre_push": {"suites": {}},
    "sampled_shards": {},
}


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=repo, env=_GIT_ENV, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def _repository(
    tmp_path: Path, origin: str | None = "https://github.com/example-owner/example-app.git"
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet", "--initial-branch=main")
    if origin is not None:
        _git(repo, "remote", "add", "origin", origin)
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", "chore: start")
    return repo


def _write(repo: Path, config: dict[str, Any] | str) -> None:
    text = config if isinstance(config, str) else json.dumps(config)
    (repo / "shipline.json").write_text(text)


def _as_json(config: Any) -> dict[str, Any]:
    return json.loads(json.dumps(workflow_config.as_dict(config)))


def test_ci_job_names_are_kept_in_config_defaults() -> None:
    for filename in ("merge_gate.py", "merge_checks.py", "merge_github.py", "merge_health.py",
                     "merge_images.py", "merge_scratch.py", "merge_squash.py", "merge_train.py",
                     "ci_proof.py", "check_repair.py", "merge_driver.py", "ci_minutes.py"):
        tree = ast.parse((_WORKFLOW / filename).read_text())
        names = [(node.lineno, node.value) for node in ast.walk(tree)
                 if isinstance(node, ast.Constant) and isinstance(node.value, str)
                 and node.value.startswith(("CI:", "Docker images:"))]
        assert names == [], f"{filename} hard-codes CI job names: {names}"


def test_without_a_file_every_value_is_its_default(tmp_path: Path) -> None:
    repo = _repository(tmp_path)

    assert _as_json(workflow_config.load(repo)) == _DEFAULTS


def test_sampled_shard_jobs_keep_explicit_settings_and_supply_defaults(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"sampled_shards": {
        "CI: sweeps": {}, "Browser sweeps": {"pull_request": 2, "whole_on_gate": False},
    }})

    assert _as_json(workflow_config.load(repo))["sampled_shards"] == {
        "CI: sweeps": {"pull_request": 1, "whole_on_gate": True},
        "Browser sweeps": {"pull_request": 2, "whole_on_gate": False},
    }


@pytest.mark.parametrize(("value", "error"), [
    ([], "sampled_shards must be an object"),
    ({" ": {}}, "must use a base job name"),
    ({"Sweeps\nsecond line": {}}, "must use a base job name"),
    ({"Sweeps (4 of 9)": {}}, "must use a base job name"),
    ({"Sweeps (sampled shard 4 of 9)": {}}, "must use a base job name"),
    ({"Sweeps": 2}, "sampled_shards.Sweeps must be an object"),
    ({"Sweeps": {"two\nlines": 2}}, "sampled_shards.Sweeps keys must be printable"),
    ({"Sweeps": {"count": 2}}, "unknown key sampled_shards.Sweeps.count"),
    ({"Sweeps": {"pull_request": 0}}, "pull_request must be a positive whole number"),
    ({"Sweeps": {"pull_request": True}}, "pull_request must be a positive whole number"),
    ({"Sweeps": {"pull_request": 1.5}}, "pull_request must be a positive whole number"),
    ({"Sweeps": {"whole_on_gate": 1}}, "whole_on_gate must be true or false"),
])
def test_invalid_sampled_shard_settings_are_refused(
    tmp_path: Path, value: Any, error: str,
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"sampled_shards": value})

    with pytest.raises(workflow_config.ConfigError, match=re.escape(error)):
        workflow_config.load(repo)


def test_an_installation_without_a_session_prefix_keeps_unprefixed_names(tmp_path: Path) -> None:
    repo = _repository(tmp_path)

    config = workflow_config.load(repo)

    assert config.sessions_prefix == ""
    assert config.session_name("ticket-4") == "ticket-4"
    assert "SHIPLINE_SESSION_PREFIX=''\n" in workflow_config.shell(config)


def test_the_session_prefix_install_timer_recorded_names_the_sessions(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    (repo / ".local/workflow").mkdir(parents=True)
    (repo / ".local/workflow/session-prefix").write_text("exampleapp\n")

    config = workflow_config.load(repo)

    assert config.session_name("ticket-4") == "exampleapp-ticket-4"
    assert "SHIPLINE_SESSION_PREFIX=exampleapp\n" in workflow_config.shell(config)


def test_the_session_prefix_key_wins_over_the_record_and_may_name_none(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    (repo / ".local/workflow").mkdir(parents=True)
    (repo / ".local/workflow/session-prefix").write_text("exampleapp\n")
    _write(repo, {"session_prefix": "other"})
    assert workflow_config.load(repo).session_name("review-4") == "other-review-4"

    _write(repo, {"session_prefix": ""})
    assert workflow_config.load(repo).session_name("review-4") == "review-4"


@pytest.mark.parametrize("word", ["example-app", "Example", "ticket", "hunt", "a" * 13, 7])
def test_a_session_prefix_that_could_read_as_another_name_is_refused(
    tmp_path: Path, word: Any
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"session_prefix": word})

    with pytest.raises(workflow_config.ConfigError, match="session_prefix"):
        workflow_config.load(repo)


def test_a_new_installation_s_prefix_is_its_repository_s_name_made_distinct() -> None:
    derive = workflow_config.derived_session_prefix
    assert derive("example-owner/example-app") == "exampleapp"
    assert derive("example-owner/A-Very.Long_Repository-Name") == "averylongrep"
    assert derive("example-owner/review") == "reviewrepo"
    # A cloud worker's pane on the machine is `wake-<name>`: no repository is called that.
    assert derive("example-owner/wake") == "wakerepo"
    assert derive("example-owner/---") == "repo"
    assert derive("other-owner/example-app", ["exampleapp"]) == "exampleapp2"
    assert derive("other-owner/example-app", ["exampleapp", "exampleapp2"]) == "exampleapp3"


def test_an_installation_tells_its_own_sessions_from_another_s_on_the_machine(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path)
    plain = workflow_config.load(repo)
    assert [plain.own_session(name) for name in ("ticket-7", "wake-cloud-4", "app-ticket-7")] == [
        "ticket-7",
        "wake-cloud-4",
        None,
    ]
    _write(repo, {"session_prefix": "app"})
    prefixed = workflow_config.load(repo)
    assert [prefixed.own_session(name) for name in ("app-ticket-7", "ticket-7", "app2-ticket-7")] == [
        "ticket-7",
        None,
        None,
    ]


def test_ticket_repository_is_optional_and_exported(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    assert workflow_config.load(repo).ticket_repository is None
    _write(repo, {"ticket_repository": "example-org/example-tool"})
    config = workflow_config.load(repo)
    assert config.ticket_repository == "example-org/example-tool"
    assert _as_json(config)["ticket_repository"] == "example-org/example-tool"
    assert "SHIPLINE_TICKET_REPOSITORY=example-org/example-tool\n" in workflow_config.shell(config)
    _write(repo, {"ticket_repository": None})
    assert workflow_config.load(repo).ticket_repository is None


@pytest.mark.parametrize("value", ["", "example-tool", "../..", "org/..", "./repo",
                                  "org/repo/extra", "org/repo;echo", 7, True])
def test_ticket_repository_refuses_invalid_names(tmp_path: Path, value: object) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"ticket_repository": value})
    with pytest.raises(workflow_config.ConfigError, match="ticket_repository"):
        workflow_config.load(repo)


@pytest.mark.parametrize("groups", [[], ["images"], ["browser_whole"], ["server_whole"],
                                     ["images", "browser_whole", "server_whole"]])
def test_prefix_only_groups_are_read(tmp_path: Path, groups: list[str]) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"checks": {"prefix_only": groups}})
    config = workflow_config.load(repo)
    assert _as_json(config)["checks"]["prefix_only"] == groups
    mapped = config.checks.groups()
    assert mapped["images"].workflow == "images"
    assert mapped["browser_whole"].jobs == ("playwright",)
    assert mapped["server_whole"].jobs == ("CI: server tests",)


def test_server_whole_group_uses_the_configured_job_and_its_shards(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"checks": {"server_tests": "X"}})
    group = workflow_config.load(repo).checks.groups()["server_whole"]
    assert group.jobs == ("X",)
    assert group.suite == "server_tests"
    assert group.contains("X")
    assert group.contains("X (2 of 3)")
    assert not group.contains("CI: server tests")


@pytest.mark.parametrize("key", ["server_tests", "web", "older_version"])
@pytest.mark.parametrize("value", ["Build: tests (1 of 3)", "X (12 of 24)", "X (0 of 0)",
                                   " (1 of 3)"])
def test_suite_job_names_with_a_shard_suffix_are_refused(
    tmp_path: Path, key: str, value: str,
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"checks": {key: value}})

    with pytest.raises(workflow_config.ConfigError, match=rf"checks\.{key}.*shard suffix"):
        workflow_config.load(repo)


@pytest.mark.parametrize("key", ["server_tests", "web", "older_version"])
@pytest.mark.parametrize("value", ["X", "Build: tests (unit)", "X (1 of 3) report"])
def test_suite_job_names_without_a_shard_suffix_are_kept(
    tmp_path: Path, key: str, value: str,
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"checks": {key: value}})

    assert getattr(workflow_config.load(repo).checks, key) == value


@pytest.mark.parametrize("groups", [["unknown"], ["images", "images"], "images", None, [3]])
def test_invalid_prefix_only_groups_are_refused(tmp_path: Path, groups: Any) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"checks": {"prefix_only": groups}})
    with pytest.raises(workflow_config.ConfigError, match="checks.prefix_only"):
        workflow_config.load(repo)


def test_refresh_reads_ignored_paths_and_globs_even_before_output_exists(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    (repo / ".gitignore").write_text("generated/\n")
    paths = ["generated/types", "generated/cache/*"]
    _write(repo, {"refresh": {"clear_generated": paths}})

    config = workflow_config.load(repo)

    assert config.refresh.clear_generated == tuple(paths)
    assert _as_json(config)["refresh"] == {"clear_generated": paths}


@pytest.mark.parametrize("value", [None, "generated/types", [1], [""], ["../generated"],
                                   ["/generated"], ["."], [".git/objects"], ["generated/../other"]])
def test_refresh_refuses_unsafe_configuration(tmp_path: Path, value: Any) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"refresh": {"clear_generated": value}})

    with pytest.raises(workflow_config.ConfigError, match="refresh.clear_generated"):
        workflow_config.load(repo)


@pytest.mark.parametrize("kind", ["tracked", "not ignored", "tracked descendant", "symlink"])
def test_refresh_refuses_unsafe_targets_when_config_is_read(tmp_path: Path, kind: str) -> None:
    repo = _repository(tmp_path)
    (repo / ".gitignore").write_text("generated/\n")
    target = repo / "generated"
    target.mkdir()
    if kind == "symlink":
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep\n")
        (target / "link").symlink_to(outside, target_is_directory=True)
        named = "generated/link/types"
    else:
        (target / "types").write_text("keep\n")
        if kind.startswith("tracked"):
            _git(repo, "add", "-f", "generated/types")
            _git(repo, "commit", "-m", "chore: tracked output")
        if kind == "not ignored":
            (repo / ".gitignore").write_text("")
        named = "generated" if kind == "tracked descendant" else "generated/types"
    _write(repo, {"refresh": {"clear_generated": [named]}})

    with pytest.raises(workflow_config.ConfigError, match="refresh.clear_generated"):
        workflow_config.load(repo)

    assert (target / ("link/keep" if kind == "symlink" else "types")).read_text() == "keep\n"


@pytest.mark.parametrize("changed", ["tracked", "ignore removed", "symlink"])
def test_refresh_rechecks_every_target_before_clearing_any(tmp_path: Path, changed: str) -> None:
    repo = _repository(tmp_path)
    (repo / ".gitignore").write_text("generated/\n")
    generated = repo / "generated"
    generated.mkdir()
    (generated / "first").write_text("keep until validation passes\n")
    _write(repo, {"refresh": {"clear_generated": ["generated/first", "generated/second"]}})
    config = workflow_config.load(repo)
    if changed == "symlink":
        outside = tmp_path / "outside"
        outside.write_text("keep\n")
        (generated / "second").symlink_to(outside)
    else:
        (generated / "second").write_text("keep\n")
        if changed == "tracked":
            _git(repo, "add", "-f", "generated/second")
        else:
            (repo / ".gitignore").write_text("")

    with pytest.raises(workflow_config.ConfigError, match="refresh.clear_generated"):
        config.refresh.clear(repo)

    assert (generated / "first").exists()
    assert (generated / "second").read_text() == "keep\n"


def test_refresh_checks_the_active_worktree_at_config_time(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    (repo / ".gitignore").write_text("generated/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "chore: ignore generated output")
    _write(repo, {"refresh": {"clear_generated": ["generated/types"]}})
    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "--detach", str(worktree))
    outside = tmp_path / "outside"
    outside.mkdir()
    (worktree / "generated").symlink_to(outside, target_is_directory=True)

    with pytest.raises(workflow_config.ConfigError, match="refresh.clear_generated"):
        workflow_config.load(worktree)


@pytest.mark.parametrize("named", ["generated/nested/types", "generated/**/types"])
def test_refresh_cannot_reach_into_a_nested_worktree(tmp_path: Path, named: str) -> None:
    repo = _repository(tmp_path)
    (repo / ".gitignore").write_text("generated/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "chore: ignore generated output")
    worktree = repo / "generated/nested"
    _git(repo, "worktree", "add", "--detach", str(worktree))
    (worktree / "types").write_text("keep\n")
    _write(repo, {"refresh": {"clear_generated": [named]}})

    if "**" in named:
        # Recursive discovery excludes another checkout from the matching namespace.
        workflow_config.load(repo).refresh.clear(repo)
    else:
        with pytest.raises(workflow_config.ConfigError, match="refresh.clear_generated"):
            workflow_config.load(repo)

    assert (worktree / "types").read_text() == "keep\n"


@pytest.mark.parametrize(
    "origin",
    [
        "https://github.com/example-owner/example-app.git",
        "https://github.com/example-owner/example-app",
        "https://github.com/example-owner/example-app/",
        "https://github.com/example-owner/example-app.git/",
        "https://example-user@github.com/example-owner/example-app.git",
        "git@github.com:example-owner/example-app.git",
        "ssh://git@github.com/example-owner/example-app.git",
    ],
)
def test_the_default_repository_is_the_origin_remote(tmp_path: Path, origin: str) -> None:
    repo = _repository(tmp_path, origin)

    assert workflow_config.load(repo).repository == "example-owner/example-app"


def test_a_missing_key_falls_back_to_its_default_and_the_others_are_read(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(
        repo,
        {
            "state_folder": ".shipline/state",
            "checks": {"ci_result": "Build result"},
            "labels": {"priority": {"high": "urgent"}},
        },
    )

    expected = json.loads(json.dumps(_DEFAULTS))
    expected["state_folder"] = ".shipline/state"
    expected["checks"]["ci_result"] = "Build result"
    expected["labels"]["priority"]["high"] = "urgent"
    assert _as_json(workflow_config.load(repo)) == expected


def test_a_full_file_is_read_whole(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    example = json.loads((_WORKFLOW.parents[1] / "examples/shipline.json").read_text())
    _write(repo, example)

    assert _as_json(workflow_config.load(repo)) == example


def test_the_example_names_every_key(tmp_path: Path) -> None:
    example = json.loads((_WORKFLOW.parents[1] / "examples/shipline.json").read_text())

    def keys(value: Any, prefix: str = "") -> set[str]:
        # The repository names its hunt areas, suites and sampled jobs.
        if (
            not isinstance(value, dict)
            or prefix in (
                ".hunts.areas", ".hunts.settings", ".hunts.area_settings",
                ".cloud_pre_push.suites", ".sampled_shards",
            )
            or prefix in (".browser.routes", ".browser.pages", ".browser.aliases")
            or prefix.startswith(".commands.")
        ):
            return {prefix}
        return {key for name, inner in value.items() for key in keys(inner, f"{prefix}.{name}")}

    # The conflict reviewer is one object, named whole or left out.
    named = {**_DEFAULTS,
             "conflict_review": {"effort": "", "model": "", "max_changed_lines": 0, "program": ""},
             "dependency_watch": {"prepare": [], "audits": [], "minimum_severity": "high"},
             "browser": {"specs": [], "tests": [], "sources": [], "shell": "", "router": "", "routes": {},
                         "pages": {}, "aliases": {}, "whole": [], "ignore": [],
                         "texts": {"files": "", "calls": [], "default": ""},
                         "server": {"paths": [], "command": ""}}}
    assert keys(example) == keys(named)
    assert example["hot_paths"]
    assert example["repository"].endswith("/example-app")
    assert example["runner"]["labels"]
    # One prefix names the runner pool, its labels among its names.
    assert example["runner"]["prefix"] == "example-app"
    assert all(label.startswith("example-app-") for label in example["runner"]["labels"])
    assert example["machines"]
    assert example["hunts"]["areas"]


@pytest.mark.parametrize("count", [0, 1, 1000])
def test_the_cloud_and_codex_counts_are_whole_numbers(tmp_path: Path, count: int) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"cloud_sessions": count, "codex_workers": count})

    config = workflow_config.load(repo)

    assert (config.cloud_sessions, config.codex_workers) == (count, count)


@pytest.mark.parametrize("count", [0, 1, 1000])
def test_the_cloud_starts_a_tick_are_a_whole_number(tmp_path: Path, count: int) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"cloud_starts_per_tick": count})

    assert workflow_config.load(repo).cloud_starts_per_tick == count


@pytest.mark.parametrize("key", ["machine_starts_per_tick", "codex_review_reserve"])
@pytest.mark.parametrize("value", [-1, True, 1.5, "4", 1001])
def test_machine_counts_reject_invalid_values(tmp_path: Path, key: str, value: object) -> None:
    repo = _repository(tmp_path)
    _write(repo, {key: value})
    with pytest.raises(workflow_config.ConfigError, match=f"{key} must be a whole number"):
        workflow_config.load(repo)


@pytest.mark.parametrize("value", [0, -1, True, 2.5, "400", 10001])
def test_cpu_quota_requires_a_positive_whole_percentage(tmp_path: Path, value: object) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"session_cpu_percent": value})
    with pytest.raises(workflow_config.ConfigError, match="session_cpu_percent must be a whole number"):
        workflow_config.load(repo)


def test_share_limit_defaults_to_one_and_accepts_three(tmp_path: Path) -> None:
    repo = _repository(tmp_path)

    assert workflow_config.load(repo).share_limit == 1
    _write(repo, {"share_limit": 3})
    assert workflow_config.load(repo).share_limit == 3


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "3", None])
def test_share_limit_must_be_a_positive_integer(tmp_path: Path, value: Any) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"share_limit": value})

    with pytest.raises(workflow_config.ConfigError, match="share_limit must be a positive integer"):
        workflow_config.load(repo)


@pytest.mark.parametrize("percent", [0, 50, 100])
def test_the_tight_lines_of_the_usage_switch_are_whole_per_cents(
    tmp_path: Path, percent: int
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"tight_percent": percent, "weekly_tight_percent": percent})

    config = workflow_config.load(repo)

    assert (config.tight_percent, config.weekly_tight_percent) == (percent, percent)


@pytest.mark.parametrize("minutes", [0, 45])
def test_the_cloud_wake_wait_is_a_whole_number_of_minutes(tmp_path: Path, minutes: int) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"cloud_wake_after_minutes": minutes})

    assert workflow_config.load(repo).cloud_wake_after_minutes == minutes


@pytest.mark.parametrize(
    ("given", "lane", "window"),
    [({}, True, 4), ({"merge_fast_lane": False, "merge_window": 6}, False, 6)],
)
def test_the_fast_lane_and_the_merge_window_are_settings(
    tmp_path: Path, given: dict[str, Any], lane: bool, window: int
) -> None:
    repo = _repository(tmp_path)
    _write(repo, given)

    config = workflow_config.load(repo)

    assert config.merge_fast_lane is lane
    assert config.merge_window == window


@pytest.mark.parametrize("paths", [["("], "^db/", [""], [3]])
def test_review_paths_must_be_a_list_of_regular_expressions(tmp_path: Path, paths: Any) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"review": {"high_effort_paths": paths}})

    with pytest.raises(workflow_config.ConfigError, match="review.high_effort_paths"):
        workflow_config.load(repo)


def test_the_runner_prefix_is_read_and_must_be_a_name(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"runner": {"prefix": "example-app-runner"}})

    assert workflow_config.load(repo).runner.prefix == "example-app-runner"

    _write(repo, {"runner": {"prefix": ""}})
    with pytest.raises(workflow_config.ConfigError, match="runner.prefix must be a name"):
        workflow_config.load(repo)


@pytest.mark.parametrize(
    "runner,main",
    [
        ({}, None),
        ({"prefix": "example-app"}, "example-app-home-main"),
        ({"prefix": "example-app", "label": "example-app-office"}, "example-app-office-main"),
    ],
)
def test_main_s_runners_carry_the_runner_label_and_main(
    tmp_path: Path, runner: dict[str, str], main: str | None
) -> None:
    """The labels the example workflows name for main's jobs and for the merge line's lane on
    main's runners, both of which the gate may re-run."""
    repo = _repository(tmp_path)
    _write(repo, {"runner": runner})
    loaded = workflow_config.load(repo).runner

    assert loaded.main_label == main
    assert loaded.main_batch_label == (main and f"{main}-batch")
    assert main is None or {main, f"{main}-batch"} <= set(loaded.labels)


def test_the_example_s_main_label_is_one_of_its_runner_labels() -> None:
    example = json.loads((_WORKFLOW.parents[1] / "examples/shipline.json").read_text())
    runner = example["runner"]

    assert runner["label"] == f"{runner['prefix']}-home"
    assert f"{runner['label']}-main" in runner["labels"]
    assert f"{runner['label']}-main-batch" in runner["labels"]


def test_the_scratch_prefix_is_read_and_must_name_branches_of_the_gate_s_own(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"merge": {"scratch_prefix": "shipline/prefix-"}})

    assert workflow_config.load(repo).merge.scratch_prefix == "shipline/prefix-"


@pytest.mark.parametrize(
    "prefix",
    [
        # Not ended by a separator, it would take in branches that only begin like it.
        "workflow/merge-batch",
        # Read as a pattern by `git ls-remote`, or not a branch name at all.
        "workflow/*-",
        "workflow/[a]-",
        "workflow/merge batch-",
        "workflow/../batch-",
        "/workflow-",
        "-workflow-",
        "workflow//batch-",
        "workflow/.batch-",
        "workflow.lock/batch-",
        "refs/heads/batch-",
    ],
)
def test_a_scratch_prefix_that_is_not_a_plain_branch_prefix_is_refused(
    tmp_path: Path, prefix: str
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"merge": {"scratch_prefix": prefix}})

    with pytest.raises(workflow_config.ConfigError, match="merge.scratch_prefix"):
        workflow_config.load(repo)
def test_hot_paths_match_by_github_s_rules(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"hot_paths": ["src/example_app/*.py", "web/src/pages/**", "docs/**/list.md"]})

    config = workflow_config.load(repo)

    assert config.hot_paths == ("src/example_app/*.py", "web/src/pages/**", "docs/**/list.md")
    # `*` stays inside a folder, `**` crosses them, `**/` is zero or more folders.
    assert config.hot_paths_of("src/example_app/models.py") == ["src/example_app/*.py"]
    assert config.hot_paths_of("src/example_app/api/routes.py") == []
    assert config.hot_paths_of("web/src/pages/menu/settings.tsx") == ["web/src/pages/**"]
    assert config.hot_paths_of("web/src/app.tsx") == []
    assert config.hot_paths_of("docs/list.md") == ["docs/**/list.md"]
    assert config.hot_paths_of("docs/guide/list.md") == ["docs/**/list.md"]


def test_without_hot_paths_no_file_is_hot(tmp_path: Path) -> None:
    repo = _repository(tmp_path)

    config = workflow_config.load(repo)

    assert config.hot_paths == ()
    assert config.hot_paths_of("src/example_app/models.py") == []
    assert config.conflict_review is None


@pytest.mark.parametrize(
    ("hot_paths", "refusal"),
    [
        ("src/**", "hot_paths must be a list of paths"),
        ([""], "hot_paths must be a list of paths"),
        (["/src/**"], "hot_paths must be paths inside the checkout"),
        (["src/../web/**"], "hot_paths must be paths inside the checkout"),
        (["!src/app.py"], "hot_paths must be paths inside the checkout"),
    ],
)
def test_a_hot_path_that_is_not_a_path_inside_the_checkout_is_refused(
    tmp_path: Path, hot_paths: Any, refusal: str
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"hot_paths": hot_paths})

    with pytest.raises(workflow_config.ConfigError, match=refusal):
        workflow_config.load(repo)


def test_the_conflict_reviewer_is_read_whole(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    named = {"effort": "medium", "model": "claude-sonnet-5-5", "max_changed_lines": 40}
    _write(repo, {"conflict_review": named})

    config = workflow_config.load(repo)

    assert config.conflict_review == workflow_config.ConflictReview(
        effort="medium", model="claude-sonnet-5-5", max_changed_lines=40
    )
    assert _as_json(config)["conflict_review"] == named


@pytest.mark.parametrize(
    ("value", "refusal"),
    [
        ("medium", "conflict_review must be an object"),
        ({"effort": "medium", "model": "sonnet"}, "conflict_review must name max_changed_lines"),
        (
            {"effort": "medium", "model": "sonnet", "max_changed_lines": 40, "files": 2},
            "unknown key conflict_review.files",
        ),
        (
            {"effort": "lowest", "model": "sonnet", "max_changed_lines": 40},
            "conflict_review.effort must be one of low, medium, high, xhigh, max",
        ),
        (
            {"effort": "medium", "model": "sonnet; touch nope", "max_changed_lines": 40},
            "conflict_review.model must be a model name",
        ),
        (
            {"effort": "medium", "model": "", "max_changed_lines": 40},
            "conflict_review.model must be a model name",
        ),
        (
            {"effort": "medium", "model": "codex", "max_changed_lines": 40},
            "conflict_review.model must be a model name",
        ),
        (
            {"effort": "medium", "model": "cloud", "max_changed_lines": 40},
            "conflict_review.model must be a model name",
        ),
        (
            {"effort": "medium", "model": "sonnet", "max_changed_lines": 0},
            "conflict_review.max_changed_lines must be a whole number above 0",
        ),
        (
            {"effort": "medium", "model": "sonnet", "max_changed_lines": "40"},
            "conflict_review.max_changed_lines must be a whole number above 0",
        ),
        (
            {"effort": "medium", "model": "sonnet", "max_changed_lines": True},
            "conflict_review.max_changed_lines must be a whole number above 0",
        ),
    ],
)
def test_a_conflict_reviewer_named_wrong_is_refused(
    tmp_path: Path, value: Any, refusal: str
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"conflict_review": value})

    with pytest.raises(workflow_config.ConfigError, match=refusal):
        workflow_config.load(repo)


def test_the_dependency_audit_and_its_advisory_annotation_are_read(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"checks": {"dependency_audit": "Audit", "advisory_annotation": "Advisory"}})

    checks = workflow_config.load(repo).checks
    assert (checks.dependency_audit, checks.advisory_annotation) == ("Audit", "Advisory")

    _write(repo, {"checks": {"dependency_audit": "Audit"}})
    checks = workflow_config.load(repo).checks
    assert (checks.dependency_audit, checks.advisory_annotation) == ("Audit", None)

    _write(repo, {"checks": {"advisory_annotation": ""}})
    with pytest.raises(workflow_config.ConfigError, match="checks.advisory_annotation must be"):
        workflow_config.load(repo)


def test_the_image_build_command_is_read_and_must_be_a_command_line(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    command = "tools/shipline/build-runner-image --pull"
    _write(repo, {"runner": {"image_build": command}})

    assert workflow_config.load(repo).runner.image_build == command

    _write(repo, {"runner": {"image_build": " "}})
    with pytest.raises(workflow_config.ConfigError, match="runner.image_build must be a name"):
        workflow_config.load(repo)


def test_without_an_image_build_command_there_is_none(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"runner": {"prefix": "example-app"}})

    assert workflow_config.load(repo).runner.image_build is None


@pytest.mark.parametrize(
    "prefix", ["Example-app", "example_app", "example app", "-app", "app-", "a" * 26, "app/x"]
)
def test_a_runner_prefix_that_cannot_name_a_unit_and_a_user_is_refused(
    tmp_path: Path, prefix: str
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"runner": {"prefix": prefix}})

    with pytest.raises(workflow_config.ConfigError, match="runner.prefix must be"):
        workflow_config.load(repo)


_LABELS = (
    "example-app-home",
    "example-app-home-standby",
    "example-app-home-first",
    "example-app-home-main",
    "example-app-home-main-batch",
    "example-app-home-docker",
    "example-app-home-planner",
)


def test_the_runner_label_is_the_prefix_s_home_and_the_labels_are_built_from_it(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"runner": {"prefix": "example-app"}})

    runner = workflow_config.load(repo).runner
    assert runner.label == "example-app-home"
    assert runner.labels == _LABELS


def test_a_named_runner_label_builds_the_labels(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"runner": {"prefix": "example-app", "label": "example-pool"}})

    assert workflow_config.load(repo).runner.labels == (
        "example-pool",
        "example-pool-standby",
        "example-pool-first",
        "example-pool-main",
        "example-pool-main-batch",
        "example-pool-docker",
        "example-pool-planner",
    )


def test_a_named_planner_label_is_the_planner_s_label(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"runner": {"prefix": "example-app", "planner_label": "example-planner"}})

    runner = workflow_config.load(repo).runner
    assert runner.planner_label == "example-planner"
    assert runner.labels == (*_LABELS[:-1], "example-planner")


def test_the_hub_cache_command_is_read_and_absent_by_default(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"runner": {"prefix": "example-app"}})
    assert workflow_config.load(repo).runner.hub_cache is None

    _write(repo, {"runner": {"hub_cache": "tools/shipline/hub-cache"}})
    assert workflow_config.load(repo).runner.hub_cache == "tools/shipline/hub-cache"


def test_named_runner_labels_win_over_the_built_ones(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"runner": {"prefix": "example-app", "labels": ["example-app-elsewhere"]}})

    runner = workflow_config.load(repo).runner
    assert runner.label == "example-app-home"
    assert runner.labels == ("example-app-elsewhere",)


def test_without_a_prefix_or_a_label_there_are_no_labels(tmp_path: Path) -> None:
    repo = _repository(tmp_path)

    runner = workflow_config.load(repo).runner
    assert runner.label is None
    assert runner.planner_label is None
    assert runner.labels == ()


@pytest.mark.parametrize("key", ["label", "planner_label"])
@pytest.mark.parametrize("label", ["Example-home", "example home", "-home", "home-", "a/b"])
def test_a_runner_label_that_is_not_a_plain_name_is_refused(
    tmp_path: Path, key: str, label: str
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"runner": {"prefix": "example-app", key: label}})

    with pytest.raises(workflow_config.ConfigError, match=f"runner.{key} must be"):
        workflow_config.load(repo)


def test_bash_reads_the_runner_label_and_the_built_labels(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"runner": {"prefix": "example-app"}})

    _write(repo, {"runner": {"prefix": "example-app", "hub_cache": "tools/hub 'cache'"}})

    printed = _shell(
        repo,
        'printf "%s\\n" "$SHIPLINE_RUNNER_LABEL" "$SHIPLINE_RUNNER_PLANNER_LABEL" '
        '"$SHIPLINE_RUNNER_HUB_CACHE" "${SHIPLINE_RUNNER_LABELS[@]}"',
    )

    assert printed.splitlines() == [
        "example-app-home",
        "example-app-home-planner",
        "tools/hub 'cache'",
        *_LABELS,
    ]
def test_the_test_folders_tools_parity_compares_are_read(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"parity": {"workflow_tests": "app/tests/flow"}})

    parity = workflow_config.load(repo).parity
    assert (parity.workflow_tests, parity.runner_tests) == ("app/tests/flow", "tests/runner")
    assert parity.known is None

    _write(repo, {"parity": {"known": "tools/shipline/parity-known.txt"}})
    assert workflow_config.load(repo).parity.known == "tools/shipline/parity-known.txt"


def test_the_machines_are_read_with_their_addresses_and_one_without_is_this_machine(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path)
    _write(
        repo,
        {
            "machines": [
                {"name": "this machine"},
                {"name": "runner-1", "address": "runner-1.example"},
            ]
        },
    )

    machines = workflow_config.load(repo).machines
    assert [(machine.name, machine.address) for machine in machines] == [
        ("this machine", None),
        ("runner-1", "runner-1.example"),
    ]


@pytest.mark.parametrize(
    "machines,named",
    [
        ("{}", "machines must be a list"),
        ('[{"address": "runner-1.example"}]', "machines.name must be a name"),
        ('[{"name": ""}]', "machines.name must be a name"),
        ('[{"name": "one", "port": 22}]', "unknown key machines.port"),
        ('[{"name": "one"}, {"name": "one"}]', "machines must name each machine once"),
        # ssh would read an address that starts with a dash as one of its own options.
        ('[{"name": "one", "address": "-oProxyCommand=touch nope"}]', "machines.address"),
        ('[{"name": "one", "address": "runner 1"}]', "machines.address"),
        ('[{"name": "one", "address": ""}]', "machines.address"),
    ],
)
def test_a_machine_that_cannot_be_read_is_refused_by_name(
    tmp_path: Path, machines: str, named: str
) -> None:
    repo = _repository(tmp_path)
    _write(repo, f'{{"machines": {machines}}}')

    with pytest.raises(workflow_config.ConfigError, match=f"shipline.json: {named}"):
        workflow_config.load(repo)


def test_the_repository_named_in_the_file_wins_over_the_runner_settings_and_origin(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path)
    settings = repo / ".github/runner/settings.sh"
    settings.parent.mkdir(parents=True)
    settings.write_text("# The pool's settings.\nrepository=settings-owner/settings-app\n")

    assert workflow_config.load(repo).repository == "settings-owner/settings-app"

    _write(repo, {"repository": "named-owner/named-app"})
    assert workflow_config.load(repo).repository == "named-owner/named-app"


# What Bash reads from the runner settings: every form a script may use names it.
_SETTINGS = {
    "default with a variable": "repository=${SHIPLINE_REPOSITORY:-example-org/example-app}\n",
    "readonly": "readonly repository=example-org/example-app\n",
    "declare": "declare -r repository=example-org/example-app\n",
    "set twice": "repository=example-org/old-app\nrepository=example-org/example-app\n",
    "export": "export repository='example-org/example-app'  # the pool's\n",
}


def _settings(repo: Path, text: str) -> Path:
    path = repo / ".github/runner/settings.sh"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.mark.parametrize("settings", list(_SETTINGS), ids=list(_SETTINGS))
def test_the_reader_names_the_repository_bash_reads_from_the_runner_settings(
    tmp_path: Path, settings: str
) -> None:
    # A clone of a fork: origin is not the repository the runners work on.
    repo = _repository(tmp_path, "https://github.com/example-fork/example-app.git")
    path = _settings(repo, _SETTINGS[settings])
    sourced = subprocess.run(
        ["bash", "-c", 'source "$1"; printf %s "$repository"', "bash", str(path)],
        env=_GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert sourced == "example-org/example-app"

    done = subprocess.run(
        ["python3", str(_WORKFLOW / "workflow_config.py"), "shell", str(repo)],
        env={**_GIT_ENV, "SHIPLINE_REPOSITORY": "example-org/from-the-caller"},
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert "SHIPLINE_REPOSITORY=example-org/example-app\n" in done.stdout


@pytest.mark.parametrize(
    "text",
    [
        # Names it, but Bash reads nothing.
        "repository=$(exit 3)\n",
        "repository=\"$WORKFLOW_SECRET\"\n",
        # Stops Bash before it reads one.
        "exit 4\nrepository=example-org/example-app\n",
        # Never ends.
        "while :; do :; done\nrepository=example-org/example-app\n",
    ],
    ids=["empty", "from the caller", "fails", "never ends"],
)
def test_runner_settings_that_name_a_repository_bash_cannot_read_are_refused(
    tmp_path: Path, text: str
) -> None:
    repo = _repository(tmp_path)
    _settings(repo, text)
    os.environ["WORKFLOW_SECRET"] = "example-org/from-the-caller"
    try:
        with pytest.raises(workflow_config.ConfigError, match=r"\.github/runner/settings\.sh"):
            workflow_config.load(repo)
    finally:
        del os.environ["WORKFLOW_SECRET"]


@pytest.mark.parametrize(
    "settings,origin,named",
    [
        ("repository=no-slash\n", None, r"^\.github/runner/settings\.sh: repository"),
        (None, "https://github.com/example-owner/..", r"^origin: repository"),
    ],
    ids=["runner settings", "origin"],
)
def test_a_repository_that_is_not_owner_name_is_refused_where_it_was_read(
    tmp_path: Path, settings: str | None, origin: str | None, named: str
) -> None:
    repo = _repository(tmp_path, origin)
    if settings is not None:
        _settings(repo, settings)

    with pytest.raises(workflow_config.ConfigError, match=named):
        workflow_config.load(repo)


def test_runner_settings_that_name_no_repository_leave_it_to_origin(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _settings(repo, "# Only the pool's own settings.\nrunner_count=2\n")

    assert workflow_config.load(repo).repository == "example-owner/example-app"


@pytest.mark.parametrize("repository", ["example-owner/.github", "example-owner/example.app"])
def test_a_repository_name_with_a_dot_is_read(tmp_path: Path, repository: str) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"repository": repository})

    assert workflow_config.load(repo).repository == repository


@pytest.mark.parametrize("folder", ["state", ".local/workflow", "a/b/c"])
def test_a_state_folder_of_any_depth_leads_back_to_its_checkout(
    tmp_path: Path, folder: str
) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"state_folder": folder})
    config = workflow_config.load(repo)

    assert config.state() == repo / folder
    assert config.checkout_of(config.state()) == repo
    worktree = repo / ".claude/worktrees/ticket-7"
    assert config.checkout_of(config.state(worktree)) == worktree


def test_a_worktree_reads_the_file_of_the_main_checkout(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"state_folder": ".shipline/state"})
    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "--quiet", "--detach", str(worktree))
    # A copy in the worktree, as on an old branch, is not what counts.
    _write(worktree, {"state_folder": ".elsewhere"})

    assert workflow_config.main_checkout(worktree) == repo
    assert workflow_config.load(worktree).state_folder == ".shipline/state"


@pytest.mark.parametrize(
    "text,named",
    [
        ("{", "not JSON"),
        ("[]", "an object"),
        ('{"repository": 7}', "repository"),
        ('{"repository": "no-slash"}', "repository"),
        # `repos/../..` would leave the repository's own API.
        ('{"repository": "../.."}', "repository"),
        ('{"repository": "example-owner/.."}', "repository"),
        ('{"repository": "./."}', "repository"),
        ('{"repository": "../example-app"}', "repository"),
        ('{"checks": {"ci_result": ""}}', "checks.ci_result"),
        ('{"checks": "CI result"}', "checks"),
        ('{"commands": {"test": ""}}', "commands.test"),
        ('{"commands": {"test": ["pytest"]}}', "commands.test"),
        ('{"commands": {"browser": ""}}', "commands.browser"),
        ('{"merge": {"scratch_prefix": ""}}', "merge.scratch_prefix"),
        ('{"browser": {"sources": ["src"]}}', "browser.specs"),
        ('{"browser": {"specs": ["e2e"], "sources": ["src"], "specs_root": "e2e"}}', "browser.specs_root"),
        ('{"browser": {"specs": ["e2e"], "sources": ["src"], "router": "src/"}}', "browser.router"),
        ('{"browser": {"specs": ["e2e"], "sources": ["src"], "routes": {"settings": "src/Settings.tsx"}}}', "browser.routes"),
        ('{"browser": {"specs": ["e2e"], "sources": ["src"], "pages": {"/design/*.html": "design/buttons.html"}}}', "browser.pages"),
        ('{"browser": {"specs": ["e2e"], "sources": ["src"], "aliases": {"@ app/": "src/"}}}', "browser.aliases"),
        ('{"browser": {"specs": ["e2e"], "sources": ["src"], "texts": {"files": "locales/{namespace}.json", "calls": ["t("]}}}', "browser.texts.calls"),
        ('{"browser": {"specs": ["e2e"], "sources": ["src"], "texts": {"files": "locales/{namespace}.json", "calls": ["t"], "default": "a\\\\b"}}}', "browser.texts.default"),
        ('{"browser": {"specs": ["e2e"], "sources": ["src"], "server": {"paths": ["api"], "command": "tools/x \\"open"}}}', "browser.server.command"),
        ('{"runner": {"labels": "home"}}', "runner.labels"),
        ('{"state_folder": "/var/workflow"}', "state_folder"),
        ('{"state_folder": "../workflow"}', "state_folder"),
        ('{"parity": {"workflow_tests": "/srv/tests"}}', "parity.workflow_tests"),
        ('{"parity": {"runner_tests": "../tests"}}', "parity.runner_tests"),
        ('{"parity": {"known": "/srv/known.txt"}}', "parity.known"),
        ('{"repositry": "example-owner/example-app"}', "repositry"),
        ('{"checks": {"ci_results": "CI result"}}', "checks.ci_results"),
        ('{"hunts": {"areas": [{"name": "phone"}]}}', "hunts.areas"),
        ('{"hunts": {"areas": {"Phone": ["/calls"]}}}', "hunts.areas"),
        ('{"hunts": {"areas": {"phone app": ["/calls"]}}}', "hunts.areas"),
        ('{"hunts": {"areas": {"phone": []}}}', "hunts.areas.phone"),
        ('{"hunts": {"areas": {"phone": "/calls"}}}', "hunts.areas.phone"),
        ('{"hunts": {"areas": {"phone": ["calls"]}}}', "hunts.areas.phone"),
        ('{"hunts": {"areas": {"phone": ["/calls, /contacts"]}}}', "hunts.areas.phone"),
        ('{"hunts": {"areas": {"phone": ["/calls\\"$(touch nope)"]}}}', "hunts.areas.phone"),
        ('{"hunts": {"areas": {"phone": ["/calls`id`"]}}}', "hunts.areas.phone"),
        ('{"hunts": {"plans": "/docs/hunt-plans.md"}}', "hunts.plans"),
        ('{"hunts": {"plans": "../hunt-plans.md"}}', "hunts.plans"),
        ('{"hunts": {"plans": "docs/hunt plans.md"}}', "hunts.plans"),
        ('{"hunts": {"plans": "docs/$HOME.md"}}', "hunts.plans"),
        ('{"hunts": {"plan": "docs/hunt-plans.md"}}', "hunts.plan"),
        ('{"answer_for_owner_after_minutes": "15"}', "answer_for_owner_after_minutes"),
        ('{"answer_for_owner_after_minutes": -1}', "answer_for_owner_after_minutes"),
        ('{"answer_for_owner_after_minutes": 1.5}', "answer_for_owner_after_minutes"),
        ('{"answer_for_owner_after_minutes": true}', "answer_for_owner_after_minutes"),
        # Bash would wrap a number this large.
        ('{"answer_for_owner_after_minutes": 2000000000000000000}', "answer_for_owner_after_minutes"),
        ('{"answer_for_owner_after_minutes": 1441}', "answer_for_owner_after_minutes"),
        ('{"cloud_wake_after_minutes": "30"}', "cloud_wake_after_minutes"),
        ('{"cloud_wake_after_minutes": -1}', "cloud_wake_after_minutes"),
        ('{"cloud_wake_after_minutes": 1.5}', "cloud_wake_after_minutes"),
        ('{"cloud_wake_after_minutes": true}', "cloud_wake_after_minutes"),
        ('{"cloud_sessions": "20"}', "cloud_sessions"),
        ('{"cloud_sessions": -1}', "cloud_sessions"),
        ('{"cloud_sessions": 1.5}', "cloud_sessions"),
        ('{"cloud_sessions": true}', "cloud_sessions"),
        ('{"cloud_sessions": 1001}', "cloud_sessions"),
        ('{"codex_workers": "8"}', "codex_workers"),
        ('{"codex_workers": -1}', "codex_workers"),
        ('{"codex_workers": false}', "codex_workers"),
        ('{"codex_workers": 1001}', "codex_workers"),
        ('{"cloud_starts_per_tick": "6"}', "cloud_starts_per_tick"),
        ('{"cloud_starts_per_tick": -1}', "cloud_starts_per_tick"),
        ('{"cloud_starts_per_tick": true}', "cloud_starts_per_tick"),
        ('{"cloud_starts_per_tick": 1001}', "cloud_starts_per_tick"),
        ('{"merge_fast_lane": "no"}', "merge_fast_lane"),
        ('{"merge_fast_lane": 0}', "merge_fast_lane"),
        ('{"merge_fast_lane": null}', "merge_fast_lane"),
        ('{"merge_window": 0}', "merge_window"),
        ('{"merge_window": "4"}', "merge_window"),
        ('{"merge_window": 1.5}', "merge_window"),
        ('{"merge_window": true}', "merge_window"),
        ('{"tight_percent": "85"}', "tight_percent"),
        ('{"tight_percent": -1}', "tight_percent"),
        ('{"tight_percent": 85.5}', "tight_percent"),
        ('{"tight_percent": true}', "tight_percent"),
        ('{"tight_percent": 101}', "tight_percent"),
        ('{"weekly_tight_percent": 101}', "weekly_tight_percent"),
        ('{"weekly_tight_percent": false}', "weekly_tight_percent"),
    ],
)
def test_a_file_that_cannot_be_read_is_refused_by_name(
    tmp_path: Path, text: str, named: str
) -> None:
    repo = _repository(tmp_path)
    _write(repo, text)

    with pytest.raises(workflow_config.ConfigError, match=f"shipline.json.*{named}"):
        workflow_config.load(repo)
    done = subprocess.run(
        ["python3", str(_WORKFLOW / "workflow_config.py"), "shell", str(repo)],
        env=_GIT_ENV,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1
    assert done.stdout == ""
    assert "shipline.json" in done.stderr and named in done.stderr


@pytest.mark.parametrize(
    "origin", [None, "/srv/git/example-app.git", "https://git.example.com/example-owner/app.git"]
)
def test_no_repository_on_github_anywhere_is_refused(tmp_path: Path, origin: str | None) -> None:
    repo = _repository(tmp_path, origin=origin)

    config = workflow_config.load(repo)

    # What needs no repository is still read.
    assert config.state_folder == ".local/workflow"
    with pytest.raises(workflow_config.ConfigError, match="cannot tell which repository"):
        config.repository


@pytest.mark.parametrize("minutes", [0, 15, 90, 1440])
def test_the_wait_before_answering_for_the_owner_is_read_and_reaches_bash(
    tmp_path: Path, minutes: int
) -> None:
    """0 turns the answers off; Bash reads the number as it is."""
    repo = _repository(tmp_path)
    _write(repo, {"answer_for_owner_after_minutes": minutes})

    assert workflow_config.load(repo).answer_for_owner_after_minutes == minutes
    assert _shell(repo, 'printf "%s" "$SHIPLINE_ANSWER_FOR_OWNER_AFTER_MINUTES"') == str(minutes)


_ODD = {
    "repository": "odd-owner/odd-app",
    "state_folder": "state with space/$HOME",
    "worktree_setup": "tools/set up 'it'",
    "checks": {"ci_result": 'Build "result" $(touch nope)'},
    "labels": {"priority": {"blocker": "p0: `now`"}},
    "runner": {
        "labels": ["home one", "home-two"],
        "prefix": "odd-app",
        "image_build": "tools/build 'image' $(touch built)",
    },
}


def _shell(repo: Path, script: str) -> str:
    """What a Bash script sees after it reads the values once."""
    done = subprocess.run(
        [
            "bash",
            "-c",
            'config=$(python3 "$1" shell "$2") || exit 1; eval "$config"; ' + script,
            "bash",
            str(_WORKFLOW / "workflow_config.py"),
            str(repo),
        ],
        cwd=repo,
        env=_GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def test_bash_reads_every_value_once_quoted_for_eval(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, _ODD)

    printed = _shell(
        repo,
        'printf "%s\\n" "$SHIPLINE_REPOSITORY" "$SHIPLINE_STATE_FOLDER" '
        '"$SHIPLINE_WORKTREE_SETUP" "$SHIPLINE_CI_RESULT" "$SHIPLINE_CI_PLAN" '
        '"$SHIPLINE_E2E_PLAN" "$SHIPLINE_IMAGES" "$SHIPLINE_LABEL_WORKFLOW" '
        '"$SHIPLINE_LABEL_AUDITED" "$SHIPLINE_PRIORITY_BLOCKER" "$SHIPLINE_PRIORITY_HIGH" '
        '"$SHIPLINE_PRIORITY_MEDIUM" "$SHIPLINE_PRIORITY_LOW" "${#SHIPLINE_RUNNER_LABELS[@]}" '
        '"${SHIPLINE_RUNNER_LABELS[@]}" "$SHIPLINE_RUNNER_PREFIX" "$SHIPLINE_RUNNER_IMAGE_BUILD"',
    )

    assert printed.splitlines() == [
        "odd-owner/odd-app",
        "state with space/$HOME",
        "tools/set up 'it'",
        'Build "result" $(touch nope)',
        "CI: what to run",
        "E2E: what to run",
        "Docker images",
        "workflow",
        "audited",
        "p0: `now`",
        "priority: high",
        "priority: medium",
        "priority: low",
        "2",
        "home one",
        "home-two",
        "odd-app",
        "tools/build 'image' $(touch built)",
    ]
    assert not (repo / "nope").exists()
    assert not (repo / "built").exists()


def test_sh_reads_every_value_once_whatever_lines_a_value_holds(tmp_path: Path) -> None:
    """`workflow_config.py sh` is the same for a plain sh (dash): no array, and a value of many
    lines, or one that holds what looks like another assignment, stays one value."""
    repo = _repository(tmp_path)
    _write(
        repo,
        {
            "annotations": {"web_suite": "x\nSHIPLINE_REPOSITORY=$(touch injected) #\ny"},
            "runner": {
                "prefix": "example-app",
                "image_build": "set -e\ndocker build .\ndocker build vm",
                "labels": ["home one", "home-two"],
            },
        },
    )

    done = subprocess.run(
        [
            "sh",
            "-c",
            'config=$(python3 "$1" sh "$2") || exit 1; eval "$config"; '
            'printf "%s\\n" "$SHIPLINE_REPOSITORY" "$SHIPLINE_RUNNER_IMAGE_BUILD" '
            '"$SHIPLINE_RUNNER_LABELS" "$SHIPLINE_REPO"',
            "sh",
            str(_WORKFLOW / "workflow_config.py"),
            str(repo),
        ],
        cwd=repo,
        env=_GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    )

    assert done.stdout.splitlines() == [
        "example-owner/example-app",
        "set -e",
        "docker build .",
        "docker build vm",
        "'home one' home-two",
        str(repo),
    ]
    assert not (repo / "injected").exists()


def test_bash_without_a_file_reads_the_defaults(tmp_path: Path) -> None:
    repo = _repository(tmp_path)

    printed = _shell(
        repo,
        'printf "%s\\n" "$SHIPLINE_REPOSITORY" "$SHIPLINE_STATE_FOLDER" "$SHIPLINE_CI_RESULT" '
        '"${#SHIPLINE_RUNNER_LABELS[@]}" "$SHIPLINE_CONFIG" '
        '"${SHIPLINE_RUNNER_PREFIX-unset}" "${SHIPLINE_RUNNER_IMAGE_BUILD-unset}"',
    )

    assert printed.splitlines() == [
        "example-owner/example-app",
        ".local/workflow",
        "CI result",
        "0",
        "",
        "",
        "",
    ]


def test_the_hunt_areas_and_plans_are_read_by_python_and_bash(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    areas = {"phone": ["/calls", "/contacts/[id]"], "billing": ["/invoices"]}
    _write(repo, {"hunts": {"areas": areas, "plans": "docs/hunt-plans.md"}})

    config = workflow_config.load(repo)
    printed = _shell(
        repo,
        'printf "%s\\n" "${#SHIPLINE_HUNT_AREAS[@]}" "${SHIPLINE_HUNT_AREAS[@]}" '
        '"${SHIPLINE_HUNT_SCREENS[@]}" "$SHIPLINE_HUNT_PLANS"',
    )

    assert config.hunts.areas == {"phone": ("/calls", "/contacts/[id]"), "billing": ("/invoices",)}
    assert config.hunts.plans == "docs/hunt-plans.md"
    assert printed.splitlines() == [
        "2",
        "phone",
        "billing",
        "/calls, /contacts/[id]",
        "/invoices",
        "docs/hunt-plans.md",
    ]


def test_bash_reads_no_hunt_areas_and_no_plans_by_default(tmp_path: Path) -> None:
    repo = _repository(tmp_path)

    printed = _shell(repo, 'printf "%s|" "${#SHIPLINE_HUNT_AREAS[@]}" "$SHIPLINE_HUNT_PLANS"')

    assert printed == "0||"


def _jq(config: str | None, labels: list[str], program: str = "priority_name") -> str:
    env = {**_GIT_ENV}
    if config is not None:
        env["SHIPLINE_CONFIG_JSON"] = config
    done = subprocess.run(
        ["jq", "-r", "-L", str(_WORKFLOW), f'include "priority"; {program}'],
        input=json.dumps({"labels": [{"name": name} for name in labels]}),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


@pytest.mark.parametrize(
    "config", [None, "", "{}", '{"labels": {}}', '{"labels": {"priority": {}}}']
)
def test_jq_falls_back_to_the_default_labels(config: str | None) -> None:
    assert _jq(config, ["priority: blocker"]) == "blocker"
    assert _jq(config, ["priority: low"]) == "low"
    assert _jq(config, []) == "medium"
    assert _jq(config, ["workflow"], "workflow_label") == "workflow"


def test_bash_and_jq_read_the_same_labels(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(
        repo,
        {"labels": {"workflow": "shipline", "priority": {"blocker": "p0", "low": "p3"}}},
    )
    config = _shell(repo, 'printf "%s" "$SHIPLINE_CONFIG_JSON"')

    assert _jq(config, ["p0"]) == "blocker"
    assert _jq(config, ["p3", "priority: high"]) == "high"
    assert _jq(config, ["p3"]) == "low"
    # A default name the file replaced is no priority any more.
    assert _jq(config, ["priority: blocker"]) == "medium"
    assert _jq(config, [], "workflow_label") == "shipline"
    assert _shell(repo, 'printf "%s" "$SHIPLINE_LABEL_WORKFLOW"') == "shipline"


# Answers the merge gate's reads of the Actions API for one repository and its workflow files,
# and leaves everything else to the harness's stand-in: a read of any other repository or file
# finds no runs, and main's health is then unknown.
_ACTIONS_GH = r"""#!/usr/bin/env python3
import json, os, re, sys
args = sys.argv[1:]
api = "repos/@REPOSITORY@/actions/"
path = next((arg for arg in args if arg.startswith("repos/")), "")
if args[:1] == ["api"] and path.startswith(api):
    with open("@STATE@/calls.log", "a") as log:
        log.write("gh " + " ".join(args) + "\n")
    head = open("@STATE@/main-head").read().strip()
    found = re.match(r"actions/workflows/([^/]+)/runs[?](.*)", path[len("repos/@REPOSITORY@/"):])
    if found and found[1] == "@CI@" and f"head_sha={head}" in found[2]:
        print(json.dumps({"workflow_runs": [{
            "id": 501, "head_sha": head, "head_branch": "main", "event": "push",
            "status": "completed", "conclusion": "failure", "run_attempt": 1,
            "updated_at": "2026-10-20T10:00:00Z", "path": ".github/workflows/@CI@"}]}))
    elif found or path.startswith(api + "runs?status="):
        print(json.dumps({"workflow_runs": []}))
    elif path.startswith(api + "runs/501/jobs"):
        print(json.dumps({"jobs": [
            {"id": 11, "name": "@CI_RESULT@", "status": "completed", "conclusion": "failure",
             "labels": ["ubuntu-latest"]}]}))
    else:
        sys.exit(f"gh: could not answer {' '.join(args)}")
    sys.exit(0)
os.execv("@HARNESS_GH@", ["gh", *args])
"""

_OTHER = {
    "repository": "example-owner/example-app",
    # One folder deep, where the default is two.
    "state_folder": ".shipline",
    "worktree_setup": "tools/prepare-worktree",
    "checks": {
        "ci_result": "Build result",
        "ci_plan": "Build: what to run",
        "e2e_plan": "Browser: what to run",
        "images": "Images",
    },
    "workflows": {"ci": "build.yml", "e2e": "browser.yml", "images": "container.yml"},
}


def _commit_on_main(workflow: Workflow, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = workflow.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)
    workflow.git("add", *files)
    workflow.git("commit", "--quiet", "-m", "chore: use shipline.json")
    workflow.git("push", "--quiet", "origin", "main")


def test_another_repository_state_folder_and_check_names_reach_the_gate_the_tick_and_session(
    workflow: Workflow,
) -> None:
    _commit_on_main(
        workflow,
        {
            "shipline.json": json.dumps(_OTHER),
            "tools/prepare-worktree": '#!/bin/bash\nexec worktree-setup "$@"\n',
        },
    )
    (workflow.state / "main-head").write_text(workflow.git("rev-parse", "main"))
    harness_gh = workflow.bin / "gh-harness"
    (workflow.bin / "gh").rename(harness_gh)
    replacements = {
        "@REPOSITORY@": _OTHER["repository"],
        "@CI@": "build.yml",
        "@CI_RESULT@": "Build result",
        "@HARNESS_GH@": str(harness_gh),
    }
    gh = _ACTIONS_GH
    for placeholder, value in replacements.items():
        gh = gh.replace(placeholder, value)
    workflow.fake("gh", gh)
    state = Path(_OTHER["state_folder"])

    # A draft that gets its worker.
    workflow.add_pull_request(8)
    # A ready pull request whose reviewer waits, idle, for checks that have now finished.
    workflow.add_worktree(7, draft=False)
    workflow.running("review-7")
    notes = workflow.worktree(7) / state
    notes.mkdir(parents=True)
    started = notes / "review-7.started"
    started.touch()
    os.utime(started, (1_790_000_000, 1_790_000_000))
    (notes / "review-7.idle").touch()
    head = workflow.git("rev-parse", "HEAD", cwd=workflow.worktree(7))
    box = "\n" + "─" * 40 + "\n> \n" + "─" * 40 + "\n"
    workflow.screen("● The checks are still running; I am waiting for them.\n" + box, "review-7")
    (workflow.state / "reviews-7.json").write_text(
        json.dumps(
            [
                {
                    "body": "<!-- workflow-review round=1 result=passed -->",
                    "commit_id": head,
                    "submitted_at": "2026-09-21T15:00:00Z",
                }
            ]
        )
    )
    (workflow.state / "rollup-7.json").write_text(
        json.dumps(
            [
                {"__typename": "CheckRun", "name": name, "status": "COMPLETED",
                 "conclusion": "SUCCESS"}
                for name in ("Build result", "Images: what to run", "E2E")
            ]
        )
    )  # fmt: skip

    done = workflow.run_script("tick")

    assert done.returncode == 0, done.stderr
    # The gate: main's health, from the named repository, workflow file and check.
    status = (workflow.repo / state / "main-status").read_text()
    assert status.startswith("main: red since 2026-10-20T10:00:00Z, Build result ("), status
    assert any(
        "repos/example-owner/example-app/actions/workflows/build.yml/runs?head_sha=" in call
        for call in workflow.calls("gh api")
    )
    # The tick: the reviewer's round read from the named repository, and the finished checks
    # by their names.
    assert "gh api --paginate repos/example-owner/example-app/pulls/7/reviews" in workflow.calls()
    assert len(workflow.calls("tmux review-7 send-keys -t =review-7: -l The checks on ")) == 1
    assert (workflow.repo / state / f"review-7.checks-nudged-{head}").exists()
    # `session`: the worker's worktree set up by the named command, its notes in the folder.
    assert workflow.is_running("ticket-8")
    assert (workflow.worktree(8) / state / "ticket-8.url").exists()
    assert any(
        call.startswith("worktree-setup ") and call.endswith(str(workflow.worktree(8)))
        for call in workflow.calls()
    )
    assert (workflow.repo / ".git" / "shipline-tick.lock").exists()
    # Nothing of the defaults: no other repository asked, no default state folder made.
    assert not [call for call in workflow.calls("gh") if "example-org" in call]
    for checkout in (workflow.repo, workflow.worktree(7), workflow.worktree(8)):
        assert not (checkout / ".local" / "workflow").exists(), checkout


def _texts_sent_to_models(workflow: Workflow, high: str = "priority:+high") -> dict[str, str]:
    """The worker's sentence, the cloud worker's, the wake's message and the review prompt, as
    the scripts write them for Shipline's own repository: no runner settings, and `origin` is
    Shipline on GitHub."""
    (workflow.repo / ".github/runner/settings.sh").unlink()
    local = workflow.git("remote", "get-url", "origin")
    workflow.git("remote", "set-url", "origin", "https://github.com/NazmievBulat/Shipline.git")
    workflow.git("config", f"url.{local}.insteadOf", "https://github.com/NazmievBulat/Shipline.git")
    (workflow.repo / "AGENTS.md").write_text("Rules from main\n")
    workflow.git("add", "AGENTS.md")
    workflow.git("commit", "--quiet", "-m", "docs: main rules")
    workflow.git("push", "--quiet", "origin", "main")
    texts: dict[str, str] = {}

    workflow.add_pull_request(7)
    assert workflow.run_script("tick").returncode == 0
    texts["worker"] = (workflow.state / "args" / "ticket-7").read_text().splitlines()[-1]

    workflow.add_pull_request(8)
    done = workflow.run("start", "worker", "8", "cloud")
    assert done.returncode == 0, done.stderr
    texts["cloud"] = (workflow.state / "cloud-args").read_bytes().decode().split("\0")[-2]

    workflow.add_worktree(9, draft=False)
    workflow.fake("bwrap", '#!/bin/bash\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n')
    workflow.fake("codex", '#!/bin/bash\nprintf "%s" "${@: -1}" > "@STATE@/review-prompt"\n')
    done = workflow.run_script("review-panel", "9", "codex")
    assert done.returncode == 0, done.stderr
    texts["review"] = (workflow.state / "review-prompt").read_text()

    workflow.add_pull_request(12, draft=False, labels=("workflow", high))
    workflow.add_pull_request(13, labels=())
    workflow.orchestrator("idle")
    # What the tick's own wake looked at and told is forgotten: this wake tells it all again.
    for told in (workflow.root / "home/.local/state/workflow").glob("wake.*"):
        told.unlink()
    moment = "1791946800"  # 2026-10-13, 23:00 in New York: the night's check-in.
    done = workflow.run_script("wake", env={"WORKFLOW_NOW": moment, "TZ": "America/New_York"})
    assert done.returncode == 0, done.stderr
    texts["wake"] = workflow.sent()[-1].replace(str(workflow.root), "<root>")
    return texts


# The SHA-256 of each text as the scripts wrote it before they read `shipline.json`; the worker's
# and the cloud worker's since they ask for the `Owner only:` line of a question to the owner, and
# the cloud worker's since it is told never to end a turn to wait for an answer, and since it is
# told to check every three minutes with one GitHub call per check and to stop when its ticket
# moved to the machine after its launch, whose minute it is given.
_TEXTS_BEFORE = {
    "worker": "325cbf877af37ce9da33010ca5fadb43199e42a93e78235e72d234068a61438c",
    # Since it tells a cloud worker to push as one, so its push runs CI's tests.
    "cloud": "f38cafb53f152bf8ae0b837f67065c1bcbc784a34488d17488549fee1f20e764",
    "review": "ea932fce613e8e9c075daa884a2adee29b64ee5610f1fcd922f27aa6cd39c49a",
    "wake": "af21558438c99d72e165c8fb8ab4febdd80204e43f532a399697b4131441d080",
}


def test_with_the_defaults_the_texts_sent_to_models_are_as_before(workflow: Workflow) -> None:
    texts = _texts_sent_to_models(workflow)

    assert "Run the repository's setup command, scripts/setup-worktree, when" in texts["cloud"]
    assert texts["review"].startswith(
        "You are an independent reviewer of pull request 9 in NazmievBulat/Shipline."
    )
    assert "ready high 12" in texts["wake"]
    # The installed commit is an approved, variable addition; keep the original digest's
    # guard on every other word sent to a model.
    installed = workflow.git("rev-parse", "--short", "HEAD")
    field = f" shipline: {installed}."
    assert field in texts["wake"]
    texts["wake"] = texts["wake"].replace(field, "", 1)
    # So is the minute of a cloud session's launch, which the description's moved line is
    # compared with.
    launched = re.search(
        r"This session was launched at (\d{4}-\d\d-\d\d \d\d:\d\d) UTC\.", texts["cloud"]
    )
    assert launched
    assert texts["cloud"].count(launched[1]) == 2
    texts["cloud"] = texts["cloud"].replace(launched[1], "<launched>")
    hashes = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in texts.items()}
    assert hashes == _TEXTS_BEFORE


def test_the_texts_sent_to_models_take_the_named_values(workflow: Workflow) -> None:
    _commit_on_main(
        workflow,
        {
            "shipline.json": json.dumps(
                {
                    "repository": "example-owner/example-app",
                    "worktree_setup": "tools/prepare-worktree",
                    "labels": {"workflow": "workflow", "priority": {"high": "urgent"}},
                }
            )
        },
    )

    texts = _texts_sent_to_models(workflow, high="urgent")

    assert "Run the repository's setup command, tools/prepare-worktree, when" in texts["cloud"]
    assert texts["review"].startswith(
        "You are an independent reviewer of pull request 9 in example-owner/example-app."
    )
    assert "ready high 12" in texts["wake"]


_NAMED = {
    "state_folder": ".shipline/state",
    "labels": {"workflow": "shipline", "priority": {"high": "urgent"}},
}


@pytest.mark.parametrize("source", ["checkout", "home", "xdg", "explicit"])
def test_python_bash_node_and_jq_read_the_same_values(workflow: Workflow, source: str) -> None:
    if source == "checkout":
        _commit_on_main(workflow, {"shipline.json": json.dumps(_NAMED)})
    else:
        path = _installation(workflow, source)
        path.write_text(json.dumps(_NAMED))
    scripts = workflow.repo / "scripts/workflow"
    python = subprocess.run(
        [
            "python3",
            "-c",
            "import workflow_config, priority; config = workflow_config.current(); "
            "print(config.state_folder, config.labels.workflow, "
            "priority.of([{'name': 'urgent'}]), priority.of([{'name': 'priority: high'}]))",
        ],
        cwd=scripts,
        env=workflow.env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    bash = subprocess.run(
        [
            "bash",
            "-c",
            'eval "$(python3 workflow_config.py shell)"; export SHIPLINE_CONFIG_JSON; '
            'echo "$SHIPLINE_STATE_FOLDER" "$SHIPLINE_LABEL_WORKFLOW"; '
            "for name in urgent 'priority: high'; do "
            '  jq -nr -L . --arg name "$name" '
            "    'include \"priority\"; {labels: [{name: $name}]} | priority_name'; "
            "done; jq -nr -L . 'include \"priority\"; workflow_label'",
        ],
        cwd=scripts,
        env=workflow.env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()

    assert python == [".shipline/state", "shipline", "high", "medium"]
    assert bash == [".shipline/state", "shipline", "high", "medium", "shipline"]

    # Node: the bridge reads the turn Bash's `notify` wrote, both in the named state folder.
    workflow.add_worktree(7)
    notes = workflow.worktree(7) / ".shipline/state"
    notes.mkdir(parents=True)
    (notes / "ticket-7.codex").touch()
    workflow.running("ticket-7")
    workflow.running("codex-7")
    payload = {"type": "agent-turn-complete", "last-assistant-message": "Type 1.", "turn-id": "1"}
    done = workflow.run_script(
        "notify",
        "codex",
        json.dumps(payload),
        env={"WORKFLOW_SESSION": "ticket-7", "WORKFLOW_CODEX_BRIDGE": "1"},
    )
    assert done.returncode == 0, done.stderr
    assert (notes / "ticket-7.codex-turn.json").exists()
    bridge = subprocess.Popen(
        ["node", str(scripts / "codex-bridge.mjs"), str(workflow.worktree(7)), "ticket-7"],
        env=workflow.env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "await_turn"}}  # fmt: skip
        answer, _ = bridge.communicate(json.dumps(request) + "\n", timeout=10)
    finally:
        bridge.kill()
    assert json.loads(answer.splitlines()[0])["result"]["content"][0]["text"] == "Type 1."
    assert not (workflow.worktree(7) / ".local").exists()


def test_the_named_labels_are_what_the_tick_starts_by_and_install_timer_creates(
    workflow: Workflow,
) -> None:
    install_shipline(workflow)
    _commit_on_main(
        workflow,
        {"shipline.json": json.dumps({"labels": {"workflow": "shipline", "audited": "checked"}})},
    )
    workflow.add_pull_request(7, labels=("shipline",))
    workflow.add_pull_request(8, labels=("workflow",))

    done = workflow.run_script("tick")

    assert workflow.is_running("ticket-7"), done.stderr
    assert not workflow.is_running("ticket-8")

    done = workflow.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    assert (workflow.state / "labels").read_text().split() == ["shipline", "checked"]


def test_the_identity_folder_and_repository_of_the_runners_come_from_the_file(
    workflow: Workflow,
) -> None:
    scripts = workflow.repo / "scripts/workflow"

    def folder() -> str:
        return subprocess.run(
            ["python3", "-c", "import github_identity; print(github_identity.folder())"],
            cwd=scripts,
            env=workflow.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def install(*repository: str) -> str:
        token = workflow.root / "token"
        token.write_text("github_pat_EXAMPLE\n")
        subprocess.run(
            ["python3", "github_identity.py", "install", *repository, "--token", str(token)],
            cwd=scripts,
            env=workflow.env,
            capture_output=True,
            text=True,
            check=False,
        )
        # The stand-in cannot answer the first check of the new identity; it names the repository.
        return workflow.calls("gh api repos/")[-1]

    assert folder() == str(workflow.root / "home/.config/shipline-runner")
    # The runner settings' repository, as the harness holds them.
    assert install().startswith("gh api repos/example-org/example-app/")

    _commit_on_main(
        workflow,
        {
            "shipline.json": json.dumps(
                {
                    "repository": "example-owner/example-app",
                    "runner": {"identity_folder": "~/.config/example-app-runner"},
                }
            )
        },
    )

    assert folder() == str(workflow.root / "home/.config/example-app-runner")
    assert install().startswith("gh api repos/example-owner/example-app/")
    flagged = install("--repository", "flag-owner/flag-app")
    assert flagged.startswith("gh api repos/flag-owner/flag-app/")


_GATE_READS = """
import json, subprocess, sys, types
sys.path.insert(0, "scripts/workflow")
# A repository's proof helper, so the gate words a squash's proof.
sys.modules["run_proof"] = types.SimpleNamespace(
    RECEIPT="Workflow-Proof: ", WHOLE="whole", passed_jobs=lambda parts: {"CI: web"}
)
import merge_gate as g

head, tree = "1" * 40, "2" * 40
names = json.loads(sys.argv[1])
g.api = lambda path, key=None, **given: [
    {"title": names["merge_tested"], "message": head},
    {"title": names["server_tests"], "message": "whole"},
    {"title": names["web_suite"], "message": "whole"},
    {"title": names["files_tested"], "message": tree},
    {"title": names["browser_suite"], "message": "whole"},
]
run = {"id": 5, "status": "completed", "conclusion": "success", "run_attempt": 1}
done = {"status": "completed", "conclusion": "success", "labels": []}
ci = [
    {"id": 1, "name": names["ci_plan"], **done},
    {"id": 2, "name": names["ci_result"], **done},
    {"id": 3, "name": g.CONFIG.checks.server_tests, **done},
    {"id": 8, "name": "CI: web", **done},
]
e2e = [{"id": 4, "name": names["e2e_plan"], **done}, {"id": 6, "name": "playwright", **done}]
failed = [{"id": 7, "name": "CI: lint", "status": "completed", "conclusion": "failure",
           "labels": ["self-hosted", "example-app-home"]}]
try:
    images = g.images_needed("HEAD", "HEAD~1", [], workflow_ref="HEAD")
except g.Refused:
    images = None
print(json.dumps({
    "every server test": g.whole_server_tests(run, ci, head),
    "fewer server tests": g.server_tests_selected(ci),
    "whole browser suite": g.whole_suite(run, e2e, tree),
    "whole web suite": '"CI: web"' in g.squash_proof(head, tree, {"ci": (run, ci)}),
    "images by their workflow": images,
    "re-run at home": g._rerunnable(run, failed, first=True),
}))
"""

_IMAGES_WORKFLOW = """name: Images
on:
  pull_request:
    paths:
      - "docker/**"
  push:
    branches: [main]
"""


def _gate_reads(workflow: Workflow, names: dict[str, str]) -> dict[str, bool | None]:
    done = subprocess.run(
        ["python3", "-B", "-c", _GATE_READS, json.dumps(names)],
        cwd=workflow.repo,
        env=workflow.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_the_gate_reads_the_named_checks_titles_workflow_files_and_runner_labels(
    workflow: Workflow,
) -> None:
    default = {**_DEFAULTS["checks"], **_DEFAULTS["annotations"]}
    named = {
        "merge_tested": "Merge built",
        "files_tested": "Tree tested",
        "server_tests": "Server suite",
        "web_suite": "Web unit suite",
        "browser_suite": "Browser specs",
        "ci_result": "Build result",
        "ci_plan": "Build: what to run",
        "e2e_plan": "Browser: what to run",
        "images": "Images",
        "prefix_only": [],
    }
    proven = {
        "every server test": True,
        "fewer server tests": False,
        "whole browser suite": True,
        "whole web suite": True,
        "images by their workflow": True,
        "re-run at home": True,
    }
    # A change under docker/ that the image workflow's path filter names.
    _commit_on_main(
        workflow,
        {".github/workflows/images.yml": _IMAGES_WORKFLOW, "docker/app/Dockerfile": "FROM x\n"},
    )
    # The harness's repository names its home runners and nothing else: the defaults count.
    assert _gate_reads(workflow, default) == proven

    # The same workflow as container.yml, with every name of the file, in one commit.
    workflow.git("rm", "--quiet", ".github/workflows/images.yml")
    _commit_on_main(
        workflow,
        {
            ".github/workflows/container.yml": _IMAGES_WORKFLOW,
            "docker/app/Dockerfile": "FROM y\n",
            "shipline.json": json.dumps(
                {
                    "annotations": {key: named[key] for key in _DEFAULTS["annotations"]},
                    "checks": {key: named[key] for key in _DEFAULTS["checks"] if key in named},
                    "workflows": {"images": "container.yml"},
                    "runner": {"labels": ["example-app-elsewhere"]},
                }
            ),
        },
    )

    assert _gate_reads(workflow, named) == {**proven, "re-run at home": False}
    unproven = {
        "every server test": False,
        "fewer server tests": True,
        "whole browser suite": False,
        "whole web suite": False,
        "images by their workflow": True,
        "re-run at home": False,
    }
    # The default titles, on checks of the named names: nothing is proven by them.
    checks = {key: named[key] for key in ("ci_plan", "e2e_plan", "ci_result")}
    assert _gate_reads(workflow, {**default, **checks}) == unproven


def test_the_scratch_prefix_reaches_the_gate_and_the_figures_of_its_runs(
    workflow: Workflow,
) -> None:
    _commit_on_main(
        workflow, {"shipline.json": json.dumps({"merge": {"scratch_prefix": "shipline/prefix-"}})}
    )
    done = subprocess.run(
        [
            "python3",
            "-B",
            "-c",
            'import sys; sys.path.insert(0, "scripts/workflow"); import merge_gate as g; '
            "print(g.SCRATCH_PREFIX)",
        ],
        cwd=workflow.repo,
        env=workflow.env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.stdout == "shipline/prefix-\n", done.stderr
    # Every other script that tells the gate's runs apart reads it from the file, not as text.
    for path in sorted(_WORKFLOW.iterdir()):
        if path.is_file() and path.suffix != ".md" and path.name != "workflow_config.py":
            assert "merge-batch" not in path.read_text(errors="replace"), path.name


def test_without_a_repository_only_what_needs_one_stops(workflow: Workflow) -> None:
    # The harness's origin is a folder: with no runner settings, nothing names the repository.
    (workflow.repo / ".github/runner/settings.sh").unlink()
    scripts = workflow.repo / "scripts/workflow"
    shell = subprocess.run(
        ["python3", str(scripts / "workflow_config.py"), "shell"],
        cwd=workflow.repo,
        env=workflow.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert shell.returncode == 0, shell.stderr
    assert "SHIPLINE_REPOSITORY=''\n" in shell.stdout
    assert "SHIPLINE_STATE_FOLDER=.local/workflow\n" in shell.stdout

    listed = workflow.run("list")
    assert listed.returncode == 0, listed.stderr

    tick = workflow.run_script("tick")
    assert tick.returncode == 1
    assert "cannot tell which repository" in tick.stderr


@pytest.mark.parametrize("file", ["valid", "refused"])
def test_the_codex_gh_takes_no_value_from_its_callers_environment(
    workflow: Workflow, file: str
) -> None:
    if file == "refused":
        _commit_on_main(workflow, {"shipline.json": '{"repositry": "example-owner/example-app"}'})
    body = workflow.root / "body.md"
    body.write_text("rewritten\n")

    def codex_gh(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(workflow.repo / "scripts/workflow/codex-bin/gh"), *args],
            cwd=workflow.repo,
            env={
                **workflow.env,
                "WORKFLOW_SESSION": "ticket-7",
                "WORKFLOW_GH": str(workflow.bin / "gh"),
                **env,
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    # `workflow` would start the ticket, and another repository's pull request 7 is not this
    # worker's, whatever the caller's environment says.
    label = codex_gh(
        "pr", "create", "--draft", "--label", "workflow", "--title", "t", "--body", "b",
        SHIPLINE_PRIORITY_MEDIUM="workflow",
        SHIPLINE_PRIORITY_HIGH="workflow",
    )
    other = codex_gh(
        "api", "-X", "PATCH", "repos/example-owner/other-app/pulls/7", "-F", f"body=@{body}",
        SHIPLINE_REPOSITORY="example-owner/other-app",
    )

    for done in (label, other):
        assert done.returncode == 1
        assert "this command is refused" in done.stderr, done.stderr
    assert not workflow.calls("gh pr create")
    assert not workflow.calls("gh api")


@pytest.mark.parametrize("renamed", [False, True], ids=["same folder", "renamed folder"])
def test_a_second_tick_waits_for_the_first_across_a_change_of_the_state_folder(
    workflow: Workflow, renamed: bool
) -> None:
    # The lock is in the git common directory, which no configuration moves.
    common = Path(workflow.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    with (common / "shipline-tick.lock").open("w") as first_tick:
        fcntl.flock(first_tick, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if renamed:
            # The owner pulls a main that renames the state folder while the first tick runs.
            _commit_on_main(workflow, {"shipline.json": json.dumps({"state_folder": ".shipline"})})

        done = workflow.run_script("tick")

    assert done.returncode == 0, done.stderr
    assert "the tick before this one is still running" in done.stdout, done.stdout + done.stderr
    assert not workflow.calls("gh")


@pytest.mark.parametrize("minutes", [0, 5, 1440])
def test_the_prefix_queue_limit_is_configurable(tmp_path: Path, minutes: int) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"merge_train": {"queued_limit_minutes": minutes}})
    assert workflow_config.load(repo).merge_train.queued_limit_minutes == minutes


@pytest.mark.parametrize("minutes", [-1, 1441, True, 1.5, "20"])
def test_an_invalid_prefix_queue_limit_is_refused(tmp_path: Path, minutes: Any) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"merge_train": {"queued_limit_minutes": minutes}})
    with pytest.raises(workflow_config.ConfigError, match="merge_train.queued_limit_minutes"):
        workflow_config.load(repo)


def _installation(workflow: Workflow, source: str = "home") -> Path:
    """A config outside the repository, found without adding any repository file."""
    if source == "explicit":
        path = workflow.root / "installation" / "settings.json"
        workflow.env["SHIPLINE_CONFIG"] = str(path)
    else:
        base = Path(workflow.env["HOME"]) / ".config"
        if source == "xdg":
            base = workflow.root / "config"
            workflow.env["XDG_CONFIG_HOME"] = str(base)
        path = base / "shipline" / "example-org-example-app" / "shipline.json"
    path.parent.mkdir(parents=True)
    return path


def _read_installation(
    workflow: Workflow, form: str = "shell", cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", str(workflow.script.parent / "workflow_config.py"), form],
        cwd=cwd or workflow.repo,
        env=workflow.env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize("source", ["home", "xdg", "explicit"])
@pytest.mark.parametrize("checkout_config", [False, True])
def test_installation_config_is_used_without_merging_the_checkout(
    workflow: Workflow, source: str, checkout_config: bool
) -> None:
    install_shipline(workflow)
    path = _installation(workflow, source)
    path.write_text(json.dumps({"state_folder": ".installation/state"}))
    checkout = workflow.repo / "shipline.json"
    if checkout_config:
        checkout.write_text(json.dumps({"labels": {"workflow": "checkout-only"}}))
    else:
        workflow.git("rm", "shipline.json")
        workflow.git("commit", "-m", "chore: no checkout configuration")
    worktree = workflow.add_worktree(7)
    for cwd in (workflow.repo, worktree):
        done = _read_installation(workflow, cwd=cwd)
        assert done.returncode == 0, done.stderr
        assert "SHIPLINE_STATE_FOLDER=.installation/state\n" in done.stdout
        assert "SHIPLINE_LABEL_WORKFLOW=workflow\n" in done.stdout
        assert f"SHIPLINE_CONFIG={path}\n" in done.stdout
        assert f"SHIPLINE_INSTALL_FOLDER={path.parent}\n" in done.stdout


@pytest.mark.parametrize("form", ["shell", "sh"])
def test_explicit_config_wins_and_is_exported_as_an_absolute_path(
    workflow: Workflow, form: str
) -> None:
    home = _installation(workflow)
    home.write_text('{"state_folder": ".home"}')
    explicit = workflow.root / "selected.json"
    explicit.write_text('{"state_folder": ".selected"}')
    workflow.env["SHIPLINE_CONFIG"] = "../selected.json"
    done = subprocess.run(
        ["bash" if form == "shell" else "sh", "-c",
         'config=$(python3 "$1" "$2") || exit 1; eval "$config"; '
         'python3 "$1" "$2"', "config",
         str(workflow.script.parent / "workflow_config.py"), form],
        cwd=workflow.repo, env=workflow.env, capture_output=True, text=True, timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert "SHIPLINE_STATE_FOLDER=.selected\n" in done.stdout
    assert f"SHIPLINE_CONFIG={explicit}\n" in done.stdout


@pytest.mark.parametrize("source", ["home", "explicit"])
@pytest.mark.parametrize("kind", ["missing", "json", "encoding", "key", "directory", "link"])
def test_bad_installation_files_are_refused_with_the_selected_path(
    workflow: Workflow, source: str, kind: str
) -> None:
    path = _installation(workflow, source)
    if kind == "missing" and source == "home":
        # An absent optional installation falls through to the checkout.
        assert _read_installation(workflow).returncode == 0
        return
    if kind == "json":
        path.write_text("{")
    elif kind == "encoding":
        path.write_bytes(b"\xff")
    elif kind == "key":
        path.write_text('{"labels": {"unknown": "refuse"}}')
    elif kind == "directory":
        path.mkdir()
    elif kind == "link":
        path.symlink_to(path.parent / "absent.json")
    done = _read_installation(workflow)
    assert done.returncode == 1
    assert done.stdout == ""
    assert done.stderr.startswith(str(path)), done.stderr
    assert "Traceback" not in done.stderr


@pytest.mark.parametrize("qualified", [False, True])
@pytest.mark.parametrize("folder", [None, "programs", "absolute"])
def test_installation_programs_run_from_every_worktree(
    workflow: Workflow, qualified: bool, folder: str | None
) -> None:
    install_shipline(workflow)
    path = _installation(workflow)
    installed = path.parent if folder is None else path.parent / "programs"
    installed.mkdir(exist_ok=True)
    program = installed / "tools" / "check.py"
    program.parent.mkdir()
    program.write_text("import os, sys\nprint('installation', os.getcwd(), sys.argv[1:])\n")
    config = {"commands": {"pre_train_checks":
        "python3 " + ("@install/" if qualified else "") + "tools/check.py"}}
    if folder is not None:
        config["install_folder"] = str(installed) if folder == "absolute" else folder
    path.write_text(json.dumps(config))
    worktrees = [workflow.repo, workflow.add_worktree(7), workflow.add_worktree(8)]
    # Neither a program nor a config supplied by a worktree may win.
    for worktree in worktrees[1:]:
        (worktree / "tools").mkdir(exist_ok=True)
        (worktree / "tools/check.py").write_text("raise RuntimeError('worktree program')\n")
        (worktree / "shipline.json").write_text("{")
    for worktree in worktrees:
        done = workflow.shipline("pre-train-checks", "argument with space", cwd=worktree)
        assert done.returncode == 0, done.stderr
        assert done.stdout == f"installation {worktree} ['argument with space']\n"
    # The checkout wins an unqualified lookup; @install/ always keeps the installed program.
    program = workflow.repo / "tools/check.py"
    program.parent.mkdir(exist_ok=True)
    program.write_text("print('checkout')\n")
    done = workflow.shipline("pre-train-checks", cwd=worktrees[-1])
    assert done.returncode == 0, done.stderr
    assert done.stdout == (f"installation {worktrees[-1]} []\n" if qualified else "checkout\n")
    if qualified:
        (installed / "tools/check.py").unlink()
        done = workflow.shipline("pre-train-checks", cwd=worktrees[-1])
        assert done.returncode != 0
        assert done.stdout == ""


def test_install_only_command_without_an_installation_folder_is_refused(workflow: Workflow) -> None:
    (workflow.repo / "shipline.json").write_text(
        '{"commands": {"pre_train_checks": "python3 @install/tools/check.py"}}'
    )
    done = _read_installation(workflow)
    assert done.returncode == 1
    assert "@install/" in done.stderr and "install_folder" in done.stderr


@pytest.mark.parametrize("value", ["", 3, [], "   "])
def test_invalid_installation_folder_is_refused(workflow: Workflow, value: Any) -> None:
    path = _installation(workflow)
    path.write_text(json.dumps({"install_folder": value}))
    done = _read_installation(workflow)
    assert done.returncode == 1
    assert done.stderr.startswith(str(path)) and "install_folder" in done.stderr


def test_installation_config_reaches_tick_wake_gate_and_install(workflow: Workflow) -> None:
    install_shipline(workflow)
    path = _installation(workflow)
    path.write_text(json.dumps({"state_folder": ".installation/state",
                                "labels": {"workflow": "installed", "audited": "checked"}}))
    workflow.add_pull_request(7, labels=("installed",))
    done = workflow.shipline("tick")
    assert done.returncode == 0, done.stderr
    assert workflow.is_running("ticket-7")
    assert (workflow.worktree(7) / ".installation/state/ticket-7.url").exists()
    done = workflow.shipline("wake")
    assert done.returncode == 0, done.stderr
    gate = subprocess.run(
        ["python3", "-c", "import merge_gate; print(merge_gate.CONFIG.state_folder)"],
        cwd=workflow.script.parent,
        env={**workflow.env, "SHIPLINE_REPO": str(workflow.repo)},
        capture_output=True, text=True, timeout=30,
    )
    assert gate.returncode == 0, gate.stderr
    assert gate.stdout == ".installation/state\n"
    done = workflow.shipline("install-timer")
    assert done.returncode == 0, done.stderr
    assert (workflow.state / "labels").read_text().split() == ["installed", "checked"]


@pytest.mark.parametrize("source", ["explicit", "xdg"])
def test_installed_timers_and_hooks_keep_the_config_lookup(workflow: Workflow, source: str) -> None:
    install_shipline(workflow)
    path = _installation(workflow, source)
    path.write_text('{"state_folder": ".installation/state"}')
    for command in ("install-hooks", "install-timer", "install-flow-page-timer"):
        done = workflow.shipline(command)
        assert done.returncode == 0, done.stderr
    key = "SHIPLINE_CONFIG" if source == "explicit" else "XDG_CONFIG_HOME"
    value = str(path) if source == "explicit" else workflow.env[key]
    units = Path(workflow.env.get("XDG_CONFIG_HOME", str(Path(workflow.env["HOME"]) / ".config")))
    for name in ("shipline-tick-example-org-example-app", "flow-page"):
        service = (units / "systemd/user" / f"{name}.service").read_text()
        assert f'Environment="{key}={value}"' in service.splitlines()
    settings = json.loads((Path(workflow.env["HOME"]) / ".claude/settings.json").read_text())
    command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
    # One set of hooks serves every repository: the lookup comes with the session, which the
    # tick starts with the one of its timer.
    assert command.startswith("bash ")
    worktree = workflow.add_worktree(7)
    clean = {k: v for k, v in workflow.env.items() if k not in ("SHIPLINE_CONFIG", "XDG_CONFIG_HOME")}
    clean |= {key: value, "SHIPLINE_REPO": str(workflow.repo)}
    # Observe the config reached by the hook, even though hooks suppress consumer errors.
    (workflow.script.parent / "notify").write_text(
        'config=$(python3 "$(dirname "$0")/workflow_config.py" shell) || exit 1; '
        'eval "$config"; printf %s "$SHIPLINE_STATE_FOLDER"\n'
    )
    done = subprocess.run(["bash", "-c", command], cwd=worktree, env=clean,
                          input="{}", capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert done.stdout == ".installation/state"
    # Reinstalling updates the same hook, rather than adding a second one.
    assert workflow.shipline("install-hooks").returncode == 0
    again = json.loads((Path(workflow.env["HOME"]) / ".claude/settings.json").read_text())
    assert again == settings
    assert workflow.shipline("uninstall").returncode == 0
    remaining = json.loads((Path(workflow.env["HOME"]) / ".claude/settings.json").read_text())
    assert not remaining.get("hooks")


def test_discovered_checkout_config_does_not_become_an_installation_in_a_child(
    workflow: Workflow,
) -> None:
    workflow.env["SHIPLINE_CONFIG"] = ""
    done = subprocess.run(
        ["sh", "-c", 'config=$(python3 "$1" sh) || exit 1; eval "$config"; '
         'python3 "$1" sh', "config", str(workflow.script.parent / "workflow_config.py")],
        cwd=workflow.repo, env=workflow.env, capture_output=True, text=True, timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert "SHIPLINE_INSTALL_FOLDER=''\n" in done.stdout


def test_launcher_anchors_explicit_config_before_switching_repositories(workflow: Workflow) -> None:
    install_shipline(workflow)
    path = _installation(workflow, "explicit")
    (path.parent / "check.py").write_text("print('installed')\n")
    path.write_text('{"commands": {"pre_train_checks": "python3 @install/check.py"}}')
    workflow.env["SHIPLINE_CONFIG"] = "installation/settings.json"
    done = workflow.shipline("--repo", str(workflow.repo), "pre-train-checks", cwd=workflow.root)
    assert done.returncode == 0, done.stderr
    assert done.stdout == "installed\n"


def test_without_any_config_the_harness_reads_the_defaults(workflow: Workflow) -> None:
    (workflow.repo / "shipline.json").unlink()
    done = _read_installation(workflow)
    assert done.returncode == 0, done.stderr
    assert "SHIPLINE_STATE_FOLDER=.local/workflow\n" in done.stdout
    assert "SHIPLINE_INSTALL_FOLDER=''\n" in done.stdout
    assert "SHIPLINE_CONFIG=''\n" in done.stdout


def test_home_lookup_uses_origin_when_runner_settings_name_no_repository(workflow: Workflow) -> None:
    settings = workflow.repo / ".github/runner/settings.sh"
    settings.write_text("# No repository named.\n")
    workflow.git("remote", "set-url", "origin", "https://github.com/example-org/example-app.git")
    path = _installation(workflow)
    # A repository named inside the file must not influence which file is selected.
    path.write_text('{"repository": "example-owner/other-app", "state_folder": ".installed"}')
    done = _read_installation(workflow)
    assert done.returncode == 0, done.stderr
    assert "SHIPLINE_STATE_FOLDER=.installed\n" in done.stdout
    assert "SHIPLINE_REPOSITORY=example-owner/other-app\n" in done.stdout


def test_checkout_config_can_name_an_installation_folder(workflow: Workflow) -> None:
    install_shipline(workflow)
    (workflow.root / "programs").mkdir()
    (workflow.root / "programs/check.py").write_text("print('installed')\n")
    (workflow.repo / "shipline.json").write_text(json.dumps({
        "install_folder": "../programs",
        "commands": {"pre_train_checks": "python3 @install/check.py"},
    }))
    done = workflow.shipline("pre-train-checks", cwd=workflow.add_worktree(7))
    assert done.returncode == 0, done.stderr
    assert done.stdout == "installed\n"


@pytest.mark.parametrize("path", ["@install/../outside.py", "@install/", "@install/tools/../../outside"])
def test_install_only_programs_cannot_escape_the_installation_folder(
    workflow: Workflow, path: str
) -> None:
    config = _installation(workflow)
    config.write_text(json.dumps({"commands": {"pre_train_checks": "python3 " + path}}))
    done = _read_installation(workflow)
    assert done.returncode == 1
    assert done.stderr.startswith(str(config)) and "commands.pre_train_checks" in done.stderr


# Captured from the loader before declarations or documentation generation changed it.
_CONFIG_FIXTURES = Path(__file__).with_name("fixtures") / "config"


@pytest.mark.parametrize("name", ["empty", "example", "installed"])
def test_config_values_and_both_shell_formats_match_recorded_fixtures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    import sys

    repo = _repository(tmp_path)
    folder = repo if name != "installed" else tmp_path / "installed"
    folder.mkdir(exist_ok=True)
    given = {} if name == "empty" else json.loads(
        (_CONFIG_FIXTURES / f"{name}.input.json").read_text()
    )
    if name == "installed":
        (folder / "tools").mkdir()
        (folder / "tools/conflicts.py").write_text(
            "def resolve(*args): pass\ndef renumber(*args): pass\ndef taken(*args): pass\n"
        )
    path = folder / "shipline.json"
    path.write_text(json.dumps(given))
    monkeypatch.setenv("SHIPLINE_CONFIG", str(path))
    monkeypatch.setenv("SHIPLINE_REPO", str(repo))
    workflow_config.current.cache_clear()
    try:
        config = workflow_config.current()
        expected = json.loads((_CONFIG_FIXTURES / f"{name}.json").read_text())
        assert _as_json(config) == expected["values"]
        for mode in ("shell", "sh"):
            text = workflow_config.shell(config, posix=mode == "sh")
            for actual, marker in (
                (str(repo), "<checkout>"), (str(folder), "<install>"),
                (str(_WORKFLOW), "<workflow>"), (sys.executable, "<python>"),
            ):
                text = text.replace(actual, marker)
            assert text == expected[mode]
    finally:
        workflow_config.current.cache_clear()


def test_config_documentation_is_current() -> None:
    done = subprocess.run(
        ["python3", str(_WORKFLOW / "workflow_config.py"), "docs"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert done.returncode == 0, done.stdout + done.stderr + (
        "\nRun python3 scripts/workflow/workflow_config.py docs --write"
    )


def test_docs_write_repairs_drift_without_reading_a_repository_config(tmp_path: Path) -> None:
    import shutil

    root = tmp_path / "source"
    scripts = root / "scripts/workflow"
    scripts.mkdir(parents=True)
    (root / "examples").mkdir()
    for source, target in (
        (_WORKFLOW / "workflow_config.py", scripts / "workflow_config.py"),
        (_WORKFLOW / "README.md", scripts / "README.md"),
        (_WORKFLOW.parents[1] / "examples/shipline.json", root / "examples/shipline.json"),
    ):
        shutil.copyfile(source, target)
    example = root / "examples/shipline.json"
    example.write_text("{}\n")
    readme = scripts / "README.md"
    readme.write_text(readme.read_text().replace("| `state_folder`", "| `stale_folder`"))
    env = {**os.environ, "SHIPLINE_CONFIG": str(root / "missing.json")}

    def docs(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["python3", str(scripts / "workflow_config.py"), "docs", *args],
            cwd=tmp_path, env=env, capture_output=True, text=True, check=False, timeout=30,
        )

    refused = docs()
    assert refused.returncode == 1
    assert "python3 scripts/workflow/workflow_config.py docs --write" in refused.stdout
    assert "examples/shipline.json" in refused.stdout
    assert "scripts/workflow/README.md" in refused.stdout
    written = docs("--write")
    assert written.returncode == 0, written.stdout + written.stderr
    assert docs().returncode == 0
    before = example.read_bytes(), readme.read_bytes()
    assert docs("--write").returncode == 0
    assert (example.read_bytes(), readme.read_bytes()) == before


_CONFIG_ERRORS = json.loads((_CONFIG_FIXTURES / "errors.json").read_text())


@pytest.mark.parametrize("case", _CONFIG_ERRORS, ids=[case["key"] for case in _CONFIG_ERRORS])
def test_config_refusals_keep_their_recorded_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: dict[str, Any]
) -> None:
    repo = _repository(tmp_path)
    path = repo / "shipline.json"
    monkeypatch.setenv("SHIPLINE_CONFIG", str(path))
    _write(repo, case["given"])
    with pytest.raises(workflow_config.ConfigError) as refused:
        workflow_config.load(repo)
    assert str(refused.value).replace(str(path), "<config>") == case["message"]


def test_generated_config_keeps_original_values_and_documents_command_waits(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    original = json.loads((_CONFIG_FIXTURES / "example.input.json").read_text())
    waits = {"wait_exit": [75], "wait_output": "^checks temporarily unavailable"}
    original["commands"]["pre_train_checks"].update(waits)
    original["hunts"].update(settings={"FEATURE_EXAMPLE": "off"},
                             area_settings={"phone": {"FEATURE_EXAMPLE": "on"}})
    original["ticket_repository"] = "example-org/example-tool"
    original["session_prefix"] = "exampleapp"
    original.update(cloud_sessions=20, codex_workers=8, cloud_starts_per_tick=6)
    original.update(codex_review_reserve=2, machine_starts_per_tick=4, session_cpu_percent=400)
    original["merge_fast_lane"] = True
    original["merge_window"] = 4
    original["sampled_shards"] = {"CI: sweeps": {"pull_request": 1, "whole_on_gate": True}}
    original["share_limit"] = 1
    original.update(tight_percent=85, weekly_tight_percent=92)
    generated = json.loads((_WORKFLOW.parents[1] / "examples/shipline.json").read_text())
    assert generated == original
    _write(repo, generated)
    expected = json.loads((_CONFIG_FIXTURES / "example.json").read_text())
    expected["values"]["commands"]["pre_train_checks"].update(waits)
    expected["values"]["hunts"].update(original["hunts"])
    expected["values"]["ticket_repository"] = original["ticket_repository"]
    expected["values"]["session_prefix"] = original["session_prefix"]
    expected["values"]["sampled_shards"] = original["sampled_shards"]
    assert _as_json(workflow_config.load(repo)) == expected["values"]


def test_generated_key_and_command_lists_are_sorted_and_complete() -> None:
    text = (_WORKFLOW / "README.md").read_text()
    keys = text.split("<!-- shipline-config:start -->")[1].split("<!-- shipline-config:end -->")[0]
    names = [line.split("`")[1] for line in keys.splitlines() if line.startswith("| `")]
    assert names == sorted(names)
    assert len(names) == len(set(names))
    commands = text.split("<!-- shipline-commands:start -->")[1].split("<!-- shipline-commands:end -->")[0]
    names = [line.split("`")[1] for line in commands.splitlines() if line.startswith("| `")]
    assert names == sorted(workflow_config.DEFAULTS["commands"])


def test_one_new_declaration_drives_defaults_validation_exports_and_docs(tmp_path: Path) -> None:
    import shutil

    root = tmp_path / "source"
    scripts = root / "scripts/workflow"
    scripts.mkdir(parents=True)
    (root / "examples").mkdir()
    script = scripts / "workflow_config.py"
    shutil.copyfile(_WORKFLOW / "workflow_config.py", script)
    shutil.copyfile(_WORKFLOW / "README.md", scripts / "README.md")
    source = script.read_text()
    source = source.replace(
        "    prefix_only: list[str] = option(",
        "    neutral_check: str = option('name', 'Neutral check', 'A neutral check.', "
        "shell=(60, 'NEUTRAL_CHECK'))\n    prefix_only: list[str] = option(",
        1,
    )
    script.write_text(source)
    spec = importlib.util.spec_from_file_location("extended_config", script)
    assert spec and spec.loader
    extended = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(extended)
    repo = _repository(tmp_path)
    _write(repo, {})
    config = extended.load(repo)
    assert config.checks.neutral_check == "Neutral check"
    assert extended.as_dict(config)["checks"]["neutral_check"] == "Neutral check"
    for posix in (False, True):
        assert "SHIPLINE_NEUTRAL_CHECK='Neutral check'\n" in extended.shell(config, posix=posix)
    _write(repo, {"checks": {"neutral_check": "Named check"}})
    assert extended.load(repo).checks.neutral_check == "Named check"
    _write(repo, {"checks": {"neutral_check": False}})
    with pytest.raises(extended.ConfigError, match="checks.neutral_check must be a name, not false"):
        extended.load(repo)
    done = subprocess.run(
        ["python3", str(script), "docs", "--write"],
        env=_GIT_ENV, capture_output=True, text=True, check=False, timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads((root / "examples/shipline.json").read_text())["checks"]["neutral_check"] == "Neutral check"
    assert '| `checks.neutral_check` | name | A neutral check. | `"Neutral check"` |' in (
        scripts / "README.md"
    ).read_text()


@pytest.mark.parametrize("damage", ["missing", "duplicate", "reversed"])
def test_docs_refuses_broken_markers_before_writing_anything(tmp_path: Path, damage: str) -> None:
    import shutil

    root = tmp_path
    scripts = root / "scripts/workflow"
    scripts.mkdir(parents=True)
    (root / "examples").mkdir()
    shutil.copyfile(_WORKFLOW / "workflow_config.py", scripts / "workflow_config.py")
    original = (_WORKFLOW / "README.md").read_text()
    start, end = "<!-- shipline-commands:start -->", "<!-- shipline-commands:end -->"
    if damage == "missing":
        changed = original.replace(start, "")
    elif damage == "duplicate":
        changed = original + "\n" + start
    else:
        changed = original.replace(start, "temporary marker").replace(end, start).replace(
            "temporary marker", end
        )
    (scripts / "README.md").write_text(changed)
    example = root / "examples/shipline.json"
    example.write_text("{}\n")
    done = subprocess.run(
        ["python3", str(scripts / "workflow_config.py"), "docs", "--write"],
        env=_GIT_ENV, capture_output=True, text=True, check=False, timeout=30,
    )
    assert done.returncode == 1
    assert "expected one ordered pair" in done.stderr
    assert (scripts / "README.md").read_text() == changed
    assert example.read_text() == "{}\n"


def test_config_sections_keep_existing_positional_constructors() -> None:
    checks = workflow_config.Checks("result", "ci", "e2e", "images", "audit", "notice", ["images"])
    assert (checks.ci_result, checks.ci_plan, checks.e2e_plan, checks.images) == (
        "result", "ci", "e2e", "images"
    )
    assert (checks.dependency_audit, checks.advisory_annotation, checks.prefix_only) == (
        "audit", "notice", ["images"]
    )
    runner = workflow_config.Runner(("runner",), "identity", "prefix", "label", "planner", "build", "cache")
    assert (runner.labels, runner.identity_folder, runner.prefix, runner.label,
            runner.planner_label, runner.image_build, runner.hub_cache) == (
        ("runner",), "identity", "prefix", "label", "planner", "build", "cache"
    )
    parity = workflow_config.Parity("workflow-tests", "runner-tests", "known")
    assert (parity.workflow_tests, parity.runner_tests, parity.known) == (
        "workflow-tests", "runner-tests", "known"
    )
    assert workflow_config.CloudPrePush().suites == ()
    hunts = workflow_config.Hunts({"phone": ("/calls",)}, "docs/hunt-plans.md")
    assert hunts.plans == "docs/hunt-plans.md"
    assert hunts.settings == hunts.area_settings == {}


@pytest.mark.parametrize("key", ["settings", "area_settings"])
@pytest.mark.parametrize("value", [[], None, "on", {"bad_name": "on"}, {"_FLAG": "on"},
                                   {"1FLAG": "on"}, {"FLAG": True}, {"FLAG": 1},
                                   {"FLAG": "on\noff"}, {"FLAG": "on\roff"}, {"FLAG": "on\0off"}])
def test_invalid_hunt_settings_are_refused_at_load(tmp_path: Path, key: str, value: Any) -> None:
    repo = _repository(tmp_path)
    hunts = {"areas": {"phone": ["/calls"]}, key: value if key == "settings" else {"phone": value}}
    _write(repo, {"hunts": hunts})
    with pytest.raises(workflow_config.ConfigError, match=f"hunts.{key}"):
        workflow_config.load(repo)


def test_area_settings_require_a_configured_area(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"hunts": {"area_settings": {"missing": {"FLAG": "on"}}}})
    with pytest.raises(workflow_config.ConfigError, match="hunts.area_settings.*missing"):
        workflow_config.load(repo)


def test_hunt_settings_keep_literal_and_empty_values(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    settings = {"FLAG_2": "", "FEATURE": "a 'quote' $value `word` = \\ end"}
    _write(repo, {"hunts": {"areas": {"phone": ["/calls"]}, "settings": settings,
                              "area_settings": {"phone": {"FEATURE": "on"}}}})
    config = workflow_config.load(repo)
    assert config.hunts.settings == settings
    assert config.hunts.area_settings == {"phone": {"FEATURE": "on"}}


@pytest.mark.parametrize("value", [[], None, "phone"])
def test_area_settings_require_an_object(tmp_path: Path, value: Any) -> None:
    repo = _repository(tmp_path)
    _write(repo, {"hunts": {"area_settings": value}})
    with pytest.raises(workflow_config.ConfigError, match="hunts.area_settings"):
        workflow_config.load(repo)
