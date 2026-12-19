"""The tick starts the next draft ticket by itself (AGENTS.md, "For the orchestrator session").

    ticket_starts.py files <main> <N>          the files of ticket N, one path per line
    ticket_starts.py pick <main> <snapshot> [program [codex-running]]
                                               start the next tickets when they may start
    ticket_starts.py machine-holds <main> [program [N]]
                                               why a start on the machine waits now, if it does
    ticket_starts.py confirm-worker-launch <main> <N> [--elsewhere]  save a worker's launch
    ticket_starts.py release-codex-place <main> <N>  release the place of a rerouted pick
    ticket_starts.py worker-launches <main> <results>  record picked workers' launch outcomes
    ticket_starts.py watch-room <main> <pid>  sample room while the tick lives

The files of a ticket are kept in `.local/workflow/files-N` of the main checkout, one path per
line, with their source noted in `files-N.source`:

- `diff <head>`: the pull request has a real diff, and its file list is the answer. No model.
- `heading <body> <head>`: the description names the files under a `Files` heading. No model.
- `description <body> <head>`: one short `claude -p` on Claude Haiku 5.5 read the description
  and answered which files or directories the change will touch.

`<body>` is a digest of the description and `<head>` the head the answer was found on: the
model is asked again only when the description changes, and the diff is looked at again only
when the head moves.

A pick takes the drafts without the label `workflow`, leaving out a cloud worker's (its
`cloud-N` record, or the line `Worker: cloud`) and one only the owner starts (the line
`Start: owner only`), and orders them by priority, then the older ticket. The first that may
start is the one whose files have fewer than `share_limit` running holders each (default 1).
A holder has the label `workflow`, a session, a cloud record or a place in the merge train.
A ready train member without a session or cloud record holds only its hot paths. Hot paths
allow one holder each. Blockers bypass both limits. A start also follows the lines in
`.local/workflow/start-plan`:

    609 after 605     609 waits while 605 is open
    hold 590          590 does not start
    hold all          nothing starts by itself

A line not understood holds every start too, as `hold all` does, until it is written so it is.
A line `After #605` in a ticket's description also holds that ticket while 605 is open.
These dependencies are combined with `after` rules in the start plan.

It starts, by getting the label `workflow` (the next tick's worker start does the rest). Each
start is routed as that worker start will route it (the ticket's recorded program, else the
worker program; Codex's screen check, kept in `route-N` per head and description):

- Codex starts on the machine use free memory and `codex_workers`, leaving
  `codex_review_reserve` places free for reviews. Up to `machine_starts_per_tick` a pick,
  without load or time spacing. Selected workers hold their places until they launch or
  are routed to another program. Each notes the last start, as a local Claude pick does; one
  that goes to local Claude at its launch starts only when local Claude's pacing allows
  (`machine-holds`), after the tick's other starts.
- Local Claude waits until memory and load have been under the ceilings of `session start`
  for 10 minutes, nothing started in the last 5 and the usage window allows starts. One a pick.
- A start that goes to the cloud (`cloud`, or `auto` while the cloud has room) waits for none
  of that but the usage window, and for room in the cloud (`cloud_workers.py`). A pick makes
  up to `cloud_starts_per_tick` of them, within the room left, and notes no last start. It
  marks each in `cloud-pick-N`: until its worker starts it holds its place in the cloud, and if
  that start would go to the machine after all, the tick starts it only when this pacing allows
  (`machine-holds`): Codex uses count and memory, local Claude at most one a tick.

The tickets in order are each looked at once: one the machine holds does not hold a later one
that goes to the cloud. A ticket a pick started holds the later ones by its files and hot paths
as a running one does. What started, and why the next one waits, is noted once per change in
`ticket-starts.pending/` for the wake: `started 7 (priority medium)` for the machine's start,
`started 3 in the cloud: 7 (priority medium), ...` for the cloud's. A wait is told in one
wording for the machine and one per reason for the cloud, so a load that comes and goes is not
told at every tick; the tick prints which. A picked Codex worker is reported on launch, or
with the reason its launch waited.

Under the worker program `auto` (the worker program or the ticket's recorded one) the usage
switch (`usage_switch.py`) takes the usage window's place, and each start is routed as
`cloud_workers.py route` will route it, by both allowances and the ticket's last builder: while
Claude alone is tight only Codex starts, so a ticket with screen work waits for Claude, and with
both tight no `auto` start goes.
"""

from __future__ import annotations

import bisect
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import priority
import tick_snapshot
import workflow_config
from github_budget import Limited, call

# Memory and load under the ceilings this long before an automatic start.
ROOM_SECONDS = 10 * 60
# No automatic start this soon after any start, the tick's or a person's.
QUIET_SECONDS = 5 * 60
# Sample throughout a tick, even while its merge train or model calls are running.
LOOK_SECONDS = 3 * 60
# A longer gap between observations is not known to have had room.
LOOK_GAP_SECONDS = 6 * 60
# Model calls one pick may make: the first pass over many new drafts is spread over ticks.
MODEL_CALLS_PER_PICK = 3
# A description the model gave no path for is asked again only after this, so a few such
# tickets cannot take every call of every pick.
ASK_AGAIN_SECONDS = 30 * 60
MODEL = "claude-haiku-5-5"
MODEL_SECONDS = 90
# A fetch of the tickets' heads, and any other git call; `decide` makes them under its lock,
# which the tick's starts wait for. One fetch that stalls ends the fetches of that pick or call.
FETCH_SECONDS = 15
GIT_SECONDS = 60
# The usage rule the orchestrator kept for its starts (AGENTS.md, the wake's check-in).
USAGE_CEILING = 85
USAGE_RESET_SECONDS = 3600
USAGE_UNREAD = "the 5-hour usage window could not be read"
# What the wake is told while the machine holds the next start, whichever of its rules does.
MACHINE_WAIT = (
    "the machine (a start needs 10 minutes of room, 5 minutes since the last start and the "
    "usage window)"
)
# The wait lines of one pick told at most.
TOLD_WAITS = 8
# The screen checks one pick may make to learn whether a start goes to the cloud; a ticket's
# answer is kept until its head or description changes.
ROUTE_CHECKS_PER_PICK = 12
ROUTE_SECONDS = 60
# The checks of one pick together, under the lock of `decide`: none starts after this long.
ROUTE_PICK_SECONDS = 90
PROGRAMS = ("auto", "claude", "cloud", "codex")
RELEASED_PICK = "released"

CONFIG = workflow_config.current()
LABEL = CONFIG.labels.workflow
CLOUD_MARK = "Worker: cloud"
# Where a pick fetches main, beside the heads of the tickets.
MAIN_REF = "refs/workflow/files/main"
OWNER_MARK = "Start: owner only"
# Any file name of the repository, route folders like `[runId]` and `(group)` among them.
PATH = re.compile(r"[^\s`'\"<>|*?:/-][^\s`'\"<>|*?:]*")
FILES_HEADING = re.compile(r"^#{1,6}[ \t]+Files[ \t]*:?[ \t]*$", re.IGNORECASE)
ANY_HEADING = re.compile(r"^#{1,6}[ \t]")
DESCRIPTION_AFTER = re.compile(r"After #([0-9]+)")
PLAN_AFTER = re.compile(r"([0-9]+)[ \t]+after[ \t]+([0-9]+)")
PLAN_HOLD = re.compile(r"hold[ \t]+([0-9]+|all)")

PROMPT = (
    "You read the description of a code change in one repository and name the files or "
    "directories the change will touch. Answer with paths relative to the repository root, "
    "one per line, and nothing else: no bullets, no quotes, no comments. Name a directory "
    "when the change spreads over several files in it. Use only paths that exist or would be "
    "created beside the directories listed."
)

here = Path(__file__).resolve().parent


def now() -> int:
    return int(os.environ.get("WORKFLOW_NOW") or time.time())


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def clean_path(text: str) -> str | None:
    """A path as a ticket or the model writes it, or None when it is not one."""
    text = re.sub(r"^\s*(?:[-*+]|[0-9]+[.)])\s+", "", text).strip().strip("`'\"").strip()
    text = re.sub(r"(/\*\*?)+$", "", text).rstrip("/").removeprefix("./")
    # A line number after a file names the file.
    text = re.sub(r":[0-9]+(?:-[0-9]+)?$", "", text)
    if not text or not PATH.fullmatch(text) or ".." in text.split("/"):
        return None
    return text


