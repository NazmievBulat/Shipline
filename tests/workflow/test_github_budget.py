"""Background clients keep their reserve and revalidate cached responses with fake gh."""

import importlib
import importlib.util
import json
import os
import subprocess
import sys
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from workflow_harness import Workflow, instruction

_ROOT = Path(__file__).resolve().parents[2]
_HELPER = _ROOT / "scripts/workflow/github_budget.py"
_FAKE = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
root = Path(os.environ['HOME'])
with (root / 'calls').open('a') as output:
    output.write(json.dumps(sys.argv[1:]) + '\\n')
answer = json.loads((root / 'answer').read_text())
if answer.get('hold'):
    import fcntl, time
    with (root / 'active.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        file = root / 'active.json'
        saved = (json.loads(file.read_text()) if file.exists()
                 else {'active': 0, 'peak': 0, 'starts': []})
        saved['active'] += 1
        saved['peak'] = max(saved['peak'], saved['active'])
        saved['starts'].append(time.time())
        file.write_text(json.dumps(saved))
    time.sleep(answer['hold'])
    with (root / 'active.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = json.loads(file.read_text())
        saved['active'] -= 1
        file.write_text(json.dumps(saved))
if answer.get('stall'):
    import time
    time.sleep(2)
print('* Request at now', file=sys.stderr)
print('* Request to hidden', file=sys.stderr)
print('> Authorization: token THIS-MUST-NOT-BE-SAVED', file=sys.stderr)
print('PRIVATE-REQUEST-BODY', file=sys.stderr)
print('< HTTP/2.0 ' + str(answer.get('status', 200)) + ' Reply', file=sys.stderr)
for key, value in answer.get('headers', {}).items():
    print('< ' + key + ': ' + str(value), file=sys.stderr)
print('', file=sys.stderr)
print(answer.get('debug_body', answer.get('body', '')), file=sys.stderr)
print('* Request took 1ms', file=sys.stderr)
for page in answer.get('more', []):
    print('* Request at next', file=sys.stderr)
    print('< HTTP/2.0 200 OK', file=sys.stderr)
    print('< Etag: "last-page"', file=sys.stderr)
    print('', file=sys.stderr)
    print(json.dumps(page), file=sys.stderr)
    print('* Request took 1ms', file=sys.stderr)
print(answer.get('diagnostic', ''), file=sys.stderr, end='')
print(answer.get('body', ''), end='')
sys.exit(answer.get('exit', 0))
"""


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("budget_test", _HELPER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def host(programs_folder: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The fake gh and the installed wrapper run from this home, so it cannot be tmp_path:
    # CI puts that in /dev/shm, where nothing runs.
    monkeypatch.setenv("HOME", str(programs_folder))
    monkeypatch.delenv("WORKFLOW_GH", raising=False)
    monkeypatch.delenv("WORKFLOW_GITHUB_RAW_GH", raising=False)
    bin_folder = programs_folder / "bin"
    bin_folder.mkdir()
    gh = bin_folder / "gh"
    gh.write_text(_FAKE)
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_folder}:{os.environ['PATH']}")
    return programs_folder


def _answer(host: Path, *, remaining: int = 4900, status: int = 200, **extra: Any) -> None:
    (host / "answer").write_text(
        json.dumps(
            {
                "status": status,
                "headers": {
                    "X-Ratelimit-Remaining": remaining,
                    "X-Ratelimit-Reset": 2_000_000_000,
                    "X-Ratelimit-Resource": "core",
                    "Etag": '"v1"',
                },
                "body": '[{"id": 1}]',
                **extra,
            }
        )
    )


def _run(operation: str = "call", *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_HELPER), operation, "test", *arguments],
        capture_output=True,
        text=True,
        timeout=5,
    )


def test_low_response_stops_other_processes_once_until_the_server_reset(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _answer(host, remaining=499)
    first = _run("call", "api", "repos/owner/repo/actions/runners")
    assert first.returncode == 0
    assert first.stdout == '[{"id": 1}]'
    second = _run("call", "api", "repos/owner/repo/actions/runs")
    third = _run("ready")
    assert second.returncode == third.returncode == 75
    assert second.stderr.count("GitHub's hourly limit (499 left, resets ") == 1
    assert third.stderr == ""
    assert len((host / "calls").read_text().splitlines()) == 1
    module = _module()
    monkeypatch.setattr(module.time, "time", lambda: 2_000_000_002)
    assert module.delay("test") == 0


def test_wait_sleeps_without_polling_github(host: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(host, remaining=0)
    _run("call", "api", "repos/owner/repo/actions/runners")
    module = _module()
    clock = [1_999_999_970.0]
    sleeps: list[float] = []
    monkeypatch.setattr(module.time, "time", lambda: clock[0])

    def pause(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(module.time, "sleep", pause)
    module.wait("test")
    assert sleeps == [31]
    assert len((host / "calls").read_text().splitlines()) == 1


def test_conditional_read_returns_the_whole_cached_stdout_on_304(host: Path) -> None:
    _answer(host)
    first = _run("call", "api", "--paginate", "repos/owner/repo/pulls/1/reviews")
    _answer(host, status=304, body="", exit=1, diagnostic="gh: no JSON on 304\n")
    second = _run("call", "api", "--paginate", "repos/owner/repo/pulls/1/reviews")
    assert first.returncode == second.returncode == 0
    assert second.stdout == first.stdout
    assert second.stderr == ""
    calls = [json.loads(line) for line in (host / "calls").read_text().splitlines()]
    assert calls[1][-2:] == ["-H", 'If-None-Match: "v1"']
    log = (host / ".local/state/workflow/github-budget/requests.jsonl").read_text()
    assert json.loads(log.splitlines()[-1])["unchanged"] == 1


def test_changed_etag_updates_the_response_without_delaying_a_poll(host: Path) -> None:
    _answer(host)
    _run("call", "api", "repos/owner/repo/actions/runners")
    _answer(host, body='[{"id": 2}]', headers={"Etag": '"v2"'})
    changed = _run("call", "api", "repos/owner/repo/actions/runners")
    assert changed.stdout == '[{"id": 2}]'
    _answer(host, status=304, body="")
    assert _run("call", "api", "repos/owner/repo/actions/runners").stdout == changed.stdout
    calls = [json.loads(line) for line in (host / "calls").read_text().splitlines()]
    assert calls[-1][-1] == 'If-None-Match: "v2"'


def test_a_failed_read_never_uses_a_cached_success(host: Path) -> None:
    _answer(host)
    _run("call", "api", "repos/owner/repo/actions/runners")
    _answer(host, status=403, body="", exit=1, diagnostic="gh: forbidden (HTTP 403)\n")
    failed = _run("call", "api", "repos/owner/repo/actions/runners")
    assert failed.returncode == 1
    assert failed.stdout == ""
    assert failed.stderr == "gh: forbidden (HTTP 403)\n"
    assert _run("ready").returncode == 0


def test_a_multi_page_response_is_never_revalidated_using_only_its_first_page(host: Path) -> None:
    _answer(host, headers={"Etag": '"first"', "Link": '<https://api.github.com/next>; rel="next"'})
    _run("call", "api", "--paginate", "repos/owner/repo/actions/runners")
    _answer(host)
    _run("call", "api", "--paginate", "repos/owner/repo/actions/runners")
    calls = [json.loads(line) for line in (host / "calls").read_text().splitlines()]
    assert all("-H" not in call for call in calls)


def test_a_single_page_becoming_multiple_pages_discards_the_old_collection_cache(
    host: Path,
) -> None:
    _answer(host)
    args = ("api", "--paginate", "repos/owner/repo/pulls/1/reviews?per_page=2")
    assert _run("call", *args).returncode == 0
    _answer(
        host,
        body='[{"id": 1}, {"id": 2}]\n[{"id": 3}]',
        debug_body='[{"id": 1}, {"id": 2}]',
        more=[[{"id": 3}]],
        headers={"Etag": '"v2"', "Link": '<https://api.github.com/next>; rel="next"'},
    )
    assert _run("call", *args).stdout.endswith('[{"id": 3}]')
    _answer(host)
    assert _run("call", *args).returncode == 0
    calls = [json.loads(line) for line in (host / "calls").read_text().splitlines()]
    assert calls[1][-2:] == ["-H", 'If-None-Match: "v1"']
    assert "-H" not in calls[2]


def test_a_full_single_page_cannot_hide_new_items_on_a_second_page(host: Path) -> None:
    # ETags of array endpoints may cover only the body. A new page does not change
    # a full first page's body, even though its formerly absent Link header changes.
    _answer(host, body='[{"id": 1}, {"id": 2}]')
    args = ("api", "--paginate", "repos/owner/repo/pulls/1/reviews?per_page=2")
    for _ in range(2):
        assert _run("call", *args).returncode == 0
    calls = [json.loads(line) for line in (host / "calls").read_text().splitlines()]
    assert all("-H" not in call for call in calls)


@pytest.mark.parametrize("arguments", [("-X", "POST"), ("-f", "labels[]=first"), ("--input", "-")])
def test_mutations_are_never_cached(host: Path, arguments: tuple[str, ...]) -> None:
    _answer(host)
    for _ in range(2):
        assert (
            _run("call", "api", "repos/owner/repo/actions/runners/1/labels", *arguments).returncode
            == 0
        )
    calls = [json.loads(line) for line in (host / "calls").read_text().splitlines()]
    assert all("-H" not in call for call in calls)


def test_secondary_limit_uses_retry_after_without_retrying(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    monkeypatch.setattr(module.time, "time", lambda: 1000)
    _answer(host, status=429, exit=1, headers={"Retry-After": 120}, diagnostic="gh: rate limit\n")
    assert module.call("test", "api", "repos/owner/repo/actions/runners").returncode == 1
    assert module.delay("test") == 121
    with pytest.raises(module.Limited):
        module.call("test", "api", "repos/owner/repo/actions/runners")
    assert len((host / "calls").read_text().splitlines()) == 1


def test_http_debugging_never_reaches_diagnostics_or_telemetry(host: Path) -> None:
    _answer(host)
    done = _run("call", "api", "repos/owner/repo/actions/runners")
    assert done.stderr == ""
    for path in (host / ".local").rglob("*"):
        if path.is_file():
            assert "THIS-MUST-NOT-BE-SAVED" not in path.read_text()
            assert "PRIVATE-REQUEST-BODY" not in path.read_text()


@pytest.mark.parametrize("script", ["tick", "wake"])
def test_tick_and_wake_leave_the_reserve_without_calling_github(
    workflow: Workflow, script: str
) -> None:
    budget = Path(workflow.env["HOME"]) / ".local/state/workflow/github-budget"
    budget.mkdir(parents=True)
    (budget / "budget.json").write_text(
        json.dumps({"core": {"remaining": 499, "reset": 2_000_000_000}})
    )
    first = workflow.run_script(script)
    second = workflow.run_script(script)
    assert first.returncode == second.returncode == 0
    # Tick also gives wake a chance to deliver local notifications.
    assert first.stderr.count("GitHub's hourly limit (499 left, resets ") == (
        2 if script == "tick" else 1
    )
    assert second.stderr == ""
    assert workflow.calls("gh") == []


def test_tick_batches_metadata_for_many_active_reviewers(workflow: Workflow) -> None:
    for number in (7, 8, 9):
        workflow.add_worktree(number, draft=False)
        workflow.running(f"review-{number}")
        notes = workflow.notes(number)
        notes.mkdir(parents=True)
        (notes / f"review-{number}.started").touch()
        (notes / f"review-{number}.checks-wait").touch()
        workflow.screen(
            "● Waiting for checks.\n\n" + "─" * 40 + "\n> \n" + "─" * 40, f"review-{number}"
        )
        (workflow.state / f"rollup-{number}.json").write_text(
            json.dumps(
                [
                    {
                        "__typename": "CheckRun",
                        "name": "CI result",
                        "status": "IN_PROGRESS",
                        "conclusion": None,
                    }
                ]
            )
        )
    done = workflow.run_script("tick")
    assert done.returncode == 0, done.stdout + done.stderr
    # One page of the snapshot holds them all.
    assert len(workflow.calls("gh api graphql -f query=fragment pr on PullRequest")) == 1
    assert workflow.calls("gh pr list --state open --limit 1000") == []
    assert workflow.calls("gh pr view") == []
    assert workflow.calls("tmux review-7 send-keys") == []
    assert workflow.calls("tmux review-8 send-keys") == []
    assert workflow.calls("tmux review-9 send-keys") == []


def test_absent_snapshot_entry_requires_a_successful_live_read_before_cleanup(
    workflow: Workflow,
) -> None:
    worktree = workflow.add_worktree(7, state="MERGED")
    snapshot = workflow.root / "snapshot.json"
    snapshot.write_text("{}")
    failure = workflow.state / "fail-gh-checks"
    failure.touch()
    first = workflow.run("cleanup", env={"WORKFLOW_PR_SNAPSHOT": str(snapshot)})
    assert first.returncode == 0, first.stderr
    assert worktree.exists()
    assert "cannot read pull request 7" in first.stderr
    failure.unlink()
    second = workflow.run("cleanup", env={"WORKFLOW_PR_SNAPSHOT": str(snapshot)})
    assert second.returncode == 0, second.stderr
    assert not worktree.exists()
    assert len(workflow.calls("gh pr view 7")) == 2


def test_budgeted_reads_preserve_timeout_retries_and_the_gate_exception(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "path", [str(_HELPER.parent), *sys.path])
    commands = importlib.import_module("workflow_commands")
    monkeypatch.setenv("WORKFLOW_BACKGROUND_GITHUB", "1")
    _answer(host, stall=True)
    with pytest.raises(commands.CommandTimeout):
        commands.github_read("api", "repos/owner/repo/actions/runners", timeout=0.2, delays=(0,))
    assert len((host / "calls").read_text().splitlines()) == 2


@pytest.mark.parametrize("status,retry", [(403, None), (403, 120), (429, None), (429, 120)])
def test_secondary_limits_pause_even_with_thousands_of_primary_requests_left(
    host: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    retry: int | None,
) -> None:
    module = _module()
    clock = [1000.0]
    real_time = module.time
    clock_time = SimpleNamespace(
        time=lambda: clock[0],
        sleep=real_time.sleep,
        gmtime=real_time.gmtime,
        strftime=real_time.strftime,
    )
    monkeypatch.setattr(module, "time", clock_time)
    _answer(
        host,
        status=status,
        remaining=3072,
        exit=1,
        body='{"message":"You have exceeded a secondary rate limit"}',
        diagnostic="gh: API rate limit exceeded (HTTP 403)\n",
    )
    if retry is not None:
        path = host / "answer"
        answer = json.loads(path.read_text())
        answer["headers"]["Retry-After"] = retry
        path.write_text(json.dumps(answer))
    assert module.call("test", "api", "repos/owner/repo/actions/runners").returncode == 1
    expected = (retry or 60) + 1
    assert module.delay("test") == expected
    assert module.delay("test") == expected
    assert capsys.readouterr().err.count("requests pause") == 1
    with pytest.raises(module.Limited):
        module.call("test", "api", "repos/owner/repo/actions/runners")
    assert len((host / "calls").read_text().splitlines()) == 1

    # Foreground sessions share secondary backoff, while retaining the primary reserve.
    def pause(seconds: float) -> None:
        assert len((host / "calls").read_text().splitlines()) == 1
        clock[0] += seconds

    clock_time.sleep = pause
    _answer(host, remaining=3071)
    assert (
        module.call("test", "api", "repos/owner/repo/actions/runners", background=False).returncode
        == 0
    )
    assert clock[0] >= 1000 + expected
    assert len((host / "calls").read_text().splitlines()) == 2


def test_a_small_per_minute_resource_does_not_stop_background_work(host: Path) -> None:
    # A session's REST search answers from its own 30-a-minute resource. It is never
    # near the hourly reserve, so it must not pause the supervisors and the tick.
    module = _module()
    module.save(
        module.folder() / "budget.json",
        {
            "core": {"remaining": 4000, "reset": 2_000_000_000},
            "search": {"remaining": 29, "reset": 2_000_000_000},
        },
    )
    assert module.delay("background") == 0
    module.save(
        module.folder() / "budget.json", {"search": {"remaining": 0, "reset": 2_000_000_000}}
    )
    assert module.delay("background") > 0


def test_foreground_can_use_the_reserve_while_background_calls_wait(host: Path) -> None:
    module = _module()
    module.save(
        module.folder() / "budget.json", {"core": {"remaining": 499, "reset": 2_000_000_000}}
    )
    _answer(host, remaining=498)
    with pytest.raises(module.Limited):
        module.call("background", "api", "repos/owner/repo/actions/runners")
    assert (
        module.call(
            "sessions", "api", "repos/owner/repo/actions/runners", background=False
        ).returncode
        == 0
    )
    assert len((host / "calls").read_text().splitlines()) == 1


def test_parallel_programs_share_two_slots_and_spread_their_starts(host: Path) -> None:
    _answer(host, hold=0.5)
    processes = [
        subprocess.Popen(
            [
                sys.executable,
                str(_HELPER),
                "call",
                f"program-{n}",
                "api",
                "repos/owner/repo/actions/runners",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for n in range(5)
    ]
    try:
        for process in processes:
            out, err = process.communicate(timeout=10)
            assert process.returncode == 0, out + err
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
    active = json.loads((host / "active.json").read_text())
    assert active["peak"] == 2
    assert active["active"] == 0
    assert len(active["starts"]) == 5


def test_polling_jitter_breaks_fixed_phase_and_keeps_the_existing_average() -> None:
    module = _module()
    samples = [module.poll_delay(5) for _ in range(100)]
    assert all(4 <= value <= 6 for value in samples)
    assert len(set(samples)) > 90


def test_shared_admission_spaces_starts_on_the_host_clock(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    clock = [1000.0]

    def pause(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock[0], sleep=pause))
    stamps: list[float] = []
    for _ in range(3):
        with module.admitted(("api", "repos/owner/repo/actions/runners")):
            stamps.append(clock[0])
    assert all(0.099 <= later - earlier <= 0.301 for earlier, later in pairwise(stamps))


@pytest.mark.parametrize(
    "arguments",
    [
        ("pr", "merge", "7"),
        ("pr", "create", "--draft"),
        ("workflow", "run", "ci.yml"),
        ("run", "rerun", "10"),
        ("api", "-X", "POST", "repos/owner/repo/pulls/7/reviews"),
    ],
)
def test_changes_on_github_start_a_second_or_more_apart(
    host: Path, monkeypatch: pytest.MonkeyPatch, arguments: tuple[str, ...]
) -> None:
    """The workflow tests skip these waits (workflow_harness.py); this keeps them honest."""
    module = _module()
    clock = [1000.0]

    def pause(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock[0], sleep=pause))
    stamps: list[float] = []
    for _ in range(3):
        with module.admitted(arguments):
            stamps.append(clock[0])
    assert all(1.0 <= later - earlier <= 1.5 for earlier, later in pairwise(stamps))


def test_an_inflight_response_cannot_shorten_another_retry_after(
    host: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _module()
    monkeypatch.setattr(module.time, "time", lambda: 1000)

    def execute(
        command: list[str], _env: dict[str, str], _seconds: float | None, _fd: int
    ) -> subprocess.CompletedProcess[str]:
        # Another outstanding request has already installed the longer cooldown.
        module.save(module.folder() / "budget.json", {
            "secondary": {"remaining": 0, "reset": 1120, "status": 429, "program": "other"}
        })
        trace = (
            "* Request at now\n< HTTP/2.0 403 Forbidden\n< Retry-After: 60\n\n"
            '{"message":"secondary rate limit"}\n* Request took 1ms\n'
        )
        return subprocess.CompletedProcess(command, 1, "", trace)

    assert (
        module.call("test", "api", "repos/owner/repo/actions/runners", execute=execute).returncode
        == 1
    )
    assert module.delay("test") == 121
    assert "GitHub's secondary limit (429 from other)" in capsys.readouterr().err


def test_secondary_limit_is_recognized_from_the_response_body_without_cli_text(host: Path) -> None:
    _answer(
        host,
        status=403,
        remaining=3072,
        exit=1,
        body='{"message":"You have exceeded a secondary rate limit"}',
        diagnostic="",
    )
    done = _run("call", "api", "repos/owner/repo/actions/runners")
    assert done.returncode == 1
    assert done.stderr.count("requests pause") == 1
    assert _run("ready").returncode == 75
    assert len((host / "calls").read_text().splitlines()) == 1


@pytest.mark.parametrize(
    "status,body,diagnostic",
    [
        (200, "", "gh: command failed while reading rate limit settings\n"),
        (403, '{"message":"Permission to read rate limit settings denied"}', ""),
        (403, '{"message":"Forbidden"}', "gh: rate limit settings unavailable\n"),
        (403, '{"detail":"secondary rate limit"}', ""),
        (403, "secondary rate limit", ""),
        (403, '{"message":["secondary rate limit"]}', ""),
        (500, '{"message":"API rate limit exceeded"}', "gh: rate limit\n"),
    ],
)
def test_unrelated_failures_never_arm_a_pause(
    host: Path, status: int, body: str, diagnostic: str
) -> None:
    _answer(host, status=status, body=body, diagnostic=diagnostic, exit=1)
    done = _run("call", "api", "repos/owner/repo/actions/runners")
    assert done.returncode == 1
    assert done.stdout == body
    assert done.stderr == diagnostic
    assert _run("ready").returncode == 0
    rows = [
        json.loads(line)
        for line in (host / ".local/state/workflow/github-budget/requests.jsonl")
        .read_text()
        .splitlines()
    ]
    assert not any(row.get("throttled") for row in rows)


def test_failed_call_without_an_http_response_never_arms_a_pause(host: Path) -> None:
    (host / "bin/gh").write_text(
        "#!/usr/bin/env python3\nimport sys\n"
        "print('gh: could not read rate limit settings', file=sys.stderr)\nsys.exit(1)\n"
    )
    failed = _run("call", "pr", "list")
    assert failed.returncode == 1
    assert failed.stderr == "gh: could not read rate limit settings\n"
    assert _run("ready").returncode == 0


@pytest.mark.parametrize(
    "status,headers,message",
    [
        (429, {}, ""),
        (429, {"Retry-After": "120"}, "Slow down"),
        (403, {"Retry-After": "90"}, "Forbidden"),
        (403, {"X-Ratelimit-Remaining": "0"}, "Forbidden"),
        (403, {}, "You have exceeded a secondary rate limit"),
        (403, {}, "API rate limit exceeded for this request"),
    ],
)
def test_github_limit_responses_pause_and_record_the_cause_once(
    host: Path, status: int, headers: dict[str, str], message: str
) -> None:
    _answer(
        host, status=status, headers=headers, body=json.dumps({"message": message}), exit=1
    )
    arguments = ("api", "repos/owner/repo/actions/runners")
    done = _run("call", *arguments)
    assert done.returncode == 1
    assert f"GitHub's secondary limit ({status} from test)" in done.stderr
    assert "budget low" not in done.stderr
    assert _run("ready").returncode == 75
    assert len((host / "calls").read_text().splitlines()) == 1
    log = host / ".local/state/workflow/github-budget/requests.jsonl"
    [row] = [json.loads(line) for line in log.read_text().splitlines()]
    assert row["throttled"] is True
    assert row["program"] == "test"
    assert row["arguments"] == list(arguments)
    assert row["status"] == status
    assert row.get("retry_after") == headers.get("Retry-After")
    expected = (
        "API rate limit exceeded for [redacted]"
        if message == "API rate limit exceeded for this request" else message
    )
    assert row["message"] == expected
    assert row["requests"] == 1


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("resource", ["core", "graphql"])
def test_hourly_cause_survives_a_cooldown_longer_than_the_server_reset(
    host: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    status: int, resource: str,
) -> None:
    module = _module()
    clock = [1000.0]
    monkeypatch.setattr(module.time, "time", lambda: clock[0])
    _answer(
        host, status=status, exit=1, body='{"message":"API rate limit exceeded"}',
        headers={
            "X-Ratelimit-Remaining": "0", "X-Ratelimit-Reset": "1020",
            "X-Ratelimit-Resource": resource,
        },
    )
    assert module.call("test", "api", "repos/owner/repo/actions/runners").returncode == 1
    assert module.delay("test") == 61
    expected = "GitHub's hourly limit (0 left, resets 1970-01-01 00:17:00 UTC)"
    message = capsys.readouterr().err
    assert expected in message
    assert "requests pause until 1970-01-01 00:17:41 UTC" in message
    # Another client must still see the true source after the hourly window resets.
    clock[0] = 1030
    assert module.delay("other") == 31
    assert expected in capsys.readouterr().err


@pytest.mark.parametrize("status", [403, 429])
def test_explicit_secondary_cause_wins_over_a_short_exhausted_hourly_window(
    host: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    status: int,
) -> None:
    module = _module()
    monkeypatch.setattr(module.time, "time", lambda: 1000)
    _answer(
        host, status=status, exit=1,
        body='{"message":"You have exceeded a secondary rate limit"}',
        headers={
            "X-Ratelimit-Remaining": "0", "X-Ratelimit-Reset": "1020",
            "X-Ratelimit-Resource": "core", "Retry-After": "120",
        },
    )
    assert module.call("test", "api", "repos/owner/repo/actions/runners").returncode == 1
    assert module.delay("test") == 121
    assert f"GitHub's secondary limit ({status} from test)" in capsys.readouterr().err


def test_throttled_telemetry_removes_credentials_and_request_bodies(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "EXAMPLE-LOGIN-SECRET")
    message = "secondary rate limit " + "x" * 220
    _answer(host, status=429, headers={}, body=json.dumps({"message": message}), exit=1)
    arguments = (
        "api", "-X", "POST",
        "https://USERINFO-SECRET@api.github.com/repos/owner/repo/issues?access_token=QUERY-SECRET",
        "-H", "Authorization: Bearer HEADER-SECRET", "--header=Token: INLINE-SECRET",
        "-f", "body=BODY-SECRET", "-Ftitle=TITLE-SECRET", "--input", "INPUT-SECRET",
        "--body=BODY-FLAG-SECRET", "--body-file", "FILE-SECRET",
        "-bINLINE-BODY-SECRET", "--raw-field=body=RAW-BODY-SECRET",
        "--token", "EXAMPLE-LOGIN-SECRET",
    )
    done = _run("call", *arguments)
    assert done.returncode == 1
    log = (host / ".local/state/workflow/github-budget/requests.jsonl").read_text()
    assert "SECRET" not in log
    assert "PRIVATE-REQUEST-BODY" not in log
    row = json.loads(log)
    assert row["message"] == message[:200]
    assert row["arguments"][:3] == ["api", "-X", "POST"]
    assert "repos/owner/repo/issues" in row["arguments"][3]


def test_response_message_does_not_persist_tokens_or_other_body_fields(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "EXAMPLE-LOGIN-SECRET")
    _answer(
        host, status=429, headers={}, exit=1,
        body=json.dumps({
            "message": "secondary rate limit EXAMPLE-LOGIN-SECRET ghp_ExampleSecret123",
            "detail": "PRIVATE-RESPONSE-DETAIL",
        }),
    )
    assert _run("call", "pr", "list").returncode == 1
    log = (host / ".local/state/workflow/github-budget/requests.jsonl").read_text()
    assert "EXAMPLE-LOGIN-SECRET" not in log
    assert "ghp_ExampleSecret123" not in log
    assert "PRIVATE-RESPONSE-DETAIL" not in log
    assert json.loads(log)["message"].startswith("secondary rate limit ")


@pytest.fixture(params=["user", "installation", "client", "multiline-client"])
def primary_limit_message(request: pytest.FixtureRequest) -> str:
    # Synthetic caller identifiers; construct the address rather than record one.
    subject = (
        ".".join(map(str, (192, 0, 2, 1)))
        if "client" in request.param
        else f"{request.param} ID 42424242"
    )
    separator = "\n" if request.param == "multiline-client" else " "
    return f"API rate limit exceeded for{separator}{subject}."


@pytest.mark.parametrize("status", [403, 429])
def test_primary_limit_caller_is_removed_before_telemetry_is_written(
    host: Path, primary_limit_message: str, status: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = json.dumps({"message": primary_limit_message})
    _answer(host, status=status, remaining=0, body=body, exit=1)
    done = _run("call", "pr", "checks", "7")
    assert done.returncode == 1
    assert done.stdout == body
    assert "GitHub's hourly limit (0 left, resets " in done.stderr
    assert _run("ready").returncode == 75
    path = host / ".local/state/workflow/github-budget"
    [row] = [json.loads(line) for line in (path / "requests.jsonl").read_text().splitlines()]
    # A fixed expectation keeps even synthetic caller details out of failure output.
    sanitized = row["message"] == "API rate limit exceeded for [redacted]"
    assert sanitized, "primary-limit caller retained in telemetry"
    assert row["throttled"] is True
    assert row["status"] == status
    _module().report(60)
    [shown] = [
        json.loads(line) for line in capsys.readouterr().out.splitlines()
        if line.startswith("{")
    ]
    assert shown == row


@pytest.mark.parametrize("log_name", ["requests.jsonl", "requests.previous.jsonl"])
def test_report_removes_primary_limit_callers_from_existing_logs(
    host: Path, primary_limit_message: str, log_name: str,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    module = _module()
    monkeypatch.setattr(module.time, "time", lambda: 1000)
    row = {
        "at": 990, "program": "example-app", "requests": 1, "unchanged": 0,
        "core": 1, "graphql": 0, "throttled": True, "status": 403,
        "message": primary_limit_message,
    }
    (module.folder() / log_name).write_text(json.dumps(row) + "\n")
    module.report(60)
    output = capsys.readouterr().out
    assert "example-app\t1\t0\t1\t0" in output
    [shown] = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    sanitized = shown["message"] == "API rate limit exceeded for [redacted]"
    assert sanitized, "primary-limit caller retained in report"
    assert shown == {**row, "message": shown["message"]}


@pytest.mark.parametrize(
    "arguments",
    [
        ("pr", "merge", "7", "--squash", "--body", "BODY-SECRET"),
        ("pr", "create", "--fill", "--body", "BODY-SECRET"),
        ("pr", "comment", "7", "--edit-last", "--body", "BODY-SECRET"),
        ("pr", "create", "-d", "--body", "BODY-SECRET"),
        ("pr", "create", "-f", "--body", "BODY-SECRET"),
        ("pr", "merge", "7", "-d", "--body", "BODY-SECRET"),
        ("pr", "create", "-db", "BODY-SECRET"),
        ("pr", "create", "-fb", "BODY-SECRET"),
        ("pr", "merge", "7", "-sb", "BODY-SECRET"),
        ("pr", "merge", "7", "--squash", "-b", "BODY-SECRET"),
        ("pr", "create", "--fill", "--body-file", "BODY-FILE-SECRET"),
        ("api", "--unknown-switch", "--header", "Token: HEADER-SECRET"),
        ("api", "--unknown-switch", "--raw-field", "body=BODY-SECRET"),
        ("pr", "create", "--body", "--BODY-SECRET"),
    ],
)
def test_boolean_flags_cannot_hide_the_following_sensitive_option(
    host: Path, arguments: tuple[str, ...]
) -> None:
    _answer(host, status=429, headers={}, body='{"message":"Slow down"}', exit=1)
    assert _run("call", *arguments).returncode == 1
    log = (host / ".local/state/workflow/github-budget/requests.jsonl").read_text()
    assert "SECRET" not in log
    assert json.loads(log)["throttled"] is True


def test_report_skips_bad_lines_and_shows_only_throttles_in_its_window(
    host: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    monkeypatch.setattr(module.time, "time", lambda: 1000)
    path = module.folder()
    counts = {"requests": 1, "unchanged": 0, "core": 1, "graphql": 0}
    old = {"at": 800, "program": "old", **counts, "throttled": True, "message": "old limit"}
    recent = {
        "at": 990, "program": "test", **counts, "throttled": True,
        "arguments": ["pr", "list"], "status": 429, "retry_after": "120",
        "message": "secondary rate limit",
    }
    (path / "requests.previous.jsonl").write_text(json.dumps(old) + "\n{broken\n")
    (path / "requests.jsonl").write_text(
        json.dumps(recent) + '\n{"truncated":\n'
        + json.dumps({"at": 995, "program": "other", **counts}) + "\n"
    )
    module.report(60)
    output = capsys.readouterr().out
    assert "test\t1\t0\t1\t0" in output
    assert "other\t1\t0\t1\t0" in output
    assert "Malformed lines skipped: 2" in output
    assert "old limit" not in output
    assert "Throttled requests:" in output
    [shown] = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    assert shown == recent


def test_foreground_wrapper_preserves_binary_downloads(host: Path) -> None:
    fake = host / "bin/gh"
    fake.write_text(
        "#!/usr/bin/env python3\nimport sys\nsys.stdout.buffer.write(b'PK\\xff\\r\\n\\x00')\n"
    )
    result = subprocess.run(
        [sys.executable, str(_HELPER), "foreground", "api", "repos/o/r/actions/artifacts/1/zip"],
        capture_output=True,
        timeout=5,
    )
    assert result.returncode == 0
    assert result.stdout == b"PK\xff\r\n\x00"


def test_low_budget_wake_still_delivers_local_disk_warning(workflow: Workflow) -> None:
    budget = Path(workflow.env["HOME"]) / ".local/state/workflow/github-budget"
    budget.mkdir(parents=True)
    (budget / "budget.json").write_text(
        json.dumps({"core": {"remaining": 499, "reset": 2_000_000_000}})
    )
    workflow.orchestrator("busy")
    df = workflow.bin / "df"
    df.write_text(
        "#!/bin/sh\necho 'Filesystem Inodes IUsed IFree IUse% Mounted on'\n"
        "echo 'tmp 1000 900 100 90% /tmp'\n"
    )
    result = workflow.run_script("wake", env={"WORKFLOW_NOW": "1791914400"})
    assert result.returncode == 0, result.stderr
    assert workflow.calls("gh") == []
    [message] = workflow.sent()
    assert "WARNING above 80%" in message
    assert "Open pull requests: could not be read" in message


@pytest.mark.parametrize("script", ["wake", "tick"])
def test_backoff_keeps_local_warning_delivery(workflow: Workflow, script: str) -> None:
    budget = Path(workflow.env["HOME"]) / ".local/state/workflow/github-budget"
    budget.mkdir(parents=True)
    (budget / "budget.json").write_text(
        json.dumps({"secondary": {"remaining": 0, "reset": 2_000_000_000}})
    )
    workflow.orchestrator("busy")
    (workflow.bin / "df").write_text(
        "#!/bin/sh\necho 'Filesystem Inodes IUsed IFree IUse% Mounted on'\n"
        "echo 'tmp 1000 900 100 90% /tmp'\n"
    )
    done = workflow.run_script(script, env={"WORKFLOW_NOW": "1791914400"})
    assert done.returncode == 0, done.stderr
    assert workflow.calls("gh") == []
    assert "WARNING above 80%" in workflow.sent()[0]


def test_a_budget_pause_still_resends_after_a_usage_reset_and_tells_the_wake(
    workflow: Workflow,
) -> None:
    # Resending needs no GitHub. A pause that lasts until the hourly reset must not hold
    # a session stopped on its usage limit for that hour.
    workflow.add_worktree(7)
    workflow.running("ticket-7")
    workflow.screen(
        "  ⎿  You've hit your session limit · resets 3am (UTC)\n" + "─" * 40 + "\n> \n",
        "ticket-7",
    )
    workflow.orchestrator("idle")
    budget = Path(workflow.env["HOME"]) / ".local/state/workflow/github-budget"
    budget.mkdir(parents=True)
    (budget / "budget.json").write_text(
        json.dumps({"core": {"remaining": 499, "reset": 2_000_000_000}})
    )
    moment = {"WORKFLOW_NOW": "1792119720", "TZ": "UTC"}  # 2026-10-16 03:02 UTC
    done = workflow.run_script("tick", env=moment)
    assert done.returncode == 0, done.stderr
    assert workflow.calls("gh") == []
    assert workflow.calls("tmux ticket-7 send-keys -t =ticket-7: -l ") == [
        "tmux ticket-7 send-keys -t =ticket-7: -l " + instruction("Implement pull request 7")
    ]
    assert any("Sent their instruction again: ticket-7." in sent for sent in workflow.sent())


@pytest.mark.parametrize("run", [False, True])
def test_watch_releases_admission_between_polls(
    host: Path, monkeypatch: pytest.MonkeyPatch, run: bool
) -> None:
    import fcntl

    module = _module()
    if run:
        _answer(host, body='{"status":"in_progress","conclusion":""}')
    else:
        _answer(host, body="CI\tpending\t0\turl\n", exit=8)
    pauses: list[float] = []

    def pause(seconds: float) -> None:
        # Admission's own start-spacing sleeps may occur before the watch pause.
        if seconds < 1:
            return
        pauses.append(seconds)
        for slot in module.folder().glob("call-*.lock"):
            with slot.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if run:
            _answer(host, body='{"status":"completed","conclusion":"failure"}')
        else:
            _answer(host, body="CI\tpass\t1s\turl\n")

    monkeypatch.setattr(module.time, "sleep", pause)
    args = ("run", "watch", "123", "--exit-status") if run else ("pr", "checks", "7", "--watch")
    done = module.call("sessions", *args, background=False)
    assert done.returncode == (1 if run else 0)
    assert len(pauses) == 1
    calls = [json.loads(line) for line in (host / "calls").read_text().splitlines()]
    assert len(calls) == 2
    assert all("watch" not in call and "--watch" not in call for call in calls)


@pytest.mark.parametrize("fail_fast", [False, True])
def test_checks_watch_keeps_waiting_after_a_failure_unless_fail_fast(
    host: Path, monkeypatch: pytest.MonkeyPatch, fail_fast: bool
) -> None:
    module = _module()
    _answer(host, body="Python\tfail\t1s\turl\nWeb\tpending\t0\turl\n", exit=1)

    def pause(seconds: float) -> None:
        if seconds >= 1:
            _answer(host, body="Python\tpass\t1s\turl\nWeb\tpass\t1s\turl\n")

    monkeypatch.setattr(module.time, "sleep", pause)
    flags = ("--fail-fast",) if fail_fast else ()
    done = module.call(
        "sessions",
        "-R",
        "owner/repo",
        "pr",
        "checks",
        "7",
        "--watch",
        *flags,
        background=False,
    )
    assert done.returncode == int(fail_fast)
    calls = [json.loads(line) for line in (host / "calls").read_text().splitlines()]
    assert len(calls) == (1 if fail_fast else 2)
    assert all(call[:4] == ["-R", "owner/repo", "pr", "checks"] for call in calls)


@pytest.mark.parametrize(
    "arguments", [("pr", "create"), ("api", "repos/owner/repo/actions/runners")]
)
@pytest.mark.parametrize("fragmented", [False, True])
def test_interactive_foreground_keeps_terminal_and_filters_debug(
    host: Path, arguments: tuple[str, ...], fragmented: bool
) -> None:
    import pty

    (host / "bin/gh").write_text(
        "#!/usr/bin/env python3\nimport sys\n"
        "assert all(x.isatty() for x in (sys.stdin, sys.stdout, sys.stderr))\n"
        "print('Title?', flush=True)\nanswer = input()\n"
        + (
            "sys.stderr.write('\\x1b'); sys.stderr.flush()\nimport time; time.sleep(0.05)\n"
            "print('[?25h* Request at now', file=sys.stderr)\n"
            if fragmented
            else "print('\\x1b[?25h* Request at now', file=sys.stderr)\n"
        )
        + "print('> Authorization: SECRET', file=sys.stderr)\n"
        "print('< HTTP/2.0 200 OK', file=sys.stderr)\n"
        "print('< X-Ratelimit-Remaining: 4001', file=sys.stderr)\n"
        "print('< X-Ratelimit-Reset: 2000000000', file=sys.stderr)\n"
        "print('< X-Ratelimit-Resource: core', file=sys.stderr)\n"
        "print('* Request took 1ms', file=sys.stderr)\n"
        "print('Created ' + answer, flush=True)\n"
    )
    master, slave = pty.openpty()
    try:
        with subprocess.Popen(
            [sys.executable, str(_HELPER), "foreground", *arguments],
            stdin=slave,
            stdout=slave,
            stderr=subprocess.PIPE,
        ) as process:
            os.close(slave)
            slave = -1
            os.write(master, b"example title\n")
            output = bytearray()
            while True:
                try:
                    part = os.read(master, 4096)
                except OSError:
                    break
                if not part:
                    break
                output.extend(part)
            _, diagnostic = process.communicate(timeout=5)
            assert process.returncode == 0, diagnostic
    finally:
        os.close(master)
        if slave >= 0:
            os.close(slave)
    assert b"Created example title" in output
    assert b"SECRET" not in diagnostic
    state = json.loads((host / ".local/state/workflow/github-budget/budget.json").read_text())
    assert state["core"]["remaining"] == 4001
    key = _module()._cache_key(arguments)
    if key:
        assert not (host / ".local/state/workflow/github-budget" / key).exists()


def test_tick_does_not_repeat_reset_notification_when_wake_hits_backoff(workflow: Workflow) -> None:
    workflow.add_worktree(7)
    workflow.running("ticket-7")
    rule = "─" * 40
    workflow.screen(
        f"You've hit your session limit · resets 4pm (America/New_York)\n{rule}\n> \n{rule}\n",
        "ticket-7",
    )
    workflow.orchestrator("busy")
    gh = workflow.bin / "gh"
    real_gh = gh.with_name("gh-wrapped")
    gh.rename(real_gh)
    budget = Path(workflow.env["HOME"]) / ".local/state/workflow/github-budget/budget.json"
    gh.write_text(
        "#!/usr/bin/env python3\nimport json, os, sys\nfrom pathlib import Path\n"
        "if sys.argv[1:3] == ['pr', 'list'] and '--jq' in sys.argv:\n"
        f"    p = Path({str(budget)!r}); p.parent.mkdir(parents=True, exist_ok=True)\n"
        "    p.write_text(json.dumps({'secondary': {'remaining': 0, 'reset': 2000000000}}))\n"
        f"os.execv({str(real_gh)!r}, [{str(real_gh)!r}, *sys.argv[1:]])\n"
    )
    gh.chmod(0o755)
    done = workflow.run_script("tick", env={"WORKFLOW_NOW": "1791921660", "TZ": "UTC"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert len(workflow.calls("tmux ticket-7 send-keys -t =ticket-7: -l ")) == 1
    [message] = workflow.sent()
    assert "ticket-7" in message
    assert budget.exists()


# The tick's snapshot of the open pull requests (`tick_snapshot.py`), read in pages.
_SNAPSHOT = _ROOT / "scripts/workflow/tick_snapshot.py"
_FIELDS = (
    "number,isDraft,baseRefName,headRefOid,headRefName,statusCheckRollup,mergeable,"
    "mergeStateStatus,state,labels,body"
)
# Answers the single `pr list` call as gh 2.89 does (its GraphQL decoded into Go values, then
# exported), and the paged GraphQL query from the same pull requests. `plan.json` says what an
# ask of the page that starts at an offset does, one entry per ask: "error", "throttle",
# "slow:<seconds>" or "stuck" (the page, and more after it, at the cursor it was asked with).
# `per_pull` is the seconds GitHub takes for each pull request of a page.
_PAGED_GH = """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
root = Path(os.environ['HOME'])
arguments = sys.argv[1:]
pulls = json.loads((root / 'pulls.json').read_text())
plan = json.loads((root / 'plan.json').read_text()) if (root / 'plan.json').exists() else {}
FIELDS = '@FIELDS@'

def text(value):
    return '' if value is None else value

def moment(value):
    return '0001-01-01T00:00:00Z' if value is None else value

def exported(node):
    commits = ((node.get('statusCheckRollup') or {}).get('nodes')) or []
    checks = None
    if commits:
        rollup = ((commits[0] or {}).get('commit') or {}).get('statusCheckRollup') or {}
        checks = []
        for check in ((rollup.get('contexts') or {}).get('nodes')) or []:
            if check['__typename'] == 'CheckRun':
                run = (check.get('checkSuite') or {}).get('workflowRun') or {}
                checks.append({
                    '__typename': 'CheckRun',
                    'name': text(check.get('name')),
                    'workflowName': text((run.get('workflow') or {}).get('name')),
                    'status': text(check.get('status')),
                    'conclusion': text(check.get('conclusion')),
                    'startedAt': moment(check.get('startedAt')),
                    'completedAt': moment(check.get('completedAt')),
                    'detailsUrl': text(check.get('detailsUrl')),
                })
            else:
                checks.append({
                    '__typename': check['__typename'],
                    'context': text(check.get('context')),
                    'state': text(check.get('state')),
                    'targetUrl': text(check.get('targetUrl')),
                    'startedAt': moment(check.get('createdAt')),
                })
    return {
        'number': node['number'],
        'isDraft': node['isDraft'],
        'baseRefName': text(node['baseRefName']),
        'headRefOid': text(node['headRefOid']),
        'headRefName': text(node['headRefName']),
        'statusCheckRollup': checks,
        'mergeable': text(node['mergeable']),
        'mergeStateStatus': text(node['mergeStateStatus']),
        'state': text(node['state']),
        'labels': [
            {key: text(label.get(key)) for key in ('id', 'name', 'description', 'color')}
            for label in node['labels']['nodes']
        ],
        'body': text(node['body']),
    }

if arguments == ['pr', 'list', '--state', 'open', '--limit', '1000', '--json', FIELDS]:
    print(json.dumps([exported(node) for node in pulls]))
    sys.exit(0)
assert arguments[:2] == ['api', 'graphql'], arguments
fields = {}
headers = []
for flag, value in zip(arguments[2::2], arguments[3::2]):
    if flag == '-H':
        headers.append(value)
        continue
    assert flag in ('-f', '-F'), arguments
    key, _, value = value.partition('=')
    fields[key] = (flag, value)
# The headers gh's own GraphQL client sends.
assert headers == [
    'Accept: application/vnd.github.merge-info-preview+json, application/vnd.github.nebula-preview',
    'GraphQL-Features: merge_queue',
], headers
query = fields.pop('query')[1]
assert '\\n' not in query
for wanted in ('states: [OPEN]', 'orderBy: {field: CREATED_AT, direction: DESC}', 'first: $limit',
               'after: $endCursor', 'repository(owner: $owner, name: $repo)'):
    assert wanted in query, wanted
assert fields.pop('owner') == ('-F', '{owner}') and fields.pop('repo') == ('-F', '{repo}')
flag, size = fields.pop('limit')
assert flag == '-F'
size = int(size)
start = 0
if 'endCursor' in fields:
    flag, cursor = fields.pop('endCursor')
    assert flag == '-f' and cursor.startswith('cursor:')
    start = int(cursor.removeprefix('cursor:'))
assert not fields, fields
asked = root / f'asked-{start}'
ask = int(asked.read_text()) if asked.exists() else 0
asked.write_text(str(ask + 1))
began = time.time()
with (root / 'pages.jsonl').open('a') as log:
    log.write(json.dumps({'start': start, 'size': size, 'began': began}) + '\\n')
step = (plan.get(str(start)) or [])[ask:ask + 1]
step = step[0] if step else 'ok'
if step == 'error':
    print('gh: Something went wrong while executing your query.', file=sys.stderr)
    sys.exit(1)
if step == 'throttle':
    print('* Request at now', file=sys.stderr)
    print('< HTTP/2.0 403 Forbidden', file=sys.stderr)
    print('< Retry-After: 60', file=sys.stderr)
    print('', file=sys.stderr)
    print(json.dumps({'message': 'You have exceeded a secondary rate limit.'}), file=sys.stderr)
    print('* Request took 1ms', file=sys.stderr)
    print('gh: You have exceeded a secondary rate limit.', file=sys.stderr)
    sys.exit(1)
if step == 'malformed':
    print(json.dumps({'data': {'repository': {'pullRequests': {
        'nodes': ['not a pull request'], 'pageInfo': {'hasNextPage': False, 'endCursor': None}}}}}))
    sys.exit(0)
if step.startswith('slow:'):
    time.sleep(float(step.removeprefix('slow:')))
nodes = pulls[start:start + size]
time.sleep(plan.get('per_pull', 0) * len(nodes))
more = start + size < len(pulls)
cursor = f'cursor:{start + size}' if nodes else None
if step == 'stuck':
    more, cursor = True, f'cursor:{start}'
print(json.dumps({'data': {'repository': {'pullRequests': {
    'nodes': nodes,
    'pageInfo': {'hasNextPage': more, 'endCursor': cursor},
}}}}))
with (root / 'pages.jsonl').open('a') as log:
    log.write(json.dumps({'start': start, 'size': size, 'began': began, 'ended': time.time()}) + '\\n')
"""


def _nodes(count: int) -> list[dict[str, Any]]:
    """Open pull requests as GitHub's GraphQL gives them, newest first, in every shape gh
    decodes: missing conclusions and times, checks of no workflow, status contexts, a head with
    no rollup, no commit at all, labels without a description."""
    nodes = []
    for index in range(count):
        number = 1000 - index
        kind = index % 6
        contexts: list[dict[str, Any]] = [
            {
                "__typename": "CheckRun",
                "name": "CI result",
                "checkSuite": {"workflowRun": {"workflow": {"name": "CI"}}},
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-12-01T10:00:00Z",
                "completedAt": "2026-12-01T10:05:00Z",
                "detailsUrl": f"https://example.invalid/runs/{number}",
            }
        ]
        if kind == 1:
            contexts.append(
                {
                    "__typename": "CheckRun",
                    "name": "CI: server tests (1 of 8)",
                    "checkSuite": {"workflowRun": None},
                    "status": "IN_PROGRESS",
                    "conclusion": None,
                    "startedAt": "2026-12-01T10:00:00Z",
                    "completedAt": None,
                    "detailsUrl": None,
                }
            )
        if kind == 2:
            contexts.append(
                {
                    "__typename": "StatusContext",
                    "context": "example-app/deploy",
                    "state": "PENDING",
                    "targetUrl": None,
                    "createdAt": "2026-12-01T10:01:00Z",
                    "description": "waiting",
                }
            )
        commits: Any = {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {
            "nodes": contexts, "pageInfo": {"hasNextPage": False, "endCursor": "x"}}}}}]}
        if kind == 3:
            commits = {"nodes": [{"commit": {"statusCheckRollup": None}}]}
        if kind == 4:
            commits = {"nodes": []}
        nodes.append(
            {
                "number": number,
                "isDraft": kind in (0, 4),
                "baseRefName": "main",
                "headRefOid": f"{number:040x}",
                "headRefName": f"ticket/example-{number}",
                "statusCheckRollup": commits,
                "mergeable": "UNKNOWN" if kind == 5 else "MERGEABLE",
                "mergeStateStatus": "BLOCKED" if kind == 5 else "CLEAN",
                "state": "OPEN",
                "labels": {
                    "nodes": [
                        {"id": f"L{number}", "name": "workflow", "description": None,
                         "color": "ededed"}
                    ][: kind % 2],
                    "totalCount": kind % 2,
                },
                "body": f"## Task\n\nTicket {number} for example-app, ü.\n",
            }
        )
    return nodes


@pytest.fixture
def paged(programs_folder: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(programs_folder))
    monkeypatch.delenv("WORKFLOW_GH", raising=False)
    monkeypatch.delenv("WORKFLOW_GITHUB_RAW_GH", raising=False)
    monkeypatch.delenv("WORKFLOW_STEP_ERROR", raising=False)
    bin_folder = programs_folder / "bin"
    bin_folder.mkdir()
    gh = bin_folder / "gh"
    gh.write_text(_PAGED_GH.replace("@FIELDS@", _FIELDS))
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_folder}:{os.environ['PATH']}")
    return programs_folder


def _pulls(home: Path, count: int, **plan: Any) -> dict[str, Any]:
    """Serve `count` open pull requests; the snapshot one `gh pr list` call gives of them."""
    (home / "pulls.json").write_text(json.dumps(_nodes(count)))
    (home / "plan.json").write_text(json.dumps(plan))
    listed = subprocess.run(
        [str(home / "bin/gh"), "pr", "list", "--state", "open", "--limit", "1000",
         "--json", _FIELDS],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return {str(pull["number"]): pull for pull in json.loads(listed.stdout)}


def _pages(home: Path) -> list[dict[str, Any]]:
    """The asks the stand-in answered in full, in order."""
    lines = (home / "pages.jsonl").read_text().splitlines()
    return [row for row in map(json.loads, lines) if "ended" in row]


def _asks(home: Path) -> list[int]:
    lines = (home / "pages.jsonl").read_text().splitlines()
    return [row["start"] for row in map(json.loads, lines) if "ended" not in row]


def _snapshot_module(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(sys, "path", [str(_SNAPSHOT.parent), *sys.path])
    for name in ("tick_snapshot", "github_budget"):
        sys.modules.pop(name, None)
    return importlib.import_module("tick_snapshot")


def _create(home: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SNAPSHOT), "create", str(home / "pulls-snapshot.json")],
        capture_output=True, text=True, timeout=60, env={**os.environ, **env},
    )


def test_the_paged_snapshot_equals_the_single_call_snapshot(paged: Path) -> None:
    single = _pulls(paged, 120)

    done = _create(paged)

    assert done.returncode == 0, done.stderr
    snapshot = json.loads((paged / "pulls-snapshot.json").read_text())
    assert snapshot == single
    # Newest first, as `gh pr list` gives them.
    assert list(snapshot) == list(single)
    assert [(page["start"], page["size"]) for page in _pages(paged)] == [
        (0, 50), (50, 50), (100, 50)
    ]


def test_a_page_that_fails_once_is_tried_again(paged: Path) -> None:
    single = _pulls(paged, 120, **{"50": ["error"]})

    done = _create(paged)

    assert done.returncode == 0, done.stderr
    assert json.loads((paged / "pulls-snapshot.json").read_text()) == single
    assert _asks(paged) == [0, 50, 50, 100]


def test_a_slow_page_beyond_the_timeout_is_retried(
    paged: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    single = _pulls(paged, 120, **{"50": ["slow:20"]})
    snapshot = _snapshot_module(monkeypatch)
    monkeypatch.setattr(snapshot, "PAGE_SECONDS", 3)

    snapshot.create(paged / "pulls-snapshot.json")

    assert json.loads((paged / "pulls-snapshot.json").read_text()) == single
    assert _asks(paged).count(50) == 2


def test_a_page_that_times_out_twice_says_so_once_with_the_reason(
    paged: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _pulls(paged, 120, **{"50": ["slow:20", "slow:20"]})
    snapshot = _snapshot_module(monkeypatch)
    monkeypatch.setattr(snapshot, "PAGE_SECONDS", 3)
    step = paged / "step-error"
    monkeypatch.setenv("WORKFLOW_STEP_ERROR", str(step))

    assert snapshot.main(["create", str(paged / "pulls-snapshot.json")]) == 1

    line = "cannot list the pull requests: timeout: page 2 took over 3 s twice"
    assert capsys.readouterr().err == line + "\n"
    # The tick's error for this step, which the wake names when the tick keeps failing.
    assert step.read_text() == line + "\n"
    assert step.stat().st_mode & 0o077 == 0
    assert not (paged / "pulls-snapshot.json").exists()
    assert _asks(paged).count(50) == 2
    assert 100 not in _asks(paged)


def test_the_whole_list_has_a_deadline_of_its_own(
    paged: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Each page inside its own timeout, but not the three of them inside the list's.
    _pulls(paged, 120, **{start: ["slow:1.5"] for start in ("0", "50", "100")})
    snapshot = _snapshot_module(monkeypatch)
    monkeypatch.setattr(snapshot, "PAGE_SECONDS", 3)
    monkeypatch.setattr(snapshot, "LIST_SECONDS", 2.5)

    assert snapshot.main(["create", str(paged / "pulls-snapshot.json")]) == 1

    err = capsys.readouterr().err
    assert err.startswith("cannot list the pull requests: timeout: "), err
    assert not (paged / "pulls-snapshot.json").exists()


def test_an_answer_that_holds_no_pull_requests_is_a_github_error(paged: Path) -> None:
    _pulls(paged, 20, **{"0": ["malformed", "malformed"]})

    done = _create(paged)

    assert done.returncode == 1
    assert done.stderr == (
        "cannot list the pull requests: GitHub error: page 1 failed twice: "
        "no pull requests in the answer\n"
    )


def test_a_cursor_that_never_moves_is_no_whole_list(paged: Path) -> None:
    # GitHub keeps saying there is a next page and keeps giving the same one: the pull requests
    # after it were never read, and a snapshot without them would call them closed.
    _pulls(paged, 130, **{"50": ["stuck"] * 30})

    done = _create(paged)

    assert done.returncode == 1
    assert done.stderr == (
        "cannot list the pull requests: GitHub error: the list did not end after 21 pages\n"
    )
    assert not (paged / "pulls-snapshot.json").exists()
    assert _asks(paged) == [0] + [50] * 20


def test_checks_are_exported_as_gh_s_own_test_expects(monkeypatch: pytest.MonkeyPatch) -> None:
    # The input and output of gh 2.89's `api/export_pr_test.go`, case "status checks".
    snapshot = _snapshot_module(monkeypatch)
    node = {
        "number": 1, "isDraft": False, "baseRefName": "main", "headRefOid": "a" * 40,
        "headRefName": "example", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
        "state": "OPEN", "body": "", "labels": {"nodes": [], "totalCount": 0},
        "statusCheckRollup": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": [
            {
                "__typename": "CheckRun",
                "name": "mycheck",
                "checkSuite": {"workflowRun": {"workflow": {"name": "myworkflow"}}},
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2020-08-31T15:44:24+02:00",
                "completedAt": "2020-08-31T15:45:24+02:00",
                "detailsUrl": "http://example.com/details",
            },
            {
                "__typename": "StatusContext",
                "context": "mycontext",
                "state": "SUCCESS",
                "createdAt": "2020-08-31T15:44:24+02:00",
                "targetUrl": "http://example.com/details",
            },
        ]}}}}]},
    }

    assert snapshot.exported(node)["statusCheckRollup"] == [
        {
            "__typename": "CheckRun",
            "name": "mycheck",
            "workflowName": "myworkflow",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "startedAt": "2020-08-31T15:44:24+02:00",
            "completedAt": "2020-08-31T15:45:24+02:00",
            "detailsUrl": "http://example.com/details",
        },
        {
            "__typename": "StatusContext",
            "context": "mycontext",
            "state": "SUCCESS",
            "startedAt": "2020-08-31T15:44:24+02:00",
            "targetUrl": "http://example.com/details",
        },
    ]


def test_a_github_error_twice_gives_up_with_github_s_message(paged: Path) -> None:
    _pulls(paged, 120, **{"0": ["error", "error"]})
    step = paged / "step-error"

    done = _create(paged, WORKFLOW_STEP_ERROR=str(step))

    assert done.returncode == 1
    line = (
        "cannot list the pull requests: GitHub error: page 1 failed twice: "
        "gh: Something went wrong while executing your query."
    )
    assert done.stderr == line + "\n"
    assert step.read_text() == line + "\n"
    assert "Traceback" not in done.stderr
    assert _asks(paged) == [0, 0]


def test_a_rate_limit_stops_the_snapshot_at_once_with_its_cause(paged: Path) -> None:
    _pulls(paged, 120, **{"50": ["throttle"]})
    step = paged / "step-error"

    done = _create(paged, WORKFLOW_STEP_ERROR=str(step))

    assert done.returncode == 75
    reason = step.read_text()
    assert reason.startswith(
        "cannot list the pull requests: rate limit: GitHub's secondary limit (403 from tick); "
        "requests pause until "
    ), reason
    assert reason in done.stderr
    # The throttled page is not asked again: the budget keeps its pause.
    assert _asks(paged) == [0, 50]


def test_a_refused_call_names_the_limit_it_waits_for(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    _answer(host, remaining=499)
    module.call("test", "api", "repos/owner/repo/actions/runners")

    with pytest.raises(module.Limited) as refused:
        module.call("test", "api", "repos/owner/repo/actions/runs")

    assert str(refused.value).startswith("GitHub's hourly limit (499 left, resets ")
    assert "requests pause until " in str(refused.value)


def test_300_open_pull_requests_stay_under_the_timeout(
    paged: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 210 open pull requests took 13 to 15 s in one call when GitHub was quick, and more than
    # the 30 s timeout when it was slower: about 0.07 s for each. The test runs ten times as
    # fast, against a timeout ten times as short.
    scale = 10
    slower = 3
    single = _pulls(paged, 300, per_pull=15 / 210 / scale)
    snapshot = _snapshot_module(monkeypatch)
    monkeypatch.setattr(snapshot, "PAGE_SECONDS", snapshot.PAGE_SECONDS / scale)

    snapshot.create(paged / "pulls-snapshot.json")

    assert json.loads((paged / "pulls-snapshot.json").read_text()) == single
    pages = _pages(paged)
    assert len(pages) == 6
    slowest = max(page["ended"] - page["began"] for page in pages)
    # A page fits inside its timeout even when GitHub is three times slower ...
    assert slowest * slower < snapshot.PAGE_SECONDS
    # ... where one call for all 300 would not.
    assert slowest * len(pages) * slower > snapshot.PAGE_SECONDS


def test_a_tick_that_cannot_list_says_why_once_in_the_wake(workflow: Workflow) -> None:
    from workflow.test_notify import _TOKEN, _USER

    keys = workflow.root / "home/agents/.env"
    keys.parent.mkdir(exist_ok=True)
    keys.write_text(f"PUSHOVER_USER={_USER}\nPUSHOVER_TOKEN={_TOKEN}\n")
    folder = workflow.repo / ".local/workflow"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "main-status").write_text("main: green\n")
    workflow.script.with_name("main-status").write_text("#!/bin/bash\nexit 0\n")
    workflow.add_pull_request(7)
    (workflow.state / "fail-gh-list").touch()
    reason = (
        "cannot list the pull requests: GitHub error: page 1 failed twice: "
        "gh: Something went wrong while executing your query."
    )

    for _ in range(4):
        done = workflow.run_script("tick")
        assert done.returncode != 0
        assert reason in done.stderr

    [push] = workflow.pushes()
    assert f"Tick failed 3 runs in a row: {reason}\n" in push.message
