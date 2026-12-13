"""Under the worker program `auto`, work moves between Codex and Claude when one of them runs short
of usage: both allowances are read, each is tight or has room, and the routing, the pick, the wake
and `session list` follow, with stand-in readers and a movable clock."""

import importlib
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from workflow_harness import Workflow

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "workflow"
sys.path.insert(0, str(SCRIPTS))
cloud = importlib.import_module("cloud_workers")
switch = importlib.import_module("usage_switch")

_NOW = 1792432800
_HOUR = 3600
_DAY = 24 * _HOUR
_SCREEN_DIFF = (
    "diff --git a/ui/src/screen.tsx b/ui/src/screen.tsx\n"
    "--- a/screen.tsx\n+++ b/screen.tsx\n@@ -1 +1 @@\n"
    "-<button>Old</button>\n+<button>New</button>\n"
)


def _windows(
    five: int, five_in: int, seven: int = 30, seven_in: int = 3 * _DAY
) -> dict[str, tuple[int, int]]:
    return {"five_hour": (five, _NOW + five_in), "seven_day": (seven, _NOW + seven_in)}


def _minute(moment: int) -> str:
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%d %H:%M UTC")


# The tight rule: the 5-hour window above `tight_percent` and not resetting within the hour, or
# the weekly window above `weekly_tight_percent`; an allowance that cannot be read is tight.


@pytest.mark.parametrize(
    ("windows", "tight"),
    [
        (_windows(86, 2 * _HOUR), True),
        (_windows(86, 30 * 60), False),
        (_windows(85, 2 * _HOUR), False),
        (_windows(20, 2 * _HOUR, seven=93), True),
        (_windows(20, 2 * _HOUR, seven=92), False),
        # A window whose reset has passed has started again.
        (_windows(100, -60, seven=100, seven_in=-60), False),
        (None, True),
    ],
)
def test_a_program_is_tight_by_its_two_windows(
    windows: dict[str, tuple[int, int]] | None, tight: bool
) -> None:
    assert switch.judge("Claude", windows, _NOW).tight is tight


def test_the_settings_move_the_lines() -> None:
    assert not switch.judge("Claude", _windows(90, 2 * _HOUR), _NOW, 95, 92).tight
    assert switch.judge("Claude", _windows(20, 2 * _HOUR, seven=85), _NOW, 85, 80).tight


def test_a_tight_program_is_tight_until_the_last_reset_of_its_tight_windows() -> None:
    windows = _windows(95, 2 * _HOUR, seven=95, seven_in=2 * _DAY)

    assert switch.judge("Codex", windows, _NOW).until == _NOW + 2 * _DAY
    assert switch.judge("Codex", _windows(95, 2 * _HOUR), _NOW).until == _NOW + 2 * _HOUR
    assert switch.judge("Codex", None, _NOW).until is None
    assert switch.judge("Codex", _windows(10, _HOUR), _NOW).until is None


def test_the_lines_of_usage_are_read_as_windows() -> None:
    lines = f"five_hour 76 {_NOW + 600}\nseven_day 41 {_NOW + _DAY} not_started\n"

    assert switch.windows_of(lines) == {
        "five_hour": (76, _NOW + 600),
        "seven_day": (41, _NOW + _DAY),
    }
    # Without the 5-hour window the allowance cannot be read.
    assert switch.windows_of(f"seven_day 41 {_NOW}\n") is None
    assert switch.windows_of("") is None
    assert switch.windows_of("five_hour many soon\n") is None


# The routing of `auto` for each state of the two allowances.


