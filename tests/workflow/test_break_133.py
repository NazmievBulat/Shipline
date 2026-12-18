"""Breaking tests for pull request 133: ticket starts read `After #N` lines of a description.

Each test tries to make a start go early, hold for ever or say the wrong thing: the edges of the
line (leading zeros, `#0`, spaces, line endings, a line under the `Files` heading, a fenced
block), a dependency closed unmerged or not open at all, a hold and a description dependency on
one ticket, both sources at once in numeric order, a waiting ticket that must not hold the ones
behind it, the delegated start of `decide` (refused, and not out of order behind a ticket that
waits), and the files record that must not be written again on every tick.

The tick, `gh` and the model are the stand-ins of tests/workflow/test_ticket_starts.py and
tests/workflow/test_decisions.py.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from workflow_harness import Workflow
from workflow.test_decisions import (  # noqa: F401  (`team` is a fixture)
    _decide,
    _ticket,
    team,
)
from workflow.test_ticket_starts import (  # noqa: F401  (`_known_usage` is a fixture)
    _draft,
    _known_usage,
    _labelled,
    _model,
    _notes,
    _room_since,
    _start_now,
    _tick,
    _told,
)

_WORKFLOW = Path(__file__).resolve().parents[2] / "scripts/workflow"

# One queue, built as `Queue.read` builds it, asked why one draft waits.
_REASON = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import ticket_starts
given = json.loads(sys.argv[2])
open_pulls = {str(n): {"number": n, "state": "OPEN"} for n in given["open"]}
pull = {"number": 7, "state": "OPEN", "isDraft": True, "baseRefName": "main"}
if given["body"] is not None:
    pull["body"] = given["body"]
open_pulls["7"] = pull
queue = ticket_starts.Queue(
    Path("."), open_pulls, False, set(given["held"]),
    {k: set(v) for k, v in given["after"].items()}, [], {}, [pull],
)
print(json.dumps(queue.reason(pull, ["web"])))
"""


