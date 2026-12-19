"""`shipline load-trial`: a throwaway repository, a stand-in model, real ticks, and a report.

The tests stand in for GitHub with a small program backed by one JSON file, for the trial
repository with a bare repository on disk, and for the tick with a program that does what the
tick does to the trial's tickets: it labels one draft a tick, starts the stand-in model as the
worker of a labelled draft and as the reviewer of a ready one, and merges what a reviewer handed
off. The stand-in model itself is the trial's own.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "workflow"
LAUNCHER = SCRIPTS.parents[1] / "bin" / "shipline"
sys.path.insert(0, str(SCRIPTS))

import load_trial  # noqa: E402

REPOSITORY = "example/trial-app"

# GitHub, from one JSON file: the pull requests, the labels, the reviews and the CI runs. Each
# call is answered as GitHub's REST API answers it, `--jq` applied by jq as gh applies it, and,
# when gh is asked for its HTTP trace (`GH_DEBUG`), with the lines the GitHub budget counts.
_GITHUB = r"""#!/usr/bin/env python3
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(os.environ["TRIAL_ROOT"])
STATE = ROOT / "github.json"
ORIGIN = ROOT / "origin.git"
args = sys.argv[1:]
with (ROOT / "calls.log").open("a") as log:
    log.write("gh " + " ".join(args) + "\n")


def answer(value, code=0, message=""):
    if os.environ.get("GH_DEBUG"):
        status = "200 OK" if code == 0 else "404 Not Found"
        print(f"* Request at now\n< HTTP/2.0 {status}\n< X-Ratelimit-Resource: core\n"
              f"< X-Ratelimit-Remaining: 4000\n< X-Ratelimit-Reset: {int(time.time()) + 3600}\n"
              "* Request took 1ms", file=sys.stderr)
    if code:
        print(message, file=sys.stderr)
        sys.exit(code)
    text = json.dumps(value)
    if jq is not None:
        text = subprocess.run(["jq", "-r", jq], input=text, capture_output=True, text=True,
                              check=True).stdout
    sys.stdout.write(text if text.endswith("\n") or not text else text + "\n")
    sys.exit(0)


def head(branch):
    done = subprocess.run(["git", "--git-dir", str(ORIGIN), "rev-parse", "refs/heads/" + branch],
                          capture_output=True, text=True)
    return done.stdout.strip()


jq = None
fields = {}
method = "GET"
rest = []
at = 0
while at < len(args):
    word = args[at]
    if word == "--jq":
        jq = args[at + 1]
        at += 2
    elif word in ("-f", "-F", "--raw-field", "--field"):
        key, _, value = args[at + 1].partition("=")
        fields[key] = {"true": True, "false": False}.get(value, value) if word == "-F" else value
        at += 2
    elif word == "-X":
        method = args[at + 1]
        at += 2
    elif word == "-H":
        at += 2
    else:
        rest.append(word)
        at += 1