@pytest.mark.parametrize(
    ("kind", "eligible", "codex", "room", "moved", "claude_tight", "codex_tight", "builder",
     "expected"),
    [
        # Both have room: as before, and a fix round keeps its builder's program.
        ("worker", True, 0, 5, False, False, False, "", "codex"),
        ("worker", True, 8, 5, False, False, False, "", "cloud"),
        ("worker", False, 0, 5, False, False, False, "", "cloud"),
        ("review", True, 0, 5, False, False, False, "", "cloud"),
        ("worker", True, 0, 5, False, False, False, "claude", "cloud"),
        ("worker", True, 0, 0, False, False, False, "claude", "claude"),
        ("worker", True, 0, 5, False, False, False, "codex", "codex"),
        ("worker", True, 8, 5, False, False, False, "codex", "wait"),
        # Claude tight, Codex not: work with no screen changes goes to Codex, screen work and
        # reviews wait for Claude, a fix round leaves its tight builder.
        ("worker", True, 0, 5, False, True, False, "", "codex"),
        ("worker", True, 8, 5, False, True, False, "", "wait"),
        ("worker", True, 0, 5, True, True, False, "", "codex"),
        ("worker", False, 0, 5, False, True, False, "", "wait"),
        ("worker", False, 0, 5, True, True, False, "", "wait"),
        ("worker", True, 0, 5, False, True, False, "claude", "codex"),
        ("review", True, 0, 5, False, True, False, "", "wait"),
        ("review", False, 0, 5, False, True, False, "", "wait"),
        # Codex tight, Claude not: work with no screen changes goes to Claude, the cloud first.
        ("worker", True, 0, 5, False, False, True, "", "cloud"),
        ("worker", True, 0, 0, False, False, True, "", "claude"),
        ("worker", True, 0, 5, True, False, True, "", "claude"),
        ("worker", True, 0, 5, False, False, True, "codex", "cloud"),
        ("worker", False, 0, 0, False, False, True, "", "claude"),
        ("review", True, 0, 5, False, False, True, "", "cloud"),
        # Both tight: nothing new starts.
        ("worker", True, 0, 5, False, True, True, "", "wait"),
        ("worker", False, 0, 5, False, True, True, "", "wait"),
        ("worker", True, 0, 5, False, True, True, "codex", "wait"),
        ("review", False, 0, 5, False, True, True, "", "wait"),
    ],
)
def test_auto_routes_each_start_by_both_allowances(
    kind: str,
    eligible: bool,
    codex: int,
    room: int,
    moved: bool,
    claude_tight: bool,
    codex_tight: bool,
    builder: str,
    expected: str,
) -> None:
    assert (
        cloud.route(kind, eligible, codex, 8, room, moved, claude_tight, codex_tight, builder)
        == expected
    )


# Codex's allowance: its last dated quota message, and what its command line reports.


def _notes(workflow: Workflow) -> Path:
    folder = workflow.repo / ".local" / "workflow"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _quota(workflow: Workflow, resets: int) -> None:
    (_notes(workflow) / "codex-quota").write_text(f"{resets}\n")


def _codex_usage(workflow: Workflow, now: int = _NOW) -> str:
    done = workflow.run_script("usage", "codex", env={"WORKFLOW_NOW": str(now)})
    assert done.returncode == 0, done.stderr
    return done.stdout


def _report(workflow: Workflow, limits: dict[str, object], at: int = _NOW - 600) -> None:
    """A session log of the Codex command line whose last count reports its limits."""
    day = datetime.fromtimestamp(at, UTC)
    folder = workflow.root / "home" / ".codex" / "sessions" / day.strftime("%Y/%m/%d")
    folder.mkdir(parents=True, exist_ok=True)
    stamp = day.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    lines = [
        {"timestamp": stamp, "type": "session_meta", "payload": {"id": "one"}},
        {"timestamp": stamp, "type": "event_msg",
         "payload": {"type": "token_count", "info": None, "rate_limits": limits}},
        "not json",
    ]
    (folder / "rollout-one.jsonl").write_text(
        "".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines)
    )


def test_codex_has_room_with_no_quota_message_and_no_report(workflow: Workflow) -> None:
    assert _codex_usage(workflow) == (
        f"five_hour 0 {_NOW + 5 * _HOUR} not_started\n"
        f"seven_day 0 {_NOW + 7 * _DAY} not_started\n"
    )


def test_a_dated_quota_message_fills_the_window_it_resets_in(workflow: Workflow) -> None:
    _quota(workflow, _NOW + 2 * _HOUR)
    assert _codex_usage(workflow).splitlines()[0] == f"five_hour 100 {_NOW + 2 * _HOUR}"

    _quota(workflow, _NOW + 3 * _DAY)
    assert _codex_usage(workflow).splitlines()[1] == f"seven_day 100 {_NOW + 3 * _DAY}"

    # Once its reset has passed it says nothing.
    _quota(workflow, _NOW - 60)
    assert _codex_usage(workflow).startswith(f"five_hour 0 {_NOW + 5 * _HOUR} not_started\n")


