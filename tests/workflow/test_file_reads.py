"""Scripts that stop on errors never read a file with `$(<file)`.

Under `set -e`, bash 5.2 ends the whole shell when `$(<file)` cannot open its file, even
inside `if`, `[[ ]]` or before `||`, so no handler runs. CI's bash does not do this, so only a
check of the text guards it there: such a script reads with `cat` instead. Without `set -e`, a
missing file only gives an empty value."""

import re
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "workflow"

# `$(<file)`, or its backtick form.
_READ = re.compile(r"\$\(\s*<|`\s*<")
# A `read` from a file that ends an `a || read <file` list: a file with no trailing newline makes
# `read` fail, and the last command of a list ends a `set -e` shell.
_LAST_READ = re.compile(r"\|\|\s*read\b[^|]*<[^<|]*$")
# `set -e`, `-e` among other flags, or `set -o errexit`, or `-e` on the shebang line.
_ERREXIT = re.compile(r"^\s*set\s+(-[a-zA-Z]*e|.*-o\s+errexit)|\A#!.*bash.*\s-[a-zA-Z]*e", re.MULTILINE)


def _bash_scripts() -> list[Path]:
    return [
        path
        for path in sorted(_SCRIPTS.iterdir())
        if path.is_file() and path.read_bytes()[:64].startswith(b"#!") and b"bash" in path.read_bytes()[:64]
    ]


# A library sourced by name from the script's folder: `source "$here/name"`.
_SOURCED = re.compile(r"^\s*(?:source|\.)\s+.*/([\w.-]+)\"?\s*$", re.MULTILINE)


def _stopping_scripts() -> list[Path]:
    """Scripts that stop on errors, with the libraries they source, which run the same way."""
    found: dict[str, Path] = {}
    pending = [path for path in _bash_scripts() if _ERREXIT.search(path.read_text())]
    while pending:
        path = pending.pop()
        if path.name in found:
            continue
        found[path.name] = path
        pending += [
            _SCRIPTS / name
            for name in _SOURCED.findall(path.read_text())
            if (_SCRIPTS / name).is_file()
        ]
    return sorted(found.values())


def _code_lines(path: Path) -> list[tuple[int, str]]:
    return [
        (number, line)
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if not line.lstrip().startswith("#")
    ]


def test_scripts_that_stop_on_errors_never_use_the_builtin_file_read() -> None:
    scripts = _stopping_scripts()
    assert {"session", "step_errors", "input-box"} <= {path.name for path in scripts}
    found = [
        f"{path.name}:{number}: {line.strip()}"
        for path in scripts
        for number, line in _code_lines(path)
        if _READ.search(line)
    ]
    assert found == []


def test_scripts_that_stop_on_errors_never_end_a_list_with_a_file_read() -> None:
    found = [
        f"{path.name}:{number}: {line.strip()}"
        for path in _stopping_scripts()
        for number, line in _code_lines(path)
        if _LAST_READ.search(line)
    ]
    assert found == []


def test_the_check_knows_each_way_to_stop_on_errors() -> None:
    for text in ["#!/usr/bin/env bash\nset -euo pipefail\n", "#!/bin/bash\n  set -o errexit\n", "#!/bin/bash -e\n", "set -Eeuo pipefail\n", "set -o pipefail -o errexit\n"]:
        assert _ERREXIT.search(text), text
    for text in ["#!/usr/bin/env bash\nset -uo pipefail\n", "#!/bin/bash\necho set -e\n"]:
        assert not _ERREXIT.search(text), text


def test_the_checks_know_each_form_of_read() -> None:
    assert _READ.search('x=`<"$f"`')
    assert _READ.search('x=$( <"$f")')
    assert _LAST_READ.search('  [[ ! -r $f ]] || read -r x <"$f"')
    assert not _LAST_READ.search('  [[ ! -r $f ]] || read -r x <"$f" || true')
    assert not _LAST_READ.search('  read -r x <<<"$text" || true')
