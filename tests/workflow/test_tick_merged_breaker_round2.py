"""Breaking tests for #122, round two: the state read moved before `auto_route`, its wait line
and `release_refused`.

Edges tried: the real gate merging a handed-off pull request under `auto` with Claude tight;
later local starts held for memory under `auto`; the wake line naming why an open one's start
waited, held or not; one read per ready pull request; no read while a non-`auto` program holds
the local starts; and a failed read under `auto`, which the description says now fails the
tick."""

from datetime import UTC, datetime

from workflow.test_merge_driver import _folder, _note
from workflow.test_merge_driver import handed as handed_fixture
from workflow.test_merge_when_current import GitHub
from workflow.test_merge_when_current import github as github_fixture
from workflow_harness import Workflow

github = github_fixture
handed = handed_fixture

_NOW = 1792432800
_HOUR = 3600

_LAGGING_LISTING = """#!/bin/bash
if [[ "$1 $2 $3" == "pr list --label" ]]; then
  args=("$@")
  for ((i = 0; i < $# - 1; i++)); do
    [[ ${args[i]} == --jq ]] || continue
    printf '[{"number": 7, "isDraft": false, "baseRefName": "main"}]' | jq -r "${args[i + 1]}"
    exit
  done
  exit 1
fi
exec "$0-current" "$@"
"""


def _started(workflow: Workflow) -> list[str]:
    return [call.split()[1] for call in workflow.calls("tmux") if " new-session " in call]


def _now(workflow: Workflow, number: int, state: str) -> None:
    _, branch, head = (workflow.state / "pr" / str(number)).read_text().split()
    folder = workflow.state / "pr-now"
    folder.mkdir(exist_ok=True)
    (folder / str(number)).write_text(f"{state} {branch} {head}\n")


def _auto(workflow: Workflow, claude: int) -> dict[str, str]:
    workflow.usage(claude, datetime.fromtimestamp(_NOW + 2 * _HOUR, UTC).isoformat())
    return {"WORKFLOW_NOW": str(_NOW), "TZ": "UTC", "WORKFLOW_WORKER_PROGRAM": "auto"}


def _hold_for_memory(workflow: Workflow) -> None:
    """The first local start waits for memory (75), which holds every later local start."""
    workflow.pressure_file.write_text("some avg60=11.00\n")
    workflow.fake("sleep", '#!/bin/bash\necho "sleep $*" >> "@STATE@/calls.log"\nexit 91\n')


def _state_reads(workflow: Workflow, number: int) -> list[str]:
    return [
        call
        for call in workflow.calls("gh")
        if f"pr view {number} --json state,headRefName,headRefOid" in call
    ]


def _quiet(text: str, number: int = 7) -> None:
    assert "reviewer start refused" not in text
    assert f"pull request {number} is closed" not in text
    assert f"{number} waits" not in text


def test_the_real_gate_merging_under_auto_with_claude_tight_names_no_wait(
    handed: GitHub,
) -> None:
    """The ticket's own tick, driven through the real gate, under `auto` with Claude tight: the
    lagging listing still shows 7 open and ready after the merge."""
    workflow = handed.workflow
    env = _auto(workflow, 95)
    workflow.fake("gh-current", (workflow.bin / "gh").read_text())
    workflow.fake("gh", _LAGGING_LISTING)
    assert _note(workflow).exists()

    done = workflow.run_script("tick", env=env)

    assert (workflow.state / "merged").read_text() == "7"
    assert _started(workflow) == []
    assert not (_folder(workflow) / "review-7.start-refused").exists()
    _quiet(done.stdout + done.stderr)
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_real_gate_merging_under_auto_with_room_reserves_no_cloud(handed: GitHub) -> None:
    workflow = handed.workflow
    env = _auto(workflow, 20)
    workflow.fake("gh-current", (workflow.bin / "gh").read_text())
    workflow.fake("gh", _LAGGING_LISTING)

    done = workflow.run_script("tick", env=env)

    assert (workflow.state / "merged").read_text() == "7"
    assert _started(workflow) == []
    assert not (_folder(workflow) / "cloud-7").exists()
    _quiet(done.stdout + done.stderr)
    assert done.returncode == 0, done.stdout + done.stderr


def _held_tick(workflow: Workflow, state: str | None, claude: int) -> tuple[int, object]:
    """Under `auto`: 8 (high priority) waits for memory, which fails the tick on main as well.
    A first tick with 8 alone gives the exit code to compare with. Then 7 is ready and, if
    `state` is given, GitHub's own reading of it says `state` now."""
    workflow.add_pull_request(8, draft=True, labels=("workflow", "priority:+high"))
    _hold_for_memory(workflow)
    env = _auto(workflow, claude)
    alone = workflow.run_script("tick", env=env)
    assert "memory is short" in alone.stdout + alone.stderr
    workflow.add_pull_request(7, draft=False)
    if state is not None:
        _now(workflow, 7, state)
    return alone.returncode, workflow.run_script("tick", env=env)