def test_an_unreadable_quota_note_is_an_unread_allowance(workflow: Workflow) -> None:
    (_notes(workflow) / "codex-quota").write_text("soon\n")

    done = workflow.run_script("usage", "codex", env={"WORKFLOW_NOW": str(_NOW)})

    assert done.returncode != 0
    assert done.stdout == ""


def test_the_codex_command_line_reports_its_remaining_allowance(workflow: Workflow) -> None:
    _report(
        workflow,
        {
            "primary": {"used_percent": 91.5, "window_minutes": 300, "resets_at": _NOW + 7200},
            # An older command line counts the seconds to the reset from its report.
            "secondary": {"used_percent": 40.0, "window_minutes": 10080,
                          "resets_in_seconds": 2 * _DAY},
        },
    )

    assert _codex_usage(workflow) == (
        f"five_hour 91 {_NOW + 7200}\nseven_day 40 {_NOW - 600 + 2 * _DAY}\n"
    )


def test_a_report_whose_window_has_reset_since_counts_for_nothing(workflow: Workflow) -> None:
    _report(
        workflow,
        {"primary": {"used_percent": 99.0, "window_minutes": 300, "resets_at": _NOW - 60}},
    )

    assert _codex_usage(workflow).splitlines()[0] == f"five_hour 0 {_NOW + 5 * _HOUR} not_started"


def test_the_quota_message_and_the_report_together_give_the_fuller_window(
    workflow: Workflow,
) -> None:
    _report(
        workflow,
        {"primary": {"used_percent": 30.0, "window_minutes": 300, "resets_at": _NOW + 7200}},
    )
    _quota(workflow, _NOW + 3 * _HOUR)

    assert _codex_usage(workflow).splitlines()[0] == f"five_hour 100 {_NOW + 3 * _HOUR}"


def test_session_list_keeps_a_codex_workers_dated_quota_message(workflow: Workflow) -> None:
    workflow.add_worktree(7)
    workflow.notes(7).mkdir(parents=True, exist_ok=True)
    (workflow.notes(7) / "ticket-7.codex").touch()
    workflow.running("ticket-7")
    workflow.running("codex-7")
    workflow.screen(
        "■ You've hit your usage limit. Try again at 2026-10-15 16:00 UTC.\n› \n", "codex-7"
    )

    resets = int(datetime(2026, 10, 15, 16, tzinfo=UTC).timestamp())
    done = workflow.run("list", env={"TZ": "UTC", "WORKFLOW_NOW": str(resets - _HOUR)})

    assert done.returncode == 0, done.stderr
    assert (_notes(workflow) / "codex-quota").read_text() == f"{resets}\n"


# The switch, named once in the wake when it begins and once when it ends.


def _stuck(workflow: Workflow) -> list[str]:
    folder = _notes(workflow) / "stuck.pending"
    if not folder.exists():
        return []
    return sorted(json.loads(event.read_text())["line"] for event in folder.iterdir())


def _claude(workflow: Workflow, five: int, five_in: int = 2 * _HOUR, now: int = _NOW) -> None:
    workflow.usage(five, datetime.fromtimestamp(now + five_in, UTC).isoformat())


