"""The tick's open pull requests and their checks, read in pages of one GraphQL query each.

One `gh pr list` call for them all ran under a single timeout that a busy repository outgrew.
Each page here has a timeout of its own and is tried once more when it fails. The snapshot is
what that call printed: the same query gh 2.89 sends, its answer exported as gh exports it.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from github_budget import Limited, call, save

# The description is for the automatic ticket start, which reads the files a draft names. Ready
# pull requests keep theirs too: the files of running tickets and train members come from it.
FIELDS = "number,isDraft,baseRefName,headRefOid,headRefName,statusCheckRollup,mergeable,mergeStateStatus,state,labels,body"
# Pull requests a page; gh asks for 100. 210 of them took 13 to 15 s.
PAGE = 50
PAGE_SECONDS = 30
# The whole list, retries included: a second listing runs under the decisions' lock, which
# `decide` waits for no longer than 300 s.
LIST_SECONDS = 120
# As many as `gh pr list --limit 1000` gave.
LIMIT = 1000
# What gh's own GraphQL client sends: `mergeStateStatus` is of the merge-info preview.
HEADERS = (
    "Accept: application/vnd.github.merge-info-preview+json, application/vnd.github.nebula-preview",
    "GraphQL-Features: merge_queue",
)
# What gh asks for these fields (`api/query_builder.go`), on one line.
_ASKED = {
    "labels": "labels(first:100){nodes{id,name,description,color},totalCount}",
    "statusCheckRollup": "statusCheckRollup: commits(last:1){nodes{commit{statusCheckRollup{"
    "contexts(first:100){nodes{__typename,...on StatusContext{context,state,targetUrl,"
    "createdAt,description},...on CheckRun{name,checkSuite{workflowRun{workflow{name}}},"
    "status,conclusion,startedAt,completedAt,detailsUrl}},pageInfo{hasNextPage,endCursor}}}}}}",
}
QUERY = (
    "fragment pr on PullRequest{"
    + ",".join(_ASKED.get(field, field) for field in FIELDS.split(","))
    + "} query PullRequestList($owner: String!, $repo: String!, $limit: Int!, "
    "$endCursor: String) { repository(owner: $owner, name: $repo) { pullRequests("
    "states: [OPEN], first: $limit, after: $endCursor, "
    "orderBy: {field: CREATED_AT, direction: DESC}) { nodes { ...pr } "
    "pageInfo { hasNextPage endCursor } } } }"
)
# Go's zero time, which gh prints for a time GitHub leaves out.
_NO_TIME = "0001-01-01T00:00:00Z"


class Unlisted(Exception):
    """A page could not be read, tried twice; the text is why."""


def _text(value: Any) -> Any:
    return "" if value is None else value


def _time(value: Any) -> Any:
    return _NO_TIME if value is None else value


def _check(context: dict[str, Any]) -> dict[str, Any]:
    if context.get("__typename") == "CheckRun":
        run = (context.get("checkSuite") or {}).get("workflowRun") or {}
        return {
            "__typename": "CheckRun",
            "name": _text(context.get("name")),
            "workflowName": _text((run.get("workflow") or {}).get("name")),
            "status": _text(context.get("status")),
            "conclusion": _text(context.get("conclusion")),
            "startedAt": _time(context.get("startedAt")),
            "completedAt": _time(context.get("completedAt")),
            "detailsUrl": _text(context.get("detailsUrl")),
        }
    return {
        "__typename": _text(context.get("__typename")),
        "context": _text(context.get("context")),
        "state": _text(context.get("state")),
        "targetUrl": _text(context.get("targetUrl")),
        "startedAt": _time(context.get("createdAt")),
    }


def exported(node: dict[str, Any]) -> dict[str, Any]:
    """A pull request as `gh pr list --json FIELDS` prints it (`api/export_pr.go`): GitHub's
    nulls become Go's empty values, and the checks are those of the last commit."""
    pull: dict[str, Any] = {}
    for field in FIELDS.split(","):
        if field == "statusCheckRollup":
            commits = (node.get(field) or {}).get("nodes") or []
            if commits:
                rollup = ((commits[0] or {}).get("commit") or {}).get(field) or {}
                contexts = (rollup.get("contexts") or {}).get("nodes") or []
                pull[field] = [_check(context) for context in contexts if context]
            else:
                pull[field] = None
        elif field == "labels":
            pull[field] = [
                {key: _text(label.get(key)) for key in ("id", "name", "description", "color")}
                for label in (node.get(field) or {}).get("nodes") or []
                if label
            ]
        elif field in ("number", "isDraft"):
            pull[field] = node[field]
        else:
            pull[field] = _text(node.get(field))
    return pull


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _page(
    number: int, size: int, after: str | None, deadline: float
) -> tuple[list[dict[str, Any]], str | None]:
    """The pull requests of one page, exported, and the cursor of the next page, if any."""
    arguments = ["api", "graphql", "-f", f"query={QUERY}", "-F", "owner={owner}"]
    arguments += ["-F", "repo={repo}", "-F", f"limit={size}"]
    if after is not None:
        # Raw: a cursor is never a number, a file or a placeholder.
        arguments += ["-f", f"endCursor={after}"]
    for header in HEADERS:
        arguments += ["-H", header]
    failure = ""
    # A rate limit is not tried again: the budget holds the pause, and Limited says so.
    for _ in range(2):
        seconds = min(PAGE_SECONDS, deadline - time.monotonic())
        if seconds <= 0:
            raise Unlisted(f"timeout: the list took over {LIST_SECONDS:g} s, at page {number}")
        try:
            done = call("tick", *arguments, timeout=seconds)
        except subprocess.TimeoutExpired:
            failure = f"timeout: page {number} took over {seconds:g} s twice"
            continue
        if done.returncode:
            message = _first_line(done.stderr) or f"gh exited with status {done.returncode}"
            failure = f"GitHub error: page {number} failed twice: {message}"
            continue
        try:
            page = json.loads(done.stdout)["data"]["repository"]["pullRequests"]
            more = page["pageInfo"]["hasNextPage"]
            cursor = page["pageInfo"]["endCursor"]
            if more and not isinstance(cursor, str):
                raise TypeError
            # gh leaves out a node GitHub gives as null; one of another kind is no pull request.
            pulls = [exported(node) for node in page["nodes"] if node is not None]
            if not all(isinstance(pull["number"], int) for pull in pulls):
                raise TypeError
        except (ValueError, TypeError, KeyError, AttributeError):
            failure = f"GitHub error: page {number} failed twice: no pull requests in the answer"
            continue
        return pulls, cursor if more else None
    raise Unlisted(failure)


