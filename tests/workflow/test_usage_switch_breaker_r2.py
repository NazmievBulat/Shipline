"""Breaking tests, round 2, for the usage switch of pull request 125, written by a session that did
not build it. They attack what the round-2 fixes changed: the switch's notes numbered in turn and
checked against those the wake has sent, a cut run's re-run, the resting switch, the 8-day bound
on a Codex reset, and the builder a moved fix round keeps. A failing test is a hole the change
left."""

import importlib
import json
import os
import subprocess
import sys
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


def _notes(workflow: Workflow) -> Path:
    folder = workflow.repo / ".local" / "workflow"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _claude(workflow: Workflow, five: float, five_in: int = 2 * _HOUR, now: int = _NOW) -> None:
    """Claude's figures as the status line keeps them."""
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


def _tick(workflow: Workflow, program: str = "auto", now: int = _NOW):
    return workflow.run_script(
        "tick", env={"WORKFLOW_NOW": str(now), "TZ": "UTC", "WORKFLOW_WORKER_PROGRAM": program}
    )


def _started(workflow: Workflow, number: int = 7) -> str:
    """Where ticket N's session went: cloud, codex, claude (local) or nowhere."""
    if (_notes(workflow) / f"cloud-{number}").exists():
        return "cloud"
    if workflow.is_running(f"codex-{number}"):
        return "codex"
    if workflow.is_running(f"ticket-{number}"):
        return "claude"
    return "nowhere"


def _wake(notes: Path, heard: list[str]) -> None:
    """The wake's turn: it reads stuck.pending in name order (`sort -z`), sends every line and
    moves each note to stuck.sent under the same name."""
    pending = notes / "stuck.pending"
    if not pending.exists():
        return
    sent = notes / "stuck.sent"
    sent.mkdir(exist_ok=True)
    for event in sorted(pending.glob("*.json"), key=lambda path: path.name.encode()):
        heard.append(json.loads(event.read_text())["line"])
        event.replace(sent / event.name)


def _allowances(moment: int, claude: int) -> tuple[object, object]:
    return (
        switch.judge("Claude", {"five_hour": (claude, moment + 2 * _HOUR)}, moment),
        switch.judge("Codex", {"five_hour": (5, moment + 2 * _HOUR)}, moment),
    )


def _note(notes: Path, moment: int, claude: int) -> str | None:
    return switch.note(notes, moment, *_allowances(moment, claude))


