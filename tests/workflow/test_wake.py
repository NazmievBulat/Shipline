"""`wake` gives the orchestrator session a check-in from outside it, and writes what it did."""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from workflow_harness import Workflow, install_shipline
from workflow.test_usage import _ANSWER, _usage_answer
from workflow.test_ci_proof import _github, _python, _receipt, _API, _SQUASH, _TREE

_NEW_YORK = ZoneInfo("America/New_York")


def _at(hour: int, minute: int = 0, day: int = 13) -> dict[str, str]:
    """The clock of the wake, read by the machine's clock in New York."""
    moment = datetime(2026, 10, day, hour, minute, tzinfo=_NEW_YORK)
    return {"WORKFLOW_NOW": str(int(moment.timestamp())), "TZ": "America/New_York"}


@pytest.fixture
def night(workflow: Workflow) -> Workflow:
    """Two sessions run, three pull requests are open, the usage is known."""
    workflow.add_worktree(7)
    workflow.running("ticket-7")
    workflow.add_pull_request(9, draft=False)
    workflow.add_pull_request(12, labels=())
    workflow.usage(76, "2026-10-14T05:10:00+00:00", seven=41)
    return workflow


def _wake(
    workflow: Workflow, *woken: str, at: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return workflow.run_script("wake", *woken, env=at or _at(23, 0))


@pytest.mark.parametrize("reason", ["Codex count full (8/8)", "memory is short", "Codex review reserve (2 places of 8)"])
def test_check_in_names_why_a_machine_start_waited(night: Workflow, reason: str) -> None:
    night.orchestrator("idle")
    pending = night.repo / ".local/workflow/ticket-starts.pending"
    pending.mkdir(parents=True)
    line = f"12 waits: the machine ({reason})"
    (pending / "example.json").write_text(json.dumps({"lines": [line]}))
    done = _wake(night)
    assert done.returncode == 0, done.stderr
    assert any(line in message for message in night.sent())


def test_check_in_ignores_a_legacy_codex_selection_notice(night: Workflow) -> None:
    night.orchestrator("idle")
    notes = night.repo / ".local/workflow"
    pending = notes / "ticket-starts.pending"
    pending.mkdir(parents=True)
    (notes / "machine-pick-12").touch()
    line = "12 waits: the machine (memory is short)"
    (pending / "example.json").write_text(json.dumps({
        "lines": ["started 12 (priority high)", "started 11 (priority medium)", line],
    }))

    done = _wake(night)

    assert done.returncode == 0, done.stderr
    [check_in] = night.sent()
    assert line in check_in
    assert "started 11 (priority medium)" in check_in
    assert "started 12 (priority high)" not in check_in
    assert not list(pending.glob("*.json"))


def _second_repository(workflow: Workflow, *, configured: bool = True) -> Path:
    """One list response, with commit dates at the recorded heads."""
    if configured:
        config = workflow.repo / "shipline.json"
        values = json.loads(config.read_text())
        values["ticket_repository"] = "example-org/example-tool"
        config.write_text(json.dumps(values))
    response = workflow.state / "second-repository.json"
    response.write_text((Path(__file__).with_name("fixtures") / "stalled-tickets.json").read_text())
    workflow.fake("gh-before-stalled", (workflow.bin / "gh").read_text())
    workflow.fake("gh", f'''#!{sys.executable}
import os, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ["api", "graphql"]:
    with Path({str(workflow.state / "second-list-calls")!r}).open("a") as log:
        log.write("list\\n")
    if Path({str(workflow.state / "second-list-fails")!r}).exists():
        sys.exit(1)
    print(Path({str(response)!r}).read_text())
else:
    os.execv({str(workflow.bin / "gh-before-stalled")!r}, ["gh", *args])
''')
    return response


def _second_head(response: Path, *, hours: float, now: int, head: str = "a" * 40,
                 draft: bool = True, branch: str = "ticket/example") -> None:
    date = datetime.fromtimestamp(now - int(hours * 3600), ZoneInfo("UTC"))
    response.write_text(json.dumps({"data": {"repository": {"pullRequests": {
        "nodes": [{"number": 201, "isDraft": draft, "headRefName": branch,
                   "headRefOid": head, "commits": {"nodes": [{"commit": {
                       "oid": head, "committedDate": date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   }}]}}], "pageInfo": {"hasNextPage": False, "endCursor": None},
    }}}}))


@pytest.mark.parametrize("draft", [True, False])
def test_second_repository_stall_is_named_once_per_head(night: Workflow, draft: bool) -> None:
    response = _second_repository(night)
    night.orchestrator("idle")
    now = int(_at(22)["WORKFLOW_NOW"])
    _second_head(response, hours=7, now=now, draft=draft)
    assert _wake(night, at=_at(22)).returncode == 0
    assert "\nstalled: example-org/example-tool#201 (last commit 7 h ago)\n" in night.sent()[-1]
    assert _wake(night, at=_at(23)).returncode == 0
    assert len(night.sent()) == 1
    # Another reason for a check-in must not repeat the same stalled head.
    assert _wake(night, "ticket-7", at=_at(23, 20)).returncode == 0
    assert "stalled:" not in night.sent()[-1]
    # A new commit starts a new six-hour wait.
    _second_head(response, hours=5, now=now, head="b" * 40, draft=draft)
    assert _wake(night, at=_at(23, 40)).returncode == 0
    assert sum("stalled:" in prompt for prompt in night.sent()) == 2
    assert "last commit 6 h ago" in night.sent()[-1]
    assert (night.state / "second-list-calls").read_text().splitlines() == ["list"] * 4


@pytest.mark.parametrize("hours", [-1, 5, 6])
def test_second_repository_fresh_head_is_quiet(night: Workflow, hours: int) -> None:
    response = _second_repository(night)
    night.orchestrator("idle")
    _second_head(response, hours=hours, now=int(_at(23)["WORKFLOW_NOW"]))
    assert _wake(night).returncode == 0
    assert "stalled:" not in night.sent()[-1]


def test_second_repository_new_commit_resets_the_wait(night: Workflow) -> None:
    response = _second_repository(night)
    night.orchestrator("idle")
    now = int(_at(22)["WORKFLOW_NOW"])
    _second_head(response, hours=7, now=now)
    assert _wake(night, at=_at(22)).returncode == 0
    _second_head(response, hours=0, now=now, head="b" * 40)
    assert _wake(night, at=_at(23)).returncode == 0
    assert sum("stalled:" in prompt for prompt in night.sent()) == 1
    assert _wake(night, at=_at(5, day=14)).returncode == 0
    assert "last commit 7 h ago" in night.sent()[-1]
    assert sum("stalled:" in prompt for prompt in night.sent()) == 2


def test_second_repository_is_not_read_without_a_setting(night: Workflow) -> None:
    _second_repository(night, configured=False)
    night.orchestrator("idle")
    assert _wake(night).returncode == 0
    assert not (night.state / "second-list-calls").exists()
    assert "stalled:" not in night.sent()[-1]


def test_second_repository_stalls_from_fixture(night: Workflow) -> None:
    _second_repository(night)
    night.orchestrator("idle")
    at = {"WORKFLOW_NOW": str(int(datetime(2026, 11, 16, 7, tzinfo=ZoneInfo("UTC")).timestamp())),
          "TZ": "UTC"}
    assert _wake(night, at=at).returncode == 0
    [prompt] = night.sent()
    assert "stalled: example-org/example-tool#201 (last commit 21 h ago)" in prompt
    assert "stalled: example-org/example-tool#202 (last commit 22 h ago)" in prompt
    assert "stalled: example-org/example-tool#203 (last commit 22 h ago)" in prompt


@pytest.mark.parametrize("branch", ["fix/example", "ticketish/example"])
def test_second_repository_only_ticket_branches_are_named(night: Workflow, branch: str) -> None:
    response = _second_repository(night)
    night.orchestrator("idle")
    _second_head(response, hours=7, now=int(_at(23)["WORKFLOW_NOW"]), branch=branch)
    assert _wake(night).returncode == 0
    assert "stalled:" not in night.sent()[-1]


def test_second_repository_stall_retries_failed_delivery(night: Workflow) -> None:
    response = _second_repository(night)
    night.orchestrator("idle")
    _second_head(response, hours=7, now=int(_at(22)["WORKFLOW_NOW"]))
    (night.state / "send-fails").touch()
    assert _wake(night, at=_at(22)).returncode == 1
    (night.state / "send-fails").unlink()
    assert _wake(night, at=_at(22, 20)).returncode == 0
    assert "stalled:" in night.sent()[-1]
    sent = len(night.sent())
    assert _wake(night, at=_at(23)).returncode == 0
    assert len(night.sent()) == sent


def test_second_repository_read_failure_does_not_acknowledge_a_stall(night: Workflow) -> None:
    response = _second_repository(night)
    night.orchestrator("idle")
    _second_head(response, hours=7, now=int(_at(22)["WORKFLOW_NOW"]))
    (night.state / "second-list-fails").touch()
    assert _wake(night, at=_at(22)).returncode == 0
    assert "stalled:" not in night.sent()[-1]
    (night.state / "second-list-fails").unlink()
    assert _wake(night, at=_at(22, 20)).returncode == 0
    assert "stalled:" in night.sent()[-1]
    assert (night.state / "second-list-calls").read_text().splitlines() == ["list"] * 2


def test_shadow_second_repository_stall_does_not_acknowledge_delivery(night: Workflow) -> None:
    response = _second_repository(night)
    night.orchestrator("idle")
    _second_head(response, hours=7, now=int(_at(23)["WORKFLOW_NOW"]))
    shadow = night.root / "shadow.log"
    assert _wake(night, at={**_at(23), "SHIPLINE_SHADOW": str(shadow)}).returncode == 0
    assert "stalled: example-org/example-tool#201" in shadow.read_text()
    assert night.sent() == []
    assert _wake(night).returncode == 0
    assert "stalled:" in night.sent()[-1]


def test_parallel_wakes_name_a_second_repository_head_once(night: Workflow) -> None:
    from concurrent.futures import ThreadPoolExecutor

    response = _second_repository(night)
    night.orchestrator("idle")
    _second_head(response, hours=7, now=int(_at(23)["WORKFLOW_NOW"]))
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(_wake, night, "ticket-7") for _ in range(2)]
        results = [call.result() for call in calls]
    assert all(done.returncode == 0 for done in results), [done.stderr for done in results]
    assert sum("stalled:" in prompt for prompt in night.sent()) == 1


def test_second_repository_stall_keeps_ordinary_night_and_idle_rules(night: Workflow) -> None:
    response = _second_repository(night)
    _second_head(response, hours=7, now=int(_at(10)["WORKFLOW_NOW"]))
    night.orchestrator("idle")
    assert _wake(night, at=_at(10)).returncode == 0
    assert not (night.state / "second-list-calls").exists()
    night.orchestrator("busy")
    assert _wake(night, at=_at(22)).returncode == 0
    assert night.sent() == []
    night.orchestrator("idle")
    assert _wake(night, at=_at(23)).returncode == 0
    assert "stalled:" in night.sent()[-1]


@pytest.mark.parametrize("commit", [None, {"oid": "b" * 40, "committedDate": "2026-10-13T00:00:00Z"},
                                   {"oid": "a" * 40, "committedDate": "unknown"}])
def test_second_repository_missing_or_mismatched_dates_are_quiet(
    night: Workflow, commit: dict[str, str] | None,
) -> None:
    response = _second_repository(night)
    night.orchestrator("idle")
    _second_head(response, hours=7, now=int(_at(23)["WORKFLOW_NOW"]))
    data = json.loads(response.read_text())
    data["data"]["repository"]["pullRequests"]["nodes"][0]["commits"]["nodes"] = (
        [{"commit": commit}] if commit else []
    )
    response.write_text(json.dumps(data))
    assert _wake(night).returncode == 0
    assert "stalled:" not in night.sent()[-1]


def test_second_repository_list_pages_need_no_per_ticket_reads(night: Workflow) -> None:
    response = _second_repository(night)
    night.orchestrator("idle")
    _second_head(response, hours=7, now=int(_at(23)["WORKFLOW_NOW"]))
    first = json.loads(response.read_text())
    first["data"]["repository"]["pullRequests"]["pageInfo"] = {
        "hasNextPage": True, "endCursor": "example-cursor",
    }
    second = json.loads(response.read_text())
    second["data"]["repository"]["pullRequests"]["nodes"][0]["number"] = 202
    response.write_text(json.dumps(first) + "\n" + json.dumps(second))
    assert _wake(night).returncode == 0
    [prompt] = night.sent()
    assert "stalled: example-org/example-tool#201" in prompt
    assert "stalled: example-org/example-tool#202" in prompt
    assert (night.state / "second-list-calls").read_text().splitlines() == ["list"]


def test_check_in_lists_a_codex_worker_idle_on_its_own_job(night: Workflow) -> None:
    night.notes(7).mkdir(parents=True, exist_ok=True)
    for suffix in ("codex", "job-wait", "bridge-stopped"):
        (night.notes(7) / f"ticket-7.{suffix}").touch()
    night.running("codex-7")
    night.screen("• Waiting for the background job.\n\n› \n", "codex-7")
    night.orchestrator("idle")

    done = _wake(night)

    assert done.returncode == 0, done.stderr
    assert "Sessions: ticket-7 idle." in night.sent()[-1]


def _idle_holding(workflow: Workflow, hour: int = 10, minute: int = 0) -> Path:
    """An ordinary idle worker holds two tickets in the latest start snapshot."""
    workflow.orchestrator("busy")
    notes = workflow.notes(7)
    notes.mkdir(parents=True, exist_ok=True)
    idle = notes / "ticket-7.idle"
    idle.touch()
    moment = int(_at(hour, minute)["WORKFLOW_NOW"])
    os.utime(idle, (moment, moment))
    (workflow.repo / ".local/workflow/start-status.json").write_text(json.dumps({
        "12": "12 waits: shares scripts/workflow/wake with 7",
        "9": "9 waits: shares tests/workflow/test_wake.py with 7",
    }))
    return idle


@pytest.mark.parametrize("hour", [10, 22])
def test_idle_worker_holding_tickets_is_reported_after_one_hour(
    night: Workflow, hour: int,
) -> None:
    _idle_holding(night, hour)
    assert _wake(night, at=_at(hour, 59)).returncode == 0
    assert night.sent() == []
    assert _wake(night, at=_at(hour + 1)).returncode == 0
    [prompt] = night.sent()
    assert "\nidle and holding: ticket-7 (60 min) holds 9, 12\n" in prompt


def test_wake_reports_the_wait_and_each_idle_holder(night: Workflow) -> None:
    idle = _idle_holding(night)
    night.add_worktree(8)
    night.running("ticket-8")
    notes = night.notes(8)
    notes.mkdir(parents=True, exist_ok=True)
    second = notes / "ticket-8.idle"
    second.touch()
    os.utime(second, (idle.stat().st_mtime, idle.stat().st_mtime))
    state = night.repo / ".local/workflow"
    line = "9 waits: shares src/app.py with 7, 8"
    (state / "start-status.json").write_text(json.dumps({"9": line}))
    pending = state / "ticket-starts.pending"
    pending.mkdir()
    (pending / "example.json").write_text(json.dumps({"lines": [line]}))

    done = _wake(night, at=_at(11))

    assert done.returncode == 0, done.stderr
    [prompt] = night.sent()
    assert f"Ticket starts by the tick: {line}." in prompt
    assert "idle and holding: ticket-7 (60 min) holds 9" in prompt
    assert "idle and holding: ticket-8 (60 min) holds 9" in prompt


def test_idle_worker_holding_tickets_is_reported_once_per_idle_stretch(night: Workflow) -> None:
    idle = _idle_holding(night)
    for hour, minute in [(11, 0), (11, 6), (11, 30), (12, 0)]:
        assert _wake(night, at=_at(hour, minute)).returncode == 0
    assert len(night.sent()) == 1
    # A complete working turn between wakes creates a new idle stretch too.
    idle.unlink()
    idle.touch()
    moment = int(_at(12)["WORKFLOW_NOW"])
    os.utime(idle, (moment, moment))
    assert _wake(night, at=_at(12, 59)).returncode == 0
    assert len(night.sent()) == 1
    assert _wake(night, at=_at(13)).returncode == 0
    assert len(night.sent()) == 2
    assert "idle and holding: ticket-7 (60 min) holds 9, 12" in night.sent()[-1]