def listed() -> list[dict[str, Any]]:
    """The open pull requests, newest first, as `gh pr list --limit 1000` gives them."""
    deadline = time.monotonic() + LIST_SECONDS
    pulls: list[dict[str, Any]] = []
    seen: set[int] = set()
    after = None
    # One more page than the limit needs, for the pull requests a page repeats; no more, should
    # GitHub keep saying there is a next page.
    pages = LIMIT // PAGE + 1
    for number in range(1, pages + 1):
        page, after = _page(number, min(PAGE, LIMIT - len(pulls)), after, deadline)
        for pull in page:
            # gh leaves out a pull request a page repeats.
            if pull["number"] in seen:
                continue
            seen.add(pull["number"])
            pulls.append(pull)
            if len(pulls) == LIMIT:
                return pulls
        if after is None:
            return pulls
    # GitHub still says there is more: what was read is not the whole list, and a reader would
    # take the pull requests it lacks for closed ones.
    raise Unlisted(f"GitHub error: the list did not end after {pages} pages")


def create(path: Path) -> None:
    save(path, {str(pull["number"]): pull for pull in listed()})


def view(path: Path, number: str) -> None:
    pulls = json.loads(path.read_text())
    if number in pulls:
        print(json.dumps(pulls[number]))
    else:
        # Audits may refer to an unlabelled or just-merged pull request. An absent
        # entry is never evidence that a pull request merged or closed.
        done = call("tick", "pr", "view", number, "--json", FIELDS)
        done.check_returncode()
        print(done.stdout)


def _refuse(reason: str) -> None:
    """Say why on one line, which is also the tick's error for this step (`step_errors`)."""
    line = f"cannot list the pull requests: {reason}"[:300]
    print(line, file=sys.stderr, flush=True)
    if target := os.environ.get("WORKFLOW_STEP_ERROR"):
        try:
            descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w") as output:
                output.write(line + "\n")
        except OSError:
            pass


def main(arguments: list[str]) -> int:
    try:
        if arguments[0] == "create":
            try:
                create(Path(arguments[1]))
            except Limited as limited:
                _refuse(f"rate limit: {limited}")
                return 75
            except Unlisted as unlisted:
                _refuse(str(unlisted))
                return 1
        else:
            view(Path(arguments[1]), arguments[2])
    except Limited:
        return 75
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        print(f"Cannot read pull requests: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
