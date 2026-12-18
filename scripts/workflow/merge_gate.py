"""One machine-wide merge gate. Only the standard library and git/gh are needed."""

import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import quote

import check_repair
import priority
import train_reads
import workflow_config
from merge_handoff import Handoff, authorized, write_json
from workflow_commands import (
    COMMAND_TIMEOUT,
    GIT_READ_TIMEOUT,
    READ_RETRY_DELAYS,
    READ_TIMEOUT,
    CommandTimeout,
    github_read,
    github_server_error,
    install_signal_handlers,
    machine_error,
    named_test_failure,
    read_with_retries,
    transient,
)
from workflow_commands import (
    run as run_command,
)

# The files a repository keeps for the gate are in its own `scripts/workflow`, in its main
# checkout: the repository Shipline works on, not the checkout these scripts are in. Searched last,
# so none of them stands in for one of the scripts or for a module of Python's own.
REPOSITORY_FILES = workflow_config.current().main / "scripts" / "workflow"
sys.path.append(str(REPOSITORY_FILES))

# A repository may hold one helper there, and the gate uses it when it does: `run_proof` reads
# and writes the `Workflow-Proof` line with which main skips a job its squash proved. Without it
# the proof is Shipline's own (`ci_proof`), the one its example CI reads. A helper that is there
# but cannot start stops the gate. The repository's other parts are commands its `shipline.json`
# names (`repository_command`).
try:
    from run_proof import RECEIPT, passed_jobs
    from run_proof import WHOLE as WHOLE_REQUEST
except ModuleNotFoundError as error:
    if error.name != "run_proof":
        raise
    from ci_proof import RECEIPT, passed_jobs
    from ci_proof import WHOLE as WHOLE_REQUEST


# How many of its last lines a failed push is refused with when the repository words no refusal;
# a push that outlasted its deadline keeps twice as many.
REFUSAL_LINES = 10
TIMEOUT_REFUSAL_LINES = 20

CONFIG = workflow_config.current()
REPOSITORY = CONFIG.repository
API = CONFIG.api
HERE = Path(__file__).resolve().parent
# How a line names `notify waiting`: by the launcher's absolute path, which a session started
# before the switch, with neither on its PATH, runs as well; a copy of the scripts in a
# repository's tree, which has no launcher, by its path there.
LAUNCHER = HERE.parents[1] / "bin" / "shipline"
NOTIFY_WAITING = (
    f"{shlex.quote(str(LAUNCHER))} notify waiting"
    if LAUNCHER.is_file()
    else "scripts/workflow/notify waiting"
)
# The gate owns these branches: each holds one batch's test merge, never a pull request.
SCRATCH_PREFIX = CONFIG.merge.scratch_prefix
E2E_PLAN = CONFIG.checks.e2e_plan
CI_PLAN = CONFIG.checks.ci_plan
CI_RESULT = CONFIG.checks.ci_result
# The word or words the name of every check of the CI workflow begins with: those its planner
# and its result begin with both, "CI" by default.
CI_PREFIX = (
    " ".join(os.path.commonprefix([CI_PLAN.replace(":", " ").split(), CI_RESULT.split()]))
    or CI_RESULT
)
# How long after GitHub listed no CI run for a head whose CI jobs finished it is asked again.
UNLISTED_RETRY_SECONDS = 30
# Every check of the image workflow begins with this; its planner is IMAGES_PLAN.
IMAGES = CONFIG.checks.images
IMAGES_PLAN = CONFIG.checks.images_plan
# The titles of the planners' annotations.
NOTES = CONFIG.annotations
# The job that audits the dependencies, and the title of the notice it writes on main when only
# advisories failed it. With no notice named, an advisory on main makes main red as before.
DEPENDENCIES = CONFIG.checks.dependency_job
ADVISORIES_ONLY = CONFIG.checks.advisory_annotation
# The workflow files, by the gate's own names for them.
WORKFLOW_FILES = {
    "ci": CONFIG.workflows.ci,
    "e2e": CONFIG.workflows.e2e,
    "images": CONFIG.workflows.images,
}
# What a dispatched whole-suite run is called in the gate's words, by its workflow.
WHOLE = {"e2e": "the whole browser suite", "ci": "every server test", "images": IMAGES}
SQUASH_ATTEMPTS = 3
SQUASH_RETRY_SECONDS = 10
# A scratch push that fails waits for the next call; a hook that keeps refusing for a reason
# other than the memory shortage, or a push that keeps stalling, is a refusal.
BATCH_PUSH_ATTEMPTS = 3
# How many members of the merge train are tested at once, at most, each as a cumulative prefix:
# main and every member ahead of it: `merge_window` in `shipline.json`, as many as the runners
# can take.
WINDOW_CEILING = CONFIG.merge_window
# The gate's own fast-lane squashes, newest last, and the pending notices the wake counts. Main
# pending on more of them in a row than it remembers waits for main's CI.
FAST_LANE_RECORD = "fast-lane-merges.json"
FAST_LANE_PENDING = "fast-lane.pending"
FAST_LANE_KEPT = 50
# The first member the fast lane overtook, and whether it has had its turn since.
FAST_LANE_FRONT = "fast-lane-front.json"
# A check GitHub still lists as queued or running this long after its run completed was lost:
# GitHub missed its end, and no wait brings it.
LOST_AFTER_SECONDS = 10 * 60
# How long the gate remembers that it asked GitHub to cancel a run.
CANCEL_CLAIM_SECONDS = 24 * 60 * 60
# How long after a scratch branch was dropped the sweep still looks for the runs dispatched on
# it that GitHub has not listed yet: GitHub accepts a dispatch before it lists the run.
DROPPED_RUNS_SECONDS = 30 * 60
# How many times a handoff judges its own place again when the line changed it meanwhile.
HANDOFF_ATTEMPTS = 3
# How long a handoff's one check of its head, under the merge lock, may take.
HEAD_CHECK_TIMEOUT = 10
# A handoff's last read of its pull request still stands this long after it; a longer wait for
# the merge lock reads it again, at most LOCK_WAITS times.
FRESH_READ_SECONDS = 5
LOCK_WAITS = 10
# Each member's own entries in the saved line, by the Train attribute that holds them.
MEMBER_ENTRIES = (
    "blocked",
    "repairing",
    "suspended",
    "conflicts",
    "approved",
    "proven",
    "batch_failed",
    "suites",
    "proofs",
    "priorities",
    "reruns",
    "lost",
)
MEMBER_MARKS = ("unavailable", "fixes", "refreshable", "restored")

# Deferred imports in the concern modules use this same entry point when run as a script.
if __name__ == "__main__":
    sys.modules["merge_gate"] = sys.modules[__name__]


from merge_github import (
    BudgetWaiting,
    MEMORY_SHORTAGE,
    MachineWaiting,
    PUSH_RETRY_SECONDS,
    PackagesWaiting,
    PushWaiting,
    Pushed,
    Refused,
    ServiceWaiting,
    TimedOut,
    Waiting,
    _api,
    _own_runs,
    _push_once,
    _read_pull,
    _unlisted_runs,
    api,
    command,
    git,
    nonblank_lines,
    push,
    push_failure,
    read_github,
    read_pull,
    read_run,
    repository_command,
    runs,
    said,
    short_of_memory,
    workflow_runs,
)
from merge_checks import record_green as _record_green
from merge_checks import server_tests_selected as _server_tests_selected
from merge_checks import (
    _PART,
    _cancel_entry,
    _ci_check,
    _ci_suites,
    _completed_check,
    _failed_rollup,
    _lender_cancelled_check,
    _passing_check,
    _passing_rollup,
    _planner_notes,
    _proves_whole,
    _seconds,
    cancel_inherited,
    cancelled_inherited,
    carried,
    checks,
    failed_checks,
    fix_evidence,
    inherited_green,
    job_notes,
    jobs,
    lender_replanning,
    lost_check,
    matrix_unproven,
    note_lost,
    own_checks,
    proves_advisory_fix,
    proves_main_fix,
    rerun_lost,
    strict_jobs,
    tested_merge,
    verdict,
    whole_server_tests,
    whole_suite,
    workflow_verdict,
)
from merge_health import (
    ADVISORIES_NAMED,
    Health,
    MERGING,
    PLAIN_LENGTH,
    SERVICE_DOWN,
    SERVICE_PENDING,
    STILL_ADVISORY,
    _NOT_PLAIN,
    _advisory_lines,
    _cancel,
    _failed_jobs,
    _named,
    _outage_in,
    _outage_text,
    _refresh_health,
    _rerun,
    _rerunnable,
    _retry_failed_main,
    _service_wait,
    audit_notice,
    batch_service_wait,
    main_health,
    note_service_down,
    note_service_up,
    publish,
    pull_service_wait,
    push_health,
    refresh_health,
    scheduled_failure,
    service_answers,
    service_down,
    state_of,
    unreachable_service,
    unreached_service,
    wake_log,
)
from merge_images import (
    MainImages,
    browser_needed,
    complete_image_jobs,
    image_source_runs,
    images_needed,
    image_difference,
    main_image_source,
    prefix_image_source,
    inherited_image_jobs,
    main_image_runs,
    main_images_needed,
    path_filter,
    pull_request_paths,
)
from merge_squash import squash_proof as _squash_proof
from merge_squash import (
    _batch_squash,
    _merge_tree,
    _taken_migrations,
    changed_files,
    commit_list,
    squash_attempt,
    squash_body,
)
from merge_scratch import (
    Prefix,
    _batch_ready,
    _batch_report,
    _batch_rerun_green,
    _batch_runs,
    _batch_service_answered,
    _batch_signal,
    _batch_wait,
    _dispatch_scratch,
    _drop_line,
    _drop_prefix,
    _extend_line,
    _first_invalid,
    _merge_prefixes,
    _move_prefixes,
    _prefix_failed,
    _prefix_scratch,
    _prefix_state,
    _proves_on,
    _push_scratch,
    _queue_recovery_pending,
    _queue_warning,
    _queued_prefix,
    _refill,
    _restore_prefixes,
    _retest,
    _run_line,
    _scratch_runs,
    _seen,
    _start_prefixes,
    _suite_of,
    _suite_state,
    _suite_workflows,
    _sweep_scratch,
    _sweeping,
    _whole_suite_run,
)
from merge_train import (
    OwnView,
    Train,
    _advance_line,
    _prefix_summary,
    _pull_run_token,
    _run_token,
    conflicting,
    publish_first,
    ready,
    train_status,
)