@pytest.mark.parametrize("first_hour", [7, 11])
def test_idle_hold_is_named_again_at_the_first_morning_look(
    night: Workflow, first_hour: int,
) -> None:
    _idle_holding(night, first_hour - 1)
    assert _wake(night, at=_at(first_hour)).returncode == 0
    # Midnight is not a new morning, nor is a routine look just before 08:00.
    for hour, minute in [(0, 0), (7, 59)]:
        assert _wake(night, at=_at(hour, minute, day=14)).returncode == 0
    assert len(night.sent()) == 1
    assert _wake(night, at=_at(8, day=14)).returncode == 0
    assert len(night.sent()) == 2
    assert "idle and holding: ticket-7 (" in night.sent()[-1]
    for hour, minute in [(8, 1), (8, 6), (9, 0), (19, 0), (23, 0)]:
        assert _wake(night, at=_at(hour, minute, day=14)).returncode == 0
    assert len(night.sent()) == 2


def test_idle_hold_first_seen_in_the_morning_is_named_once(night: Workflow) -> None:
    _idle_holding(night, 7)
    for hour, minute in [(8, 0), (8, 6), (9, 0), (11, 0)]:
        assert _wake(night, at=_at(hour, minute)).returncode == 0
    assert len(night.sent()) == 1


@pytest.mark.parametrize("end", ["waiters-cleared", "holder-exits", "background-job", "busy"])
def test_ended_hold_is_not_named_again_next_morning(night: Workflow, end: str) -> None:
    idle = _idle_holding(night)
    assert _wake(night, at=_at(11)).returncode == 0
    if end == "waiters-cleared":
        (night.repo / ".local/workflow/start-status.json").write_text("{}")
    elif end == "holder-exits":
        (night.state / "tmux/ticket-7").unlink()
    elif end == "background-job":
        idle.with_suffix(".job-wait").touch()
    else:
        idle.unlink()
    assert _wake(night, at=_at(8, day=14)).returncode == 0
    assert len(night.sent()) == 1


def test_morning_hold_retries_failed_delivery_and_reports_at_a_late_first_look(night: Workflow) -> None:
    _idle_holding(night)
    assert _wake(night, at=_at(11)).returncode == 0
    (night.state / "send-fails").touch()
    assert _wake(night, at=_at(10, day=14)).returncode == 1
    (night.state / "send-fails").unlink()
    assert _wake(night, at=_at(10, 6, day=14)).returncode == 0
    assert "idle and holding: ticket-7 (1446 min) holds 9, 12" in night.sent()[-1]
    delivered = len(night.sent())
    assert _wake(night, at=_at(10, 12, day=14)).returncode == 0
    assert len(night.sent()) == delivered


def test_parallel_morning_wakes_report_the_hold_once(night: Workflow) -> None:
    from concurrent.futures import ThreadPoolExecutor

    _idle_holding(night)
    assert _wake(night, at=_at(11)).returncode == 0
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(_wake, night, "ticket-7", at=_at(8, day=14)) for _ in range(2)]
        results = [call.result() for call in calls]
    assert all(done.returncode == 0 for done in results), [done.stderr for done in results]
    assert sum("idle and holding:" in message for message in night.sent()) == 2


def test_old_idle_hold_receipt_rearms_in_the_morning_only(night: Workflow) -> None:
    _idle_holding(night)
    assert _wake(night, at=_at(11)).returncode == 0
    receipt = night.repo / ".local/workflow/wake-idle-holding.sent/ticket-7"
    receipt.write_text(receipt.read_text().splitlines()[0] + "\n")
    assert _wake(night, at=_at(23)).returncode == 0
    assert _wake(night, at=_at(7, 59, day=14)).returncode == 0
    assert len(night.sent()) == 1
    assert _wake(night, at=_at(8, day=14)).returncode == 0
    assert len(night.sent()) == 2
    assert _wake(night, at=_at(8, 6, day=14)).returncode == 0
    assert len(night.sent()) == 2


def test_shadow_morning_hold_does_not_acknowledge_real_delivery(night: Workflow) -> None:
    _idle_holding(night)
    assert _wake(night, at=_at(11)).returncode == 0
    shadow = night.root / "shadow.log"
    done = _wake(night, at={**_at(8, day=14), "SHIPLINE_SHADOW": str(shadow)})
    assert done.returncode == 0, done.stderr
    assert "idle and holding:" in shadow.read_text()
    assert len(night.sent()) == 1
    assert _wake(night, at=_at(8, day=14)).returncode == 0
    assert len(night.sent()) == 2


@pytest.mark.parametrize("source", ["pushed", "stop-message", "codex-turn.json", "answered", "unrelated"])
def test_idle_hold_quotes_only_the_current_question(night: Workflow, source: str) -> None:
    idle = _idle_holding(night)
    notes = night.notes(7)
    message = "Approve the shared-file change?\nReply 1 or 2"
    _stop(night, "ticket-7", message, _at(10))
    for suffix in ("pushed", "stop-message", "codex-turn.json"):
        saved = notes / f"ticket-7.{suffix}"
        if saved.exists():
            saved.unlink()
    if source == "codex-turn.json":
        (notes / f"ticket-7.{source}").write_text(json.dumps({"last-assistant-message": message}))
    elif source in ("pushed", "stop-message"):
        (notes / f"ticket-7.{source}").write_text(message + "\n")
    elif source == "answered":
        (notes / "ticket-7.asking").unlink()
        (notes / "ticket-7.pushed").write_text(message + "\n")
    else:
        (notes / "ticket-7.stop-message").write_text("An unrelated progress report.\n")
    moment = int(_at(10)["WORKFLOW_NOW"])
    os.utime(idle, (moment, moment))
    done = _wake(night, at=_at(11))
    assert done.returncode == 0, done.stderr
    line = next(line for line in night.sent()[-1].splitlines() if line.startswith("idle and holding:"))
    if source in ("answered", "unrelated"):
        assert "; question:" not in line
    else:
        assert line.endswith("; question: Approve the shared-file change?")
        assert "Reply 1 or 2" not in line


def test_idle_hold_keeps_the_bridge_question_after_a_failed_push_and_progress(night: Workflow) -> None:
    idle = _idle_holding(night)
    notes = night.notes(7)
    (notes / "ticket-7.codex").touch()
    message = "Approve the shared-file change?\nReply 1 or 2."
    native = notes / "ticket-7.codex-turn.json"
    native.write_text(json.dumps({"last-assistant-message": message}))
    (night.state / "pushover-fails").touch()
    _stop(night, "ticket-7", message, _at(10))
    assert not (notes / "ticket-7.pushed").exists()
    (night.state / "pushover-fails").unlink()
    done = night.notify(
        {"hook_event_name": "UserPromptSubmit", "prompt": "What is the status?"}, session="ticket-7",
    )
    assert done.returncode == 0, done.stderr
    assert json.loads((notes / "ticket-7.codex-followed-up").read_text())["last-assistant-message"] == message
    progress = "The checks are still running."
    native.write_text(json.dumps({"last-assistant-message": progress}))
    _stop(night, "ticket-7", progress, _at(10, 2))
    moment = int(_at(10, 2)["WORKFLOW_NOW"])
    os.utime(idle, (moment, moment))
    done = _wake(night, at=_at(11, 2))
    assert done.returncode == 0, done.stderr
    assert "idle and holding: ticket-7 (60 min) holds 9, 12; question: Approve the shared-file change?\n" in night.sent()[-1]


@pytest.mark.parametrize("stamp", ["2026-03-08", "2026-11-01"])
def test_idle_hold_morning_uses_local_calendar_across_clock_changes(night: Workflow, stamp: str) -> None:
    idle = _idle_holding(night)

    def clock(day: str, hour: int, minute: int = 0) -> dict[str, str]:
        moment = datetime.fromisoformat(day).replace(hour=hour, minute=minute, tzinfo=_NEW_YORK)
        return {"WORKFLOW_NOW": str(int(moment.timestamp())), "TZ": "America/New_York"}

    day = datetime.fromisoformat(stamp)
    prior = (day - timedelta(days=1)).date().isoformat()
    moment = int(clock(prior, 22)["WORKFLOW_NOW"])
    os.utime(idle, (moment, moment))
    assert _wake(night, at=clock(prior, 23)).returncode == 0
    assert _wake(night, at=clock(stamp, 7, 59)).returncode == 0
    assert len(night.sent()) == 1
    assert _wake(night, at=clock(stamp, 8)).returncode == 0
    assert len(night.sent()) == 2
    assert _wake(night, at=clock(stamp, 9)).returncode == 0
    assert len(night.sent()) == 2


def test_idle_holding_log_mornings_include_the_open_question(night: Workflow) -> None:
    evidence = (Path(__file__).parent / "fixtures/idle-holding.log").read_text()
    entries = re.findall(
        r"^(2026-03-\d+ \d+:\d+:\d+)  every 20 minutes\n(.*?)(?=^2026-|\Z)",
        evidence, re.M | re.S,
    )
    assert len(entries) == 5
    night.add_worktree(40)
    night.running("ticket-40")
    night.orchestrator("busy")
    notes = night.notes(40)
    notes.mkdir(parents=True, exist_ok=True)
    question = "Approve the shared-file change?"
    first = int(datetime.fromisoformat(entries[0][0]).replace(tzinfo=_NEW_YORK).timestamp())
    _stop(night, "ticket-40", question + "\nReply 1 or 2", {"WORKFLOW_NOW": str(first - 375 * 60)})
    (night.repo / ".local/workflow/start-status.json").write_text(json.dumps({
        str(number): f"{number} waits: shares scripts/workflow/wake with 40"
        for number in (31, 45, 46)
    }))
    notices = []
    for stamp, body in entries:
        moment = int(datetime.fromisoformat(stamp).replace(tzinfo=_NEW_YORK).timestamp())
        reported = re.search(r"idle and holding: ticket-40 \((\d+) min\)", body)
        if reported:
            idle = notes / "ticket-40.idle"
            idle.touch()
            since = moment - int(reported[1]) * 60
            os.utime(idle, (since, since))
        before = len(night.sent())
        done = _wake(night, at={"WORKFLOW_NOW": str(moment), "TZ": "America/New_York"})
        assert done.returncode == 0, done.stderr
        notices.append([message for message in night.sent()[before:] if "idle and holding:" in message])
    assert [len(messages) for messages in notices] == [1, 1, 0, 1, 1]
    for messages in notices:
        for message in messages:
            assert re.search(
                rf"idle and holding: ticket-40 \(\d+ min\) holds 31, 45, 46; question: {re.escape(question)}\n",
                message,
            )
            assert "Reply 1 or 2" not in message


@pytest.mark.parametrize("note", ["waiting", "job-wait", "checks-wait"])
def test_idle_worker_waiting_for_its_own_job_is_not_reported(
    night: Workflow, note: str,
) -> None:
    idle = _idle_holding(night)
    idle.with_suffix("." + note).touch()
    assert _wake(night, at=_at(12)).returncode == 0
    assert night.sent() == []


def test_notify_waiting_worker_holding_tickets_is_not_reported(night: Workflow) -> None:
    idle = _idle_holding(night)
    idle.unlink()
    assert night.run_script("notify", "waiting", env={"WORKFLOW_SESSION": "ticket-7"}).returncode == 0
    assert night.notify({
        "hook_event_name": "Stop", "last_assistant_message": "Waiting for the job.",
    }, session="ticket-7").returncode == 0
    assert idle.with_suffix(".job-wait").exists()
    assert _wake(night, at=_at(12)).returncode == 0
    assert night.sent() == []


@pytest.mark.parametrize("case", ["busy", "ended", "unrelated", "historical", "hot-path"])
def test_only_current_file_waits_on_a_running_idle_worker_are_reported(
    night: Workflow, case: str,
) -> None:
    idle = _idle_holding(night)
    status = night.repo / ".local/workflow/start-status.json"
    if case == "busy":
        idle.unlink()
    elif case == "ended":
        (night.state / "tmux/ticket-7").unlink()
    elif case == "historical":
        pending = status.parent / "ticket-starts.pending"
        pending.mkdir()
        (pending / "example.json").write_text(json.dumps({
            "lines": list(json.loads(status.read_text()).values()),
        }))
        status.write_text("{}")
    else:
        reason = ("shares scripts/workflow/wake with 8" if case == "unrelated"
                  else "hot path scripts/workflow/** with 7")
        status.write_text(json.dumps({"9": f"9 waits: {reason}"}))
    assert _wake(night, at=_at(12)).returncode == 0
    assert night.sent() == []


def test_idle_holding_notice_retries_failed_delivery(night: Workflow) -> None:
    _idle_holding(night)
    (night.state / "send-fails").touch()
    assert _wake(night, at=_at(11)).returncode == 1
    (night.state / "send-fails").unlink()
    assert _wake(night, at=_at(11, 6)).returncode == 0
    assert "idle and holding: ticket-7 (66 min) holds 9, 12" in night.sent()[-1]
    sent = len(night.sent())
    assert _wake(night, at=_at(11, 12)).returncode == 0
    assert len(night.sent()) == sent


def test_shadow_idle_holding_notice_does_not_acknowledge_delivery(night: Workflow) -> None:
    _idle_holding(night)
    shadow = night.root / "shadow.log"
    assert _wake(night, at={**_at(11), "SHIPLINE_SHADOW": str(shadow)}).returncode == 0
    assert "idle and holding: ticket-7 (60 min) holds 9, 12" in shadow.read_text()
    assert night.sent() == []
    assert _wake(night, at=_at(11)).returncode == 0
    assert "idle and holding: ticket-7 (60 min) holds 9, 12" in night.sent()[-1]


def test_changing_waiters_does_not_repeat_the_same_idle_stretch(night: Workflow) -> None:
    _idle_holding(night)
    assert _wake(night, at=_at(11)).returncode == 0
    status = night.repo / ".local/workflow/start-status.json"
    status.write_text("{}")
    assert _wake(night, at=_at(11, 6)).returncode == 0
    status.write_text(json.dumps({"15": "15 waits: shares scripts/workflow/wake with 7"}))
    assert _wake(night, at=_at(11, 12)).returncode == 0
    assert len(night.sent()) == 1


def test_parallel_wakes_report_an_idle_holding_stretch_once(night: Workflow) -> None:
    from concurrent.futures import ThreadPoolExecutor

    _idle_holding(night)
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(_wake, night, "ticket-7", at=_at(11)) for _ in range(2)]
        results = [call.result() for call in calls]
    assert all(done.returncode == 0 for done in results), [done.stderr for done in results]
    assert sum("idle and holding:" in message for message in night.sent()) == 1


@pytest.mark.parametrize("snapshot", [False, True])
@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("change", ["waiters-cleared", "holder-exits", "background-job-started", "unchanged"])
def test_idle_holding_state_changes_while_delivery_lock_is_held(
    phone: Workflow, change: str, closed: bool, snapshot: bool,
) -> None:
    import fcntl
    import time
    from concurrent.futures import ThreadPoolExecutor

    idle = _idle_holding(phone)
    if closed:
        _close_orchestrator(phone)
    env = _at(12)
    if snapshot:
        cached = phone.root / "sessions.txt"
        listed = phone.run_script("session", "list")
        assert listed.returncode == 0, listed.stderr
        assert "ticket-7" in listed.stdout
        cached.write_text(listed.stdout)
        env["WORKFLOW_SESSION_SNAPSHOT"] = str(cached)
    lock = phone.repo / ".local/workflow/wake-phone.lock"
    with lock.open("w") as stream, ThreadPoolExecutor(max_workers=1) as pool:
        fcntl.flock(stream, fcntl.LOCK_EX)
        call = pool.submit(_wake, phone, at=env)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if phone.wake_log.exists() and "every 20 minutes" in phone.wake_log.read_text():
                break
            time.sleep(0.02)
        else:
            fcntl.flock(stream, fcntl.LOCK_UN)
            pytest.fail("Wake did not reach delivery before deadline")
        if change == "waiters-cleared":
            (lock.parent / "start-status.json").write_text("{}")
        elif change == "holder-exits":
            # A terminal/server exit leaves the idle marker behind.
            result = subprocess.run(
                ["tmux", "-L", "ticket-7", "kill-server"], env=phone.env,
                capture_output=True, text=True, timeout=5,
            )
            assert result.returncode == 0, result.stderr
            assert idle.exists()
        elif change == "background-job-started":
            idle.with_suffix(".job-wait").touch()
        fcntl.flock(stream, fcntl.LOCK_UN)
        done = call.result()
        assert done.returncode == 0, done.stderr
    notices = [message for message in phone.sent() if "idle and holding:" in message]
    notices += [push.message for push in phone.pushes() if "idle and holding:" in push.message]
    receipt = lock.parent / "wake-idle-holding.sent/ticket-7"
    if change == "unchanged":
        assert len(notices) == 1
        assert "idle and holding: ticket-7 (120 min) holds 9, 12" in notices[0]
        assert receipt.exists() == (not closed)
    else:
        assert notices == [], "Do not report a holder after its session or wait has ended"
        assert not receipt.exists()
        assert list((lock.parent / "wake-phone.sent").iterdir()) == []