def _state(workflow: Workflow, now: int = _NOW) -> str:
    done = workflow.run_python(
        "usage_switch.py", "state", str(workflow.repo), env={"WORKFLOW_NOW": str(now)}
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_a_tight_claude_is_named_once_and_its_end_once(workflow: Workflow) -> None:
    _claude(workflow, 95)

    assert _state(workflow) == "claude=tight codex=room"
    assert _state(workflow, _NOW + 180) == "claude=tight codex=room"
    assert _stuck(workflow) == [
        f"usage: Claude tight until {_minute(_NOW + 2 * _HOUR)}, starts go to Codex"
    ]

    _claude(workflow, 40, now=_NOW + 360)
    assert _state(workflow, _NOW + 360) == "claude=room codex=room"
    assert _stuck(workflow) == [
        "usage: Claude has room again, starts go by kind as before",
        f"usage: Claude tight until {_minute(_NOW + 2 * _HOUR)}, starts go to Codex",
    ]


def test_a_tight_codex_sends_starts_to_claude(workflow: Workflow) -> None:
    _claude(workflow, 20)
    _quota(workflow, _NOW + 3 * _HOUR)

    assert _state(workflow) == "claude=room codex=tight"
    assert _stuck(workflow) == [
        f"usage: Codex tight until {_minute(_NOW + 3 * _HOUR)}, starts go to Claude"
    ]


def test_both_tight_names_which_resets_first(workflow: Workflow) -> None:
    _claude(workflow, 95, 4 * _HOUR)
    _quota(workflow, _NOW + 2 * _HOUR)

    assert _state(workflow) == "claude=tight codex=tight"
    assert _stuck(workflow) == [
        "usage: Claude and Codex both tight, nothing new starts; Codex resets first, at "
        f"{_minute(_NOW + 2 * _HOUR)}"
    ]


def test_an_unread_claude_is_tight_for_claude_alone(workflow: Workflow) -> None:
    assert _state(workflow) == "claude=tight codex=room"
    assert _stuck(workflow) == [
        "usage: Claude tight (its usage cannot be read), starts go to Codex"
    ]


def test_session_list_shows_each_programs_allowance(workflow: Workflow) -> None:
    _claude(workflow, 95)
    _state(workflow)

    done = workflow.run("list", env={"WORKFLOW_NOW": str(_NOW)})

    assert done.returncode == 0, done.stderr
    lines = [line for line in done.stdout.splitlines() if line.startswith("allowance-")]
    assert lines == [
        f"allowance-claude  5-hour 95% (resets {_minute(_NOW + 2 * _HOUR)}), "
        "weekly 30%: tight",
        "allowance-codex  5-hour 0%, weekly 0%: room",
    ]


# The tick under `auto`.


def _auto(workflow: Workflow, claude: int, **settings: int) -> dict[str, str]:
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), **settings}))
    _claude(workflow, claude)
    return {"WORKFLOW_NOW": str(_NOW), "TZ": "UTC", "WORKFLOW_WORKER_PROGRAM": "auto"}


