"""Under the worker program `auto`, work moves between Codex and Claude when one of them runs short
of usage (RULES.md, "The usage switch").

    usage_switch.py state <main>    read both allowances, keep them, tell the wake of a switch
                                    once, and print `claude=<tight|room> codex=<tight|room>`
    usage_switch.py list <main>     the lines `session list` ends with: each program's
                                    allowance, as the tick last read it, and whether it is tight
    usage_switch.py rest <main>     keep the switch while no start goes by `auto`, unlisted

Claude's allowance is what `usage` prints, Codex's what `usage codex` prints: its last dated quota
message and what its command line reports. A program is tight when its 5-hour window is above
`tight_percent` and does not reset within the hour, or its weekly window is above
`weekly_tight_percent`. An allowance that cannot be read is tight, for that program alone.

The tick reads both once a tick under `auto` and keeps them in `usage-switch.json` of the state
folder. Under any other program, with no ticket recorded `auto`, the switch rests: kept, so it is
not named again when `auto` comes back, but no longer listed. A switch, the state of the two, is
named in the wake when it begins and when it ends, once each. Each name is a note numbered in
turn (`usage-switch-<number>.json`), whatever the clock says, so the wake reads them in order; a
run cut before it kept the switch takes its note as told, and the re-run tells only a change
since.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import workflow_config

HERE = Path(__file__).resolve().parent
STATE = "usage-switch.json"
# A window tight by its 5-hour rule is not tight when it resets within this.
RESET_SECONDS = 3600
# How long a reader of the kept allowances may wait; `usage` answers within it or fails.
READ_SECONDS = 30
# A kept reading older than this is read again by the pick.
FRESH_SECONDS = 600
# The digits of a note's number, so the wake's name order is the numbers' order.
NOTE_DIGITS = 12
WINDOWS = ("five_hour", "seven_day")
SHOWN = {"five_hour": "5-hour", "seven_day": "weekly"}


def now() -> int:
    return int(os.environ.get("WORKFLOW_NOW") or time.time())


def _minute(moment: int) -> str:
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%d %H:%M UTC")


@dataclass(frozen=True)
class Allowance:
    """One program's allowance: its windows, each as (per cent used, reset), or None when they
    could not be read; whether it is tight, and until when."""

    program: str
    windows: dict[str, tuple[int, int]] | None
    tight: bool
    until: int | None

    def kept(self) -> dict[str, object]:
        return {
            "windows": None if self.windows is None else {
                name: list(value) for name, value in self.windows.items()
            },
            "tight": self.tight,
            "until": self.until,
        }

    @classmethod
    def from_kept(cls, program: str, kept: object) -> Allowance:
        if not isinstance(kept, dict):
            raise ValueError("no allowance kept")
        windows = kept.get("windows")
        read = None
        if isinstance(windows, dict):
            read = {
                name: (int(value[0]), int(value[1]))
                for name, value in windows.items()
                if name in WINDOWS
            }
        until = kept.get("until")
        return cls(program, read, kept.get("tight") is True, until if type(until) is int else None)


def windows_of(text: str) -> dict[str, tuple[int, int]] | None:
    """The windows of `usage`'s lines, or None without a readable 5-hour window."""
    found: dict[str, tuple[int, int]] = {}
    for line in text.splitlines():
        words = line.split()
        if len(words) == 4 and words[3] == "not_started":
            words.pop()
        if len(words) == 3 and words[0] in WINDOWS and all(w.isdigit() for w in words[1:]):
            found[words[0]] = (int(words[1]), int(words[2]))
    return found if "five_hour" in found else None


def judge(
    program: str,
    windows: dict[str, tuple[int, int]] | None,
    moment: int,
    tight_percent: int = 85,
    weekly_tight_percent: int = 92,
) -> Allowance:
    """Whether the program is tight, and until the last reset of its tight windows."""
    if windows is None:
        return Allowance(program, None, True, None)
    resets = []
    five = windows.get("five_hour")
    # A window whose reset has passed has started again.
    if five and five[1] > moment and five[0] > tight_percent and five[1] - moment > RESET_SECONDS:
        resets.append(five[1])
    seven = windows.get("seven_day")
    if seven and seven[1] > moment and seven[0] > weekly_tight_percent:
        resets.append(seven[1])
    return Allowance(program, windows, bool(resets), max(resets) if resets else None)