def test_closed_orchestrator_rings_idle_holding_once_then_delivers_to_session(phone: Workflow) -> None:
    _idle_holding(phone)
    _close_orchestrator(phone)
    for minute in (0, 6, 12):
        assert _wake(phone, at=_at(11, minute)).returncode == 0
    assert [push.message for push in phone.pushes()] == [
        "Orchestrator is not open.\nidle and holding: ticket-7 (60 min) holds 9, 12",
    ]
    phone.orchestrator("busy")
    assert _wake(phone, at=_at(11, 18)).returncode == 0
    assert "idle and holding: ticket-7 (78 min) holds 9, 12" in phone.sent()[-1]
    assert _wake(phone, at=_at(11, 24)).returncode == 0
    assert len(phone.sent()) == 1
    assert len(phone.pushes()) == 1


def test_closed_orchestrator_gets_one_idle_hold_push_each_morning(phone: Workflow) -> None:
    _idle_holding(phone)
    _close_orchestrator(phone)
    assert _wake(phone, at=_at(11)).returncode == 0
    assert _wake(phone, at=_at(23)).returncode == 0
    assert _wake(phone, at=_at(7, 59, day=14)).returncode == 0
    assert len(phone.pushes()) == 1
    for minute in (0, 6, 12):
        assert _wake(phone, at=_at(8, minute, day=14)).returncode == 0
    assert len(phone.pushes()) == 2
    assert "idle and holding: ticket-7 (1320 min) holds 9, 12" in phone.pushes()[-1].message
    phone.orchestrator("busy")
    assert _wake(phone, at=_at(8, 18, day=14)).returncode == 0
    assert "idle and holding:" in phone.sent()[-1]
    assert _wake(phone, at=_at(8, 24, day=14)).returncode == 0
    assert len(phone.sent()) == 1


@pytest.mark.parametrize("git_environment", [False, True])
def test_check_in_names_the_installed_shipline_commit(night: Workflow, git_environment: bool) -> None:
    home = install_shipline(night)
    sha = subprocess.run(
        ["git", "-C", str(home), "rev-parse", "--short", "HEAD"],
        env=night.env, capture_output=True, text=True, check=True,
    ).stdout.strip()
    night.orchestrator("idle")
    env = _at(23, 0)
    if git_environment:
        env.update(GIT_DIR=str(night.repo / ".git"), GIT_WORK_TREE=str(night.repo))
    done = _wake(night, at=env)
    assert done.returncode == 0, done.stderr
    assert f"shipline: {sha}" in night.sent()[-1]
    subprocess.run(
        ["git", "-C", str(home), "commit", "--quiet", "--allow-empty", "-m", "fix: next"],
        env=night.env, capture_output=True, text=True, check=True,
    )
    next_sha = subprocess.run(
        ["git", "-C", str(home), "rev-parse", "--short", "HEAD"],
        env=night.env, capture_output=True, text=True, check=True,
    ).stdout.strip()
    done = _wake(night, at=_at(23, 21))
    assert done.returncode == 0, done.stderr
    assert len(night.sent()) == 2
    assert f"shipline: {next_sha}" in night.sent()[-1]


def test_git_repair_is_delivered_once_in_daylight_even_when_busy(night: Workflow) -> None:
    night.orchestrator("busy")
    pending = night.repo / ".local/workflow/git-repair.pending"
    pending.mkdir(parents=True)
    line = "git repository repair: moved 1 empty object files to .local/workflow/git-repairs/example"
    event = pending / "example.json"
    event.write_text(json.dumps({"line": line}))
    (night.state / "send-fails").touch()
    assert _wake(night, at=_at(12, 0)).returncode == 1
    assert event.exists()
    (night.state / "send-fails").unlink()
    assert _wake(night, at=_at(12, 6)).returncode == 0
    assert line in night.sent()[-1]
    assert not event.exists()
    assert (night.repo / ".local/workflow/git-repair.sent/example.json").exists()
    sent = len(night.sent())
    _wake(night, at=_at(12, 12))
    assert len(night.sent()) == sent


def _savings_day(workflow: Workflow) -> None:
    """One merged PR, three ready/push/refresh runs, a duplicate ID and a skipped draft."""
    groups = ["images", "browser_whole", "server_whole"]
    (workflow.repo / "shipline.json").write_text(json.dumps({"checks": {"prefix_only": groups}}))
    sources = [
        {"workflow": "ci", "run": 20, "jobs": ["CI: server tests"]},
        {"workflow": "e2e", "run": 30, "jobs": ["playwright"]},
        {"workflow": "images", "run": 40, "jobs": ["Docker images: build", "Docker images: image tests"]},
    ]
    data = _github(_receipt(sources=sources))
    ok = {"status": "completed", "conclusion": "success"}
    data[f"{_API}/actions/runs/40"] = {
        **data[f"{_API}/actions/runs/30"], "id": 40, "path": ".github/workflows/images.yml",
    }
    data[f"{_API}/actions/runs/40/jobs?per_page=100"] = {"jobs": [
        {"id": 41, "name": "Docker images: what to run", **ok},
        {"id": 42, "name": "Docker images: build", **ok},
        {"id": 43, "name": "Docker images: image tests", **ok},
    ]}
    data[f"{_API}/check-runs/41/annotations?per_page=100"] = [{"title": "Files tested", "message": _TREE}]
    for run in (20, 30, 40):
        data[f"{_API}/actions/runs/{run}"].update(
            event="workflow_dispatch", head_branch="workflow/merge-batch-example")
    for run, durations in [(20, [0, 5, 5, 0, 0, 0]), (30, [0, 12]), (40, [0, 5, 7])]:
        for job, minutes in zip(data[f"{_API}/actions/runs/{run}/jobs?per_page=100"]["jobs"], durations):
            job.update(runner_name="example-runner", started_at="2026-10-12T10:00:00Z",
                       completed_at=f"2026-10-12T10:{minutes:02d}:00Z")
    data[f"{_API}/pulls/7"] = {
        "merged_at": "2026-10-12T18:00:00Z", "created_at": "2026-10-11T09:00:00Z",
        "merge_commit_sha": _SQUASH, "head": {"ref": "ticket/seven"}, "base": {"ref": "main"},
    }
    runs = []
    for run, deferred in [(100, groups), (200, ["images", "server_whole"]),
                          (300, ["browser_whole"]), (400, [])]:
        runs.append({"id": run, "head_branch": "ticket/seven", "event": "pull_request",
                     "created_at": "2026-10-12T11:00:00Z", "pull_requests": [{"number": 7}],
                     "head_repository": {"full_name": "example-org/example-app"}})
        data[f"{_API}/actions/runs/{run}/jobs?per_page=100"] = {"jobs": [
            {"id": run + 1, "name": "CI: what to run", **ok,
             "conclusion": "success" if deferred else "skipped"}
        ]}
        data[f"{_API}/check-runs/{run + 1}/annotations?per_page=100"] = [
            {"title": "Prefix-only groups", "message": json.dumps(deferred)}
        ]
    data["pr-runs"] = {"workflow_runs": [*runs, runs[0]]}
    fixture = workflow.state / "savings.json"
    fixture.write_text(json.dumps(data))
    workflow.fake("gh-before-savings", (workflow.bin / "gh").read_text())
    workflow.fake("gh", f'''#!{sys.executable}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "api":
    path = args[-1]
    data = json.loads(Path({str(fixture)!r}).read_text())
    if path.startswith("search/issues?"):
        print(json.dumps({{"total_count": 1, "items": [{{"number": 7}}]}}))
    elif "/actions/workflows/ci.yml/runs?branch=" in path:
        print(json.dumps(data["pr-runs"]))
    elif path in data:
        print(json.dumps(data[path]))
    else:
        sys.exit("unexpected savings API request")
else:
    os.execv({str(workflow.bin / "gh-before-savings")!r}, ["gh", *args])
''')


def test_daily_prefix_savings_from_merged_proof_counts_only_avoided_runs(night: Workflow) -> None:
    _savings_day(night)
    night.orchestrator("idle")
    done = _wake(night, at=_at(3, 0))
    assert done.returncode == 0, done.stderr
    line = ("Prefix-only runner minutes saved (2026-10-12 UTC): images 24.00; "
            "browser_whole 24.00; server_whole 20.00; total 68.00.")
    assert line in night.sent()[-1]


def test_a_shadow_wake_keeps_no_savings_report_and_the_real_wake_still_sends_it(
    night: Workflow,
) -> None:
    _savings_day(night)
    night.orchestrator("idle")
    shadow = night.root / "shadow.log"
    done = night.run_script("wake", env={**_at(3, 0), "SHIPLINE_SHADOW": str(shadow)})
    assert done.returncode == 0, done.stderr
    state = night.repo / ".local/workflow"
    assert not list(state.glob("prefix-savings*"))
    assert "Prefix-only runner minutes saved" not in shadow.read_text()
    assert _wake(night, at=_at(3, 0)).returncode == 0
    assert "saved (2026-10-12 UTC): images 24.00" in night.sent()[-1]


def test_daily_prefix_savings_retries_delivery_then_sends_once(night: Workflow) -> None:
    _savings_day(night)
    night.orchestrator("idle")
    (night.state / "send-fails").touch()
    first = _wake(night, at=_at(3, 0))
    assert first.returncode == 1
    (night.state / "send-fails").unlink()
    done = _wake(night, at=_at(3, 21))
    assert done.returncode == 0, done.stderr
    line = ("Prefix-only runner minutes saved (2026-10-12 UTC): images 24.00; "
            "browser_whole 24.00; server_whole 20.00; total 68.00.")
    assert line in night.sent()[-1]
    _wake(night, at=_at(3, 42))
    assert len(night.sent()) == 2
    assert (night.repo / ".local/workflow/prefix-savings.sent").read_text().strip() == "2026-10-12"


def test_an_unsent_daily_savings_report_survives_utc_midnight(night: Workflow) -> None:
    _savings_day(night)
    night.orchestrator("idle")
    (night.state / "send-fails").touch()
    # A reset check-in just before UTC midnight; ordinary night check-ins start afterward.
    assert _wake(night, "ticket-7", at=_at(19, 59)).returncode == 1
    pending = night.repo / ".local/workflow/prefix-savings-2026-10-12.pending"
    assert pending.exists()
    (night.state / "send-fails").unlink()
    done = _wake(night, at=_at(20, 5))
    assert done.returncode == 0, done.stderr
    assert "saved (2026-10-12 UTC): images 24.00" in night.sent()[-1]
    assert not pending.exists()
    sent = night.repo / ".local/workflow/prefix-savings.sent"
    assert sent.read_text().strip() == "2026-10-12"
    assert _wake(night, at=_at(20, 26)).returncode == 0
    assert "saved (2026-10-13 UTC): images 0.00" in night.sent()[-1]
    assert sent.read_text().strip() == "2026-10-13"
    assert _wake(night, at=_at(20, 47)).returncode == 0
    assert len(night.sent()) == 3


def test_daily_savings_resumes_completed_pulls_after_a_read_failure(night: Workflow) -> None:
    _savings_day(night)
    progress = night.state / "prefix-savings.progress"
    fixture = night.state / "savings.json"
    code = '''
        from pathlib import Path
        import json
        import prefix_savings as savings
        progress, fixture = map(Path, sys.argv[2:])
        data = json.loads(fixture.read_text())
        api = "repos/example-org/example-app"
        paths = []
        def read(path, key=None, **kwargs):
            paths.append(path)
            if path.startswith("search/issues?"):
                return {"total_count": 2, "items": [{"number": 7}, {"number": 8}]}
            if path == api + "/pulls/8":
                if not progress.exists() or "7" not in json.loads(progress.read_text())["done"]:
                    raise AssertionError("first PR was not checkpointed")
                if sys.argv[0] != "retry":
                    raise p.Unreadable("temporary read failure")
                return data[api + "/pulls/7"]
            if "/actions/workflows/ci.yml/runs?" in path:
                value = data["pr-runs"]
                # The same branch/run fixture, attributed to the current PR.
                value = json.loads(json.dumps(value))
                number = 8 if api + "/pulls/8" in paths else 7
                for run in value["workflow_runs"]:
                    run["pull_requests"] = [{"number": number}]
            else:
                value = data[path]
            return value[key] if key else value
        try:
            savings.report("2026-10-12", read, progress=progress)
        except p.Unreadable:
            pass
        assert json.loads(progress.read_text())["done"]["7"]["images"] == 24
        assert progress.stat().st_mode & 0o777 == 0o600
        sys.argv[0] = "retry"
        paths.clear()
        line = savings.report("2026-10-12", read, progress=progress)
        assert "images 48.00" in line and "total 136.00" in line
        assert not any(path.startswith("search/issues?") or path == api + "/pulls/7" for path in paths)
    '''
    done = _python(night, code, str(progress), str(fixture))
    assert done.returncode == 0, done.stdout + done.stderr


def test_failed_savings_reads_back_off_and_keep_their_day_across_midnight(night: Workflow) -> None:
    _savings_day(night)
    night.orchestrator("idle")
    fixture = night.state / "savings.json"
    data = json.loads(fixture.read_text())
    complete = fixture.read_text()
    del data[f"{_API}/git/commits/{_SQUASH}"]
    fixture.write_text(json.dumps(data))
    reads = night.state / "savings-reads.log"
    fake = night.bin / "gh"
    fake.write_text(fake.read_text().replace('    path = args[-1]\n',
        f'    path = args[-1]\n    with open({str(reads)!r}, "a") as log: log.write(path + "\\n")\n'))
    assert _wake(night, "ticket-7", at=_at(19, 50)).returncode == 0
    progress = night.repo / ".local/workflow/prefix-savings-2026-10-12.progress"
    assert progress.exists()
    assert json.loads(progress.read_text())["date"] == "2026-10-12"
    count = len(reads.read_text().splitlines())
    assert _wake(night, "ticket-7", at=_at(19, 53)).returncode == 0
    assert len(reads.read_text().splitlines()) == count
    fixture.write_text(complete)
    assert _wake(night, at=_at(20, 14)).returncode == 0
    assert "saved (2026-10-12 UTC): images 24.00" in night.sent()[-1]
    assert not progress.exists()
    assert not progress.with_suffix(".progress.retry").exists()


def test_savings_resumes_inside_one_pull_request_without_recounting_runs(night: Workflow) -> None:
    _savings_day(night)
    done = _python(night, '''
        import json
        from pathlib import Path
        import prefix_savings as savings
        progress, fixture = map(Path, sys.argv[2:])
        data = json.loads(fixture.read_text())
        api = "repos/example-org/example-app"
        paths, failing = [], True
        def read(path, key=None, **kwargs):
            paths.append(path)
            if path.startswith("search/issues?"):
                return {"total_count": 1, "items": [{"number": 7}]}
            if path == api + "/check-runs/201/annotations?per_page=100" and failing:
                raise p.Unreadable("temporary read failure")
            value = data["pr-runs"] if "/actions/workflows/ci.yml/runs?" in path else data[path]
            return value[key] if key else value
        try:
            savings.report("2026-10-12", read, progress=progress)
        except p.Unreadable:
            pass
        current = json.loads(progress.read_text())["current"]
        assert current["next"] == 1 and current["totals"]["images"] == 12
        failing = False
        paths.clear()
        line = savings.report("2026-10-12", read, progress=progress)
        assert "images 24.00" in line and "total 68.00" in line
        assert all("/actions/runs/100/" not in path for path in paths)
        assert all("/git/commits/" not in path and "/pulls/" not in path for path in paths)
    ''', str(night.state / "prefix-savings.progress"), str(night.state / "savings.json"))
    assert done.returncode == 0, done.stdout + done.stderr


def test_at_night_an_idle_orchestrator_gets_a_check_in(night: Workflow) -> None:
    night.orchestrator("idle")

    done = _wake(night)

    assert done.returncode == 0, done.stderr
    [prompt] = night.sent()
    assert "Recipient: Check-in" in prompt
    assert "Wake check-in, 23:00." in prompt
    assert "5-hour window 76% used, resets in 2h10m, weekly 41%" in prompt
    assert "Sessions: ticket-7 busy." in prompt
    assert "drafts 7; waiting tickets 12; ready medium 9 (checks passing). Log: ~/" in prompt
    assert "asking the owner" not in prompt
    assert "start nothing above 85% of the 5-hour window unless it resets within the hour" in prompt


