"""A load trial: Shipline proven at a repository's scale before the repository moves onto it.

    load_trial.py run (--repository <owner/name> | --create <owner/name>) --checkout <folder>
                      [--tickets 200] [--shared 0.1] [--hours 2] [--target-merges-per-hour N] ...
    load_trial.py report <trial folder> [--target-merges-per-hour N]
    load_trial.py model --trial <trial folder> <the words `claude` is called with>

`run` works on a throwaway repository only: one with no commit yet, which it seeds as a trial's
(`load-trial.json`, a quick CI, a `shipline.json` and an `AGENTS.md` on main), or one it seeded
before. It opens N draft tickets there, each a small change to a file of its own or, for the
chosen share, to one slot of a shared file, and leaves their starts to the tick, as a real
repository's. It then runs the real tick of this Shipline checkout every `--tick-seconds`, with
the stand-in model first on its PATH as `claude`, until the time is up or no ticket is left open,
and writes `report.md` and `report.json` into the trial folder: merges an hour, time from ready
to merged, starts and why they waited, failed ticks, the merge window, GitHub API calls by caller
and CI runs per merge, and, given a target, a line `pass: ...` or `fail: ...` that names what held
the merges back. `report` writes them again from a trial folder, against another target.

The stand-in model, `model`, is what `claude` is for the tick and the sessions it starts, so the
trial costs no model usage: a worker waits `--worker-minutes`, changes its ticket's file, pushes
and marks the pull request ready; a reviewer waits `--reviewer-minutes` and for CI, publishes a
passed round and hands the merge to the tick; each then says it finished as Claude does. It
answers the tick's own `claude -p` calls without a model, and the usage figures the tick reads
are the trial's own, unused. What each stand-in did goes into the trial's `events.jsonl`.

docs/load-trial.md says how to run it, what it costs and how to read the report.

`SHIPLINE_LOAD_TRIAL_TICK` names another program to run as the tick; a test names its stand-in.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

HERE = Path(__file__).resolve().parent
LAUNCHER = HERE.parents[1] / "bin" / "shipline"
HOUR = 3600.0
HALF_HOUR = 1800.0
# What a run is given when it is told nothing else.
TICKETS = 200
SHARED = 0.1
SHARED_FILES = 4
HOURS = 2.0
TICK_SECONDS = 180.0
WORKER_MINUTES = 10.0
REVIEWER_MINUTES = 5.0
CI_SECONDS = 20
# GitHub's secondary limit on creating content: about 80 a minute, 500 an hour.
OPEN_SECONDS = 3.0
POLL_SECONDS = 60.0
CHECK_WAIT_SECONDS = 3600.0
# A tick that runs longer than this is ended and counted as failed.
TICK_TIMEOUT_SECONDS = 900.0
RETRIES = 3
RETRY_SECONDS = 60.0
LABEL = "workflow"
CI_RESULT = "CI result"
MARKER = "load-trial.json"
SESSION_PREFIX = "trial"
CALLER = "load-trial"
# What a review's CI and the merge line's own run may take beyond the stand-ins' minutes before a
# ticket still there at the end counts as held there.
STAGE_GRACE = 1800.0
# A last half hour shorter than this is counted with the one before.
SHORT_TAIL = 300.0
FINISHED = {"ticket": "worker finished", "review": "review finished"}
# How a run ends when it kept to its time or merged its tickets; any other end is cut short.
# Tickets closed unmerged (by hand, or by a second run) leave "no ticket left open": cut short.
WHOLE = frozenset({"time is up", "every ticket merged"})
# How long a tick that ran out of time has to end before it is killed.
KILL_SECONDS = 30.0
# What the caller's environment may name that would point the trial's tick at another
# repository, configuration or session.
FOREIGN = frozenset({
    "SHIPLINE_CONFIG", "SHIPLINE_CONFIG_JSON", "SHIPLINE_INSTALL_FOLDER", "GH_REPO",
    "WORKFLOW_SESSION", "WORKFLOW_GITHUB_SLOT_FD",
})


class Refused(Exception):
    """The trial cannot go on; the message says why."""


@contextmanager
def _unstoppable() -> Iterator[None]:
    """What a stop does to finish cleanly, as noting a ticket or ending a tick, done whole: a
    further Ctrl-C meanwhile is let pass."""
    try:
        before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    except ValueError:
        # Not the main thread, which alone gets signals.
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


# What the trial opens.


@dataclass(frozen=True)
class Ticket:
    index: int
    path: str
    # The ticket's line in its shared file; None for a ticket with a file of its own.
    slot: int | None = None


def plan(count: int, share: float, *, run: str, shared_files: int = SHARED_FILES) -> list[Ticket]:
    """`count` tickets, `share` of them spread evenly over the run on `shared_files` files."""
    if count < 1 or not 0 <= share <= 1 or shared_files < 1:
        raise ValueError("a plan needs one ticket or more, a share from 0 to 1 and a shared file")
    wanted = round(count * share)
    files = min(shared_files, wanted) or 1
    tickets: list[Ticket] = []
    shared = 0
    for index in range(1, count + 1):
        if index * wanted // count > (index - 1) * wanted // count:
            path = f"shared/{run}/shared-{shared % files + 1}.txt"
            tickets.append(Ticket(index, path, shared // files))
            shared += 1
        else:
            tickets.append(Ticket(index, f"files/{run}/ticket-{index:03d}.txt"))
    return tickets


def _slot_line(slot: int) -> str:
    return f"slot {slot}: open"


def shared_seed(tickets: list[Ticket]) -> dict[str, str]:
    """The shared files as main holds them before any ticket: one line a slot, each between two
    lines no ticket changes, so changes to two slots never touch and merge without a conflict."""
    slots: dict[str, int] = {}
    for ticket in tickets:
        if ticket.slot is not None:
            slots[ticket.path] = max(slots.get(ticket.path, 0), ticket.slot + 1)
    return {
        path: "".join(f"-\n{_slot_line(slot)}\n" for slot in range(count)) + "-\n"
        for path, count in slots.items()
    }


def changed(ticket: Ticket, text: str) -> str:
    """The ticket's file once its change is made; the same again when it is made already."""
    if ticket.slot is None:
        return f"ticket {ticket.index}\n"
    lines = text.splitlines()
    mine = _slot_line(ticket.slot)
    return "\n".join(
        f"slot {ticket.slot}: ticket {ticket.index}" if line == mine else line for line in lines
    ) + "\n"


def ticket_body(ticket: Ticket, count: int) -> str:
    kind = "a file of its own" if ticket.slot is None else f"slot {ticket.slot} of a shared file"
    return (
        "## Task\n\n"
        f"Load trial ticket {ticket.index} of {count}: change `{ticket.path}`, {kind}. The load "
        "trial's stand-in model builds and reviews it (`shipline load-trial`).\n\n"
        "## Files\n\n"
        f"- `{ticket.path}`\n"
    )


