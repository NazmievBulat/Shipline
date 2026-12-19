"""Replay selection on merged main trees and audit it against historical check failures."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import ci_proof
import workflow_config
from select_jobs import SELECTORS, Selection, job_parts
from selection import GRAPH_SECONDS, Answer, Unavailable, diff, git, relative

FAILED = {"failure", "timed_out", "action_required", "startup_failure"}


def recent(root: Path, config: workflow_config.Config, count: int, api=ci_proof.read):
    # Walk pinned main in merge order. Looking at recently updated PRs can omit a more
    # recently merged PR, and pulls merged into other branches are irrelevant.
    commits = git(root, "rev-list", "--first-parent", "refs/remotes/origin/main").split()
    found = []
    for commit in commits:
        pulls = api(f"{config.api}/commits/{commit}/pulls?per_page=100")
        for pull in pulls:
            if (pull.get("merged_at") and pull.get("merge_commit_sha") == commit
                    and pull.get("base", {}).get("ref") == "main"):
                found.append((int(pull["number"]), commit, pull["head"]["sha"]))
                break
        if len(found) == count:
            break
    if len(found) != count:
        raise Unavailable(f"main history contains {len(found)} of the requested {count} merged PRs")
    return found


# The fields of a note that say where and what failed. A failure on main's parent is the same
# failure only when its note says the same in all of them: two test files of one package, or
# two cases failing on one line, are two failures.
_NOTE_FIELDS = ("path", "start_line", "end_line", "start_column", "end_column", "title", "message")
# GitHub Actions' own note on every job whose step failed. It repeats the check's conclusion and
# names no test, so it is no evidence of which test failed.
_EXIT_NOTE = re.compile(r"Process completed with exit code -?\d+\.|Docker run failed with exit code -?\d+\.?")


class _Unmatched(str):
    """A failure's identity that matches no other, not even an equal one: a note that cannot
    tell one failure of its test from another."""

    def __eq__(self, other: object) -> bool:
        return self is other

    def __hash__(self) -> int:
        return id(self)


def _github_exit(note: dict) -> bool:
    return (note.get("path") == ".github" and not note.get("title")
            and isinstance(note.get("message"), str) and bool(_EXIT_NOTE.fullmatch(note["message"])))


def _test_evidence(note: dict, selection: Selection) -> tuple[str, str, str] | None:
    """The selector and test a failure note names, and the note itself, which tells this
    failure from another of the same test."""
    identity = json.dumps([note.get(field) for field in _NOTE_FIELDS], sort_keys=True, default=str)
    if note.get("title") == "Shipline failing test":
        try:
            fields = json.loads(note["message"])
            kind, test = fields["selector"], fields["test"]
            if not (kind in SELECTORS and isinstance(test, str)):
                return None
        except (TypeError, KeyError, ValueError, RecursionError):
            return None
        # A note without the failing test's name is the same note for every failure of its
        # package or spec, wherever it sits (`::error file=...` writes line 1 for each): it can
        # never match the parent's. With the name, the selector, test and name are the
        # failure, however the message is spelled or wherever the note sits.
        name = fields.get("name")
        if not (isinstance(name, str) and name.strip()):
            return kind, test, _Unmatched()
        return kind, test, json.dumps([kind, test, name])
    path = note.get("path")
    if not isinstance(path, str):
        return None
    if selection.config.ts:
        import select_ts

        if path in select_ts.tests(selection.config.ts, {path}):
            return "ts", path, identity
    if selection.config.go:
        from selection import Graph

        graph = selection.go_graph
        if isinstance(graph, Graph):
            packages = {graph.targets[owner] for owner in graph.owners.get(path, ())
                        if owner in graph.targets}
            if path.endswith("_test.go") and len(packages) == 1:
                return "go", packages.pop(), identity
    return None


def _main_checks(config: workflow_config.Config, sha: str, api, branches: dict[int, str | None]):
    """Each completed check on a main commit, with the branch its suite ran for."""
    for check in api(f"{config.api}/commits/{sha}/check-runs?filter=all&per_page=100", "check_runs"):
        suite = int(check["check_suite"]["id"])
        if suite not in branches:
            branches[suite] = api(f"{config.api}/check-suites/{suite}").get("head_branch")
        # A check on a topic or scratch branch can share the same commit SHA.
        if branches[suite] in ("main", None):
            yield check, branches[suite]


def _identified(config: workflow_config.Config, check: dict, selection: Selection, api):
    notes = api(f"{config.api}/check-runs/{int(check['id'])}/annotations?per_page=100")
    failure_notes = [note for note in notes if (note.get("annotation_level") == "failure"
                     or note.get("title") == "Shipline failing test") and not _github_exit(note)]
    return failure_notes, {_test_evidence(note, selection) for note in failure_notes}


def _parent(config: workflow_config.Config, base: str, selection: Selection, api,
            branches: dict[int, str | None], name: str) -> tuple[str, set] | None:
    """What main's parent showed for a check: ("success", set()) when any attempt passed,
    ("failure", the failures every attempt showed, each a selector, a test and its note) when
    no attempt passed and at least one on main failed, or None for no failure there. A failure
    is only in that set when each attempt, a re-run included, failed with that very note: one
    that passed on a re-run, or that an attempt failed without naming, or that an attempt which
    neither passed nor failed (cancelled, skipped) left open, does not show that the next
    merge's failure came from before it."""
    # An attempt whose suite has no recorded branch may be main's: it can pass a test or leave
    # it open, but only an attempt on main shows a failure.
    checks = [(check, branch) for check, branch in _main_checks(config, base, api, branches)
              if check.get("name") == name]
    if any(check.get("conclusion") == "success" for check, _ in checks):
        return "success", set()
    if not any(check.get("conclusion") in FAILED and branch for check, branch in checks):
        return None
    every: set | None = None
    for check, branch in checks:
        named = set()
        if check.get("conclusion") in FAILED and branch:
            named = _identified(config, check, selection, api)[1] - {None}
        every = named if every is None else every & named
    return "failure", every or set()


