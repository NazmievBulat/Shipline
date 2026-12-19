"""Locate readers of changed data without running repository code."""

import os
import re
from pathlib import Path, PurePosixPath

from selection import Unavailable, inside, matches, matching, under
from workflow_config import FILE

# Documentation names files without reading them: outside a data glob it is never a reader.
_DOCUMENTS = {".md", ".markdown", ".rst", ".adoc"}
_DOCUMENT_NAMES = {"readme", "license", "licence", "notice", "changelog", "authors", "copying"}
# Plain data: formats that hold values and run nothing. A file of one of these kinds that a data
# glob matches is data only: it passes a change on to the files that name it. Every other file
# that names a changed data file is a reader, whether a data glob matches it or not: code,
# scripts, build files, configuration and any unknown kind alike, so a new kind can only widen.
_PLAIN = _DOCUMENTS | {".json", ".jsonl", ".ndjson", ".json5", ".jsonc", ".geojson", ".csv",
                       ".tsv", ".txt", ".golden", ".snap", ".feature", ".png", ".jpg", ".jpeg",
                       ".gif", ".webp", ".ico", ".pdf"}


# Build and tool configuration in a plain format, which runs or loads the files it names.
_BUILD = re.compile(r"cmakelists\.txt|requirements.*\.txt|constraints.*\.txt|package\.json"
                    r"|(?:ts|js)config.*\.json|.*config.*\.json5?|.*rc\.json|deno\.jsonc?"
                    r"|composer\.json|(?:project|workspace|angular|nx|turbo|lerna|vercel|firebase)"
                    r"\.json|app\.json|manifest\.json|devcontainer\.json|.*\.(?:runsettings|tasks)\.json")


def document(path: str) -> bool:
    name = PurePosixPath(path)
    return name.suffix.lower() in _DOCUMENTS or (not name.suffix and name.name.lower() in _DOCUMENT_NAMES)


def schema(path: str, config: dict) -> bool:
    return matches(path, config.get("schemas", []))


def data_paths(files: set[str], config: dict) -> set[str]:
    return matching(files, config.get("paths", []))


_TOKEN = re.compile(rb"[\w.-]+")


class Names:
    """Which tracked files name which file names. A name counts where it stands alone, between
    characters that cannot be part of a file name, so one pass over each file records where
    every tracked basename stands. Each file is read once; a name the pass did not record, such
    as a deleted file's or one with a space, is searched for once, with the others asked
    about at the same time."""

    def __init__(self, root: Path, files: set[str], links: dict[str, str] | None = None):
        self.root = root
        self.files = sorted(path for path in files if path != FILE)
        # A link's target, where the checkout holds no link, such as a backtest's snapshot.
        self.links = links or {}
        self._index: dict[bytes, set[str]] | None = None
        self._wanted = {name for path in self.files
                        if _TOKEN.fullmatch(name := PurePosixPath(path).name.encode())}
        self._searched: dict[str, set[str]] = {}
        self._candidates: dict[tuple[str, ...], set[str]] = {}

    def _text(self, source: str) -> bytes | None:
        if source in self.links:
            return os.fsencode(self.links[source])
        path = self.root / source
        try:
            if path.is_symlink():
                # A link names its target, as a reader names a file.
                inside(self.root, PurePosixPath(source).parent.as_posix())
                return os.fsencode(os.readlink(path))
            if path.is_dir():
                # A submodule's files are not this checkout's.
                return None
            return inside(self.root, source).read_bytes()
        except OSError as error:
            if isinstance(error, FileNotFoundError) and not path.exists() and not path.is_symlink():
                return None
            raise Unavailable("a potential data reader could not be read") from None

    def candidates(self, data: list[str]) -> set[str]:
        """The files that can read: all but documentation outside the data globs."""
        key = tuple(data)
        if key not in self._candidates:
            self._candidates[key] = {path for path in self.files
                                     if not document(path) or matches(path, data)}
        return self._candidates[key]

    def named(self, names: set[str]) -> dict[str, set[str]]:
        """The files that name each name."""
        if self._index is None:
            # Kept only once complete, so a read error leaves nothing half known.
            index: dict[bytes, set[str]] = {}
            for source in self.files:
                text = self._text(source) or b""
                for word in self._wanted.intersection(_TOKEN.findall(text)):
                    index.setdefault(word, set()).add(source)
                del text
            self._index = index
        found = {}
        missing = set()
        for name in names:
            if name.encode() in self._wanted:
                found[name] = set(self._index.get(name.encode(), ()))
            elif name in self._searched:
                found[name] = set(self._searched[name])
            else:
                missing.add(name)
        if missing:
            pattern = re.compile(rb"(?<![\w.-])(?:" + b"|".join(
                re.escape(name.encode()) for name in sorted(missing, key=len, reverse=True))
                + rb")(?![\w.-])")
            searched: dict[str, set[str]] = {name: set() for name in missing}
            for source in self.files:
                for match in pattern.finditer(self._text(source) or b""):
                    searched[match[0].decode()].add(source)
            self._searched.update(searched)
            for name in missing:
                found[name] = set(searched[name])
        return found


def _named(names: Names, candidates: set[str], paths: set[str]) -> dict[str, set[str]]:
    """The candidates that name each path, by its path or its basename."""
    # The basename counts, so a path relative to a spec, package or fixture directory also
    # does. A basename shared by several data files may select additional readers.
    found = names.named({PurePosixPath(path).name for path in paths})
    return {path: found[PurePosixPath(path).name] & candidates for path in paths}


def declared(path: str, config: dict) -> bool:
    return any(matches(path, globs) for globs in config.get("readers", {}).values())


def plain(path: str, config: dict) -> bool:
    """Whether a data file only passes a change on, and reads nothing itself."""
    return (matches(path, config.get("paths", [])) and not under(path, ".github/workflows")
            and (document(path) or PurePosixPath(path).suffix.lower() in _PLAIN)
            and not _BUILD.fullmatch(PurePosixPath(path).name.lower())
            and not declared(path, config))


def readers(root: Path, files: set[str], paths: set[str], config: dict,
            names: Names | None = None) -> dict[str, set[str]]:
    """Each path's readers: every file that names it or is declared to read it, and in turn
    every file that names one of those that a data glob matches. A plain data file among them,
    such as an index of scenarios, only passes the change on; `plain` tells it apart."""
    if not paths:
        return {}
    data = config.get("paths", [])
    names = names or Names(root, files)
    # Documentation names files without reading them. Inside a data glob it is plain data that
    # passes a change on, such as a page of fixtures that embeds an image.
    candidates = names.candidates(data)
    edges: dict[str, set[str]] = {}
    frontier = set(paths)
    while frontier:
        level = _named(names, candidates, frontier)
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
