"""Start reviewers without losing local work or repeating an unchanged refusal."""

import json
import os
import re
import sys
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import merge_gate as gate
from merge_handoff import write_json

_ROUND = re.compile(r"^<!-- workflow-review round=([0-9]+)(?: result=(sent-back|passed))? -->")
_HEAD = re.compile(r"[0-9a-f]{40}")


def queue_round(
    folder: Path, number: str, round_number: int, program: str, review_id: int | None = None,
) -> None:
    if not number.isdecimal() or round_number < 1:
        raise ValueError("invalid published review round")
    event = f"review-round-{number}-{round_number}.json"
    pending = folder / "review-rounds.pending" / event
    if not pending.exists() and not (folder / "review-rounds.sent" / event).exists():
        write_json(pending, {"line": f"review-{number} round {round_number}: {program}",
                             "review_id": review_id})


def _published_round(review: object) -> int:
    if (isinstance(review, dict) and review.get("state") != "PENDING"
            and isinstance(body := review.get("body"), str) and (found := _ROUND.match(body))):
        return int(found[1])
    return 0


def record_run(
    folder: Path, number: str, round_number: str, head: str, program: str, at: int | None = None,
) -> str | None:
    """Keep who was about to start, before even a fast reviewer can publish a round."""
    if (not number.isdecimal() or (round_number and not round_number.isdecimal()) or not _HEAD.fullmatch(head)
            or program not in {"Claude", "Claude (cloud)", "Codex"}):
        raise ValueError("invalid review start")
    if not round_number:
        try:
            history = gate.api(f"{gate.API}/pulls/{number}/reviews")
        except (gate.Refused, gate.Waiting, OSError, ValueError):
            # A manual Claude review may still start, and no earlier start names its round.
            _forget_runs(folder, number)
            return None
        round_number = str(max(map(_published_round, history), default=0) + 1)
    path = folder / "review-runs" / f"{number}-{round_number}.json"
    try:
        runs = _runs(path) if path.exists() else []
        if at is None:
            at = int(os.environ.get("WORKFLOW_NOW") or time.time())
        run = {"program": program, "head": head, "at": at}
        if run not in runs:
            # A start kept again, after a pass that could not note it was kept, is one start.
            write_json(path, [*runs, run])
    except (OSError, ValueError):
        # This start goes on without its record: no earlier start may name the round instead.
        _forget_runs(folder, number, round_number)
        raise
    return round_number


def _forget_runs(folder: Path, number: str, round_number: str = "") -> None:
    """Drop the kept starts of a round, or of every round of pull request N: a start that could
    not be kept is the latest, and the reporter then names no program rather than an earlier
    one. A file that cannot go is emptied in place, which needs no room on a full disk."""
    pattern = f"{number}-{round_number}.json" if round_number else f"{number}-*.json"
    for path in (folder / "review-runs").glob(pattern):
        try:
            path.unlink(missing_ok=True)
            continue
        except OSError:
            pass
        try:
            with path.open("r+") as stream:
                stream.truncate()
        except OSError as error:
            print(f"cannot forget the review starts in {path.name}: {error}", file=sys.stderr)


def _publisher(folder: Path, runs: list[dict], review: dict) -> str | None:
    try:
        submitted = datetime.fromisoformat(review["submitted_at"]).timestamp()
    except (KeyError, ValueError, TypeError):
        return None
    head = review.get("commit_id") or ""
    if review.get("state") == "PENDING" or not isinstance(head, str) or not _HEAD.fullmatch(head):
        return None
    # The latest start before the round, whatever order the starts were kept in.
    order = sorted(range(len(runs)), key=lambda index: (runs[index]["at"], index), reverse=True)
    for run in (runs[index] for index in order):
        if submitted < run["at"]:
            continue
        if head == run["head"] or gate.command(
            "git", "-C", str(gate.CONFIG.checkout_of(folder)), "merge-base", "--is-ancestor",
            run["head"], head, check=False,
        ).returncode == 0:
            return run["program"]
    return None


def report_rounds(folder: Path, snapshot: Path) -> int:
    """Name a program once its session's round is published, even if the session ended. A round
    that cannot be read is named again at the next tick; the other rounds go on."""
    active = json.loads(snapshot.read_text())
    failed = False
    for path in sorted((folder / "review-runs").glob("*.json")):
        match = re.fullmatch(r"([0-9]+)-([0-9]+)", path.stem)
        if match is None:
            continue
        number, round_number = match.groups()
        try:
            _report_round(folder, path, number, round_number, active)
        except (gate.Refused, gate.Waiting, OSError, ValueError, KeyError, TypeError) as error:
            print(f"cannot read review rounds of pull request {number}: {error}; the next tick tries again",
                  file=sys.stderr)
            failed = True
    return int(failed)


