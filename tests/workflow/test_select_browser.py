"""`shipline select browser`: the browser specs a change can reach, by the routes they visit.

The fixture is a small single-page app in `fixtures/browser-app`: a shell (`index.html`,
`main.tsx`, `App.tsx` and a bar that links to /about), a router of five routes, a standalone
design page, namespaced texts and six specs. Each test changes files and reads the answer.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/workflow"
APP = Path(__file__).resolve().parent / "fixtures/browser-app"
sys.path.insert(0, str(SCRIPTS))
import select_browser  # noqa: E402

CONFIG = {
    "specs": ["web/e2e"],
    "sources": ["web/src", "web/design", "web/index.html"],
    "shell": "web/index.html",
    "router": "web/src/router.tsx",
    "pages": {"/design/*.html": "web/design/*.html"},
    "whole": ["web/playwright.config.ts"],
    "texts": {"files": "web/src/locales/*/{namespace}.json", "calls": ["useTranslation"]},
}
SPECS = ["web/e2e/design.spec.ts", "web/e2e/helper.spec.ts", "web/e2e/home.spec.ts",
         "web/e2e/results.spec.ts", "web/e2e/settings.spec.ts"]
APPLICATION = ["web/e2e/helper.spec.ts", "web/e2e/home.spec.ts", "web/e2e/results.spec.ts",
               "web/e2e/settings.spec.ts"]


def _app(tmp_path: Path, extra: dict[str, str] | None = None) -> Path:
    root = tmp_path / "app"
    shutil.copytree(APP, root)
    for name, text in (extra or {}).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


def _files(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
            and ".git" not in path.relative_to(root).parts}


def _select(root: Path, *changed: str, config: dict | None = None, base: str | None = None) -> dict:
    return select_browser.select(root, CONFIG if config is None else config, set(changed),
                                 files=_files(root), base=base)


def _picked(root: Path, *changed: str, config: dict | None = None) -> list[str]:
    answer = _select(root, *changed, config=config)
    assert not answer["whole"], answer
    assert answer["total"] == sum(1 for name in _files(root) if name.endswith(".spec.ts"))
    return answer["tests"]


def test_a_spec_with_a_literal_address_reaches_the_routes_its_start_links_to(tmp_path: Path) -> None:
    root = _app(tmp_path)

    # Home links to the results through a path builder, so a change to the results screen
    # reaches the spec that starts at /, as well as the specs that start on the results.
    assert _picked(root, "web/src/pages/Results.tsx") == [
        "web/e2e/helper.spec.ts", "web/e2e/home.spec.ts", "web/e2e/results.spec.ts"]
    assert _picked(root, "web/src/components/Chart.tsx") == [
        "web/e2e/helper.spec.ts", "web/e2e/home.spec.ts", "web/e2e/results.spec.ts"]


def test_a_spec_that_navigates_by_a_link_reaches_the_second_route_only(tmp_path: Path) -> None:
    root = _app(tmp_path)

    # Settings links to /profile; no other screen does.
    assert _picked(root, "web/src/pages/Profile.tsx") == ["web/e2e/settings.spec.ts"]


def test_a_template_address_matches_one_segment_per_part(tmp_path: Path) -> None:
    root = _app(tmp_path)

    answer = _select(root, "web/src/pages/Results.tsx")
    assert "web/e2e/results.spec.ts" in answer["tests"]
    # The template's start does not reach the settings or the profile.
    assert "web/e2e/results.spec.ts" not in _picked(root, "web/src/pages/Settings.tsx")


def test_a_helper_that_ends_in_a_goto_of_a_path_builder_is_followed(tmp_path: Path) -> None:
    root = _app(tmp_path)

    # helper.spec opens the results through `open`, which goes to `paths.results(id)`;
    # settings.spec through `visit`, whose address is the caller's literal.
    assert "web/e2e/helper.spec.ts" in _picked(root, "web/src/pages/Results.tsx")
    assert "web/e2e/helper.spec.ts" not in _picked(root, "web/src/pages/Settings.tsx")
    assert _picked(root, "web/src/pages/Settings.tsx") == ["web/e2e/settings.spec.ts"]
    # The helpers belong to the specs that import them.
    assert _picked(root, "web/e2e/helpers.ts") == ["web/e2e/helper.spec.ts", "web/e2e/settings.spec.ts"]


def test_a_shared_component_reaches_the_routes_and_the_standalone_page_that_load_it(tmp_path: Path) -> None:
    root = _app(tmp_path)

    assert _picked(root, "web/src/components/Button.tsx") == [
        "web/e2e/design.spec.ts", "web/e2e/home.spec.ts"]
    assert _picked(root, "web/design/buttons.html") == ["web/e2e/design.spec.ts"]
    assert _picked(root, "web/design/buttons.tsx") == ["web/e2e/design.spec.ts"]


def test_a_file_only_the_shell_holds_selects_the_application_specs_not_the_standalone_page(tmp_path: Path) -> None:
    root = _app(tmp_path)

    assert _picked(root, "web/src/NavBar.tsx") == APPLICATION
    assert _picked(root, "web/src/App.tsx") == APPLICATION
    assert _picked(root, "web/index.html") == APPLICATION
    # The bar links to /about, so every screen of the application reaches it.
    assert _picked(root, "web/src/pages/About.tsx") == APPLICATION


def test_a_namespaced_text_selects_the_specs_of_the_modules_that_use_it(tmp_path: Path) -> None:
    root = _app(tmp_path)

    # i18n.ts, in the shell, imports every locale file; the namespace decides instead.
    assert _picked(root, "web/src/locales/en/home.json") == ["web/e2e/home.spec.ts"]
    assert _picked(root, "web/src/locales/en/results.json") == [
        "web/e2e/helper.spec.ts", "web/e2e/home.spec.ts", "web/e2e/results.spec.ts"]
    # A namespace no module uses cannot be placed.
    root = _app(tmp_path / "unused", {"web/src/locales/en/orphan.json": "{}\n"})
    answer = _select(root, "web/src/locales/en/orphan.json")
    assert answer["whole"]
    assert answer["reasons"] == ["web/src/locales/en/orphan.json: no module uses the namespace orphan"]


def test_an_unresolvable_destination_makes_its_spec_run_for_every_change(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/broken.spec.ts": (
        'import {test} from "@playwright/test";\n'
        "\n"
        'test("somewhere", async ({page}) => {\n'
        "  await page.goto(process.env.TARGET!);\n"
        "});\n"
    )})

    answer = _select(root, "web/src/pages/Profile.tsx")
    assert not answer["whole"]
    assert answer["tests"] == ["web/e2e/broken.spec.ts", "web/e2e/settings.spec.ts"]
    assert answer["total"] == 6
    assert any(reason.startswith("web/e2e/broken.spec.ts:4: ") for reason in answer["reasons"]), answer


def test_a_spec_change_selects_the_spec_and_a_unit_test_selects_none(tmp_path: Path) -> None:
    root = _app(tmp_path)

    assert _picked(root, "web/e2e/design.spec.ts") == ["web/e2e/design.spec.ts"]
    assert _picked(root, "web/src/components/Unused.test.ts") == []


def test_global_setup_selection_config_and_unmapped_files_give_whole(tmp_path: Path) -> None:
    root = _app(tmp_path, {"README.md": "example-app\n", "docs/guide.md": "guide\n"})

    for changed in ("web/playwright.config.ts", "shipline.json", ".github/workflows/ci.yml", "README.md"):
        answer = _select(root, changed)
        assert answer["whole"] and answer["tests"] == [] and answer["total"] == 5, answer
        assert answer["reasons"][0].startswith(changed + ": "), answer
    ignored = {**CONFIG, "ignore": ["**/*.md"]}
    assert _picked(root, "README.md", "docs/guide.md", config=ignored) == []


def test_a_path_builder_change_reaches_its_callers(tmp_path: Path) -> None:
    root = _app(tmp_path)

    assert _picked(root, "web/src/paths.ts") == [
        "web/e2e/helper.spec.ts", "web/e2e/home.spec.ts", "web/e2e/settings.spec.ts"]


def test_a_route_table_stands_in_for_the_router(tmp_path: Path) -> None:
    # A router the selector cannot read routes from: it loads every page by a pattern.
    root = _app(tmp_path, {"web/src/router.tsx": (
        'import {createRouter} from "example-router";\n'
        "\n"
        'export const router = createRouter(import.meta.glob("./pages/*.tsx"));\n'
    )})
    table = {key: value for key, value in CONFIG.items() if key != "router"}
    table["routes"] = {"/": "web/src/pages/Home.tsx", "/results/:id": "web/src/pages/Results.tsx",
                       "/settings": "web/src/pages/Settings.tsx", "/profile": "web/src/pages/Profile.tsx",
                       "/about": "web/src/pages/About.tsx"}

    assert _picked(root, "web/src/pages/Profile.tsx", config=table) == ["web/e2e/settings.spec.ts"]
    assert _picked(root, "web/src/components/Chart.tsx", config=table) == [
        "web/e2e/helper.spec.ts", "web/e2e/home.spec.ts", "web/e2e/results.spec.ts"]


def test_a_server_change_is_whole_without_a_command_and_adds_the_command_specs_with_one(tmp_path: Path) -> None:
    root = _app(tmp_path, {"server/results/handler.go": "package results\n"})
    server = {**CONFIG, "server": {"paths": ["server/**"]}}

    answer = _select(root, "server/results/handler.go", config=server)
    assert answer["whole"]
    assert answer["reasons"] == ["server/results/handler.go: a server change, and no server command is configured"]

    command = tmp_path / "server-specs"
    command.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "files = open(sys.argv[sys.argv.index('--files-from') + 1]).read().split()\n"
        "assert sys.argv[1] == 'base-commit', sys.argv\n"
        "print(json.dumps({'whole': False, 'tests': ['web/e2e/results.spec.ts'] if files == "
        "['server/results/handler.go'] else [], 'total': 5, 'reasons': ['by package']}))\n"
    )
    command.chmod(0o755)
    server["server"]["command"] = str(command)
    answer = select_browser.select(root, server, {"server/results/handler.go", "web/src/pages/Profile.tsx"},
                                   files=_files(root), base="base-commit")
    assert not answer["whole"], answer
    assert answer["tests"] == ["web/e2e/results.spec.ts", "web/e2e/settings.spec.ts"]

    command.write_text("#!/bin/sh\nexit 3\n")
    answer = select_browser.select(root, server, {"server/results/handler.go"}, files=_files(root),
                                   base="base-commit")
    assert answer["whole"] and answer["reasons"] == ["server/results/handler.go: the server command failed"]


def test_the_reasons_name_what_held_each_change(tmp_path: Path) -> None:
    root = _app(tmp_path)

    answer = _select(root, "web/src/pages/Profile.tsx", "web/src/NavBar.tsx")
    assert answer["reasons"] == [
        "web/src/NavBar.tsx: held by the application shell; 4 specs",
        "web/src/pages/Profile.tsx: held by route /profile; 1 spec",
    ]


def test_the_command_line_reads_the_change_from_git(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "shipline.json").write_text(json.dumps({"repository": "example-org/example-app",
                                                     "browser": CONFIG}))
    env = {**os.environ, "GIT_AUTHOR_NAME": "Tester", "GIT_AUTHOR_EMAIL": "tester@example.com",
           "GIT_COMMITTER_NAME": "Tester", "GIT_COMMITTER_EMAIL": "tester@example.com"}
    env.pop("SHIPLINE_CONFIG", None)
    env.pop("SHIPLINE_REPO", None)

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True,
                              text=True).stdout.strip()

    git("init", "--quiet", "--initial-branch=main")
    git("add", ".")
    git("commit", "--quiet", "-m", "base")
    base = git("rev-parse", "HEAD")
    (root / "web/src/pages/Profile.tsx").write_text("export function Profile() {\n  return null;\n}\n")
    git("commit", "--quiet", "-am", "change")

    done = subprocess.run([sys.executable, str(SCRIPTS / "select_browser.py"), base], cwd=root, env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"whole": False, "tests": ["web/e2e/settings.spec.ts"], "total": 5,
                                       "reasons": ["web/src/pages/Profile.tsx: held by route /profile; 1 spec"]}

    listed = tmp_path / "changed.txt"
    listed.write_text("web/src/NavBar.tsx\n")
    done = subprocess.run([sys.executable, str(SCRIPTS / "select_browser.py"), base, "--files-from", str(listed)],
                          cwd=root, env=env, capture_output=True, text=True, timeout=60)
    assert json.loads(done.stdout)["tests"] == APPLICATION


@pytest.mark.parametrize(("source", "names"), [
    # JSX text may hold an apostrophe, and a division is not a regular expression.
    ("const a = <p>Don't</p>;\nconst b = 4 / 2 / 1;\nconst c = '/x';\n", ["/x"]),
    # A regular expression may hold a quote and a slash in a class.
    ("const r = /['\"[/]/g;\nconst d = \"/y\";\n", ["/y"]),
    # A template holds templates and an object in its parts.
    ("const t = `/a/${`b${ {k: 1}.k }`}`;\nconst e = '/z';\n", ["/z"]),
    # A generic arrow function in a tsx file is not an element.
    ("const f = <T,>(x: T) => x;\nconst g = '/w';\n", ["/w"]),
])
def test_the_reader_tokenizes_jsx_regular_expressions_and_templates(source: str, names: list[str]) -> None:
    tokens = select_browser.tokenize(source, jsx=True)
    assert [token.value for token in tokens if token.kind == "string" and token.value.startswith("/")] == names


def test_an_unreadable_source_names_its_line() -> None:
    with pytest.raises(select_browser.Unreadable) as refused:
        select_browser.tokenize("const a = 1;\nconst b = 'open\n", jsx=False)
    assert refused.value.line == 2