def test_held_local_starts_under_auto_say_nothing_of_a_merged_one(workflow: Workflow) -> None:
    alone, done = _held_tick(workflow, "MERGED", 95)

    text = done.stdout + done.stderr  # type: ignore[attr-defined]
    assert done.returncode == alone, text  # type: ignore[attr-defined]
    assert "review-7" not in _started(workflow)
    _quiet(text)
    assert not (workflow.repo / ".local/workflow/review-7.start-refused").exists()
    assert len(_state_reads(workflow, 7)) == 1


def test_held_local_starts_under_auto_still_name_why_an_open_ones_review_waits(
    workflow: Workflow,
) -> None:
    """What the change must not break: the wake line naming why a start waited, also while the
    local starts are held for memory."""
    alone, done = _held_tick(workflow, "OPEN", 95)

    text = done.stdout + done.stderr  # type: ignore[attr-defined]
    assert done.returncode == alone, text  # type: ignore[attr-defined]
    assert "7 waits for Claude: its usage is tight" in done.stdout  # type: ignore[attr-defined]
    assert "review-7" not in _started(workflow)


def test_held_local_starts_under_auto_still_send_an_open_ones_review_to_the_cloud(
    workflow: Workflow,
) -> None:
    """Cloud starts use no local memory: an open one's review still goes to the cloud."""
    alone, done = _held_tick(workflow, "OPEN", 20)

    text = done.stdout + done.stderr  # type: ignore[attr-defined]
    assert done.returncode == alone, text  # type: ignore[attr-defined]
    assert "review-7 started" in text or (workflow.repo / ".local/workflow/cloud-7").exists()


def test_a_merged_ready_pull_request_is_read_once_and_by_no_start(workflow: Workflow) -> None:
    """The tick's own read is the only one: no reviewer start (which reads it again) is tried."""
    workflow.add_pull_request(7, draft=False)
    _now(workflow, 7, "MERGED")

    done = workflow.run_script("tick")

    assert done.returncode == 0, done.stdout + done.stderr
    assert len(_state_reads(workflow, 7)) == 1, workflow.calls("gh")


def test_under_auto_a_merged_one_is_read_once_and_routed_nowhere(workflow: Workflow) -> None:
    workflow.add_pull_request(7, draft=False)
    _now(workflow, 7, "MERGED")

    done = workflow.run_script("tick", env=_auto(workflow, 20))

    assert done.returncode == 0, done.stdout + done.stderr
    assert len(_state_reads(workflow, 7)) == 1, workflow.calls("gh")
    assert not (workflow.repo / ".local/workflow/cloud-7").exists()
    assert _started(workflow) == []


def test_held_local_starts_under_the_default_program_read_no_ready_one(workflow: Workflow) -> None:
    """Outside `auto`, a held tick skips a ready pull request before the branch: the moved read
    costs nothing there."""
    workflow.add_pull_request(7, draft=False)
    workflow.add_pull_request(8, draft=True, labels=("workflow", "priority:+high"))
    _hold_for_memory(workflow)

    workflow.run_script("tick")

    assert _state_reads(workflow, 7) == []
    assert "review-7" not in _started(workflow)


def test_a_failed_read_under_auto_with_claude_tight_fails_the_tick_as_described(
    workflow: Workflow,
) -> None:
    """The description's kept choice: the state is read before the wait line, so a failed read
    fails the tick also for a pull request that would only have waited. Pinned, not a finding."""
    workflow.add_pull_request(7, draft=False)
    (workflow.state / "fail-gh-view-7").touch()

    done = workflow.run_script("tick", env=_auto(workflow, 95))

    assert done.returncode != 0
    assert _started(workflow) == []
    assert "reviewer start refused" not in done.stdout + done.stderr


def test_a_closed_one_after_a_merged_one_and_an_open_one_under_auto(workflow: Workflow) -> None:
    """Three ready ones under `auto` with room: only the open one's review starts or is
    reserved, and the tick exits 0."""
    for number in (7, 8, 9):
        workflow.add_pull_request(number, draft=False)
    _now(workflow, 7, "MERGED")
    _now(workflow, 8, "CLOSED")

    done = workflow.run_script("tick", env=_auto(workflow, 20))

    text = done.stdout + done.stderr
    assert done.returncode == 0, text
    notes = workflow.repo / ".local/workflow"
    for number in (7, 8):
        assert not (notes / f"cloud-{number}").exists()
        assert f"review-{number}" not in _started(workflow)
        _quiet(text, number)
    assert (notes / "cloud-9").exists() or workflow.is_running("review-9")


def test_a_second_tick_after_the_merge_with_the_listing_still_lagging_is_quiet(
    handed: GitHub,
) -> None:
    """A re-run: the next tick sees the same stale listing; it too starts nothing and exits 0."""
    workflow = handed.workflow
    workflow.fake("gh-current", (workflow.bin / "gh").read_text())
    workflow.fake("gh", _LAGGING_LISTING)

    first = workflow.run_script("tick")
    second = workflow.run_script("tick")

    assert (workflow.state / "merged").read_text() == "7"
    for done in (first, second):
        assert done.returncode == 0, done.stdout + done.stderr
        _quiet(done.stdout + done.stderr)
    assert _started(workflow) == []
    assert not (_folder(workflow) / "review-7.start-refused").exists()