_CI = """\
# The load trial's quick CI (`shipline load-trial`): the planner writes the notes the merge gate
# reads, one short job stands for the tests (`commands.test` of shipline.json), and the check
# that sums them up. Shipline's examples/ci.yml is the full form of the same jobs.
name: CI

on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
  push:
    branches: [main]
  workflow_dispatch:

permissions:
  contents: read

concurrency:
  group: ci-${{ github.event_name }}-${{ github.event_name == 'pull_request' && format('{0}-draft-{1}', github.ref, github.event.pull_request.draft) || github.sha }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}

jobs:
  plan:
    name: "CI: what to run"
    if: github.event_name != 'pull_request' || github.event.pull_request.draft == false
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions:
      contents: read
      actions: read
      checks: read
    outputs:
      inherited: ${{ steps.inherited.outputs.inherited || '[]' }}
    steps:
      - uses: actions/checkout@v5
        with:
          persist-credentials: false
      - uses: actions/setup-python@v6
        with:
          python-version: "3.14"
      - name: Shipline
        run: git clone --quiet --depth 1 https://github.com/NazmievBulat/Shipline.git "$RUNNER_TEMP/shipline"
      - name: The notes the merge gate reads
        run: python3 "$RUNNER_TEMP/shipline/scripts/workflow/ci_proof.py" notes --whole server_tests
      - name: The jobs main inherits from its squash's proof
        id: inherited
        if: github.event_name == 'push'
        env:
          GH_TOKEN: ${{ github.token }}
        run: python3 "$RUNNER_TEMP/shipline/scripts/workflow/ci_proof.py" inherited ci

  tests:
    name: "CI: server tests"
    needs: plan
    if: >-
      ${{ (github.event_name != 'pull_request' || github.event.pull_request.draft == false)
      && !contains(fromJSON(needs.plan.outputs.inherited), 'CI: server tests') }}
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v5
        with:
          persist-credentials: false
      - uses: actions/setup-python@v6
        with:
          python-version: "3.14"
      - name: Shipline
        run: git clone --quiet --depth 1 https://github.com/NazmievBulat/Shipline.git "$RUNNER_TEMP/shipline"
      - name: Tests
        run: python3 "$RUNNER_TEMP/shipline/scripts/workflow/ci_proof.py" test

  result:
    name: CI result
    if: always() && (github.event_name != 'pull_request' || github.event.pull_request.draft == false)
    needs: [plan, tests]
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - name: Every job that ran passed
        env:
          RESULTS: ${{ join(needs.*.result, ' ') }}
        run: |
          for result in $RESULTS; do
            case "$result" in
              success | skipped) ;;
              *) echo "a job ended: $result"; exit 1 ;;
            esac
          done
"""


def seed(repository: str, *, ci_seconds: int = CI_SECONDS) -> dict[str, str]:
    """What main holds before the first ticket of the first run: the mark of a trial's
    repository, its quick CI, its `shipline.json` and its rules."""
    config = {
        "repository": repository,
        "session_prefix": SESSION_PREFIX,
        "commands": {"test": f"sleep {int(ci_seconds)}"},
    }
    return {
        MARKER: json.dumps({"repository": repository, "made_by": "shipline load-trial"}, indent=2)
        + "\n",
        "shipline.json": json.dumps(config, indent=2) + "\n",
        ".github/workflows/ci.yml": _CI,
        ".gitignore": ".local/\n.claude/\n",
        "AGENTS.md": (
            "# A load trial's repository\n\n"
            "A throwaway repository of `shipline load-trial`. Its tickets are small changes built\n"
            "and reviewed by the trial's stand-in model; nothing here is kept.\n"
        ),
    }


# What the trial and its stand-ins note.


class Events:
    """`events.jsonl` of a trial folder: one JSON object a line, each written whole."""

    def __init__(self, folder: Path) -> None:
        self.path = folder / "events.jsonl"

    def add(self, event: str, **fields: Any) -> None:
        line = json.dumps({"at": time.time(), "event": event, **fields}) + "\n"
        # One write of a line opened for appending: a stand-in and the trial never interleave.
        descriptor = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(descriptor, line.encode())
        finally:
            os.close(descriptor)

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        rows = []
        for line in self.path.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("at"), (int, float)):
                rows.append(row)
        return rows


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as output:
        json.dump(value, output, indent=2)
        output.write("\n")
    os.chmod(output.name, 0o600)
    os.replace(output.name, path)


def write_settings(folder: Path, settings: dict[str, Any]) -> None:
    _write_json(folder / "trial.json", settings)


def read_settings(folder: Path) -> dict[str, Any]:
    return json.loads((folder / "trial.json").read_text())


# The report.


def _count(lines: list[str]) -> list[list[Any]]:
    return [[text, count] for text, count in sorted(Counter(lines).items(), key=lambda i: (-i[1], i[0]))]


# A number in a line that names a pull request or a figure that changes from tick to tick; not
# one that is part of a word or a unit ("5-hour", "85%").
_NUMBER = re.compile(r"(?<![\w./-])\d+(?![\w%.-])")


def wait_reason(line: str) -> str:
    """What a tick's line about a start that waited says, without the numbers that change."""
    line = re.sub(r"^\d+ waits: ", "", line.strip())
    line = line.split("; the next tick tries this start again", 1)[0]
    line = line.split("; looking again in ", 1)[0]
    return _NUMBER.sub("N", line)


