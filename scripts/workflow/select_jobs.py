"""The `shipline select` entry point and the CI matrix assembled from its selectors."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from functools import cached_property
from graphlib import TopologicalSorter
from pathlib import Path, PurePosixPath

import ci_proof
import select_data
import select_go
import select_ts
import workflow_config
from selection import (
    LANGUAGES, Answer, Graph, Unavailable, commit, diff, git, languages, matches, relative, tracked, under,
)

SKIP_NOTE = "Shipline job skipped"
SELECTORS = ("go", "ts", "data")


@dataclass(frozen=True)
class JobPart:
    job: str
    inputs: dict
    detail: dict
    shard: int | None = None
    shards: int = 1

    @property
    def name(self) -> str:
        return self.job if self.shard is None else f"{self.job} ({self.shard} of {self.shards})"

    def row(self) -> dict:
        row = {"job": self.job, **self.detail}
        if self.shard is not None:
            row.update(shard=self.shard, shards=self.shards)
        return row


def job_parts(jobs: dict) -> list[JobPart]:
    parts = []
    for name, config in jobs.items():
        inputs = {key: config[key] for key in ("paths", "go", "ts", "jobs") if key in config}
        detail = {key: config[key] for key in ("image", "service") if key in config}
        shards = config.get("shards")
        if shards:
            for number, shard in enumerate(shards, 1):
                combined = {key: inputs.get(key, []) + shard.get(key, [])
                            for key in inputs.keys() | shard.keys()}
                parts.append(JobPart(name, combined, detail, number, len(shards)))
        else:
            parts.append(JobPart(name, inputs, detail))
    return parts


class Selection:
    def __init__(self, root: Path, config: workflow_config.Config, changed: set[str],
                 whole: str | None = None, *, inventory: set[str] | None = None,
                 live_checkout: Path | None = None, links: dict[str, str] | None = None):
        self.root = root
        self.config = config
        self.changed = changed
        self.whole = whole
        self.inventory = inventory
        self.live_checkout = live_checkout or root
        self.links = links
        self._namers: dict[str, set[str]] = {}
        self._placed: dict[str, set[str] | str] = {}

    @cached_property
    def files(self) -> set[str]:
        files = tracked(self.root) if self.inventory is None else self.inventory
        if any(not relative(path) for path in files | self.changed):
            self.whole = self.whole or "a path cannot be represented safely in the selection"
        return files

    def namers(self, paths: set[str]) -> dict[str, set[str]]:
        """The files that name each path or are declared to read it, through data that names
        it in turn. Found once per path, so a file reads the same whether it changed itself or
        is the reader of a change."""
        if missing := paths - self._namers.keys():
            self._namers.update(select_data.readers(self.root, self.files, missing, self.config.data or {},
                                                    self.names))
        return {path: self._namers[path] for path in paths}

    @cached_property
    def names(self) -> select_data.Names:
        return select_data.Names(self.root, self.files, self.links)

    def data(self, path: str) -> bool:
        return bool(self.config.data) and bool(select_data.data_paths({path}, self.config.data))

    def plain(self, path: str) -> bool:
        """A data file that only passes a change on to the files that name it, such as an index
        of scenarios. Every other file that names a changed data file reads it."""
        return bool(self.config.data) and select_data.plain(path, self.config.data)

    @cached_property
    def data_readers(self) -> dict[str, set[str]]:
        return self.namers({path for path in self.changed if self.data(path)})

    def _graphs(self, path: str) -> list[tuple[str, Graph]]:
        """The graphs of the file's own language that hold it, such as Go's for a Go source in
        the module."""
        held = []
        for kind in languages(path):
            loaded = getattr(self.config, kind) and (self.go_graph if kind == "go" else self.ts_graph)
            if loaded and not isinstance(loaded, str):
                graph = loaded if kind == "go" else loaded[0]
                if path in graph.owners:
                    held.append((kind, graph))
        return held

    def dependents(self, path: str) -> set[str]:
        """The files of each graph holding a source that import it, in turn: a script that
        bundles an entry point reads every module the entry point imports."""
        found = set()
        for _, graph in self._graphs(path):
            nodes = set(graph.owners[path])
            pending = list(nodes)
            while pending:
                for importer in graph.reverse.get(pending.pop(), set()) - nodes:
                    nodes.add(importer)
                    pending.append(importer)
            found |= {source for source, owners in graph.owners.items() if owners & nodes}
        return found - {path}

    def _manifest(self, source: str, reader: str) -> bool:
        """Whether a reader of a source is its language's own manifest, such as a `package.json`
        naming `src/index.ts`. It names the source without reading its content, so only the jobs
        whose paths name it run. Shared setup that names a source, such as a `ts.whole` test
        config naming its global setup module, reads it, and is placed in full."""
        return any(select_go.manifest(reader) if kind == "go" else select_ts.manifest(reader, self.config.ts)
                   for kind, _ in self._graphs(source))

    def soft(self, path: str) -> tuple[set[str], set[str]]:
        """The readers of a file that is not data, and their readers in turn, such as a script
        that runs a migration and the test that runs the script. A source a graph holds is read
        as well wherever a file that imports it is, such as by a script that bundles an entry
        point. CI configuration is left out: it names every script it runs. A schema is kept,
        and not followed: it runs whole.

        Returns the readers, and those of them that are only a manifest naming a source, which
        only their `paths` jobs place."""
        start = {path} | self.dependents(path)
        found, manifests, frontier = set(), set(), set(start)
        while frontier:
            level = self.namers({source for source in frontier if not self.data(source)})
            frontier = set()
            for source, readers in sorted(level.items()):
                for reader in readers - start:
                    if reader == workflow_config.FILE or under(reader, ".github/workflows"):
                        continue
                    # A manifest names the source without reading it, so the files naming the
                    # manifest do not read the source either: it is not followed.
                    manifest = self._manifest(source, reader)
                    if reader in found and (manifest or reader not in manifests):
                        continue
                    found.add(reader)
                    if manifest:
                        manifests.add(reader)
                        continue
                    manifests.discard(reader)
                    if not self.whole_for("data", reader):
                        frontier.add(reader)
        return found, manifests

    def _soft_whole(self, path: str, readers: set[str], kind: str = "data") -> str | None:
        """A reader that runs whole when it changes itself, such as a schema or, in a suite,
        that suite's shared setup, runs whole when the file it reads changes."""
        for reader in sorted(readers):
            if reason := self.whole_for(kind, reader):
                return f"{reason} reads {path}"
        return None

    @cached_property
    def go_graph(self) -> Graph | str:
        try:
            return select_go.graph(self.root, self.config.go, self.files)
        except Unavailable as error:
            return str(error)

    @cached_property
    def _ts_graphs(self) -> tuple[tuple[Graph, set[str]] | str, str | None]:
        """The TypeScript graph, reading the jobs' own specs too, and why those specs could not
        be read. A spec the graph cannot read makes only the job matrix whole: the suite falls
        back to the graph of its own tests."""
        error = None
        if self.ts_specs:
            try:
                return select_ts.graph(self.root, self.config.ts, self.files,
                                       (self.config.main, self.live_checkout), frozenset(self.ts_specs)), None
            except Unavailable as failed:
                error = f"a job's TypeScript spec could not be read: {failed}"
        try:
            return select_ts.graph(self.root, self.config.ts, self.files,
                                   (self.config.main, self.live_checkout)), error
        except Unavailable as failed:
            return str(failed), error

    @cached_property
    def ts_graph(self) -> tuple[Graph, set[str]] | str:
        return self._ts_graphs[0]

    @cached_property
    def ts_job_specs(self) -> dict[str, set[str] | str]:
        """Each job part's specs named by its runner's own convention, such as `*.cy.ts`, or
        the file it names that no change reaches. One pass over the tracked files serves all."""
        if not self.config.ts:
            return {}
        named = [(part.name, part.inputs["ts"]) for part in job_parts(self.config.jobs or {})
                 if part.inputs.get("ts")]
        found = select_ts.job_specs(self.config.ts, self.files, [globs for _, globs in named])
        return {name: specs for (name, _), specs in zip(named, found)}

    @cached_property
    def ts_specs(self) -> set[str]:
        return set().union(*(specs for specs in self.ts_job_specs.values() if isinstance(specs, set)))

    @cached_property
    def ts_job_graph(self) -> Graph | str:
        """The TypeScript graph whose tests are the configured tests and the jobs' own specs.
        Only the job matrix places those specs; a suite's runner never takes them."""
        loaded = self.ts_graph
        if isinstance(loaded, str):
            return loaded
        graph = loaded[0]
        return Graph(graph.owners, graph.imports, {**graph.targets, **{spec: spec for spec in self.ts_specs}})

    @cached_property
    def ts_sources(self) -> set[str]:
        """The jobs' specs that a file other than a test or spec imports, such as an app
        component a folder glob matches. Each still runs its job when a change reaches it, but
        it does not count as a test importing it: an app module only the app imports reaches
        the browser specs through the running app, which no graph shows."""
        loaded = self.ts_graph
        if isinstance(loaded, str):
            return set()
        graph = loaded[0]
        return {spec for spec in self.ts_specs if any(
            importer not in graph.targets and importer not in self.ts_specs
            for importer in graph.reverse.get(spec, ()))}

    @cached_property
    def ts_setup(self) -> set[str]:
        """TypeScript inputs every spec sees, such as global declarations and `ts.whole` files,
        and every module they import in turn."""
        loaded = self.ts_graph
        if not self.config.ts or isinstance(loaded, str):
            return set()
        graph, setup = loaded
        closure = setup | {path for path in graph.owners if select_ts.setup(path, self.config.ts)}
        pending = list(closure)
        while pending:
            for imported in graph.imports.get(pending.pop(), set()) - closure:
                closure.add(imported)
                pending.append(imported)
        return closure

    def built(self, source: str) -> bool:
        """Whether a Go or TypeScript graph holds the file, such as a Go or TypeScript source or
        a file a Go package embeds."""
        for kind in ("go", "ts"):
            loaded = getattr(self.config, kind) and (self.go_graph if kind == "go" else self.ts_graph)
            if not loaded or isinstance(loaded, str):
                continue
            graph, setup = (loaded, set()) if kind == "go" else (loaded[0], self.ts_setup)
            if source in graph.owners or source in setup:
                return True
        return False

    def whole_for(self, kind: str, path: str) -> str | None:
        if path == workflow_config.FILE or under(path, ".github/workflows"):
            return f"selection or CI configuration changed: {path}"
        if self.config.data and select_data.schema(path, self.config.data):
            return f"data schema changed: {path}"
        config = getattr(self.config, kind)
        if kind == "go" and config and select_go.setup(path, config):
            return f"Go module or shared setup changed: {path}"
        if kind == "ts" and config and select_ts.setup(path, config):
            return f"TypeScript config or shared setup changed: {path}"
        return None

    def claims(self, source: str, *, tree: bool = True) -> set[str]:
        """The selectors a file belongs to without reading a graph.

        A file is its language's (by suffix) where that selector is configured and its module or
        roots hold the file. Otherwise each language that names it and each configured selector
        whose module or roots hold it claims it: a JavaScript asset in the Go module with no
        TypeScript root around it is Go's as well, and a Go file outside the module is still
        Go's. Every rule that asks which selector a file is left to uses this one answer.
        """
        language = languages(source)
        if not tree:
            return language
        # The depth of the nearest folder of each selector that holds the file; `.` is 0.
        folders = {"go": [self.config.go["module"]] if self.config.go else [],
                   "ts": self.config.ts["roots"] if self.config.ts else []}
        depth = {kind: max(0 if folder == "." else len(PurePosixPath(folder).parts)
                           for folder in held)
                 for kind in LANGUAGES if (held := [folder for folder in folders[kind]
                                                     if under(source, folder)])}
        owned = language & depth.keys()
        if not owned:
            return language | depth.keys()
        # A nearer tree of another selector, such as the Go module under roots of `.`, claims
        # the file as well, when that selector can load it: Go can embed any file, while
        # TypeScript cannot import a Go file.
        nearest = max(depth[kind] for kind in owned)
        return owned | {kind for kind, level in depth.items()
                        if level > nearest and not (kind == "ts" and "go" in language)}

    def impact(self, kind: str, path: str, sources: set[str], *,
               unclaimed: bool = True) -> tuple[set[str] | None, str | None]:
        """What a changed path reaches in one selector, counting each reader as a change.

        A reader another selector claims is left to it. A reader no selector claims counts
        here when `unclaimed` is set; the job matrix sets it off and places such a reader
        through job paths instead. The data path itself is represented by its readers unless
        it is in this selector's language or graph.
        """
        # Each reader of a changed data file counts as if it had changed itself.
        for source in [path, *sorted(sources - {path})]:
            if reason := self.whole_for(kind, source):
                return None, reason
        if kind == "go":
            graph, setup = self.go_graph, set()
        else:
            loaded = self.ts_graph
            # The job matrix, which sets `unclaimed` off, also places the jobs' own specs.
            graph, setup = ((loaded, set()) if isinstance(loaded, str)
                            else (loaded[0] if unclaimed else self.ts_job_graph, self.ts_setup))
        if isinstance(graph, str):
            return None, graph
        if sources & setup:
            return None, f"TypeScript global inputs changed: {path}"
        mapped = sources & graph.owners.keys()
        if not mapped:
            return None, None
        for source in sorted(sources - mapped):
            # A source the graph does not hold, that this selector claims or, outside the job
            # matrix, that no selector claims, is unmapped as it would be if it changed alone.
            if source == path or self.plain(source):
                # Data, such as an index that names the changed file, reads nothing itself:
                # only its language, or the graph that holds it, places it.
                unmapped = kind in self.claims(source, tree=False)
            elif self.data(source) and kind not in self.claims(source, tree=False):
                # Data that reads too, such as a manifest that includes the changed file, is
                # placed by its own readers, as it is when it changes itself.
                claimed = self.claims(source)
                unmapped = (kind in claimed or (unclaimed and not claimed)) and not (
                    self.namers({source})[source] & mapped)
            else:
                claimed = self.claims(source)
                unmapped = kind in claimed or (unclaimed and not claimed)
            if unmapped:
                return None, f"unmapped {kind} input: {source}" + (
                    "" if source == path else f" reads {path}")
        # A source no test imports, such as an app entry point or one of several data
        # readers, is still unmapped even when another source reaches a test.
        for source in sorted(mapped):
            if not graph.reached({source}) - (self.ts_sources if kind == "ts" else set()):
                return None, f"no {kind} test imports {source}"
        # A data path may also be an embed or a direct import.
        return graph.reached(mapped), None

    def suite(self, kind: str) -> Answer:
        config = getattr(self.config, kind)
        if not config:
            return Answer(set(), 0, f"no {kind} selector is configured", True)
        total = 0
        try:
            if kind == "go" and isinstance(self.go_graph, Graph):
                total = len(self.go_graph.targets)
            elif kind == "ts":
                total = len(select_ts.tests(config, self.files))
            elif kind == "data":
                # The data selector returns reader paths. Count the distinct readers across
                # configured data files, including files deleted in the proposed change.
                data = select_data.data_paths(self.files | self.changed, config)
                found = {path: {reader for reader in namers if not self.plain(reader)}
                         for path, namers in self.namers(data).items()}
                total = len(set().union(*found.values()))
            if self.whole:
                return Answer(set(), total, self.whole, True)
            if not self.changed:
                return Answer(set(), total, "no changed files")
            tests = set()
            # One scan finds the files naming every changed file.
            self.namers(set(self.changed))
            for path in sorted(self.changed):
                if reason := self.whole_for(kind, path):
                    return Answer(set(), total, reason, True)
                if kind == "data":
                    picks, reason = found.get(path, set()), None
                    if not picks:
                        reason = f"unmapped data input: {path}"
                else:
                    readers = self.data_readers.get(path, set())
                    picks, reason = self.impact(kind, path, {path} | readers)
                if reason or picks is None:
                    return Answer(set(), total, reason or f"unmapped {kind} input: {path}", True)
                tests.update(picks)
                if kind != "data":
                    soft = self._soft_tests(kind, {path} | readers)
                    if isinstance(soft, str):
                        return Answer(set(), total, soft, True)
                    tests.update(soft)
            return Answer(tests, total, "selected by data readers" if kind == "data"
                          else f"selected by {kind} dependencies and data readers")
        except Unavailable as error:
            return Answer(set(), total, self.whole or str(error), True)

    def _soft_tests(self, kind: str, sources: set[str]) -> set[str] | str:
        """Tests the graph reaches through the readers of a changed file or of its readers
        that name it, such as a test that reads a file a package embeds. They only add tests;
        a schema among them runs whole."""
        loaded = self.go_graph if kind == "go" else self.ts_graph
        graph = loaded if kind == "go" else loaded[0]
        readers = set()
        for source in sorted(sources):
            found, manifests = self.soft(source)
            if reason := self._soft_whole(source, found - manifests, kind):
                return reason
            readers |= found - manifests
        return graph.reached(readers & graph.owners.keys())

    def _job_impacts(self, path: str, sources: set[str], kinds: set[str]) -> dict:
        impacts = {}
        for kind in sorted(kinds):
            # A data path inside this selector's tree counts here too: with no reader in its
            # graph, the selector runs whole, as its suite does.
            reached = any(kind in self.claims(source) or self.whole_for(kind, source)
                          for source in sources)
            if kind == "go":
                graph = self.go_graph
            else:
                loaded = self.ts_graph
                graph = loaded[0] if isinstance(loaded, tuple) else loaded
                reached |= isinstance(loaded, tuple) and bool(sources & self.ts_setup)
            # An unreadable graph cannot show that a file is outside it: as in its suite, any
            # change reaches every job of that selector.
            if reached or isinstance(graph, str) or bool(sources & graph.owners.keys()):
                impacts[kind] = self.impact(kind, path, sources, unclaimed=False)
        return impacts

    def _direct(self, parts: list[JobPart], kinds: set[str], path: str, sources: set[str]) -> set[str]:
        """The jobs a changed path reaches, through its own path and any readers of it."""
        impacts = self._job_impacts(path, sources, kinds)
        for kind, (picks, _) in sorted(impacts.items()):
            # A selected test that no job runs would be dropped beside one that a job runs.
            for pick in sorted(picks or ()):
                if not any(select_go.package_matches(pick, part.inputs.get(kind, [])) if kind == "go"
                           else matches(pick, part.inputs.get(kind, [])) for part in parts):
                    raise Unavailable(f"no {kind} job covers {pick}, which {path} reaches")
        direct = set()
        for part in parts:
            if any(matches(source, part.inputs.get("paths", [])) for source in sources):
                direct.add(part.name)
            for kind in part.inputs.keys() & impacts.keys():
                picks, reason = impacts[kind]
                if picks and any(select_go.package_matches(pick, part.inputs[kind]) if kind == "go"
                                 else matches(pick, part.inputs[kind]) for pick in picks):
                    direct.add(part.name)
                elif reason and (any(self.whole_for(kind, source) for source in sources)
                                 or reason.startswith("TypeScript global inputs")):
                    direct.add(part.name)
        if direct:
            # An explicit path may cover a file outside a graph, but an unknown file
            # within its scope could still affect any of that graph's jobs.
            for part in parts:
                if any(impacts[kind][0] is None for kind in part.inputs.keys() & impacts.keys()):
                    direct.add(part.name)
        return direct

    def _own(self, parts: list[JobPart], kinds: set[str], path: str) -> set[str] | str:
        """The jobs a file that is not plain data reaches as a change of its own: its graph and
        `paths` jobs. A file outside the data globs that no selector claims, such as a migration
        a Go test reads, also reaches the jobs of the readers that name it. They only add jobs:
        its own jobs still decide whether it reaches any, and a reader that is CI configuration,
        or that reaches no job, such as a Makefile, adds none."""
        direct = self._direct(parts, kinds, path, {path})
        if not direct:
            return direct
        readers, manifests = self.soft(path)
        if reason := self._soft_whole(path, readers):
            return reason
        for reader in sorted(readers):
            if reader in manifests:
                direct |= {part.name for part in parts if matches(reader, part.inputs.get("paths", []))}
            else:
                direct |= self._direct(parts, kinds, reader, {reader})
        return direct

    def _place(self, parts: list[JobPart], kinds: set[str], path: str,
               readers: set[str] | None, placing: frozenset[str] = frozenset()) -> set[str] | str:
        """The jobs a changed path reaches, or why the whole matrix runs. Each reader is placed
        here as it would be if it had changed itself, so a change to data never reaches less
        than a change to one of its readers."""
        if reason := self.whole_for("data", path):
            return reason
        readers = (readers or set()) - {path}
        # Plain data, such as a scenario or an index of scenarios, needs a reader that is not
        # plain data, or a graph that holds it or a plain file naming it, such as a loader or an
        # embed. Nothing else shows what reads it.
        if self.plain(path) and not any(not self.plain(reader) for reader in readers) \
                and not any(self.built(source) for source in {path} | readers):
            return f"unmapped data input: {path}"
        # A reader that is selection or CI configuration, or a schema, runs the whole matrix,
        # as it would if it changed alone.
        for reader in sorted(readers):
            if reason := self.whole_for("data", reader):
                return f"{reason} reads {path}"
        direct = (self._direct(parts, kinds, path, {path} | readers) if self.data(path)
                  else self._own(parts, kinds, path))
        if isinstance(direct, str):
            return direct
        if not direct:
            return f"change reaches no configured job: {path}"
        # Each reader that is not plain data must reach a job of its own, as it would if it
        # changed itself, even when another reader already reaches one.
        for reader in sorted(reader for reader in readers if not self.plain(reader)):
            if reader in placing:
                continue
            if self.data(reader):
                # Data that reads too, such as a manifest that includes the changed file, is
                # placed by its own readers, as it is when it changes itself. Each is placed once.
                if reader not in self._placed:
                    self._placed[reader] = self._place(parts, kinds, reader, self.namers({reader})[reader],
                                                       placing | {path})
                reached = self._placed[reader]
            else:
                reached = self._own(parts, kinds, reader)
            if isinstance(reached, str):
                return reached
            if not reached:
                return f"change reaches no configured job: {reader} reads {path}"
            direct |= reached
        return direct

    def jobs(self) -> dict:
        parts = job_parts(self.config.jobs or {})

        def matrix(selected: set[str], reason: str, *, whole: bool = False) -> dict:
            return {
                "whole": whole,
                "matrix": {"include": [part.row() for part in parts if part.name in selected]},
                "total": len(parts),
                "skipped": [{"name": part.name, "reason": "change reaches none of its inputs"}
                            for part in parts if part.name not in selected],
                "reasons": [reason],
            }

        def full(reason: str) -> dict:
            return matrix({part.name for part in parts}, reason, whole=True)

        if not parts:
            return full("no jobs are configured")
        kinds = {kind for part in parts for kind in ("go", "ts") if kind in part.inputs}
        try:
            # Read the inventory even for path-only jobs, to detect unrepresentable paths.
            self.files
            if self.whole:
                return full(self.whole)
            # A file a job's `ts` input names that is not one of the graph's tests, outside the
            # roots, left out of `ts.tests` or named by a runner's own convention, is reached by
            # no change.
            for name, outside in self.ts_job_specs.items():
                if isinstance(outside, str):
                    raise Unavailable(f"{name} runs a TypeScript test the graph does not hold: {outside}")
            if self.config.ts and (failed := self._ts_graphs[1]):
                raise Unavailable(failed)
            if self.ts_specs and isinstance(loaded := self.ts_graph, tuple) and (
                    missing := sorted(self.ts_specs - loaded[0].owners.keys())):
                raise Unavailable(f"the TypeScript graph did not read a job's spec: {missing[0]}")
            # One scan finds the files naming every changed file and every reader of one.
            self.namers(self.changed | {reader for readers in self.data_readers.values()
                                        for reader in readers if not self.data(reader)})
            selected = set()
            for path in sorted(self.changed):
                reached = self._place(parts, kinds, path, self.data_readers.get(path))
                if isinstance(reached, str):
                    return full(reached)
                selected.update(reached)
            order = TopologicalSorter()
            by_job: dict[str, list[JobPart]] = {}
            for part in parts:
                order.add(part.job, *part.inputs.get("jobs", []))
                by_job.setdefault(part.job, []).append(part)
            enabled = set()
            for job in order.static_order():
                for part in by_job[job]:
                    if part.name in selected or enabled.intersection(part.inputs.get("jobs", [])):
                        selected.add(part.name)
                        enabled.add(job)
            return matrix(selected, "selected by job inputs" if self.changed else "no changed files")
        except Unavailable as error:
            return full(str(error))


