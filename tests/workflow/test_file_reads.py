"""Scripts that stop on errors never read a file with `$(<file)`.

Under `set -e`, bash 5.2 ends the whole shell when `$(<file)` cannot open its file, even
inside `if`, `[[ ]]` or before `||`, so no handler runs. CI's bash does not do this, so only a
check of the text guards it there: such a script reads with `cat` instead. Without `set -e`, a
missing file only gives an empty value."""

import re
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "workflow"

_READ = re.compile(r"\$\(\s*<")
# `set -e`, `-e` among other flags, or `set -o errexit`, or `-e` on the shebang line.
_ERREXIT = re.compile(r"^\s*set\s+(-[a-z]*e|-o\s+errexit)|\A#!.*bash.*\s-[a-z]*e", re.MULTILINE)


def _bash_scripts() -> list[Path]:
    return [
        path
        for path in sorted(_SCRIPTS.iterdir())
        if path.is_file() and path.read_bytes()[:64].startswith(b"#!") and b"bash" in path.read_bytes()[:64]
    ]


def test_scripts_that_stop_on_errors_never_use_the_builtin_file_read() -> None:
    scripts = [path for path in _bash_scripts() if _ERREXIT.search(path.read_text())]
    assert any(path.name == "session" for path in scripts)
    found = [
        f"{path.name}:{number}: {line.strip()}"
        for path in scripts
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if not line.lstrip().startswith("#") and _READ.search(line)
    ]
    assert found == []


def test_the_check_knows_each_way_to_stop_on_errors() -> None:
    for text in ["#!/usr/bin/env bash\nset -euo pipefail\n", "#!/bin/bash\n  set -o errexit\n", "#!/bin/bash -e\n"]:
        assert _ERREXIT.search(text), text
    for text in ["#!/usr/bin/env bash\nset -uo pipefail\n", "#!/bin/bash\necho set -e\n"]:
        assert not _ERREXIT.search(text), text