def _failures(config: workflow_config.Config, sha: str, selection: Selection,
              suites: dict[str, Answer], plan: dict | None, api, branches: dict[int, str | None],
              base: str | None = None):
    jobs = {}
    skipped = set()
    if plan is not None:
        jobs = {part.name: part for part in job_parts(config.jobs)}
        skipped = {part["name"] for part in plan["skipped"]}
    for check, branch in _main_checks(config, sha, api, branches):
        if check.get("conclusion") not in FAILED:
            continue
        name = check["name"]
        if not branch:
            yield "UNVERIFIED", f"{name} has no recorded main branch"
            continue
        failure_notes, identified = _identified(config, check, selection, api)
        # Only a change main's parent did not already show is this merge's own. A failure the
        # parent showed came from before the merge; one the parent has no result for has no
        # established cause, so it can never count as a hit.
        parent = _parent(config, base, selection, api, branches, name) if base else ("success", set())
        caused = identified
        if parent and parent[0] == "failure":
            caused = identified - parent[1]
            if identified and None not in identified and not caused:
                yield "EARLIER", f"{name} already failed on main's parent {base[:12]}"
                continue
        if name in skipped:
            yield "MISS", f"{name} was omitted from the job matrix"
        hit = "HIT" if parent and parent[0] == "success" else "UNVERIFIED"
        why = "" if hit == "HIT" else f" (main's parent shows no passing {name})"
        if not caused or None in caused:
            # The matrix identifies a build without a test ID. A test job can
            # narrow its files independently, including when it has path inputs.
            if (name in jobs and "image" in jobs[name].detail
                    and not (jobs[name].inputs.keys() & {"go", "ts"}) and not failure_notes):
                if name not in skipped:
                    yield hit, f"{name} was included in the job matrix{why}"
            else:
                yield "UNVERIFIED", f"{name} has failure evidence without a selected test identifier"
        for kind, test in sorted({(kind, test) for kind, test, _ in caused - {None}}):
            if kind not in suites:
                yield "UNVERIFIED", f"{name} names unconfigured selector {kind} for {test}"
            elif not (suites[kind].whole or test in suites[kind].tests):
                yield "MISS", f"{name} needed {kind} {test}"
            elif name not in skipped:
                yield hit, f"{name} included {kind} {test}{why}"