@pytest.fixture
def logs(workflow: Workflow, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(switch.workflow_config, "log_folder", lambda: workflow.root / "logs")


def _cut(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run stops after it wrote the wake's note and before it kept the switch."""
    real = switch._write

    def cut(path: Path, value: dict[str, object]) -> None:
        if path.name == switch.STATE:
            raise KeyboardInterrupt("stopped")
        real(path, value)

    monkeypatch.setattr(switch, "_write", cut)


# 1. The kept switch lost once the wake has sent notes: the numbers start again and meet the
#    notes already sent.


@pytest.mark.parametrize("lost", ["removed", "corrupt"])
def test_a_lost_kept_switch_still_tells_the_next_switch_and_its_end(
    workflow: Workflow, logs: None, lost: str
) -> None:
    """Claude goes tight and back, and the wake sends both lines. The kept switch is then lost
    (as round 1's corrupt-record attack sets up). Claude going tight again, and back, is a new
    switch and a new end: the wake must hear both."""
    notes = _notes(workflow)
    heard: list[str] = []
    _note(notes, _NOW, 95)
    _wake(notes, heard)
    _note(notes, _NOW + 180, 10)
    _wake(notes, heard)
    assert [line.split(",")[0] for line in heard] == [
        f"usage: Claude tight until {switch._minute(_NOW + 2 * _HOUR)}",
        "usage: Claude has room again",
    ]

    state = notes / switch.STATE
    if lost == "removed":
        state.unlink()
    else:
        state.write_text("{not json\n")
    _note(notes, _NOW + 360, 10)
    _wake(notes, heard)
    _note(notes, _NOW + 540, 95)
    _wake(notes, heard)
    _note(notes, _NOW + 720, 10)
    _wake(notes, heard)

    after = heard[2:]
    assert any(line.startswith("usage: Claude tight") for line in after), heard
    assert after and after[-1].startswith("usage: Claude has room again"), heard


# 2. A run cut after its note, and the switch ends before the re-run.


@pytest.mark.parametrize("sent", [True, False], ids=["note-sent", "note-waiting"])
def test_a_cut_run_whose_switch_ends_before_the_rerun_still_tells_the_end(
    workflow: Workflow, logs: None, monkeypatch: pytest.MonkeyPatch, sent: bool
) -> None:
    """A tick tells the wake `Claude tight` and is stopped before it keeps the switch. By the
    next tick Claude has room again. The wake's last word must not be that Claude is tight."""
    notes = _notes(workflow)
    heard: list[str] = []
    _note(notes, _NOW - 600, 10)
    real = switch._write
    _cut(monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        _note(notes, _NOW, 95)
    monkeypatch.setattr(switch, "_write", real)
    if sent:
        _wake(notes, heard)

    _note(notes, _NOW + 180, 10)
    _wake(notes, heard)

    assert heard, "the wake heard nothing"
    assert heard[0].startswith("usage: Claude tight"), heard
    assert heard[-1].startswith("usage: Claude has room again"), heard


# 3. A Codex reset no window can have, beyond the 8-day bound, written in nanoseconds.


def test_a_codex_reset_in_nanoseconds_is_tight_not_free(workflow: Workflow) -> None:
    """RULES.md: Codex is tight when either source names a reset more than 8 days ahead. A count
    at 97% whose reset is in nanoseconds names one; Codex must not be read as having room."""
    _claude(workflow, 20)
    _report(
        workflow,
        {"primary": {"used_percent": 97.0, "window_minutes": 300,
                     "resets_at": (_NOW + 2 * _HOUR) * 1_000_000_000}},
    )

    done = _state_run(workflow)

    assert done.returncode == 0, done.stderr[-400:]
    assert done.stdout.strip() == "claude=room codex=tight"


def test_a_codex_reset_in_milliseconds_with_room_still_reads_claude(workflow: Workflow) -> None:
    """The 8-day bound fails Codex alone, whatever its per cent: Claude, plain, keeps its room."""
    _claude(workflow, 20)
    _report(
        workflow,
        {"primary": {"used_percent": 3.0, "window_minutes": 300,
                     "resets_at": (_NOW + 2 * _HOUR) * 1000}},
    )

    done = _state_run(workflow)

    assert done.returncode == 0, done.stderr[-400:]
    assert done.stdout.strip() == "claude=room codex=tight"


def test_a_codex_quota_eight_days_ahead_is_kept_one_beyond_is_refused(workflow: Workflow) -> None:
    _claude(workflow, 20)
    quota = _notes(workflow) / "codex-quota"
    quota.write_text(f"{_NOW + 8 * _DAY}\n")
    assert _state_run(workflow).stdout.strip() == "claude=room codex=tight"
    quota.write_text(f"{_NOW + 8 * _DAY + 1}\n")
    done = _state_run(workflow)
    assert done.returncode == 0, done.stderr[-400:]
    assert done.stdout.strip() == "claude=room codex=tight"
    kept = json.loads((_notes(workflow) / switch.STATE).read_text())
    assert kept["codex"]["windows"] is None


# 4. The resting switch: leaving `auto` and coming back.


def test_a_switch_that_ends_while_resting_is_told_ended_once_auto_comes_back(
    workflow: Workflow,
) -> None:
    _claude(workflow, 95)
    assert _tick(workflow, now=_NOW).returncode == 0
    assert _tick(workflow, program="claude", now=_NOW + 180).returncode == 0
    kept = json.loads((_notes(workflow) / switch.STATE).read_text())
    assert kept.get("resting") is True and kept["mode"] == "claude", kept
    listed = workflow.run_python("usage_switch.py", "list", str(workflow.repo))
    assert listed.stdout == "", listed.stdout
    _claude(workflow, 10, now=_NOW + 360)
    assert _tick(workflow, now=_NOW + 360).returncode == 0

    heard: list[str] = []
    _wake(_notes(workflow), heard)
    assert [line.split(" until")[0].split(",")[0] for line in heard] == [
        "usage: Claude tight",
        "usage: Claude has room again",
    ], heard
    listed = workflow.run_python("usage_switch.py", "list", str(workflow.repo))
    assert "allowance-claude" in listed.stdout, listed.stdout


def test_a_switch_begun_while_resting_is_told_once_auto_comes_back(workflow: Workflow) -> None:
    _claude(workflow, 10)
    assert _tick(workflow, now=_NOW).returncode == 0
    assert _tick(workflow, program="codex", now=_NOW + 180).returncode == 0
    _claude(workflow, 95, now=_NOW + 360)
    assert _tick(workflow, now=_NOW + 360).returncode == 0
    assert _tick(workflow, now=_NOW + 540).returncode == 0

    heard: list[str] = []
    _wake(_notes(workflow), heard)
    assert len(heard) == 1 and heard[0].startswith("usage: Claude tight"), heard


# 5. The builder a moved fix round keeps.


def _moved(notes: Path, started: int, **record: object) -> None:
    (notes / f"cloud-moved-7-{started}").write_text(
        json.dumps({"role": "worker", "started_at": started, **record})
    )


def _touch(path: Path, moment: int) -> None:
    path.touch()
    os.utime(path, (moment, moment))


def test_a_moved_fix_round_of_a_launch_reserved_before_the_upgrade_goes_as_before(
    tmp_path: Path,
) -> None:
    """`builder`'s fallback for a launch whose record has no `built_before` (reserved by the
    code before this change): Claude built the last round in the cloud, and the fix round was
    launched in the cloud and moved. The moved session's own address touched `cloud-built-7`
    after its launch, so the only marker left is newer than the launch, and the earlier round
    cannot be told from it. Accepted by the independent review (round 2): such a launch, only
    one in flight across the upgrade, has no builder and goes as #124 moves it, as on main."""
    started = _NOW - _HOUR
    _touch(tmp_path / "cloud-built-7", _NOW - _DAY)
    # The moved launch's address leaves the same marker again, after it was reserved.
    _touch(tmp_path / "cloud-built-7", started + 60)
    _moved(tmp_path, started)

    assert cloud.builder(tmp_path, "7", True) == ""


def test_a_moved_fix_round_of_an_old_launch_keeps_a_local_claude_builder(tmp_path: Path) -> None:
    started = _NOW - _HOUR
    _touch(tmp_path / "claude-built-7", _NOW - _DAY)
    _touch(tmp_path / "cloud-built-7", started + 60)
    _moved(tmp_path, started)

    assert cloud.builder(tmp_path, "7", True) == "claude"


def test_a_moved_launch_recorded_with_a_builder_keeps_it_whatever_the_markers(
    tmp_path: Path,
) -> None:
    started = _NOW - _HOUR
    _touch(tmp_path / "cloud-built-7", started + 60)
    _touch(tmp_path / "codex-built-7", _NOW - _DAY)
    for before, kept in (("claude", "claude"), ("codex", "codex"), ("", ""), (None, ""),
                         ("cloud", ""), (7, "")):
        _moved(tmp_path, started, built_before=before)
        assert cloud.builder(tmp_path, "7", True) == kept, before


def test_a_spent_moved_record_does_not_decide_a_later_fix_round(tmp_path: Path) -> None:
    """Round 1 was moved and is spent; round 2 was built by Codex locally and is not moved."""
    _moved(tmp_path, _NOW - _DAY, built_before="", spent=True)
    _touch(tmp_path / "cloud-built-7", _NOW - _DAY + 60)
    _touch(tmp_path / "codex-built-7", _NOW - _HOUR)

    assert not cloud.moved_for(tmp_path, "7", True)
    assert cloud.builder(tmp_path, "7", False) == "codex"


def test_a_moved_codex_built_fix_round_with_codex_full_waits_for_codex(
    workflow: Workflow,
) -> None:
    """Codex built the last round; the fix round was launched in the cloud and moved; Codex has
    no free place on the machine. It waits for Codex and does not go to Claude."""
    head = workflow.add_pull_request(7)
    _claude(workflow, 20)
    notes = _notes(workflow)
    (notes / "codex-built-7").touch()
    _moved(notes, _NOW - _HOUR, built_before="codex", state=[head, True],
           moved_at=_NOW - 1800, moved_because="no life")
    config = workflow.repo / "shipline.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "codex_workers": 0}))

    done = _tick(workflow)

    assert done.returncode == 0, done.stderr[-600:]
    assert _started(workflow) == "nowhere"
    assert "7 waits: no room for Codex on the machine" in done.stdout + done.stderr