@pytest.mark.parametrize("source", ["cache", "live"])
@pytest.mark.parametrize("kind", ["not started", "missing", "non-numeric"])
def test_the_check_in_names_not_started_usage_and_its_start_permission(
    night: Workflow, source: str, kind: str
) -> None:
    night.orchestrator("idle")
    answer = {"seven_day": _ANSWER["seven_day"]}
    if kind != "missing":
        answer["five_hour"] = {
            "utilization": 0.0 if kind == "not started" else "0",
            "resets_at": None,
        }
    _usage_answer(night, answer, source)

    done = _wake(night)

    assert done.returncode == 0, done.stderr
    [prompt] = night.sent()
    expected = (
        "5-hour window 0% used, not started" if kind == "not started"
        else "5-hour window unknown"
    )
    assert expected in prompt
    assert expected in night.wake_log.read_text()
    gate = "allowed" if kind == "not started" else "unknown"
    assert f"starts: {gate}" in night.wake_log.read_text()
    assert "never merge, never force-push, never edit code" in prompt


def test_a_merge_hand_back_is_told_once_at_any_hour_and_retained_on_failed_delivery(
    night: Workflow,
) -> None:
    night.orchestrator("busy")
    pending = night.repo / ".local/workflow/merge-handbacks.pending"
    pending.mkdir(parents=True)
    event = pending / "one-event"
    event.write_text(json.dumps({"number": "9", "reason": "head changed after review"}))
    (night.state / "send-fails").touch()

    first = _wake(night, at=_at(12, 0))
    assert first.returncode == 1
    assert event.exists()
    (night.state / "send-fails").unlink()
    second = _wake(night, at=_at(12, 5))
    third = _wake(night, at=_at(12, 10))

    assert second.returncode == third.returncode == 0
    assert "pull request 9: head changed after review" in night.sent()[-1]
    assert not event.exists()
    assert len(night.sent()) == 2  # one failed attempt, then one delivered message


def test_a_refused_reviewer_start_stands_on_a_line_of_its_own_once_at_any_hour(
    night: Workflow,
) -> None:
    night.orchestrator("busy")
    pending = night.repo / ".local/workflow/merge-handbacks.pending"
    pending.mkdir(parents=True)
    refused = pending / "refused-event"
    refused.write_text(
        json.dumps(
            {
                "number": "9",
                "reason": "reviewer start refused: the worktree has uncommitted changes\n  more",
            }
        )
    )
    other = pending / "other-event"
    other.write_text(json.dumps({"number": "8", "reason": "head changed after review"}))

    for minute in (0, 5, 10):
        assert _wake(night, at=_at(12, minute)).returncode == 0

    [message] = night.sent()
    lines = message.splitlines()
    assert "reviewer start refused: review-9: the worktree has uncommitted changes more" in lines
    assert not any("pull request 9" in line for line in lines)
    assert "Merge hand-backs for judgment: pull request 8: head changed after review" in message
    assert not refused.exists() and not other.exists()


def test_a_review_program_note_waits_for_an_idle_check_in(night: Workflow) -> None:
    night.orchestrator("busy")
    pending = night.repo / ".local/workflow/review-rounds.pending"
    pending.mkdir(parents=True)
    event = pending / "review-round-9-1.json"
    line = "review-9 round 1: Codex"
    event.write_text(json.dumps({"line": line}))

    assert _wake(night, at=_at(12, 0)).returncode == 0
    assert night.sent() == [] and night.pushes() == []
    assert event.exists()

    night.orchestrator("idle")
    assert _wake(night, at=_at(12, 5)).returncode == 0
    assert _wake(night, at=_at(12, 25)).returncode == 0
    assert sum(line in message for message in night.sent()) == 1
    assert (pending.with_name("review-rounds.sent") / event.name).is_file()
    event.write_text(json.dumps({"line": line}))
    assert _wake(night, at=_at(12, 45)).returncode == 0
    assert sum(line in message for message in night.sent()) == 1


def test_an_unreachable_advisory_service_is_told_once_at_any_hour(night: Workflow) -> None:
    night.orchestrator("busy")
    pending = night.repo / ".local/workflow/advisory-service.pending"
    pending.write_text("npm's advisory service unreachable since 2026-10-22 02:46 UTC\n")
    (night.state / "send-fails").touch()

    assert _wake(night, at=_at(12, 0)).returncode == 1
    assert pending.exists()
    (night.state / "send-fails").unlink()
    second = _wake(night, at=_at(12, 5))
    third = _wake(night, at=_at(12, 10))

    assert second.returncode == third.returncode == 0
    assert (
        "Package audit: npm's advisory service unreachable since 2026-10-22 02:46 UTC; "
        "pushes wait for it, nothing was found wrong."
    ) in night.sent()[-1]
    assert not pending.exists()
    assert len(night.sent()) == 2  # one failed attempt, then one delivered message


def test_machine_error_notice_waits_for_delivery_and_is_told_once(night: Workflow) -> None:
    night.orchestrator("busy")
    folder = night.repo / ".local/workflow/stuck.pending"
    folder.mkdir(parents=True, exist_ok=True)
    notice = folder / "machine-errors-example.json"
    line = "Machine error: No space left on device; free disk space; gate commands wait"
    notice.write_text(json.dumps({"line": line}))
    (night.state / "send-fails").touch()
    assert _wake(night, at=_at(12, 0)).returncode == 1
    assert notice.exists()
    (night.state / "send-fails").unlink()
    assert _wake(night, at=_at(12, 5)).returncode == 0
    assert line in night.sent()[-1]
    assert not notice.exists()
    assert _wake(night, at=_at(12, 10)).returncode == 0
    assert len(night.sent()) == 2


def test_main_with_only_an_advisory_is_named_on_its_main_line_at_any_hour(
    night: Workflow,
) -> None:
    """The gate publishes an advisory main as a state of its own, and notes the change."""
    night.orchestrator("busy")
    folder = night.repo / ".local/workflow"
    folder.mkdir(parents=True, exist_ok=True)
    line = (
        "main: advisory since 2026-10-13T15:00:00Z, CI result, CI: audit (0123456789ab): "
        "GHSA-1 in vite (path traversal); merging goes on, the update that fixes it goes first"
    )
    (folder / "main-status").write_text(line + "\n")
    (folder / "main-status.pending").write_text(line + "\n")

    done = _wake(night, at=_at(12, 0))

    assert done.returncode == 0, done.stderr
    [prompt] = night.sent()
    assert f"; {line}. Log: ~/" in prompt
    assert not (folder / "main-status.pending").exists()


def test_a_lost_check_is_told_once_at_any_hour_on_a_line_of_its_own(night: Workflow) -> None:
    night.orchestrator("busy")
    pending = night.repo / ".local/workflow/lost-checks.pending"
    pending.mkdir(parents=True)
    event = pending / f"494-{'a' * 40}.json"
    event.write_text(
        json.dumps(
            {
                "number": "494",
                "head": "a" * 40,
                "check": "CI result",
                "run": 123,
                "conclusion": "success",
            }
        )
    )
    # A note the gate is still writing is not read.
    (pending / "tmpwriting").write_text("{")
    (night.state / "send-fails").touch()

    failed = _wake(night, at=_at(12, 0))
    assert failed.returncode == 1
    assert event.exists()
    (night.state / "send-fails").unlink()
    first = _wake(night, at=_at(12, 5))
    second = _wake(night, at=_at(12, 10))

    assert first.returncode == second.returncode == 0, first.stderr
    [_, prompt] = night.sent()  # one failed attempt, then one delivered message
    assert "\nlost check: CI result of run 123 on pull request 494\n" in prompt
    assert not event.exists()
    assert (night.repo / ".local/workflow/lost-checks.sent" / event.name).exists()
    assert "  lost check: CI result of run 123 on pull request 494" in night.wake_log.read_text()


def test_a_rule_break_is_told_once_at_any_hour_on_a_line_of_its_own(night: Workflow) -> None:
    night.orchestrator("busy")
    pending = night.repo / ".local/workflow/rule-breaks.pending"
    pending.mkdir(parents=True)
    event = pending / f"review-9-{'b' * 40}.json"
    event.write_text(json.dumps({"name": "review-9", "number": "9", "head": "b" * 40}))
    # A note the tick is still writing is not read.
    (pending / f".review-9-{'c' * 40}.json.tmp").write_text("{")
    (night.state / "send-fails").touch()

    failed = _wake(night, at=_at(12, 0))
    assert failed.returncode == 1
    assert event.exists()
    (night.state / "send-fails").unlink()
    first = _wake(night, at=_at(12, 5))
    second = _wake(night, at=_at(12, 10))

    assert first.returncode == second.returncode == 0, first.stderr
    [_, prompt] = night.sent()  # one failed attempt, then one delivered message
    line = "rule break: review-9 said review finished without a merge handoff"
    assert f"\n{line}\n" in prompt
    assert not event.exists()
    assert (night.repo / ".local/workflow/rule-breaks.sent" / event.name).exists()
    assert f"  {line}" in night.wake_log.read_text()


def test_the_message_goes_through_a_small_model_with_one_tool_and_no_settings(
    night: Workflow,
) -> None:
    night.orchestrator("idle")

    _wake(night)

    arguments = night.sent()[0].splitlines()
    assert arguments[0] == "-p"
    for pair in (
        ["--model", "claude-haiku-5-5"],
        ["--setting-sources", ""],
        ["--tools", "SendMessage"],
    ):
        at = arguments.index(pair[0])
        assert arguments[at : at + 2] == pair


def test_the_log_says_what_was_seen_and_what_was_done(night: Workflow) -> None:
    night.orchestrator("idle")

    _wake(night)

    log = night.wake_log.read_text().splitlines()
    assert log[0] == "2026-10-13 23:00:00  every 20 minutes"
    assert log[1] == (
        "  usage: 5-hour window 76% used, resets in 2h10m, weekly 41%;"
        " /tmp file slots: 10% used (100/1000);"
        " load 0.40 over 5 minutes, ceiling 6 on 4 processors; above it starts wait"
    )
    assert log[2] == (
        "  sessions: ticket-7 busy; pull requests: drafts 7; waiting tickets 12;"
        " ready medium 9 (checks passing); starts: allowed"
        f"; shipline: {night.git('rev-parse', '--short', 'HEAD')}; tmp pressure: false"
    )
    assert log[3].startswith("  told Check-in: Wake check-in, 23:00.")


def test_nothing_new_is_not_told_twice(night: Workflow) -> None:
    night.orchestrator("idle")

    _wake(night, at=_at(23, 0))
    _wake(night, at=_at(23, 21))

    assert len(night.sent()) == 1
    assert night.wake_log.read_text().splitlines()[-1] == (
        "  nothing changed since the last check-in; Check-in not told"
    )


@pytest.mark.parametrize(
    ("name", "worker_running"),
    [("day-2026-10-13", True), ("week-2026-10-13", True), ("example", False)],
)
def test_analyst_session_changes_alone_give_no_check_in(
    night: Workflow, name: str, worker_running: bool,
) -> None:
    night.orchestrator("idle")
    if not worker_running:
        (night.state / "tmux/ticket-7").unlink()
        # The session stand-in reuses the stopped worker's fake process ID.
        pid = (night.state / "pid/ticket-7").read_text().strip()
        shutil.rmtree(night.root / "proc" / pid)
    assert _wake(night, at=_at(3)).returncode == 0
    told = (night.root / "home/.local/state/workflow/wake.told").read_text()
    worktree = night.add_analyst(name)
    night.running(f"analyst-{name}")

    assert _wake(night, at=_at(3, 21)).returncode == 0
    assert len(night.sent()) == 1
    (worktree / f".local/workflow/analyst-{name}.idle").touch()
    assert _wake(night, at=_at(3, 42)).returncode == 0
    (night.state / f"tmux/analyst-{name}").unlink()
    assert _wake(night, at=_at(4, 3)).returncode == 0

    assert len(night.sent()) == 1
    assert (night.root / "home/.local/state/workflow/wake.told").read_text() == told
    assert "nothing changed since the last check-in" in night.wake_log.read_text()


@pytest.mark.parametrize("change", ["worker", "pull-request"])
def test_analyst_start_with_another_change_is_told_and_listed(
    night: Workflow, change: str,
) -> None:
    night.orchestrator("idle")
    assert _wake(night, at=_at(3)).returncode == 0
    night.add_analyst("day-2026-10-13")
    night.running("analyst-day-2026-10-13")
    if change == "worker":
        night.notes(7).mkdir(parents=True, exist_ok=True)
        (night.notes(7) / "ticket-7.idle").touch()
    else:
        night.list_pull_request(7, draft=False)

    assert _wake(night, at=_at(3, 21)).returncode == 0

    assert len(night.sent()) == 2
    assert "analyst-day-2026-10-13 busy" in night.sent()[-1]
    if change == "worker":
        assert "ticket-7 idle" in night.sent()[-1]
    else:
        assert "ready medium 7 (checks passing), 9 (checks passing)" in night.sent()[-1]
    assert _wake(night, at=_at(3, 42)).returncode == 0
    assert len(night.sent()) == 2


def test_the_check_in_groups_the_ready_pull_requests_by_priority(night: Workflow) -> None:
    night.orchestrator("idle")
    night.list_pull_request(7, draft=False, labels=("workflow", "priority:+low"))
    night.list_pull_request(9, draft=False, labels=("workflow", "priority:+high"))
    night.add_pull_request(13, draft=False, labels=("priority:+blocker",))
    night.add_pull_request(14, draft=False)

    _wake(night)

    [prompt] = night.sent()
    assert (
        "Open pull requests: waiting tickets 12; ready blocker 13 (checks passing);"
        " ready high 9 (checks passing); ready medium 14 (checks passing);"
        " ready low 7 (checks passing). Log: ~/"
    ) in prompt


def test_a_change_is_told_at_the_next_look(night: Workflow) -> None:
    night.orchestrator("idle")
    _wake(night, at=_at(23, 0))
    night.list_pull_request(7, draft=False)

    _wake(night, at=_at(23, 21))

    assert len(night.sent()) == 2
    assert "ready medium 7 (checks passing), 9 (checks passing)" in night.sent()[1]


def test_it_looks_every_20_minutes_and_not_at_each_tick(night: Workflow) -> None:
    night.orchestrator("idle")
    _wake(night, at=_at(23, 0))
    night.list_pull_request(7, draft=False)

    early = _wake(night, at=_at(23, 18))
    sent_early = len(night.sent())
    _wake(night, at=_at(23, 20))

    assert early.returncode == 0
    assert sent_early == 1
    assert len(night.sent()) == 2


@pytest.mark.parametrize(
    ("hour", "looks"), [(8, False), (12, False), (19, False), (20, True), (3, True)]
)
def test_it_looks_in_only_at_night(night: Workflow, hour: int, looks: bool) -> None:
    night.orchestrator("idle")

    done = _wake(night, at=_at(hour, 0))

    assert done.returncode == 0, done.stderr
    assert len(night.sent()) == int(looks)
    assert night.wake_log.exists() == looks


def test_a_busy_orchestrator_is_left_to_its_work(night: Workflow) -> None:
    night.orchestrator("busy")

    _wake(night)

    assert night.sent() == []
    assert night.wake_log.read_text().splitlines()[-1] == "  Check-in is busy; not told"


def test_after_a_reset_it_is_told_at_once_at_any_hour_and_even_when_busy(night: Workflow) -> None:
    night.orchestrator("busy")
    _wake(night, at=_at(9, 59))

    done = _wake(night, "ticket-7", "audit-9", at=_at(10, 0))

    assert done.returncode == 0, done.stderr
    [prompt] = night.sent()
    assert "Wake check-in, 10:00, after a reset." in prompt
    assert "Sent their instruction again: ticket-7 audit-9." in prompt
    log = night.wake_log.read_text()
    assert "2026-10-13 10:00:00  after a reset" in log
    assert "  the tick sent its instruction again to: ticket-7 audit-9" in log


def test_without_an_orchestrator_nobody_is_told_and_it_is_written_down(night: Workflow) -> None:
    done = _wake(night)

    assert done.returncode == 0, done.stderr
    assert night.sent() == []
    assert night.wake_log.read_text().splitlines()[-1] == (
        f"  orchestrator registration could not be read: "
        f"{night.repo}/.local/workflow/orchestrator; nobody was told"
    )


def test_a_message_that_was_not_delivered_fails_and_is_tried_at_the_next_look(
    night: Workflow,
) -> None:
    night.orchestrator("idle")
    (night.state / "send-fails").touch()

    failed = _wake(night, at=_at(23, 0))
    (night.state / "send-fails").unlink()
    again = _wake(night, at=_at(23, 20))

    assert failed.returncode == 1
    assert "could not be sent" in failed.stderr
    assert "  the check-in could not be sent to Check-in" in night.wake_log.read_text()
    assert again.returncode == 0, again.stderr
    assert len(night.sent()) == 2