def _snapshot(root: Path, commit: str, folder: Path) -> tuple[Path, set[str], dict[str, str]]:
    """Read Git objects without running checkout filters, worktree hooks or symlinks. A link
    is not made; its target is returned, since a link names its target."""
    checkout = folder / "tree"
    checkout.mkdir()
    objects = {}
    paths = set()
    links: dict[str, str] = {}
    for entry in filter(None, git(root, "ls-tree", "-r", "-z", "--full-tree", commit).split("\0")):
        metadata, name = entry.split("\t", 1)
        mode, _, oid = metadata.split()
        if not relative(name):
            raise Unavailable("a historical filename cannot be represented safely")
        paths.add(name)
        if mode in ("100644", "100755", "120000"):
            objects[name] = oid
        if mode == "120000":
            links[name] = ""
    try:
        with tempfile.TemporaryFile(dir=folder) as blobs:
            subprocess.run(
                ["git", "cat-file", "--batch"], cwd=root,
                env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
                input="".join(oid + "\n" for oid in objects.values()).encode(),
                stdout=blobs, stderr=subprocess.DEVNULL, timeout=GRAPH_SECONDS, check=True,
            )
            blobs.seek(0)
            for name, oid in objects.items():
                header = blobs.readline().split()
                if len(header) != 3 or header[:2] != [oid.encode(), b"blob"] or not header[2].isdigit():
                    raise Unavailable("a historical blob is unavailable")
                if name in links:
                    size = int(header[2])
                    pointer = blobs.read(size)
                    if len(pointer) != size or blobs.read(1) != b"\n":
                        raise Unavailable("a historical blob was incomplete")
                    links[name] = os.fsdecode(pointer)
                    continue
                target = checkout / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as copied:
                    remaining = int(header[2])
                    while remaining:
                        chunk = blobs.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise Unavailable("a historical blob was incomplete")
                        copied.write(chunk)
                        remaining -= len(chunk)
                if blobs.read(1) != b"\n":
                    raise Unavailable("a historical blob was incomplete")
    except (OSError, subprocess.SubprocessError):
        raise Unavailable("a historical tree could not be copied") from None
    return checkout, paths, links


def run(config: workflow_config.Config, pulls: list[tuple[int, str, str]], api=ci_proof.read,
        *, root: Path | None = None, check_pull_paths: bool = False) -> int:
    root = root or config.main
    report, evidence = [], set()
    branches: dict[int, str | None] = {}
    for number, merged, head in pulls:
        try:
            if not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (merged, head)):
                raise Unavailable("GitHub returned an invalid merged commit or pull request head")
            line = git(root, "rev-list", "--parents", "-n", "1", merged).split()
            if len(line) < 2:
                raise Unavailable("the main parent is unavailable")
            base = line[1]
            changed = diff(root, base, merged)
            whole = None
            if check_pull_paths:
                files = api(f"{config.api}/pulls/{number}/files?per_page=100")
                if len(files) >= 3000 or {
                    path for file in files for path in (file["filename"], file.get("previous_filename"))
                    if path
                } - changed:
                    whole = "the merge diff does not establish all pull request paths"
            with tempfile.TemporaryDirectory(prefix="shipline-backtest-") as folder:
                checkout, inventory, links = _snapshot(root, merged, Path(folder).resolve())
                selection = Selection(checkout, config, changed, whole,
                                      inventory=inventory, live_checkout=root, links=links)
                suites = {kind: selection.suite(kind) for kind in SELECTORS if getattr(config, kind)}
                plan = selection.jobs() if config.jobs else None
                counts = [
                    f"{kind} {suite.total if suite.whole else len(suite.tests)} of {suite.total}"
                    + (f" (whole, {suite.reason})" if suite.whole else "")
                    for kind, suite in suites.items()
                ]
                if plan is not None:
                    counts.append(f"jobs {len(plan['matrix']['include'])} of {plan['total']}"
                                  + (f" (whole, {plan['reasons'][0]})" if plan["whole"] else ""))
                report.append(f"PR #{number} {base[:12]}..{merged[:12]} (head {head[:12]}) "
                              + ", ".join(counts))
                for outcome, reason in _failures(config, merged, selection, suites, plan, api, branches,
                                                 base):
                    evidence.add((outcome, number, reason))
        except Unavailable as error:
            evidence.add(("UNVERIFIED", number, str(error)))
        except (ci_proof.Unreadable, KeyError, ValueError, TypeError, AttributeError, IndexError):
            evidence.add(("UNVERIFIED", number, "GitHub history or check evidence could not be read"))
    priority = {"MISS": 0, "UNVERIFIED": 1, "HIT": 2, "EARLIER": 3}
    for outcome, number, reason in sorted(evidence, key=lambda item: (priority[item[0]], *item[1:])):
        # JSON encoding keeps even unusual GitHub names or paths on one line.
        print(f"{outcome} PR #{number} {json.dumps(reason, ensure_ascii=True)}")
    for line in report:
        print(line)
    outcomes = {record[0] for record in evidence}
    if "MISS" in outcomes:
        return 1
    if "UNVERIFIED" in outcomes:
        return 2
    print(f"No misses found in {len(pulls)} merged pull requests")
    return 0


def main(root: Path, config: workflow_config.Config, count: int) -> int:
    if not (config.jobs or any(getattr(config, kind) for kind in SELECTORS)):
        raise Unavailable("no selectors are configured for the backtest")
    try:
        return run(config, recent(root, config, count), root=root, check_pull_paths=True)
    except (ci_proof.Unreadable, KeyError, ValueError, TypeError, AttributeError, IndexError):
        raise Unavailable("the backtest could not read complete GitHub history and check evidence") from None