def _reason(
    body: str | None,
    *,
    open_: tuple[int, ...] = (),
    after: dict[str, list[str]] | None = None,
    held: tuple[str, ...] = (),
) -> str | None:
    given = {"body": body, "open": list(open_), "after": after or {}, "held": list(held)}
    done = subprocess.run(
        [sys.executable, "-B", "-c", _REASON, str(_WORKFLOW), json.dumps(given)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _heading_files(body: str) -> list[str]:
    code = (
        "import sys, json; sys.path.insert(0, sys.argv[1]); import ticket_starts; "
        "print(json.dumps(ticket_starts.heading_files(sys.argv[2])))"
    )
    done = subprocess.run(
        [sys.executable, "-B", "-c", code, str(_WORKFLOW), body],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout)


# The line at its edges.


def test_leading_zeros_name_the_same_pull_request() -> None:
    assert _reason("After #009\n", open_=(9,)) == "7 after 9 in description"


def test_after_zero_holds_nothing_and_does_not_fail() -> None:
    assert _reason("After #0\nAfter #00\n", open_=(9,)) is None


def test_spaces_tabs_and_line_endings_around_the_line_are_allowed() -> None:
    body = "Intro\r\n \tAfter #9 \t\r\n\u00a0After #10\u00a0\r\n"
    assert _reason(body, open_=(9, 10)) == "7 after 9, 10 in description"


@pytest.mark.parametrize(
    "line",
    ["after #9", "AFTER #9", "After 9", "After #9a", "After #-9", "After #9, #10", "- After #9"],
)
def test_a_line_that_is_not_exactly_the_marker_holds_nothing(line: str) -> None:
    assert _reason(f"Text\n{line}\n", open_=(9, 10)) is None


def test_a_description_without_a_body_holds_nothing() -> None:
    assert _reason(None, open_=(9,)) is None
    assert _reason("", open_=(9,)) is None


def test_a_dependency_under_the_files_heading_still_holds_and_is_no_file() -> None:
    body = "## Files\n\n- `web`\nAfter #9\n- `api`\n"
    assert _reason(body, open_=(9,)) == "7 after 9 in description"
    assert _heading_files(body) == ["web", "api"]


def test_the_waits_are_numeric_and_listed_once_across_both_sources() -> None:
    body = "After #100\nAfter #9\nAfter #9\nAfter #10\n"
    reason = _reason(body, open_=(9, 10, 100, 11), after={"7": ["11", "100"]})
    assert reason == "7 after 9, 10, 11, 100 in start-plan and description"


# What is open and what is not.


def test_a_dependency_not_open_holds_nothing() -> None:
    """Closed unmerged, merged or never there: none of them is in the open snapshot."""
    assert _reason("After #9\nAfter #12345\n", open_=(10,)) is None


def test_only_the_open_dependency_is_named() -> None:
    assert _reason("After #9\nAfter #10\n", open_=(10,)) == "7 after 10 in description"


def test_a_closed_start_plan_rule_leaves_only_the_description_named() -> None:
    reason = _reason("After #10\n", open_=(10,), after={"7": ["9"]})
    assert reason == "7 after 10 in description"


def test_a_closed_description_dependency_leaves_only_the_start_plan_named() -> None:
    reason = _reason("After #10\n", open_=(9,), after={"7": ["9"]})
    assert reason == "7 after 9 in start-plan"


def test_a_hold_in_the_start_plan_comes_before_a_description_dependency() -> None:
    assert _reason("After #9\n", open_=(9,), held=("7",)) == "hold 7 in start-plan"


# Through the tick.


def test_a_closed_unmerged_description_dependency_lets_the_ticket_start(
    workflow: Workflow,
) -> None:
    _draft(workflow, 7, "web", body="## Files\nweb\n\nAfter #9\n")
    head = workflow.add_pull_request(9, draft=False, labels=())
    workflow.set_pull_request(9, "CLOSED", head)
    moment = _start_now()
    _room_since(workflow, moment)

    _tick(workflow, moment)

    assert _labelled(workflow) == ["7"]


def test_a_ticket_waiting_on_its_description_does_not_hold_the_next(workflow: Workflow) -> None:
    """The older ticket waits for 9; the newer one, sharing nothing, starts in its place."""
    _draft(workflow, 7, "web", body="## Files\nweb\n\nAfter #9\n")
    _draft(workflow, 8, "api", body="## Files\napi\n")
    workflow.add_pull_request(9, draft=False, labels=())
    moment = _start_now()
    _room_since(workflow, moment)

    _tick(workflow, moment)

    assert _labelled(workflow) == ["8"]
    assert "7 waits: 7 after 9 in description" in _told(workflow)


def test_both_sources_are_named_in_numeric_order_by_the_tick(workflow: Workflow) -> None:
    _draft(workflow, 7, "web", body="## Files\nweb\n\nAfter #100\nAfter #9\n")
    for number in (9, 10, 100):
        workflow.add_pull_request(number, draft=False, labels=())
    (_notes(workflow) / "start-plan").write_text("7 after 10\n")
    moment = _start_now()
    _room_since(workflow, moment)

    _tick(workflow, moment)

    assert _labelled(workflow) == []
    assert _told(workflow) == ["7 waits: 7 after 9, 10, 100 in start-plan and description"]


def test_a_description_edit_that_adds_the_line_holds_the_next_tick(workflow: Workflow) -> None:
    """The line is read from the snapshot of each tick, not from what an earlier one kept."""
    _draft(workflow, 7, "web", body="## Files\nweb\n")
    _draft(workflow, 8, "web", body="## Files\nweb\n")
    workflow.add_pull_request(9, draft=False, labels=())
    (_notes(workflow) / "start-plan").write_text("hold 7\nhold 8\n")
    moment = _start_now()
    _room_since(workflow, moment)
    _tick(workflow, moment)
    assert _labelled(workflow) == []

    (workflow.state / "body-7").write_text("## Files\nweb\n\nAfter #9\n")
    (_notes(workflow) / "start-plan").write_text("hold 8\n")
    _tick(workflow, moment + 180)

    assert _labelled(workflow) == []
    assert _told(workflow)[-1] == "7 waits: 7 after 9 in description"


def test_the_files_record_is_not_written_again_on_every_tick(workflow: Workflow) -> None:
    _draft(workflow, 7, "web", body="## Files\nweb\n\nAfter #9\n")
    workflow.add_pull_request(9, draft=False, labels=())
    moment = _start_now()
    _room_since(workflow, moment)
    _tick(workflow, moment)
    notes = _notes(workflow)
    record = notes / "files-7"
    assert record.read_text() == "web\n"
    first = (record.stat().st_ino, record.stat().st_mtime_ns)

    _tick(workflow, moment + 180)

    assert (record.stat().st_ino, record.stat().st_mtime_ns) == first
    assert _labelled(workflow) == []


def test_a_model_answered_ticket_keeps_its_answer_when_the_dependency_merges(
    workflow: Workflow,
) -> None:
    """No `Files` heading: the model names the files once; the merge of 9 asks it nothing new."""
    _model(workflow)
    _draft(workflow, 7, "web", body="Change TICKET-7.\n\nAfter #9\n")
    head = workflow.add_pull_request(9, draft=False, labels=())
    moment = _start_now()
    _room_since(workflow, moment)
    _tick(workflow, moment)
    assert _labelled(workflow) == []
    calls = (workflow.state / "model-calls").read_text().split()
    assert calls == ["7"]

    workflow.set_pull_request(9, "MERGED", head)
    _tick(workflow, moment + 180)

    assert _labelled(workflow) == ["7"]
    assert (workflow.state / "model-calls").read_text().split() == calls


# The delegated start of `decide`.


def test_a_delegated_start_is_refused_while_a_description_dependency_is_open(
    team: Workflow,
) -> None:
    _ticket(team, 8, "scripts/workflow/notify", extra="\n\nAfter #9")
    team.add_pull_request(9, draft=False, labels=())

    refused = _decide(team, "start", "8", "--evidence", "next in the order")

    assert refused.returncode != 0
    assert "8 after 9 in description" in refused.stderr
    assert _labelled(team) == []


def test_a_delegated_start_goes_once_the_description_dependency_merged(team: Workflow) -> None:
    _ticket(team, 8, "scripts/workflow/notify", extra="\n\nAfter #9")
    head = team.add_pull_request(9, draft=False, labels=())
    team.set_pull_request(9, "MERGED", head)

    done = _decide(team, "start", "8", "--evidence", "next in the order")

    assert done.returncode == 0, done.stderr
    assert _labelled(team) == ["8"]


def test_a_ticket_ahead_that_waits_on_its_description_does_not_make_a_start_out_of_order(
    team: Workflow,
) -> None:
    _ticket(team, 7, "scripts/workflow/tick", extra="\n\nAfter #9")
    _ticket(team, 8, "scripts/workflow/notify")
    team.add_pull_request(9, draft=False, labels=())

    done = _decide(team, "start", "8", "--evidence", "7 waits for 9")

    assert done.returncode == 0, done.stderr
    assert _labelled(team) == ["8"]


# What it must not break elsewhere.


def test_a_ticket_naming_itself_is_held_and_says_so() -> None:
    """Not a deadlock without a word: the status names the ticket itself, as `7 after 7` in the
    start plan does."""
    assert _reason("After #7\n") == "7 after 7 in description"
    assert _reason("", after={"7": ["7"]}) == "7 after 7 in start-plan"


def test_the_load_trial_counts_a_description_wait_as_one_kind() -> None:
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import load_trial; "
        "print(load_trial.wait_reason('7 waits: 7 after 9, 10 in description')); "
        "print(load_trial.wait_reason('12 waits: 12 after 30 in start-plan and description'))"
    )
    done = subprocess.run(
        [sys.executable, "-B", "-c", code, str(_WORKFLOW)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.splitlines() == [
        "N after N, N in description",
        "N after N in start-plan and description",
    ]
