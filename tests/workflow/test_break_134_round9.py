"""Breaking tests for pull request 134, round nine.

Round nine fixed the eighth breaker's findings. Kind 9, a setup file the graph does not read:
a `ts.whole` file's name for a setup counts in every form a runner resolves, and "a runner
config such a file names, such as a shared base config or a preset, names more in turn, and so
does a module such a config imports by a relative path" (docs/test-selection.md).

These tests push on that chain where the named file's own name carries no runner word
(`config`, `preset`, `base`, `jest`, `vitest`, ...), and where the config reaches its shared
options other than by a relative path:

- a shared base config reached by its package name, whose entry is `index.ts`;
- a base config a Vitest project `extends` by its path, named `shared.ts`;
- shared options imported through a `tsconfig.json` path alias;
- a Jest `projects` entry naming a project folder, whose own config names the setup.

In each, the setup script imports a module a test also imports. A change to that module runs
before every test, so the suite must run whole and the matrix every unit shard. Each has a
control that stays narrow. The last tests feed odd `package.json` files and links to the
setup search, which must answer, never crash.

Fixture repositories come from `selection_break_134.py`; TypeScript runs for real.
"""

from __future__ import annotations

import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from workflow.selection_break_134 import Repo, _names

needs_ts = pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("node")),
                              reason="TypeScript is not installed")
REPOSITORY = "example-org/example-app"
ALL_UNIT = {"CI: unit (1 of 2)", "CI: unit (2 of 2)"}


def _base_files(tsconfig: str | None = None) -> dict[str, str]:
    return {
        "web/tsconfig.json": tsconfig or '{"compilerOptions":{"strict":true,"allowJs":true},"include":["**/*.ts","**/*.js"]}',
        "web/src/other.ts": "export const other = 1;\n",
        "web/src/plain.ts": "export const plain = 1;\n",
        # A test imports the module too, so without setup the change would select it alone.
        "web/src/other.test.ts": 'import {other} from "./other";\nexport const seen = other;\n',
        "web/src/plain.test.ts": 'import {plain} from "./plain";\nexport const seen = plain;\n',
        # The setup script the chain finally names. It imports `other`.
        "web/test/boot.ts": 'import {other} from "../src/other";\nexport const ready = other;\n',
    }


def _config(whole: list[str]) -> dict:
    return {
        "repository": REPOSITORY,
        "ts": {"roots": ["web/src"], "tsconfig": "web/tsconfig.json", "whole": whole},
        "jobs": {"CI: unit": {"shards": [{"ts": ["web/src/other.test.ts"]},
                                         {"ts": ["web/src/plain.test.ts"]}]},
                 "CI: docs": {"paths": ["docs/**"]}},
    }


KIT_TSCONFIG = ('{"compilerOptions":{"strict":true,"allowJs":true,"baseUrl":".",'
                '"paths":{"@example/test-kit":["../tools/test-kit/index.ts"]}},"include":["**/*.ts","**/*.js"]}')
ALIAS_TSCONFIG = ('{"compilerOptions":{"strict":true,"allowJs":true,"baseUrl":".",'
                  '"paths":{"@test/*":["test/*"]}},"include":["**/*.ts","**/*.js"]}')

# Each layout: the `ts.whole` config, the files that chain to `web/test/boot.ts`, and the
# tsconfig, if not the plain one.
LAYOUTS: dict[str, tuple[str, dict[str, str], str | None]] = {
    # Vitest's config spreads a shared base config from a workspace package, by its package
    # name. The package's entry is `index.ts`, the most common entry, and it names the setup.
    "base-config-by-package-name": ("web/vitest.config.ts", {
        "web/vitest.config.ts": 'import base from "@example/test-kit";\n'
                                'export default {test: {...base.test}};\n',
        "tools/test-kit/package.json": '{"name": "@example/test-kit", "main": "index.ts"}\n',
        "tools/test-kit/index.ts": 'export default {test: {setupFiles: ["./test/boot.ts"]}};\n',
    }, KIT_TSCONFIG),
    # A Vitest project `extends` a base config by its path. Vitest reads any path there.
    "extends-a-base-named-shared": ("web/vitest.config.ts", {
        "web/vitest.config.ts": 'export default {extends: "./shared.ts", test: {include: ["src/**/*.test.ts"]}};\n',
        "web/shared.ts": 'export default {test: {setupFiles: ["./test/boot.ts"]}};\n',
    }, None),
    # The same, with a runner word in the base's file name: the chain reads it. Only the name
    # differs from the layout above.
    "extends-a-base-named-vitest-shared": ("web/vitest.config.ts", {
        "web/vitest.config.ts": 'export default {extends: "./vitest.shared.ts", test: {include: ["src/**/*.test.ts"]}};\n',
        "web/vitest.shared.ts": 'export default {test: {setupFiles: ["./test/boot.ts"]}};\n',
    }, None),
    # Shared options imported through the project's own path alias, not a relative path.
    "options-through-a-path-alias": ("web/vitest.config.ts", {
        "web/vitest.config.ts": 'import {options} from "@test/options";\n'
                                'export default {test: options};\n',
        "web/test/options.ts": 'export const options = {setupFiles: ["./test/boot.ts"]};\n',
    }, ALIAS_TSCONFIG),
    # Jest runs each project folder named in `projects` with that folder's own config.
    "jest-project-folder": ("web/jest.config.js", {
        "web/jest.config.js": 'module.exports = {projects: ["<rootDir>/unit"]};\n',
        "web/unit/jest.config.js": 'module.exports = {rootDir: "..", setupFiles: ["<rootDir>/test/boot.ts"]};\n',
    }, None),
}