def _read(*words: str) -> dict[str, tuple[int, int]] | None:
    try:
        done = subprocess.run(
            ["bash", str(HERE / "usage"), *words],
            capture_output=True,
            text=True,
            check=False,
            timeout=READ_SECONDS,
        )
    except subprocess.SubprocessError, OSError:
        return None
    return windows_of(done.stdout) if done.returncode == 0 else None


def read(moment: int) -> tuple[Allowance, Allowance]:
    """Both allowances, read now."""
    config = workflow_config.current()
    limits = (config.tight_percent, config.weekly_tight_percent)
    return (
        judge("Claude", _read(), moment, *limits),
        judge("Codex", _read("codex"), moment, *limits),
    )


def mode(claude: Allowance, codex: Allowance) -> str:
    """Which programs are tight: none, claude, codex or both."""
    if claude.tight and codex.tight:
        return "both"
    if claude.tight:
        return "claude"
    return "codex" if codex.tight else "none"


def _until(allowance: Allowance) -> str:
    if allowance.until is None:
        return f"{allowance.program} tight (its usage cannot be read)"
    return f"{allowance.program} tight until {_minute(allowance.until)}"


def line(claude: Allowance, codex: Allowance, before: str) -> str | None:
    """What the wake is told of the switch, or None when it did not change."""
    now_mode = mode(claude, codex)
    if now_mode == before:
        return None
    if now_mode == "claude":
        return f"usage: {_until(claude)}, starts go to Codex"
    if now_mode == "codex":
        return f"usage: {_until(codex)}, starts go to Claude"
    if now_mode == "both":
        both = "usage: Claude and Codex both tight, nothing new starts; "
        known = [a for a in (claude, codex) if a.until is not None]
        if not known:
            return both + "neither usage can be read"
        first = min(known, key=lambda allowance: allowance.until or 0)
        if len(known) == 1:
            # The other may reset sooner: it cannot be told.
            unread = codex if first is claude else claude
            return (
                f"{both}{first.program} resets at {_minute(first.until or 0)}, "
                f"{unread.program}'s usage cannot be read"
            )
        return f"{both}{first.program} resets first, at {_minute(first.until or 0)}"
    ended = {"claude": "Claude has", "codex": "Codex has", "both": "Claude and Codex have"}
    return f"usage: {ended.get(before, 'Claude and Codex have')} room again, starts go by kind as before"


def _folder(notes: Path) -> Path:
    """Where the switch is kept: a shadow tick keeps its own, beside its own wake notes."""
    if os.environ.get("SHIPLINE_SHADOW"):
        return Path(os.environ.get("SHIPLINE_SHADOW_NOTES") or notes / "shadow-notes")
    return notes