from ci_proof import shard_detail

# A matrix holds at most this many jobs: a sampled check naming more shards is not believed.
from sampled_shards import MOST_SHARDS


def _sampled_shard(name: str) -> tuple[str, int, int] | None:
    """The job, shard and total of a sampled check's name, as CI planned only some shards."""
    suffix = workflow_config.SAMPLED_SHARD_SUFFIX.search(name)
    if suffix is None:
        return None
    # A number longer than any shard total is not a shard: 0 keeps it out of every matrix.
    number, total = (int(digits) if len(digits) <= 3 else 0
                     for digits in re.findall(r"[0-9]+", suffix[0]))
    return name[:suffix.start()], number, total


def _in_a_matrix(sampled: tuple[str, int, int]) -> bool:
    """Whether a sampled check names a shard a matrix can hold: one of at most 256."""
    _, number, total = sampled
    return 1 <= number <= total <= MOST_SHARDS


def squash_proof(
    base: str,
    tree: str,
    evidence: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]],
) -> str:
    """The squash's `Workflow-Proof` line, each source naming the sampled shards that passed in
    it (`"sampled": ["CI: sweeps: shard 4 of 9"]`). A sampled check is never one of its `jobs`."""
    line = _squash_proof(base, tree, evidence)
    if RECEIPT is None or not line.startswith(RECEIPT):
        return line
    proof = json.loads(line.removeprefix(RECEIPT))
    for source in proof["sources"]:
        # A repository's own `passed_jobs` may not know a sampled check from a whole one.
        source["jobs"] = [job for job in source["jobs"] if _sampled_shard(job) is None]
    # The gate's whole-suite run of the tree is its own source: each source names only the
    # shards that ran in its own run. A pull request's job is left out only where it is the
    # very same job as one of the gate's, never for a shared name: a sampled gate run can pick
    # a shard the pull request also ran.
    suite_jobs = {_job_key(job) for job in evidence.get("ci_suite", (None, []))[1]}
    for key, (run, parts) in evidence.items():
        found: dict[tuple[str, int], set[int]] = {}
        for job in parts:
            if key == "ci" and _job_key(job) in suite_jobs:
                continue
            sampled = _sampled_shard(job.get("name", ""))
            if sampled and job.get("conclusion") == "success" and _in_a_matrix(sampled):
                found.setdefault((sampled[0], sampled[2]), set()).add(sampled[1])
        if not found:
            continue
        for source in proof["sources"]:
            if (source["workflow"], source["run"]) == (key.split("_", 1)[0], run["id"]):
                source["sampled"] = [
                    f"{job}: {shard_detail(numbers, total)}"
                    for (job, total), numbers in sorted(found.items())
                ]
    return RECEIPT + json.dumps(proof, separators=(",", ":"))


def _job_key(job: dict[str, Any]) -> Any:
    """One job of one run: its id, or its name where a reader gave no id."""
    return ("id", job["id"]) if job.get("id") is not None else ("name", job.get("name"))


def record_green(
    folder: Path,
    base: str,
    tree: str,
    ci: dict[str, Any],
    ci_jobs: list[dict[str, Any]],
    images: list[dict[str, Any]],
    image_jobs: list[dict[str, Any]],
) -> None:
    """Main's receipt of the tree it inherits. A sampled check passed some shards only: main's
    whole check stays unproven there, so main waits for its own run of every shard and never
    cancels that run as inherited."""
    _record_green(folder, base, tree, ci, _whole_unproven(ci_jobs), images, image_jobs)


def server_tests_selected(parts: list[dict[str, Any]]) -> bool:
    """Whether a pull request's CI ran fewer than every server test. A sampled server check ran
    some shards only, whatever the planner's notes say: a planner that left out `--shards`
    still notes the suite whole."""
    return _server_tests_selected(parts) or any(
        (found := _sampled_shard(job.get("name", ""))) is not None
        and found[0] == CONFIG.checks.server_tests
        for job in parts
    )


