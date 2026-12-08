"""Breaking tests for pull request 127: the tick reads open pull requests in pages.

GitHub is a stand-in: a small HTTP server in the test that the real `gh` reaches as
`github.localhost` through `HTTP_PROXY`. It answers the GraphQL list query with a key cursor, as
GitHub does, and can fail, hang, repeat or end a page, or change the open pull requests between
pages. The reference is the real `gh pr list --state open --limit 1000 --json FIELDS` against
the same stand-in: the single call the snapshot replaces.

Attacks: a page that fails once and then succeeds; a page that times out; a cursor that repeats
or ends early; pull requests opened or closed between pages; a snapshot whose fields differ
from the single-call snapshot; the budget wait coming before a page; 300 and 1,000 open pull
requests; two listings at once and a re-run after a failed one.
"""

import base64
import fcntl
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SNAPSHOT = _ROOT / "scripts/workflow/tick_snapshot.py"
_FIELDS = (
    "number,isDraft,baseRefName,headRefOid,headRefName,statusCheckRollup,mergeable,"
    "mergeStateStatus,state,labels,body"
)
_GH = shutil.which("gh")
# Environment prerequisite: the real gh, which GitHub-hosted runners have.
pytestmark = pytest.mark.skipif(_GH is None, reason="gh is not installed")  # noqa: TID251
# 210 open pull requests took 13 to 15 s in one call when GitHub was quick (the ticket), and
# more than 30 s when it was slower.
_QUICK = 15 / 210
_SLOW = 30 / 210