def overlap(first: str, second: str) -> str | None:
    """The shared part when one path is the other or holds it, the more precise of the two."""
    # `.` is the whole repository, and holds every path.
    if first == ".":
        return second
    if second == ".":
        return first
    if first == second or first.startswith(second + "/"):
        return first
    if second.startswith(first + "/"):
        return second
    return None


def has_line(body: str, mark: str) -> bool:
    return any(line.strip() == mark for line in body.splitlines())


def heading_files(body: str) -> list[str]:
    """The paths under a `Files` heading: backticked ones, or the first word of each item."""
    paths: list[str] = []
    inside = False
    for line in body.splitlines():
        line = line.strip()
        if FILES_HEADING.match(line):
            inside = True
            continue
        if inside and ANY_HEADING.match(line):
            break
        if not inside or not line or DESCRIPTION_AFTER.fullmatch(line):
            continue
        quoted = re.findall(r"`([^`]+)`", line)
        words = quoted or [re.sub(r"^\s*(?:[-*+]|[0-9]+[.)])\s+", "", line).split()[0]]
        paths += [path for word in words if (path := clean_path(word))]
    return list(dict.fromkeys(paths))


def model_files(body: str, main: Path) -> list[str] | None:
    """Ask the model once; None when it gave no path."""
    try:
        folders = git(main, "ls-tree", "-r", "-d", "--name-only", "HEAD")
    except OSError:
        return None
    question = (
        f"The directories of the repository:\n{folders}\n\n"
        f"The description of the change, between the lines of dashes:\n----------\n{body}\n"
        "----------"
    )
    state = Path.home() / ".local" / "state" / "workflow"
    state.mkdir(parents=True, exist_ok=True)
    try:
        done = subprocess.run(
            [
                "claude",
                "-p",
                "--model",
                MODEL,
                "--setting-sources",
                "",
                "--tools",
                "",
                "--system-prompt",
                PROMPT,
                question,
            ],
            cwd=state,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=MODEL_SECONDS,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if done.returncode != 0:
        return None
    paths = [path for line in done.stdout.splitlines() if (path := clean_path(line))]
    return list(dict.fromkeys(paths)) or None


def git(main: Path, *arguments: str, timeout: float = GIT_SECONDS) -> str:
    try:
        done = subprocess.run(
            ["git", "-C", str(main), *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise Stalled(f"git {arguments[0]} gave no answer in {timeout:.0f} s") from None
    if done.returncode != 0:
        raise OSError(f"git {arguments[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


class Stalled(OSError):
    """A git call ran out of its time: the network, most likely, gave no answer."""


@dataclass
class Files:
    """Finds and keeps the files of tickets for one pick, with its share of model calls."""

    main: Path
    model_calls: int = MODEL_CALLS_PER_PICK
    # The tickets the model was asked about in this pick, answered or not.
    asked: set[str] = field(default_factory=set)
    # A fetch ran out of its time: no other is tried, and the heads not fetched stay unknown.
    stalled: bool = False
    # The files of main, sorted, once read.
    files_of_main: list[str] | None = None

    @property
    def notes(self) -> Path:
        return self.main / CONFIG.state_folder

    def kept(self, number: str) -> tuple[list[str], list[str]] | None:
        """The saved paths and the words of their source."""
        try:
            paths = (self.notes / f"files-{number}").read_text().splitlines()
            source = (self.notes / f"files-{number}.source").read_text().split()
        except OSError:
            return None
        return (paths, source) if paths and source else None

    def keep(self, number: str, paths: list[str], *source: str) -> list[str]:
        for name, text in (
            (f"files-{number}", "\n".join(paths)),
            (f"files-{number}.source", " ".join(source)),
        ):
            temporary = self.notes / f".{name}.new"
            temporary.write_text(text + "\n")
            temporary.replace(self.notes / name)
        return paths

    def fetch(self, pulls: list[dict[str, Any]]) -> set[str]:
        """Fetch the heads not yet looked at, with main, in one call. The numbers fetched."""
        wanted = []
        for pull in pulls:
            kept = self.kept(str(pull["number"]))
            if kept is None or kept[1][-1] != pull["headRefOid"]:
                wanted.append(pull)
        if not wanted or self.stalled:
            return set()
        main = f"+refs/heads/main:{MAIN_REF}"
        specs = {
            str(
                pull["number"]
            ): f"+refs/heads/{pull['headRefName']}:refs/workflow/files/{pull['number']}"
            for pull in wanted
        }
        try:
            git(
                self.main,
                "fetch",
                "--quiet",
                "--no-write-fetch-head",
                "origin",
                main,
                *specs.values(),
                timeout=FETCH_SECONDS,
            )
            return set(specs)
        except Stalled as error:
            self.stalled = True
            print(f"cannot fetch the heads of tickets: {error}", file=sys.stderr)
            return set()
        except OSError as error:
            print(f"cannot fetch the heads of tickets together: {error}", file=sys.stderr)
        # One branch gone, as after a rename, fails the whole fetch: the others are fetched alone.
        fetched = set()
        for number, spec in specs.items():
            try:
                git(
                    self.main,
                    "fetch",
                    "--quiet",
                    "--no-write-fetch-head",
                    "origin",
                    main,
                    spec,
                    timeout=FETCH_SECONDS,
                )
                fetched.add(number)
            except Stalled as error:
                self.stalled = True
                print(f"cannot fetch the head of {number}: {error}", file=sys.stderr)
                break
            except OSError as error:
                print(f"cannot fetch the head of {number}: {error}", file=sys.stderr)
        return fetched

    def diff(self, number: str) -> list[str]:
        """The files the diff names, as git names them: every one is a file of the repository."""
        ref = f"refs/workflow/files/{number}"
        base = git(self.main, "merge-base", MAIN_REF, ref)
        listed = git(self.main, "diff", "--name-only", "--no-renames", "-z", base, ref)
        return [path for path in listed.split("\0") if path and "\n" not in path]

    def of(self, pull: dict[str, Any], fetched: set[str]) -> list[str] | None:
        """The files of one pull request, or None when they are not known yet."""
        number, head = str(pull["number"]), pull["headRefOid"]
        body = pull.get("body") or ""
        kept = self.kept(number)
        if kept and kept[1][-1] == head:
            kind = kept[1][0]
            if kind == "diff" or (
                kept[1][1] == digest(body)
                # Older heading records may have read an After line as a file.
                and (kind != "heading" or kept[0] == heading_files(body))
            ):
                return kept[0]
        if number in fetched:
            try:
                if paths := self.diff(number):
                    return self.keep(number, paths, "diff", head)
            except OSError as error:
                # Fetched because the head moved: an answer kept for an older head may miss
                # what the new one changes.
                print(f"cannot read the diff of {number}: {error}", file=sys.stderr)
                return None
            seen = head
        elif kept and kept[1][-1] == head:
            # Only the description changed: the diff at this head is known to be empty.
            seen = head
        else:
            # The head could not be fetched: what it changes is not known until it is. An answer
            # kept for an older head, or one read from the description, may miss a file it
            # shares with a draft.
            return None
        if paths := heading_files(body):
            return self.keep(number, paths, "heading", digest(body), seen)
        if kept and kept[1][0] == "description" and kept[1][1] == digest(body):
            return self.keep(number, kept[0], "description", digest(body), seen)
        if self.model_calls <= 0 or number in self.asked or self.asked_lately(number, body):
            return None
        self.model_calls -= 1
        self.asked.add(number)
        failed = self.notes / f"files-{number}.asked"
        if paths := model_files(body, self.main):
            failed.unlink(missing_ok=True)
            return self.keep(number, paths, "description", digest(body), seen)
        failed.write_text(f"{digest(body)} {now()}\n")
        return None

    def hot(self, paths: list[str], known: list[str]) -> set[str]:
        """A folder matches by the files of main and other tickets' paths inside it."""
        if not CONFIG.hot_paths:
            return set()
        if self.files_of_main is None:
            try:
                listed = git(self.main, "ls-tree", "-r", "-z", "--name-only", MAIN_REF)
            except OSError:
                listed = git(self.main, "ls-tree", "-r", "-z", "--name-only", "HEAD")
            self.files_of_main = sorted(filter(None, listed.split("\0")))
        found: set[str] = set()
        for path in paths:
            found.update(CONFIG.hot_paths_of(path))
            for files in (self.files_of_main, known):
                if path != ".":
                    start = bisect.bisect_left(files, path + "/")
                    files = files[start : bisect.bisect_left(files, path + "0", start)]
                for file in files:
                    found.update(CONFIG.hot_paths_of(file))
        return found

    def asked_lately(self, number: str, body: str) -> bool:
        """Whether the model gave no path for this description in the last half hour."""
        try:
            asked, at = (self.notes / f"files-{number}.asked").read_text().split()
            return asked == digest(body) and now() - int(at) < ASK_AGAIN_SECONDS
        except OSError, ValueError:
            return False


def read_plan(path: Path) -> tuple[bool, set[str], dict[str, set[str]], list[str]]:
    """`hold all`, the held tickets, what each ticket waits for, and the lines not understood."""
    held_all, held, after, unclear = False, set(), {}, []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if found := PLAN_HOLD.fullmatch(line):
            if found[1] == "all":
                held_all = True
            else:
                held.add(found[1])
        elif found := PLAN_AFTER.fullmatch(line):
            after.setdefault(found[1], set()).add(found[2])
        else:
            unclear.append(line)
    return held_all, held, after, unclear


def labels_of(pull: dict[str, Any]) -> set[str]:
    return {label.get("name") for label in pull.get("labels") or []}


def running_numbers(kinds: str = "ticket|audit|review|codex", *, live: bool = False) -> set[str]:
    env = os.environ.copy()
    if live:
        env.pop("WORKFLOW_SESSION_SNAPSHOT", None)
    done = subprocess.run(
        ["bash", str(here / "session"), "list"],
        capture_output=True,
        text=True,
        check=False,
        timeout=GIT_SECONDS,
        env=env,
    )
    return set(re.findall(rf"^(?:{kinds})-([0-9]+)\s", done.stdout, re.M))


def train_numbers(notes: Path) -> set[str]:
    try:
        train = json.loads((notes / "merge-train.json").read_text())
    except OSError, ValueError:
        return set()
    return (
        {str(number) for number in train.get("waiting", [])} if isinstance(train, dict) else set()
    )


def observe_room(notes: Path) -> tuple[int, int] | None:
    """One resource observation, serialized with the sampler and the pick's other looks."""
    descriptor = os.open(notes / "room.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = notes / "room"
        try:
            room = subprocess.run(
                ["bash", str(here / "session"), "room"],
                capture_output=True,
                text=True,
                check=False,
                timeout=GIT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError):
            record.unlink(missing_ok=True)
            raise
        moment = now()
        if room.returncode != 0:
            record.unlink(missing_ok=True)
            return None
        try:
            since, looked = (int(word) for word in record.read_text().split())
        except OSError, ValueError:
            since = looked = moment
        if not since <= looked <= moment or moment - looked > LOOK_GAP_SECONDS:
            since = moment
        # A stopped sampler leaves either its last complete observation or the previous one.
        with tempfile.NamedTemporaryFile(mode="w", dir=notes, prefix=".room-", delete=False) as out:
            temporary = Path(out.name)
            try:
                out.write(f"{since} {moment}\n")
                out.close()
                temporary.replace(record)
            finally:
                temporary.unlink(missing_ok=True)
        return since, moment


def watch_room(notes: Path, parent: int) -> None:
    """Observe every three minutes until the tick exits, including a stalled merge train."""
    while os.getppid() == parent:
        try:
            observe_room(notes)
        except subprocess.TimeoutExpired:
            # The failed observation cleared the history; later looks can start it anew.
            print("ticket start: room observation timed out; will retry", file=sys.stderr)
        time.sleep(LOOK_SECONDS)


# The last start of any installation on this machine, which `session` and the pick note beside
# their own.
MACHINE_LAST_START = Path.home() / ".local/state/workflow/last-start"


def last_start(notes: Path) -> int:
    """When a session last started: on this repository, or on any other the machine serves."""
    moments = [0]
    paths = [notes / "last-start", MACHINE_LAST_START]
    if os.environ.get("SHIPLINE_SHADOW") and (snapshot := os.environ.get("WORKFLOW_SESSION_SNAPSHOT")):
        # A shadow tick's own starts, as `session start` would have noted them.
        paths.append(Path(snapshot + ".last-start"))
    for path in paths:
        try:
            moments.append(int(path.read_text().split()[0]))
        except OSError, ValueError, IndexError:
            pass
    return max(moments)


def note_pick_start(notes: Path) -> None:
    """Note a pick's machine start as the last start, here and for the machine at once: its
    worker starts only at the next tick, and another repository's pick in between holds by it as
    this repository's next pick does."""
    moment = now()
    (notes / "last-start").write_text(f"{moment}\n")
    MACHINE_LAST_START.parent.mkdir(parents=True, exist_ok=True)
    MACHINE_LAST_START.write_text(f"{moment} {CONFIG.repository}\n")


def machine_wait(notes: Path, usage: bool = True) -> str | None:
    """Why the machine holds a start now, or None. Keep the pick's own resource checks too.
    Without `usage` the usage window is left to the caller."""
    observed = observe_room(notes)
    if observed is None:
        return "memory or load is over the ceilings"
    since, moment = observed
    if moment - since < ROOM_SECONDS:
        return "memory and load have been under the ceilings for less than 10 minutes"
    last = last_start(notes)
    if moment - last < QUIET_SECONDS:
        return "a session started in the last 5 minutes"
    return usage_wait(moment) if usage else None


BOTH_TIGHT = "Claude and Codex are both tight"


SCREEN_WAITS = "its screen work waits for Claude, whose usage is tight"
CODEX_FULL = "no room for Codex on the machine"


def usage_wait(moment: int) -> str | None:
    """Why the 5-hour usage window holds a start now, or None. `decide` asks it too."""
    usage = subprocess.run(
        ["bash", str(here / "usage")],
        capture_output=True,
        text=True,
        check=False,
        timeout=GIT_SECONDS,
    )
    for line in usage.stdout.splitlines():
        words = line.split()
        if len(words) == 4 and words[3] == "not_started":
            words.pop()
        if not (
            len(words) == 3 and words[0] == "five_hour"
            and all(word.isdigit() for word in words[1:])
        ):
            continue
        if (
            int(words[1]) > USAGE_CEILING
            and (int(words[2]) - moment > USAGE_RESET_SECONDS)
        ):
            return f"the 5-hour usage window is {words[1]}% used"
        return None
    return USAGE_UNREAD


def write_hold_note(path: Path, value: dict[str, Any]) -> None:
    write_private_note(path, json.dumps(value) + "\n")


def write_private_note(path: Path, contents: str) -> None:
    """Publish a private, complete record, as the room sampler does."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, prefix=".usage-hold-", delete=False
    ) as out:
        temporary = Path(out.name)
        try:
            out.write(contents)
            out.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def note_usage_hold(notes: Path, moment: int, waiting: int) -> None:
    """A stretch counts only while a ticket could start but for unread usage."""
    record = notes / "ticket-starts-usage.json"
    try:
        held = json.loads(record.read_text())
        if not (
            isinstance(held, dict) and type(held.get("since")) is int
            and 0 <= held["since"] <= moment
            and type(held.get("told")) is bool and type(held.get("phone")) is bool
        ):
            held = None
    except OSError, ValueError:
        held = None
    if held is None:
        held = {"since": moment, "told": False, "phone": False}

    def event(kind: str, phase: int, line: str) -> None:
        name = f"{held['since']}-{phase}.json"
        pending = notes / f"ticket-starts-{kind}.pending" / name
        sent = notes / f"ticket-starts-{kind}.sent" / name
        # If a pick stopped after publishing but before recording its flags, keep the
        # original event or its receipt rather than telling the same stretch twice.
        if not pending.exists() and not sent.exists():
            write_hold_note(pending, {"line": line, "at": moment})

    if not waiting:
        # Publication can precede an interrupted flag save. Its receipt still means
        # this stretch raised an alert, whether delivery is pending or complete.
        alert = f"{held['since']}-0.json"
        if held["told"] or any(
            (notes / f"ticket-starts-alert.{state}" / alert).exists()
            for state in ("pending", "sent")
        ):
            event("alert", 2, "starts resumed")
        record.unlink(missing_ok=True)
        return
    age = moment - held["since"]
    line = f"starts held: usage unread for {age // 3600} h, {waiting} tickets waiting"
    if age > 3600 and not held["told"]:
        event("alert", 0, line)
        held["told"] = True
    if age >= 2 * 3600 and not held["phone"]:
        event("phone", 1, line)
        held["phone"] = True
    write_hold_note(record, held)


def tell(
    notes: Path, lines: dict[str, str], started: list[str], status_name: str = "start-status.json"
) -> None:
    """Note for the wake each wait that changed, and the starts."""
    status = notes / status_name
    try:
        told = json.loads(status.read_text())
    except OSError, ValueError:
        told = {}
    changed = started + [line for key, line in lines.items() if told.get(key) != line]
    if changed:
        pending = notes / "ticket-starts.pending"
        pending.mkdir(exist_ok=True)
        event = pending / f"{now()}-{os.getpid()}.json"
        temporary = pending / f".{event.name}"
        temporary.write_text(json.dumps({"lines": changed}) + "\n")
        temporary.replace(event)
    temporary = notes / f".{status_name}.new"
    temporary.write_text(json.dumps(lines) + "\n")
    temporary.replace(status)
    log_starts(changed)


def log_starts(lines: list[str]) -> None:
    log = CONFIG.log_folder / "wake.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as file:
        for line in lines:
            file.write(f"{now()} ticket start: {line}\n")


@contextmanager
def start_lock(path: Path) -> Iterator[bool]:
    """Try a session start lock without holding up unrelated tickets."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def machine_pick_lock(notes: Path, number: str) -> AbstractContextManager[bool]:
    """Use the session's start lock before changing its reservation."""
    return start_lock(notes / f"start-{number}.lock")


def launch_origin(mark: Path) -> Path:
    """The note a start other than the tick leaves just before it launches a picked worker."""
    return mark.with_name(f"launch-elsewhere-{mark.name.rpartition('-')[2]}")


def confirm_worker_launch(mark: Path, number: str, contents: str, elsewhere: bool = False) -> str:
    started = f"started {number}"
    header, _, priority_name = contents.partition("\n")
    if header == RELEASED_PICK:
        contents = priority_name
    confirmed = contents.startswith("{")
    if contents in priority.PRIORITIES:
        line = f"{started} (priority {contents})"
    elif confirmed:
        line, = json.loads(contents)["lines"]
    else:
        line = ""
    # A confirmed launch already names its starter; a later check cannot change it.
    if elsewhere and not confirmed and (not line or line.startswith(started + " ")):
        line = f"{number} started elsewhere{line.removeprefix(started)}"
        confirmed = False
    if line and not confirmed:
        if not contents and mark.name == f"machine-pick-{number}":
            # Replacing an empty legacy mark must still hide its old selection notice.
            mark.with_name(f"retired-{mark.name}").touch(mode=0o600)
        write_hold_note(mark, {"lines": [line]})
    return line


def publish_worker_launch(
    notes: Path, mark: Path, number: str, contents: str, elsewhere: bool = False,
) -> None:
    line = confirm_worker_launch(mark, number, contents, elsewhere)
    launch_origin(mark).unlink(missing_ok=True)
    if not line:
        mark.unlink(missing_ok=True)
        return
    pending = notes / "ticket-starts.pending"
    pending.mkdir(exist_ok=True)
    if mark.name == f"cloud-pick-{number}":
        mark.with_name(f"retired-{mark.name}").touch(mode=0o600)
    # Queue the notice and retire the reservation in a single rename.
    mark.replace(pending / f"{now()}-{os.getpid()}-start-{number}.json")
    log_starts([line])


def worker_launches(notes: Path, results: Path) -> None:
    """Report worker launches, competing starts and changed admission waits."""
    try:
        entries = results.read_text().splitlines()
    except FileNotFoundError:
        entries = []
    outcomes: dict[str, tuple[str, str]] = {}
    for entry in entries:
        fields = entry.split("\t", 2)
        if len(fields) == 3 and re.fullmatch(r"[0-9]+", fields[0]):
            number, outcome, reason = fields
            outcomes[number] = outcome, reason
    marks = sorted(notes.glob("machine-pick-*")) + sorted(notes.glob("cloud-pick-*"))
    # Recover a live launch or a confirmed notice left at its original path by a failed rename.
    running = running_numbers("ticket") if marks else set()
    for mark in marks:
        kind = re.fullmatch(r"(machine|cloud)-pick-([0-9]+)", mark.name)
        if not kind:
            continue
        source, number = kind.groups()
        with machine_pick_lock(notes, number) as available:
            if not available:
                continue
            try:
                contents = mark.read_text().strip()
            except FileNotFoundError:
                continue
            outcome, _ = outcomes.get(number, ("", ""))
            if not contents.startswith("{"):
                if outcome != "started" and (
                    (number not in running and outcome != "elsewhere")
                    or number not in running_numbers("ticket", live=True)
                ):
                    continue  # The native session may have ended before we obtained the lock.
                # A live worker this tick did not launch, whose start ended before its launch
                # record, was launched by the start that noted itself before launching.
                if outcome != "started" and launch_origin(mark).is_file():
                    outcome = "elsewhere"
                if source == "cloud" and not outcome.startswith("elsewhere"):
                    continue  # Only another start adds a machine launch to a cloud pick.
            publish_worker_launch(notes, mark, number, contents, outcome.startswith("elsewhere"))
            outcomes.pop(number, None)
    lines: dict[str, str] = {}
    completed: set[str] = set()
    review_starts: set[str] = set()
    for number, (outcome, reason) in outcomes.items():
        if outcome == "wait":
            lines[number] = f"{number} waits: the machine ({reason})"
        elif outcome == "elsewhere-pending":
            lines[number] = f"{number} started elsewhere (start in progress)"
        elif outcome == "elsewhere":
            lines[number] = f"{number} started elsewhere"
        elif outcome == "worker-started":
            completed.add(number)
        elif outcome == "review-started":
            review_starts.add(number)
    # A successful tick start clears any older admission wait that wake has yet to deliver.
    started = []
    if review_starts:
        # Review dispatch can succeed without a launch, for instance on a held round.
        completed.update(review_starts & running_numbers("review", live=True))
    if completed:
        started = [f"started {number}" for number in sorted(completed & pending_machine_waits(notes), key=int)]
    status = "machine-launch-status.json"
    if lines or started:
        tell(notes, lines, started, status)
    else:
        (notes / status).unlink(missing_ok=True)


def pending_machine_waits(notes: Path) -> set[str]:
    waiting = set()
    for event in (notes / "ticket-starts.pending").glob("*.json"):
        if event.name.startswith("."):
            continue
        try:
            lines = json.loads(event.read_text())["lines"]
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if not isinstance(lines, list):
            continue
        for line in lines:
            if isinstance(line, str) and (wait := re.match(r"^([0-9]+) waits: the machine \(", line)):
                waiting.add(wait[1])
    return waiting


def add_label(number: str) -> bool:
    done = call(
        "tick",
        "api",
        "-X",
        "POST",
        f"{CONFIG.api}/issues/{number}/labels",
        "-f",
        f"labels[]={LABEL}",
    )
    return done.returncode == 0


def order(pull: dict[str, Any]) -> tuple[int, int]:
    """Where a ticket stands among the waiting: by priority, then the older ticket."""
    return (priority.rank(priority.of(pull.get("labels"))), pull["number"])


@dataclass
class Queue:
    """The drafts that wait for their start and the tickets that run, as one pick sees them."""

    main: Path
    open_pulls: dict[str, dict[str, Any]]
    held_all: bool
    held: set[str]
    after: dict[str, set[str]]
    unclear: list[str]
    busy: dict[str, dict[str, Any]]
    candidates: list[dict[str, Any]]
    # The train members that do not run: each still holds its hot paths, its squash is to come.
    waiting: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The tickets with a session on the machine.
    sessions: set[str] = field(default_factory=set)
    files: Files = field(init=False)
    fetched: set[str] = field(default_factory=set)
    busy_files: dict[str, list[str] | None] = field(default_factory=dict)
    waiting_files: dict[str, list[str] | None] = field(default_factory=dict)

    @classmethod
    def read(cls, main: Path, open_pulls: dict[str, dict[str, Any]]) -> Queue:
        notes = main / CONFIG.state_folder
        held_all, held, after, unclear = read_plan(notes / "start-plan")
        sessions = running_numbers(live=True)
        cloud = {path.name.removeprefix("cloud-") for path in notes.glob("cloud-[0-9]*")}
        train = train_numbers(notes)
        working = sessions | cloud | train
        busy = {
            number: pull
            for number, pull in open_pulls.items()
            if (LABEL in labels_of(pull) or number in working)
            and not (
                number in train
                and not pull.get("isDraft")
                and number not in sessions
                and number not in cloud
            )
        }
        candidates = sorted(
            (
                pull
                for number, pull in open_pulls.items()
                if pull.get("isDraft")
                and number not in busy
                and not has_line(pull.get("body") or "", CLOUD_MARK)
                and not has_line(pull.get("body") or "", OWNER_MARK)
            ),
            key=order,
        )
        waiting = {
            number: pull
            for number, pull in open_pulls.items()
            if CONFIG.hot_paths and number in train and number not in busy
        }
        return cls(
            main, open_pulls, held_all, held, after, unclear, busy, candidates, waiting, sessions
        )

    def __post_init__(self) -> None:
        self.files = Files(self.main)

    @property
    def codex_running(self) -> int:
        """The running Codex workers and reviews, counting each pair only once."""
        return self._codex_sessions(("ticket", "review"))

    @property
    def codex_workers_running(self) -> int:
        """The running Codex workers, as `session` counts them against selected workers."""
        return self._codex_sessions(("ticket",))

    def _codex_sessions(self, kinds: tuple[str, ...]) -> int:
        virtual: dict[str, str] = {}
        if os.environ.get("SHIPLINE_SHADOW") and (snapshot := os.environ.get("WORKFLOW_SESSION_SNAPSHOT")):
            try:
                for line in Path(snapshot + ".shadow-starts").read_text().splitlines():
                    name, _, program = line.partition(" ")
                    if re.fullmatch(r"(?:ticket|review|cloud)-[0-9]+", name):
                        kind, number = name.rsplit("-", 1)
                        if kind in kinds or kind == "cloud":
                            virtual[number] = program
            except FileNotFoundError:
                pass
        return sum(
            virtual[number] == "codex" if number in virtual else any(
                (self.main / ".claude/worktrees" / f"ticket-{number}" / CONFIG.state_folder
                 / f"{kind}-{number}.codex").exists()
                for kind in kinds
            )
            for number in self.sessions
        )

    def started(self, pull: dict[str, Any], found: list[str] | None) -> None:
        """A ticket this pick started runs now: the drafts after it are held by its files."""
        number = str(pull["number"])
        self.busy[number] = pull
        self.busy_files[number] = found

    def look(self, *more: dict[str, Any]) -> None:
        """Fetch the heads of the running tickets, the waiting ones and `more`, and find the
        files of the running ones and of the train members that hold hot paths."""
        self.fetched |= self.files.fetch(
            list(self.busy.values()) + list(self.waiting.values()) + self.candidates + list(more)
        )
        self.busy_files = {
            number: self.files.of(pull, self.fetched) for number, pull in sorted(self.busy.items())
        }
        self.waiting_files = {
            number: self.files.of(pull, self.fetched)
            for number, pull in sorted(self.waiting.items())
        }

    def files_of(self, pull: dict[str, Any]) -> list[str] | None:
        if str(pull["number"]) not in self.fetched:
            self.fetched |= self.files.fetch([pull])
        return self.files.of(pull, self.fetched)

    @property
    def unknown(self) -> list[str]:
        return sorted(
            (number for number, found in self.busy_files.items() if found is None), key=int
        )

    @property
    def unseen(self) -> list[str]:
        return sorted(
            (number for number, found in self.waiting_files.items() if found is None), key=int
        )

    def hot_reason(self, found: list[str]) -> str | None:
        holding = {**self.busy_files, **self.waiting_files}
        known = {path for paths in holding.values() for path in paths or []}
        known.update(found)
        paths = sorted(known)
        mine = self.files.hot(found, paths)
        if not mine:
            return None
        if unseen := self.unseen:
            return f"the files of {', '.join(unseen)} are not known yet"
        holders: dict[str, list[str]] = {}
        for other in sorted(holding, key=int):
            matches = self.files.hot(holding[other] or [], paths) & mine
            for hot in CONFIG.hot_paths:
                if hot in matches:
                    holders.setdefault(hot, []).append(other)
        if holders:
            hot, numbers = next(iter(holders.items()))
            return f"hot path {hot} with {', '.join(numbers)}"
        return None

    def files_at_limit(self, found: list[str]) -> dict[str, list[str]]:
        """Shared paths at capacity, with each running holder counted once per path."""
        shared: dict[str, set[str]] = {}
        for other, theirs in self.busy_files.items():
            for mine in found:
                for their in theirs or []:
                    if both := overlap(mine, their):
                        shared.setdefault(both, set()).add(other)

        full: dict[str, list[str]] = {}
        for path, direct in shared.items():
            holders = direct.copy()
            holders.update(shared.get(".", ()))
            # A folder's holders count on every path inside it. Sibling paths stay separate.
            parent = path
            while "/" in parent:
                parent = parent.rsplit("/", 1)[0]
                holders.update(shared.get(parent, ()))
            if len(holders) >= CONFIG.share_limit:
                full[path] = sorted(holders, key=int)
        return full

    def reason(self, pull: dict[str, Any], found: list[str] | None) -> str | None:
        """Why this draft does not start now, by the plan and the files; None when it may."""
        number = str(pull["number"])
        if number in self.held:
            return f"hold {number} in start-plan"
        planned = self.after.get(number, set()) & self.open_pulls.keys()
        described = {
            match[1].lstrip("0")
            for line in (pull.get("body") or "").splitlines()
            if (match := DESCRIPTION_AFTER.fullmatch(line.strip()))
        } & self.open_pulls.keys()
        if waits := sorted(planned | described, key=int):
            sources = "start-plan" if planned else "description"
            if planned and described:
                sources += " and description"
            return f"{number} after {', '.join(waits)} in {sources}"
        if pull.get("baseRefName") != "main":
            base = pull.get("baseRefName")
            branches = {other.get("headRefName"): n for n, other in self.open_pulls.items()}
            return f"built on {branches.get(base, base)}, not on main"
        if found is None:
            return "its files are not known yet"
        if priority.of(pull.get("labels")) == "blocker":
            return None
        if unknown := self.unknown:
            return f"the files of {', '.join(unknown)} are not known yet"
        if CONFIG.hot_paths and (reason := self.hot_reason(found)):
            return reason
        if full := self.files_at_limit(found):
            path, holders = next(iter(full.items()))
            return f"shares {path} with {', '.join(holders)}"
        return None


def cloud_room(notes: Path, pulls: dict[str, dict[str, Any]]) -> tuple[int, int, int]:
    """The free places in the cloud, the sessions in flight and the ceiling, by this
    installation's records (`cloud_workers.py`)."""
    import cloud_workers

    state = cloud_workers._ceiling_state(notes)
    flying = cloud_workers._flights_now(notes, pulls)
    free = cloud_workers.room(state, flying, CONFIG.cloud_sessions)
    return free, flying, cloud_workers.room(state, 0, CONFIG.cloud_sessions)


def pending_cloud_starts(
    notes: Path, pulls: dict[str, dict[str, Any]], sessions: set[str]
) -> int:
    """The cloud starts of earlier picks whose workers have not started: a labelled open draft
    with its `cloud-pick-N` mark and no session or cloud record. A mark that is no longer one
    is removed."""
    pending = 0
    for mark in notes.glob("cloud-pick-*"):
        number = mark.name.removeprefix("cloud-pick-")
        if not re.fullmatch(r"[0-9]+", number):
            mark.unlink(missing_ok=True)
            continue
        pull = pulls.get(number)
        waiting = (
            pull is not None
            and pull.get("isDraft")
            and LABEL in labels_of(pull)
            and number not in sessions
            and not (notes / f"cloud-{number}").exists()
        )
        with machine_pick_lock(notes, number) as available:
            if not available:
                pending += int(bool(waiting))
                continue
            try:
                if mark.read_text().startswith("{"):
                    continue  # Publication still owes this manual start's check-in.
            except FileNotFoundError:
                continue
            if waiting:
                pending += 1
            else:
                launch_origin(mark).unlink(missing_ok=True)
                mark.unlink(missing_ok=True)
    return pending


def retire_machine_pick(mark: Path) -> None:
    """Keep a cutoff for older notices that reported an empty reservation as a start."""
    launch_origin(mark).unlink(missing_ok=True)
    try:
        if mark.stat().st_size:
            mark.unlink()
        else:
            mark.touch()
            mark.replace(mark.with_name(f"retired-{mark.name}"))
    except FileNotFoundError:
        pass


def release_codex_place(notes: Path, number: str) -> None:
    """Keep the pick's launch notice but give up the place when the tick routes it away."""
    mark = notes / f"machine-pick-{number}"
    with machine_pick_lock(notes, number) as available:
        if not available:
            return
        try:
            contents = mark.read_text()
        except FileNotFoundError:
            return
        if contents.startswith(("{", RELEASED_PICK + "\n")):
            return
        if not contents:
            # A legacy empty pick may already have an undelivered selection notice.
            mark.with_name(f"retired-{mark.name}").touch(mode=0o600)
        write_private_note(mark, RELEASED_PICK + "\n" + contents)


def pending_machine_starts(
    notes: Path, pulls: dict[str, dict[str, Any]], sessions: set[str]
) -> int:
    """Count Codex places selected before their sessions launch, as for cloud picks."""
    pending = 0
    for mark in notes.glob("machine-pick-*"):
        number = mark.name.removeprefix("machine-pick-")
        if not number.isdigit() or number in sessions:
            continue
        pull = pulls.get(number)
        waiting = (
            pull is not None and pull.get("isDraft")
            and LABEL in labels_of(pull)
            and not (notes / f"cloud-{number}").exists()
        )
        with machine_pick_lock(notes, number) as available:
            try:
                contents = mark.read_text()
            except FileNotFoundError:
                continue
            if contents.startswith("{"):
                continue  # Only publication retires the worker's launch notice.
            if waiting:
                if not contents.startswith(RELEASED_PICK + "\n") and recorded_program(notes, number) not in (
                    "claude", "cloud"
                ):
                    pending += 1
            elif available:
                retire_machine_pick(mark)
    return pending


def codex_count_wait(count: int) -> str | None:
    """Worker starts leave the configured review places free, even before launch."""
    if count >= CONFIG.codex_workers:
        return f"Codex count full ({count}/{CONFIG.codex_workers})"
    if count >= CONFIG.codex_workers - CONFIG.codex_review_reserve:
        return f"Codex review reserve ({CONFIG.codex_review_reserve} places of {CONFIG.codex_workers})"
    return None


def codex_wait(count: int, number: str = "") -> str | None:
    command = ["bash", str(here / "session"), "room", "codex"]
    if number:
        command.extend(("--worker", number))
    room = subprocess.run(
        command,
        capture_output=True, text=True, check=False, timeout=GIT_SECONDS,
    )
    if room.returncode:
        return room.stdout.strip() or "Codex room could not be read"
    # The caller may have counted starts that the room probe cannot yet see.
    return codex_count_wait(count)


def recorded_program(notes: Path, number: str) -> str | None:
    """The program the orchestrator recorded for the ticket, as the tick reads it, or None."""
    try:
        word = (notes / f"worker-program-{number}").read_text().strip()
    except OSError, UnicodeDecodeError:
        return None
    return word if word in PROGRAMS else None


@dataclass
class Routes:
    """Whether a ticket's start goes to the cloud, as the tick's worker start will route it:
    Codex's screen check (`codex-eligible.mjs`), kept per head and description."""

    main: Path
    program: str
    codex_running: int
    checks: int = ROUTE_CHECKS_PER_PICK
    # When the first check of this pick began.
    began: float | None = None
    # The usage switch's allowances (Claude's, Codex's), read once a pick, when `auto` asks.
    switch: tuple[Any, Any] | None = None

    @property
    def notes(self) -> Path:
        return self.main / CONFIG.state_folder

    def eligible(self, pull: dict[str, Any]) -> bool | None:
        """Whether Codex's screen check finds no screen work; None when not known yet."""
        number = str(pull["number"])
        key = f"{pull.get('headRefOid')} {digest(pull.get('body') or '')}"
        kept = self.notes / f"route-{number}"
        try:
            word, *seen = kept.read_text().split()
            if " ".join(seen) == key and word in ("codex", "screen"):
                return word == "codex"
        except OSError, ValueError:
            pass
        self.began = time.monotonic() if self.began is None else self.began
        if self.checks <= 0 or time.monotonic() - self.began >= ROUTE_PICK_SECONDS:
            return None
        self.checks -= 1
        try:
            done = subprocess.run(
                ["node", str(here / "codex-eligible.mjs"), number],
                cwd=self.main,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=ROUTE_SECONDS,
            )
        except OSError, subprocess.SubprocessError:
            # As the tick reads a check that failed: the work stays with Claude. Not kept: the
            # next check may succeed.
            return False
        if done.returncode != 0 and "Codex routing:" in done.stderr:
            return False
        temporary = self.notes / f".route-{number}.new"
        temporary.write_text(f"{'codex' if done.returncode == 0 else 'screen'} {key}\n")
        temporary.replace(kept)
        return done.returncode == 0

    def automatic(self, pull: dict[str, Any]) -> bool:
        """Whether the worker program `auto` starts the ticket: recorded, else the default."""
        return (recorded_program(self.notes, str(pull["number"])) or self.program) == "auto"

    def allowances(self) -> tuple[Any, Any]:
        """Claude's and Codex's allowances by the usage switch (`usage_switch.py`)."""
        if self.switch is None:
            import usage_switch

            claude, codex = usage_switch.current(self.notes, now())
            # The tick's own reading (`claude=tight codex=room`), when it read the switch: a
            # program it held as tight, its read having failed among them, is tight here too.
            word = os.environ.get("SHIPLINE_SWITCH", "")
            self.switch = tuple(
                usage_switch.Allowance(allowance.program, None, True, None)
                if f"{key}=tight" in word.split() and not allowance.tight
                else allowance
                for key, allowance in (("claude", claude), ("codex", codex))
            )
        return self.switch

    def auto_route(self, pull: dict[str, Any], free: int, occupied: int) -> str | None:
        """Where `auto` starts the ticket while `free` places are left in the cloud, as the
        tick's `cloud_workers.py route` will: cloud, codex, claude (local) or wait; None when its
        screen check is not known yet. The check is asked only when the answer turns on it."""
        import cloud_workers

        number = str(pull["number"])
        claude, codex = self.allowances()
        moved = cloud_workers.moved_for(self.notes, number, True)
        builder = cloud_workers.builder(self.notes, number, moved)

        def where(eligible: bool) -> str:
            return cloud_workers.route(
                "worker", eligible, occupied, CONFIG.codex_workers - CONFIG.codex_review_reserve,
                free, moved,
                claude.tight, codex.tight, builder,
            )

        screen, none = where(False), where(True)
        if screen == none:
            return none
        eligible = self.eligible(pull)
        if eligible is None:
            return None
        return none if eligible else screen

    def auto_wait(self, pull: dict[str, Any], free: int) -> str:
        """Why `auto` holds the ticket's start when its route says wait, as the tick tells it."""
        import cloud_workers

        number = str(pull["number"])
        claude, codex = self.allowances()
        if claude.tight and codex.tight:
            return USAGE_UNREAD if claude.windows is None else BOTH_TIGHT
        if claude.tight:
            return CODEX_FULL if self.eligible(pull) else SCREEN_WAITS
        moved = cloud_workers.moved_for(self.notes, number, True)
        if moved or free > 0 or cloud_workers.builder(self.notes, number, moved) == "codex":
            return CODEX_FULL
        return f"{CODEX_FULL} nor in the cloud"

    def to_cloud(self, pull: dict[str, Any], free: int) -> bool | None:
        """Whether the start goes to the cloud while `free` places are left; None when its
        screen check is not known yet. As the tick's `auto_candidate`, `cloud_candidate` and
        `cloud_workers.py route` decide a draft's worker."""
        import cloud_workers

        number = str(pull["number"])
        recorded = recorded_program(self.notes, number)
        if (recorded or self.program) == "auto":
            if cloud_workers.moved_for(self.notes, number, True) or free <= 0:
                return False
            if self.codex_running >= CONFIG.codex_workers:
                return True
            eligible = self.eligible(pull)
            return None if eligible is None else not eligible
        if recorded:
            cloud = recorded == "cloud"
        else:
            cloud = (
                self.program == "cloud" and not (self.notes / f"codex-built-{number}").exists()
            ) or (self.notes / f"cloud-built-{number}").exists()
        return cloud and self.eligible(pull)

    def to_codex(self, pull: dict[str, Any]) -> bool | None:
        """The explicit Codex route, with the tick's recorded program and fix-round marker."""
        number = str(pull["number"])
        recorded = recorded_program(self.notes, number)
        candidate = recorded == "codex" if recorded else (
            self.program == "codex" or (self.notes / f"codex-built-{number}").exists()
        )
        return self.eligible(pull) if candidate else False


def pick(main: Path, snapshot: Path, program: str = "", codex_running: str = "0") -> int:
    import decisions

    notes = main / CONFIG.state_folder
    notes.mkdir(parents=True, exist_ok=True)
    moment = now()
    pulls: dict[str, dict[str, Any]] = json.loads(snapshot.read_text())
    open_pulls = {number: pull for number, pull in pulls.items() if pull.get("state") == "OPEN"}
    # A hold `decide` recorded ends when its ticket or the one it waits for closes, or once
    # its ticket started. The tick holds the lock of `decide` while it picks.
    decisions.repair(notes)
    decisions.close_holds(notes, open_pulls, moment)
    unfinished = decisions.unfinished(notes)
    queue = Queue.read(main, open_pulls)
    pending = pending_cloud_starts(notes, open_pulls, queue.sessions)
    pending_machine = pending_machine_starts(notes, open_pulls, queue.sessions)
    # The tick samples Claude room in the background. If this pick may select Codex,
    # leave the synchronous Claude check to the point where an actual Claude draft needs it.
    codex_possible = program in ("codex", "auto") or any(
        recorded_program(notes, str(pull["number"])) in ("codex", "auto")
        or (notes / f"codex-built-{pull['number']}").exists()
        for pull in queue.candidates
    )
    machine: str | None = None
    machine_error: OSError | subprocess.SubprocessError | None = None
    if not codex_possible:
        try:
            machine = machine_wait(notes, usage=False)
        except (OSError, subprocess.SubprocessError) as error:
            machine_error = error
    if machine_error is not None and (queue.held_all or queue.unclear or not queue.candidates):
        raise machine_error

    if queue.held_all:
        note_usage_hold(notes, moment, 0)
        tell(notes, {"all": "automatic starts are held: hold all in start-plan"}, [])
        return 0
    if queue.unclear:
        note_usage_hold(notes, moment, 0)
        # A rule mistyped may be a hold: nothing starts until it is written so it is understood.
        line = f"automatic starts are held: start-plan line not understood: {queue.unclear[0]}"
        tell(notes, {"all": line}, [])
        return 0

    if not queue.candidates:
        note_usage_hold(notes, moment, 0)
        # Nothing waits: the files of running tickets matter only beside a draft's.
        tell(notes, {}, [])
        return 0
    queue.look()

    routes = Routes(main, program, max(
        int(codex_running) if codex_running.isdigit() else 0, queue.codex_running
    ))
    # Earlier machine picks hold only the worker places that running workers leave, as `session`
    # counts them: picks stranded by a lowered ceiling hold none of the places kept for reviews.
    pending_machine = min(pending_machine, max(
        0, CONFIG.codex_workers - CONFIG.codex_review_reserve - queue.codex_workers_running
    ))
    free, flying, ceiling = cloud_room(notes, open_pulls)
    # The cloud starts of earlier picks whose workers have not started yet hold their places.
    flying += pending
    free = max(0, free - pending)
    lines: dict[str, str] = {}
    # Local Claude keeps its pacing. Codex uses count and memory; cloud starts use cloud room.
    local: str | None = None
    codex_selected = 0
    local_decided = False
    cloud: list[str] = []
    cloud_closed = False
    usage: str | None = ""
    unread = False
    # Both programs tight hold every start `auto` makes, once the first was held.
    held_auto = False

    def usage_now() -> str | None:
        nonlocal usage
        if usage == "":
            usage = usage_wait(now())
        return usage

    try:
        for pull in queue.candidates:
            number = str(pull["number"])
            found = queue.files.of(pull, queue.fetched)
            if number in unfinished:
                # The orchestrator's decision on it is not finished: the next call of `decide` does.
                reason = f"a decision on {number} is not finished"
            else:
                reason = queue.reason(pull, found)
            if reason is not None:
                # After the machine's start or wait, as before, only the cloud's next is told.
                if len(lines) < TOLD_WAITS and not local_decided:
                    lines[number] = f"{number} waits: {reason}"
                continue
            automatic = routes.automatic(pull)
            if automatic and held_auto:
                continue
            occupied = routes.codex_running + pending_machine
            if automatic:
                where = routes.auto_route(pull, free - len(cloud), occupied)
                to_cloud = None if where is None else where == "cloud"
            else:
                where, to_cloud = None, routes.to_cloud(pull, free - len(cloud))
                if to_cloud is False:
                    is_codex = routes.to_codex(pull)
                    if is_codex is None:
                        break
                    where = "codex" if is_codex else "claude"
            if to_cloud is None:
                # Its screen check waits for a later pick: the checks of this one are spent.
                break
            if where == "wait":
                wait = routes.auto_wait(pull, free - len(cloud))
                admission_wait = None
                if wait.startswith(CODEX_FULL) and codex_count_wait(occupied):
                    admission_wait = codex_wait(occupied, number)
                print(f"{number} waits: {admission_wait or wait}")
                if wait in (BOTH_TIGHT, USAGE_UNREAD):
                    held_auto = True
                    unread = unread or wait == USAGE_UNREAD
                    if not local_decided:
                        local_decided = True
                        told = BOTH_TIGHT if wait == BOTH_TIGHT else MACHINE_WAIT
                        lines["next"] = f"{number} waits: {told}"
                elif len(lines) < TOLD_WAITS and not local_decided:
                    lines[number] = (
                        f"{number} waits: the machine ({admission_wait})" if admission_wait
                        else f"{number} waits: {wait}"
                    )
                continue
            name = priority.of(pull.get("labels"))
            if to_cloud:
                if cloud_closed:
                    continue
                # Under `auto` the route has judged Claude's usage for the cloud.
                held = None if automatic else usage_now()
                if held is not None:
                    wait, told = held, "the 5-hour usage window"
                    unread = unread or held == USAGE_UNREAD
                elif len(cloud) >= CONFIG.cloud_starts_per_tick:
                    wait = f"{CONFIG.cloud_starts_per_tick} cloud starts a tick at most"
                    told = wait
                elif len(cloud) >= free:
                    wait = (
                        f"no room in the cloud ({flying} in flight, {len(cloud)} started by this "
                        f"pick, ceiling {ceiling})"
                    )
                    told = "no room in the cloud"
                else:
                    # The tick's worker start knows it by this: if its start would go to the
                    # machine after all, it waits for the machine's pacing. Marked before the
                    # label, so a label GitHub adds whose answer is lost still holds its place;
                    # the next pick removes the mark of a draft that never got the label.
                    (notes / f"cloud-pick-{number}").touch()
                    if not add_label(number):
                        print(
                            f"cannot add the label {LABEL} to {number}; the next tick tries again",
                            file=sys.stderr,
                        )
                        tell(notes, lines, started_lines(local, cloud))
                        return 1
                    cloud.append(f"{number} (priority {name})")
                    queue.started(pull, found)
                    continue
                print(f"{number} waits: {wait}")
                lines["cloud"] = f"{number} waits: the cloud ({told})"
                cloud_closed = True
                continue
            if where == "codex":
                wait = codex_wait(occupied, number)
                if wait is None and codex_selected >= CONFIG.machine_starts_per_tick:
                    wait = f"{CONFIG.machine_starts_per_tick} machine starts a tick at most"
                if wait is not None:
                    print(f"{number} waits: {wait}")
                    lines.setdefault("codex", f"{number} waits: the machine ({wait})")
                    continue
                # Reserve before labelling: a lost GitHub answer must not overbook places.
                mark = notes / f"machine-pick-{number}"
                with machine_pick_lock(notes, number) as ticket_available, \
                     start_lock(notes / "codex-start.lock") as admission_available:
                    if not ticket_available or not admission_available:
                        continue
                    if (
                        (mark.is_file() and mark.read_text().startswith("{"))
                        or (notes / f"cloud-{number}").exists()
                        or number in running_numbers(live=True)
                    ):
                        continue
                    # The routing snapshot can predate a direct start. Check again
                    # under the same admission lock before publishing the reservation.
                    if wait := codex_wait(0, number):
                        print(f"{number} waits: {wait}")
                        lines.setdefault("codex", f"{number} waits: the machine ({wait})")
                        continue
                    retire_machine_pick(mark)
                    write_private_note(mark, f"{name}\n")
                if not add_label(number):
                    print(f"cannot add the label {LABEL} to {number}; the next tick tries again", file=sys.stderr)
                    tell(notes, lines, started_lines(local, cloud))
                    return 1
                codex_selected += 1
                # Noted as the last start, as a local pick is: its worker starts at the next tick,
                # and Claude's spacing counts it. Codex starts go by no such spacing.
                note_pick_start(notes)
                # The load trial counts labels given from this output.
                print(f"started {number} (priority {name})")
                routes.codex_running += 1
                queue.started(pull, found)
                continue
            if local_decided:
                continue
            local_decided = True
            if machine is None and machine_error is None:
                # The routing and file checks may have taken minutes. Check Claude's room
                # just before selecting it while leaving other programs eligible.
                try:
                    machine = machine_wait(notes, usage=False)
                except (OSError, subprocess.SubprocessError) as error:
                    machine_error = error
            if machine_error is not None:
                # The machine could not be looked at: its start waits, later cloud starts still
                # go, and the pick fails at its end, as before.
                print(f"{number} waits: the machine could not be looked at")
                continue
            if machine is None and not automatic:
                machine = usage_now()
            if machine is not None:
                unread = unread or machine == USAGE_UNREAD
                print(f"{number} waits: {machine}")
                lines["next"] = f"{number} waits: {MACHINE_WAIT}"
            elif add_label(number):
                note_pick_start(notes)
                local = f"started {number} (priority {name})"
                print(local)
                queue.started(pull, found)
            else:
                print(
                    f"cannot add the label {LABEL} to {number}; the next tick tries again",
                    file=sys.stderr,
                )
                tell(notes, lines, started_lines(local, cloud))
                return 1
        # Files are found for the drafts after the last one looked at too, once each, as the calls
        # allow.
        for pull in queue.candidates:
            if queue.files.model_calls <= 0:
                break
            queue.files.of(pull, queue.fetched)
    except BaseException:
        # Report each Claude and cloud selection already made, however the pick ends.
        tell(notes, lines, started_lines(local, cloud))
        raise
    if cloud:
        print(started_lines(None, cloud)[0])
    note_usage_hold(notes, now(), len(queue.candidates) if unread else 0)
    tell(notes, lines, started_lines(local, cloud))
    if machine_error is not None:
        raise machine_error
    return 0


def started_lines(local: str | None, cloud: list[str]) -> list[str]:
    """What the wake is told the pick started: the machine's start, then the cloud's."""
    lines = [local] if local else []
    if cloud:
        lines.append(f"started {len(cloud)} in the cloud: {', '.join(cloud)}")
    return lines


def machine_holds(main: Path, program: str = "", number: str = "") -> int:
    """For the tick: 0 when a start on the machine may go now by the pick's pacing, else 1 with
    the reason printed. A start the pick sent to the cloud that would go to the machine after
    all asks it, so it starts only as the pick's own start on the machine would."""
    notes = main / CONFIG.state_folder
    notes.mkdir(parents=True, exist_ok=True)
    if program == "codex":
        reason = codex_wait(0, number)
    else:
        # Under `auto` the tick's route has judged both allowances already.
        reason = machine_wait(notes, usage=program != "auto")
    if reason is None:
        return 0
    print(reason)
    return 1


def files_of(main: Path, number: str) -> int:
    snapshot = os.environ.get("WORKFLOW_PR_SNAPSHOT")
    pull = None
    if snapshot:
        pull = json.loads(Path(snapshot).read_text()).get(number)
    if pull is None:
        done = call("tick", "pr", "view", number, "--json", tick_snapshot.FIELDS)
        done.check_returncode()
        pull = {**json.loads(done.stdout), "number": int(number)}
    finder = Files(main, model_calls=1)
    (main / CONFIG.state_folder).mkdir(parents=True, exist_ok=True)
    found = finder.of(pull, finder.fetch([pull]))
    if found is None:
        print(f"the files of {number} could not be found; asked again next time", file=sys.stderr)
        return 1
    print("\n".join(found))
    return 0


if __name__ == "__main__":
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "files" and sys.argv[3].isdigit():
            sys.exit(files_of(Path(sys.argv[2]), sys.argv[3]))
        if len(sys.argv) in (4, 5, 6) and sys.argv[1] == "pick":
            sys.exit(pick(Path(sys.argv[2]), Path(sys.argv[3]), *sys.argv[4:]))
        if len(sys.argv) in (3, 4, 5) and sys.argv[1] == "machine-holds":
            sys.exit(machine_holds(Path(sys.argv[2]), *sys.argv[3:]))
        if len(sys.argv) == 4 and sys.argv[1] == "worker-launches":
            worker_launches(Path(sys.argv[2]) / CONFIG.state_folder, Path(sys.argv[3]))
            sys.exit(0)
        if len(sys.argv) == 4 and sys.argv[1] == "release-codex-place" and re.fullmatch(r"[0-9]+", sys.argv[3]):
            release_codex_place(Path(sys.argv[2]) / CONFIG.state_folder, sys.argv[3])
            sys.exit(0)
        if (
            len(sys.argv) in (4, 5) and sys.argv[1] == "confirm-worker-launch"
            and re.fullmatch(r"[0-9]+", sys.argv[3])
            and (len(sys.argv) == 4 or sys.argv[4] == "--elsewhere")
        ):
            number = sys.argv[3]
            notes = Path(sys.argv[2]) / CONFIG.state_folder
            elsewhere = len(sys.argv) == 5
            mark = notes / f"machine-pick-{number}"
            if elsewhere and not mark.is_file():
                mark = notes / f"cloud-pick-{number}"
            if mark.is_file():
                confirm_worker_launch(mark, number, mark.read_text().strip(), elsewhere)
            sys.exit(0)
        if len(sys.argv) == 4 and sys.argv[1] == "watch-room" and sys.argv[3].isdigit():
            watch_room(Path(sys.argv[2]) / CONFIG.state_folder, int(sys.argv[3]))
            sys.exit(0)
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        sys.exit(2)
    except Limited:
        sys.exit(75)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        print(f"ticket start: {error}", file=sys.stderr)
        sys.exit(1)