def measure(
    events: list[dict[str, Any]],
    *,
    start: float,
    end: float,
    pulls: list[dict[str, Any]],
    requests: list[dict[str, Any]],
    runs: list[dict[str, Any]],
    worker_seconds: float = 0,
    reviewer_seconds: float = 0,
    tick_seconds: float = 0,
) -> dict[str, Any]:
    """The report's numbers, from what the trial and its stand-ins noted and what GitHub holds.

    `pulls` are `{number, merged_at}`, `runs` `{created_at, conclusion}` and `requests` the
    GitHub budget's rows; every time is in seconds since 1970. A stage of the pipeline counts a
    ticket as held there at the end only once the ticket has been in it longer than the stage
    takes by the trial's settings: the stand-in's own minutes and two ticks, and, for a review
    and the merge line, STAGE_GRACE for CI too."""
    hours = max(end - start, 1.0) / HOUR

    # GitHub's times are whole seconds: what happened in the run's first second may read as
    # before its start.
    first = math.floor(start)

    def inside(at: float | None) -> bool:
        return at is not None and first <= at <= end

    def of(kind: str) -> list[dict[str, Any]]:
        return [row for row in events if row.get("event") == kind and inside(row["at"])]

    opened = {row["number"] for row in events if row.get("event") == "ticket-opened"}
    merged_at = {
        pull["number"]: pull["merged_at"]
        for pull in pulls
        if pull["number"] in opened and inside(pull.get("merged_at"))
    }
    merges = len(merged_at)

    ticks = of("tick")
    # Each half hour from the start; the last one ends with the run, and a last one of a few
    # minutes (the run ends with the tick that passed its time) is counted with the one before.
    count = math.ceil((end - start) / HALF_HOUR) or 1
    if count > 1 and end - start - (count - 1) * HALF_HOUR < SHORT_TAIL:
        count -= 1
    bounds = [start + HALF_HOUR * at for at in range(count)]

    def half(at: float) -> int:
        return min(max(int((at - start) // HALF_HOUR), 0), len(bounds) - 1)

    merged_in = Counter(half(moment) for moment in merged_at.values())
    samples: dict[int, list[dict[str, Any]]] = {}
    for tick in ticks:
        if "window" in tick:
            samples.setdefault(half(tick["at"]), []).append(tick)
    halves = []
    for at, began in enumerate(bounds):
        until = end if at == len(bounds) - 1 else began + HALF_HOUR
        sampled = samples.get(at, [])
        halves.append(
            {
                "from": began,
                "to": until,
                "merges": merged_in[at],
                "per_hour": merged_in[at] / (max(until - began, 1.0) / HOUR),
                "window_lowest": min((tick["window"] for tick in sampled), default=None),
                "window_highest": max((tick["window"] for tick in sampled), default=None),
                "line_longest": max((tick.get("line", 0) for tick in sampled), default=None),
            }
        )

    ready: dict[int, list[float]] = {}
    for row in of("ready"):
        ready.setdefault(row["number"], []).append(row["at"])
    durations = []
    waiting = []
    for number, moments in ready.items():
        if number in merged_at:
            before = [moment for moment in moments if moment <= merged_at[number]] or moments
            durations.append(merged_at[number] - max(before))
        else:
            waiting.append(end - max(moments))

    # Only this run's: a ticket an earlier run left open is none of its starts.
    started = [number for tick in ticks for number in tick.get("started", []) if number in opened]
    starts = {
        "tickets": len(started),
        "workers": len(of("worker-started")),
        "reviewers": len(of("reviewer-started")),
    }
    failed = [tick for tick in ticks if tick.get("exit") != 0]
    seconds = [float(tick.get("seconds", 0)) for tick in ticks]
    callers: Counter[str] = Counter()
    throttled = 0
    for row in requests:
        if inside(row.get("at")):
            callers[str(row.get("program"))] += int(row.get("requests", 0))
            throttled += row.get("throttled") is True
    # A run whose every job was skipped (a draft's push) did no work.
    ran = [run for run in runs if inside(run.get("created_at"))]
    ci_runs = sum(run.get("conclusion") != "skipped" for run in ran)

    def last(kind: str) -> dict[int, float]:
        moments: dict[int, float] = {}
        for row in of(kind):
            moments[row["number"]] = max(moments.get(row["number"], 0), row["at"])
        return moments

    def held(entered: dict[int, float], left: set[int], takes: float) -> int:
        return sum(number not in left and end - at > takes for number, at in entered.items())

    turns = 2 * tick_seconds
    handed = last("handed-off")
    return {
        "start": start,
        "end": end,
        "hours": hours,
        "tickets": len(opened),
        "shared": sum(bool(row.get("shared")) for row in events if row.get("event") == "ticket-opened"),
        "merges": merges,
        "merges_per_hour": merges / hours,
        "halves": halves,
        "ready_to_merged": {
            "count": len(durations),
            "median": float(statistics.median(durations)) if durations else None,
            "worst": float(max(durations)) if durations else None,
            "waiting": len(waiting),
            "waiting_longest": float(max(waiting)) if waiting else None,
        },
        "starts": starts,
        "starts_per_hour": {kind: count / hours for kind, count in starts.items()},
        "waits": _count([wait_reason(line) for tick in ticks for line in tick.get("waits", [])]),
        "pipeline": {
            "workers_held": held(last("worker-started"), set(ready), worker_seconds + turns),
            "reviewers_held": held(
                {number: max(moments) for number, moments in ready.items()},
                set(handed),
                reviewer_seconds + turns + STAGE_GRACE,
            ),
            "merge_line_held": held(handed, set(merged_at), turns + STAGE_GRACE),
        },
        "ticks": {
            "count": len(ticks),
            "failed": len(failed),
            "median_seconds": float(statistics.median(seconds)) if seconds else None,
            "longest_seconds": float(max(seconds)) if seconds else None,
            "why": _count([str(tick.get("reason") or "no reason given") for tick in failed]),
        },
        "github": {
            "callers": [
                [caller, count, count / hours]
                for caller, count in sorted(callers.items(), key=lambda item: (-item[1], item[0]))
            ],
            "throttled": throttled,
        },
        "ci": {
            "runs": ci_runs,
            "per_merge": ci_runs / merges if merges else None,
            "skipped": len(ran) - ci_runs,
        },
    }


def _minutes(seconds: float | None) -> str:
    return "none" if seconds is None else f"{seconds / 60:.1f} min"


def verdict(
    numbers: dict[str, Any], target: float, ended: str | None = None
) -> tuple[bool, str]:
    """Whether the merges kept to the target, and the comparison line. A failed one names each
    part that held the merges back: starts under the target, a stage of the pipeline that still
    held tickets at the end longer than it takes, a tick that failed, and GitHub's throttling.
    Given why the run `ended`, a run cut short passes nothing: a rate of a few minutes is not
    one at the repository's scale."""
    rate = numbers["merges_per_hour"]
    said = f"{rate:.1f} merges an hour against a target of {target:g}"
    if ended is not None and ended not in WHOLE:
        return False, (
            f"fail: {said}; the run ended {ended} after {numbers['hours'] * 60:.0f} minutes with "
            f"{numbers['merges']} of {numbers['tickets']} tickets merged: only a run that kept to "
            "its time or merged every ticket can pass"
        )
    if rate >= target:
        return True, f"pass: {said}"
    held = []
    pipeline = numbers["pipeline"]
    started = numbers["starts_per_hour"]["tickets"]
    if started < target:
        most = numbers["waits"][0][0] if numbers["waits"] else None
        held.append(
            f"starts ({started:.1f} tickets started an hour"
            + (f"; most often: {most})" if most else ")")
        )
    if pipeline["workers_held"]:
        held.append(f"workers ({pipeline['workers_held']} started and not ready at the end)")
    if pipeline["reviewers_held"]:
        held.append(f"reviewers ({pipeline['reviewers_held']} ready and not handed off at the end)")
    if pipeline["merge_line_held"]:
        held.append(
            f"merge line ({pipeline['merge_line_held']} handed off and not merged at the end; "
            f"median ready to merged {_minutes(numbers['ready_to_merged']['median'])})"
        )
    ticks = numbers["ticks"]
    if ticks["failed"]:
        held.append(f"ticks ({ticks['failed']} of {ticks['count']} failed: {ticks['why'][0][0]})")
    if numbers["github"]["throttled"]:
        held.append(f"GitHub ({numbers['github']['throttled']} calls throttled)")
    if not held:
        held.append("no part held tickets longer than it takes: a longer run or more tickets may show it")
    return False, f"fail: {said}; held back by: " + ", ".join(held)


def _clock(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%H:%M")


def _table(header: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
    lines += ["| " + " | ".join(str(cell) for cell in row) + " |" for row in rows]
    return "\n".join(lines)


def _ended(settings: dict[str, Any]) -> str | None:
    """Why the run ended, for the verdict; a run that never said, as one killed, was cut short."""
    if not settings:
        return None
    return str(settings.get("ended") or "without saying why, as when it was killed")


def render(
    numbers: dict[str, Any],
    repository: str,
    target: float | None,
    settings: dict[str, Any] | None = None,
) -> str:
    settings = settings or {}
    start = datetime.fromtimestamp(numbers["start"], UTC).strftime("%Y-%m-%d %H:%M")
    end = datetime.fromtimestamp(numbers["end"], UTC).strftime("%Y-%m-%d %H:%M")
    ready = numbers["ready_to_merged"]
    parts = [
        f"# Load trial of {repository}",
        "",
        f"{start} to {end} UTC, {numbers['hours']:.2f} hours; "
        f"ended: {settings.get('ended', 'unknown')}.",
        f"Tickets: {numbers['tickets']} opened ({numbers['shared']} on shared files), "
        f"{numbers['merges']} merged.",
    ]
    if settings:
        parts.append(
            f"Stand-in model: workers {settings.get('worker_seconds', 0) / 60:g} min, reviewers "
            f"{settings.get('reviewer_seconds', 0) / 60:g} min; a tick every "
            f"{settings.get('tick_seconds', 0):g} s."
        )
    parts += [
        "",
        "## Merges",
        "",
        f"{numbers['merges_per_hour']:.1f} an hour overall.",
        "",
        _table(
            ["From", "To", "Merges", "An hour"],
            [
                [_clock(half["from"]), _clock(half["to"]), half["merges"], f"{half['per_hour']:.1f}"]
                for half in numbers["halves"]
            ],
        ),
        "",
        "## Ready to merged",
        "",
        f"Median {_minutes(ready['median'])}, worst {_minutes(ready['worst'])}, of "
        f"{ready['count']} merged. Still waiting at the end: {ready['waiting']}"
        + (f", the longest {_minutes(ready['waiting_longest'])}." if ready["waiting"] else "."),
        "",
        "## Starts",
        "",
        _table(
            ["Starts", "Count", "An hour"],
            [
                [label, numbers["starts"][kind], f"{numbers['starts_per_hour'][kind]:.1f}"]
                for kind, label in (
                    ("tickets", "Tickets started (labelled by the tick)"),
                    ("workers", "Workers started"),
                    ("reviewers", "Reviewers started"),
                )
            ],
        ),
        "",
        "Why starts waited, as the ticks printed it:",
        "",
        _table(["Reason", "Lines"], numbers["waits"]) if numbers["waits"] else "No start waited.",
        "",
        "## Ticks",
        "",
        f"{numbers['ticks']['count']} ticks, {numbers['ticks']['failed']} failed; median "
        f"{numbers['ticks']['median_seconds'] or 0:.0f} s, longest "
        f"{numbers['ticks']['longest_seconds'] or 0:.0f} s.",
    ]
    if numbers["ticks"]["why"]:
        parts += ["", _table(["Why a tick failed", "Ticks"], numbers["ticks"]["why"])]
    parts += [
        "",
        "## Merge window",
        "",
        "How many members of the merge line were tested at once, and the most that waited in it,"
        " as each tick left it.",
        "",
        _table(
            ["From", "To", "Window", "Longest line"],
            [
                [
                    _clock(half["from"]),
                    _clock(half["to"]),
                    "none"
                    if half["window_lowest"] is None
                    else f"{half['window_lowest']} to {half['window_highest']}",
                    "none" if half["line_longest"] is None else half["line_longest"],
                ]
                for half in numbers["halves"]
            ],
        ),
        "",
        "## GitHub API calls an hour",
        "",
        "By caller, as the machine's GitHub budget counted them (every repository on the machine).",
        "",
        _table(
            ["Caller", "Requests", "An hour"],
            [[caller, count, f"{rate:.1f}"] for caller, count, rate in numbers["github"]["callers"]],
        )
        if numbers["github"]["callers"]
        else "None counted.",
        "",
        f"Throttled: {numbers['github']['throttled']}.",
        "",
        "## CI",
        "",
        f"{numbers['ci']['runs']} runs for {numbers['merges']} merges: "
        + (
            f"{numbers['ci']['per_merge']:.1f} runs per merge."
            if numbers["ci"]["per_merge"] is not None
            else "no merge to share them."
        )
        + (
            f" Not counted: {numbers['ci']['skipped']} skipped, as for a draft."
            if numbers["ci"].get("skipped")
            else ""
        ),
    ]
    if target is not None:
        parts += ["", "## Target", "", verdict(numbers, target, _ended(settings))[1]]
    return "\n".join(parts) + "\n"


# Calls.


def gh(*arguments: str) -> str:
    """One call of the trial's own, counted in the machine's GitHub budget as `load-trial`."""
    from github_budget import Limited, call, wait

    while True:
        try:
            done = call(CALLER, *arguments)
        except Limited:
            wait(CALLER)
            continue
        except subprocess.TimeoutExpired as error:
            raise Refused(
                f"gh {' '.join(arguments[:3])} timed out after {error.timeout:g} s"
            ) from None
        if done.returncode:
            raise Refused(f"gh {' '.join(arguments[:3])} failed: {done.stderr.strip()[-300:]}")
        return done.stdout


def git(checkout: Path, *arguments: str, timeout: float = 120) -> str:
    done = subprocess.run(
        ["git", *arguments],
        cwd=checkout,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if done.returncode:
        raise Refused(f"git {' '.join(arguments[:2])} failed: {done.stderr.strip()[-300:]}")
    return done.stdout.strip()


def _instant(value: str | None) -> float | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# The run.


def create(repository: str) -> None:
    owner, name = repository.split("/", 1)
    login = gh("api", "user", "--jq", ".login").strip()
    place = "user/repos" if owner == login else f"orgs/{owner}/repos"
    gh("api", "-X", "POST", place, "-f", f"name={name}", "-F", "private=true")


def prepare(checkout: Path, repository: str, ci_seconds: int) -> None:
    """The checkout of the trial's repository, its main seeded as a trial's. A repository that
    holds commits but not the mark of a trial's is refused before anything is written to it."""
    if not checkout.exists():
        checkout.parent.mkdir(parents=True, exist_ok=True)
        git(checkout.parent, "clone", "--quiet", f"https://github.com/{repository}.git",
            str(checkout), timeout=600)
    git(checkout, "fetch", "--quiet", "origin")
    # Any branch at all makes a repository someone's: only an empty one is seeded.
    has_branches = bool(git(checkout, "ls-remote", "--heads", "origin"))
    if has_branches:
        try:
            git(checkout, "cat-file", "-e", f"origin/main:{MARKER}")
        except Refused:
            raise Refused(
                f"{repository} is not a load trial's repository: its main has no {MARKER}. "
                "A trial runs only on a repository with no commit yet, or one a trial seeded."
            ) from None
        # The tick works on the repository shipline.json names: a trial seeded for another name
        # would tick that one.
        for path in (MARKER, "shipline.json"):
            try:
                named = json.loads(git(checkout, "show", f"origin/main:{path}")).get("repository")
            except Refused, ValueError, AttributeError:
                named = None
            if named != repository:
                raise Refused(
                    f"the trial's repository in {checkout} was seeded for {named}, not "
                    f"{repository}: its {path} names that one"
                )
    if git(checkout, "status", "--porcelain"):
        raise Refused(f"the checkout {checkout} has changes of its own; the trial leaves them")
    if has_branches:
        git(checkout, "checkout", "--quiet", "-B", "main", "origin/main")
        return
    git(checkout, "checkout", "--quiet", "--orphan", "main")
    for path, text in seed(repository, ci_seconds=ci_seconds).items():
        (checkout / path).parent.mkdir(parents=True, exist_ok=True)
        (checkout / path).write_text(text)
    git(checkout, "add", "--all")
    git(checkout, "commit", "--quiet", "-m", "chore: seed the load trial's repository")
    git(checkout, "push", "--quiet", "origin", "HEAD:refs/heads/main")
    git(checkout, "fetch", "--quiet", "origin")
    git(checkout, "branch", "--quiet", "--set-upstream-to", "origin/main")


def close_earlier(repository: str, events: Events) -> None:
    """Close the tickets an earlier run left open, before this run opens its own: the tick would
    start them first, and they would take its sessions and its merge line."""
    left = []
    for page in range(1, 100):
        listed = gh("api", f"repos/{repository}/pulls?state=open&per_page=100&page={page}",
                    "--jq", '.[] | "\\(.number) \\(.head.ref)"').splitlines()
        left += [line.split()[0] for line in listed if line.split()[1:2] and
                 line.split()[1].startswith("ticket/trial-")]
        if len(listed) < 100:
            break
    for number in left:
        gh("api", "-X", "PATCH", f"repos/{repository}/pulls/{number}", "-f", "state=closed",
           "--jq", ".number")
        events.add("earlier-ticket-closed", number=int(number))


def ensure_label(repository: str) -> None:
    try:
        gh("api", "-X", "POST", f"repos/{repository}/labels", "-f", f"name={LABEL}",
           "-f", "color=0e8a16")
    except Refused:
        # Already there, from an earlier run; any other failure shows in the read.
        gh("api", f"repos/{repository}/labels/{LABEL}")


def open_tickets(
    checkout: Path,
    repository: str,
    tickets: list[Ticket],
    run: str,
    open_seconds: float,
    events: Events,
    noted: Callable[[str, dict[str, Any]], None] = lambda number, ticket: None,
) -> dict[str, dict[str, Any]]:
    """Main gets the run's shared files, each ticket a branch of one empty commit and a draft
    pull request without the label: its start is the tick's. Each ticket is `noted` as it opens,
    so that a stop or a refusal halfway loses none of those opened."""
    owner = repository.split("/", 1)[0]
    shared = shared_seed(tickets)
    if shared:
        for path, text in shared.items():
            (checkout / path).parent.mkdir(parents=True, exist_ok=True)
            (checkout / path).write_text(text)
        git(checkout, "add", "--all")
        git(checkout, "commit", "--quiet", "-m", f"chore: the shared files of load trial {run}")
        git(checkout, "push", "--quiet", "origin", "HEAD:refs/heads/main")
    tree = git(checkout, "rev-parse", "HEAD^{tree}")
    parent = git(checkout, "rev-parse", "HEAD")
    branches = {}
    for ticket in tickets:
        branches[ticket.index] = f"ticket/trial-{run}-{ticket.index:03d}"
    refspecs = []
    for ticket in tickets:
        commit = git(checkout, "commit-tree", tree, "-p", parent, "-m",
                     f"chore: open load trial ticket {ticket.index}")
        refspecs.append(f"{commit}:refs/heads/{branches[ticket.index]}")
    for at in range(0, len(refspecs), 100):
        git(checkout, "push", "--quiet", "origin", *refspecs[at : at + 100], timeout=600)
    opened: dict[str, dict[str, Any]] = {}

    def found(ticket: Ticket) -> str:
        # A creation that answered with an error, or that a stop cut short, may have been made
        # all the same: its branch finds it, and a second would be refused.
        query = urlencode({"state": "all", "head": f"{owner}:{branches[ticket.index]}"})
        try:
            return gh("api", f"repos/{repository}/pulls?{query}",
                      "--jq", ".[0].number // empty").strip()
        except Refused:
            return ""

    def note(number: str, ticket: Ticket) -> None:
        # trial.json and events.jsonl both name it, or neither.
        with _unstoppable():
            opened[number] = {
                "index": ticket.index,
                "path": ticket.path,
                "slot": ticket.slot,
                "branch": branches[ticket.index],
            }
            noted(number, opened[number])
            events.add("ticket-opened", number=int(number), shared=ticket.slot is not None)

    for ticket in tickets:
        if opened:
            time.sleep(open_seconds)
        number = ""
        try:
            for attempt in range(RETRIES):
                try:
                    number = gh(
                        "api", "-X", "POST", f"repos/{repository}/pulls",
                        "-f", f"title=chore: load trial ticket {ticket.index} of {len(tickets)}",
                        "-f", f"head={branches[ticket.index]}",
                        "-f", "base=main",
                        "-f", f"body={ticket_body(ticket, len(tickets))}",
                        "-F", "draft=true",
                        "--jq", ".number",
                    ).strip()
                    break
                except Refused:
                    number = found(ticket)
                    if number:
                        break
                    if attempt == RETRIES - 1:
                        raise
                time.sleep(RETRY_SECONDS)
        except KeyboardInterrupt:
            with _unstoppable():
                number = found(ticket)
                if number:
                    note(number, ticket)
            raise
        note(number, ticket)
    return opened


def write_stand_in(folder: Path) -> Path:
    """`claude` for the tick and its sessions: the trial's stand-in model."""
    bin_folder = folder / "bin"
    bin_folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    program = bin_folder / "claude"
    program.write_text(
        "#!/bin/bash\n"
        "# The load trial's stand-in model (load_trial.py model).\n"
        f"exec python3 -B {shlex.quote(str(HERE / 'load_trial.py'))} model --trial "
        f"{shlex.quote(str(folder))} \"$@\"\n"
    )
    program.chmod(0o700)
    return bin_folder


def _usage(folder: Path) -> Path:
    """The usage figures the tick reads: nothing used, as the stand-in uses nothing. They are
    fixed, so `usage` takes them however long a tick runs and never asks Anthropic."""
    path = folder / "usage.json"
    _write_json(path, {"fixed": True,
                       "five_hour": {"utilization": 0, "resets_at": None},
                       "seven_day": {"utilization": 0, "resets_at": None}})
    return path


def _state_folder(checkout: Path) -> Path:
    try:
        config = json.loads((checkout / "shipline.json").read_text())
    except OSError, ValueError:
        config = {}
    return checkout / str(config.get("state_folder") or ".local/workflow")


def _end(process: subprocess.Popen[bytes]) -> None:
    """A tick that ran out of time, and what it started in its session, asked to end, then
    made to."""
    for sent in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sent)
        except ProcessLookupError:
            break
        try:
            process.wait(timeout=KILL_SECONDS)
            return
        except subprocess.TimeoutExpired:
            continue
    process.wait()


def _start_status(folder: Path, checkout: Path, began: float) -> list[str]:
    """The reasons in start-status.json when this tick wrote it: one the tick did not write is
    an earlier tick's, counted already."""
    path = _state_folder(checkout) / "start-status.json"
    seen = folder / "ticks" / "start-status.seen"
    try:
        written = path.stat().st_mtime_ns
    except OSError:
        return []
    try:
        last = int(seen.read_text())
    except OSError, ValueError:
        last = None
    seen.write_text(str(written))
    if written == last or (last is None and written < int(began * 1e9)):
        return []
    try:
        status = json.loads(path.read_text())
    except OSError, ValueError:
        return []
    if not isinstance(status, dict):
        return []
    return [value.strip() for value in status.values() if isinstance(value, str) and value.strip()]


def tick(
    folder: Path, checkout: Path, bin_folder: Path, number: int, events: Events, pin: str | None
) -> None:
    """One tick, its output kept beside the trial's notes, and what it says about its starts,
    its failure and the merge line noted."""
    program = os.environ.get("SHIPLINE_LOAD_TRIAL_TICK")
    command = [program] if program else [str(LAUNCHER), "--repo", str(checkout), "tick"]
    # The caller's own configuration, repository and session are no part of the trial's tick.
    env = {
        **{key: value for key, value in os.environ.items() if key not in FOREIGN},
        "PATH": f"{bin_folder}{os.pathsep}{os.environ.get('PATH', '')}",
        "SHIPLINE_REPO": str(checkout),
        "WORKFLOW_WORKER_PROGRAM": "claude",
        "WORKFLOW_USAGE_CACHE": str(_usage(folder)),
        # No sign-in: nothing the trial runs reaches the owner's account.
        "WORKFLOW_CREDENTIALS": os.devnull,
        # The day's metrics run and analyst are no part of the tickets' load.
        "WORKFLOW_METRICS_DAILY_AT": "",
        "WORKFLOW_ANALYST_DAILY_AT": "",
    }
    if pin:
        env["SHIPLINE_PIN"] = pin
    ticks = folder / "ticks"
    ticks.mkdir(exist_ok=True, mode=0o700)
    out_path, err_path = ticks / f"{number:04d}.out", ticks / f"{number:04d}.err"
    began = time.time()
    reason = None
    # Files, not pipes: a session the tick starts may keep what it inherited open.
    with out_path.open("w") as out, err_path.open("w") as err:
        process = subprocess.Popen(
            command, cwd=checkout, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
            start_new_session=True,
        )
        try:
            code: int | None = process.wait(timeout=TICK_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            _end(process)
            code = None
            reason = f"timed out after {TICK_TIMEOUT_SECONDS:g} s"
        except KeyboardInterrupt:
            # A tick in a session of its own gets no Ctrl-C: it would go on after the run.
            with _unstoppable():
                _end(process)
            raise
    seconds = time.time() - began
    said = out_path.read_text(errors="replace").splitlines()
    errors = err_path.read_text(errors="replace").splitlines()
    if code and reason is None:
        last = [line.strip() for line in errors if line.strip()]
        reason = last[-1][:200] if last else f"exit {code} without an error line"
    lines = said + errors
    fields: dict[str, Any] = {
        "exit": code,
        "seconds": round(seconds, 1),
        "started": [
            int(found[1]) for line in lines if (found := re.match(r"started (\d+) \(priority", line))
        ],
        # A session that could not start says so on stderr; why each ticket waits,
        # ticket_starts.py writes to start-status.json, printing only the machine's own reason.
        "waits": [line.strip() for line in errors if "the next tick tries this start again" in line]
        + _start_status(folder, checkout, began),
    }
    if reason:
        fields["reason"] = reason
    try:
        line = json.loads((_state_folder(checkout) / "merge-train.json").read_text())
        fields["window"] = int(line.get("window", 0))
        fields["line"] = len(line.get("waiting", []))
    except OSError, ValueError, TypeError, AttributeError:
        pass
    events.add("tick", **fields)


def open_numbers(repository: str) -> set[int]:
    found: set[int] = set()
    for page in range(1, 100):
        listed = gh("api", f"repos/{repository}/pulls?state=open&per_page=100&page={page}",
                    "--jq", ".[].number").split()
        found |= {int(number) for number in listed}
        if len(listed) < 100:
            break
    return found


def collect(repository: str, numbers: set[int], start: float) -> dict[str, Any]:
    """What GitHub and the budget hold about the run, kept so that `report` can read it again."""
    pulls = []
    for page in range(1, 100):
        listed = gh(
            "api", f"repos/{repository}/pulls?state=all&per_page=100&page={page}",
            "--jq", '.[] | "\\(.number) \\(.merged_at // "-")"',
        ).splitlines()
        for line in listed:
            number, merged = line.split()
            if int(number) in numbers:
                pulls.append({"number": int(number), "merged_at": _instant(None if merged == "-" else merged)})
        if len(listed) < 100 or len(pulls) == len(numbers):
            break
    # Newest first, read back to the first run older than the trial: a `created` filter makes
    # GitHub count every run it matches, which it caps at a thousand.
    runs = []
    oldest = start - 60
    for page in range(1, 100):
        listed = gh(
            "api", f"repos/{repository}/actions/runs?per_page=100&page={page}",
            "--jq", '.workflow_runs[] | "\\(.created_at) \\(.conclusion // "-")"',
        ).splitlines()
        older = False
        for line in listed:
            created, _, conclusion = line.partition(" ")
            at = _instant(created)
            if at is None or at < oldest:
                older = True
                continue
            runs.append({"created_at": at, "conclusion": None if conclusion in ("", "-") else conclusion})
        if older or len(listed) < 100:
            break
    from github_budget import folder as budget_folder

    requests = []
    for log in sorted(budget_folder().glob("requests*.jsonl")):
        for line in log.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("at"), (int, float)) and row["at"] >= start:
                requests.append(
                    {key: row[key] for key in ("at", "program", "requests", "throttled") if key in row}
                )
    return {"pulls": pulls, "runs": runs, "requests": requests}


def report(folder: Path, target: float | None) -> int:
    settings = read_settings(folder)
    if "start" not in settings:
        if "opening" not in settings:
            raise Refused(f"the trial in {folder} never began to open its tickets")
        # Stopped while its tickets opened: what it opened is reported, from when it began.
        settings["start"] = settings["opening"]
    if "end" not in settings:
        # Stopped before it could say so: what it did runs to its last note.
        settings["end"] = max([row["at"] for row in Events(folder).read()] + [settings["start"]])
    path = folder / "collected.json"
    if not path.exists():
        # The run's own read failed at its end; GitHub is asked again.
        numbers = {int(number) for number in settings["tickets"]}
        _write_json(path, collect(settings["repository"], numbers, settings["start"]))
    collected = json.loads(path.read_text())
    numbers = measure(
        Events(folder).read(),
        start=settings["start"],
        end=settings["end"],
        pulls=collected["pulls"],
        requests=collected["requests"],
        runs=collected["runs"],
        worker_seconds=settings.get("worker_seconds", 0),
        reviewer_seconds=settings.get("reviewer_seconds", 0),
        tick_seconds=settings.get("tick_seconds", 0),
    )
    _write_json(folder / "report.json", numbers)
    text = render(numbers, settings["repository"], target, settings)
    (folder / "report.md").write_text(text)
    os.chmod(folder / "report.md", 0o600)
    print(f"{numbers['merges']} of {numbers['tickets']} tickets merged in {numbers['hours']:.2f} hours; "
          f"the report is {folder / 'report.md'}")
    if target is None:
        return 0
    passed, line = verdict(numbers, target, _ended(settings))
    print(line)
    return 0 if passed else 1


def run(arguments: argparse.Namespace) -> int:
    repository = arguments.create or arguments.repository
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise Refused(f"{repository} is not a repository as owner/name")
    if arguments.tickets < 1:
        raise Refused("a trial opens one ticket or more")
    if not 0 <= arguments.shared <= 1:
        raise Refused("the shared share is from 0 to 1")
    if not arguments.hours > 0:
        raise Refused("a trial runs for more than no time")
    for name in ("tick_seconds", "worker_minutes", "reviewer_minutes", "open_seconds",
                 "poll_seconds", "ci_seconds"):
        if not getattr(arguments, name) >= 0:
            raise Refused(f"--{name.replace('_', '-')} is never below 0")
    if arguments.target_merges_per_hour is not None and not arguments.target_merges_per_hour > 0:
        raise Refused("a target is more than 0 merges an hour")
    checkout = Path(arguments.checkout).absolute()
    run_name = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    folder = Path(arguments.folder or checkout / ".local" / "shipline" / f"load-trial-{run_name}").absolute()
    if (folder / "trial.json").exists():
        raise Refused(f"{folder} holds a trial already; name another folder")
    if arguments.create:
        create(repository)
    prepare(checkout, repository, arguments.ci_seconds)
    # The marker is read from GitHub too, before anything is written there: the label and the
    # pull requests go where the API says, whatever the checkout's origin is.
    gh("api", f"repos/{repository}/contents/{MARKER}?ref=main")
    ensure_label(repository)
    # Only now: the folder may be inside the checkout, which the clone and the seed find empty.
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    events = Events(folder)
    tickets = plan(arguments.tickets, arguments.shared, run=run_name)
    settings: dict[str, Any] = {
        "repository": repository,
        "checkout": str(checkout),
        "run": run_name,
        "worker_seconds": arguments.worker_minutes * 60,
        "reviewer_seconds": arguments.reviewer_minutes * 60,
        "poll_seconds": arguments.poll_seconds,
        "check_wait_seconds": CHECK_WAIT_SECONDS,
        "ci_result": CI_RESULT,
        "tick_seconds": arguments.tick_seconds,
        "hours": arguments.hours,
        "target": arguments.target_merges_per_hour,
        "tickets": {},
    }
    write_settings(folder, settings)
    close_earlier(repository, events)
    settings["opening"] = time.time()
    write_settings(folder, settings)

    def noted(number: str, ticket: dict[str, Any]) -> None:
        settings["tickets"][number] = ticket
        write_settings(folder, settings)

    stopped = False
    try:
        open_tickets(checkout, repository, tickets, run_name, arguments.open_seconds, events,
                     noted)
    except KeyboardInterrupt:
        stopped = True
    except Refused as error:
        settings.update(end=time.time(), ended="refused while its tickets opened")
        write_settings(folder, settings)
        raise Refused(
            f"{error}. The {len(settings['tickets'])} tickets opened before it are named in "
            f"{folder / 'trial.json'}; `shipline load-trial report {shlex.quote(str(folder))}` "
            "reports them"
        ) from None
    if stopped:
        settings.update(end=time.time(), ended="stopped by hand while its tickets opened")
        write_settings(folder, settings)
        return finish(folder, settings, arguments.target_merges_per_hour)
    bin_folder = write_stand_in(folder)
    numbers = {int(number) for number in settings["tickets"]}
    try:
        # The Shipline under trial stays the one the trial started with.
        pin = git(HERE, "rev-parse", "HEAD")
    except Refused, OSError:
        pin = None

    start = time.time()
    settings["start"] = start
    write_settings(folder, settings)
    deadline = start + arguments.hours * HOUR
    count = 0
    ended = "time is up"
    try:
        while True:
            tick(folder, checkout, bin_folder, count, events, pin)
            count += 1
            try:
                left = numbers & open_numbers(repository)
            except Refused as error:
                # Asked again after the next tick; the failure is the trial's, not the tick's.
                events.add("trial-read-failed", reason=str(error))
                left = numbers
            if not left:
                ended = "every ticket merged"
                break
            due = start + count * arguments.tick_seconds
            if max(due, time.time()) >= deadline:
                break
            time.sleep(max(due - time.time(), 0))
    except KeyboardInterrupt:
        ended = "stopped by hand"
    settings.update(end=time.time(), ended=ended)
    write_settings(folder, settings)
    return finish(folder, settings, arguments.target_merges_per_hour)


def finish(folder: Path, settings: dict[str, Any], target: float | None) -> int:
    """What GitHub holds about the run, read once it ended, and its report."""
    numbers = {int(number) for number in settings["tickets"]}
    try:
        collected = collect(settings["repository"], numbers,
                            settings.get("start", settings.get("opening", settings["end"])))
    except Refused as error:
        raise Refused(
            f"{error}. The trial itself is done; write its report once GitHub answers: "
            f"shipline load-trial report {shlex.quote(str(folder))}"
        ) from None
    if settings["ended"] == "every ticket merged" and any(
        pull["merged_at"] is None for pull in collected["pulls"]
    ):
        settings["ended"] = "no ticket left open"
        write_settings(folder, settings)
    _write_json(folder / "collected.json", collected)
    return report(folder, target)


# The stand-in model.


def _gh(*arguments: str) -> str:
    """A call of a session's own, through the `gh` on its PATH, as a session calls GitHub."""
    done = subprocess.run(["gh", *arguments], capture_output=True, text=True, timeout=60, check=False)
    if done.returncode:
        raise Refused(f"gh {' '.join(arguments[:3])} failed: {done.stderr.strip()[-200:]}")
    return done.stdout


def _hook(event: dict[str, str]) -> None:
    """The hook Claude Code runs for the event: `shipline notify` marks the session idle when its
    turn stops, and working again when a prompt comes in, which is what the tick reads."""
    try:
        subprocess.run(["shipline", "notify"], input=json.dumps(event), capture_output=True,
                       text=True, timeout=60, check=False)
    except OSError, subprocess.SubprocessError:
        pass


def _draw(link: str, words: str) -> None:
    """The screen the tick reads: the reply, then the empty input box of an idle session."""
    rule = "─" * 60
    sys.stdout.write(f"\x1b[2J\x1b[H  Remote Control: {link}\n\n● {words}\n\n{rule}\n❯ \n{rule}\n")
    sys.stdout.flush()


def _work(
    settings: dict[str, Any], kind: str, number: str, events: Events, extends: str | None = None
) -> str:
    """What the stand-in does for a worker or a reviewer; its last words. A reviewer of a
    conflict resolution names the passed head the resolution `extends`, as the gate requires."""
    repository = settings["repository"]
    ticket = settings["tickets"].get(number)
    if ticket is None:
        raise Refused(f"pull request {number} is not one of this trial's tickets")
    if kind == "ticket":
        events.add("worker-started", number=int(number))
        state, draft = _gh("api", f"repos/{repository}/pulls/{number}", "--jq",
                           '"\\(.state) \\(.draft)"').split()
        if state != "open" or draft != "true":
            return FINISHED["ticket"]
        time.sleep(settings["worker_seconds"])
        file = Path.cwd() / ticket["path"]
        text = file.read_text() if file.exists() else ""
        made = changed(Ticket(ticket["index"], ticket["path"], ticket["slot"]), text)
        if made != text:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(made)
            git(Path.cwd(), "add", "--", ticket["path"])
            git(Path.cwd(), "commit", "--quiet", "-m", f"feat: load trial ticket {ticket['index']}")
        git(Path.cwd(), "push", "--quiet", "origin", f"HEAD:refs/heads/{ticket['branch']}")
        _gh("pr", "ready", number)
        events.add("ready", number=int(number))
        return FINISHED["ticket"]

    events.add("reviewer-started", number=int(number))
    time.sleep(settings["reviewer_seconds"])
    state, head = _gh("api", f"repos/{repository}/pulls/{number}", "--jq",
                      '"\\(.state) \\(.head.sha)"').split()
    if state != "open":
        return FINISHED["review"]
    began = time.monotonic()
    result = settings["ci_result"]
    while True:
        checks = _gh("api", f"repos/{repository}/commits/{head}/check-runs?per_page=100", "--jq",
                     '.check_runs[] | "\\(.name)\\t\\(.status)\\t\\(.conclusion // "")"')
        found = [line.split("\t") for line in checks.splitlines() if line.startswith(result + "\t")]
        if found and found[-1][1] == "completed":
            if found[-1][2] != "success":
                raise Refused(f"{result} ended {found[-1][2]} on {head[:12]}")
            break
        if time.monotonic() - began >= settings["check_wait_seconds"]:
            raise Refused(
                f"{result} did not finish on {head[:12]} within "
                f"{settings['check_wait_seconds'] / 60:g} minutes"
            )
        time.sleep(settings["poll_seconds"])
    bodies = _gh("api", f"repos/{repository}/pulls/{number}/reviews?per_page=100", "--jq", ".[].body")
    rounds = [int(found) for found in re.findall(r"<!-- workflow-review round=(\d+)", bodies)]
    round_number = max(rounds, default=0) + 1
    _gh(
        "api", "-X", "POST", f"repos/{repository}/pulls/{number}/reviews",
        "-f", f"commit_id={head}", "-f", "event=COMMENT",
        "-f", f"body=<!-- workflow-review round={round_number} result=passed -->\n"
        + (f"<!-- workflow-conflict extends={extends} -->\n" if extends else "")
        + "The load trial's stand-in reviewer: the checks on this head passed.",
    )
    events.add("review-passed", number=int(number), round=round_number)
    done = subprocess.run(
        ["shipline", "merge-when-current", "--handoff", number],
        capture_output=True, text=True, timeout=600, check=False,
    )
    if done.returncode:
        said = [line for line in (done.stderr + done.stdout).splitlines() if line.strip()]
        raise Refused(f"the handoff of {number} was refused: {said[-1] if said else done.returncode}")
    events.add("handed-off", number=int(number))
    return FINISHED["review"]


def model(folder: Path, words: list[str]) -> int:
    settings = read_settings(folder)
    if words[:2] == ["agents", "--json"]:
        print("[]")
        return 0
    if "-p" in words or "--print" in words:
        if "--tools" in words and words[words.index("--tools") + 1 :][:1] == [""]:
            # The tick asks which files a ticket touches; the description names them.
            text = words[-1]
            paths = [ticket["path"] for ticket in settings["tickets"].values() if ticket["path"] in text]
            print("\n".join(dict.fromkeys(paths)) or "files")
            return 0
        sent = '{"type":"tool_use","id":"t1","name":"SendMessage"}'
        print(f'{{"type":"assistant","message":{{"content":[{sent}]}}}}')
        print('{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"t1"}]}}')
        print('{"type":"result","is_error":false,"result":"sent"}')
        return 0
    if "--cloud" in words:
        print("the load trial's stand-in model starts no cloud session", file=sys.stderr)
        return 1
    name = words[words.index("--remote-control") + 1] if "--remote-control" in words else "session"
    token = re.sub(r"[^A-Za-z0-9_-]", "", name)
    link = f"https://claude.ai/code/session_01LoadTrial{token}"
    sentence = words[-1] if words else ""
    print(f"  Remote Control: {link}")
    found = re.match(
        r"(Implement|Fix the failed check of|Review conflict resolution for|Review) pull request "
        r"(\d+)(?: extending passed head ([0-9a-f]{40}))?",
        sentence,
    )
    events = Events(folder)
    if found is None:
        words_said = f"The load trial's stand-in model has no part for: {sentence[:80]}"
        events.add("model-failed", reason=words_said)
    else:
        kind = "review" if found[1].startswith("Review") else "ticket"
        print(f"• Working on pull request {found[2]} (stand-in model, esc to interrupt)", flush=True)
        try:
            words_said = _work(settings, kind, found[2], events, found[3])
        except (Refused, OSError, subprocess.SubprocessError, ValueError) as error:
            words_said = f"Blocked: {error}"
            events.add("model-failed", number=int(found[2]), reason=str(error))
    _draw(link, words_said)
    _hook({"hook_event_name": "Stop", "last_assistant_message": words_said})
    # Idle until the tick stops the session. What is typed in starts a turn, as for Claude, which
    # ends with the same words.
    for typed in sys.stdin:
        _hook({"hook_event_name": "UserPromptSubmit", "prompt": typed.rstrip("\n")})
        _draw(link, words_said)
        _hook({"hook_event_name": "Stop", "last_assistant_message": words_said})
    return 0


def main(argv: list[str]) -> int:
    if argv[:2] == ["model", "--trial"] and len(argv) >= 3:
        return model(Path(argv[2]), argv[3:])
    parser = argparse.ArgumentParser(
        prog="shipline load-trial",
        description="Prove Shipline at a repository's scale on a throwaway repository "
        "(docs/load-trial.md).",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    started = commands.add_parser("run", help="seed the repository, open the tickets, run the ticks, report")
    which = started.add_mutually_exclusive_group(required=True)
    which.add_argument("--repository", help="a throwaway repository as owner/name: empty, or a trial's")
    which.add_argument("--create", metavar="REPOSITORY", help="create this private repository for the trial")
    started.add_argument("--checkout", required=True, help="its local checkout, cloned when missing")
    started.add_argument("--folder", help="where the trial's notes and report go")
    started.add_argument("--tickets", type=int, default=TICKETS)
    started.add_argument("--shared", type=float, default=SHARED,
                         help="the share of tickets that change shared files")
    started.add_argument("--hours", type=float, default=HOURS)
    started.add_argument("--tick-seconds", type=float, default=TICK_SECONDS)
    started.add_argument("--worker-minutes", type=float, default=WORKER_MINUTES)
    started.add_argument("--reviewer-minutes", type=float, default=REVIEWER_MINUTES)
    started.add_argument("--ci-seconds", type=int, default=CI_SECONDS,
                         help="how long the quick CI's test job takes, on a new repository")
    started.add_argument("--open-seconds", type=float, default=OPEN_SECONDS,
                         help="the time between two pull requests opened")
    started.add_argument("--poll-seconds", type=float, default=POLL_SECONDS,
                         help="how often a stand-in reviewer reads the checks")
    started.add_argument("--target-merges-per-hour", type=float)
    again = commands.add_parser("report", help="write the report of a trial folder again")
    again.add_argument("folder")
    again.add_argument("--target-merges-per-hour", type=float)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "report":
            folder = Path(arguments.folder)
            target = arguments.target_merges_per_hour
            if target is None:
                target = read_settings(folder).get("target")
            return report(folder, target)
        return run(arguments)
    except Refused as error:
        print(f"load trial: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