def _node(number: int) -> dict[str, Any]:
    """An open pull request as GitHub's GraphQL gives it, in one of many shapes."""
    kind = number % 9
    check = {
        "__typename": "CheckRun",
        "name": "CI result",
        "checkSuite": {"workflowRun": {"workflow": {"name": "CI"}}},
        "status": "COMPLETED",
        "conclusion": "SUCCESS",
        "startedAt": "2026-12-01T10:00:00Z",
        "completedAt": "2026-12-01T10:05:00Z",
        "detailsUrl": f"https://example.invalid/runs/{number}",
    }
    contexts: list[Any] = [check]
    if kind == 1:
        contexts.append(
            {
                "__typename": "CheckRun",
                "name": "CI: part 1 of 8",
                "checkSuite": None,
                "status": "IN_PROGRESS",
                "conclusion": None,
                "startedAt": None,
                "completedAt": None,
                "detailsUrl": None,
            }
        )
    if kind == 2:
        contexts += [
            {
                "__typename": "StatusContext",
                "context": "example-app/deploy",
                "state": "PENDING",
                "targetUrl": None,
                "createdAt": "2026-12-01T10:01:00Z",
                "description": None,
            },
            {
                "__typename": "CheckRun",
                "name": "lint",
                "checkSuite": {"workflowRun": {"workflow": {"name": None}}},
                "status": "QUEUED",
                "conclusion": "",
                "startedAt": "2026-12-01T10:00:00Z",
                "completedAt": None,
                "detailsUrl": "",
            },
        ]
    rollup: Any = {
        "nodes": [
            {
                "commit": {
                    "statusCheckRollup": {
                        "contexts": {
                            "nodes": contexts,
                            "pageInfo": {"hasNextPage": False, "endCursor": "Y3Vyc29y"},
                        }
                    }
                }
            }
        ]
    }
    if kind == 3:
        rollup = {"nodes": [{"commit": {"statusCheckRollup": None}}]}
    if kind == 4:
        rollup = {"nodes": []}
    if kind == 5:
        rollup = {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": []}}}}]}
    labels = [
        {"id": f"LA_{number}", "name": "workflow", "description": None, "color": "ededed"},
        {"id": f"LB_{number}", "name": "priority: high", "description": "First", "color": "b60205"},
    ][: kind % 3]
    return {
        "number": number,
        "isDraft": kind in (0, 4, 7),
        "baseRefName": "main" if kind != 6 else "release/1",
        "headRefOid": f"{number:040x}",
        "headRefName": f"ticket/example-{number}",
        "statusCheckRollup": rollup,
        "mergeable": ("MERGEABLE", "CONFLICTING", "UNKNOWN")[kind % 3],
        "mergeStateStatus": ("CLEAN", "BLOCKED", "DIRTY", "UNKNOWN")[kind % 4],
        "state": "OPEN",
        "labels": {"nodes": labels, "totalCount": len(labels)},
        "body": None if kind == 8 else f"## Task\n\nTicket {number} for example-app, ü \"q\".\n",
    }


def _cursor(number: int) -> str:
    return base64.b64encode(f"cursor:v2:{number}".encode()).decode()


def _uncursor(cursor: str) -> int:
    return int(base64.b64decode(cursor).decode().removeprefix("cursor:v2:"))


class FakeGitHub:
    """GitHub's GraphQL list of open pull requests, newest first, with a key cursor.

    `fault(ask)` may change how a page of the snapshot is answered (never `gh pr list`'s):
    {"status": 502}, {"errors": text}, {"sleep": seconds}, {"repeat": True} (the cursor is
    ignored), {"stuck": True} (the same page and cursor every time), {"end": True} (no next
    page), {"null_cursor": True}, {"headers": {...}}. `between(ask)` runs after a page is
    answered. `per_pull` is GitHub's seconds for each pull request of a page."""

    def __init__(self, count: int) -> None:
        self.open: dict[int, dict[str, Any]] = {n: _node(n) for n in range(1, count + 1)}
        self.fault: Callable[[dict[str, Any]], dict[str, Any] | None] = lambda ask: None
        self.between: Callable[[dict[str, Any]], None] = lambda ask: None
        self.per_pull = 0.0
        self.offset_cursor = False
        self.asks: list[dict[str, Any]] = []
        self.lists: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_: Any) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                request = json.loads(self.rfile.read(length))
                status, headers, body = server.answer(request, dict(self.headers))
                out = json.dumps(body).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(out)))
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.write(out)
                except OSError:
                    pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.address = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def numbers(self) -> list[int]:
        with self.lock:
            return sorted(self.open, reverse=True)

    def open_pull(self, number: int) -> None:
        with self.lock:
            self.open[number] = _node(number)

    def close_pull(self, number: int) -> None:
        with self.lock:
            self.open.pop(number, None)

    def answer(
        self, request: dict[str, Any], headers: dict[str, str]
    ) -> tuple[int, dict[str, str], dict[str, Any]]:
        query = request.get("query", "")
        variables = request.get("variables") or {}
        if "pullRequests(" not in query:
            return 400, {}, {"message": "unexpected query"}
        size = int(variables["limit"])
        after = variables.get("endCursor")
        single = "$baseBranch" in query
        fault: dict[str, Any] = {}
        ask: dict[str, Any] = {}
        if not single:
            with self.lock:
                ask = {
                    "index": len(self.asks) + 1,
                    "after": after,
                    "size": size,
                    "began": time.monotonic(),
                    "query": query,
                    "variables": variables,
                    "headers": headers,
                }
                self.asks.append(ask)
            fault = self.fault(ask) or {}
        else:
            with self.lock:
                self.lists.append({"query": query, "variables": variables, "headers": headers})
        if "sleep" in fault:
            time.sleep(fault["sleep"])
        if fault.get("status"):
            return fault["status"], {}, {"message": "Server Error"}
        if fault.get("errors"):
            return 200, {}, {"data": None, "errors": [{"message": fault["errors"]}]}
        with self.lock:
            ordered = sorted(self.open, reverse=True)
            if fault.get("repeat") or fault.get("stuck") or after is None:
                start = 0
            elif self.offset_cursor:
                start = _uncursor(after)
            else:
                start = next(
                    (i for i, n in enumerate(ordered) if n < _uncursor(after)), len(ordered)
                )
            chosen = ordered[start : start + size]
            nodes = [json.loads(json.dumps(self.open[n])) for n in chosen]
            more = start + size < len(ordered)
        time.sleep(self.per_pull * len(nodes))
        if self.offset_cursor:
            cursor = _cursor(start + len(nodes)) if nodes else None
        else:
            cursor = _cursor(chosen[-1]) if chosen else None
        if fault.get("stuck"):
            more = True
            cursor = after or cursor
        if fault.get("end"):
            more = False
        if fault.get("more"):
            more = True
        if fault.get("null_cursor"):
            cursor = None
        body = {
            "data": {
                "repository": {
                    "pullRequests": {
                        "totalCount": len(ordered),
                        "nodes": nodes,
                        "pageInfo": {"hasNextPage": more, "endCursor": cursor},
                    }
                }
            }
        }
        if ask:
            ask["ended"] = time.monotonic()
            self.between(ask)
        return 200, fault.get("headers", {}), body