def test_unreadable_usage_and_pull_requests_are_said_and_do_not_stop_the_check_in(
    workflow: Workflow,
) -> None:
    workflow.orchestrator("idle")
    (workflow.state / "fail-gh-list").touch()

    done = _wake(workflow)

    assert done.returncode == 0, done.stderr
    [prompt] = workflow.sent()
    assert "Usage: the usage could not be read; /tmp file slots: 10% used (100/1000);" in prompt
    assert "Sessions: none. Open pull requests: could not be read." in prompt


def test_it_starts_nothing_merges_nothing_and_types_into_no_session(night: Workflow) -> None:
    night.orchestrator("idle")

    _wake(night, "ticket-7")

    assert [call for call in night.calls("tmux") if " new-session " in call] == []
    assert [call for call in night.calls("tmux") if " send-keys " in call] == []
    assert [call for call in night.calls("gh") if " list " not in call] == []


def test_what_claude_prints_besides_the_answer_does_not_hide_a_delivery(night: Workflow) -> None:
    """Live, a warning on the error output made a delivered message count as not delivered."""
    night.orchestrator("idle")
    (night.state / "stderr-warning").touch()

    done = _wake(night)

    assert done.returncode == 0, done.stderr
    assert len(night.sent()) == 1
    send_log = night.wake_log.with_name("wake.send.log").read_text()
    assert "Warning: a line that is not JSON" in send_log


def test_claude_is_given_no_standard_input(night: Workflow) -> None:
    night.orchestrator("idle")
    night.fake(
        "claude",
        (night.bin / "claude")
        .read_text()
        .replace(
            '[ "$1" = -p ] || exit 1', '[ "$1" = -p ] || exit 1\n[ ! -p /dev/stdin ] || exit 1'
        ),
    )

    done = _wake(night, "ticket-7")

    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    "answer",
    [
        # The tool refused: no such session.
        '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t1",'
        '"name":"SendMessage"}]}}\n'
        '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"t1",'
        '"is_error":true}]}}\n{"type":"result","is_error":false,"result":"sent"}',
        # The model said it sent the message without calling the tool.
        '{"type":"result","is_error":false,"result":"sent"}',
    ],
)
def test_a_message_the_tool_did_not_deliver_is_not_counted_as_told(
    night: Workflow, answer: str
) -> None:
    night.orchestrator("idle")
    (night.state / "answer").write_text(answer + "\n")
    night.fake(
        "claude",
        (night.bin / "claude")
        .read_text()
        .replace(
            '[ "$1" = -p ] || exit 1', '[ "$1" = -p ] || exit 1\ncat "@STATE@/answer"; exit 0'
        ),
    )

    failed = _wake(night, at=_at(23, 0))

    assert failed.returncode == 1
    assert "  the check-in could not be sent to Check-in" in night.wake_log.read_text()
    assert not night.wake_log.with_name("wake.told").exists()


def test_sessions_that_could_not_be_read_are_not_said_to_be_none(night: Workflow) -> None:
    night.orchestrator("idle")
    night.break_session("list")

    _wake(night)

    [prompt] = night.sent()
    assert "Sessions: could not be read." in prompt


def test_the_orchestrator_is_told_when_starting_becomes_allowed_again(night: Workflow) -> None:
    """Above 85% it waits to start anything; nothing else changes when the window resets."""
    night.orchestrator("idle")
    night.usage(90, "2026-10-14T05:10:00+00:00")
    _wake(night, at=_at(23, 0))
    night.usage(90, "2026-10-14T05:10:00+00:00")
    _wake(night, at=_at(23, 20))
    night.usage(3, "2026-10-14T09:40:00+00:00")

    _wake(night, at=_at(23, 40))

    assert len(night.sent()) == 2
    assert "starts: held" in night.wake_log.read_text()
    assert "starts: allowed" in night.wake_log.read_text().splitlines()[-2]


def test_the_tick_gives_a_check_in_at_night_and_still_starts_a_worker(night: Workflow) -> None:
    night.orchestrator("idle")
    night.add_pull_request(15)

    done = night.run_script("tick", env=_at(23, 0))

    assert done.returncode == 0, done.stderr
    assert len(night.sent()) == 1
    assert [call for call in night.calls("tmux ticket-15 new-session")] != []


def test_a_tick_whose_check_in_failed_fails_and_still_starts_a_worker(night: Workflow) -> None:
    night.orchestrator("idle")
    night.add_pull_request(15)
    (night.state / "send-fails").touch()

    done = night.run_script("tick", env=_at(23, 0))

    assert done.returncode == 1
    assert [call for call in night.calls("tmux ticket-15 new-session")] != []


def test_checks_that_turn_green_are_told(night: Workflow) -> None:
    """A ready pull request whose checks pass can be merged: that is news."""
    night.orchestrator("idle")
    (night.state / "checks").mkdir()
    (night.state / "checks" / "9").write_text("PENDING\n")
    _wake(night, at=_at(23, 0))
    (night.state / "checks" / "9").write_text("SUCCESS\n")

    _wake(night, at=_at(23, 20))

    assert "ready medium 9 (checks pending)" in night.sent()[0]
    assert "ready medium 9 (checks passing)" in night.sent()[1]


def test_a_failing_check_is_named(night: Workflow) -> None:
    night.orchestrator("idle")
    (night.state / "checks").mkdir()
    (night.state / "checks" / "9").write_text("FAILURE\n")

    _wake(night)

    assert "ready medium 9 (checks failing)" in night.sent()[0]


def test_a_reset_check_in_that_failed_is_tried_again_by_day(night: Workflow) -> None:
    """The tick passes the names once; the wake keeps them until the orchestrator is told."""
    night.orchestrator("idle")
    (night.state / "send-fails").touch()
    failed = _wake(night, "ticket-7", at=_at(10, 0))
    (night.state / "send-fails").unlink()

    soon = _wake(night, at=_at(10, 3))
    sent_soon = len(night.sent())
    again = _wake(night, at=_at(10, 6))
    after = _wake(night, at=_at(10, 12))

    assert failed.returncode == 1
    assert soon.returncode == 0
    assert sent_soon == 1
    assert again.returncode == 0, again.stderr
    assert len(night.sent()) == 2
    assert "Sent their instruction again: ticket-7." in night.sent()[1]
    assert after.returncode == 0
    assert len(night.sent()) == 2


def test_a_reset_check_in_waits_for_an_orchestrator_to_open(night: Workflow) -> None:
    _wake(night, "ticket-7", at=_at(10, 0))
    night.orchestrator("busy")

    _wake(night, "audit-9", at=_at(10, 3))

    [prompt] = night.sent()
    assert "Sent their instruction again: ticket-7 audit-9." in prompt


@pytest.mark.parametrize("name", ["Check-in", "Evening check-in"])
def test_only_the_registered_session_gets_the_check_in(night: Workflow, name: str) -> None:
    night.orchestrator("idle", name=name)
    agents = night.state / "agents.json"
    listed = json.loads(agents.read_text())
    listed.insert(
        0,
        {
            "name": "App build and testing",
            "kind": "interactive",
            "status": "idle",
            "cwd": str(night.repo),
        },
    )
    agents.write_text(json.dumps(listed))

    done = _wake(night)

    assert done.returncode == 0, done.stderr
    [prompt] = night.sent()
    assert f"Recipient: {name}\n" in prompt
    assert "Recipient: App build and testing" not in prompt


@pytest.mark.parametrize("registration", [None, "", "Closed session\n"])
def test_without_a_registered_open_session_pending_messages_are_kept(
    night: Workflow, registration: str | None
) -> None:
    night.orchestrator("idle")
    path = night.repo / ".local" / "workflow" / "orchestrator"
    if registration is None:
        path.unlink()
    else:
        path.write_text(registration)

    done = _wake(night, "ticket-7", at=_at(10, 0))

    # A named but closed session tries the phone (no keys here); no registration stays quiet.
    assert done.returncode == int(bool(registration)), done.stderr
    assert night.sent() == []
    assert night.wake_log.with_name("wake.pending").read_text() == "ticket-7\n"
    assert not night.wake_log.with_name("wake.told").exists()
    assert "nobody was told" in night.wake_log.read_text()
    assert "orchestrator" in night.wake_log.read_text().splitlines()[-1]
    path.write_text("Check-in\n")

    again = _wake(night, at=_at(10, 6))

    assert again.returncode == 0, again.stderr
    [prompt] = night.sent()
    assert "Recipient: Check-in\n" in prompt
    assert "Sent their instruction again: ticket-7." in prompt
    assert not night.wake_log.with_name("wake.pending").exists()


@pytest.mark.parametrize("kind,cwd", [("background", "main"), ("interactive", "worktree")])
def test_the_registered_name_must_be_interactive_in_the_main_checkout(
    night: Workflow, kind: str, cwd: str
) -> None:
    night.orchestrator("idle")
    agents = night.state / "agents.json"
    listed = json.loads(agents.read_text())
    listed[-1]["kind"] = kind
    listed[-1]["cwd"] = str(night.repo if cwd == "main" else night.worktree(7))
    agents.write_text(json.dumps(listed))

    done = _wake(night, "ticket-7")

    assert done.returncode == 1  # No phone keys; the message remains pending.
    assert night.sent() == []
    assert night.wake_log.with_name("wake.pending").read_text() == "ticket-7\n"
    assert "named orchestrator (Check-in) is not open" in night.wake_log.read_text()


def _stop(workflow: Workflow, name: str, message: str, at: dict[str, str]) -> None:
    """The stop hook of a running session, as `notify` gets it."""
    done = workflow.notify(
        {"hook_event_name": "Stop", "last_assistant_message": message}, session=name, env=at
    )
    assert done.returncode == 0, done.stderr


@pytest.fixture
def day(night: Workflow) -> Workflow:
    """A reviewer runs beside the worker, and the orchestrator is busy at its own work."""
    night.running("review-7")
    night.orchestrator("busy")
    return night


@pytest.fixture
def phone(day: Workflow) -> Workflow:
    from workflow.test_notify import _TOKEN, _USER

    keys = day.root / "home/agents/.env"
    keys.parent.mkdir(exist_ok=True)
    keys.write_text(f"PUSHOVER_USER={_USER}\nPUSHOVER_TOKEN={_TOKEN}\n")
    return day


def _close_orchestrator(workflow: Workflow) -> None:
    (workflow.state / "agents.json").write_text("[]")


@pytest.mark.parametrize("hour", [0, 12])
def test_closed_orchestrator_rings_each_question_once_and_later_delivers(
    phone: Workflow, hour: int,
) -> None:
    _close_orchestrator(phone)
    # Record the questions without a Stop-hook push, to isolate wake's fallback.
    notes = phone.notes(7)
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "review-7.idle").touch()
    (notes / "review-7.asking").write_text(f"{_at(hour)['WORKFLOW_NOW']}\n")
    for minute in (8, 14, 20):
        done = _wake(phone, at=_at(hour, minute))
        assert done.returncode == 0, done.stderr
    [first] = phone.pushes()
    assert first.title == "Workflow needs you"
    assert first.message == "Orchestrator is not open.\nasking the owner: review-7 (8 min)"
    assert phone.sent() == []

    # A second question in the same session is new even though its first line is unchanged.
    (notes / "review-7.asking").write_text(f"{_at(hour, 21)['WORKFLOW_NOW']}\n")
    for minute in (26, 32):
        assert _wake(phone, at=_at(hour, minute)).returncode == 0
    assert len(phone.pushes()) == 2
    assert phone.pushes()[1].message == "asking the owner: review-7 (5 min)"

    phone.orchestrator("busy")
    assert _wake(phone, at=_at(hour, 38)).returncode == 0
    assert len(phone.pushes()) == 2
    [prompt] = phone.sent()
    assert "asking the owner: review-7 (17 min)" in prompt

    _close_orchestrator(phone)
    (notes / "review-7.asking").write_text(f"{_at(hour, 39)['WORKFLOW_NOW']}\n")
    assert _wake(phone, at=_at(hour, 44)).returncode == 0
    assert len(phone.pushes()) == 3
    assert phone.pushes()[-1].message.startswith("Orchestrator is not open.\n")


def test_closed_orchestrator_plain_check_ins_do_not_ring(phone: Workflow) -> None:
    _close_orchestrator(phone)
    for minute in (0, 21, 42):
        assert _wake(phone, at=_at(23, minute)).returncode == 0
    assert phone.pushes() == []
    phone.orchestrator("idle")
    assert _wake(phone, at=_at(0, 3, day=14)).returncode == 0
    assert len(phone.sent()) == 1
    assert phone.pushes() == []


@pytest.mark.parametrize("hour,minute", [(12, 6), (23, 1)])
def test_new_tmp_pressure_after_a_quiet_recovery_rings_again(
    phone: Workflow, hour: int, minute: int,
) -> None:
    _close_orchestrator(phone)

    def pressure(used: int) -> None:
        phone.fake("df", "#!/bin/bash\n"
                   "echo 'Filesystem Inodes IUsed IFree IUse% Mounted on'\n"
                   f"echo 'tmpfs 1000 {used} {1000 - used} {used // 10}% /tmp'\n")

    pressure(900)
    assert _wake(phone, at=_at(hour)).returncode == 0
    assert len(phone.pushes()) == 1
    pressure(100)
    assert _wake(phone, at=_at(hour, minute)).returncode == 0
    pressure(900)
    assert _wake(phone, at=_at(hour, 12)).returncode == 0
    assert len(phone.pushes()) == 2, "a new pressure stretch must ring after recovery"
    assert phone.pushes()[1].message == "/tmp file slots: 90% used (900/1000); WARNING above 80%"
    assert _wake(phone, at=_at(hour, 18)).returncode == 0
    assert len(phone.pushes()) == 2


@pytest.mark.parametrize("recovery", ["shadow", "unreadable"])
def test_unconfirmed_tmp_recovery_does_not_rearm_the_phone(
    phone: Workflow, recovery: str,
) -> None:
    _close_orchestrator(phone)
    high = "#!/bin/bash\necho 'Filesystem Inodes IUsed IFree IUse% Mounted on'\n" \
           "echo 'tmpfs 1000 900 100 90% /tmp'\n"
    phone.fake("df", high)
    assert _wake(phone, at=_at(12)).returncode == 0
    receipts = phone.repo / ".local/workflow/wake-phone.sent"
    before = set(receipts.iterdir())
    at = _at(12, 6)
    if recovery == "shadow":
        phone.fake("df", high.replace("900 100 90%", "100 900 10%"))
        at["SHIPLINE_SHADOW"] = str(phone.root / "shadow.log")
    else:
        phone.fake("df", "#!/bin/bash\nexit 1\n")
    assert _wake(phone, at=at).returncode == 0
    assert set(receipts.iterdir()) == before
    phone.fake("df", high)
    assert _wake(phone, at=_at(12, 12)).returncode == 0
    assert len(phone.pushes()) == 1


def test_closed_orchestrator_rings_each_pending_message_first_line(phone: Workflow) -> None:
    _close_orchestrator(phone)
    folder = phone.repo / ".local/workflow/stuck.pending"
    folder.mkdir()
    lines = ["stuck? ticket-7 (45 min)", "starts held: usage unread for 1 h, 2 tickets waiting"]
    for index, line in enumerate(lines):
        (folder / f"{index}.json").write_text(json.dumps({"line": line + "\nMore detail"}))
    for minute in (0, 6, 12):
        assert _wake(phone, at=_at(12, minute)).returncode == 0
    assert [push.message for push in phone.pushes()] == [
        "Orchestrator is not open.\n" + lines[0], lines[1],
    ]
    assert len(list(folder.iterdir())) == 2  # Phone receipts do not consume session delivery.
    phone.orchestrator("busy")
    assert _wake(phone, at=_at(12, 18)).returncode == 0
    assert all(line in phone.sent()[0] for line in lines)
    assert list(folder.iterdir()) == []
    assert len(phone.pushes()) == 2


def test_closed_orchestrator_failed_push_is_retried_and_shadow_does_not_acknowledge(
    phone: Workflow,
) -> None:
    _close_orchestrator(phone)
    folder = phone.repo / ".local/workflow/stuck.pending"
    folder.mkdir()
    (folder / "example.json").write_text(json.dumps({"line": "stuck? ticket-7 (45 min)"}))
    shadow = phone.root / "shadow.log"
    assert _wake(phone, at={**_at(12), "SHIPLINE_SHADOW": str(shadow)}).returncode == 0
    assert phone.pushes() == []
    (phone.state / "pushover-fails").touch()
    assert _wake(phone, at=_at(12)).returncode == 1
    (phone.state / "pushover-fails").unlink()
    for minute in (6, 12):
        assert _wake(phone, at=_at(12, minute)).returncode == 0
    assert len(phone.pushes()) == 2  # One failed attempt, then one successful delivery.
    assert all(push.message.startswith("Orchestrator is not open.\n") for push in phone.pushes())


