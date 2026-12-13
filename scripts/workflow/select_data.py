"""Locate readers of changed data without running repository code."""

import re
from pathlib import Path

from selection import Unavailable, inside, matches, matching

_SOURCES = {".go", ".js", ".jsx", ".ts", ".tsx", ".mts", ".cts", ".mjs", ".cjs", ".py",
            ".rb", ".rs", ".java", ".kt", ".cs", ".sh", ".sql"}


def schema(path: str, config: dict) -> bool:
    return matches(path, config.get("schemas", []))


def data_paths(files: set[str], config: dict) -> set[str]:
    return matching(files, config.get("paths", []))


def readers(root: Path, files: set[str], paths: set[str], config: dict) -> dict[str, set[str]]:
    found = {
        path: set().union(*(
            matching(files, globs) for glob, globs in config.get("readers", {}).items()
            if matches(path, [glob])
        ))
        for path in paths
    }
    if not paths:
        return found

    by_name: dict[str, set[str]] = {}
    for path in paths:
        by_name.setdefault(Path(path).name, set()).add(path)
    # Include the basename so a path relative to a spec, package or fixture directory also
    # counts. A basename shared by several data files may select additional readers.
    names = re.compile(r"(?<![\w.-])(?:" + "|".join(map(re.escape, sorted(by_name))) + r")(?![\w.-])")
    sources = {path for path in files if Path(path).suffix.lower() in _SOURCES}
    for source in sorted(sources):
        try:
            text = inside(root, source).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            if not (root / source).exists() and isinstance(error, FileNotFoundError):
                continue
            raise Unavailable("a potential data reader could not be read") from None
        for match in names.finditer(text):
            for path in by_name[match[0]]:
                found[path].add(source)
    return found