def _runs(path: Path) -> list[dict]:
    text = path.read_text()
    # An emptied file holds starts that may not name the round (`_forget_runs`).
    runs = json.loads(text) if text.strip() else []
    if not isinstance(runs, list) or not all(
        isinstance(run, dict) and isinstance(run.get("program"), str)
        and isinstance(run.get("head"), str) and type(run.get("at")) is int
        for run in runs
    ):
        raise ValueError(f"{path.name} holds no review starts")
    return runs


def _closed(number: str, active: dict) -> bool:
    if number in active:
        return False
    state = gate.command("gh", "pr", "view", number, "--json", "state,headRefName,headRefOid",
                         "--jq", r'"\(.state) \(.headRefName) \(.headRefOid)"', check=False)
    return state.returncode == 0 and state.stdout.partition(" ")[0] in {"CLOSED", "MERGED"}


def _report_round(folder: Path, path: Path, number: str, round_number: str, active: dict) -> None:
    try:
        runs = _runs(path)
    except ValueError:
        # Unreadable starts name no round; they are dropped with their pull request.
        if _closed(number, active):
            path.unlink()
            return
        raise
    if not runs:
        # Emptied starts name no round: they go as soon as their folder lets them.
        try:
            path.unlink()
        except OSError:
            pass
        return
    reviews = gate.api(f"{gate.API}/pulls/{number}/reviews")
    for review in reviews:
        if _published_round(review) == int(round_number) and (program := _publisher(folder, runs, review)):
            queue_round(folder, number, int(round_number), program)
            path.unlink()
            return
    if _closed(number, active):
        path.unlink()


def _clear(folder: Path, path: Path) -> None:
    if path.exists():
        event = json.loads(path.read_text())["event"]
        (folder / "merge-handbacks.pending" / event).unlink(missing_ok=True)
        path.unlink()


def _notice(
    folder: Path,
    path: Path,
    identity: list[str],
    number: str,
    reason: str,
    blocked: bool = True,
    report_wait: Callable[[str], None] | None = None,
) -> None:
    if report_wait is not None:
        report_wait(reason)
    if path.exists() and (
        json.loads(path.read_text())["identity"] == identity
        and json.loads(path.read_text())["blocked"] == blocked
    ):
        data = json.loads(path.read_text())
        if not (folder / "merge-handbacks.sent" / data["event"]).exists():
            write_json(
                folder / "merge-handbacks.pending" / data["event"],
                {"number": number, "reason": reason},
            )
        return
    _clear(folder, path)
    event = uuid.uuid4().hex
    write_json(path, {"identity": identity, "event": event, "reason": reason, "blocked": blocked})
    write_json(folder / "merge-handbacks.pending" / event, {"number": number, "reason": reason})
    if report_wait is None:
        print(f"pull request {number} {reason}", flush=True)


def reconcile(folder: Path) -> None:
    """Withdraw obsolete notices even when a running session bypasses start checks."""
    for suffix in ("allowance-notice", "start-refused"):
        for path in folder.glob(f"review-*.{suffix}"):
            number = path.name.removeprefix("review-").removesuffix(f".{suffix}")
            data = json.loads(path.read_text())
            if suffix == "allowance-notice":
                allowance = folder / f"review-{number}.allow-round"
                if allowance.exists() and allowance.read_text().strip() == data["identity"][1]:
                    _clear(folder, path)
                    continue
            done = gate.command(
                "gh",
                "pr",
                "view",
                number,
                "--json",
                "state,headRefName,headRefOid",
                "--jq",
                '"\\(.state) \\(.headRefName) \\(.headRefOid)"',
                check=False,
            )
            fields = done.stdout.split()
            if (
                done.returncode == 0
                and len(fields) == 3
                and (fields[0] != "OPEN" or fields[2] != data["identity"][0])
            ):
                _clear(folder, path)


def _identity(worktree: Path, head: str, branch_name: str) -> list[str]:
    local = gate.command("git", "-C", str(worktree), "rev-parse", "HEAD", check=False)
    branch = gate.command("git", "-C", str(worktree), "branch", "--show-current", check=False)
    status = gate.command("git", "-C", str(worktree), "status", "--porcelain", check=False)
    checkouts = gate.command(
        "git", "-C", str(worktree.parents[2]), "worktree", "list", "--porcelain", check=False
    )
    competing = "\n\n".join(
        block
        for block in checkouts.stdout.split("\n\n")
        if f"branch refs/heads/{branch_name}" in block.splitlines()
    )
    return [
        head,
        local.stdout.strip() if local.returncode == 0 else "",
        branch.stdout,
        status.stdout,
        competing,
    ]