@pytest.mark.parametrize("kind,payload,line", [
    ("merge-handbacks", {"number": 7, "reason": "needs judgment"}, "pull request 7: needs judgment"),
    ("cloud-events", {"name": "cloud-7", "message": "question", "url": ""}, "cloud-7: question ()"),
    ("lost-checks", {"number": 7, "check": "CI", "run": 123}, "lost check: CI of run 123 on pull request 7"),
    ("rule-breaks", {"name": "review-7"}, "rule break: review-7 said review finished without a merge handoff"),
    ("ticket-starts-alert", {"line": "starts held: usage unread"}, "starts held: usage unread"),
    ("analyses", {"name": "day-example", "report": "report.md", "url": "", "proposals": []},
     "Workflow analysis day-example ended without publishing its report (report.md)."),
])
def test_closed_orchestrator_rings_any_hour_queue_once(
    phone: Workflow, kind: str, payload: dict, line: str,
) -> None:
    _close_orchestrator(phone)
    folder = phone.repo / f".local/workflow/{kind}.pending"
    folder.mkdir()
    event = folder / "example.json"
    event.write_text(json.dumps(payload))
    for minute in (0, 6, 12):
        # Producers may replace the same event on each retry until session delivery.
        replacement = folder / ".replacement"
        replacement.write_text(json.dumps(payload))
        replacement.replace(event)
        done = _wake(phone, at=_at(12, minute))
        assert done.returncode == 0, done.stderr
    [push] = phone.pushes()
    assert push.message == "Orchestrator is not open.\n" + line
    assert event.exists()
    phone.orchestrator("busy")
    assert _wake(phone, at=_at(12, 18)).returncode == 0
    assert line in phone.sent()[0]
    assert not event.exists()
    assert len(phone.pushes()) == 1


@pytest.mark.parametrize("filename,line", [
    ("main-status.pending", "main: red, CI failed"),
    ("advisory-service.pending", "advisory service unreachable"),
])
def test_closed_orchestrator_rings_singleton_status_notices_once(
    phone: Workflow, filename: str, line: str,
) -> None:
    _close_orchestrator(phone)
    event = phone.repo / ".local/workflow" / filename
    event.write_text(line + "\nFurther details\n")
    for minute in (0, 6, 12):
        done = _wake(phone, at=_at(12, minute))
        assert done.returncode == 0, done.stderr
    [push] = phone.pushes()
    assert push.message == "Orchestrator is not open.\n" + line
    assert event.exists()


def test_parallel_closed_orchestrator_wakes_ring_each_notice_once(phone: Workflow) -> None:
    from concurrent.futures import ThreadPoolExecutor

    _close_orchestrator(phone)
    folder = phone.repo / ".local/workflow/stuck.pending"
    folder.mkdir()
    (folder / "example.json").write_text(json.dumps({"line": "stuck? ticket-7 (45 min)"}))
    # Explicit names bypass pacing, making both callers attempt the same pending notices.
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(_wake, phone, "ticket-7", at=_at(12)) for _ in range(2)]
        results = [call.result() for call in calls]
    assert all(done.returncode == 0 for done in results), [done.stderr for done in results]
    assert [push.message for push in phone.pushes()] == [
        "Orchestrator is not open.\nstuck? ticket-7 (45 min)",
        "Sent their instruction again: ticket-7.",
    ]


def test_closed_orchestrator_reset_names_ring_once_until_session_delivery(phone: Workflow) -> None:
    _close_orchestrator(phone)
    assert _wake(phone, "ticket-7", at=_at(12)).returncode == 0
    assert _wake(phone, at=_at(12, 6)).returncode == 0
    assert _wake(phone, "audit-9", at=_at(12, 7)).returncode == 0
    assert _wake(phone, at=_at(12, 13)).returncode == 0
    assert [push.message for push in phone.pushes()] == [
        "Orchestrator is not open.\nSent their instruction again: ticket-7.",
        "Sent their instruction again: audit-9.",
    ]
    phone.orchestrator("busy")
    assert _wake(phone, at=_at(12, 19)).returncode == 0
    assert "Sent their instruction again: ticket-7 audit-9." in phone.sent()[0]
    _close_orchestrator(phone)
    assert _wake(phone, "ticket-7", at=_at(12, 20)).returncode == 0
    assert len(phone.pushes()) == 3
    assert phone.pushes()[-1].message.startswith("Orchestrator is not open.\n")


def test_a_question_to_the_owner_is_named_once_at_any_hour(day: Workflow) -> None:
    _stop(day, "review-7", "Merge it or send it back?\n\nReply 1 or 2", _at(10, 0))

    told = _wake(day, at=_at(10, 8))
    again = _wake(day, at=_at(10, 30))

    assert told.returncode == 0, told.stderr
    assert again.returncode == 0, again.stderr
    [prompt] = day.sent()
    assert "(checks passing).\nasking the owner: review-7 (8 min)\nLog: ~/" in prompt
    assert "  asking the owner: review-7 (8 min)" in day.wake_log.read_text()


def test_a_session_waiting_for_its_own_job_is_not_named(day: Workflow) -> None:
    day.run_script("notify", "waiting", env={"WORKFLOW_SESSION": "review-7"})
    _stop(day, "review-7", "Checks are running; I continue when they finish.", _at(10, 0))

    _wake(day, at=_at(10, 8))

    assert day.sent() == []


def test_a_finished_session_is_not_named(day: Workflow) -> None:
    _stop(day, "review-7", "Merged as one commit.\n\nreview finished", _at(10, 0))

    _wake(day, at=_at(10, 8))

    assert day.sent() == []


def test_a_question_that_was_answered_is_not_named(day: Workflow) -> None:
    _stop(day, "review-7", "Reply 1 or 2", _at(10, 0))
    day.notify({"hook_event_name": "UserPromptSubmit", "prompt": "1"}, session="review-7")

    _wake(day, at=_at(10, 8))

    assert day.sent() == []


def test_a_new_question_of_the_same_session_is_named_again(day: Workflow) -> None:
    _stop(day, "review-7", "Reply 1 or 2", _at(10, 0))
    _wake(day, at=_at(10, 3))
    day.notify({"hook_event_name": "UserPromptSubmit", "prompt": "1"}, session="review-7")
    _stop(day, "review-7", "The checks failed. Reply 3 or 4", _at(10, 20))

    _wake(day, at=_at(10, 26))

    assert len(day.sent()) == 2
    assert "\nasking the owner: review-7 (6 min)\n" in day.sent()[1]


def test_several_sessions_asking_are_named_on_one_line(day: Workflow) -> None:
    _stop(day, "review-7", "Reply 1 or 2", _at(10, 0))
    _stop(day, "ticket-7", "Which limit do you want: 500 or 1,000?", _at(10, 7))

    _wake(day, at=_at(10, 15))

    [prompt] = day.sent()
    assert "\nasking the owner: review-7 (15 min), ticket-7 (8 min)\n" in prompt


def test_a_session_that_no_longer_runs_is_not_named(day: Workflow) -> None:
    _stop(day, "review-7", "Reply 1 or 2", _at(10, 0))
    (day.state / "tmux" / "review-7").unlink()

    _wake(day, at=_at(10, 8))

    assert day.sent() == []


def test_a_question_whose_check_in_failed_is_tried_again(day: Workflow) -> None:
    _stop(day, "review-7", "Reply 1 or 2", _at(10, 0))
    (day.state / "send-fails").touch()
    failed = _wake(day, at=_at(10, 3))
    (day.state / "send-fails").unlink()

    soon = _wake(day, at=_at(10, 6))
    sent_soon = len(day.sent())
    _wake(day, at=_at(10, 9))

    assert failed.returncode == 1
    assert soon.returncode == 0
    assert sent_soon == 1
    assert len(day.sent()) == 2
    assert "\nasking the owner: review-7 (9 min)\n" in day.sent()[1]


def test_a_question_already_told_is_still_named_in_a_later_check_in(day: Workflow) -> None:
    _stop(day, "review-7", "Reply 1 or 2", _at(22, 0))
    day.orchestrator("idle")
    _wake(day, at=_at(22, 1))
    day.list_pull_request(7, draft=False)

    _wake(day, at=_at(22, 21))

    assert len(day.sent()) == 2
    assert "\nasking the owner: review-7 (21 min)\n" in day.sent()[1]


def test_a_session_working_again_on_its_own_job_is_not_named(day: Workflow) -> None:
    _stop(day, "review-7", "Reply 1 or 2", _at(10, 0))
    day.notify(
        {"hook_event_name": "UserPromptSubmit", "source": "background_task_output"},
        session="review-7",
    )

    _wake(day, at=_at(10, 8))

    assert day.sent() == []


def test_a_codex_bridge_whose_codex_asks_is_named(day: Workflow) -> None:
    (day.notes(7) / "ticket-7.codex").parent.mkdir(parents=True, exist_ok=True)
    (day.notes(7) / "ticket-7.codex").touch()
    _stop(day, "ticket-7", "Codex asks: which limit, 500 or 1,000?", _at(10, 0))

    _wake(day, at=_at(10, 4))

    [prompt] = day.sent()
    assert "\nasking the owner: ticket-7 (4 min)\n" in prompt


def test_an_unrelated_bridge_prompt_keeps_the_question_in_wake(day: Workflow) -> None:
    notes = day.notes(7)
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "ticket-7.codex").touch()
    _stop(day, "ticket-7", "Approve the summary?\nReply 1 to approve.\nReply 2 to revise.", _at(10))
    asked = (notes / "ticket-7.asking").read_text()

    for minute, prompt in [(1, "What is the status?"), (2, "Show example-app's checks.")]:
        day.notify({"hook_event_name": "UserPromptSubmit", "prompt": prompt}, session="ticket-7")
        assert _wake(day, "ticket-7", at=_at(10, minute)).returncode == 0
        assert f"\nasking the owner: ticket-7 ({minute} min)\n" in day.sent()[-1]
        assert (notes / "ticket-7.asking").read_text() == asked
    day.notify({"hook_event_name": "UserPromptSubmit", "prompt": "Please use 2."}, session="ticket-7")
    assert _wake(day, "ticket-7", at=_at(10, 4)).returncode == 0
    assert "asking the owner:" not in day.sent()[-1]
    assert not (notes / "ticket-7.asking").exists()


def test_a_replacement_bridge_question_is_named_with_its_own_age(day: Workflow) -> None:
    notes = day.notes(7)
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "ticket-7.codex").touch()
    _stop(day, "ticket-7", "Approve the summary?\nReply 1 or 2.", _at(9))
    day.notify({"hook_event_name": "UserPromptSubmit", "prompt": "yes, approve it"},
               session="ticket-7")
    _stop(day, "ticket-7", 'Which name?\nReply "alpha" or "beta".', _at(10))

    done = _wake(day, "ticket-7", at=_at(10, 4))

    assert done.returncode == 0, done.stderr
    assert "\nasking the owner: ticket-7 (4 min)\n" in day.sent()[-1]
    assert "asking the owner: ticket-7 (64 min)" not in day.sent()[-1]
    assert "asking the owner: ticket-7 (4 min)" in day.wake_log.read_text()


def test_the_bridge_pane_keeps_asking_through_unrelated_prompts(day: Workflow) -> None:
    pane = (Path(__file__).parent / "fixtures/bridge_asking/pane.txt").read_text()
    turns = pane.split("❯ ")[1:]
    assert len(turns) == 4
    assert all(turn.startswith("__WORKFLOW_CODEX_TURN__\n") for turn in turns[:2])
    question = turns[1].split("\n", 1)[1].split("\n✻ ", 1)[0]
    notes = day.notes(7)
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "ticket-7.codex").touch()
    _stop(day, "ticket-7", question, _at(10))
    asked = (notes / "ticket-7.asking").read_text()
    metadata = (notes / "ticket-7.question").read_text()
    assert json.loads(metadata)["reply_words"] == ["1", "2"]

    # Replay the owner prompts and the intervening bridge response in pane order.
    for minute, turn in enumerate(turns[2:], start=1):
        prompt, _, response = turn.partition("\n")
        done = day.notify(
            {"hook_event_name": "UserPromptSubmit", "prompt": prompt}, session="ticket-7",
        )
        assert done.returncode == 0, done.stderr
        assert (notes / "ticket-7.asking").read_text() == asked
        assert (notes / "ticket-7.owner-reply").read_text() == prompt
        if response.strip():
            _stop(day, "ticket-7", response.split("\n✻ ", 1)[0], _at(10, minute))
        assert (notes / "ticket-7.asking").read_text() == asked
        assert (notes / "ticket-7.question").read_text() == metadata
        done = _wake(day, "ticket-7", at=_at(10, minute))
        assert done.returncode == 0, done.stderr
        line = f"asking the owner: ticket-7 ({minute} min)"
        assert f"\n{line}\n" in day.sent()[-1]
        assert line in day.wake_log.read_text()

    done = day.notify(
        {"hook_event_name": "UserPromptSubmit", "prompt": "Please use 2."}, session="ticket-7",
    )
    assert done.returncode == 0, done.stderr
    assert not (notes / "ticket-7.asking").exists()
    assert not (notes / "ticket-7.question").exists()
    assert _wake(day, "ticket-7", at=_at(10, 3)).returncode == 0
    assert "asking the owner:" not in day.sent()[-1]


def test_a_changed_pull_request_head_clears_the_bridge_question(day: Workflow) -> None:
    notes = day.notes(7)
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "ticket-7.codex").touch()
    _stop(day, "ticket-7", "Approve the summary?\nReply 1 or 2.", _at(10))
    native = json.dumps({"last-assistant-message": "Approve the summary?\nReply 1 or 2."})
    (notes / "ticket-7.codex-turn.json").write_text(native)
    # The worktree has not moved: the question follows the pull request's head.
    day.push_from_elsewhere(7)

    assert _wake(day, "ticket-7", at=_at(10, 4)).returncode == 0

    assert "asking the owner:" not in day.sent()[-1]
    assert not (notes / "ticket-7.asking").exists()
    assert (notes / "ticket-7.codex-followed-up").read_text() == native
    day.run_script("notify", "recheck", env={"WORKFLOW_SESSION": "ticket-7"})
    assert not (notes / "ticket-7.asking").exists()


def test_an_unpushed_commit_does_not_clear_a_new_bridge_question(day: Workflow) -> None:
    notes = day.notes(7)
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "ticket-7.codex").touch()
    day.git("commit", "--quiet", "--allow-empty", "-m", "feat: prepare summary", cwd=day.worktree(7))
    _stop(day, "ticket-7", "Approve the summary?\nReply 1 or 2.", _at(10))

    assert _wake(day, "ticket-7", at=_at(10, 4)).returncode == 0

    assert "asking the owner: ticket-7 (4 min)" in day.sent()[-1]
    assert (notes / "ticket-7.asking").exists()


def test_head_cleanup_leaves_a_distinct_new_native_question_for_recovery(day: Workflow) -> None:
    notes = day.notes(7)
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "ticket-7.codex").touch()
    _stop(day, "ticket-7", "Approve the summary?\nReply 1 or 2.", _at(10))
    day.push_from_elsewhere(7)
    message = "Approve the next summary?\nReply 3 or 4."
    (notes / "ticket-7.codex-turn.json").write_text(json.dumps({"last-assistant-message": message}))
    # The native callback arrived, but the bridge has not relayed its Stop yet.

    assert _wake(day, "ticket-7", at=_at(10, 2)).returncode == 0
    assert not (notes / "ticket-7.asking").exists()
    assert day.run_script("notify", "recheck", env={"WORKFLOW_SESSION": "ticket-7"}).returncode == 0

    assert (notes / "ticket-7.asking").exists()
    assert json.loads((notes / "ticket-7.question").read_text())["reply_words"] == ["3", "4"]