def _write(path: Path, value: dict[str, object]) -> None:
    """A whole, private file, replaced beside its destination."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(
        "w", dir=path.parent, prefix=f".{path.name}-", delete=False
    ) as stream:
        stream.write(json.dumps(value) + "\n")
    Path(stream.name).replace(path)


def kept(notes: Path) -> dict[str, object] | None:
    try:
        value = json.loads((_folder(notes) / STATE).read_text())
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def _told(value: dict[str, object] | None) -> int:
    """The number of the last note the kept switch told, 0 before any."""
    number = value.get("told") if value else None
    return number if type(number) is int and number >= 0 else 0


def _name(number: int) -> str:
    return f"usage-switch-{number:0{NOTE_DIGITS}d}.json"


def _mode_of(path: Path) -> str | None:
    """The switch a note told, or None when there is no such note or it cannot be read."""
    try:
        value = json.loads(path.read_text())
    except OSError, ValueError:
        return None
    told = value.get("mode") if isinstance(value, dict) else None
    return told if told in ("none", "claude", "codex", "both") else None


def _highest(folder: Path) -> int:
    """The highest number of a note of the switch in the folder, 0 when there is none."""
    numbers = [0]
    for path in folder.glob("usage-switch-*.json"):
        found = path.name.removeprefix("usage-switch-").removesuffix(".json")
        if found.isdigit() and len(found) == NOTE_DIGITS:
            numbers.append(int(found))
    return max(numbers)


def _heard(pending: Path, sent: Path, number: int) -> str | None:
    """The switch note `number` told, waiting for the wake or sent by it; None without one."""
    return _mode_of(pending / _name(number)) or _mode_of(sent / _name(number))


def note(notes: Path, moment: int, claude: Allowance, codex: Allowance) -> str | None:
    """Keeps both allowances and tells the wake of a change of the switch, once. The change is
    judged against the last switch the wake has heard or will hear: the kept one, unless a note
    came after it. A run cut before it kept the switch left its note: the re-run takes that note
    as told, waiting or sent, and tells only a change since. With the kept switch lost, the last
    note waiting or sent stands for it. Each note is numbered after the last."""
    folder = _folder(notes)
    before = kept(notes)
    pending, sent = folder / "stuck.pending", folder / "stuck.sent"
    number = _told(before)
    last = str(before.get("mode")) if before else "none"
    if before is None:
        number = max(_highest(pending), _highest(sent))
        last = (_heard(pending, sent, number) if number else None) or "none"
    elif (cut := _heard(pending, sent, number + 1)) is not None:
        number, last = number + 1, cut
    told = line(claude, codex, last)
    switched = mode(claude, codex)
    if told is not None:
        number += 1
        _write(pending / _name(number), {"line": told, "mode": switched})
    _write(
        folder / STATE,
        {
            "at": moment,
            "mode": switched,
            "told": number,
            "claude": claude.kept(),
            "codex": codex.kept(),
        },
    )
    if told is not None and not os.environ.get("SHIPLINE_SHADOW"):
        log = workflow_config.log_folder() / "wake.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as stream:
            stream.write(f"{moment} {told}\n")
    return told


def rest(notes: Path) -> None:
    """Keeps the switch, its mode and its number, while no start goes by `auto`, unlisted."""
    value = kept(notes)
    if value is not None and not value.get("resting"):
        _write(_folder(notes) / STATE, {**value, "resting": True})


def current(notes: Path, moment: int) -> tuple[Allowance, Allowance]:
    """Both allowances as this tick kept them, or read now when none is kept or it is stale."""
    value = kept(notes)
    at = value.get("at") if value else None
    if value and type(at) is int and 0 <= moment - at <= FRESH_SECONDS:
        try:
            return (
                Allowance.from_kept("Claude", value.get("claude")),
                Allowance.from_kept("Codex", value.get("codex")),
            )
        except ValueError, TypeError, IndexError:
            pass
    return read(moment)


def shown(allowance: Allowance) -> str:
    """One program's allowance as `session list` shows it."""
    if allowance.windows is None:
        return "unread: tight"
    parts = []
    for name in WINDOWS:
        if name not in allowance.windows:
            continue
        percent, reset = allowance.windows[name]
        part = f"{SHOWN[name]} {percent}%"
        if allowance.tight and allowance.until is not None and reset == allowance.until:
            part += f" (resets {_minute(reset)})"
        parts.append(part)
    return f"{', '.join(parts)}: {'tight' if allowance.tight else 'room'}"


def listed(notes: Path) -> list[str]:
    value = kept(notes)
    if value is None or value.get("resting"):
        return []
    lines = []
    for key, program in (("claude", "Claude"), ("codex", "Codex")):
        try:
            allowance = Allowance.from_kept(program, value.get(key))
        except ValueError, TypeError, IndexError:
            lines.append(f"allowance-{key}  unreadable record")
            continue
        lines.append(f"allowance-{key}  {shown(allowance)}")
    return lines


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in ("state", "list", "rest"):
        print(__doc__, file=sys.stderr)
        return 2
    notes = Path(sys.argv[2]) / workflow_config.current().state_folder
    if sys.argv[1] == "list":
        for shown_line in listed(notes):
            print(shown_line)
        return 0
    if sys.argv[1] == "rest":
        rest(notes)
        return 0
    moment = now()
    claude, codex = read(moment)
    note(notes, moment, claude, codex)
    print(f"claude={'tight' if claude.tight else 'room'} codex={'tight' if codex.tight else 'room'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
