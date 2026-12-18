"""Locate readers of changed data without running repository code."""

import re
from collections.abc import Callable
from pathlib import Path

from selection import Unavailable, inside, languages, matches, matching
from workflow_config import FILE

# Documentation names files without reading them. Every other tracked file can read data: code,
# scripts, build files, compose files and CI configuration alike.
_DOCUMENTS = {".md", ".markdown", ".rst", ".adoc"}
# A file a data glob matches with one of these suffixes is data only: it passes a change on to
# the files that name it. Any other file a data glob matches is code as well, and reads what it
# names itself.
_DATA = {".json", ".jsonc", ".json5", ".jsonl", ".ndjson", ".geojson", ".yaml", ".yml", ".toml",
         ".csv", ".tsv", ".xml", ".txt", ".ini", ".properties"}


def schema(path: str, config: dict) -> bool:
    return matches(path, config.get("schemas", []))


def data_paths(files: set[str], config: dict) -> set[str]:
    return matching(files, config.get("paths", []))


def _named(root: Path, candidates: list[str], paths: set[str]) -> dict[str, set[str]]:
    """The candidates that name each path, by its path or its basename."""
    by_name: dict[str, set[str]] = {}
    for path in paths:
        by_name.setdefault(Path(path).name, set()).add(path)
    found: dict[str, set[str]] = {path: set() for path in paths}
    # Include the basename so a path relative to a spec, package or fixture directory also
    # counts. A basename shared by several data files may select additional readers.
    names = re.compile(rb"(?<![\w.-])(?:" + b"|".join(
        re.escape(name.encode()) for name in sorted(by_name)) + rb")(?![\w.-])")
    for source in candidates:
        path = root / source
        try:
            if path.is_symlink() or path.is_dir():
                # A link's tracked target is scanned on its own, and a submodule's files are
                # not this checkout's.
                continue
            text = inside(root, source).read_bytes()
        except OSError as error:
            if isinstance(error, FileNotFoundError) and not path.exists():
                continue
            raise Unavailable("a potential data reader could not be read") from None
        for match in names.finditer(text):
            for named in by_name[match[0].decode()]:
                found[named].add(source)
    return found


def _reads(source: str, data: list[str], built: Callable[[str], bool] | None) -> bool:
    if not matches(source, data):
        return True
    if Path(source).suffix.lower() in _DATA:
        return False
    # Code is imported by package or module, not by its file name, so a loader beside its
    # scenarios reads them itself. A Go or TypeScript file that its graph does not build, such
    # as a fixture under Go's `testdata`, is data.
    return built is None or not languages(source) or built(source)


def readers(root: Path, files: set[str], paths: set[str], config: dict,
            built: Callable[[str], bool] | None = None) -> dict[str, set[str]]:
    """Each data path's readers, through any data files that name it in turn.

    `built` says whether a Go or TypeScript file is in its selector's graph; without it, every
    such file is code.
    """
    if not paths:
        return {}
    data = config.get("paths", [])
    candidates = sorted(path for path in files
                        if path != FILE and Path(path).suffix.lower() not in _DOCUMENTS)
    edges: dict[str, set[str]] = {}
    frontier = set(paths)
    while frontier:
        level = _named(root, candidates, frontier)
        for path in frontier:
            level[path] |= set().union(*(
                matching(files, globs) for glob, globs in config.get("readers", {}).items()
                if matches(path, [glob])
            ))
        edges.update(level)
        # A data file that names another, such as an index of scenarios, passes the change on
        # to its own readers.
        frontier = {source for sources in level.values() for source in sources
                    if matches(source, data)} - edges.keys()
    found = {}
    for path in paths:
        reached, seen, pending = set(), {path}, [path]
        while pending:
            for source in edges.get(pending.pop(), ()):
                # Code that a data glob also matches reads what it names, besides passing the
                # change on as data.
                if _reads(source, data, built):
                    reached.add(source)
                if matches(source, data) and source not in seen:
                    seen.add(source)
                    pending.append(source)
        found[path] = reached
    return found