def test_a_native_callback_during_head_cleanup_remains_recoverable(day: Workflow) -> None:
    notes = day.notes(7)
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "ticket-7.codex").touch()
    message = "Approve the summary?\nReply 1 or 2."
    native = notes / "ticket-7.codex-turn.json"
    original = json.dumps({"last-assistant-message": message})
    native.write_text(original)
    _stop(day, "ticket-7", message, _at(10))
    day.push_from_elsewhere(7)
    replacement = day.state / "next-native-turn.json"
    replacement.write_text(json.dumps({"last-assistant-message": "Approve the next summary?\nReply 3 or 4."}))
    injected = day.state / "native-callback-injected"
    jq = shutil.which("jq", path=day.env["PATH"])
    assert jq is not None
    # Replace the live turn while cleanup parses the already captured old turn.
    day.fake("jq", f'''#!/bin/bash
if [[ "$1" == -er && "$2" == '.["last-assistant-message"] | strings' && ! -e "{injected}" ]]; then
  cp "{replacement}" "{native}"
  touch "{injected}"
fi
exec {shlex.quote(jq)} "$@"
''')

    assert _wake(day, "ticket-7", at=_at(10, 2)).returncode == 0
    assert injected.exists()
    assert (notes / "ticket-7.codex-followed-up").read_text() == original
    assert day.run_script("notify", "recheck", env={"WORKFLOW_SESSION": "ticket-7"}).returncode == 0

    assert (notes / "ticket-7.asking").exists()
    assert json.loads((notes / "ticket-7.question").read_text())["reply_words"] == ["3", "4"]


def test_an_unread_head_keeps_a_bridge_question_until_a_change_is_known(day: Workflow) -> None:
    notes = day.notes(7)
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "ticket-7.codex").touch()
    unavailable = day.state / "fail-gh-view-7"
    unavailable.touch()
    _stop(day, "ticket-7", "Approve the summary?\nReply 1 or 2.", _at(10))
    assert _wake(day, "ticket-7", at=_at(10, 1)).returncode == 0
    assert "asking the owner:" in day.sent()[-1]
    unavailable.unlink()
    assert _wake(day, "ticket-7", at=_at(10, 2)).returncode == 0
    assert "asking the owner:" in day.sent()[-1]
    day.push_from_elsewhere(7)

    assert _wake(day, "ticket-7", at=_at(10, 4)).returncode == 0

    assert not (notes / "ticket-7.asking").exists()


def test_a_delayed_head_read_cannot_remove_a_new_bridge_question(day: Workflow) -> None:
    notes = day.notes(7)
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "ticket-7.codex").touch()
    _stop(day, "ticket-7", "Approve the summary?\nReply 1 or 2.", _at(10))
    day.push_from_elsewhere(7)
    entered, release = day.state / "head-read-entered", day.state / "head-read-release"
    day.fake("gh-original", (day.bin / "gh").read_text())
    day.fake("gh", f'''#!/bin/bash
if [[ "$1 $2 $4 $5" == "pr view --json state,headRefName,headRefOid" && ! -e "{release}" ]]; then
  answer=$("{day.bin / "gh-original"}" "$@") || exit 1
  touch "{entered}"
  for attempt in {{1..300}}; do
    [[ ! -e "{release}" ]] || break
    sleep 0.01
  done
  printf '%s\\n' "$answer"
  exit 0
fi
exec "{day.bin / "gh-original"}" "$@"
''')
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_wake, day, "ticket-7", at=_at(10, 1))
        try:
            until = time.monotonic() + 3
            while not entered.exists() and time.monotonic() < until:
                time.sleep(0.01)
            assert entered.exists(), "wake did not start its head read"
            day.notify({"hook_event_name": "UserPromptSubmit", "prompt": "1"}, session="ticket-7")
            _stop(day, "ticket-7", "Approve the next summary?\nReply 1 or 2.", _at(10, 2))
            asked = (notes / "ticket-7.asking").read_text()
            metadata = (notes / "ticket-7.question").read_text()
        finally:
            release.touch()
        result = pending.result(timeout=15)
    assert result.returncode == 0, result.stderr
    assert (notes / "ticket-7.asking").read_text() == asked
    assert (notes / "ticket-7.question").read_text() == metadata


def test_a_question_of_a_session_that_ended_brings_no_check_in_by_day(day: Workflow) -> None:
    _stop(day, "review-7", "Reply 1 or 2", _at(10, 0))
    (day.state / "tmux" / "review-7").unlink()
    day.orchestrator("idle")

    _wake(day, at=_at(10, 8))

    assert day.sent() == []


def test_a_question_told_before_its_own_job_ran_is_not_told_again(day: Workflow) -> None:
    _stop(day, "review-7", "Reply 1 or 2", _at(10, 0))
    _wake(day, at=_at(10, 3))
    day.notify(
        {"hook_event_name": "UserPromptSubmit", "source": "background_task_output"},
        session="review-7",
    )
    _wake(day, "ticket-7", at=_at(10, 9))
    _stop(day, "review-7", "Reply 1 or 2", _at(10, 12))

    _wake(day, at=_at(10, 18))

    assert len(day.sent()) == 2
    assert "asking the owner" not in day.sent()[1]


def test_pull_request_read_retries_server_errors_before_check_in(night: Workflow) -> None:
    night.orchestrator("idle")
    night.fake("gh-real", (night.bin / "gh").read_text())
    counter = night.state / "list-attempts"
    night.fake(
        "gh",
        f'''#!/bin/bash
if [[ "$1 $2" == "pr list" ]]; then
  count=0
  [[ ! -f "{counter}" ]] || read -r count < "{counter}"
  count=$((count + 1))
  echo "$count" > "{counter}"
  if ((count <= 2)); then echo 'gh: Server Error (HTTP 502)' >&2; exit 1; fi
fi
exec "{night.bin / "gh-real"}" "$@"
''',
    )

    done = _wake(night)

    assert done.returncode == 0, done.stderr
    assert counter.read_text().strip() == "3"
    [prompt] = night.sent()
    assert "drafts 7; waiting tickets 12; ready medium 9 (checks passing)" in prompt


def _analysis(workflow: Workflow, url: str, proposals: list[str]) -> Path:
    pending = workflow.repo / ".local/workflow/analyses.pending"
    pending.mkdir(parents=True, exist_ok=True)
    event = pending / "day-2026-10-13.json"
    event.write_text(
        json.dumps(
            {
                "name": "day-2026-10-13",
                "report": ".local/analyses/day-2026-10-13/report.md",
                "url": url,
                "proposals": proposals,
            }
        )
    )
    # A note the tick is still writing is not read.
    (pending / ".day-2026-10-14.json").write_text("{")
    return event


def test_analysis_notice_is_told_after_an_ignored_analyst_start(night: Workflow) -> None:
    night.orchestrator("idle")
    assert _wake(night, at=_at(3)).returncode == 0
    night.add_analyst("day-2026-10-13")
    night.running("analyst-day-2026-10-13")
    assert _wake(night, at=_at(3, 21)).returncode == 0
    assert len(night.sent()) == 1
    night.orchestrator("busy")
    event = _analysis(night, "https://docs.example.com/analysis-1", ["1. Example proposal"])

    assert _wake(night, at=_at(3, 26)).returncode == 0

    assert len(night.sent()) == 2
    assert "analyst-day-2026-10-13 busy" in night.sent()[-1]
    assert (
        "Workflow analysis day-2026-10-13 (report https://docs.example.com/analysis-1): "
        "1. Example proposal." in night.sent()[-1]
    )
    assert not event.exists()
    assert _wake(night, at=_at(3, 31)).returncode == 0
    assert len(night.sent()) == 2


def test_a_finished_analysis_is_told_once_by_day_with_its_link_and_proposals(
    night: Workflow,
) -> None:
    night.orchestrator("busy")
    event = _analysis(
        night,
        "https://docs.example.com/analysis-1",
        ["1. The tick starts tickets by itself", "2. A lost check is re-run by the gate"],
    )
    (night.state / "send-fails").touch()

    failed = _wake(night, at=_at(9, 0))
    assert failed.returncode == 1
    assert event.exists()
    (night.state / "send-fails").unlink()
    first = _wake(night, at=_at(9, 5))
    second = _wake(night, at=_at(9, 10))

    assert first.returncode == second.returncode == 0, first.stderr
    [_, prompt] = night.sent()  # one failed attempt, then one delivered message
    assert (
        " Workflow analysis day-2026-10-13 (report https://docs.example.com/analysis-1): "
        "1. The tick starts tickets by itself; 2. A lost check is re-run by the gate." in prompt
    )
    assert not event.exists()


def test_an_analysis_without_proposals_says_so(night: Workflow) -> None:
    night.orchestrator("idle")
    _analysis(night, "https://docs.example.com/analysis-2", [])

    done = _wake(night, at=_at(9, 0))

    assert done.returncode == 0, done.stderr
    assert (
        " Workflow analysis day-2026-10-13 (report https://docs.example.com/analysis-2): "
        "no proposals." in night.sent()[-1]
    )


def test_an_analysis_that_ended_without_its_report_is_told(night: Workflow) -> None:
    night.orchestrator("idle")
    _analysis(night, "", [])

    done = _wake(night, at=_at(9, 0))

    assert done.returncode == 0, done.stderr
    assert (
        " Workflow analysis day-2026-10-13 ended without publishing its report "
        "(.local/analyses/day-2026-10-13/report.md)." in night.sent()[-1]
    )


# The questions the tick answered for the owner (`tick`, "Owner only: no").


def _answered(workflow: Workflow, name: str, reply: str, at: dict[str, str]) -> None:
    folder = workflow.repo / ".local" / "workflow" / "answered-for-owner.pending"
    folder.mkdir(parents=True, exist_ok=True)
    moment = int(at["WORKFLOW_NOW"])
    (folder / f"{moment}-{name}.json").write_text(
        json.dumps({"name": name, "reply": reply, "at": moment})
    )


def test_answers_given_overnight_wait_for_the_morning_check_in_and_are_listed_once(
    night: Workflow,
) -> None:
    night.orchestrator("idle")
    _answered(night, "ticket-7", "1", _at(23, 10))
    _answered(night, "review-7", "merge it", _at(3, 12, day=14))

    _wake(night, at=_at(23, 20))
    _wake(night, at=_at(7, 50, day=14))
    night.orchestrator("busy")
    morning = _wake(night, at=_at(8, 0, day=14))
    _wake(night, at=_at(8, 5, day=14))
    _wake(night, at=_at(8, 30, day=14))

    assert morning.returncode == 0, morning.stderr
    sent = night.sent()
    assert len(sent) == 2
    assert "answered for the owner" not in sent[0]
    assert (
        '\nanswered for the owner: ticket-7, "1" (23:10)\n'
        'answered for the owner: review-7, "merge it" (03:12)\n'
    ) in sent[1]
    assert not list((night.repo / ".local/workflow/answered-for-owner.pending").iterdir())
    assert 'answered for the owner: ticket-7, "1" (23:10)' in night.wake_log.read_text()


def test_an_answer_given_in_the_day_is_told_at_the_next_look_once(day: Workflow) -> None:
    _answered(day, "review-7", "1", _at(14, 0))

    told = _wake(day, at=_at(14, 3))
    _wake(day, at=_at(14, 10))
    _wake(day, at=_at(15, 0))

    assert told.returncode == 0, told.stderr
    [prompt] = day.sent()
    assert '\nanswered for the owner: review-7, "1" (14:00)\n' in prompt


def test_an_answer_the_wake_could_not_send_is_sent_later(day: Workflow) -> None:
    _answered(day, "review-7", "1", _at(14, 0))
    (day.state / "send-fails").touch()
    _wake(day, at=_at(14, 3))
    (day.state / "send-fails").unlink()

    _wake(day, at=_at(14, 9))

    assert '\nanswered for the owner: review-7, "1" (14:00)\n' in day.sent()[-1]
    assert not list((day.repo / ".local/workflow/answered-for-owner.pending").iterdir())



@pytest.mark.parametrize("kind", ["prefix-queues", "never-started", "ignored-checks"])
def test_a_prefix_queue_warning_is_told_once_and_kept_until_delivery(night: Workflow, kind: str) -> None:
    night.orchestrator("busy")
    pending = night.repo / f".local/workflow/{kind}.pending"
    pending.mkdir(parents=True)
    event = pending / "100-2.json"
    line = "scratch run 100 attempt 2 has a job queued past 20 minutes; still waiting"
    event.write_text(json.dumps({"line": line}))
    (night.state / "send-fails").touch()
    assert _wake(night, at=_at(12, 0)).returncode == 1
    assert event.exists()
    (night.state / "send-fails").unlink()
    assert _wake(night, at=_at(12, 5)).returncode == 0
    assert _wake(night, at=_at(12, 10)).returncode == 0
    assert len(night.sent()) == 2
    assert f"\n{line}\n" in night.sent()[-1]
    assert not event.exists()
    assert (pending.with_name(f"{kind}.sent") / event.name).exists()


def test_a_runner_download_notice_is_delivered_once_and_retained_on_failure(night: Workflow) -> None:
    night.orchestrator("busy")
    folder = night.repo / ".local/workflow"
    pending = folder / "runner-downloads.pending/20.json"
    pending.parent.mkdir(parents=True)
    line = (
        "Runner example-runner failed image downloads again in run 20: "
        "short read: expected 1048576 bytes but got 0: unexpected EOF; repair its cache"
    )
    pending.write_text(json.dumps({"line": line}))
    (night.state / "send-fails").touch()
    done = _wake(night, at=_at(11))
    assert done.returncode == 1
    assert pending.exists()
    (night.state / "send-fails").unlink()
    done = _wake(night, at=_at(11, 6))
    assert done.returncode == 0, done.stderr
    assert night.sent()[-1].count(line) == 1
    assert not pending.exists()
    assert (folder / "runner-downloads.sent/20.json").exists()
    count = len(night.sent())
    done = _wake(night, at=_at(11, 12))
    assert done.returncode == 0, done.stderr
    assert len(night.sent()) == count


@pytest.mark.parametrize("registration", ["missing", "empty", "closed"])
def test_three_failed_ticks_without_an_orchestrator_ring_once(
    night: Workflow, registration: str,
) -> None:
    from workflow.test_notify import _TOKEN, _USER

    keys = night.root / "home/agents/.env"
    keys.parent.mkdir(exist_ok=True)
    keys.write_text(f"PUSHOVER_USER={_USER}\nPUSHOVER_TOKEN={_TOKEN}\n")
    night.orchestrator("idle", name="available")
    folder = night.repo / ".local/workflow"
    (folder / "main-status").write_text("main: green\n")
    if registration == "missing":
        (folder / "orchestrator").unlink()
    else:
        (folder / "orchestrator").write_text("" if registration == "empty" else "closed\n")
    error = "fatal: cannot fetch main\nMore detail that must not ring."
    for _ in range(2):
        night.run_script("wake", "--tick-result", "1", error, env=_at(12))
    assert night.pushes() == []
    for _ in range(2):
        night.run_script("wake", "--tick-result", "1", error, env=_at(12))
    [push] = night.pushes()
    assert "fatal: cannot fetch main" in push.message
    assert "More detail" not in push.message
    assert "write the open session's name to .local/workflow/orchestrator" in push.message
    assert "main checkout" in push.message
    assert "phone" in night.wake_log.read_text()
    assert night.sent() == []

    night.run_script("wake", "--tick-result", "0", "", env=_at(12))
    for _ in range(3):
        night.run_script("wake", "--tick-result", "1", error, env=_at(12))
    assert len(night.pushes()) == 2


@pytest.mark.parametrize("status", ["idle", "busy"])
def test_persistent_failure_tells_the_open_orchestrator_without_a_phone_push(
    night: Workflow, status: str,
) -> None:
    night.orchestrator(status)
    for _ in range(4):
        done = night.run_script("wake", "--tick-result", "1", "fatal: cannot fetch main", env=_at(12))
        assert done.returncode == 0, done.stderr
    [message] = night.sent()
    assert "fatal: cannot fetch main" in message
    assert night.pushes() == []
    assert not night.missed_pushes.exists()


def test_losing_the_orchestrator_during_a_failure_stretch_still_rings(night: Workflow) -> None:
    from workflow.test_notify import _TOKEN, _USER

    keys = night.root / "home/agents/.env"
    keys.parent.mkdir(exist_ok=True)
    keys.write_text(f"PUSHOVER_USER={_USER}\nPUSHOVER_TOKEN={_TOKEN}\n")
    night.orchestrator("busy")
    for _ in range(3):
        night.run_script("wake", "--tick-result", "1", "cannot fetch main", env=_at(12))
    assert len(night.sent()) == 1
    assert night.pushes() == []
    (night.state / "agents.json").write_text("[]")
    for _ in range(2):
        night.run_script("wake", "--tick-result", "1", "cannot fetch main", env=_at(12))
    assert len(night.pushes()) == 1


