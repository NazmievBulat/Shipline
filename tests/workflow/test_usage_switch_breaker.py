"""Breaking tests for the usage switch of the worker program `auto` (pull request 125), written by
a session that did not build it. Each test states the attack in its name; a failing test is a
hole the change left.

The attacks: a tight program read as free or a free one as tight; an unreadable allowance counted
as tight for both programs; a screen ticket sent to Codex; both programs tight still starting
work; a switch named more than once, or never named when it ends; a sent-back ticket switching
program while its builder's program is not tight; the 5-hour window's reset within the hour
ignored; the clock jumping; installations without the worker program `auto` behaving
differently."""

import importlib
import itertools
import json
import subprocess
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


def _minute(moment: int) -> str:
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%d %H:%M UTC")


def _notes(workflow: Workflow) -> Path:
    folder = workflow.repo / ".local" / "workflow"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _claude(workflow: Workflow, five: float, five_in: int = 2 * _HOUR, now: int = _NOW) -> None:
    """Claude's figures as the status line keeps them; `five` may carry a fraction."""
    cache = workflow.root / "home" / ".claude" / "MEMORY" / "STATE" / "usage-cache.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps(
            {
                "five_hour": {
                    "utilization": float(five),
                    "resets_at": datetime.fromtimestamp(now + five_in, UTC).isoformat(),
                },
                "seven_day": {
                    "utilization": 30.0,
                    "resets_at": datetime.fromtimestamp(now + 3 * _DAY, UTC).isoformat(),
                },
            }
        )
    )


def _quota(workflow: Workflow, resets: int) -> None:
    (_notes(workflow) / "codex-quota").write_text(f"{resets}\n")


def _report(workflow: Workflow, limits: dict[str, object], at: int = _NOW - 600) -> None:
    """A session log of the Codex command line whose last count reports its limits."""
    day = datetime.fromtimestamp(at, UTC)
    folder = workflow.root / "home" / ".codex" / "sessions" / day.strftime("%Y/%m/%d")
    folder.mkdir(parents=True, exist_ok=True)
    stamp = day.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    line = {
        "timestamp": stamp,
        "type": "event_msg",
        "payload": {"type": "token_count", "info": None, "rate_limits": limits},
    }
    (folder / "rollout-one.jsonl").write_text(json.dumps(line) + "\n")


def _state_run(workflow: Workflow, now: int = _NOW) -> subprocess.CompletedProcess[str]:
    return workflow.run_python(
        "usage_switch.py", "state", str(workflow.repo), env={"WORKFLOW_NOW": str(now)}
    )


def _state(workflow: Workflow, now: int = _NOW) -> str:
    done = _state_run(workflow, now)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _told(workflow: Workflow) -> list[str]:
    """The switch's lines in the order the wake reads them: by file name, as `sort -z` does."""
    folder = _notes(workflow) / "stuck.pending"
    if not folder.exists():
        return []
    return [
        json.loads(event.read_text())["line"]
        for event in sorted(folder.glob("usage-switch-*.json"), key=lambda p: p.name.encode())
    ]


def _tick(workflow: Workflow, program: str = "auto", now: int = _NOW, **settings: int):
    if settings:
        config = workflow.repo / "shipline.json"
        config.write_text(json.dumps({**json.loads(config.read_text()), **settings}))
    return workflow.run_script(
        "tick", env={"WORKFLOW_NOW": str(now), "TZ": "UTC", "WORKFLOW_WORKER_PROGRAM": program}
    )


def _started(workflow: Workflow, number: int = 7) -> str:
    """Where ticket N's session went: cloud, codex, claude (local), review or nowhere."""
    if (_notes(workflow) / f"cloud-{number}").exists():
        return "cloud"
    if workflow.is_running(f"codex-{number}"):
        return "codex"
    if workflow.is_running(f"ticket-{number}"):
        return "claude"
    if workflow.is_running(f"review-{number}"):
        return "review"
    return "nowhere"


# 1. A tight program read as free, or a free one as tight.