def start(
    folder: Path,
    number: str,
    head: str,
    next_round: int,
    sent_back: int,
    branch_name: str,
    *,
    report_wait: Callable[[str], None] | None = None,
    program: str = "",
) -> int:
    """Return 0 for started, 2 for an unchanged block, 1 for a new failed start, and 75 when
    the start waits for room. `program` selects the cloud or a local Codex reviewer."""
    allowance = folder / f"review-{number}.allow-round"
    blocked = folder / f"review-{number}.allowance-notice"
    if sent_back >= 2 and (
        not allowance.exists() or allowance.read_text().strip() != str(next_round)
    ):
        _notice(
            folder,
            blocked,
            [head, str(next_round)],
            number,
            f"needs the owner's allowance for round {next_round}",
            report_wait=report_wait,
        )
        return 2
    _clear(folder, blocked)
    worktree = gate.CONFIG.checkout_of(folder) / ".claude" / "worktrees" / f"ticket-{number}"
    identity = _identity(worktree, head, branch_name)
    refused = folder / f"review-{number}.start-refused"
    if refused.exists() and json.loads(refused.read_text())["identity"] == identity:
        data = json.loads(refused.read_text())
        _notice(
            folder,
            refused,
            identity,
            number,
            data["reason"],
            data["blocked"],
            report_wait=report_wait if data["blocked"] else None,
        )
        if data["blocked"]:
            return 2
    else:
        _clear(folder, refused)
    words = (program,) if program in {"cloud", "codex"} else ()
    done = gate.command(
        "env", f"SHIPLINE_REVIEW_HEAD={head}", f"SHIPLINE_REVIEW_ROUND={next_round}",
        "bash", str(gate.HERE / "session"),
        "start", "review", number, *words, check=False,
    )
    if done.returncode == 0:
        _clear(folder, refused)
        started = f"review-{number} started"
        for line in done.stdout.splitlines():
            if line == started or line.startswith(started + ":"):
                print(started, flush=True)
                break
        return 0
    if done.returncode == 75:
        if report_wait is None:
            print(done.stderr or done.stdout, flush=True)
        else:
            reason = (done.stderr or done.stdout).strip()
            # Setup can print before the resource check. Its progress is not a wait cause.
            deferred = re.compile(
                r".*(memory is short|the processors are overloaded:.*|Codex count full .*"
                r"|another Codex start is under way)"
                r"; the next tick tries this start again"
            )
            reason = next(
                (
                    match[1]
                    for line in reversed(reason.splitlines())
                    if (match := deferred.fullmatch(line))
                ),
                " ".join(reason.split()),
            )
            if reason.startswith("memory is short"):
                reason = "memory is short"
            elif reason.startswith("the processors are overloaded:"):
                reason = "the processors are overloaded"
            report_wait(reason)
        return 75
    # Preparation can create/advance the local branch before refusing it.
    identity = _identity(worktree, head, branch_name)
    _notice(
        folder,
        refused,
        identity,
        number,
        f"reviewer start refused: {(done.stderr or done.stdout).strip()}",
        blocked=done.returncode == 3,
        report_wait=report_wait,
    )
    return 1


def would_start(
    folder: Path, number: str, head: str, next_round: int, sent_back: int, branch_name: str
) -> int:
    """What `start` would do, for a shadow run, which writes nothing: 2 for a block it keeps
    unchanged, 0 when it would start the reviewer."""
    allowance = folder / f"review-{number}.allow-round"
    if sent_back >= 2 and (
        not allowance.exists() or allowance.read_text().strip() != str(next_round)
    ):
        return 2
    refused = folder / f"review-{number}.start-refused"
    if refused.exists():
        worktree = gate.CONFIG.checkout_of(folder) / ".claude" / "worktrees" / f"ticket-{number}"
        data = json.loads(refused.read_text())
        if data["blocked"] and data["identity"] == _identity(worktree, head, branch_name):
            return 2
    return 0


if __name__ == "__main__":
    if sys.argv[1] == "--codex-published":
        queue_round(Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]), "Codex", int(sys.argv[5]))
        sys.exit(0)
    if sys.argv[1] == "--record-round":
        try:
            recorded = record_run(Path(sys.argv[2]), *sys.argv[3:])
        except (OSError, ValueError) as error:
            print(f"cannot keep the review start of pull request {sys.argv[3]}: {error}", file=sys.stderr)
            sys.exit(1)
        if recorded:
            print(recorded)
        sys.exit(0)
    if sys.argv[1] == "--report-rounds":
        sys.exit(report_rounds(Path(sys.argv[2]), Path(sys.argv[3])))
    if sys.argv[1] == "--shadow":
        arguments = sys.argv[2:]
        sys.exit(
            would_start(
                Path(arguments[0]),
                arguments[1],
                arguments[2],
                int(arguments[3]),
                int(arguments[4]),
                arguments[5],
            )
        )
    if sys.argv[1] == "--started":
        _clear(Path(sys.argv[2]), Path(sys.argv[2]) / f"review-{sys.argv[3]}.start-refused")
        sys.exit(0)
    if sys.argv[1] == "--reconcile":
        reconcile(Path(sys.argv[2]))
        sys.exit(0)
    sys.exit(
        start(
            Path(sys.argv[1]),
            sys.argv[2],
            sys.argv[3],
            int(sys.argv[4]),
            int(sys.argv[5]),
            sys.argv[6],
            program=sys.argv[7] if len(sys.argv) > 7 else "",
        )
    )