def _whole(root: Path, base: str | None) -> str | None:
    event = os.getenv("GITHUB_EVENT_NAME")
    if event and event != "pull_request":
        return f"whole run for {event}"
    if os.getenv("GITHUB_REF") == "refs/heads/main":
        return "whole run on main"
    if not base:
        return "no change base was supplied"
    try:
        base = commit(root, base)
    except Unavailable:
        return "the change base is not a commit"
    commits = git(root, "rev-list", "--parents", "-n", "1", "HEAD").split()
    if event == "pull_request" and len(commits) > 2 and commits[1] == base:
        # GitHub's merge checkout: the gate's request is on the pull request head, the second parent.
        commits = commits[:1] + commits[2:]
    else:
        commits = commits[:1]
    if any(ci_proof.whole_requested(git(root, "log", "-1", "--format=%B", "--end-of-options", sha))
           for sha in commits):
        return "the commit requests whole suites"
    return None


def _files(path: Path) -> set[str]:
    listing = path.read_bytes().decode("utf-8")
    # The existing selector interface writes lines. NUL-delimited lists preserve arbitrary
    # Git filenames, which are then rejected conservatively if they cannot be represented.
    return set(listing.split("\0") if "\0" in listing else listing.splitlines()) - {""}


def _github(config: workflow_config.Config, answer: dict, output: str, merge: str | None) -> None:
    for note in ci_proof.notes({}, config, commit=merge):
        print(note)
    if answer["skipped"]:
        # One notice lists every skipped row: GitHub keeps only a few annotations per step.
        print(ci_proof.notice(SKIP_NOTE, json.dumps(answer["skipped"], separators=(",", ":"))))
    # GitHub step outputs are one JSON line. Every row and notice is encoded as data.
    with open(output, "a", encoding="utf-8") as target:
        print("matrix=" + json.dumps(answer["matrix"], separators=(",", ":")), file=target)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="shipline select")
    commands = parser.add_subparsers(dest="selector", required=True)
    for kind in (*SELECTORS, "jobs"):
        command = commands.add_parser(kind)
        command.add_argument("base", nargs="?")
        command.add_argument("--files-from", type=Path)
        if kind == "jobs":
            command.add_argument("--github", action="store_true",
                                 help="write matrix to GITHUB_OUTPUT and emit tree and skip notices")
    backtest = commands.add_parser("backtest")
    backtest.add_argument("--merged", type=int, required=True, metavar="N")
    args = parser.parse_args(argv)
    if args.selector == "backtest" and args.merged < 1:
        parser.error("--merged must be positive")
    output = None
    if getattr(args, "github", False):
        output = os.getenv("GITHUB_OUTPUT")
        if not output:
            parser.error("--github requires GITHUB_OUTPUT")

    try:
        # CI can be evaluating untrusted changes. JSON and Git remote discovery
        # suffice for selection, without sourcing the checkout's runner settings.
        config = workflow_config.load(runner_settings=False)
        root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip()).resolve()
        if args.selector == "backtest":
            import select_backtest

            return select_backtest.main(root, config, args.merged)
        whole = _whole(root, args.base)
        changed = set()
        merge = None
        if not whole:
            try:
                base = commit(root, args.base)
                if output:
                    lineage = git(root, "rev-list", "--parents", "-n", "1", "HEAD").split()
                    if (os.getenv("GITHUB_EVENT_NAME") != "pull_request" or len(lineage) != 3
                            or lineage[1] != base or diff(root, lineage[0])):
                        raise Unavailable("the GitHub run could not establish its checked-out pull request merge")
                    merge = lineage[0]
                actual = diff(root, base, merge)
                changed = _files(args.files_from) if args.files_from else actual
                if any(not relative(path) for path in actual | changed):
                    whole = "a changed filename cannot be represented safely"
                if output and changed != actual:
                    whole = "the supplied file list differs from the tested merge"
            except (OSError, UnicodeError, Unavailable) as error:
                whole = str(error) if isinstance(error, Unavailable) else "the changed file list could not be read"
        selection = Selection(root, config, changed, whole)
        answer = selection.jobs() if args.selector == "jobs" else selection.suite(args.selector).json()
        if output:
            if merge and (commit(root, "HEAD") != merge or diff(root, merge)):
                answer = Selection(root, config, set(), "the checkout changed during selection").jobs()
                merge = None
            _github(config, answer, output, merge)
        else:
            print(json.dumps(answer))
        return 0
    except (workflow_config.ConfigError, OSError, Unavailable) as error:
        print(f"shipline select: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