@pytest.mark.parametrize(
    ("five", "five_in", "seven", "seven_in", "limits", "tight"),
    [
        # The 5-hour line: above, and not resetting within the hour.
        (86, _HOUR + 1, 0, _DAY, (85, 92), True),
        (86, _HOUR, 0, _DAY, (85, 92), False),
        (85, 4 * _HOUR, 0, _DAY, (85, 92), False),
        (100, 4 * _HOUR, 0, _DAY, (100, 92), False),
        (1, 4 * _HOUR, 0, _DAY, (0, 92), True),
        # The weekly line has no hour of grace: a weekly window resetting in ten minutes is still
        # spent until then.
        (0, _HOUR, 93, 600, (85, 92), True),
        (0, _HOUR, 92, _DAY, (85, 92), False),
        # A weekly window alone tight keeps the program tight, whatever the 5-hour window says.
        (10, 30 * 60, 99, 2 * _DAY, (85, 92), True),
    ],
)
def test_a_program_is_tight_exactly_at_its_lines(
    five: int, five_in: int, seven: int, seven_in: int, limits: tuple[int, int], tight: bool
) -> None:
    windows = {"five_hour": (five, _NOW + five_in), "seven_day": (seven, _NOW + seven_in)}

    assert switch.judge("Claude", windows, _NOW, *limits).tight is tight


def test_a_tight_codex_reporting_its_weekly_window_first_is_read_as_weekly(
    workflow: Workflow,
) -> None:
    """A plan whose only limit is weekly reports it as the primary window; read as the 5-hour
    window it would have counted as resetting within days, not as the weekly line."""
    _claude(workflow, 20)
    _report(
        workflow,
        {"primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": _NOW + 600}},
    )

    assert _state(workflow) == "claude=room codex=tight"


def test_a_fraction_above_the_line_is_judged_as_usage_prints_it(workflow: Workflow) -> None:
    """`usage` prints whole per cents, as the existing 85% rule of the pick reads them."""
    _claude(workflow, 85.9)
    assert _state(workflow) == "claude=room codex=room"

    _claude(workflow, 86.0)
    assert _state(workflow, _NOW + 1) == "claude=tight codex=room"


def test_a_codex_without_any_figures_is_read_as_free_not_as_tight(workflow: Workflow) -> None:
    _claude(workflow, 95)
    # A session log with counts but no limits, and one that is not JSON at all.
    folder = workflow.root / "home" / ".codex" / "sessions" / "2026" / "10" / "15"
    folder.mkdir(parents=True)
    (folder / "rollout-a.jsonl").write_text(
        json.dumps({"timestamp": "2026-10-15T12:00:00Z", "type": "event_msg",
                    "payload": {"type": "token_count", "rate_limits": None}}) + "\n{{{\n"
    )

    assert _state(workflow) == "claude=tight codex=room"


# 2. An unreadable allowance counted as tight for both programs.


def test_a_codex_reset_written_in_milliseconds_leaves_claude_with_room(
    workflow: Workflow,
) -> None:
    """A Codex figure that cannot be told as a time is Codex's problem alone: Claude, whose usage
    is plain, keeps its room and the tick does not fail."""
    _claude(workflow, 20)
    _report(
        workflow,
        {"primary": {"used_percent": 97.0, "window_minutes": 300,
                     "resets_at": (_NOW + 2 * _HOUR) * 1000}},
    )

    done = _state_run(workflow)

    assert done.returncode == 0, done.stderr[-400:]
    assert done.stdout.strip() == "claude=room codex=tight"