@pytest.fixture
def github() -> Iterator[Callable[[int], FakeGitHub]]:
    made: list[FakeGitHub] = []

    def make(count: int) -> FakeGitHub:
        server = FakeGitHub(count)
        made.append(server)
        return server

    yield make
    for server in made:
        server.close()


@pytest.fixture
def home() -> Iterator[Path]:
    # On a drive that allows running programs, as `programs_folder` says of `tmp_path` in CI.
    folder = Path(tempfile.mkdtemp(prefix="break-127-"))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _env(home: Path, server: FakeGitHub, **extra: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GH_", "GITHUB_", "WORKFLOW_"))
        and key.lower() not in ("http_proxy", "https_proxy", "no_proxy", "all_proxy")
    }
    env.update(
        HOME=str(home),
        GH_CONFIG_DIR=str(home / "gh-config"),
        GH_HOST="github.localhost",
        GH_REPO="github.localhost/example-org/example-app",
        GH_TOKEN="example-token",
        GH_ENTERPRISE_TOKEN="example-token",
        GH_PROMPT_DISABLED="1",
        GH_NO_UPDATE_NOTIFIER="1",
        HTTP_PROXY=server.address,
        http_proxy=server.address,
        NO_PROXY="",
        no_proxy="",
        WORKFLOW_GITHUB_RAW_GH=str(Path(str(_GH)).resolve()),
        PYTHONDONTWRITEBYTECODE="1",
    )
    env.update(extra)
    return env


def _single(home: Path, server: FakeGitHub) -> dict[str, Any]:
    """What the single call the snapshot replaces gives of the same pull requests."""
    done = subprocess.run(
        [str(_GH), "pr", "list", "--state", "open", "--limit", "1000", "--json", _FIELDS],
        capture_output=True,
        text=True,
        timeout=120,
        env=_env(home, server),
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return {str(pull["number"]): pull for pull in json.loads(done.stdout)}


# Runs `tick_snapshot.py` as the tick does, with its limits set, and also prints the list
# `listed()` gave in order, so a pull request counted twice shows.
_RUN = """
import json, sys
sys.path.insert(0, sys.argv[1])
import tick_snapshot
for pair in sys.argv[4:]:
    name, value = pair.split("=")
    setattr(tick_snapshot, name, float(value))
listed = tick_snapshot.listed
def recorded():
    pulls = listed()
    with open(sys.argv[3], "w") as out:
        json.dump([pull["number"] for pull in pulls], out)
    return pulls
tick_snapshot.listed = recorded
sys.exit(tick_snapshot.main(["create", sys.argv[2]]))
"""


class Run:
    def __init__(self, done: subprocess.CompletedProcess[str], home: Path, seconds: float):
        self.returncode = done.returncode
        self.stderr = done.stderr
        self.seconds = seconds
        path = home / "pulls.json"
        self.snapshot = json.loads(path.read_text()) if path.exists() else None
        order = home / "order.json"
        self.order = json.loads(order.read_text()) if order.exists() else None


def _create(home: Path, server: FakeGitHub, timeout: float = 300, **limits: float) -> Run:
    (home / "order.json").unlink(missing_ok=True)
    began = time.monotonic()
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            _RUN,
            str(_SNAPSHOT.parent),
            str(home / "pulls.json"),
            str(home / "order.json"),
            *(f"{name}={value}" for name, value in limits.items()),
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_env(home, server, WORKFLOW_STEP_ERROR=str(home / "step-error")),
        check=False,
    )
    return Run(done, home, time.monotonic() - began)


