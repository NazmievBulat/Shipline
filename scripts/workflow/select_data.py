"""Locate readers of changed data without running repository code."""

import re
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from selection import Unavailable, inside, languages, matches, matching, under
from workflow_config import FILE

# Documentation names files without reading them. Every other tracked file can read data: code,
# scripts, build files, compose files and CI configuration alike.
_DOCUMENTS = {".md", ".markdown", ".rst", ".adoc"}
# Languages that load code by package or module rather than by file name. A file a data glob
# matches is data: it passes a change on to the files that name it. A file in one of these
# languages is code as well, since nothing names it, and reads what it names itself.
_MODULES = {".py", ".pyi", ".rb", ".java", ".kt", ".kts", ".scala", ".groovy", ".clj", ".cs", ".fs",
            ".vb", ".rs", ".php", ".ex", ".exs", ".erl", ".swift", ".dart", ".lua", ".pm", ".hs",
            ".ml", ".r", ".jl"}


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


def _ignored_by_go(path: str, module: str | None) -> bool:
    # Go's `./...` skips a `testdata` folder and names starting with `_` or `.` inside the module.
    if module is None or not under(path, module):
        return False
    parts = PurePosixPath(path).relative_to(module).parts
    return "testdata" in parts[:-1] or any(part.startswith(("_", ".")) for part in parts)


def _reads(source: str, data: list[str], module: str | None,
           built: Callable[[str], bool] | None) -> bool:
    # CI configuration that names a changed file must run the whole matrix, data glob or not.
    if not matches(source, data) or under(source, ".github/workflows"):
        return True
    # Code is imported by package or module, not by its file name, so a loader beside its
    # scenarios reads them itself. A Go fixture, such as one under `testdata`, is data only
    # where Go skips it and the Go graph confirms that it builds no package from it: another
    # package can still import such a folder.
    if languages(source):
        return not (languages(source) == {"go"} and _ignored_by_go(source, module)
                    and built is not None and not built(source))
    return Path(source).suffix.lower() in _MODULES


def readers(root: Path, files: set[str], paths: set[str], config: dict, module: str | None = None,
            built: Callable[[str], bool] | None = None) -> dict[str, set[str]]:
    """Each data path's readers, through any data files that name it in turn. `module` is the
    configured Go module folder, if any, and `built` says whether the Go graph, once read,
    builds a file; without it, every Go file is code."""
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
                if _reads(source, data, module, built):
                    reached.add(source)
                if matches(source, data) and source not in seen:
                    seen.add(source)
                    pending.append(source)
        found[path] = reached
    return found
