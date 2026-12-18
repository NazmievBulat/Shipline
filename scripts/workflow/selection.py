"""Shared inputs and dependency traversal for the built-in selectors."""

from __future__ import annotations

import subprocess
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache, cached_property
from pathlib import Path, PurePosixPath

from workflow_config import path_pattern

READ_SECONDS = 30
GRAPH_SECONDS = 120
# The file suffixes each language's selector reads through its import graph.
LANGUAGES = {"go": {".go"}, "ts": {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"}}


class Unavailable(Exception):
    """The inputs cannot prove a narrower run."""


def run(root: Path, *args: str, env: dict[str, str] | None = None, data: str | None = None,
        timeout: int = READ_SECONDS) -> str:
    program = Path(args[0]).name
    try:
        done = subprocess.run(args, cwd=root, env=env, input=data, stdin=None if data is not None
                              else subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        raise Unavailable(f"{program} is unavailable or did not finish") from None
    if done.returncode:
        # Tool diagnostics can include local paths, private dependency URLs and credentials.
        raise Unavailable(f"{program} {args[1]} exited {done.returncode}")
    return done.stdout


def git(root: Path, *args: str) -> str:
    return run(root, "git", *args)


def commit(root: Path, ref: str) -> str:
    return git(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").strip()


def diff(root: Path, base: str, head: str | None = None) -> set[str]:
    base = commit(root, base)
    return set(git(root, "diff", "--name-only", "--no-renames", "--no-ext-diff", "-z",
                   base, *([head] if head else []), "--").split("\0")) - {""}


def tracked(root: Path) -> set[str]:
    return set(git(root, "ls-files", "-z").split("\0")) - {""}


def relative(path: str) -> bool:
    # Selected paths are passed as positional arguments to repository runners.
    return bool(path and path.isprintable() and not path.startswith(("/", "-"))
                and "\\" not in path and ".." not in PurePosixPath(path).parts
                and PurePosixPath(path).as_posix() == path)


def inside(root: Path, name: str) -> Path:
    path = root / name
    if not relative(name) or path.resolve() != path:
        raise Unavailable("a selection path leaves the checkout or traverses a symbolic link")
    return path


def under(path: str, folder: str) -> bool:
    return folder == "." or path == folder or path.startswith(folder.rstrip("/") + "/")


@cache
def pattern(glob: str):
    return path_pattern(glob)


def languages(path: str) -> set[str]:
    suffix = PurePosixPath(path).suffix.lower()
    return {kind for kind, suffixes in LANGUAGES.items() if suffix in suffixes}


def matches(path: str, globs: Iterable[str]) -> bool:
    return any(pattern(glob).fullmatch(path) for glob in globs)


def matching(paths: Iterable[str], globs: list[str]) -> set[str]:
    return {path for path in paths if matches(path, globs)}


@dataclass
class Graph:
    owners: dict[str, set[str]]
    imports: dict[str, set[str]]
    targets: dict[str, str]

    @cached_property
    def reverse(self) -> dict[str, set[str]]:
        reverse = defaultdict(set)
        for importer, imported in self.imports.items():
            for dependency in imported:
                reverse[dependency].add(importer)
        return dict(reverse)

    def reached(self, paths: Iterable[str]) -> set[str]:
        reached = {owner for path in paths for owner in self.owners.get(path, ())}
        pending = list(reached)
        while pending:
            for importer in self.reverse.get(pending.pop(), set()) - reached:
                reached.add(importer)
                pending.append(importer)
        return {self.targets[node] for node in reached if node in self.targets}


@dataclass
class Answer:
    tests: set[str]
    total: int
    reason: str
    whole: bool = False

    def json(self) -> dict:
        return {"whole": self.whole, "tests": sorted(self.tests), "total": self.total,
                "reasons": [self.reason]}