def test_a_tight_claude_sends_a_ticket_with_no_screen_work_to_codex(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    env = _auto(workflow, 95)
    # Claude built its last round: with room, Claude would keep its fix round.
    (_notes(workflow) / "claude-built-7").touch()

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("codex-7")
    assert not (_notes(workflow) / "cloud-7").exists()
    assert f"usage: Claude tight until {_minute(_NOW + 2 * _HOUR)}, starts go to Codex" in (
        _stuck(workflow)
    )


def test_a_tight_claude_keeps_screen_work_waiting_for_claude(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)

    done = workflow.run_script("tick", env=_auto(workflow, 95))

    assert done.returncode == 0, done.stderr
    assert "7 waits for Claude: its usage is tight" in done.stdout
    assert not workflow.is_running("ticket-7")
    assert not workflow.is_running("codex-7")
    assert not (_notes(workflow) / "cloud-7").exists()


def test_a_tight_claude_starts_no_review(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)

    done = workflow.run_script("tick", env=_auto(workflow, 95))

    assert done.returncode == 0, done.stderr
    assert "7 waits for Claude: its usage is tight" in done.stdout
    assert not workflow.is_running("review-7")
    assert not (_notes(workflow) / "cloud-7").exists()


def test_both_tight_start_nothing(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    env = _auto(workflow, 95)
    _quota(workflow, _NOW + 2 * _HOUR)

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stderr
    assert "7 waits: Claude and Codex are both tight" in done.stdout
    assert not workflow.is_running("codex-7")
    assert not workflow.is_running("ticket-7")
    assert not (_notes(workflow) / "cloud-7").exists()


def test_a_tight_codex_sends_a_ticket_with_no_screen_work_to_the_cloud(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)
    env = _auto(workflow, 20)
    _quota(workflow, _NOW + 2 * _HOUR)

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stderr
    assert json.loads((_notes(workflow) / "cloud-7").read_text())["role"] == "worker"
    assert not workflow.is_running("codex-7")


def test_a_fix_round_keeps_claude_that_built_it(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    env = _auto(workflow, 20)
    (_notes(workflow) / "codex-built-7").touch()
    time.sleep(0.01)
    (_notes(workflow) / "cloud-built-7").touch()

    done = workflow.run_script("tick", env=env)

    assert done.returncode == 0, done.stderr
    assert (_notes(workflow) / "cloud-7").exists()
    assert not workflow.is_running("codex-7")


def test_a_local_claude_worker_marks_its_ticket_claude_built(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)

    done = workflow.run_script("tick", env={"WORKFLOW_NOW": str(_NOW), "TZ": "UTC"})

    assert done.returncode == 0, done.stderr
    assert workflow.is_running("ticket-7")
    assert (_notes(workflow) / "claude-built-7").exists()


def test_other_programs_show_no_allowance(workflow: Workflow) -> None:
    _claude(workflow, 95)
    _state(workflow)

    done = workflow.run_script("tick", env={"WORKFLOW_NOW": str(_NOW), "TZ": "UTC"})

    assert done.returncode == 0, done.stderr
    # Kept, so `auto` coming back does not name the switch again, but resting and unlisted.
    assert json.loads((_notes(workflow) / "usage-switch.json").read_text())["resting"] is True
    listed = workflow.run("list", env={"WORKFLOW_NOW": str(_NOW)})
    assert "allowance-" not in listed.stdout


# The pick under `auto`: only both programs tight hold the next ticket.


_BACKEND_DIFF = (
    "diff --git a/scripts/example.py b/scripts/example.py\n"
    "--- a/scripts/example.py\n+++ b/scripts/example.py\n@@ -1 +1 @@\n-old = 1\n+new = 1\n"
)


def _pick_ready(workflow: Workflow, moment: int) -> None:
    """Ticket 7 waits for the pick with no screen work, and the machine has had room."""
    from workflow.test_ticket_starts import _draft, _model, _room_since

    _model(workflow)
    _draft(workflow, 7, "scripts")
    (workflow.state / "diff-7").write_text(_BACKEND_DIFF)
    _room_since(workflow, moment)


def _labelled(workflow: Workflow) -> list[str]:
    path = workflow.state / "labelled"
    return path.read_text().split() if path.exists() else []


def test_a_tight_claude_alone_does_not_hold_the_next_ticket(workflow: Workflow) -> None:
    moment = int(time.time())
    _pick_ready(workflow, moment)
    _claude(workflow, 95, now=moment)

    done = workflow.run_script(
        "tick", env={"WORKFLOW_NOW": str(moment), "WORKFLOW_WORKER_PROGRAM": "auto"}
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert _labelled(workflow) == ["7"], done.stderr


def test_both_tight_hold_the_next_ticket(workflow: Workflow) -> None:
    moment = int(time.time())
    _pick_ready(workflow, moment)
    _claude(workflow, 95, now=moment)
    _quota(workflow, moment + 2 * _HOUR)

    done = workflow.run_script(
        "tick", env={"WORKFLOW_NOW": str(moment), "WORKFLOW_WORKER_PROGRAM": "auto"}
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert _labelled(workflow) == []
    assert "7 waits: Claude and Codex are both tight" in done.stdout


# What the first review of the change found.


def test_a_ticket_recorded_auto_under_another_program_follows_the_switch(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    _claude(workflow, 95)
    (_notes(workflow) / "worker-program-7").write_text("auto\n")

    done = workflow.run_script("tick", env={"WORKFLOW_NOW": str(_NOW), "TZ": "UTC"})

    assert done.returncode == 0, done.stderr
    assert "7 waits for Claude: its usage is tight" in done.stdout
    assert not (_notes(workflow) / "cloud-7").exists()
    assert not workflow.is_running("ticket-7")


def test_a_hand_back_reviewer_waits_while_claude_is_tight(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    (_notes(workflow) / "merge-review-7").write_text('{"reason": "a conflict"}\n')

    done = workflow.run_script("tick", env=_auto(workflow, 95))

    assert "7 waits for Claude: its usage is tight" in done.stdout
    assert not workflow.is_running("review-7")
    assert not workflow.calls("merge_driver.py --start-hand-back")


def test_a_later_quota_message_is_kept_over_an_earlier_one(workflow: Workflow) -> None:
    later = int(datetime(2026, 10, 15, 16, tzinfo=UTC).timestamp())
    _quota(workflow, later)
    workflow.add_worktree(7)
    workflow.notes(7).mkdir(parents=True, exist_ok=True)
    (workflow.notes(7) / "ticket-7.codex").touch()
    workflow.running("ticket-7")
    workflow.running("codex-7")
    workflow.screen(
        "■ You've hit your usage limit. Try again at 2026-10-15 14:00 UTC.\n› \n", "codex-7"
    )

    done = workflow.run("list", env={"TZ": "UTC", "WORKFLOW_NOW": str(later - 4 * _HOUR)})

    assert done.returncode == 0, done.stderr
    assert (_notes(workflow) / "codex-quota").read_text() == f"{later}\n"


def test_a_quota_message_whose_time_has_passed_is_not_kept(workflow: Workflow) -> None:
    workflow.add_worktree(7)
    workflow.notes(7).mkdir(parents=True, exist_ok=True)
    (workflow.notes(7) / "ticket-7.codex").touch()
    workflow.running("ticket-7")
    workflow.running("codex-7")
    workflow.screen(
        "■ You've hit your usage limit. Try again at 2026-10-15 14:00 UTC.\n› \n", "codex-7"
    )
    passed = int(datetime(2026, 10, 15, 15, tzinfo=UTC).timestamp())

    done = workflow.run("list", env={"TZ": "UTC", "WORKFLOW_NOW": str(passed)})

    assert done.returncode == 0, done.stderr
    assert not (_notes(workflow) / "codex-quota").exists()


def test_both_tight_with_one_unread_names_the_other_reset(workflow: Workflow) -> None:
    _quota(workflow, _NOW + 2 * _HOUR)

    assert _state(workflow) == "claude=tight codex=tight"
    assert _stuck(workflow) == [
        "usage: Claude and Codex both tight, nothing new starts; Codex resets at "
        f"{_minute(_NOW + 2 * _HOUR)}, Claude's usage cannot be read"
    ]


def test_a_tight_claude_labels_no_ticket_with_screen_work(workflow: Workflow) -> None:
    moment = int(time.time())
    _pick_ready(workflow, moment)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    _claude(workflow, 95, now=moment)

    done = workflow.run_script(
        "tick", env={"WORKFLOW_NOW": str(moment), "WORKFLOW_WORKER_PROGRAM": "auto"}
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert _labelled(workflow) == []
    from workflow.test_ticket_starts import _told

    assert "7 waits: its screen work waits for Claude, whose usage is tight" in _told(workflow)


def test_an_unread_claude_with_codex_tight_holds_starts_as_unread_usage(
    workflow: Workflow,
) -> None:
    moment = int(time.time())
    _pick_ready(workflow, moment)
    # No figures kept and no sign-in to ask with: Claude's usage cannot be read.
    _quota(workflow, moment + 2 * _HOUR)

    done = workflow.run_script(
        "tick", env={"WORKFLOW_NOW": str(moment), "WORKFLOW_WORKER_PROGRAM": "auto"}
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert _labelled(workflow) == []
    assert "7 waits: the 5-hour usage window could not be read" in done.stdout


def test_the_switch_is_kept_while_a_ticket_is_recorded_auto(workflow: Workflow) -> None:
    """Its mode tells the wake once, so it outlives a tick that routes nothing under `auto`."""
    _claude(workflow, 95)
    _state(workflow)
    (_notes(workflow) / "worker-program-9").write_text("auto\n")

    done = workflow.run_script("tick", env={"WORKFLOW_NOW": str(_NOW + 180), "TZ": "UTC"})

    assert done.returncode == 0, done.stderr
    assert (_notes(workflow) / "usage-switch.json").exists()
    (_notes(workflow) / "worker-program-9").unlink()
    again = workflow.run_script("tick", env={"WORKFLOW_NOW": str(_NOW + 360), "TZ": "UTC"})
    assert again.returncode == 0, again.stderr
    assert json.loads((_notes(workflow) / "usage-switch.json").read_text())["resting"] is True


def test_a_cloud_pick_gone_to_the_machine_under_auto_is_not_held_by_claudes_usage(
    workflow: Workflow,
) -> None:
    """A draft the pick sent to the cloud whose start goes to Codex after all, Claude having got
    tight: the machine's pacing holds it, Claude's usage window does not (the route judged it)."""
    moment = int(time.time())
    _pick_ready(workflow, moment)
    _claude(workflow, 95, now=moment)
    env = {"WORKFLOW_NOW": str(moment)}

    held = workflow.run_python("ticket_starts.py", "machine-holds", str(workflow.repo), env=env)
    under_auto = workflow.run_python(
        "ticket_starts.py", "machine-holds", str(workflow.repo), "auto", env=env
    )

    assert held.returncode == 1 and "usage window" in held.stdout, held.stdout + held.stderr
    assert under_auto.returncode == 0, under_auto.stdout + under_auto.stderr


# What the builder's review of the second round found.


def _switch_note(notes: Path, moment: int, claude: int) -> str | None:
    return switch.note(
        notes,
        moment,
        switch.judge("Claude", {"five_hour": (claude, moment + 2 * _HOUR)}, moment),
        switch.judge("Codex", {"five_hour": (5, moment + 2 * _HOUR)}, moment),
    )


def test_a_cut_run_whose_note_the_wake_sent_does_not_write_it_again(
    workflow: Workflow, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = _notes(workflow)
    monkeypatch.setattr(switch.workflow_config, "log_folder", lambda: workflow.root / "logs")
    real = switch._write

    def cut(path: Path, value: dict[str, object]) -> None:
        if path.name == switch.STATE:
            raise KeyboardInterrupt("stopped")
        real(path, value)

    monkeypatch.setattr(switch, "_write", cut)
    with pytest.raises(KeyboardInterrupt):
        _switch_note(notes, _NOW, 95)
    monkeypatch.setattr(switch, "_write", real)
    # The wake reads the note and moves it to stuck.sent, as it does.
    (notes / "stuck.sent").mkdir()
    for event in (notes / "stuck.pending").iterdir():
        event.rename(notes / "stuck.sent" / event.name)

    _switch_note(notes, _NOW + 180, 95)

    assert _stuck(workflow) == []
    assert json.loads((notes / switch.STATE).read_text())["mode"] == "claude"


def test_a_lost_switch_numbers_its_next_note_after_one_still_waiting(
    workflow: Workflow, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(switch.workflow_config, "log_folder", lambda: workflow.root / "logs")
    notes = _notes(workflow)
    _switch_note(notes, _NOW, 95)
    _switch_note(notes, _NOW + 180, 10)
    (notes / switch.STATE).unlink()

    _switch_note(notes, _NOW + 360, 95)

    names = sorted(path.name for path in (notes / "stuck.pending").iterdir())
    assert names == [f"usage-switch-{number:012d}.json" for number in (1, 2, 3)]


def test_the_pick_holds_a_program_the_tick_held_as_tight(
    workflow: Workflow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tick's read failed and it counts both as tight; the pick, which finds a kept reading
    with room, routes by the tick's word."""
    ticket_starts = importlib.import_module("ticket_starts")
    room = switch.judge("Claude", {"five_hour": (5, _NOW + 2 * _HOUR)}, _NOW)
    monkeypatch.setattr(switch, "current", lambda notes, moment: (room, room))
    monkeypatch.setenv("SHIPLINE_SWITCH", "claude=tight codex=tight")

    claude, codex = ticket_starts.Routes(workflow.repo, "auto", 0).allowances()

    assert claude.tight and codex.tight


def test_a_moved_launch_from_before_the_upgrade_keeps_the_builder_left_before_it(
    workflow: Workflow,
) -> None:
    notes = _notes(workflow)
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "codex-built-7").touch()
    started = int(time.time()) + 2
    # The moved session's own address, after its launch.
    (notes / "cloud-built-7").touch()
    later = started + 60
    import os

    os.utime(notes / "cloud-built-7", (later, later))
    (notes / f"cloud-moved-7-{started}").write_text(
        json.dumps({"role": "worker", "started_at": started})
    )

    assert cloud.builder(notes, "7", True) == "codex"