def test_unknown_main_has_its_own_stretch_and_readable_main_resets_it(night: Workflow) -> None:
    from workflow.test_notify import _TOKEN, _USER

    keys = night.root / "home/agents/.env"
    keys.parent.mkdir(exist_ok=True)
    keys.write_text(f"PUSHOVER_USER={_USER}\nPUSHOVER_TOKEN={_TOKEN}\n")
    folder = night.repo / ".local/workflow"
    folder.mkdir(parents=True, exist_ok=True)
    report = folder / "main-status"
    report.write_text("main: unknown, cannot read CI\n")
    for _ in range(2):
        night.run_script("wake", "--tick-result", "0", "", env=_at(12))
    assert night.pushes() == []
    for _ in range(2):
        night.run_script("wake", "--tick-result", "0", "", env=_at(12))
    [push] = night.pushes()
    assert "main: unknown, cannot read CI" in push.message
    report.write_text("main: pending\n")
    night.run_script("wake", "--tick-result", "1", "another failure", env=_at(12))
    report.write_text("main: unknown, cannot read CI\n")
    for _ in range(3):
        night.run_script("wake", "--tick-result", "0", "", env=_at(12))
    assert len(night.pushes()) == 2


def test_shadow_result_neither_counts_nor_rings(night: Workflow) -> None:
    for _ in range(4):
        night.run_script("wake", "--tick-result", "1", "failure",
                         env={**_at(12), "SHIPLINE_SHADOW": str(night.root / "shadow.log")})
    assert night.pushes() == []
    assert not (night.repo / ".local/workflow/tick-failures").exists()
    assert night.sent() == []



def test_a_missed_phone_push_is_retried_until_delivered_once(night: Workflow) -> None:
    from workflow.test_notify import _TOKEN, _USER

    keys = night.root / "home/agents/.env"
    keys.parent.mkdir(exist_ok=True)
    keys.write_text(f"PUSHOVER_USER={_USER}\nPUSHOVER_TOKEN={_TOKEN}\n")
    for _ in range(2):
        night.run_script("wake", "--tick-result", "1", "cannot fetch main", env=_at(12))
    (night.state / "pushover-fails").touch()
    failed = night.run_script("wake", "--tick-result", "1", "cannot fetch main", env=_at(12))
    assert failed.returncode == 1
    assert len(night.pushes()) == 1
    [line] = night.missed_pushes.read_text().splitlines()
    assert "Workflow needs you" in line and "cannot fetch main" in line
    assert "orchestrator" in line
    (night.state / "pushover-fails").unlink()
    for _ in range(2):
        done = night.run_script("wake", "--tick-result", "1", "cannot fetch main", env=_at(12))
        assert done.returncode == 0, done.stderr
    assert len(night.pushes()) == 2  # one failed attempt, then one delivered push


def test_an_undelivered_alert_to_an_open_orchestrator_is_retried(night: Workflow) -> None:
    night.orchestrator("busy")
    for _ in range(2):
        night.run_script("wake", "--tick-result", "1", "cannot fetch main", env=_at(12))
    (night.state / "send-fails").touch()
    failed = night.run_script("wake", "--tick-result", "1", "cannot fetch main", env=_at(12))
    assert failed.returncode == 1
    (night.state / "send-fails").unlink()
    delivered = night.run_script("wake", "--tick-result", "1", "cannot fetch main", env=_at(12))
    assert delivered.returncode == 0, delivered.stderr
    assert len(night.sent()) == 2
    assert night.pushes() == []
    assert not night.missed_pushes.exists()


@pytest.mark.parametrize("status", ["129", "130", "143"])
def test_an_operator_stop_neither_advances_nor_resets_a_failure_stretch(
    night: Workflow, status: str,
) -> None:
    for _ in range(2):
        night.run_script("wake", "--tick-result", "1", "cannot fetch main", env=_at(12))
    for _ in range(3):
        done = night.run_script("wake", "--tick-result", status, "stopped", env=_at(12))
        assert done.returncode == 0, done.stderr
    assert not night.missed_pushes.exists()
    night.run_script("wake", "--tick-result", "1", "cannot fetch main", env=_at(12))
    [line] = night.missed_pushes.read_text().splitlines()
    assert "Tick failed 3 runs in a row: cannot fetch main" in line


@pytest.fixture
def held_starts(workflow: Workflow) -> Workflow:
    from workflow.test_ticket_starts import _draft
    from workflow.test_notify import _TOKEN, _USER

    workflow.orchestrator("busy")
    for number in (7, 8):
        _draft(workflow, number, "README.md", body="## Files\n\nREADME.md\n")
    cache = workflow.state / "unread-usage.json"
    cache.write_text("{}")
    workflow.env["WORKFLOW_USAGE_CACHE"] = str(cache)
    keys = workflow.root / "home/agents/.env"
    keys.parent.mkdir(exist_ok=True)
    keys.write_text(f"PUSHOVER_USER={_USER}\nPUSHOVER_TOKEN={_TOKEN}\n")
    return workflow


def _held_pick(workflow: Workflow, minute: int, *, hour: int = 12) -> None:
    from workflow.test_ticket_starts import _pick, _room_since

    moment = int(_at(hour)["WORKFLOW_NOW"]) + minute * 60
    _room_since(workflow, moment)
    _pick(workflow, moment)


def _held_wake(
    workflow: Workflow, minute: int, *, hour: int = 12, **extra: str
) -> subprocess.CompletedProcess[str]:
    at = {**_at(hour), **extra}
    at["WORKFLOW_NOW"] = str(int(at["WORKFLOW_NOW"]) + minute * 60)
    return _wake(workflow, at=at)


@pytest.mark.parametrize("minutes", [59, 60])
def test_unread_usage_is_quiet_for_the_first_hour(held_starts: Workflow, minutes: int) -> None:
    _held_pick(held_starts, 0)
    _held_pick(held_starts, minutes)
    assert _held_wake(held_starts, minutes).returncode == 0
    assert held_starts.sent() == []
    assert held_starts.pushes() == []


@pytest.mark.parametrize("hour", [0, 12])
def test_unread_usage_tells_a_busy_orchestrator_once_at_any_hour(
    held_starts: Workflow, hour: int,
) -> None:
    for minute in (0, 59, 61, 67, 95):
        _held_pick(held_starts, minute, hour=hour)
        done = _held_wake(held_starts, minute, hour=hour)
        assert done.returncode == 0, done.stderr
    [message] = held_starts.sent()
    assert "starts held: usage unread for 1 h, 2 tickets waiting" in message
    assert held_starts.pushes() == []


def test_unread_usage_rings_once_after_two_hours(held_starts: Workflow) -> None:
    for minute in (0, 61, 120, 126, 180):
        _held_pick(held_starts, minute)
        done = _held_wake(held_starts, minute)
        assert done.returncode == 0, done.stderr
    [push] = held_starts.pushes()
    assert push.message == "starts held: usage unread for 2 h, 2 tickets waiting"
    assert len(held_starts.sent()) == 1


def test_readable_usage_ends_the_alarm_once_and_a_new_stretch_rearms(held_starts: Workflow) -> None:
    for minute in (0, 61):
        _held_pick(held_starts, minute)
        assert _held_wake(held_starts, minute).returncode == 0
    cache = Path(held_starts.env["WORKFLOW_USAGE_CACHE"])
    # A readable window above the ceiling still ends the unread-usage alarm.
    cache.write_text(json.dumps({"five_hour": {
        "utilization": 95, "resets_at": "2026-10-14T05:10:00+00:00",
    }}))
    for minute in (67, 73):
        _held_pick(held_starts, minute)
        assert _held_wake(held_starts, minute).returncode == 0
    assert sum("starts resumed" in message for message in held_starts.sent()) == 1
    assert held_starts.pushes() == []
    cache.write_text("{}")
    for minute in (80, 141, 200):
        _held_pick(held_starts, minute)
        assert _held_wake(held_starts, minute).returncode == 0
    assert sum("starts held:" in message for message in held_starts.sent()) == 2
    assert len(held_starts.pushes()) == 1


@pytest.mark.parametrize("delivered", [False, True])
def test_an_interrupted_usage_alert_still_reports_the_end(
    held_starts: Workflow, delivered: bool,
) -> None:
    _held_pick(held_starts, 0)
    record = held_starts.repo / ".local/workflow/ticket-starts-usage.json"
    before_alert = record.read_text()
    _held_pick(held_starts, 61)
    # Publication succeeded, but the pick stopped before saving its new flags.
    record.write_text(before_alert)
    if delivered:
        assert _held_wake(held_starts, 61).returncode == 0
    Path(held_starts.env["WORKFLOW_USAGE_CACHE"]).write_text(json.dumps({"five_hour": {
        "utilization": 95, "resets_at": "2026-10-14T05:10:00+00:00",
    }}))
    for minute in (67, 73):
        _held_pick(held_starts, minute)
        assert _held_wake(held_starts, minute).returncode == 0
    assert sum("starts held:" in message for message in held_starts.sent()) == 1
    assert sum("starts resumed" in message for message in held_starts.sent()) == 1
    assert held_starts.pushes() == []


@pytest.mark.parametrize("reason", ["no tickets", "load", "plan", "ticket plan", "ceiling"])
def test_other_start_holds_never_raise_the_unread_alarm(held_starts: Workflow, reason: str) -> None:
    if reason == "no tickets":
        for number in (7, 8):
            held_starts.set_pull_request(number, "CLOSED", held_starts.git("rev-parse", "HEAD"))
    elif reason == "load":
        held_starts.loadavg_file.write_text("9.00 9.00 9.00 1/100 1234\n")
    elif reason in ("plan", "ticket plan"):
        (held_starts.repo / ".local/workflow/start-plan").write_text(
            "hold all\n" if reason == "plan" else "hold 7\nhold 8\n"
        )
    else:
        Path(held_starts.env["WORKFLOW_USAGE_CACHE"]).write_text(json.dumps({"five_hour": {
            "utilization": 95, "resets_at": "2026-10-14T05:10:00+00:00",
        }}))
    for minute in (0, 61, 120, 180):
        _held_pick(held_starts, minute)
        assert _held_wake(held_starts, minute).returncode == 0
    assert held_starts.sent() == []
    assert held_starts.pushes() == []


def test_unread_usage_alert_retries_delivery(held_starts: Workflow) -> None:
    _held_pick(held_starts, 0)
    _held_pick(held_starts, 61)
    (held_starts.state / "send-fails").touch()
    assert _held_wake(held_starts, 61).returncode == 1
    (held_starts.state / "send-fails").unlink()
    assert _held_wake(held_starts, 67).returncode == 0
    assert "starts held:" in held_starts.sent()[-1]
    _held_pick(held_starts, 120)
    (held_starts.state / "pushover-fails").touch()
    assert _held_wake(held_starts, 120).returncode == 1
    (held_starts.state / "pushover-fails").unlink()
    assert _held_wake(held_starts, 126).returncode == 0
    assert _held_wake(held_starts, 132).returncode == 0
    assert len(held_starts.pushes()) == 2  # failed attempt, then one delivery


def test_shadow_wake_neither_rings_nor_acknowledges_the_alarm(held_starts: Workflow) -> None:
    for minute in (0, 120):
        _held_pick(held_starts, minute)
    shadow = held_starts.root / "shadow.log"
    assert _held_wake(held_starts, 120, SHIPLINE_SHADOW=str(shadow)).returncode == 0
    assert held_starts.sent() == []
    assert held_starts.pushes() == []
    assert _held_wake(held_starts, 120).returncode == 0
    assert "starts held:" in held_starts.sent()[-1]
    assert len(held_starts.pushes()) == 1


def test_another_hold_interrupts_the_unread_stretch(held_starts: Workflow) -> None:
    _held_pick(held_starts, 0)
    _held_pick(held_starts, 59)
    held_starts.loadavg_file.write_text("9.00 9.00 9.00 1/100 1234\n")
    _held_pick(held_starts, 61)
    held_starts.loadavg_file.write_text("0.50 0.40 0.30 1/100 1234\n")
    for minute in (70, 129):
        _held_pick(held_starts, minute)
        assert _held_wake(held_starts, minute).returncode == 0
    assert held_starts.sent() == []
    _held_pick(held_starts, 131)
    assert _held_wake(held_starts, 131).returncode == 0
    assert "usage unread for 1 h" in held_starts.sent()[-1]
    assert held_starts.pushes() == []


@pytest.mark.parametrize("minutes,rings", [((0, 120, 126), 1), ((0, 61, 120, 126), 2)])
def test_the_phone_alarm_does_not_need_an_open_orchestrator(
    held_starts: Workflow, minutes: tuple[int, ...], rings: int,
) -> None:
    (held_starts.state / "agents.json").write_text("[]")
    for minute in minutes:
        _held_pick(held_starts, minute)
        assert _held_wake(held_starts, minute).returncode == 0
    assert held_starts.sent() == []
    assert len(held_starts.pushes()) == rings
    assert held_starts.pushes()[0].message.startswith("Orchestrator is not open.\nstarts held:")
    if rings == 2:
        assert held_starts.pushes()[1].message == "starts held: usage unread for 2 h, 2 tickets waiting"
    held_starts.orchestrator("busy")
    assert _held_wake(held_starts, 132).returncode == 0
    assert "starts held:" in held_starts.sent()[-1]


def test_parallel_wakes_ring_the_unread_usage_alarm_once(held_starts: Workflow) -> None:
    for minute in (0, 61):
        _held_pick(held_starts, minute)
        assert _held_wake(held_starts, minute).returncode == 0
    _held_pick(held_starts, 120)
    env = {**held_starts.env, **_at(14)}
    command = ["bash", str(held_starts.script.parent / "wake")]
    first = subprocess.Popen(command, cwd=held_starts.repo, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    second = subprocess.Popen(command, cwd=held_starts.repo, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        for process in (first, second):
            stdout, stderr = process.communicate(timeout=60)
            assert process.returncode == 0, stdout + stderr
    finally:
        for process in (first, second):
            if process.poll() is None:
                process.kill()
                process.wait()
    assert len(held_starts.pushes()) == 1


def test_a_failed_phone_push_does_not_silence_the_orchestrator_alert(held_starts: Workflow) -> None:
    for minute in (0, 120):
        _held_pick(held_starts, minute)
    (held_starts.state / "pushover-fails").touch()
    assert _held_wake(held_starts, 120).returncode == 1
    [message] = held_starts.sent()
    assert "starts held: usage unread for 2 h, 2 tickets waiting" in message
    (held_starts.state / "pushover-fails").unlink()
    assert _held_wake(held_starts, 126).returncode == 0
    assert len(held_starts.pushes()) == 2
    assert len(held_starts.sent()) == 1


def test_a_prefixed_installation_keeps_its_wake_notes_and_names_only_its_own_sessions(
    workflow: Workflow,
) -> None:
    workflow.prefixed()
    workflow.add_worktree(7)
    workflow.running("exampleapp-ticket-7")
    # Sessions of other installations on the machine: one from before prefixes, one with its own.
    workflow.running("ticket-8")
    workflow.running("otherapp-audit-9")
    workflow.usage(76, "2026-10-14T05:10:00+00:00", seven=41)
    workflow.orchestrator("idle")

    done = _wake(workflow)

    assert done.returncode == 0, done.stderr
    [prompt] = workflow.sent()
    assert "Sessions: ticket-7 busy." in prompt
    assert "ticket-8" not in prompt and "audit-9" not in prompt
    assert "Log: ~/.local/state/workflow/exampleapp/wake.log. Do what" in prompt
    own = workflow.wake_log.parent / "exampleapp"
    assert (own / "wake.log").is_file()
    assert (own / "wake.looked").is_file()
    assert not workflow.wake_log.exists()
    assert not (workflow.wake_log.parent / "wake.looked").exists()


def test_an_installation_without_a_prefix_names_the_log_it_always_named(night: Workflow) -> None:
    night.orchestrator("idle")

    assert _wake(night).returncode == 0

    [prompt] = night.sent()
    assert "Log: ~/.local/state/workflow/wake.log. Do what" in prompt
    assert night.wake_log.is_file()


def test_two_installations_each_keep_their_own_wake_notes(workflow: Workflow) -> None:
    """What one wake told its orchestrator never keeps the other's check-in back."""
    workflow.prefixed()
    workflow.add_worktree(7)
    workflow.running("exampleapp-ticket-7")
    workflow.usage(76, "2026-10-14T05:10:00+00:00", seven=41)
    workflow.orchestrator("idle")
    assert _wake(workflow).returncode == 0
    workflow.prefixed("otherapp")
    workflow.running("otherapp-ticket-7")

    done = _wake(workflow, at=_at(23, 1))

    assert done.returncode == 0, done.stderr
    assert len(workflow.sent()) == 2
    assert "Log: ~/.local/state/workflow/otherapp/wake.log." in workflow.sent()[-1]
