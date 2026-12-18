"""Locate readers of changed data without running repository code."""

import re
from pathlib import Path, PurePosixPath

from selection import Unavailable, inside, matches, matching, under
from workflow_config import FILE

# Documentation names files without reading them, so it is never a reader.
_DOCUMENTS = {".md", ".markdown", ".rst", ".adoc"}
_DOCUMENT_NAMES = {"readme", "license", "licence", "notice", "changelog", "authors", "copying"}
# Plain data: formats that hold values and run nothing. A file of one of these kinds that a data
# glob matches is data only: it passes a change on to the files that name it. Every other file
# that names a changed data file is a reader, whether a data glob matches it or not: code,
# scripts, build files, configuration and any unknown kind alike, so a new kind can only widen.
_PLAIN = _DOCUMENTS | {".json", ".jsonl", ".ndjson", ".json5", ".jsonc", ".geojson", ".csv",
                       ".tsv", ".txt", ".golden", ".snap", ".feature", ".png", ".jpg", ".jpeg",
                       ".gif", ".webp", ".ico", ".pdf"}


def document(path: str) -> bool:
    name = PurePosixPath(path)
    return name.suffix.lower() in _DOCUMENTS or (not name.suffix and name.name.lower() in _DOCUMENT_NAMES)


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


def declared(path: str, config: dict) -> bool:
    return any(matches(path, globs) for globs in config.get("readers", {}).values())


def plain(path: str, config: dict) -> bool:
    """Whether a data file only passes a change on, and reads nothing itself."""
    return (matches(path, config.get("paths", [])) and not under(path, ".github/workflows")
            and (document(path) or PurePosixPath(path).suffix.lower() in _PLAIN)
            and not declared(path, config))


def readers(root: Path, files: set[str], paths: set[str], config: dict) -> dict[str, set[str]]:
    """Each path's readers: every file that names it or is declared to read it, and in turn
    every file that names one of those that a data glob matches. A plain data file among them,
    such as an index of scenarios, only passes the change on; `plain` tells it apart."""
    if not paths:
        return {}
    data = config.get("paths", [])
    candidates = sorted(path for path in files
                        if path != FILE and not document(path))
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
                reached.add(source)
                if matches(source, data) and source not in seen:
                    seen.add(source)
                    pending.append(source)
        found[path] = reached
    return found
