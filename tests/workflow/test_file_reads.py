"""A shell read whose failure is handled must not use `$(<file)`.

Under `set -e`, bash 5.2 ends the whole shell when `$(<file)` cannot open its file, even
inside `if` or before `||`, so the handler never runs. CI's bash does not do this, so only a
check of the text guards it there: a read that may fail uses `cat` instead."""

import re
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "workflow"

# `$(<file)` with its failure handled: a grouped read with errors silenced, an assignment
# followed by `||`, or a read inside an `if` or after `&&`.
_HANDLED = re.compile(
    r"\{\s*\w+=\$\(<[^)]*\);?\s*\}\s*2>/dev/null"
    r"|\b\w+=\$\(<[^)]*\)\s*(\|\||&&)"
    r"|(&&|\bif)\s+\w+=\$\(<"
)


def _bash_scripts() -> list[Path]:
    return [
        path
        for path in sorted(_SCRIPTS.iterdir())
        if path.is_file() and path.read_bytes()[:64].startswith(b"#!") and b"bash" in path.read_bytes()[:64]
    ]


def test_handled_reads_do_not_use_the_builtin_file_read() -> None:
    scripts = _bash_scripts()
    assert scripts
    found = [
        f"{path.name}:{number}: {line.strip()}"
        for path in scripts
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if _HANDLED.search(line)
    ]
    assert found == []