with (ROOT / "github.lock").open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    state = json.loads(STATE.read_text()) if STATE.exists() else {
        "next": 1, "pulls": {}, "labels": [], "reviews": {}, "runs": [], "pending_checks": 0}

    def save():
        STATE.write_text(json.dumps(state))

    if rest[:2] == ["pr", "ready"]:
        pull = state["pulls"][rest[2]]
        pull["draft"] = False
        # Marking ready starts the pull request's CI run.
        state["runs"].append({"id": len(state["runs"]) + 1, "conclusion": "success",
                              "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        save()
        print(f"Pull request #{rest[2]} is marked as ready for review")
        sys.exit(0)
    if rest[0] != "api":
        sys.exit(f"not a call the trial makes: {args}")
    if rest[1] == "user":
        answer({"login": REPOSITORY.split("/")[0]})
    if rest[1] == "user/repos" and method == "POST":
        answer({"full_name": REPOSITORY.split("/")[0] + "/" + fields["name"]})
    address = urlsplit(rest[1])
    path = address.path.split("/")
    query = {key: values[0] for key, values in parse_qs(address.query).items()}
    if path[:2] != ["repos", *REPOSITORY.split("/")][:2] or "/".join(path[1:3]) != REPOSITORY:
        answer(None, 1, "HTTP 404: Not Found")
    where = path[3:]
    if where == ["labels"] and method == "POST":
        if fields["name"] in state["labels"]:
            answer(None, 1, "HTTP 422: Validation Failed (already_exists)")
        state["labels"].append(fields["name"])
        save()
        answer({"name": fields["name"]})
    if where[:1] == ["labels"] and len(where) == 2:
        if where[1] in state["labels"]:
            answer({"name": where[1]})
        answer(None, 1, "HTTP 404: Not Found")
    if where == ["contents", "load-trial.json"]:
        done = subprocess.run(["git", "--git-dir", str(ORIGIN), "cat-file", "-e",
                               query.get("ref", "main") + ":load-trial.json"])
        if done.returncode:
            answer(None, 1, "HTTP 404: Not Found")
        answer({"name": "load-trial.json"})
    if where == ["pulls"] and method == "POST":
        number = state["next"]
        state["next"] += 1
        state["pulls"][str(number)] = {
            "number": number, "title": fields["title"], "body": fields["body"],
            "head": {"ref": fields["head"]}, "base": {"ref": fields["base"]},
            "draft": fields.get("draft", False) is True, "labels": [], "state": "open",
            "merged_at": None,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        save()
        if (ROOT / "fail-after-creating").exists():
            (ROOT / "fail-after-creating").unlink()
            answer(None, 1, "HTTP 502: Bad Gateway")
        answer(state["pulls"][str(number)])
    if where == ["pulls"] and "head" in query:
        owner, _, branch = query["head"].partition(":")
        answer([pull for pull in state["pulls"].values()
                if owner == REPOSITORY.split("/")[0] and pull["head"]["ref"] == branch])
    if where == ["pulls"]:
        wanted = query.get("state", "open")
        # Once the run's tickets are open: the run reads them before, for an earlier run's.
        if wanted == "open" and (ROOT / "fail-open-list").exists() and state["pulls"]:
            answer(None, 1, "HTTP 502: Bad Gateway")
        pulls = [pull for pull in state["pulls"].values()
                 if wanted == "all" or pull["state"] == wanted]
        pulls.sort(key=lambda pull: -pull["number"])
        size = int(query.get("per_page", 30))
        page = int(query.get("page", 1))
        answer(pulls[(page - 1) * size: page * size])
    if where[:1] == ["pulls"] and len(where) == 2 and method == "PATCH":
        state["pulls"][where[1]]["state"] = fields["state"]
        save()
        answer(state["pulls"][where[1]])
    if where[:1] == ["pulls"] and len(where) == 2:
        pull = dict(state["pulls"][where[1]])
        pull["head"] = {**pull["head"], "sha": head(pull["head"]["ref"])}
        answer(pull)
    if where[:1] == ["pulls"] and where[2:] == ["reviews"]:
        reviews = state["reviews"].setdefault(where[1], [])
        if method == "POST":
            reviews.append({"body": fields["body"], "commit_id": fields["commit_id"],
                            "state": "COMMENTED"})
            save()
            answer(reviews[-1])
        answer(reviews)
    if where[:1] == ["commits"] and where[2:] == ["check-runs"]:
        if state["pending_checks"] > 0:
            state["pending_checks"] -= 1
            save()
            answer({"check_runs": [{"name": "CI result", "status": "in_progress",
                                    "conclusion": None}]})
        answer({"check_runs": [{"name": "CI: what to run", "status": "completed",
                                "conclusion": "success"},
                               {"name": "CI result", "status": "completed",
                                "conclusion": "success"}]})
    if where == ["actions", "runs"]:
        if (ROOT / "fail-runs").exists():
            answer(None, 1, "HTTP 502: Bad Gateway")
        size = int(query.get("per_page", 30))
        page = int(query.get("page", 1))
        newest = sorted(state["runs"], key=lambda run: -run["id"])
        answer({"workflow_runs": newest[(page - 1) * size: page * size]})
    sys.exit(f"not a call the trial makes: {args}")
""".replace("REPOSITORY", repr(REPOSITORY))

# `shipline`, as the stand-in calls it: a handoff is noted for the stand-in tick, and the hooks
# Claude Code would run are noted.
_SHIPLINE = r"""#!/bin/bash
if [ "$1" = notify ]; then
  echo "shipline notify $(jq -r .hook_event_name) for $WORKFLOW_SESSION" >> "$TRIAL_ROOT/calls.log"
  exit 0
fi
echo "shipline $* in $PWD" >> "$TRIAL_ROOT/calls.log"
[ "$1 $2" = "merge-when-current --handoff" ] || exit 1
echo "$PWD" > "$TRIAL_ROOT/handoff-$3"
echo "merge handed to the tick: $3"
"""

# What the tick does to the trial's tickets, one step of each kind a tick. It prints and notes what
# the real tick prints and notes about its starts, and leaves the merge line where the real gate
# keeps it.
_TICK = r"""#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(os.environ["TRIAL_ROOT"])
checkout = Path(os.environ["SHIPLINE_REPO"])
with (ROOT / "calls.log").open("a") as log:
    log.write("tick " + " ".join(sys.argv[1:]) + "\n")
names = ("PATH", "SHIPLINE_REPO", "SHIPLINE_PIN", "WORKFLOW_WORKER_PROGRAM", "WORKFLOW_USAGE_CACHE",
         "WORKFLOW_METRICS_DAILY_AT", "WORKFLOW_ANALYST_DAILY_AT", "SHIPLINE_CONFIG", "GH_REPO")
(ROOT / "tick-env.json").write_text(json.dumps({name: os.environ.get(name) for name in names}))
if (ROOT / "tick-fails").exists():
    print("tick: cannot read the open pull requests", file=sys.stderr)
    sys.exit(1)
state = json.loads((ROOT / "github.json").read_text())
pulls = state["pulls"]


def save():
    (ROOT / "github.json").write_text(json.dumps(state))


def gh_state():
    return json.loads((ROOT / "github.json").read_text())


def worktree(number):
    branch = pulls[number]["head"]["ref"]
    folder = checkout / ".claude" / "worktrees" / f"ticket-{number}"
    subprocess.run(["git", "-C", str(checkout), "fetch", "-q", "origin", branch], check=True)
    if not folder.exists():
        subprocess.run(["git", "-C", str(checkout), "worktree", "add", "-q", "-B", branch,
                        str(folder), "FETCH_HEAD"], check=True)
    else:
        subprocess.run(["git", "-C", str(folder), "reset", "-q", "--hard", "origin/" + branch],
                       check=True)
    return folder


def model(name, number, sentence):
    os.environ["WORKFLOW_SESSION"] = name
    done = subprocess.run(
        ["claude", "--effort", "medium", "--remote-control", f"trial-{name}",
         f"{sentence} pull request {number} by the rules of AGENTS.md as it is on main"],
        cwd=worktree(number), stdin=subprocess.DEVNULL, capture_output=True, text=True)
    (ROOT / f"screen-{name}").write_text(done.stdout + done.stderr)


handed = []
for number, pull in pulls.items():
    if pull["state"] == "open" and (ROOT / f"handoff-{number}").exists():
        pull["state"] = "closed"
        pull["merged_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        state["runs"].append({"id": len(state["runs"]) + 1, "conclusion": "success",
                              "created_at": pull["merged_at"]})
        handed.append(number)
save()
for number, pull in list(pulls.items()):
    if pull["state"] == "open" and not pull["draft"] and not (ROOT / f"reviewed-{number}").exists():
        (ROOT / f"reviewed-{number}").touch()
        model(f"review-{number}", number, "Review")
for number, pull in list(pulls.items()):
    if pull["state"] == "open" and pull["draft"] and "workflow" in pull["labels"] \
            and not (ROOT / f"built-{number}").exists():
        (ROOT / f"built-{number}").touch()
        model(f"ticket-{number}", number, "Implement")
state = gh_state()
pulls = state["pulls"]
drafts = sorted((int(n) for n, pull in pulls.items()
                 if pull["state"] == "open" and pull["draft"] and "workflow" not in pull["labels"]))
notes = checkout / ".local" / "workflow"
notes.mkdir(parents=True, exist_ok=True)
# As ticket_starts.py: the reason of each draft that waits goes to start-status.json, and only the
# machine's own reason is printed.
status = {}
if drafts and not (ROOT / "hold-starts").exists():
    pulls[str(drafts[0])]["labels"].append("workflow")
    save()
    print(f"started {drafts[0]} (priority medium)")
    if drafts[1:]:
        status[str(drafts[1])] = f"{drafts[1]} waits: shares shared/one.txt with {drafts[0]}"
elif drafts:
    print(f"{drafts[0]} waits: the machine has had room for 3 minutes, not 10")
    status["next"] = f"{drafts[0]} waits: the machine has had room for 3 minutes, not 10"
if drafts:
    (notes / "start-status.json").write_text(json.dumps(status))
waiting = [n for n, pull in pulls.items() if pull["state"] == "open" and not pull["draft"]]
(notes / "merge-train.json").write_text(json.dumps({"waiting": waiting, "window": 1 + len(handed)}))
"""


@dataclass
class Setup:
    root: Path
    origin: Path
    checkout: Path
    bin: Path
    env: dict[str, str]

    def run(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "load_trial.py"), *args],
            cwd=self.root,
            env={**self.env, **(env or {})},
            capture_output=True,
            text=True,
            timeout=110,
            check=False,
        )

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd or self.checkout, env=self.env, capture_output=True,
            text=True, check=True,
        ).stdout.strip()

    def github(self) -> dict:
        return json.loads((self.root / "github.json").read_text())

    def calls(self, prefix: str = "") -> list[str]:
        log = self.root / "calls.log"
        lines = log.read_text().splitlines() if log.exists() else []
        return [line for line in lines if line.startswith(prefix)]


@pytest.fixture
def setup() -> Iterator[Setup]:
    # Programs must run: CI gives pytest's own folders a drive that does not allow it.
    root = Path(tempfile.mkdtemp(prefix="load-trial-"))
    try:
        bin_folder = root / "bin"
        bin_folder.mkdir()
        for name, text in (("gh", _GITHUB), ("shipline", _SHIPLINE), ("tick", _TICK)):
            (bin_folder / name).write_text(text)
            (bin_folder / name).chmod(0o755)
        (root / "home").mkdir()
        env = {
            "PATH": f"{bin_folder}:{os.path.dirname(sys.executable)}:{os.environ['PATH']}",
            "HOME": str(root / "home"),
            "LANG": "C.UTF-8",
            "TRIAL_ROOT": str(root),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_AUTHOR_NAME": "Tester",
            "GIT_AUTHOR_EMAIL": "tester@example.com",
            "GIT_COMMITTER_NAME": "Tester",
            "GIT_COMMITTER_EMAIL": "tester@example.com",
            "SHIPLINE_LOAD_TRIAL_TICK": str(bin_folder / "tick"),
        }
        made = Setup(root, root / "origin.git", root / "checkout", bin_folder, env)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(made.origin)],
                       env=env, check=True)
        subprocess.run(["git", "clone", "-q", str(made.origin), str(made.checkout)],
                       env=env, check=True, capture_output=True)
        yield made
    finally:
        shutil.rmtree(root, ignore_errors=True)


def tiny_run(
    setup: Setup, *extra: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return setup.run(
        "run", "--repository", REPOSITORY, "--checkout", str(setup.checkout),
        "--folder", str(setup.root / "trial"), "--tickets", "10", "--shared", "0.2",
        "--worker-minutes", "0", "--reviewer-minutes", "0", "--tick-seconds", "0",
        "--open-seconds", "0", "--poll-seconds", "0", *extra,
        env=env,
    )


# What the trial opens.


def test_a_plan_gives_each_ticket_a_file_of_its_own_or_for_the_chosen_share_a_shared_one() -> None:
    tickets = load_trial.plan(10, 0.3, run="r1")

    assert [ticket.index for ticket in tickets] == list(range(1, 11))
    shared = [ticket for ticket in tickets if ticket.slot is not None]
    assert len(shared) == 3
    # Spread over the run, not bunched at its start.
    assert [ticket.index for ticket in shared] != [1, 2, 3]
    own = [ticket.path for ticket in tickets if ticket.slot is None]
    assert len(set(own)) == 7
    assert all(path.startswith("files/r1/") for path in own)
    slots = [(ticket.path, ticket.slot) for ticket in shared]
    assert len(set(slots)) == 3
    assert all(path.startswith("shared/r1/") for path, _ in slots)


@pytest.mark.parametrize("share", [0.0, 1.0])
def test_a_plan_with_no_share_or_all_shared(share: float) -> None:
    tickets = load_trial.plan(5, share, run="r1")

    assert sum(ticket.slot is not None for ticket in tickets) == round(5 * share)


def test_changes_to_one_shared_file_merge_without_a_conflict(setup: Setup) -> None:
    tickets = [ticket for ticket in load_trial.plan(8, 1.0, run="r1", shared_files=1)]
    for path, text in load_trial.shared_seed(tickets).items():
        (setup.checkout / path).parent.mkdir(parents=True, exist_ok=True)
        (setup.checkout / path).write_text(text)
    setup.git("add", "-A")
    setup.git("commit", "-qm", "seed")
    base = setup.git("rev-parse", "HEAD")
    for ticket in tickets:
        setup.git("checkout", "-qb", f"t{ticket.index}", base)
        file = setup.checkout / ticket.path
        file.write_text(load_trial.changed(ticket, file.read_text()))
        setup.git("commit", "-qam", f"ticket {ticket.index}")
    setup.git("checkout", "-q", "-B", "merged", base)
    for ticket in tickets:
        setup.git("merge", "-q", "--no-edit", f"t{ticket.index}")

    text = (setup.checkout / tickets[0].path).read_text()
    assert all(f"ticket {ticket.index}" in text for ticket in tickets)


def test_the_seed_holds_a_quick_ci_the_gate_reads_and_marks_the_repository_a_trial_s() -> None:
    seed = load_trial.seed(REPOSITORY, ci_seconds=20)

    assert json.loads(seed["load-trial.json"])["repository"] == REPOSITORY
    config = json.loads(seed["shipline.json"])
    assert config["commands"]["test"] == "sleep 20"
    assert config["session_prefix"]
    ci = seed[".github/workflows/ci.yml"]
    for name in ('"CI: what to run"', '"CI: server tests"', "name: CI result"):
        assert name in ci
    assert "ci_proof.py\" notes --whole server_tests" in ci
    assert "ready_for_review" in ci and "workflow_dispatch" in ci
    assert {".local/", ".claude/"} <= set(seed[".gitignore"].split())


def test_a_ticket_s_description_names_its_file_under_a_files_heading() -> None:
    import ticket_starts

    [ticket] = load_trial.plan(1, 0.0, run="r1")
    body = load_trial.ticket_body(ticket, 1)

    assert ticket_starts.heading_files(body) == [ticket.path]


# The report.

START = 1_800_000_000.0
HOUR = 3600.0


def events(*rows: tuple[float, str, dict]) -> list[dict]:
    return [{"at": START + at, "event": event, **fields} for at, event, fields in rows]


def measured(rows: list[dict], **given) -> dict:
    defaults = {
        "start": START,
        "end": START + HOUR,
        "pulls": [],
        "requests": [],
        "runs": [],
        "worker_seconds": 600,
        "reviewer_seconds": 300,
        "tick_seconds": 180,
    }
    return load_trial.measure(rows, **{**defaults, **given})


def test_the_report_counts_merges_an_hour_overall_and_per_half_hour() -> None:
    pulls = [
        {"number": n, "merged_at": START + at} for n, at in ((1, 600), (2, 1500), (3, 2000))
    ] + [{"number": 4, "merged_at": None}, {"number": 9, "merged_at": START + 4000}]
    rows = events(*((0, "ticket-opened", {"number": n}) for n in (1, 2, 3, 4)))

    numbers = measured(rows, pulls=pulls)

    assert numbers["merges"] == 3
    assert numbers["merges_per_hour"] == 3.0
    assert [(half["merges"], half["per_hour"]) for half in numbers["halves"]] == [(2, 4.0), (1, 2.0)]


def test_a_last_half_hour_of_minutes_is_counted_with_the_one_before() -> None:
    pulls = [{"number": 1, "merged_at": START + 1850}]
    rows = events((0, "ticket-opened", {"number": 1}))

    numbers = measured(rows, pulls=pulls, end=START + 1920)

    [half] = numbers["halves"]
    assert (half["to"], half["merges"], half["per_hour"]) == (START + 1920, 1, 1.875)


def test_ready_to_merged_has_its_median_and_worst_and_names_what_still_waits() -> None:
    rows = events(
        *((0, "ticket-opened", {"number": n}) for n in (1, 2, 3, 4)),
        (100, "ready", {"number": 1}),
        (200, "ready", {"number": 2}),
        (300, "ready", {"number": 3}),
        (3000, "ready", {"number": 4}),
    )
    pulls = [
        {"number": 1, "merged_at": START + 700},
        {"number": 2, "merged_at": START + 1400},
        {"number": 3, "merged_at": START + 2100},
    ]

    numbers = measured(rows, pulls=pulls)

    assert numbers["ready_to_merged"] == {
        "count": 3, "median": 1200.0, "worst": 1800.0, "waiting": 1, "waiting_longest": 600.0
    }


def test_starts_an_hour_and_why_starts_waited() -> None:
    rows = events(
        (-60, "ticket-opened", {"number": 1, "shared": True}),
        (-60, "ticket-opened", {"number": 2, "shared": True}),
        (0, "tick", {"exit": 0, "seconds": 2, "started": [1], "waits": ["2 waits: shares shared/x with 1"]}),
        (180, "tick", {"exit": 0, "seconds": 2, "started": [], "waits": ["2 waits: shares shared/x with 1"]}),
        # 7 is an earlier run's ticket: none of this run's starts.
        (360, "tick", {"exit": 0, "seconds": 2, "started": [2, 7],
                       "waits": ["the 5-hour usage window could not be read; the next tick tries this start again"]}),
        (200, "worker-started", {"number": 1}),
        (500, "worker-started", {"number": 2}),
        (900, "reviewer-started", {"number": 1}),
    )

    numbers = measured(rows, end=START + HOUR / 2)

    assert numbers["starts"] == {"tickets": 2, "workers": 2, "reviewers": 1}
    assert numbers["starts_per_hour"] == {"tickets": 4.0, "workers": 4.0, "reviewers": 2.0}
    assert numbers["waits"] == [
        ["shares shared/x with N", 2],
        ["the 5-hour usage window could not be read", 1],
    ]


def test_ticks_that_failed_and_why() -> None:
    rows = events(
        (0, "tick", {"exit": 0, "seconds": 3}),
        (180, "tick", {"exit": 1, "seconds": 9, "reason": "cannot read the open pull requests"}),
        (360, "tick", {"exit": 1, "seconds": 9, "reason": "cannot read the open pull requests"}),
        (540, "tick", {"exit": None, "seconds": 900, "reason": "timed out after 900 s"}),
    )

    numbers = measured(rows)

    assert numbers["ticks"] == {
        "count": 4, "failed": 3, "median_seconds": 9.0, "longest_seconds": 900.0,
        "why": [["cannot read the open pull requests", 2], ["timed out after 900 s", 1]],
    }


def test_the_merge_window_over_time() -> None:
    rows = events(
        (0, "tick", {"exit": 0, "seconds": 1, "window": 4, "line": 0}),
        (600, "tick", {"exit": 0, "seconds": 1, "window": 2, "line": 5}),
        (1900, "tick", {"exit": 0, "seconds": 1, "window": 3, "line": 2}),
        (2000, "tick", {"exit": 0, "seconds": 1}),
    )

    numbers = measured(rows)

    assert [
        (half["window_lowest"], half["window_highest"], half["line_longest"])
        for half in numbers["halves"]
    ] == [(2, 4, 5), (3, 3, 2)]


def test_github_calls_an_hour_by_caller_inside_the_run_only() -> None:
    requests = [
        {"at": START - 10, "program": "tick", "requests": 50},
        {"at": START + 10, "program": "tick", "requests": 3},
        {"at": START + 20, "program": "tick", "requests": 2},
        {"at": START + 30, "program": "sessions", "requests": 4},
        {"at": START + 40, "program": "load-trial", "requests": 1, "throttled": True},
    ]

    numbers = measured([], requests=requests, end=START + HOUR / 2)

    assert numbers["github"] == {
        "callers": [["tick", 5, 10.0], ["sessions", 4, 8.0], ["load-trial", 1, 2.0]],
        "throttled": 1,
    }


def test_ci_runs_per_merge_count_the_runs_that_ran() -> None:
    runs = [{"created_at": START + at, "conclusion": "success"} for at in (-60, 10, 20, 30, 40, 50, 60)]
    # A draft's push runs a workflow whose every job is skipped.
    runs += [{"created_at": START + 70, "conclusion": "skipped"}]
    pulls = [{"number": n, "merged_at": START + 100} for n in (1, 2, 3)]
    rows = events(*((0, "ticket-opened", {"number": n}) for n in (1, 2, 3)))

    numbers = measured(rows, runs=runs, pulls=pulls)

    assert numbers["ci"] == {"runs": 6, "per_merge": 2.0, "skipped": 1}


def test_a_target_met_passes() -> None:
    rows = events(*((0, "ticket-opened", {"number": n}) for n in (1, 2)))
    pulls = [{"number": n, "merged_at": START + 100} for n in (1, 2)]

    passed, line = load_trial.verdict(measured(rows, pulls=pulls), 2)

    assert passed
    assert line == "pass: 2.0 merges an hour against a target of 2"


def test_a_target_missed_fails_naming_what_held_it_back() -> None:
    rows = events(
        *((0, "ticket-opened", {"number": n}) for n in range(1, 21)),
        (0, "tick", {"exit": 0, "seconds": 1, "started": [1, 2, 3], "waits": ["4 waits: shares a with 1"]}),
        (60, "tick", {"exit": 1, "seconds": 1, "reason": "cannot read the open pull requests"}),
        *((100, "worker-started", {"number": n}) for n in (1, 2, 3)),
        *((200, "ready", {"number": n}) for n in (1, 2, 3)),
        *((300, "handed-off", {"number": n}) for n in (1, 2, 3)),
    )
    pulls = [{"number": 1, "merged_at": START + 900}]

    passed, line = load_trial.verdict(measured(rows, pulls=pulls), 20)

    assert not passed
    assert line.startswith("fail: 1.0 merges an hour against a target of 20; held back by: ")
    held = line.split("held back by: ", 1)[1]
    assert "starts (3.0 tickets started an hour; most often: shares a with N)" in held
    assert "merge line (2 handed off and not merged at the end" in held
    assert "ticks (1 of 2 failed: cannot read the open pull requests)" in held


def test_a_stage_with_work_still_inside_its_own_time_is_not_named() -> None:
    rows = events(
        *((0, "ticket-opened", {"number": n}) for n in range(1, 4)),
        (0, "tick", {"exit": 0, "seconds": 1, "started": [1, 2, 3]}),
        *((60, "worker-started", {"number": n}) for n in (1, 2)),
        *((700, "ready", {"number": n}) for n in (1, 2)),
        *((1000, "handed-off", {"number": n}) for n in (1, 2)),
        # Started five minutes before the end; a worker takes ten.
        (3300, "worker-started", {"number": 3}),
    )
    pulls = [{"number": n, "merged_at": START + 1200} for n in (1, 2)]

    passed, line = load_trial.verdict(measured(rows, pulls=pulls), 20)

    assert not passed
    held = line.split("held back by: ", 1)[1]
    assert held.startswith("starts (3.0 tickets started an hour)")
    assert "workers" not in held and "reviewers" not in held and "merge line" not in held


def test_a_trial_stopped_while_its_tickets_opened_reports_them_and_passes_nothing(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "trial"
    folder.mkdir()
    opening = START - 30
    rows = events(*[(-30 + n, "ticket-opened", {"number": n, "shared": False}) for n in (1, 2, 3)])
    (folder / "events.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    load_trial.write_settings(folder, {
        "repository": REPOSITORY, "opening": opening, "end": START, "hours": 2,
        "ended": "stopped by hand while its tickets opened", "tick_seconds": 180,
        "tickets": {str(n): {"index": n} for n in (1, 2, 3)},
    })
    load_trial._write_json(folder / "collected.json", {
        "pulls": [{"number": n, "merged_at": None} for n in (1, 2, 3)], "runs": [], "requests": []})

    code = load_trial.report(folder, 0.1)

    assert code == 1
    numbers = json.loads((folder / "report.json").read_text())
    assert numbers["tickets"] == 3 and numbers["merges"] == 0
    text = (folder / "report.md").read_text()
    assert "ended: stopped by hand while its tickets opened" in text
    assert "only a run that kept to its time or merged every ticket can pass" in text


def test_a_run_whose_tickets_were_closed_unmerged_passes_nothing() -> None:
    """Closed by hand, or by a second run on the repository: no ticket left open is not a whole
    run, however fast the few merges came."""
    rows = events(*[(-60, "ticket-opened", {"number": n, "shared": False}) for n in range(1, 11)])
    pulls = [{"number": n, "merged_at": START + 60 * n} for n in range(1, 6)]
    numbers = measured(rows, end=START + 600, pulls=pulls + [
        {"number": n, "merged_at": None} for n in range(6, 11)])

    passed, line = load_trial.verdict(numbers, 20, "no ticket left open")

    assert numbers["merges_per_hour"] == 30
    assert not passed and line.startswith("fail: 30.0 merges an hour"), line
    assert load_trial.verdict(numbers, 20, "every ticket merged")[0]


def test_a_second_ctrl_c_waits_for_what_a_stop_finishes() -> None:
    with load_trial._unstoppable():
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(0.1)
    with pytest.raises(KeyboardInterrupt):
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(1)


def test_the_written_report_has_every_part(tmp_path: Path) -> None:
    rows = events(
        (0, "ticket-opened", {"number": 1}),
        (0, "tick", {"exit": 0, "seconds": 1, "started": [1], "window": 4, "line": 0}),
        (100, "ready", {"number": 1}),
    )
    numbers = measured(
        rows,
        pulls=[{"number": 1, "merged_at": START + 700}],
        requests=[{"at": START + 1, "program": "tick", "requests": 2}],
        runs=[{"created_at": START + 5}],
    )

    text = load_trial.render(numbers, REPOSITORY, 20)

    for part in (
        "# Load trial of example/trial-app",
        "## Merges",
        "## Ready to merged",
        "## Starts",
        "## Ticks",
        "## Merge window",
        "## GitHub API calls",
        "## CI",
        "fail: 1.0 merges an hour against a target of 20",
    ):
        assert part in text


# The stand-in model.


def prepared_ticket(
    setup: Setup, folder: Path, number: int = 3, worktree: Path | None = None
) -> load_trial.Ticket:
    """One opened ticket of a trial, its branch pushed and its worktree made, as a tick makes it."""
    [ticket] = load_trial.plan(1, 0.0, run="r1")
    setup.git("commit", "-q", "--allow-empty", "-m", "seed")
    setup.git("push", "-q", "origin", "HEAD:main")
    setup.git("push", "-q", "origin", "HEAD:refs/heads/ticket/trial-r1-001")
    github = {"next": number + 1, "labels": ["workflow"], "reviews": {}, "runs": [],
              "pending_checks": 0, "pulls": {str(number): {
                  "number": number, "title": "t", "body": "b", "draft": True,
                  "head": {"ref": "ticket/trial-r1-001"}, "base": {"ref": "main"},
                  "labels": ["workflow"], "state": "open", "merged_at": None}}}
    (setup.root / "github.json").write_text(json.dumps(github))
    load_trial.write_settings(
        folder,
        {
            "repository": REPOSITORY,
            "worker_seconds": 0,
            "reviewer_seconds": 0,
            "poll_seconds": 0,
            "check_wait_seconds": 60,
            "ci_result": "CI result",
            "tickets": {str(number): {"index": 1, "path": ticket.path, "slot": None,
                                      "branch": "ticket/trial-r1-001"}},
        },
    )
    setup.git("worktree", "add", "-q", "-B", "ticket/trial-r1-001",
              str(worktree or setup.root / "worktree"), "origin/ticket/trial-r1-001")
    return ticket


def model(
    setup: Setup,
    folder: Path,
    *words: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    typed: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "load_trial.py"), "model", "--trial", str(folder),
         *words],
        cwd=cwd or setup.root / "worktree",
        env={**setup.env, "WORKFLOW_SESSION": "ticket-3", **(env or {})},
        input=typed,
        stdin=subprocess.DEVNULL if typed is None else None,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_stand_in_worker_changes_its_file_pushes_and_marks_ready(setup: Setup) -> None:
    folder = setup.root / "trial"
    ticket = prepared_ticket(setup, folder)

    done = model(setup, folder, "--effort", "medium", "--remote-control", "trial-ticket-3",
                 "Implement pull request 3 by the rules of AGENTS.md as it is on main")

    assert done.returncode == 0, done.stderr
    # The address `session start` waits for, then a screen the tick reads as finished and idle.
    assert "https://claude.ai/code/session_" in done.stdout
    screen = done.stdout.rsplit("\x1b[2J", 1)[1]
    assert "● worker finished\n" in screen
    assert "esc to interrupt" not in screen
    pushed = setup.git("show", "ticket/trial-r1-001:" + ticket.path, cwd=setup.origin)
    assert pushed == "ticket 1"
    assert setup.github()["pulls"]["3"]["draft"] is False
    kinds = [row["event"] for row in load_trial.Events(folder).read()]
    assert kinds == ["worker-started", "ready"]


def test_the_stand_in_ends_its_turn_through_the_stop_hook_as_claude_does(setup: Setup) -> None:
    folder = setup.root / "trial"
    worktree = setup.checkout / ".claude" / "worktrees" / "ticket-3"
    prepared_ticket(setup, folder, worktree=worktree)
    # The real `notify`, through the real launcher: it is what marks a session idle for the tick.
    real = setup.root / "real-bin"
    real.mkdir()
    (real / "shipline").symlink_to(LAUNCHER)

    done = model(setup, folder, "--effort", "medium", "--remote-control", "trial-ticket-3",
                 "Implement pull request 3", cwd=worktree,
                 env={"PATH": f"{real}:{setup.env['PATH']}", "SHIPLINE_REPO": str(setup.checkout)})

    assert done.returncode == 0, done.stderr
    notes = worktree / ".local" / "workflow"
    assert (notes / "ticket-3.idle").exists()
    assert (notes / "ticket-3.stop-message").read_text() == "worker finished\n"


def test_what_is_typed_into_the_stand_in_starts_a_turn_that_ends_as_the_last(setup: Setup) -> None:
    folder = setup.root / "trial"
    prepared_ticket(setup, folder)

    done = model(setup, folder, "--effort", "medium", "--remote-control", "trial-ticket-3",
                 "Implement pull request 3", typed="Are you finished?\n")

    assert done.returncode == 0, done.stderr
    assert setup.calls("shipline notify") == [
        "shipline notify Stop for ticket-3",
        "shipline notify UserPromptSubmit for ticket-3",
        "shipline notify Stop for ticket-3",
    ]
    assert done.stdout.rsplit("\x1b[2J", 1)[1].count("● worker finished") == 1


def test_the_stand_in_worker_of_a_ready_pull_request_finishes_without_building(setup: Setup) -> None:
    folder = setup.root / "trial"
    prepared_ticket(setup, folder)
    github = setup.github()
    github["pulls"]["3"]["draft"] = False
    (setup.root / "github.json").write_text(json.dumps(github))

    done = model(setup, folder, "--effort", "medium", "--remote-control", "trial-ticket-3",
                 "Implement pull request 3")

    assert done.returncode == 0, done.stderr
    assert "● worker finished\n" in done.stdout
    assert setup.git("rev-list", "--count", "ticket/trial-r1-001", cwd=setup.origin) == "1"
    assert setup.calls("gh pr ready") == []


def test_the_stand_in_reviewer_waits_for_checks_then_passes_and_hands_off(setup: Setup) -> None:
    folder = setup.root / "trial"
    prepared_ticket(setup, folder)
    github = setup.github()
    github["pulls"]["3"]["draft"] = False
    github["pending_checks"] = 2
    github["reviews"]["3"] = [{"body": "<!-- workflow-review round=1 result=sent-back -->",
                               "commit_id": "x", "state": "COMMENTED"}]
    (setup.root / "github.json").write_text(json.dumps(github))
    head = setup.git("rev-parse", "origin/ticket/trial-r1-001")

    done = model(setup, folder, "--effort", "medium", "--remote-control", "trial-review-3",
                 "Review pull request 3 by the rules of AGENTS.md as it is on main")

    assert done.returncode == 0, done.stderr
    assert "● review finished\n" in done.stdout.rsplit("\x1b[2J", 1)[1]
    assert len(setup.calls(f"gh api repos/{REPOSITORY}/commits/{head}/check-runs")) == 3
    review = setup.github()["reviews"]["3"][-1]
    assert review["body"].startswith("<!-- workflow-review round=2 result=passed -->")
    assert review["commit_id"] == head
    assert setup.calls("shipline merge-when-current --handoff 3")
    kinds = [row["event"] for row in load_trial.Events(folder).read()]
    assert kinds == ["reviewer-started", "review-passed", "handed-off"]


def test_the_stand_in_reviewer_of_a_conflict_resolution_names_the_head_it_extends(
    setup: Setup,
) -> None:
    folder = setup.root / "trial"
    prepared_ticket(setup, folder)
    github = setup.github()
    github["pulls"]["3"]["draft"] = False
    (setup.root / "github.json").write_text(json.dumps(github))
    passed = "a" * 40

    done = model(setup, folder, "--effort", "high", "--remote-control", "trial-review-3",
                 f"Review conflict resolution for pull request 3 extending passed head {passed} "
                 "in files shared/one.txt by the rules of AGENTS.md as it is on main")

    assert done.returncode == 0, done.stderr
    body = setup.github()["reviews"]["3"][-1]["body"]
    assert body.startswith("<!-- workflow-review round=1 result=passed -->\n")
    assert f"\n<!-- workflow-conflict extends={passed} -->\n" in body + "\n"


def test_a_stand_in_whose_checks_never_finish_says_so_and_does_not_finish(setup: Setup) -> None:
    folder = setup.root / "trial"
    prepared_ticket(setup, folder)
    settings = json.loads((folder / "trial.json").read_text())
    settings["check_wait_seconds"] = 0
    load_trial.write_settings(folder, settings)
    github = setup.github()
    github["pulls"]["3"]["draft"] = False
    github["pending_checks"] = 100
    (setup.root / "github.json").write_text(json.dumps(github))

    done = model(setup, folder, "--effort", "medium", "--remote-control", "trial-review-3",
                 "Review pull request 3")

    assert done.returncode == 0, done.stderr
    screen = done.stdout.rsplit("\x1b[2J", 1)[1]
    assert "review finished" not in screen
    assert "CI result" in screen
    [failed] = [row for row in load_trial.Events(folder).read() if row["event"] == "model-failed"]
    assert "CI result" in failed["reason"]
    # Nothing handed off; the turn ends blocked, as Claude's would.
    assert setup.calls("shipline") == ["shipline notify Stop for ticket-3"]


def test_the_stand_in_answers_the_tick_s_files_question_and_its_agent_list(setup: Setup) -> None:
    folder = setup.root / "trial"
    ticket = prepared_ticket(setup, folder)

    files = model(setup, folder, "-p", "--model", "haiku", "--tools", "",
                  f"The description of the change:\n{load_trial.ticket_body(ticket, 1)}")
    agents = model(setup, folder, "agents", "--json")
    message = model(setup, folder, "-p", "--output-format", "stream-json", "a message")

    assert files.stdout.split() == [ticket.path]
    assert json.loads(agents.stdout) == []
    assert json.loads(message.stdout.splitlines()[-1])["is_error"] is False


# A tiny run.


def test_a_tiny_run_of_ten_tickets_merges_them_all_and_writes_the_report(setup: Setup) -> None:
    done = tiny_run(setup, "--hours", "0.05", "--target-merges-per-hour", "1")

    assert done.returncode == 0, done.stdout + done.stderr
    trial = setup.root / "trial"
    # The repository was seeded once, as the trial's own, with its quick CI.
    assert setup.git("show", "main:load-trial.json", cwd=setup.origin)
    assert setup.git("show", "main:.github/workflows/ci.yml", cwd=setup.origin)
    github = setup.github()
    assert github["labels"] == ["workflow"]
    pulls = github["pulls"].values()
    assert len(pulls) == 10
    assert all(pull["state"] == "closed" and pull["merged_at"] for pull in pulls)
    assert sum("shared/" in pull["body"] for pull in pulls) == 2
    # Ticks went on until every ticket merged, each run with the stand-in model first on its PATH
    # and the trial's checkout named.
    assert 10 <= len(setup.calls("tick")) <= 16
    report = (trial / "report.md").read_text()
    assert "ended: every ticket merged" in report
    assert "pass: " in report and "merges an hour against a target of 1" in report
    numbers = json.loads((trial / "report.json").read_text())
    assert numbers["merges"] == 10
    assert numbers["starts"]["tickets"] == 10
    assert numbers["ready_to_merged"]["count"] == 10
    assert any(caller == "load-trial" for caller, *_ in numbers["github"]["callers"])
    assert numbers["ci"]["runs"] == 20
    # Read from the tick's start-status.json, as ticket_starts.py notes them.
    assert ["shares shared/one.txt with N", 9] in numbers["waits"]
    assert done.stdout.splitlines()[-1].startswith("pass: ")


def test_each_tick_runs_with_the_stand_in_the_trial_s_usage_and_the_shipline_under_trial(
    setup: Setup,
) -> None:
    done = tiny_run(setup, "--hours", "0.0005")

    assert done.returncode == 0, done.stdout + done.stderr
    env = json.loads((setup.root / "tick-env.json").read_text())
    trial = setup.root / "trial"
    assert env["PATH"].split(os.pathsep)[0] == str(trial / "bin")
    assert "load_trial.py model --trial" in (trial / "bin" / "claude").read_text()
    assert env["SHIPLINE_REPO"] == str(setup.checkout)
    assert env["SHIPLINE_PIN"] == subprocess.run(
        ["git", "-C", str(SCRIPTS), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    assert env["WORKFLOW_WORKER_PROGRAM"] == "claude"
    usage = subprocess.run(
        ["bash", str(SCRIPTS / "usage")], capture_output=True, text=True,
        env={**setup.env, "WORKFLOW_USAGE_CACHE": env["WORKFLOW_USAGE_CACHE"],
             "SHIPLINE_REPO": str(setup.checkout)},
    )
    assert [line.split()[:2] for line in usage.stdout.splitlines()] == [
        ["five_hour", "0"], ["seven_day", "0"]
    ]
    # The day's metrics run and analyst are no part of a ticket's load, nor of a trial's.
    assert env["WORKFLOW_METRICS_DAILY_AT"] == env["WORKFLOW_ANALYST_DAILY_AT"] == ""


def test_a_run_stops_at_its_time_and_fails_its_target(setup: Setup) -> None:
    (setup.root / "hold-starts").touch()

    done = tiny_run(setup, "--hours", "0.001", "--target-merges-per-hour", "20")

    assert done.returncode == 1, done.stdout + done.stderr
    report = (setup.root / "trial" / "report.md").read_text()
    assert "ended: time is up" in report
    last = done.stdout.splitlines()[-1]
    assert last.startswith("fail: 0.0 merges an hour against a target of 20; held back by: starts")
    assert "the machine has had room for N minutes, not N" in last


def test_a_start_status_the_tick_did_not_write_is_not_counted_again(setup: Setup) -> None:
    folder = setup.root / "trial"
    folder.mkdir()
    notes = setup.checkout / ".local" / "workflow"
    notes.mkdir(parents=True)
    (notes / "start-status.json").write_text(json.dumps({"5": "5 waits: shares a with 4"}))
    os.utime(notes / "start-status.json", (1_000_000_000, 1_000_000_000))
    quiet = setup.root / "quiet-tick"
    quiet.write_text("#!/bin/bash\necho 'session ticket-9 waits: memory is short; the next tick tries this start again' >&2\n")
    quiet.chmod(0o755)
    events = load_trial.Events(folder)

    old = os.environ.get("SHIPLINE_LOAD_TRIAL_TICK")
    os.environ["SHIPLINE_LOAD_TRIAL_TICK"] = str(quiet)
    try:
        load_trial.tick(folder, setup.checkout, setup.bin, 0, events, None)
        (notes / "start-status.json").write_text(json.dumps({"5": "5 waits: shares a with 4"}))
        load_trial.tick(folder, setup.checkout, setup.bin, 1, events, None)
    finally:
        if old is None:
            os.environ.pop("SHIPLINE_LOAD_TRIAL_TICK")
        else:
            os.environ["SHIPLINE_LOAD_TRIAL_TICK"] = old

    first, second = (row["waits"] for row in events.read())
    assert first == ["session ticket-9 waits: memory is short; the next tick tries this start again"]
    assert second == [*first, "5 waits: shares a with 4"]


def test_the_trial_s_tick_reads_no_configuration_or_repository_of_the_caller_s(setup: Setup) -> None:
    done = tiny_run(setup, "--hours", "0.0005", env={"SHIPLINE_CONFIG": "/elsewhere/shipline.json",
                                                    "GH_REPO": "example/real-app"})

    assert done.returncode == 0, done.stdout + done.stderr
    env = json.loads((setup.root / "tick-env.json").read_text())
    assert env["SHIPLINE_CONFIG"] is None and env["GH_REPO"] is None


def test_a_run_closes_the_tickets_an_earlier_run_left_open_before_it_opens_its_own(
    setup: Setup,
) -> None:
    (setup.root / "hold-starts").touch()
    first = tiny_run(setup, "--hours", "0.0005")
    assert first.returncode == 0, first.stdout + first.stderr
    (setup.root / "hold-starts").unlink()
    (setup.root / "trial").rename(setup.root / "first-trial")
    github = setup.github()
    # A pull request that is not a trial's ticket is left as it is.
    github["pulls"]["99"] = {**github["pulls"]["1"], "number": 99, "head": {"ref": "feature"}}
    (setup.root / "github.json").write_text(json.dumps(github))

    second = tiny_run(setup, "--hours", "0.05")

    assert second.returncode == 0, second.stdout + second.stderr
    pulls = setup.github()["pulls"]
    assert all(pulls[str(n)]["state"] == "closed" and pulls[str(n)]["merged_at"] is None
               for n in range(1, 11))
    assert pulls["99"]["state"] == "open"
    trial = setup.root / "trial"
    closed = [row["number"] for row in load_trial.Events(trial).read()
              if row["event"] == "earlier-ticket-closed"]
    assert sorted(closed) == list(range(1, 11))
    assert json.loads((trial / "report.json").read_text())["merges"] == 10


def test_a_failing_tick_is_counted_and_the_run_goes_on(setup: Setup) -> None:
    (setup.root / "tick-fails").touch()

    done = tiny_run(setup, "--hours", "0.0005")

    assert done.returncode == 0, done.stdout + done.stderr
    numbers = json.loads((setup.root / "trial" / "report.json").read_text())
    assert numbers["ticks"]["failed"] == numbers["ticks"]["count"] >= 1
    assert numbers["ticks"]["why"] == [
        ["tick: cannot read the open pull requests", numbers["ticks"]["count"]]
    ]


def test_a_created_repository_is_private_and_the_login_s_own(setup: Setup) -> None:
    done = setup.run(
        "run", "--create", REPOSITORY, "--checkout", str(setup.checkout),
        "--folder", str(setup.root / "trial"), "--tickets", "2", "--worker-minutes", "0",
        "--reviewer-minutes", "0", "--tick-seconds", "0", "--open-seconds", "0",
        "--poll-seconds", "0", "--hours", "0.05",
    )

    assert done.returncode == 0, done.stdout + done.stderr
    [created] = setup.calls("gh api -X POST user/repos")
    assert created.split()[5:] == ["-f", "name=trial-app", "-F", "private=true"]
    assert setup.github()["pulls"]["1"]["state"] == "closed"


def test_a_failed_read_of_the_open_tickets_ends_no_run(setup: Setup) -> None:
    (setup.root / "fail-open-list").touch()

    done = tiny_run(setup, "--hours", "0.0005")

    assert done.returncode == 0, done.stdout + done.stderr
    trial = setup.root / "trial"
    assert "ended: time is up" in (trial / "report.md").read_text()
    failed = [row for row in load_trial.Events(trial).read() if row["event"] == "trial-read-failed"]
    assert failed and "HTTP 502" in failed[0]["reason"]


def test_a_repository_that_is_not_a_trial_s_is_refused(setup: Setup) -> None:
    (setup.checkout / "README.md").write_text("an application\n")
    setup.git("add", "-A")
    setup.git("commit", "-qm", "an application")
    setup.git("push", "-q", "origin", "HEAD:main")

    done = tiny_run(setup, "--hours", "0.01")

    assert done.returncode == 2
    assert "not a load trial's repository" in done.stderr
    assert not (setup.root / "github.json").exists() or setup.github()["pulls"] == {}
    assert setup.calls("tick") == []


def test_a_repository_with_another_default_branch_is_refused(setup: Setup) -> None:
    (setup.checkout / "README.md").write_text("an application\n")
    setup.git("add", "-A")
    setup.git("commit", "-qm", "an application")
    setup.git("push", "-q", "origin", "HEAD:refs/heads/master")

    done = tiny_run(setup, "--hours", "0.01")

    assert done.returncode == 2
    assert "not a load trial's repository" in done.stderr
    assert setup.git("ls-remote", "--heads", str(setup.origin)).endswith("refs/heads/master")
    assert setup.calls("gh api -X POST") == []


def test_a_run_stopped_by_hand_ends_the_tick_that_was_running(setup: Setup) -> None:
    import signal
    import time

    tick = setup.bin / "slow-tick"
    pid = setup.root / "tick.pid"
    tick.write_text(f"#!/bin/bash\necho $$ > {pid}\nexec sleep 100\n")
    tick.chmod(0o755)
    trial = subprocess.Popen(
        [sys.executable, "-B", str(SCRIPTS / "load_trial.py"), "run", "--repository", REPOSITORY,
         "--checkout", str(setup.checkout), "--folder", str(setup.root / "trial"),
         "--tickets", "2", "--open-seconds", "0", "--hours", "1"],
        cwd=setup.root, env={**setup.env, "SHIPLINE_LOAD_TRIAL_TICK": str(tick)},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 60
        while not pid.exists() or not pid.read_text().strip():
            assert time.monotonic() < deadline and trial.poll() is None, trial.communicate()
            time.sleep(0.1)
        trial.send_signal(signal.SIGINT)
        trial.communicate(timeout=60)
    finally:
        trial.kill()
    ticking = int(pid.read_text())

    assert "ended: stopped by hand" in (setup.root / "trial" / "report.md").read_text()
    try:
        os.kill(ticking, 0)
    except ProcessLookupError:
        return
    os.kill(ticking, 9)
    pytest.fail("the tick that was running when the run was stopped is still running")


def test_a_trial_named_for_another_repository_than_its_checkout_s_writes_nothing_to_it(
    setup: Setup,
) -> None:
    done = setup.run(
        "run", "--repository", "example/other-app", "--checkout", str(setup.checkout),
        "--folder", str(setup.root / "trial"), "--tickets", "10", "--hours", "0.01",
        "--open-seconds", "0",
    )

    assert done.returncode == 2, done.stdout + done.stderr
    assert setup.calls("gh api -X POST") == []
    assert setup.calls("tick") == []


def test_a_trial_s_repository_seeded_for_another_name_is_refused(setup: Setup) -> None:
    for path, text in load_trial.seed("example/other-app").items():
        (setup.checkout / path).parent.mkdir(parents=True, exist_ok=True)
        (setup.checkout / path).write_text(text)
    setup.git("add", "-A")
    setup.git("commit", "-qm", "a trial seeded for another repository")
    setup.git("push", "-q", "origin", "HEAD:main")

    done = tiny_run(setup, "--hours", "0.01")

    assert done.returncode == 2, done.stdout + done.stderr
    assert "example/other-app" in done.stderr
    assert setup.calls("gh api -X POST") == []
    assert setup.calls("tick") == []


@pytest.mark.parametrize("given", [("--tickets", "0"), ("--shared", "1.5"), ("--hours", "0")])
def test_a_run_given_what_cannot_be_run_is_refused_before_anything_is_written(
    setup: Setup, given: tuple[str, str]
) -> None:
    done = tiny_run(setup, *given)

    assert done.returncode == 2, done.stdout + done.stderr
    assert setup.git("ls-remote", "--heads", str(setup.origin)) == ""
    assert setup.calls("gh") == []


def test_a_ticket_whose_creation_answered_with_an_error_is_found_by_its_branch(setup: Setup) -> None:
    (setup.root / "fail-after-creating").touch()

    done = tiny_run(setup, "--hours", "0.05")

    assert done.returncode == 0, done.stdout + done.stderr
    assert len(setup.github()["pulls"]) == 10
    numbers = json.loads((setup.root / "trial" / "report.json").read_text())
    assert numbers["tickets"] == numbers["merges"] == 10


def test_a_failed_read_at_the_end_leaves_a_report_to_write_later(setup: Setup) -> None:
    (setup.root / "fail-runs").touch()

    done = tiny_run(setup, "--hours", "0.05")

    assert done.returncode == 2, done.stdout + done.stderr
    assert "shipline load-trial report" in done.stderr
    trial = setup.root / "trial"
    assert json.loads((trial / "trial.json").read_text())["ended"] == "every ticket merged"
    (setup.root / "fail-runs").unlink()

    again = setup.run("report", str(trial))

    assert again.returncode == 0, again.stderr
    assert json.loads((trial / "report.json").read_text())["merges"] == 10


def test_a_github_call_that_timed_out_is_a_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    import github_budget

    def hangs(*arguments: str, **given: object) -> None:
        raise subprocess.TimeoutExpired(["gh", *arguments], 30)

    monkeypatch.setattr(github_budget, "call", hangs)

    with pytest.raises(load_trial.Refused, match="timed out"):
        load_trial.gh("api", "repos/example/trial-app/pulls?state=open")


def test_a_second_run_on_the_same_repository_opens_tickets_of_its_own(setup: Setup) -> None:
    first = tiny_run(setup, "--hours", "0.05")
    assert first.returncode == 0, first.stdout + first.stderr
    shutil.rmtree(setup.root / "trial")

    second = tiny_run(setup, "--hours", "0.05")

    assert second.returncode == 0, second.stdout + second.stderr
    assert len(setup.github()["pulls"]) == 20
    numbers = json.loads((setup.root / "trial" / "report.json").read_text())
    assert numbers["merges"] == 10
    # The first run's CI runs are older than the second's start.
    assert numbers["ci"]["runs"] == 20


def test_the_report_is_written_again_from_a_trial_s_folder(setup: Setup) -> None:
    done = tiny_run(setup, "--hours", "0.05")
    assert done.returncode == 0, done.stdout + done.stderr
    (setup.root / "trial" / "report.md").unlink()

    again = setup.run("report", str(setup.root / "trial"), "--target-merges-per-hour", "100000")

    assert again.returncode == 1, again.stderr
    assert "fail: " in (setup.root / "trial" / "report.md").read_text()


def test_shipline_names_the_load_trial() -> None:
    done = subprocess.run(
        ["bash", str(LAUNCHER), "load-trial", "--help"], capture_output=True, text=True,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert "run" in done.stdout and "report" in done.stdout