def _whole_unproven(ci_jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    whole: dict[str, None] = {}
    sampled: list[dict[str, Any]] = []
    kept = []
    for job in ci_jobs:
        found = _sampled_shard(job.get("name", ""))
        if found is None:
            kept.append(job)
        elif not _in_a_matrix(found):
            # Not a shard of a matrix: its whole job is unproven under its base name.
            sampled.append({"name": found[0]})
        else:
            job_name, _, total = found
            whole.update(dict.fromkeys(f"{job_name} ({n} of {total})" for n in range(1, total + 1)))
    # Named as main's run names them: its parts one check where it groups them.
    sampled += checks([{"name": name, "status": "queued", "conclusion": None} for name in whole])
    # A whole run of a job on this very tree (the gate's own) proves it all the same, unless the
    # job is configured as sampled: main's own CI plans every shard of that one regardless.
    configured = []
    for job in kept:
        part = _PART.fullmatch(job["name"])
        if (part[1] if part else job["name"]) in CONFIG.sampled_shards:
            configured.append(job)
    proven = {job["name"] for job in kept if job.get("conclusion") == "success"}
    sampled = [job for job in sampled if job["name"] not in proven] + configured
    unproven = {job["name"]: {**job, "status": "completed", "conclusion": "sampled"}
                for job in sampled}
    return [job for job in kept if job["name"] not in unproven] + list(unproven.values())


def __getattr__(name: str) -> Any:
    # These two names are reassigned by their owning module rather than copied on import.
    if name == "_paused":
        from merge_github import _paused

        return _paused
    if name == "_planning_reads":
        from merge_train import _planning_reads

        return _planning_reads
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main_checkout() -> Path:
    """The main checkout of the repository the gate works on."""
    return CONFIG.main


def refresh_pull(
    pull: dict[str, Any],
    base: str,
    train: "Train",
    number: str,
    *,
    mechanical: bool = False,
) -> int:
    head = pull["headRefOid"]
    if git("rev-parse", "HEAD") != head or not git("branch", "--show-current"):
        raise Refused(
            "CI is stale; run this gate from the pull request's clean branch worktree to refresh it"
        )
    if git("status", "--porcelain", "--untracked-files=all"):
        raise Refused("CI is stale; the pull request worktree has uncommitted changes")
    # A refreshed green rerun is no longer a failure: its new head, or the resolution of a
    # conflict, waits for CI in the saved place like any other refresh. A fix joins the back.
    unblocked = train.blocked.pop(number, None) is not None
    train.refreshable.discard(number)
    merged = command("git", "merge", "--no-ff", "--no-commit", base, check=False)
    message = "chore: test against current main"
    # The repository's command that resolves the conflicts and moves the numbered files a
    # refresh settles itself; without one no conflict is mechanical and nothing is renumbered.
    rules = CONFIG.command("mechanical_conflicts") is not None

    def refresh_command(call: str) -> subprocess.CompletedProcess[str] | None:
        try:
            return repository_command("mechanical_conflicts", call, head, base)
        except Waiting:
            # The call began clean at the reviewed head. A temporary failure must leave
            # that same worktree available for the next tick's merge attempt.
            checkout = git("rev-parse", "--show-toplevel")
            changed = command(
                "git", "-C", checkout, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                "--name-only", "-z", head, "--", errors="surrogateescape",
            ).stdout
            if changed:
                # Restore only changed tracked paths, including incomplete edits. NUL
                # records and literal pathspecs preserve unusual names without expansion.
                command(
                    "git", "--literal-pathspecs", "-C", checkout, "restore", f"--source={head}",
                    "--staged", "--worktree", "--pathspec-from-file=-", "--pathspec-file-nul",
                    input=changed, errors="surrogateescape",
                )
            git("-C", checkout, "reset", "--merge", head)
            # No untracked files were present at entry; ignored cache files remain intact.
            git("-C", checkout, "clean", "-fd")
            raise

    if mechanical:
        conflicts = git("diff", "--name-only", "--diff-filter=U").splitlines()
        if conflicts:
            Path(git("rev-parse", "--git-path", "MERGE_MSG")).write_text(
                "merge main: conflict in " + ", ".join(conflicts) + "\n"
            )
        # A failed merge without MERGE_HEAD is an operational error, not a resolution.
        if (
            merged.returncode
            and command("git", "rev-parse", "--verify", "MERGE_HEAD", check=False).returncode
        ):
            raise Refused(merged.stderr.strip() or merged.stdout.strip())
    if mechanical and not rules and (conflicts or conflicting(pull)):
        # Without the repository's rules no conflict is mechanical, whether git or only GitHub
        # sees it: the reviewer resolves it.
        where = f" in {', '.join(conflicts)}" if conflicts else ""
        raise Refused(
            f"non-mechanical conflict{where}: the repository resolves no conflict mechanically"
        )
    if mechanical and rules:
        # It resolves the merge in the worktree, stages it and names each file it resolved.
        done = refresh_command("resolve")
        assert done is not None
        if done.returncode:
            if conflicts:
                raise Refused(f"non-mechanical conflict in {', '.join(conflicts)}: {said(done)}")
            raise Refused(said(done))
        message = "merge main: mechanical conflict in " + ", ".join(nonblank_lines(done.stdout))
        merged.returncode = 0
    if merged.returncode:
        conflicts = git("diff", "--name-only", "--diff-filter=U").splitlines()
        if conflicts:
            message = "merge main: conflict in " + ", ".join(conflicts)
            Path(git("rev-parse", "--git-path", "MERGE_MSG")).write_text(message + "\n")
            train.conflicts[number] = head
            train.save()
            raise Refused(
                f"resolve the conflicts in {', '.join(conflicts)}, commit with '{message}', "
                "push, then wait for CI"
            )
        raise Refused(merged.stderr.strip() or merged.stdout.strip())
    if (
        not mechanical
        and rules
        and not command("git", "rev-parse", "--verify", "MERGE_HEAD", check=False).returncode
    ):
        # Git merges two files numbered alike under different names cleanly; the tool that
        # reads them in order then has two heads. The branch's new ones move past main's last,
        # staged, or wait as a conflict: the command then names the files it could not move.
        done = refresh_command("renumber")
        assert done is not None
        if done.returncode and (paths := nonblank_lines(done.stdout)):
            message = "merge main: conflict in " + ", ".join(paths)
            Path(git("rev-parse", "--git-path", "MERGE_MSG")).write_text(message + "\n")
            train.conflicts[number] = head
            train.save()
            raise Refused(
                f"main took the number of {', '.join(paths)} and it cannot be renumbered "
                f"mechanically ({done.stderr.strip()}); renumber the branch's numbered files "
                f"after main's last, commit with '{message}', push, then wait for CI"
            )
        if done.returncode:
            raise Refused(said(done))
        moved = [line.split() for line in nonblank_lines(done.stdout)]
        if any(len(pair) != 2 for pair in moved):
            raise Refused(f"could not read the files the repository renumbered: {done.stdout}")
        if moved:
            message = "merge main: renumber migration " + ", ".join(
                f"{Path(old).name} to {Path(new).name}" for old, new in moved
            )
    # An older run without provenance cannot prove freshness. If main is already contained,
    # an empty commit requests a new pull_request event rather than replaying the old event.
    if WHOLE_REQUEST and Handoff.read(train.path.parent, number) is not None:
        message += "\n\n" + WHOLE_REQUEST
    _commit_and_push(pull, train, number, message, save=unblocked, base=base)
    print(
        f"CI requested on current main {base[:12]}; "
        "wait for the new run, then call this gate again",
        flush=True,
    )
    return 2


def _commit_and_push(
    pull: dict[str, Any], train: "Train", number: str, message: str, *,
    save: bool = False, base: str | None = None, rerun: bool = False,
    queue_recovery: bool = False,
) -> None:
    git("commit", "--allow-empty", "-m", message)
    clear_generated(Path.cwd())
    note = Handoff.read(train.path.parent, number)
    refresh = None
    if base is not None and (note is not None or queue_recovery):
        refresh = {
            "head": pull["headRefOid"],
            "branch": pull["headRefName"],
            "round": note.round if note is not None else None,
            "commit": git("rev-parse", "HEAD"),
            "base": base,
            "failures": 0,
            **({"rerun": True} if rerun else {}),
            **({"queue_recovery": True} if queue_recovery else {}),
        }
        if queue_recovery:
            write_json(train.path.parent / f"merge-refresh-{number}.json", refresh)
    _push_refreshed(pull, train, number, save=save, refresh=refresh)


def _transient_refresh_push(output: str) -> bool:
    # A branch/hook rejection wins over a network failure. GitHub's own server rejection
    # says nothing about the branch and follows the same bounded retry as an HTTP 5xx.
    if named_test_failure(output) or re.search(
        r"\[remote rejected\](?![^\n]*\((?:Internal Server Error|Service Unavailable|Bad Gateway)\)\s*$)"
        r"|\[rejected\]|non-fast-forward|protected branch|hook (?:declined|rejected)"
        r"|(?:HTTP(?:/\d(?:\.\d)?)?|returned error:)\s+4\d\d\b"
        r"|non-200 OK status code:\s+4\d\d\b"
        r"|authentication failed|permission denied",
        output, re.IGNORECASE | re.MULTILINE,
    ):
        return False
    return github_server_error(output) or short_of_memory(output) or bool(re.search(
        r"remote end hung up unexpectedly|connection (?:was )?(?:reset|timed out)"
        r"|operation timed out|(?:HTTP(?:/\d(?:\.\d)?)?|returned error:)\s+5\d\d\b"
        r"|could not resolve host|couldn't connect to server|failed to connect to"
        r"|network is unreachable"
        r"|waiting for a push slot:",
        output, re.IGNORECASE,
    ))


def note_github_server_errors(folder: Path) -> None:
    # Merge and refresh callers hold merge.lock. One marker covers all pull requests and
    # both operations until a successful merge or push proves that writes work again.
    marker = folder / "github-server-errors"
    if marker.exists():
        return
    notice = {"line": "GitHub server errors: merges and pushes wait"}
    # Reuse the wake's operational notices, which stay pending until delivery succeeds.
    write_json(folder / "stuck.pending" / "github-server-errors.json", notice)
    write_json(marker, notice)


@contextmanager
def _machine_errors_lock(folder: Path) -> Iterator[None]:
    # Restack pushes hold a start lock rather than merge.lock. All callers serialize this
    # state independently, without trying to take a merge lock they may already hold.
    folder.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(folder / "machine-errors.lock", os.O_CREAT | os.O_RDWR, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def note_machine_result(folder: Path, error: str | None) -> None:
    # One outage covers all pull requests and local commands. A successful command cannot
    # clear a failure from another command in the same tick.
    with _machine_errors_lock(folder):
        marker = folder / "machine-errors"
        tick = os.environ.get("WORKFLOW_MACHINE_ERROR_TICK", "")
        if error is not None:
            if marker.exists():
                notice = json.loads(marker.read_text())
            else:
                notice = {"line": f"Machine error: {error}; gate commands wait"}
                write_json(folder / "stuck.pending" / f"machine-errors-{uuid.uuid4().hex}.json", notice)
            # A direct handoff can overwrite the latest event between this tick's
            # failure and a later success. Keep each tick's failure independently.
            failed_ticks = set(notice.get("failed_ticks", [notice.get("tick", "")])) - {""}
            if tick:
                failed_ticks.add(tick)
            write_json(marker, {**notice, "tick": tick, "event": uuid.uuid4().hex,
                                "failed_ticks": sorted(failed_ticks)})
        elif tick and marker.exists():
            observed = json.loads(marker.read_text())
            write_json(folder / "machine-errors-checked", {"tick": tick, "event": observed["event"]})


def finish_machine_error_tick(folder: Path, tick: str) -> None:
    with _machine_errors_lock(folder):
        marker = folder / "machine-errors"
        checked = folder / "machine-errors-checked"
        observed = json.loads(checked.read_text()) if checked.exists() else None
        if marker.exists():
            active = json.loads(marker.read_text())
            failed_ticks = set(active.get("failed_ticks", [active.get("tick", "")])) - {""}
            failed = tick in failed_ticks
            if (
                observed is not None and observed["tick"] == tick
                and not failed and observed["event"] == active["event"]
            ):
                marker.unlink()
            elif failed:
                failed_ticks.remove(tick)
                write_json(marker, {**active, "failed_ticks": sorted(failed_ticks)})
        if observed is not None and observed["tick"] == tick:
            checked.unlink(missing_ok=True)


def _push_refreshed(
    pull: dict[str, Any], train: "Train", number: str, *,
    save: bool = False, refresh: dict[str, Any] | None = None,
) -> None:
    head = pull["headRefOid"]
    path = train.path.parent / f"merge-refresh-{number}.json"
    try:
        pushed = push("origin", f"HEAD:{pull['headRefName']}")
    except PushWaiting:
        # The worktree was clean on the published head: the next call merges main again.
        git("reset", "--keep", head)
        path.unlink(missing_ok=True)
        raise
    if pushed.returncode:
        retryable = _transient_refresh_push(pushed.output)
        if retryable and github_server_error(pushed.output):
            note_github_server_errors(train.path.parent)
        if refresh is not None and retryable:
            refresh["failures"] += 1
            if refresh["failures"] < 3:
                write_json(path, refresh)
                error = " ".join(pushed.refusal.splitlines())
                raise Waiting(
                    f"could not push the refreshed branch (transient failure {refresh['failures']}"
                    f" of 3); retrying next tick: {error}"
                )
        path.unlink(missing_ok=True)
        raise Refused(f"could not push the refreshed branch: {pushed.refusal}")
    _finish_refresh(train, number, head, save=save, rerun=bool(refresh and refresh.get("rerun")))


def _finish_refresh(
    train: "Train", number: str, head: str, *, save: bool = False, rerun: bool = False,
) -> None:
    (train.path.parent / "github-server-errors").unlink(missing_ok=True)
    if rerun:
        train.reruns[number] = git("rev-parse", "HEAD")
    if save or rerun:
        train.save()
    note = Handoff.read(train.path.parent, number)
    if note is not None:
        # Only this gate may advance the authorization through a mechanical refresh.
        # A crash before this write conservatively hands the new head to a reviewer.
        if note.head != head:
            raise Refused("the merge handoff changed during refresh")
        note.head = git("rev-parse", "HEAD")
        note.save(train.path.parent, number)
        train.approved[number] = note.head
        train.save()
    (train.path.parent / f"merge-refresh-{number}.json").unlink(missing_ok=True)


def saved_refresh(folder: Path, number: str, note: Handoff | None) -> dict[str, Any] | None:
    path = folder / f"merge-refresh-{number}.json"
    pending = json.loads(path.read_text()) if path.exists() else None
    if pending is not None and (
        note is None
        or pending["head"] != note.head
        or pending["branch"] != note.branch
        or pending["round"] != note.round
        or type(pending["failures"]) is not int
        or not (0 if pending.get("queue_recovery") else 1) <= pending["failures"] < 3
    ):
        raise Refused("the saved refresh no longer matches the passed review handoff")
    return pending


def clear_generated(worktree: Path) -> None:
    if not CONFIG.refresh.clear_generated:
        return
    try:
        root = Path(git("-C", str(worktree), "rev-parse", "--show-toplevel"))
        CONFIG.refresh.clear(root)
    except (workflow_config.ConfigError, OSError) as error:
        raise Refused(str(error)) from error


@contextmanager
def _pre_train_lock(folder: Path, number: str) -> Iterator[None]:
    # Clean passing handoffs need no merge lock. Serialize their receipts with wait/failure
    # writers separately; those take merge.lock first, never while holding this lock.
    with os.fdopen(os.open(
        folder / f"pre-train-checks-{number}.lock", os.O_CREAT | os.O_RDWR, 0o600,
    ), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def pre_train_checks(number: str, folder: Path, *, locked: bool = True) -> str | None:
    """A failed local inventory must neither join nor stay approved for a prefix.

    A repository that names no `pre_train_checks` command has none to fail. A caller that does
    not hold the merge lock (a handoff) takes it only to record or clear an outcome. A first
    wait keeps its line entry but withdraws batch approval until the next call passes.
    Machine errors keep waiting on the same head without spending that retry. A pass is reused
    only for the same head, remote main and configured command, with no recorded wait or
    machine error. An in-flight event prevents an older pass from replacing a newer outcome."""
    path = folder / f"pre-train-wait-{number}.json"
    passed = folder / f"pre-train-pass-{number}.json"
    words = CONFIG.command("pre_train_checks")
    identity = None
    pending = {"event": uuid.uuid4().hex}
    if words is not None:
        head = git("rev-parse", "HEAD")
        main = git("ls-remote", "--exit-code", "origin", "refs/heads/main").split()
        if len(main) != 2 or main[1] != "refs/heads/main" or not re.fullmatch(r"[0-9a-f]{40}", main[0]):
            raise Refused("could not read main for pre-train checks")
        identity = {
            "head": head, "main": main[0],
            # Keep command text and resolved installation paths out of the saved record.
            "command": hashlib.sha256(json.dumps(
                [CONFIG.commands.pre_train_checks, words], sort_keys=True,
            ).encode()).hexdigest(),
        }
    with _pre_train_lock(folder, number):
        observed = json.loads(path.read_text()) if path.exists() else None
        try:
            cached = json.loads(passed.read_text())
        except (FileNotFoundError, ValueError):
            cached = None
        if (
            identity is not None and cached == identity and observed is None
            and not (folder / "machine-errors").exists()
        ):
            print(
                f"pre-train checks: passed on {head} against {main[0]}, reused", flush=True,
            )
            return None
        if identity is not None:
            # Invalidate the old pass before running, including a command that cannot start
            # or times out. Concurrent calls may publish only their own still-current event.
            write_json(passed, pending)
        else:
            passed.unlink(missing_ok=True)
    if identity is not None:
        # The command may read origin/main itself. On a miss, test against a fetched main,
        # rather than label checks run against a stale tracking ref with the remote's head.
        git("fetch", "origin", "main")
        identity["main"] = git("rev-parse", "origin/main")
    try:
        done = repository_command("pre_train_checks")
    except TimedOut as error:
        if not machine_error(error.output, Path.cwd()):
            raise
        done = subprocess.CompletedProcess([], 124, error.output, "")
    if done is None or done.returncode == 0:
        with _pre_train_lock(folder, number):
            if not path.exists() and not (folder / "machine-errors").exists():
                current = json.loads(passed.read_text()) if passed.exists() else None
                if identity is not None and current == pending:
                    write_json(passed, identity)
                if done is not None:
                    print(done.stdout, end="", flush=True)
                    print(done.stderr, end="", file=sys.stderr, flush=True)
                return None
    with (
        nullcontext() if locked else handoff_lock(folder, number),
        _pre_train_lock(folder, number),
    ):
        previous = json.loads(path.read_text()) if path.exists() else None
        error = (
            machine_error(done.stdout + "\n" + done.stderr, Path.cwd())
            if done and done.returncode else None
        )
        if done is not None:
            note_machine_result(folder, error)
        if done is None or done.returncode == 0:
            # A pass may clear only the outcome it retried. Another gate can record a
            # newer wait while this command runs or while this handoff waits for the lock.
            if previous == observed:
                path.unlink(missing_ok=True)
                current = json.loads(passed.read_text()) if passed.exists() else None
                if identity is not None and current == pending:
                    write_json(passed, identity)
        else:
            passed.unlink(missing_ok=True)
            head = git("rev-parse", "HEAD")
            output = done.stdout + done.stderr
            first_line = error or next(iter(output.splitlines()), f"command exited {done.returncode}")
            outcome = f"exit {done.returncode}: {first_line}"
            if error is not None or (
                done.returncode == 75
                and not named_test_failure(done.stdout + "\n" + done.stderr)
            ):
                if (
                    error is not None or previous is None
                    or previous["head"] != head or previous.get("machine")
                ):
                    # Approval goes first: a batch reads it, not this record. A stop between
                    # the two writes leaves an unapproved member, which a pass approves again.
                    train = Train(folder)
                    train.approved.pop(number, None)
                    train.save()
                    write_json(path, {
                        "head": head, "outcome": outcome, "event": uuid.uuid4().hex,
                        **({"machine": True} if error is not None else {}),
                    })
                    wait = f"pre-train checks of {number} wait: {error or first_line}"
                    print(wait, flush=True)
                    return wait
                reason = (
                    "pre-train checks could not finish twice on the same head: "
                    f"first {previous['outcome']}; second {outcome}"
                )
                write_json(path, {**previous, "second": outcome, "event": uuid.uuid4().hex})
            else:
                reason = "pre-train checks failed; fix the inventory before joining the merge train"
                path.unlink(missing_ok=True)
            train = Train(folder)
            members = train.prefixes["members"] if train.prefixes else []
            for member in members:
                if member["number"] == number:
                    _drop_prefix(train, number)
                    break
            train.remove(number)
            Handoff.path(folder, number).unlink(missing_ok=True)
            (folder / f"merge-refresh-{number}.json").unlink(missing_ok=True)
            print(done.stdout, end="", flush=True)
            print(done.stderr, end="", file=sys.stderr, flush=True)
            raise Refused(reason)
    if done is not None:
        print(done.stdout, end="", flush=True)
        print(done.stderr, end="", file=sys.stderr, flush=True)
    return None


@contextmanager
def handoff_lock(folder: Path, number: str) -> Iterator[None]:
    """The merge lock, held by a handoff: how long it held it goes to the wake log."""
    with (folder / "merge.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        taken = time.monotonic()
        try:
            yield
        finally:
            held = time.monotonic() - taken
            try:
                wake_log(f"handoff {number} held the merge lock for {held:.1f} s")
            except OSError as error:
                print(f"could not log the handoff's hold of the merge lock: {error}", flush=True)


def _confirm_head(branch: str, head: str) -> None:
    """Under the merge lock: the branch's head on GitHub is still `head`. One try of git, bounded
    by HEAD_CHECK_TIMEOUT, with no gh call: it waits for neither GitHub's budget nor a call slot."""
    ref = f"refs/heads/{branch}"
    try:
        done = run_command("git", "ls-remote", "--heads", "origin", ref, timeout=HEAD_CHECK_TIMEOUT)
    except CommandTimeout:
        raise Refused("could not confirm the head; try again") from None
    if done.returncode:
        raise Refused("could not confirm the head; try again")
    # A pattern matches the end of a ref's name: only the branch's own line counts.
    if [line.split() for line in done.stdout.splitlines() if line.endswith(f"\t{ref}")] != [
        [head, ref]
    ]:
        raise Refused("the pull request head changed during the handoff; review it again")


def _failing(pull: dict[str, Any]) -> set[str]:
    return {check.get("name", check.get("context", "unknown")) for check in _failed_rollup(pull)}


def _usual_reviewer(folder: Path, number: str, head: str, why: str) -> NoReturn:
    """Leave the round to the usual reviewer: the tick stops this one and starts that one."""
    (folder / f"review-{number}.usual-reviewer").write_text(head + "\n")
    raise Refused(
        f"this round needs the usual reviewer: {why}; end with review finished, and the tick "
        "starts the usual reviewer"
    )


Round = tuple[int, str | None, str | None]


def _latest_round(reviews: list[dict[str, Any]]) -> tuple[list[Round], Round | None]:
    """Every independent review round, as (round, result, head), and the latest of them."""
    rounds = []
    for review in reviews:
        match = re.match(
            r"^<!-- workflow-review round=([0-9]+)(?: result=(sent-back|passed))? -->",
            review.get("body") or "",
        )
        if match:
            rounds.append((int(match[1]), match[2], review.get("commit_id")))
    latest = max(enumerate(rounds), key=lambda r: (r[1][0], r[0]))[1] if rounds else None
    return rounds, latest


@dataclass
class FastLane:
    """What lets a pull request merge in the fast lane: the older main its CI tested, and how many
    commits main took since."""

    older: str
    commits: int


def _fast_lane_record(folder: Path) -> list[dict[str, Any]]:
    """The gate's own fast-lane squashes, newest last. An unreadable record holds none: main
    pending on them then waits for main's CI, as for any other push."""
    try:
        merges = json.loads((folder / FAST_LANE_RECORD).read_text())["merges"]
    except FileNotFoundError, ValueError, KeyError, TypeError:
        return []
    return [entry for entry in merges if isinstance(entry, dict)] if isinstance(merges, list) else []


def _fast_lane_main(base: str, health: Health, folder: Path) -> str | None:
    """Why main stops the fast lane, or None: main's latest CI is green, or main is pending only
    on the gate's own fast-lane squashes since its last green commit, none of them red."""
    if health.state in MERGING:
        return None
    if health.state != "pending":
        return f"main is {health.state}"
    squashes = {entry.get("commit") for entry in _fast_lane_record(folder)}
    commit, state = base, health.state
    for _ in range(FAST_LANE_KEPT + 1):
        if state == "red":
            return f"main is red at {commit[:12]}"
        if state in MERGING:
            return None
        if commit not in squashes:
            return "main is pending on a commit the fast lane did not merge"
        parent = command("git", "rev-parse", "--verify", "--quiet", f"{commit}^", check=False)
        if parent.returncode:
            return "main is pending, and its history cannot be read"
        commit = parent.stdout.strip()
        state = push_health(commit).state
    return "main is pending on too many fast-lane merges"


def _tested_older_main(parts: list[dict[str, Any]], base: str, head: str) -> tuple[str, str] | None:
    """The merge with an older main its CI tested, and that main: one main has since moved past."""
    for job in parts:
        if job["name"] != CI_PLAN:
            continue
        for note in job_notes(job):
            if note.get("title") != NOTES.merge_tested:
                continue
            merge = note["message"].strip()
            if not re.fullmatch(r"[0-9a-f]{40}", merge):
                continue
            parents = [parent["sha"] for parent in api(f"{API}/git/commits/{merge}")["parents"]]
            if (
                len(parents) == 2
                and parents[1] == head
                and parents[0] != base
                and not command(
                    "git", "merge-base", "--is-ancestor", parents[0], base, check=False
                ).returncode
            ):
                return merge, parents[0]
    return None


def _main_files_since(older: str, base: str) -> set[str]:
    """Every file one of main's commits after `older` changed, each by its own commit."""
    listed = command(
        "git", "log", "--format=", "--name-only", "-z", "--no-renames",
        "--diff-merges=first-parent", f"{older}..{base}",
    ).stdout
    return {path.strip("\n") for path in listed.split("\0") if path.strip("\n")}


def fast_lane(
    pull: dict[str, Any], base: str, health: Health, number: str, folder: Path
) -> tuple[FastLane | None, str]:
    """Whether a pull request merges as it is: a passed review on its head, every check green on
    it, GitHub reporting it mergeable, and CI that tested its merge with an older main M, when
    none of main's commits since M changed one of its files or a hot path, and main's latest CI
    is green. Returns what lets it, or None and why not. A pull request that needs more than its
    own CI (a whole suite in a prefix, image checks) takes the usual path."""
    if not CONFIG.merge_fast_lane:
        return None, "the fast lane is turned off"
    head = pull["headRefOid"]
    try:
        if conflicting(pull) or pull["mergeable"] != "MERGEABLE":
            return None, "GitHub does not report it mergeable"
        if pull.get("mergeStateStatus") in ("BEHIND", "BLOCKED"):
            # The repository wants branches up to date, or more than this gate checks.
            return None, f"GitHub reports it {pull['mergeStateStatus'].lower()}"
        if failed_checks(pull) or not _passing_rollup(pull):
            return None, "not every check passed on its head"
        if health.state not in (*MERGING, "pending"):
            return None, f"main is {health.state}"
        ci = runs("ci", head, pull=True)
        if not ci:
            return None, f"{CI_RESULT} has not run on its head"
        parts = jobs(ci[0])
        if verdict(ci[0], parts)[0] != "green":
            return None, "its latest CI run is not green"
        if command("git", "cat-file", "-e", head, check=False).returncode:
            git("fetch", "origin", head)
        tested = _tested_older_main(parts, base, head)
        if tested is None:
            return None, "its CI tested no merge with an older main"
        merge_sha, older = tested
        latest = _latest_round(api(f"{API}/pulls/{number}/reviews"))[1]
        if latest is None or latest[1:] != ("passed", head):
            return None, "no passed review on its head"
        own = set(changed_files(older, head))
        since = _main_files_since(older, base)
        if shared := sorted(own & since):
            return None, "main's newer commits changed " + ", ".join(shared[:5])
        if hot := sorted(path for path in own | since if CONFIG.hot_paths_of(path)):
            return None, "a hot path is changed: " + ", ".join(hot[:5])
        tree = api(f"{API}/git/commits/{merge_sha}")["tree"]["sha"]
        local = _merge_tree(older, head)
        if local != tree:
            return None, "a local merge differs from the merge its CI tested"
        if CONFIG.jobs:
            current_tree = _merge_tree(base, head)
            if matrix_unproven(ci[0], parts, current_tree or ""):
                return None, "the current merge has no proof for the skipped CI jobs"
        if server_tests_selected(parts) or (
            "server_whole" in CONFIG.checks.prefix_only
            and (NOTES.server_tests, "none") not in _planner_notes(parts, CI_PLAN)
        ):
            return None, "it needs every server test on its merge"
        if browser_needed(older, local):
            own_e2e = [] if "browser_whole" in CONFIG.checks.prefix_only else runs(
                "e2e", head, pull=True
            )[:1]
            if not (own_e2e and whole_suite(own_e2e[0], jobs(own_e2e[0]), tree)):
                return None, "it needs the whole browser suite on its merge"
        if images_needed(head, older, pull["statusCheckRollup"]):
            return None, f"it needs {IMAGES} checks"
        # Main last: reading the commits it is pending on costs a read each.
        why = _fast_lane_main(base, health, folder)
        if why:
            return None, why
        commits = len(nonblank_lines(command("git", "rev-list", f"{older}..{base}").stdout))
    except Waiting:
        raise
    except Refused as error:
        return None, str(error)
    except (KeyError, TypeError, ValueError, IndexError, StopIteration) as error:
        # Unreadable evidence proves nothing: the usual path judges the pull request.
        return None, f"unreadable evidence: {error!r}"
    return FastLane(older, commits), ""


def _overtaken(folder: Path) -> dict[str, Any]:
    try:
        held = json.loads((folder / FAST_LANE_FRONT).read_text())
    except FileNotFoundError, ValueError:
        return {}
    return held if isinstance(held, dict) else {}


def _front_turn(folder: Path, number: str) -> None:
    """The first member the fast lane overtook takes its turn: from now the lane waits for it."""
    held = _overtaken(folder)
    if held.get("number") == number and not held.get("turn"):
        write_json(folder / FAST_LANE_FRONT, {"number": number, "turn": True})


def _line_first(
    train: "Train", number: str, base: str, health: Health, folder: Path
) -> tuple[int | None, str, Health, str]:
    """Before the fast lane moves main under the first member: a first member whose prefix passed
    merges first, and once the fast lane has overtaken the first member and it has had its turn
    since, on the main the lane left, the lane waits until it merges or leaves the front. So a
    member on the usual path is overtaken in one tick at most. Returns the call's exit once the
    caller's own prefix merged too, else main, its health and why the fast lane waits ("": it
    may go on)."""
    front = train.front()
    if front in (None, number):
        return None, base, health, ""
    record = train.prefixes
    member = (
        next((m for m in record["members"] if m["number"] == front), None)
        if record is not None and record["base"] == base
        else None
    )
    if member is not None and member["scratch"] is not None and health.state in MERGING:
        found = _prefix_state(member, train)
        if found.state == "green":
            merged: list[str] = []

            def stop(message: str, *, then: str = "wait") -> int | None:
                if number in merged:
                    return _batch_report(train, merged, number, message)
                print(message, flush=True)
                return None

            try:
                done = _merge_prefixes(train, folder, number, merged, stop)
            except (Refused, KeyError, TypeError, ValueError, IndexError) as error:
                if number in merged:
                    return (
                        _batch_report(train, merged, number, f"the merge train stopped: {error}"),
                        base, health, "",
                    )
                raise
            if number in merged:
                return done, base, health, ""
            if not merged:
                return None, base, health, f"the passed prefix of pull request {front} merges first"
            base, health = refresh_health(folder)
            print(health.line, flush=True)
            return _line_first(train, number, base, health, folder)
    held = _overtaken(folder)
    if held.get("number") == front and held.get("turn"):
        return None, base, health, (
            f"pull request {front} was overtaken once and has had its turn since; the fast lane "
            "waits until it merges"
        )
    return None, base, health, ""


def _fast_lane_merge(
    train: "Train", number: str, pull: dict[str, Any], base: str, lane: FastLane, folder: Path
) -> int:
    """Squash the pull request as it is, with no Workflow-Proof line: the gate proved nothing of
    the merged tree, and main's CI runs whole on it. A red main then stops every merge."""
    current_base, current_health = refresh_health(folder)
    if current_base != base:
        raise Waiting("main moved during the fast lane check; run this gate again")
    # The same main: its pending commits were judged a moment ago.
    if current_health.state not in (*MERGING, "pending"):
        raise Waiting(f"fast lane: main is {current_health.state}")
    head = pull["headRefOid"]
    # GitHub refuses a merge for a short while after its base moved, as right after the previous
    # fast-lane squash of the same tick: retried as a batch member's squash is.
    for attempt in range(1, SQUASH_ATTEMPTS + 1):
        done = squash_attempt(number, head, "", folder)
        if not done.returncode:
            break
        error = "\n".join((done.stdout, done.stderr)).strip()
        print(f"squash of {number} refused (attempt {attempt}): {error}", flush=True)
        if git("ls-remote", "origin", "refs/heads/main").split()[0] != base:
            raise Waiting("main moved during the fast lane check; run this gate again")
        if attempt == SQUASH_ATTEMPTS:
            raise Refused(f"could not merge pull request {number}: {error}")
        command("sleep", str(SQUASH_RETRY_SECONDS))
    front = train.front()
    train.remove(number)
    if front not in (None, number) and _overtaken(folder).get("number") != front:
        try:
            write_json(folder / FAST_LANE_FRONT, {"number": front, "turn": False})
        except OSError as error:
            print(f"could not note the overtaken first member: {error}", flush=True)
    if train.prefixes is not None:
        # Main moved under them: the prefixes are built again from the new main.
        _drop_line(train)
    try:
        _note_fast_lane(folder, number, base)
    except (Refused, OSError, ValueError) as error:
        # The squash succeeded. Without the note, main pending on it waits for main's CI.
        print(f"could not note the fast-lane merge: {error}", flush=True)
    print(
        f"merge train: pull request {number} merged in the fast lane: its CI passed with main "
        f"{lane.older[:12]}, and main's {lane.commits} newer commits changed none of its files; "
        "main's CI runs whole on the merge",
        flush=True,
    )
    print(done.stdout.strip(), flush=True)
    return 0


def _note_fast_lane(folder: Path, number: str, base: str) -> None:
    """The wake counts the merge; the record names its squash, on which main may be pending."""
    write_json(folder / FAST_LANE_PENDING / f"{uuid.uuid4().hex}.json", {"number": number})
    git("fetch", "--quiet", "origin", "main")
    squash = git("rev-parse", "origin/main")
    parent = command("git", "rev-parse", "--verify", "--quiet", f"{squash}^", check=False)
    if parent.stdout.strip() != base:
        # Another push landed too, or GitHub has not moved main yet: main pending on it waits
        # for main's CI.
        print(
            f"fast lane: main {squash[:12]} is not the squash of {number} on {base[:12]}; "
            "the next fast-lane merge waits for main's CI",
            flush=True,
        )
        return
    merges = _fast_lane_record(folder)[-(FAST_LANE_KEPT - 1):]
    write_json(
        folder / FAST_LANE_RECORD,
        {"merges": [*merges, {"number": number, "commit": squash, "base": base}]},
    )


def fast_lane_turn(number: str, folder: Path) -> int:
    """The tick's call for a handed-off member behind the first: it merges in the fast lane, or
    keeps its place untouched (3)."""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "merge.lock").open("w") as lock, _sweeping(folder):
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            pull = read_pull(number)
            head = pull["headRefOid"]
            train = Train(folder)
            note = Handoff.read(folder, number)
            if (
                not ready(pull)
                or note is None
                or note.branch != pull["headRefName"]
                or not authorized(folder, number, head)
                or (folder / f"merge-refresh-{number}.json").exists()
            ):
                raise Waiting("its handoff is not at its current head")
            # The worktree its pre-train checks run in holds the head that merges.
            if (
                git("rev-parse", "HEAD") != head
                or git("status", "--porcelain")
                or git("branch", "--show-current") != pull["headRefName"]
            ):
                raise Waiting("its worktree is not clean at its head")
            if number not in train.queue or number in train.blocked:
                raise Waiting("it is not waiting in the line")
            base, health = refresh_health(folder)
            lane, why = fast_lane(pull, base, health, number, folder)
            if lane is None:
                raise Waiting(why)
            done, moved, health, why = _line_first(train, number, base, health, folder)
            if done is not None:
                return done
            if why:
                raise Waiting(why)
            if moved != base:
                base = moved
                lane, why = fast_lane(pull, base, health, number, folder)
                if lane is None:
                    raise Waiting(why)
        except (Refused, KeyError, TypeError, ValueError, IndexError, OSError) as error:
            # Nothing of this member is judged yet: its turn at the front judges it.
            print(f"fast lane: pull request {number} keeps its place: {error}", flush=True)
            return 3
        try:
            if pre_train_checks(number, folder):
                return 3
            return _fast_lane_merge(train, number, pull, base, lane, folder)
        except Refused as error:
            # Unread evidence, or a squash GitHub kept refusing: its turn at the front judges it.
            print(f"fast lane: pull request {number} keeps its place: {error}", flush=True)
            return 3


def handoff(number: str, folder: Path) -> int:
    """A published passed round is required before the reviewer can leave.

    Its own pull request is checked, and its place in the line judged, before the merge lock is
    taken. Under the lock the handoff only confirms its head with git, joins the line and saves
    its note: the other members' order is the tick's to read, at the turn of the line.
    """
    folder.mkdir(parents=True, exist_ok=True)
    pull = read_pull(number)
    head = pull["headRefOid"]
    # Checks failed only for an unreachable advisory service: the tick waits and re-runs.
    if (
        not ready(pull)
        or conflicting(pull)
        or (failed_checks(pull) and not pull_service_wait(pull, folder, number))
    ):
        raise Refused("only a ready, non-conflicting pull request can be handed off")
    if git("rev-parse", "HEAD") != head or git("status", "--porcelain"):
        raise Refused("handoff requires the clean published pull request worktree")
    if git("branch", "--show-current") != pull["headRefName"]:
        raise Refused("handoff requires the pull request branch")
    reviews = api(f"{API}/pulls/{number}/reviews")
    rounds, latest = _latest_round(reviews)
    if latest is None or latest[1:] != ("passed", head):
        raise Refused("the latest independent round must have passed on the current head")
    from conflict_review import Scope, named_reviewer, passed

    current = next(
        review
        for review in reversed(reviews)
        if review.get("commit_id") == head
        and (review.get("body") or "").startswith(
            f"<!-- workflow-review round={latest[0]} result=passed -->"
        )
    )
    conflict = re.search(
        r"^<!-- workflow-conflict extends=([0-9a-f]{40}) -->$",
        current["body"],
        re.MULTILINE,
    )
    if "<!-- workflow-conflict" in current["body"] and conflict is None:
        raise Refused("conflict round needs full review: invalid conflict marker")
    # The cheaper reviewer `conflict_review` names was started for a small conflict: anything
    # beyond resolving it within its lines is the usual reviewer's.
    named = CONFIG.conflict_review if named_reviewer(folder, number) else None
    if named is not None and conflict is None:
        _usual_reviewer(
            folder, number, head, "the reviewer of a small conflict passes no full review"
        )
    if conflict:
        try:
            scope = Scope.read(folder, number)
            if (
                scope is None
                or scope.head != conflict[1]
                or passed(reviews, scope.head) is None
            ):
                raise ValueError("conflict round lacks its scope or earlier passed round")
            if named is not None:
                try:
                    lines, outside = scope.size(Path.cwd(), head)
                except (ValueError, subprocess.SubprocessError, CommandTimeout) as error:
                    _usual_reviewer(folder, number, head, str(error))
                if outside:
                    _usual_reviewer(
                        folder, number, head, f"the resolution changes {', '.join(outside)} too"
                    )
                if named.max_changed_lines is not None and lines > named.max_changed_lines:
                    _usual_reviewer(
                        folder,
                        number,
                        head,
                        f"the conflict and its resolution take {lines} lines in "
                        f"{', '.join(scope.files)}, more than the {named.max_changed_lines} of "
                        "conflict_review.max_changed_lines",
                    )
            scope.validate(Path.cwd(), head)
        except (ValueError, OSError, TypeError) as error:
            raise Refused(f"conflict round needs full review: {error}") from error
    pre_train_checks(number, folder, locked=False)
    note = Handoff(head, max(r[0] for r in rounds), pull["headRefName"])
    checked = pull
    attempts = waits = 0
    view: OwnView | None = None
    while True:
        if view is None:
            if attempts == HANDOFF_ATTEMPTS:
                raise Waiting(
                    "the merge line kept changing this pull request's place; run the handoff again"
                )
            attempts += 1
            if pull is not checked:
                # A check failed since the first read: judged as the first read was.
                if failed_checks(pull) and not pull_service_wait(pull, folder, number):
                    raise Refused("only a ready, non-conflicting pull request can be handed off")
                checked = pull
            view = OwnView(folder, number)
            before = view.member(number)
            outcome: Refused | None = None
            try:
                view.claim(number, pull)
            except Refused as error:
                if not view.judged:
                    raise
                outcome = error
        # Read again just before the lock: GitHub's budget, its call slots and its retries are
        # waited for here, never while the lock is held.
        fresh = read_pull(number)
        if (fresh["headRefOid"], fresh["headRefName"]) != (head, pull["headRefName"]):
            raise Refused("the pull request head changed during the handoff; review it again")
        if not ready(fresh) or conflicting(fresh):
            raise Refused("only a ready, non-conflicting pull request can be handed off")
        if _failing(fresh) - _failing(pull):
            # A check failed meanwhile: judged again, as the first read was.
            pull, view = fresh, None
            continue
        read = time.monotonic()
        with handoff_lock(folder, number):
            if time.monotonic() - read > FRESH_READ_SECONDS:
                # Another holder kept the lock long enough for that read to be old: let it go
                # and read again.
                waits += 1
                if waits > LOCK_WAITS:
                    raise Waiting("the merge lock stayed busy; run the handoff again")
                continue
            _confirm_head(pull["headRefName"], head)
            train = Train(folder)
            if train.member(number) != before:
                # The tick or a gate changed its place meanwhile: judge it again.
                pull, view = fresh, None
                continue
            # Another caller can finish newer checks while this handoff reads GitHub.
            # Its saved outcome supersedes this handoff's own earlier result.
            path = folder / f"pre-train-wait-{number}.json"
            saved = json.loads(path.read_text()) if path.exists() else None
            pre_train_wait = saved is not None and saved["head"] == head
            if pre_train_wait and "second" in saved:
                raise Refused(
                    "pre-train checks could not finish twice on the same head: "
                    f"first {saved['outcome']}; second {saved['second']}"
                )
            if pre_train_wait:
                # The handoff authorizes a retry, but a batch must wait for these checks.
                view.approved.pop(number, None)
            train.admit(view)
            # Queued and passed over in its place until the tick's re-run is green; a wait
            # before it was queued is no handoff.
            if outcome is not None and not (isinstance(outcome, Waiting) and number in train.queue):
                raise outcome
            note.save(folder, number)
        waiting = "; waiting for pre-train checks on the next tick" if pre_train_wait else ""
        print(f"pull request {number} handed to the tick after round {note.round}{waiting}")
        return 0


def merge(number: str, folder: Path, *, delegated: bool = False) -> int:
    folder.mkdir(parents=True, exist_ok=True)
    # The sweep leaves first, while the lock is still held.
    with (folder / "merge.lock").open("w") as lock, _sweeping(folder):
        print("waiting for the merge lock", flush=True)
        fcntl.flock(lock, fcntl.LOCK_EX)
        pull = read_pull(number)
        note = folder / f"batch-merged-{number}"
        if pull["state"] == "MERGED" and note.exists():
            by = json.loads(note.read_text())["by"]
            call = (
                "an earlier gate call of its own"
                if by == number
                else f"the gate call of pull request {by}"
            )
            print(
                f"merge train: pull request {number} already merged in a batch, through "
                f"{call}. Do not call the gate again; do its after-merge duties and finish.",
                flush=True,
            )
            return 0
        if delegated:
            pending = saved_refresh(folder, number, Handoff.read(folder, number))
            reviewed = pending["head"] if pending is not None else pull["headRefOid"]
            if not authorized(folder, number, reviewed) or (
                pending is not None
                and (
                    pull["headRefOid"] not in (pending["head"], pending["commit"])
                    or pull["headRefName"] != pending["branch"]
                )
            ):
                raise Refused("the head changed since the passed review handoff")
            pending_path = folder / f"merge-refresh-{number}.json"
            expected = pending["commit"] if pending is not None else pull["headRefOid"]
            if git("rev-parse", "HEAD") != expected or git("status", "--porcelain"):
                raise Refused("the handed-off worktree is no longer clean at the reviewed head")
            if git("branch", "--show-current") != pull["headRefName"]:
                raise Refused("the handed-off worktree is on a different branch")
        if not ready(pull):
            raise Refused("only an open, ready pull request based on main can merge")
        if pre_train_checks(number, folder):
            return 3
        if delegated and pending is not None and (
            pull["headRefOid"] == pending["commit"]
            # GitHub's pull request can still read the old head after the host took the push.
            or git("ls-remote", "origin", f"refs/heads/{pending['branch']}").split()[:1]
            == [pending["commit"]]
        ):
            # The server accepted this exact push before the connection failed. No second
            # push is needed, and a newer main must not reset the now-published commit.
            train = Train(folder)
            unblocked = train.blocked.pop(number, None) is not None
            train.refreshable.discard(number)
            _finish_refresh(
                train, number, pending["head"], save=unblocked,
                rerun=bool(pending.get("rerun")),
            )
            print("the refreshed branch is published; waiting for its CI", flush=True)
            return 2
        # A direct retry can observe recovery before the next tick. Reconcile suspension
        # against freshly read main health, rather than the previous gate's report.
        base, health = refresh_health(folder)
        print(health.line, flush=True)
        train = Train(folder)
        claimed = train.claim(number, pull)
        # A pull request whose CI passed with an older main that has since changed none of its
        # files merges as it is, wherever it waits in the line; a saved refresh finishes first.
        if not (delegated and pending is not None):
            lane, _ = fast_lane(pull, base, health, number, folder)
            if lane is not None:
                try:
                    done, moved, moved_health, why = _line_first(
                        train, number, base, health, folder
                    )
                except (Refused, KeyError, TypeError, ValueError, IndexError, OSError) as error:
                    if number in train.blocked and not isinstance(error, Waiting):
                        # Its own prefix failed: blocked as a failed check, as on its turn.
                        raise
                    done, moved, moved_health, why = None, base, health, str(error)
                if done is not None:
                    return done
                if why:
                    print(f"fast lane: {why}", flush=True)
                    lane = None
                elif moved != base:
                    base, health = moved, moved_health
                    lane, _ = fast_lane(pull, base, health, number, folder)
            if lane is not None:
                return _fast_lane_merge(train, number, pull, base, lane, folder)
        if claimed:
            _front_turn(folder, number)
        # A conflicting caller still needs the existing refresh path to merge main in,
        # even though reconciliation lets another pull request take the train turn.
        if not claimed and not conflicting(pull):
            reason = f"behind {train.first}" if train.first else "for main to change"
            print(
                f"merge train: pull request {number} waits {reason}; "
                f"run {NOTIFY_WAITING} and end the turn; the tick wakes you",
                flush=True,
            )
            command("bash", str(HERE / "notify"), "waiting")
            return 3
        # A pending or red main still lets a stale pull request refresh, so its CI runs on the
        # current main; the merge itself waits for green, or for proof of a fix, below.
        if health.state not in (*MERGING, "pending", "red"):
            # An unreadable main stops merging until it can be read; it needs no judgment.
            raise Waiting("merging stopped: " + health.line)
        if delegated and pending is not None:
            if failed_checks(pull):
                raise Refused("the latest checks for this pull request failed")
            if pending["base"] != base:
                # Only discard the exact saved merge, checked above. A newer main gets a
                # fresh merge from the reviewed head and its own consecutive failure count.
                git("reset", "--keep", pending["head"])
                pending_path.unlink()
            else:
                unblocked = train.blocked.pop(number, None) is not None
                train.refreshable.discard(number)
                _push_refreshed(pull, train, number, save=unblocked, refresh=pending)
                print(
                    f"CI requested on current main {base[:12]}; "
                    "wait for the new run, then call this gate again",
                    flush=True,
                )
                return 2
        head = pull["headRefOid"]
        if command("git", "cat-file", "-e", head, check=False).returncode:
            git("fetch", "origin", head)
        if conflicting(pull):
            return refresh_pull(pull, base, train, number, mechanical=delegated)
        if pull["mergeable"] != "MERGEABLE":
            raise Waiting("GitHub has not determined whether this pull request is mergeable")
        ci = runs("ci", head, pull=True)
        if not ci:
            raise Waiting(f"{CI_RESULT} has not started for the current pull request head")
        parts = jobs(ci[0])
        ci_state = verdict(ci[0], parts)[0]
        if ci_state != "green":
            if ci_state == "red":
                train.fail(number, head)
                waits = pull_service_wait(pull, folder, number, retry=True)
                if waits:
                    raise Waiting(waits)
                raise Refused("the latest CI run for this pull request failed")
            raise Waiting("the latest CI run for this pull request is not green")
        merge_sha = tested_merge(parts, base, head)
        tree = api(f"{API}/git/commits/{merge_sha}")["tree"]["sha"] if merge_sha else ""
        # Its own E2E and CI runs may have tested only the specs and the server tests its
        # change reaches: before it merges, the whole suite of each runs on the tested merge,
        # alone or in a batch. The local merge of the same commits names the changed files, and
        # is the commit a scratch branch would test.
        needed: list[str] = []
        if merge_sha:
            local = _merge_tree(base, head)
            if server_tests_selected(parts) or (
                "server_whole" in CONFIG.checks.prefix_only
                and (NOTES.server_tests, "none") not in _planner_notes(parts, CI_PLAN)
            ):
                needed.append("ci")
            # A local conflict GitHub does not see names no changed files: it needs proof too.
            if local is None or browser_needed(base, local):
                own = [] if "browser_whole" in CONFIG.checks.prefix_only else runs("e2e", head, pull=True)[:1]
                if not (own and whole_suite(own[0], jobs(own[0]), tree)):
                    needed.append("e2e")
            if "images" in CONFIG.checks.prefix_only and images_needed(head, base, []):
                needed.append("images")
            if needed and local != tree:
                raise Refused(
                    "a local merge of this pull request differs from the merge CI tested; "
                    f"{' and '.join(WHOLE[workflow] for workflow in needed)} cannot be run on "
                    "the tested files"
                )
        # The first members of the line are tested at once, each as a prefix on a scratch
        # branch. A fresh first member merges by its own checks meanwhile, below; on a red
        # main, its fix does too, judged by its own proof.
        deferred_workflows = {CONFIG.checks.groups()[group].workflow for group in CONFIG.checks.prefix_only}
        lined = _run_line(train, base, health, folder, number,
                          merge_sha is not None and not deferred_workflows.intersection(needed))
        if lined is not None:
            return lined
        if merge_sha is None:
            return refresh_pull(pull, base, train, number)
        strict = strict_jobs(parts)
        passed_checks = {job["name"] for job in strict if job.get("conclusion") == "success"}
        images = [] if "images" in CONFIG.checks.prefix_only else runs("images", head, pull=True)
        if "images" not in CONFIG.checks.prefix_only and images_needed(head, base, pull["statusCheckRollup"]) and not images:
            raise Waiting(f"{IMAGES} checks have not started for this pull request head")
        image_jobs: list[dict[str, Any]] = []
        if images:
            image_jobs = jobs(images[0])
            image_state = verdict(images[0], image_jobs, images=True)[0]
            if image_state != "green":
                if image_state == "red":
                    train.fail(number, head)
                    raise Refused(f"the latest {IMAGES} run for this pull request failed")
                raise Waiting(f"the latest {IMAGES} run for this pull request is not green")
            image_jobs = inherited_image_jobs(image_jobs, tree, pull["headRefName"])
            # Images record the checked-out tree already. Match it to the tested CI merge.
            passed_checks |= {
                job["name"] for job in image_jobs if job.get("conclusion") == "success"
            }
            image_plan = next(
                job for job in image_jobs if job["name"] == IMAGES_PLAN
            )
            image_notes = job_notes(image_plan)
            if not any(
                note.get("title") == NOTES.files_tested and note["message"].strip() == tree
                for note in image_notes
            ):
                return refresh_pull(pull, base, train, number)
        for check in own_checks(pull):
            if not _passing_check(check):
                if failed_checks(pull):
                    raise Refused(
                        f"check is not passing: {check.get('name', check.get('context', 'unknown'))}"
                    )
                lost = lost_check(pull, [ci[0], *images])
                if lost:
                    return rerun_lost(pull, train, number, lost, base=base)
                raise Waiting(
                    f"check is not passing: {check.get('name', check.get('context', 'unknown'))}"
                )
        if needed:
            waited = _whole_suite_run(train, number, base, head, tree, needed)
            if waited is not None:
                return waited
        evidence = {"ci": (ci[0], strict)}
        suite = train.suites.get(number, {})
        for workflow, run_id in suite.get("passed", {}).items():
            run = {"id": run_id}
            proven = strict_jobs(jobs(run)) if workflow == "ci" else jobs(run)
            evidence["ci_suite" if workflow == "ci" else workflow] = run, proven
            passed_checks |= {job["name"] for job in proven if job.get("conclusion") == "success"}
            if workflow == "images":
                images, image_jobs = [run], proven
            if workflow == "ci" and "server_whole" in CONFIG.checks.prefix_only:
                # Main may inherit each job proven on this tree, including the deferred suite.
                passed_names = {job["name"] for job in proven if job.get("conclusion") == "success"}
                strict = [job for job in strict if job["name"] not in passed_names] + proven
        # From here a selected "CI: server tests" stands for every server test: they passed on this
        # very tree, so it may prove the fix of a red main and be inherited by main.
        # Catch a main push outside cooperating sessions while the checks were being read.
        current_base, current_health = refresh_health(folder)
        # A red main merges only the fix: this pull request's CI on that same main ran and
        # passed every check failing there. A skipped check proves nothing.
        fixes = current_health.state == "red" and set(current_health.failing) <= passed_checks
        if current_health.state not in MERGING and not fixes:
            if current_health.state == "red":
                # Sleep until main or this head changes; a later arrival may be the fix.
                train.suspend(number, head, current_health.line)
            raise Waiting("merging stopped: " + current_health.line)
        if current_base != base:
            raise Waiting("main moved during the freshness check; run this gate again")
        if "e2e" not in evidence and browser_needed(base, tree):
            own = runs("e2e", head, pull=True)[:1]
            if own and whole_suite(own[0], jobs(own[0]), tree):
                evidence["e2e"] = own[0], jobs(own[0])
        done = squash_attempt(number, head, squash_proof(base, tree, evidence), folder)
        if done.returncode:
            error = "\n".join((done.stdout, done.stderr)).strip()
            raise Refused(f"could not merge pull request {number}: {error}")
        train.remove(number)
        try:
            receipt_ci = evidence.get("ci_suite", evidence["ci"])[0] if "server_whole" in CONFIG.checks.prefix_only else ci[0]
            record_green(folder, base, tree, receipt_ci, strict, images, image_jobs)
        except (Refused, OSError) as error:
            # The squash succeeded. Losing a receipt only makes the next turn wait.
            print(f"could not record inherited green: {error}", flush=True)
        try:
            _advance_line(train, number, base)
        except (Refused, OSError, KeyError, IndexError) as error:
            # The squash succeeded. The prefixes behind it are tested again at the next call.
            print(f"could not move the prefixes onto the new main: {error}", flush=True)
            _drop_line(train)
        if fixes:
            print(
                "main is red; this pull request passed every check failing on main: "
                + ", ".join(current_health.failing),
                flush=True,
            )
        print(done.stdout.strip(), flush=True)
        return 0


def main() -> int:
    install_signal_handlers()
    delegated = len(sys.argv) == 3 and sys.argv[1] == "--drive" and sys.argv[2].isdigit()
    handing_off = len(sys.argv) == 3 and sys.argv[1] == "--handoff" and sys.argv[2].isdigit()
    fast = len(sys.argv) == 3 and sys.argv[1] == "--fast-lane" and sys.argv[2].isdigit()
    if not (delegated or handing_off or fast) and (
        len(sys.argv) != 2
        or (
            sys.argv[1] not in ("--main-status", "--tick-main-status", "--train-status")
            and not sys.argv[1].isdigit()
        )
    ):
        print(
            "usage: merge-when-current N | --handoff N | --drive N | --fast-lane N | --main-status"
            " | --train-status",
            file=sys.stderr,
        )
        return 1
    if os.environ.get("SHIPLINE_SHADOW") and sys.argv[1:] != ["--train-status"]:
        print(
            "merge refused: a shadow run only reads the merge line (--train-status)",
            file=sys.stderr,
        )
        return 1
    try:
        folder = main_checkout() / CONFIG.state_folder
        if handing_off:
            return handoff(sys.argv[2], folder)
        if delegated:
            return merge(sys.argv[2], folder, delegated=True)
        if fast:
            return fast_lane_turn(sys.argv[2], folder)
        if sys.argv[1] in ("--main-status", "--tick-main-status"):
            _, health = refresh_health(folder, retry=sys.argv[1] == "--tick-main-status")
            print(health.line)
            return 0
        if sys.argv[1] == "--train-status":
            return train_status(folder)
        return merge(sys.argv[1], folder)
    except PushWaiting as error:
        # Nothing wakes a reviewer when the service answers or the packages install; the tick
        # retries a handoff's push.
        later = (
            "the tick tries the push again on a later turn"
            if delegated
            else "it is tried again by the tick once it is handed off: publish the passed "
            f"round, run merge-when-current --handoff {sys.argv[1]} and end with review finished"
        )
        print(f"merge waiting: {error}; {later}", file=sys.stderr)
        return 3 if delegated or fast else 1
    except Waiting as error:
        print(f"merge waiting: {error}", file=sys.stderr)
        return 3 if delegated or fast else 1
    except (Refused, KeyError, TypeError, ValueError, StopIteration, OSError) as error:
        print(f"merge refused: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    # Shared diagnosis imports this module. Keep the CLI's exception classes and cached
    # reads: loading a second copy would turn an expected wait into an uncaught error.
    sys.modules["merge_gate"] = sys.modules[__name__]
    sys.exit(main())