def _starts(server: FakeGitHub) -> list[int | None]:
    return [None if ask["after"] is None else _uncursor(ask["after"]) for ask in server.asks]


def _assert_equal(run: Run, single: dict[str, Any]) -> None:
    assert run.returncode == 0, run.stderr
    assert run.snapshot == single
    assert list(run.snapshot) == list(single)
    assert run.order is not None and len(run.order) == len(set(run.order))


# 1. A page that fails once and then succeeds.


@pytest.mark.parametrize("failing", [1, 2, 3])
@pytest.mark.parametrize("how", [{"status": 502}, {"errors": "Something went wrong"}])
def test_a_page_that_fails_once_then_succeeds(
    home: Path, github: Callable[[int], FakeGitHub], failing: int, how: dict[str, Any]
) -> None:
    server = github(130)
    single = _single(home, server)
    server.fault = lambda ask: how if ask["index"] == failing else None

    run = _create(home, server)

    _assert_equal(run, single)
    assert run.stderr == ""
    starts = _starts(server)
    # The failed page is asked again with the same cursor, and no other page twice.
    assert starts[failing - 1] == starts[failing]
    assert len(starts) == 4


def test_every_page_failing_once_still_gives_the_whole_list(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(130)
    single = _single(home, server)
    server.fault = lambda ask: {"status": 502} if ask["index"] % 2 else None

    run = _create(home, server)

    _assert_equal(run, single)
    assert len(server.asks) == 6


def test_a_rerun_after_a_list_that_failed_part_way_starts_again_from_the_first_page(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(130)
    single = _single(home, server)
    server.fault = lambda ask: {"status": 502} if ask["index"] in (3, 4) else None
    (home / "pulls.json").write_text('{"1": "a snapshot from an earlier tick"}')

    failed = _create(home, server)

    assert failed.returncode == 1
    assert failed.stderr == (
        "cannot list the pull requests: GitHub error: page 3 failed twice: gh: HTTP 502: "
        "Server Error (http://api.github.localhost/graphql)\n"
    ) or failed.stderr.startswith("cannot list the pull requests: GitHub error: page 3 "), (
        failed.stderr
    )
    assert failed.stderr.count("\n") == 1
    # No part of the failed list was saved over the earlier snapshot.
    assert failed.snapshot == {"1": "a snapshot from an earlier tick"}
    server.asks.clear()
    server.fault = lambda ask: None

    rerun = _create(home, server)

    _assert_equal(rerun, single)
    assert _starts(server)[0] is None


# 2. A page that times out.


def test_a_page_that_hangs_once_is_asked_again_and_the_list_is_whole(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(130)
    single = _single(home, server)
    server.fault = lambda ask: {"sleep": 30} if ask["index"] == 2 else None

    run = _create(home, server, PAGE_SECONDS=3)

    _assert_equal(run, single)
    starts = _starts(server)
    assert starts[1] == starts[2] and len(starts) == 4
    # The retry began once the first try's timeout ran out, not when the hung answer came.
    assert 3 <= server.asks[2]["began"] - server.asks[1]["began"] < 10


def test_a_page_that_hangs_twice_gives_up_once_with_the_reason(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(130)
    server.fault = lambda ask: {"sleep": 30} if ask["index"] in (2, 3) else None

    run = _create(home, server, PAGE_SECONDS=2)

    assert run.returncode == 1
    line = "cannot list the pull requests: timeout: page 2 took over 2 s twice"
    assert run.stderr == line + "\n"
    assert (home / "step-error").read_text() == line + "\n"
    assert run.snapshot is None
    assert len(server.asks) == 3
    assert run.seconds < 15


def test_a_page_that_hangs_forever_cannot_outlast_the_list_s_deadline(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(400)
    server.fault = lambda ask: {"sleep": 60} if ask["index"] >= 3 else None

    run = _create(home, server, PAGE_SECONDS=4, LIST_SECONDS=6)

    assert run.returncode == 1
    assert run.stderr.startswith("cannot list the pull requests: timeout: "), run.stderr
    assert run.snapshot is None
    # The list's deadline, give or take the spacing of one call.
    assert run.seconds < 6 + 3


# 3. A cursor that repeats or ends early.


def test_a_cursor_that_repeats_a_page_once_counts_none_twice(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(130)
    single = _single(home, server)
    server.fault = lambda ask: {"repeat": True} if ask["index"] == 2 else None

    run = _create(home, server)

    _assert_equal(run, single)


def test_a_cursor_that_never_moves_is_no_whole_list(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    # GitHub keeps saying there is a next page and keeps giving the first one.
    server = github(130)
    server.fault = lambda ask: {"stuck": True} if ask["index"] >= 2 else None

    run = _create(home, server)

    # 80 open pull requests were never read: a list that saves only the first 50 as the whole
    # tells every reader that 80 open pull requests are not open.
    assert run.returncode != 0, (
        f"saved {len(run.snapshot or {})} of 130 open pull requests as the whole list "
        f"after {len(server.asks)} pages"
    )
    assert run.snapshot is None
    assert run.stderr.startswith("cannot list the pull requests: "), run.stderr


def test_a_next_page_without_a_cursor_is_a_github_error(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(130)
    server.fault = lambda ask: {"null_cursor": True} if ask["index"] in (2, 3) else None

    run = _create(home, server)

    assert run.returncode == 1
    assert run.stderr == (
        "cannot list the pull requests: GitHub error: page 2 failed twice: "
        "no pull requests in the answer\n"
    )
    assert run.snapshot is None


@pytest.mark.parametrize("count", [100, 101, 149, 150, 151])
def test_the_last_page_ends_where_github_says(
    home: Path, github: Callable[[int], FakeGitHub], count: int
) -> None:
    server = github(count)
    single = _single(home, server)

    run = _create(home, server)

    _assert_equal(run, single)
    assert len(server.asks) == -(-count // 50)


def test_a_last_page_that_still_says_more_then_comes_back_empty(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    # The second and last full page says there is a next page; the third is empty, the end.
    server = github(100)
    single = _single(home, server)
    server.fault = lambda ask: {"more": True} if ask["index"] == 2 else None

    run = _create(home, server)

    _assert_equal(run, single)
    assert len(server.asks) == 3


# 4. Pull requests opened or closed between pages.


def test_pull_requests_opened_and_closed_between_pages_none_twice_none_lost(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(260)
    newest = [261]
    gone: set[int] = set()
    unread_gone: set[int] = set()
    opened: set[int] = set()

    def between(ask: dict[str, Any]) -> None:
        # A new pull request, one closed that was read, one closed not yet read.
        server.open_pull(newest[0])
        opened.add(newest[0])
        newest[0] += 1
        read = 260 - 50 * ask["index"] + 10
        unread = 260 - 50 * ask["index"] - 20
        for number in (read, unread):
            if number > 0:
                server.close_pull(number)
                gone.add(number)
        if unread > 0:
            unread_gone.add(unread)

    before = set(server.numbers())
    server.between = between

    run = _create(home, server)

    assert run.returncode == 0, run.stderr
    assert run.order is not None and len(run.order) == len(set(run.order))
    listed = {int(number) for number in run.snapshot}
    throughout = before - gone
    # Every pull request open all along is there, once; nothing that was never open is.
    assert throughout <= listed, sorted(throughout - listed)
    assert listed <= before | opened
    # A pull request closed before its page was read is not there.
    assert not unread_gone & listed
    assert len(server.asks) == 6


def test_with_a_shifting_cursor_a_pull_request_pushed_onto_the_next_page_is_counted_once(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    # A cursor that counts positions: each new pull request pushes the last one of a page onto
    # the next, which then gives it again.
    server = github(200)
    server.offset_cursor = True
    before = set(server.numbers())
    newest = [201]

    def between(ask: dict[str, Any]) -> None:
        server.open_pull(newest[0])
        newest[0] += 1

    server.between = between

    run = _create(home, server)

    assert run.returncode == 0, run.stderr
    assert run.order is not None and len(run.order) == len(set(run.order)), run.order
    assert before <= {int(number) for number in run.snapshot}


# 5. A snapshot whose fields differ from the single-call snapshot.


def test_the_snapshot_is_what_gh_pr_list_prints(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(237)

    single = _single(home, server)
    run = _create(home, server)

    _assert_equal(run, single)
    for number, pull in single.items():
        assert run.snapshot[number] == pull, number
        assert list(run.snapshot[number]) == list(pull) or set(run.snapshot[number]) == set(pull)


def test_each_page_asks_what_gh_pr_list_asks(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(60)
    _single(home, server)
    _create(home, server)

    [listing] = server.lists
    # Commas are insignificant in GraphQL, as is whitespace.
    theirs = "".join(listing["query"].replace(",", " ").split())
    fragment = theirs[: theirs.index("queryPullRequestList")]
    for ask in server.asks:
        mine = ask["query"]
        # The same fields, asked the same way, whitespace aside.
        assert "".join(mine.replace(",", " ").split()).startswith(fragment), (mine, fragment)
        assert "states: [OPEN]" in mine and listing["variables"]["state"] == ["OPEN"]
        assert "orderBy: {field: CREATED_AT, direction: DESC}" in mine
        for header in ("Accept", "Graphql-Features"):
            assert ask["headers"].get(header) == listing["headers"].get(header), header
        assert ask["variables"]["owner"] == listing["variables"]["owner"]
        assert ask["variables"]["repo"] == listing["variables"]["repo"]


# 6. The budget wait coming before a page.


def _budget(home: Path) -> Path:
    folder = home / ".local/state/workflow/github-budget"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder


def test_a_pause_in_force_before_the_first_page_asks_github_nothing(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(130)
    reset = int(time.time()) + 600
    (_budget(home) / "budget.json").write_text(
        json.dumps({"secondary": {"remaining": 0, "reset": reset, "program": "merge", "status": 403}})
    )

    run = _create(home, server)

    assert run.returncode == 75
    assert server.asks == []
    assert run.snapshot is None
    reason = (home / "step-error").read_text()
    assert reason.startswith(
        "cannot list the pull requests: rate limit: GitHub's secondary limit (403 from merge)"
    ), reason
    assert run.stderr.count("cannot list the pull requests") == 1


def test_a_pause_that_another_program_starts_between_pages_stops_the_list(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(130)
    folder = _budget(home)

    def between(ask: dict[str, Any]) -> None:
        if ask["index"] == 1:
            reset = int(time.time()) + 600
            (folder / "budget.json").write_text(
                json.dumps({"secondary": {"remaining": 0, "reset": reset, "program": "merge",
                                          "status": 429}})
            )

    server.between = between

    run = _create(home, server)

    assert run.returncode == 75
    assert len(server.asks) == 1
    assert run.snapshot is None
    assert "rate limit: GitHub's secondary limit (429 from merge)" in (
        home / "step-error"
    ).read_text()


def test_a_page_whose_answer_spends_the_budget_stops_the_next_page(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(130)
    reset = int(time.time()) + 1800
    server.fault = lambda ask: {
        "headers": {
            "X-Ratelimit-Remaining": "420",
            "X-Ratelimit-Limit": "5000",
            "X-Ratelimit-Reset": str(reset),
            "X-Ratelimit-Resource": "graphql",
        }
    }

    run = _create(home, server)

    assert run.returncode == 75
    assert len(server.asks) == 1
    assert run.snapshot is None
    assert "rate limit: GitHub's hourly limit (420 left, resets " in (
        home / "step-error"
    ).read_text()


def _hold_slots(home: Path, seconds: float) -> threading.Event:
    """Another program's calls take both of the budget's slots, as soon as each is free, and
    hold them for `seconds`. The event is set once both are held."""
    folder = _budget(home)
    held = threading.Event()

    def hold() -> None:
        files = [(folder / f"call-{n}.lock").open("a") for n in range(2)]
        for handle in files:
            fcntl.flock(handle, fcntl.LOCK_EX)
        held.set()
        time.sleep(seconds)
        for handle in files:
            handle.close()

    threading.Thread(target=hold, daemon=True).start()
    return held


def test_a_short_wait_for_a_slot_before_a_page_costs_the_page_nothing(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(130)
    single = _single(home, server)
    server.per_pull = 0.04

    def fault(ask: dict[str, Any]) -> None:
        if ask["index"] == 1:
            _hold_slots(home, 2.5)

    server.fault = fault

    run = _create(home, server, PAGE_SECONDS=3, LIST_SECONDS=20)

    # Page two waited 2.5 s for a slot and then took 2 s: within its 3 s all the same.
    _assert_equal(run, single)
    assert len(server.asks) == 3


def test_a_long_wait_for_a_slot_ends_the_list_without_a_page_after_its_deadline(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(130)
    assert _hold_slots(home, 8).wait(5)

    run = _create(home, server, PAGE_SECONDS=3, LIST_SECONDS=5)

    assert run.returncode == 1
    assert run.stderr.startswith("cannot list the pull requests: timeout: "), run.stderr
    assert run.snapshot is None
    # The wait came before the first page; no page began after the deadline.
    assert len(server.asks) <= 1
    assert run.seconds < 8 + 3 + 3


# 7. 300 and 1,000 open pull requests, at the rate GitHub answered the single call.


def test_300_open_pull_requests_when_github_is_slow(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    # At the rate that took one call for 210 past its 30 s.
    server = github(300)
    single = _single(home, server)
    server.per_pull = _SLOW

    run = _create(home, server)

    _assert_equal(run, single)
    assert len(server.asks) == 6
    slowest = max(ask["ended"] - ask["began"] for ask in server.asks)
    assert slowest < 30 / 2
    assert run.seconds < 120 / 2, run.seconds


def test_1000_open_pull_requests_when_github_is_quick(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(1030)
    single = _single(home, server)
    assert len(single) == 1000
    server.per_pull = _QUICK

    run = _create(home, server)

    _assert_equal(run, single)
    assert len(server.asks) == 20
    assert run.seconds < 120, run.seconds


def test_1000_open_pull_requests_when_github_is_slow_fail_inside_the_deadline(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    # Ten times as fast as GitHub at the slow rate, against limits ten times as short.
    server = github(1000)
    server.per_pull = _SLOW / 10

    run = _create(home, server, PAGE_SECONDS=3, LIST_SECONDS=12)

    assert run.returncode == 1
    assert run.stderr.startswith("cannot list the pull requests: timeout: the list took over"), (
        run.stderr
    )
    assert run.snapshot is None
    assert run.seconds < 12 + 3 + 2


# Two listings at once.


def test_two_listings_at_once_both_save_the_whole_list(
    home: Path, github: Callable[[int], FakeGitHub]
) -> None:
    server = github(180)
    single = _single(home, server)
    server.per_pull = 0.01
    results: list[Run] = []
    second = home / "second"
    second.mkdir()
    # The second listing has a home of its own and shares the budget's folder with the first.
    _budget(home)
    (second / ".local").symlink_to(home / ".local", target_is_directory=True)

    threads = [
        threading.Thread(target=lambda h=h: results.append(_create(h, server)))
        for h in (home, second)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 2
    for run in results:
        _assert_equal(run, single)
    assert len(server.asks) == 8