def _repo(tmp_path: Path, layout: str) -> Repo:
    config, files, tsconfig = LAYOUTS[layout]
    return Repo(tmp_path, {**_base_files(tsconfig), **files}, _config([config]))


@needs_ts
@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_a_module_a_chained_setup_imports_runs_everything(tmp_path: Path, layout: str) -> None:
    """The runner runs `web/test/boot.ts` before every test, as named through the chain. A
    change to `other.ts`, which boot imports, reaches `plain.test.ts` too: the suite runs
    whole and the matrix runs every unit shard. A narrow answer skips `plain.test.ts`."""
    made = _repo(tmp_path, layout)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    suite = made.answer("ts", base)
    plan = made.answer("jobs", base)
    assert suite["whole"], suite
    assert plan["whole"] or ALL_UNIT <= _names(plan), plan


@needs_ts
@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_a_change_to_the_chained_setup_itself_runs_everything(tmp_path: Path, layout: str) -> None:
    """A change to the setup script the chain names runs before every test."""
    made = _repo(tmp_path, layout)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/test/boot.ts": 'import {other} from "../src/other";\nexport const ready = other + 1;\n'})
    suite = made.answer("ts", base)
    plan = made.answer("jobs", base)
    assert suite["whole"], suite
    assert plan["whole"] or ALL_UNIT <= _names(plan), plan


@needs_ts
@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_a_module_no_setup_imports_stays_narrow_beside_a_chain(tmp_path: Path, layout: str) -> None:
    """The control: `plain.ts`, which no setup imports, selects its own test only."""
    made = _repo(tmp_path, layout)
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/plain.ts": "export const plain = 2;\n"})
    suite = made.answer("ts", base)
    assert not suite["whole"] and suite["tests"] == ["web/src/plain.test.ts"], suite


@needs_ts
def test_four_selections_at_once_agree_over_a_chain(tmp_path: Path) -> None:
    """Four `select ts` and four `select jobs` at once on one checkout give the same answers."""
    made = _repo(tmp_path, "extends-a-base-named-shared")
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    with ThreadPoolExecutor(8) as pool:
        suites = list(pool.map(lambda _: made.answer("ts", base), range(4)))
        plans = list(pool.map(lambda _: made.answer("jobs", base), range(4)))
    assert all(suite == suites[0] for suite in suites), suites
    assert all(plan == plans[0] for plan in plans), plans


# Odd package manifests and links: the setup search must answer, whole or narrow, never crash.

ODD_MANIFESTS = {
    "array": "[1, 2, 3]\n",
    "number-name": '{"name": 5, "main": ["index.ts", {"x": "boot.ts"}]}\n',
    "empty-name": '{"name": "", "main": ""}\n',
    "dot-name": '{"name": ".", "main": "."}\n',
    "escape-main": '{"name": "@example/up", "main": "../../../../../outside.ts"}\n',
    "nul-main": '{"name": "@example/nul", "main": "a\\u0000b.ts"}\n',
    "deep": "[" * 50000 + "]" * 50000 + "\n",
    "not-json": "{name: example}\n",
    "bad-bytes": "\udcff",
    "exports-deep": '{"exports": ' + '{"a": ' * 3000 + '"./index.ts"' + "}" * 3000 + "}\n",
}


@needs_ts
@pytest.mark.parametrize("kind", sorted(ODD_MANIFESTS))
def test_an_odd_package_manifest_never_crashes_the_setup_search(tmp_path: Path, kind: str) -> None:
    files = {**_base_files(),
             "web/vitest.config.ts": 'export default {test: {setupFiles: ["./test/boot.ts"]}};\n',
             "tools/odd/index.ts": "export const odd = 1;\n"}
    made = Repo(tmp_path, files, _config(["web/vitest.config.ts"]))
    path = made.repo / "tools/odd/package.json"
    if kind == "bad-bytes":
        path.write_bytes(b'{"name": "\xff\xfe", "main": "index.ts"}\n')
    else:
        path.write_text(ODD_MANIFESTS[kind])
    made.git("add", "-A")
    made.git("commit", "--quiet", "-m", "Odd manifest")
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/other.ts": "export const other = 2;\n"})
    for kind_ in ("ts", "jobs"):
        done = made.select(kind_, base)
        assert done.returncode == 0 and "Traceback" not in done.stderr, done.stderr
        answer = json.loads(done.stdout)
        # The setup script imports `other`, so this change runs whole in every case.
        assert answer["whole"] or ALL_UNIT <= _names(answer), answer


@needs_ts
@pytest.mark.parametrize("target", ["package.json", "config"])
def test_a_linked_setup_input_runs_whole_without_a_crash(tmp_path: Path, target: str) -> None:
    """A `package.json`, or the `ts.whole` config, behind a symbolic link to a file outside the
    checkout: the selection must not read outside it, and runs whole."""
    outside = tmp_path / "outside.json"
    outside.write_text('{"name": "@example/out", "main": "index.ts"}\n')
    files = {**_base_files(),
             "web/vitest.config.ts": 'export default {test: {setupFiles: ["./test/boot.ts"]}};\n'}
    made = Repo(tmp_path, files, _config(["web/vitest.config.ts", "web/linked.config.json"]))
    link = made.repo / ("tools/out/package.json" if target == "package.json" else "web/linked.config.json")
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, link)
    made.git("add", "-A")
    made.git("commit", "--quiet", "-m", "Link")
    base = made.git("rev-parse", "HEAD")
    made.commit({"web/src/plain.ts": "export const plain = 2;\n"})
    for kind_ in ("ts", "jobs"):
        done = made.select(kind_, base)
        assert done.returncode == 0 and "Traceback" not in done.stderr, done.stderr
        assert json.loads(done.stdout)["whole"], done.stdout