def test_a_codex_reset_in_milliseconds_does_not_hold_claudes_start(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    _claude(workflow, 20)
    _report(
        workflow,
        {"primary": {"used_percent": 97.0, "window_minutes": 300,
                     "resets_at": (_NOW + 2 * _HOUR) * 1000}},
    )

    done = _tick(workflow)

    assert done.returncode == 0, done.stderr[-600:]
    assert _started(workflow) == "cloud"


def test_an_unreadable_quota_note_holds_codex_alone(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    _claude(workflow, 20)
    (_notes(workflow) / "codex-quota").write_text("soon\n")

    done = _tick(workflow)

    assert done.returncode == 0, done.stderr[-600:]
    assert _started(workflow) == "cloud"
    assert json.loads((_notes(workflow) / "usage-switch.json").read_text())["mode"] == "codex"


def test_an_unread_claude_holds_claude_alone_in_the_tick(workflow: Workflow) -> None:
    """No figures kept and no sign-in: Claude is unread; Codex, with room, takes the ticket."""
    workflow.add_pull_request(7)

    done = _tick(workflow)

    assert done.returncode == 0, done.stderr[-600:]
    assert _started(workflow) == "codex"


def test_a_corrupt_kept_switch_is_read_again_not_taken_as_tight(
    workflow: Workflow, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = _notes(workflow)
    (notes / switch.STATE).write_text(
        json.dumps({"at": _NOW, "mode": "both",
                    "claude": {"windows": {"five_hour": ["x"]}, "tight": True},
                    "codex": {"windows": None, "tight": True}})
    )
    fresh = (switch.judge("Claude", {"five_hour": (5, _NOW + _HOUR)}, _NOW),
             switch.judge("Codex", {"five_hour": (5, _NOW + _HOUR)}, _NOW))
    monkeypatch.setattr(switch, "read", lambda moment: fresh)

    claude, codex = switch.current(notes, _NOW + 10)

    assert not claude.tight
    assert not codex.tight


# 3. A screen ticket sent to Codex.


def test_route_never_gives_screen_work_to_codex() -> None:
    for kind, running, free, moved, claude_tight, codex_tight, builder in itertools.product(
        ("worker", "review"), (0, 1, 8), (0, 3), (False, True), (False, True), (False, True),
        ("", "claude", "codex"),
    ):
        where = cloud.route(kind, False, running, 8, free, moved, claude_tight, codex_tight, builder)
        assert where != "codex", (kind, running, free, moved, claude_tight, codex_tight, builder)


def test_route_never_gives_a_review_to_codex() -> None:
    for eligible, running, free, moved, claude_tight, codex_tight, builder in itertools.product(
        (False, True), (0, 8), (0, 3), (False, True), (False, True), (False, True),
        ("", "claude", "codex"),
    ):
        where = cloud.route(
            "review", eligible, running, 8, free, moved, claude_tight, codex_tight, builder
        )
        assert where != "codex"


@pytest.mark.parametrize("marker", ["codex-built-7", "moved"])
def test_a_tight_claude_gives_no_codex_built_or_moved_screen_ticket_to_codex(
    workflow: Workflow, marker: str
) -> None:
    workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    _claude(workflow, 95)
    if marker == "moved":
        (_notes(workflow) / "cloud-moved-7-1").write_text(json.dumps({"role": "worker"}))
    else:
        (_notes(workflow) / marker).touch()

    done = _tick(workflow)

    assert done.returncode == 0, done.stderr[-600:]
    assert _started(workflow) == "nowhere"
    assert "7 waits for Claude: its usage is tight" in done.stdout


# 4. Both programs tight still starting work.


def test_route_starts_nothing_with_both_tight() -> None:
    for kind, eligible, running, free, moved, builder in itertools.product(
        ("worker", "review"), (False, True), (0, 8), (0, 3), (False, True),
        ("", "claude", "codex"),
    ):
        assert cloud.route(kind, eligible, running, 8, free, moved, True, True, builder) == "wait"


@pytest.mark.parametrize("ticket", ["codex-built fix round", "moved", "hand-back", "review"])
def test_both_tight_start_no_session_of_any_kind(workflow: Workflow, ticket: str) -> None:
    workflow.add_pull_request(7, draft=ticket not in ("hand-back", "review"))
    _claude(workflow, 95)
    _quota(workflow, _NOW + 2 * _HOUR)
    notes = _notes(workflow)
    if ticket == "codex-built fix round":
        (notes / "codex-built-7").touch()
    elif ticket == "moved":
        (notes / "cloud-moved-7-1").write_text(json.dumps({"role": "worker"}))
    elif ticket == "hand-back":
        (notes / "merge-review-7").write_text('{"reason": "a conflict"}\n')

    done = _tick(workflow)

    assert _started(workflow) == "nowhere", done.stdout
    assert not workflow.calls("merge_driver.py --start-hand-back")


def test_an_unread_claude_with_a_tight_codex_starts_nothing(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    workflow.add_pull_request(8, draft=False)
    _quota(workflow, _NOW + 2 * _HOUR)

    done = _tick(workflow)

    assert done.returncode == 0, done.stderr[-600:]
    assert _started(workflow, 7) == "nowhere"
    assert _started(workflow, 8) == "nowhere"


def test_a_ticket_recorded_auto_under_claude_starts_nothing_with_both_tight(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7)
    _claude(workflow, 95)
    _quota(workflow, _NOW + 2 * _HOUR)
    (_notes(workflow) / "worker-program-7").write_text("auto\n")

    done = _tick(workflow, program="claude")

    assert done.returncode == 0, done.stderr[-600:]
    assert _started(workflow) == "nowhere"


# 5. A switch named more than once, or never named when it ends.


def test_the_switch_is_named_once_and_its_end_once_across_many_readings(
    workflow: Workflow,
) -> None:
    moment = _NOW
    for five in (90, 96, 99, 88):
        _claude(workflow, five, now=moment)
        assert _state(workflow, moment) == "claude=tight codex=room"
        moment += 180
    for five in (10, 85, 40):
        _claude(workflow, five, now=moment)
        assert _state(workflow, moment) == "claude=room codex=room"
        moment += 180

    told = _told(workflow)
    assert len(told) == 2, told
    assert told[0].startswith("usage: Claude tight until ")
    assert told[1] == "usage: Claude has room again, starts go by kind as before"


def test_two_ticks_at_once_name_the_switch_once(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    (workflow.state / "diff-7").write_text(_SCREEN_DIFF)
    _claude(workflow, 95)
    env = {**workflow.env, "WORKFLOW_NOW": str(_NOW), "TZ": "UTC", "WORKFLOW_WORKER_PROGRAM": "auto"}
    ticks = [
        subprocess.Popen(
            ["bash", str(workflow.script.parent / "tick")], cwd=workflow.repo, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(2)
    ]
    for tick in ticks:
        tick.communicate(timeout=300)

    assert len(_told(workflow)) == 1, _told(workflow)


def test_a_run_cut_between_the_wake_line_and_the_kept_switch_names_it_once(
    workflow: Workflow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tick stopped after it told the wake but before it kept the switch: its re-run, with
    nothing changed, must not tell the wake a second time."""
    notes = _notes(workflow)
    claude = switch.judge("Claude", {"five_hour": (95, _NOW + 2 * _HOUR)}, _NOW)
    codex = switch.judge("Codex", {"five_hour": (5, _NOW + 2 * _HOUR)}, _NOW)
    monkeypatch.setattr(switch.workflow_config, "log_folder", lambda: workflow.root / "logs")
    real = switch._write

    def cut(path: Path, value: dict[str, object]) -> None:
        if path.name == switch.STATE:
            raise KeyboardInterrupt("stopped")
        real(path, value)

    monkeypatch.setattr(switch, "_write", cut)
    with pytest.raises(KeyboardInterrupt):
        switch.note(notes, _NOW, claude, codex)
    monkeypatch.setattr(switch, "_write", real)
    switch.note(notes, _NOW + 180, claude, codex)

    assert len(_told(workflow)) == 1, _told(workflow)


def test_leaving_auto_while_tight_and_coming_back_does_not_name_the_switch_twice(
    workflow: Workflow,
) -> None:
    """Auto, then another program for one tick, then auto again, with Claude tight all along:
    the wake hears the switch begin once, or hears it end before it begins again."""
    _claude(workflow, 95)
    assert _tick(workflow, now=_NOW).returncode == 0
    assert _tick(workflow, program="claude", now=_NOW + 180).returncode == 0
    _claude(workflow, 95, now=_NOW)
    assert _tick(workflow, now=_NOW + 360).returncode == 0

    told = _told(workflow)
    began = [line for line in told if line.startswith("usage: Claude tight")]
    assert len(began) == 1 or any("room again" in line for line in told), told


# 6. A sent-back ticket switching program while its builder's program is not tight.


def test_route_keeps_a_fix_round_with_its_builder_while_that_program_has_room() -> None:
    programs = {"claude": {"cloud", "claude"}, "codex": {"codex", "wait"}}
    for builder, other_tight, running, free in itertools.product(
        ("claude", "codex"), (False, True), (0, 8), (0, 3)
    ):
        claude_tight = other_tight if builder == "codex" else False
        codex_tight = other_tight if builder == "claude" else False
        where = cloud.route(
            "worker", True, running, 8, free, False, claude_tight, codex_tight, builder
        )
        assert where in programs[builder], (builder, other_tight, running, free, where)


def test_a_fix_round_built_by_codex_after_claude_stays_with_codex(workflow: Workflow) -> None:
    """Claude built the first round in the cloud, Codex the second: the third is Codex's."""
    workflow.add_pull_request(7)
    _claude(workflow, 20)
    notes = _notes(workflow)
    (notes / "claude-built-7").touch()
    (notes / "cloud-built-7").touch()
    time.sleep(0.02)
    (notes / "codex-built-7").touch()

    done = _tick(workflow)

    assert done.returncode == 0, done.stderr[-600:]
    assert _started(workflow) == "codex"


def _moved_launch(workflow: Workflow, head: str) -> None:
    """A cloud launch of ticket 7's worker, reserved and given its address as the tick does,
    whose session then waited in the cloud's queue and was moved to the machine."""
    notes = _notes(workflow)
    for command in (
        ["reserve", str(workflow.repo), "7", "--role", "worker", "--head", head],
        ["address", str(workflow.repo), "7", "https://claude.ai/code/session_01Cloud?m=0"],
    ):
        done = workflow.run_python(
            "cloud_workers.py", *command, env={"WORKFLOW_NOW": str(_NOW - _HOUR)}
        )
        assert done.returncode == 0, done.stderr
    record = json.loads((notes / "cloud-7").read_text())
    record.update(moved_at=_NOW - 30 * 60, moved_because="no life", state=[head, True])
    (notes / f"cloud-moved-7-{record['started_at']}").write_text(json.dumps(record))
    (notes / "cloud-7").unlink()


def test_a_fix_round_moved_from_the_cloud_keeps_claude_that_built_it(workflow: Workflow) -> None:
    """Done means 6: Claude built the last round and has room; its fix round, moved from the
    cloud's queue to the machine, stays with Claude rather than going to Codex. The earlier
    round is a real one: its marker is there before the fix round's launch."""
    head = workflow.add_pull_request(7)
    _claude(workflow, 20)
    (_notes(workflow) / "cloud-built-7").touch()
    time.sleep(0.02)
    _moved_launch(workflow, head)

    done = _tick(workflow)

    assert done.returncode == 0, done.stderr[-600:]
    assert _started(workflow) == "claude"


def test_a_first_round_moved_from_the_cloud_still_goes_to_codex(workflow: Workflow) -> None:
    """#124: a first round with no screen work, moved from the cloud's queue, goes to Codex,
    though its own address left `cloud-built-7`."""
    head = workflow.add_pull_request(7)
    _claude(workflow, 20)
    _moved_launch(workflow, head)
    assert (_notes(workflow) / "cloud-built-7").exists()

    done = _tick(workflow)

    assert done.returncode == 0, done.stderr[-600:]
    assert _started(workflow) == "codex"


# 7. The 5-hour window's reset within the hour ignored.


def test_a_codex_quota_resetting_within_the_hour_leaves_codex_room(workflow: Workflow) -> None:
    workflow.add_pull_request(7)
    _claude(workflow, 95)
    _quota(workflow, _NOW + 30 * 60)

    done = _tick(workflow)

    assert done.returncode == 0, done.stderr[-600:]
    assert _started(workflow) == "codex"


def test_a_claude_window_resetting_within_the_hour_does_not_hold_a_review(
    workflow: Workflow,
) -> None:
    workflow.add_pull_request(7, draft=False)
    _claude(workflow, 99, five_in=59 * 60)

    done = _tick(workflow)

    assert done.returncode == 0, done.stderr[-600:]
    assert "waits for Claude" not in done.stdout
    assert _state(workflow, _NOW + 1) == "claude=room codex=room"


def test_a_tight_window_coming_within_the_hour_of_its_reset_ends_the_switch(
    workflow: Workflow,
) -> None:
    _claude(workflow, 95, five_in=_HOUR + 300)
    assert _state(workflow) == "claude=tight codex=room"
    # Ten minutes on, the same figures reset in 55 minutes.
    assert _state(workflow, _NOW + 600) == "claude=room codex=room"

    assert _told(workflow)[-1] == "usage: Claude has room again, starts go by kind as before"


# 8. The clock jumping.


def test_a_clock_gone_back_reads_the_allowances_again(
    workflow: Workflow, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = _notes(workflow)
    tight = switch.judge("Claude", {"five_hour": (99, _NOW + 4 * _HOUR)}, _NOW)
    room = switch.judge("Codex", {"five_hour": (5, _NOW + 4 * _HOUR)}, _NOW)
    monkeypatch.setattr(switch.workflow_config, "log_folder", lambda: workflow.root / "logs")
    switch.note(notes, _NOW, tight, room)
    read: list[int] = []
    monkeypatch.setattr(switch, "read", lambda moment: read.append(moment) or (room, room))

    claude, _ = switch.current(notes, _NOW - 3 * _HOUR)

    assert read == [_NOW - 3 * _HOUR]
    assert not claude.tight


def test_a_clock_gone_forward_past_the_reset_ends_the_switch(workflow: Workflow) -> None:
    _claude(workflow, 95)
    assert _state(workflow) == "claude=tight codex=room"
    # The same kept figures, read three hours on: their window has reset.
    assert _state(workflow, _NOW + 3 * _HOUR) == "claude=room codex=room"

    assert _told(workflow)[-1] == "usage: Claude has room again, starts go by kind as before"


def test_a_switch_and_its_end_reach_the_wake_in_order_when_the_clock_goes_back(
    workflow: Workflow,
) -> None:
    """The clock is set back a minute between two ticks: the wake still reads the switch before
    its end, and loses neither."""
    _claude(workflow, 95)
    assert _state(workflow) == "claude=tight codex=room"
    _claude(workflow, 10, now=_NOW - 60)
    assert _state(workflow, _NOW - 60) == "claude=room codex=room"

    told = _told(workflow)
    assert len(told) == 2, told
    assert told[0].startswith("usage: Claude tight until "), told
    assert told[1].startswith("usage: Claude has room again"), told


def test_a_codex_quota_from_a_clock_gone_back_is_not_kept_as_ahead(workflow: Workflow) -> None:
    """`session` keeps the later of two resets; a reset that has passed on the real clock is
    dropped by `usage codex` all the same."""
    _quota(workflow, _NOW + 2 * _HOUR)
    done = workflow.run_script("usage", "codex", env={"WORKFLOW_NOW": str(_NOW + 3 * _HOUR)})

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[0].endswith("not_started")


# 9. Installations without the worker program `auto` behaving differently.


@pytest.mark.parametrize("program", ["claude", "codex", "cloud"])
@pytest.mark.parametrize("claude", [20, 95])
def test_other_programs_route_as_before_whatever_the_allowances(
    workflow: Workflow, program: str, claude: int
) -> None:
    """The same start as on `main`: the switch is not read, kept, told or shown."""
    workflow.add_pull_request(7)
    workflow.add_pull_request(8, draft=False)
    _claude(workflow, claude)
    _quota(workflow, _NOW + 2 * _HOUR)

    done = _tick(workflow, program=program)

    assert done.returncode == 0, done.stderr[-600:]
    expected = {"claude": "claude", "codex": "codex", "cloud": "cloud"}[program]
    if program == "cloud" and claude == 95:
        # As on `main`: the cloud's own usage check holds it.
        expected = "nowhere"
    assert _started(workflow, 7) == expected
    assert not (_notes(workflow) / "usage-switch.json").exists()
    assert not (_notes(workflow) / "stuck.pending").exists() or not list(
        (_notes(workflow) / "stuck.pending").glob("usage-switch-*")
    )
    assert "allowance-" not in workflow.run("list", env={"WORKFLOW_NOW": str(_NOW)}).stdout
    assert "tight" not in done.stdout


def test_a_config_without_the_new_settings_reads_as_their_defaults(workflow: Workflow) -> None:
    """Every setting the shell reads is the same with the two new ones left out or set to their
    defaults; only the file as given differs."""
    before = workflow.run_python("workflow_config.py", "shell")
    config = workflow.repo / "shipline.json"
    config.write_text(
        json.dumps({**json.loads(config.read_text()), "tight_percent": 85,
                    "weekly_tight_percent": 92})
    )
    after = workflow.run_python("workflow_config.py", "shell")

    assert before.returncode == 0, before.stderr

    def settings(text: str) -> list[str]:
        return [line for line in text.splitlines() if not line.startswith("SHIPLINE_CONFIG_JSON=")]

    assert settings(before.stdout) == settings(after.stdout)
