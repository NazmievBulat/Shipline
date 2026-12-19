"""Cases of `shipline select browser`: the browser specs a change can reach, by the routes they visit.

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
import time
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


def test_a_server_file_the_application_imports_keeps_its_specs_beside_the_command_s(tmp_path: Path) -> None:
    # A shared package under server.paths that a screen imports: the command adds specs, it does
    # not take away the specs whose routes hold the file.
    root = _app(tmp_path, {
        "shared/format.ts": "export function format(value: number) { return value.toFixed(2); }\n",
        "shared/server.ts": "export const port = 8080;\n",
        "web/src/pages/Results.tsx": (
            'import {Chart} from "../components/Chart";\n'
            'import {format} from "../../../shared/format";\n\n'
            "export function Component() {\n"
            "  return <section title={format(1)}><Chart ratio={0.75} /></section>;\n"
            "}\n"),
    })
    command = tmp_path / "server-specs"
    command.write_text("#!/bin/sh\necho '{\"whole\": false, \"tests\": [\"web/e2e/settings.spec.ts\"]}'\n")
    command.chmod(0o755)
    config = {**CONFIG, "server": {"paths": ["shared/**"], "command": str(command)}}

    answer = _select(root, "shared/format.ts", config=config, base="base-commit")
    assert not answer["whole"], answer
    assert answer["tests"] == ["web/e2e/helper.spec.ts", "web/e2e/home.spec.ts", "web/e2e/results.spec.ts",
                               "web/e2e/settings.spec.ts"]
    assert answer["reasons"] == [
        "shared/format.ts: server change, by the server command; 1 spec",
        "shared/format.ts: held by route /results/:id; 3 specs",
    ]

    # A server file no screen imports is the command's alone.
    answer = _select(root, "shared/server.ts", config=config, base="base-commit")
    assert answer["tests"] == ["web/e2e/settings.spec.ts"], answer


def test_the_reasons_name_what_held_each_change(tmp_path: Path) -> None:
    root = _app(tmp_path)

    answer = _select(root, "web/src/pages/Profile.tsx", "web/src/NavBar.tsx")
    assert answer["reasons"] == [
        "web/src/NavBar.tsx: held by the application shell; 4 specs",
        "web/src/pages/Profile.tsx: held by route /profile; 1 spec",
    ]
    answer = _select(root, "web/e2e/helpers.ts", "web/e2e/home.spec.ts", "web/src/components/Button.tsx",
                     "web/src/locales/en/results.json", "web/src/components/Unused.test.ts")
    assert answer["reasons"] == [
        "web/e2e/helpers.ts: held by the specs that import it; 2 specs",
        "web/e2e/home.spec.ts: a spec; 1 spec",
        "web/src/components/Button.tsx: held by route /, page /design/buttons.html; 2 specs",
        "web/src/components/Unused.test.ts: no route, page or spec loads it; 0 specs",
        "web/src/locales/en/results.json: namespace results, used by 1 module; 3 specs",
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


_JSX_ROUTER = '''import {Route, Routes} from "react-router-dom";
import {Layout} from "./Layout";
import {Home} from "./pages/Home";
import {Settings} from "./pages/Settings";
import {Profile} from "./pages/Profile";
import {About} from "./pages/About";
import {NotFound} from "./NotFound";
import {Routes as Paths} from "./routes";

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/" element={<Home />} />
      <Route element={<Layout />}>
        <Route path={Paths.Settings} element={<Settings />}>
          <Route path="profile" element={<Profile />} />
        </Route>
      </Route>
      <Route path="/about" element={<About />} />
      <Route path="*" element={<NotFound />} />
    </Routes>
  );
}
'''


def _jsx_app(tmp_path: Path, extra: dict[str, str] | None = None) -> Path:
    return _app(tmp_path, {
        "web/src/router.tsx": _JSX_ROUTER,
        "web/src/routes.ts": 'export enum Routes {\n  Home = "/",\n  Settings = "/settings",\n}\n',
        "web/src/Layout.tsx": 'export function Layout() {\n  return <div className="layout" />;\n}\n',
        "web/src/NotFound.tsx": "export function NotFound() {\n  return <p>Nothing here</p>;\n}\n",
        **(extra or {}),
    })


def test_a_jsx_router_with_a_layout_nested_paths_and_a_catch_all(tmp_path: Path) -> None:
    root = _jsx_app(tmp_path, {"web/e2e/profile.spec.ts": (
        'import {test} from "@playwright/test";\n'
        'test("profile", async ({page}) => {\n'
        '  await page.goto("/settings/profile");\n'
        "});\n"
    )})

    # This router has no results route: the specs that open one start only on the catch-all,
    # which may stand for a route the selector could not read, so they run for every change.
    every = ["web/e2e/helper.spec.ts", "web/e2e/results.spec.ts"]
    # The layout wraps /settings and /settings/profile, so it reaches both specs that start there.
    assert _picked(root, "web/src/Layout.tsx") == sorted(every + ["web/e2e/profile.spec.ts",
                                                                   "web/e2e/settings.spec.ts"])
    assert _picked(root, "web/src/pages/Profile.tsx") == sorted(every + ["web/e2e/profile.spec.ts"])
    # The catch-all stands only for addresses no other route takes. This router has no results
    # and no /profile, so the specs that go there, or whose screens link there, reach it: the
    # profile screen renders inside the settings screen, whose link goes to /profile.
    assert _picked(root, "web/src/NotFound.tsx") == sorted(APPLICATION + ["web/e2e/profile.spec.ts"])
    reasons = _select(root, "web/src/pages/Profile.tsx")["reasons"]
    assert reasons == [
        "web/src/pages/Profile.tsx: held by route /settings/profile; 1 spec",
        "web/e2e/helper.spec.ts: /results/* matches only a catch-all route; web/e2e/helper.spec.ts runs for every change",
        "web/e2e/results.spec.ts: /results/7?tab=chart matches only a catch-all route; "
        "web/e2e/results.spec.ts runs for every change",
    ]


def test_page_objects_fixtures_loops_and_namespace_helpers_are_followed(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/e2e/pages.ts": (
            'import type {Page} from "@playwright/test";\n'
            "export class AboutPage {\n"
            "  constructor(private readonly page: Page) {}\n"
            "  async open() {\n"
            '    await this.page.goto("/about");\n'
            "  }\n"
            "}\n"
        ),
        "web/e2e/fixtures.ts": (
            'import {test as base} from "@playwright/test";\n'
            "export const test = base.extend({\n"
            "  page: async ({page}, use) => {\n"
            '    await page.goto("/settings");\n'
            "    await use(page);\n"
            "  },\n"
            "});\n"
        ),
        "web/e2e/about.spec.ts": (
            'import {test} from "@playwright/test";\n'
            'import {AboutPage} from "./pages";\n'
            'test("about", async ({page}) => {\n'
            "  await new AboutPage(page).open();\n"
            "});\n"
        ),
        "web/e2e/fixture.spec.ts": (
            'import {test} from "./fixtures";\n'
            'test("settings first", async ({page}) => {\n'
            '  await page.getByRole("link").click();\n'
            "});\n"
        ),
        "web/e2e/loop.spec.ts": (
            'import {test} from "@playwright/test";\n'
            'for (const where of ["/profile", "/about"] as const) {\n'
            "  test(where, async ({page}) => {\n"
            "    await page.goto(where);\n"
            "  });\n"
            "}\n"
        ),
        "web/e2e/namespace.spec.ts": (
            'import {test} from "@playwright/test";\n'
            'import * as helpers from "./helpers";\n'
            'test("profile through a namespace", async ({page}) => {\n'
            '  await helpers.visit(page, "/profile");\n'
            "});\n"
        ),
    })

    # /profile is reached from /settings, by a loop's address and through a namespace import.
    assert _picked(root, "web/src/pages/Profile.tsx") == [
        "web/e2e/fixture.spec.ts", "web/e2e/loop.spec.ts", "web/e2e/namespace.spec.ts", "web/e2e/settings.spec.ts"]
    assert "web/e2e/about.spec.ts" not in _picked(root, "web/src/pages/Profile.tsx")
    assert _select(root, "web/src/pages/Profile.tsx")["reasons"] == [
        "web/src/pages/Profile.tsx: held by route /profile; 4 specs"]
    assert _picked(root, "web/e2e/pages.ts") == ["web/e2e/about.spec.ts"]


def test_aliases_and_a_default_argument_resolve(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/e2e/start.ts": (
            'import {paths} from "@/paths";\n'
            "export async function start(page: any, where = paths.settings()) {\n"
            "  await page.goto(where);\n"
            "}\n"
        ),
        "web/e2e/start.spec.ts": (
            'import {test} from "@playwright/test";\n'
            'import {start} from "./start";\n'
            'test("start", async ({page}) => {\n'
            "  await start(page);\n"
            "});\n"
        ),
    })
    config = {**CONFIG, "aliases": {"@/": "web/src/"}}

    assert _picked(root, "web/src/pages/Profile.tsx", config=config) == [
        "web/e2e/settings.spec.ts", "web/e2e/start.spec.ts"]
    # Without the alias the import names no tracked file, and the selector cannot place a spec.
    answer = _select(root, "web/src/pages/Profile.tsx")
    assert answer["tests"] == ["web/e2e/settings.spec.ts", "web/e2e/start.spec.ts"]
    assert "web/e2e/start.ts:3: a goto destination cannot be resolved; web/e2e/start.spec.ts runs for every change" \
        in answer["reasons"]


def test_an_import_that_names_no_tracked_file_keeps_a_route_open(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/pages/Profile.tsx": (
        'import {generated} from "./generated";\n'
        "export function Profile() {\n"
        "  return <p>{generated}</p>;\n"
        "}\n"
    ), "web/src/pages/Draft.tsx": "export const draft = 1;\n",
       "web/src/lib/generated.ts": "export const generated = 1;\n"})

    # A file no page imports may still be the one the missing import stands for: one of its name.
    answer = _select(root, "web/src/lib/generated.ts")
    assert answer["tests"] == ["web/e2e/settings.spec.ts"]
    assert answer["reasons"] == [
        "web/src/lib/generated.ts: may be loaded where an import is unknown "
        "(web/src/pages/Profile.tsx:1: an import names no tracked file); 1 spec"]
    # Code of another name that no screen loads may be a tool's.
    answer = _select(root, "web/src/pages/Draft.tsx")
    assert answer["whole"]
    assert answer["reasons"] == ["web/src/pages/Draft.tsx: no screen, spec, test or story loads it, and a tool "
                                 "may load it by configuration; name it under whole or ignore"]


def test_an_unreadable_router_gives_whole_with_its_line(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/router.tsx": (
        'import {createBrowserRouter} from "react-router-dom";\n'
        "export const router = createBrowserRouter([\n"
        "  {path: location.hash, element: null},\n"
        "]);\n"
    )})

    answer = _select(root, "web/src/pages/Profile.tsx")
    assert answer["whole"]
    assert answer["reasons"] == ["web/src/router.tsx:3: a route path cannot be read"]


def test_a_spec_side_file_no_spec_imports_gives_whole(tmp_path: Path) -> None:
    # Playwright loads its global setup by configuration, not by an import of any spec.
    root = _app(tmp_path, {"web/e2e/global-setup.ts": "export default async function setup() {}\n"})

    answer = _select(root, "web/e2e/global-setup.ts")
    assert answer["whole"]
    assert answer["reasons"] == ["web/e2e/global-setup.ts: no spec imports it, and the runner may load it "
                                 "by configuration; name it under whole or ignore"]
    # A module the change deletes is loaded by nothing at the head. Without the base, what
    # loaded it cannot be told; another file may have been read by its path.
    answer = _select(root, "web/src/pages/Old.tsx")
    assert answer["whole"]
    assert answer["reasons"] == ["web/src/pages/Old.tsx: deleted, and without a change base what loaded it "
                                 "cannot be told"]
    assert _select(root, "docs/removed.md")["whole"]


def test_dollar_segments_are_parameters(tmp_path: Path) -> None:
    root = _app(tmp_path)
    table = {**{key: value for key, value in CONFIG.items() if key != "router"},
             "routes": {"/results/$id": "web/src/pages/Results.tsx", "/settings": "web/src/pages/Settings.tsx",
                        "/profile": "web/src/pages/Profile.tsx"}}
    (root / "web/src/router.tsx").write_text("export const router = null;\n")

    # No route of this table holds /, so the spec that starts there runs for every change.
    assert _picked(root, "web/src/components/Chart.tsx", config=table) == [
        "web/e2e/helper.spec.ts", "web/e2e/home.spec.ts", "web/e2e/results.spec.ts"]


def test_an_unexpected_reader_error_gives_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _app(tmp_path)

    def broken(*args: object, **kwargs: object) -> None:
        raise KeyError("unexpected")

    monkeypatch.setattr(select_browser.Selector, "reach", broken)
    answer = _select(root, "web/src/pages/Profile.tsx")
    assert answer == {"whole": True, "tests": [], "total": 5,
                      "reasons": ["the selector could not read the sources"]}


def _router(routes: str, options: str = "") -> str:
    return ('import {createBrowserRouter} from "react-router-dom";\n'
            'import {Home} from "./pages/Home";\nimport {Settings} from "./pages/Settings";\n'
            'import {Profile} from "./pages/Profile";\nimport {About} from "./pages/About";\n'
            'import {Advanced} from "./pages/Advanced";\n'
            'const Results = () => import("./pages/Results");\n'
            f"export const router = createBrowserRouter([\n{routes},\n"
            '{path: "/results/:id", lazy: Results}\n'
            f"]{options});\n")


ADVANCED = {"web/src/pages/Advanced.tsx": "export function Advanced() { return <p>advanced</p>; }\n"}


@pytest.mark.parametrize("router, address", [
    # The router's own base, and an address a hash router reads from its fragment.
    (_router('{path: "/", element: <Home />}, {path: "/settings", element: <Settings />},'
             '{path: "/profile", element: <Profile />}, {path: "/about", element: <About />},'
             '{path: "*", element: <About />}', ', {basename: "/app"}'), "/app/settings"),
    (_router('{path: "/", element: <Home />}, {path: "/settings", element: <Settings />},'
             '{path: "/profile", element: <Profile />}, {path: "/about", element: <About />}'), "/#/settings"),
], ids=["basename", "hash"])
def test_a_router_base_and_a_hash_address_reach_their_route(tmp_path: Path, router: str, address: str) -> None:
    root = _app(tmp_path, {**ADVANCED, "web/src/router.tsx": router,
                           "web/e2e/settings.spec.ts": 'import {test} from "@playwright/test";\n'
                           f'test("s", async ({{page}}) => {{ await page.goto("{address}"); }});\n'})

    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


def test_an_address_no_route_or_page_matches_makes_its_spec_run_for_every_change(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/settings.spec.ts": 'import {test} from "@playwright/test";\n'
                           'test("s", async ({page}) => { await page.goto("/nowhere/at/all"); });\n'})

    answer = _select(root, "web/src/pages/Profile.tsx")
    assert answer["tests"] == ["web/e2e/settings.spec.ts"]
    assert "web/e2e/settings.spec.ts: /nowhere/at/all matches no route or page; " \
           "web/e2e/settings.spec.ts runs for every change" in answer["reasons"]


@pytest.mark.parametrize("helper, specifier, config", [
    # A helper kept with the application's sources, and one in a workspace package the
    # selector cannot read.
    ("web/src/testing/e2e.ts", "../src/testing/e2e", CONFIG),
    ("packages/e2e-kit/index.ts", "@example-app/e2e-kit", CONFIG),
], ids=["sources", "package"])
def test_a_spec_whose_navigation_the_selector_cannot_see_runs_for_every_change(
        tmp_path: Path, helper: str, specifier: str, config: dict) -> None:
    root = _app(tmp_path, {
        helper: 'export async function openSettings(page) { await page.goto("/settings"); }\n',
        "web/e2e/settings.spec.ts": 'import {test} from "@playwright/test";\n'
        f'import {{openSettings}} from "{specifier}";\n'
        'test("s", async ({page}) => { await openSettings(page); });\n'})

    assert "web/e2e/settings.spec.ts" in _select(root, "web/src/pages/Settings.tsx", config=config)["tests"]


def test_a_helper_kept_with_the_sources_is_followed(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/src/testing/e2e.ts": 'export async function openSettings(page) { await page.goto("/settings"); }\n',
        "web/e2e/settings.spec.ts": 'import {test} from "@playwright/test";\n'
        'import {openSettings} from "../src/testing/e2e";\n'
        'test("s", async ({page}) => { await page.goto("/about"); await openSettings(page); });\n'})

    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


@pytest.mark.parametrize("link", ['<Link to="advanced">More</Link>', '<Link to="./advanced">More</Link>',
                                  '<Link to="../settings/advanced">More</Link>',
                                  '<Link to={BASE + "/advanced"}>More</Link>'],
                         ids=["bare", "dot", "parent", "composed"])
def test_relative_and_composed_links_reach_their_route(tmp_path: Path, link: str) -> None:
    root = _app(tmp_path, {
        **ADVANCED,
        "web/src/router.tsx": _router(
            '{path: "/", element: <Home />}, {path: "/settings", element: <Settings />},'
            '{path: "/settings/advanced", element: <Advanced />},'
            '{path: "/profile", element: <Profile />}, {path: "/about", element: <About />}'),
        "web/src/pages/Settings.tsx": 'import {Link} from "react-router-dom";\nconst BASE = "/settings";\n'
        f"export function Settings() {{ return {link}; }}\n"})

    assert _picked(root, "web/src/pages/Advanced.tsx") == ["web/e2e/settings.spec.ts"]


def test_the_default_spec_names_cover_every_script_kind(tmp_path: Path) -> None:
    visit = 'describe("s", () => { it("s", () => { cy.visit("/settings"); }); });\n'
    names = ["web/e2e/a.cy.tsx", "web/e2e/b.cy.jsx", "web/e2e/c.spec.jsx", "web/e2e/d.test.jsx",
             "web/e2e/e.spec.mts", "web/e2e/f.test.cjs"]
    root = _app(tmp_path, dict.fromkeys(names, visit))
    answer = _select(root, "web/src/pages/Settings.tsx")
    assert set(names) <= set(answer["tests"])
    assert answer["total"] == len(SPECS) + len(names)


def test_no_spec_gives_whole(tmp_path: Path) -> None:
    root = _app(tmp_path)

    answer = _select(root, "web/src/pages/Settings.tsx", config={**CONFIG, "tests": ["e2e/**/*.spec.ts"]})
    assert answer["whole"] and answer["reasons"] == ["no spec matches the tests globs under specs"]


@pytest.mark.parametrize("use", ['t("results:title")', '<Trans ns="results" i18nKey="title" />',
                                 'useTranslation(["home", "results"])'], ids=["key", "attribute", "list"])
def test_a_namespace_named_in_a_key_or_an_ns_attribute_is_used(tmp_path: Path, use: str) -> None:
    root = _app(tmp_path, {
        "web/src/pages/Settings.tsx": 'import {useTranslation, Trans} from "react-i18next";\n'
        'export function Settings() { const {t} = useTranslation("home"); '
        f"return <p>{{{use}}}</p>; }}\n"})

    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/locales/en/results.json")


def test_a_change_no_spec_loads_says_which_specs_run_anyway(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/pages/Spare.tsx": "export const spare = 1;\n",
                           # Only a unit test imports it: no screen loads it.
                           "web/src/pages/Spare.test.ts": 'import {spare} from "./Spare";\n',
                           "web/e2e/settings.spec.ts": 'import {test} from "@playwright/test";\n'
                           'test("s", async ({page}) => { await page.goto(process.env.START); });\n'})

    answer = _select(root, "web/src/pages/Spare.tsx")
    assert answer["tests"] == ["web/e2e/settings.spec.ts"]
    assert answer["reasons"][0] == ("web/src/pages/Spare.tsx: no route, page or spec loads it, "
                                    "beyond the specs that run for every change; 0 specs")


def test_a_text_file_imported_directly_selects_its_importers(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/e2e/texts.spec.ts": 'import {test} from "@playwright/test";\nimport home from "../src/locales/en/home.json";\n'
        'test("t", async ({page}) => { await page.goto("/about"); console.log(home); });\n',
        "web/src/pages/Settings.tsx": 'import results from "../locales/en/results.json";\n'
        "export function Settings() { return <p>{results.title}</p>; }\n"})

    assert "web/e2e/texts.spec.ts" in _picked(root, "web/src/locales/en/home.json")
    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/locales/en/results.json")


CYPRESS = {"web/e2e/support/commands.ts": 'Cypress.Commands.add("openProfile", () => { cy.visit("/profile"); });\n'
           "export {};\n"}


def test_a_cypress_custom_command_is_followed_and_an_unknown_one_runs_for_every_change(tmp_path: Path) -> None:
    root = _app(tmp_path, {**CYPRESS,
                           "web/e2e/custom.cy.ts": 'it("c", () => { cy.visit("/"); cy.get("a").click(); cy.openProfile(); });\n',
                           "web/e2e/other.cy.ts": 'it("o", () => { cy.visit("/about"); cy.loginAs("someone"); });\n'})
    config = {**CONFIG, "whole": ["web/playwright.config.ts", "web/e2e/support/**"]}

    answer = _select(root, "web/src/pages/Profile.tsx", config=config)
    assert answer["tests"] == ["web/e2e/custom.cy.ts", "web/e2e/other.cy.ts", "web/e2e/settings.spec.ts"]
    assert "web/e2e/other.cy.ts:1: cy.loginAs is a command the selector cannot follow; " \
           "web/e2e/other.cy.ts runs for every change" in answer["reasons"]

    # A package of commands that an alias names is read too.
    (root / "packages/commands/index.ts").parent.mkdir(parents=True)
    (root / "packages/commands/index.ts").write_text(
        'Cypress.Commands.add("loginAs", (name) => { cy.visit("/about"); });\n')
    aliased = {**config, "aliases": {"@example-app/commands": "packages/commands"}}
    assert _select(root, "web/src/pages/Profile.tsx", config=aliased)["tests"] == [
        "web/e2e/custom.cy.ts", "web/e2e/settings.spec.ts"]


def test_a_package_helper_given_the_page_runs_its_spec_for_every_change(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/e2e/kit.spec.ts": 'import {test, expect} from "@playwright/test";\nimport {signIn} from "@example-app/e2e-kit";\n'
        'test("k", async ({page}) => { await page.goto("/about"); await signIn(page); });\n',
        "web/e2e/plain.spec.ts": 'import {test, expect} from "@playwright/test";\nimport {format} from "date-fns";\n'
        'test("p", async ({page}) => { await page.goto("/about"); await expect(page).toHaveTitle(format(1)); });\n'})

    answer = _select(root, "web/src/pages/Profile.tsx")
    assert "web/e2e/kit.spec.ts" in answer["tests"] and "web/e2e/plain.spec.ts" not in answer["tests"]
    assert "web/e2e/kit.spec.ts:3: signIn from a package is given the page; " \
           "web/e2e/kit.spec.ts runs for every change" in answer["reasons"]


def test_a_deleted_file_selects_nothing_only_when_its_importers_changed_too(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/data/menu.json": "{}\n", "web/e2e/fixtures/user.json": "{}\n"})
    for name in ("web/src/data/menu.json", "web/e2e/fixtures/user.json"):
        (root / name).unlink()

    # A page may fetch a data file by its address, and a spec may read one by its path.
    assert _select(root, "web/src/data/menu.json")["whole"]
    assert _select(root, "web/e2e/fixtures/user.json")["whole"]


def test_an_alias_shaped_import_no_alias_names_keeps_its_closure_open(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/components/Menu.tsx": "export function Menu() { return null; }\n",
                           "web/src/pages/Settings.tsx": 'import {Menu} from "@/components/Menu";\n'
                           'import {Other} from "components/Other";\n'
                           "export function Settings() { return <Menu />; }\n"})

    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/components/Menu.tsx")


def test_an_exported_address_no_module_imports_is_a_link(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/pages/Results.tsx": 'export const handle = {back: "/profile"};\n'
                           "export default function Results() { return null; }\n"})

    assert "web/e2e/results.spec.ts" in _picked(root, "web/src/pages/Profile.tsx")


def test_a_large_cyclic_application_is_answered_quickly(tmp_path: Path) -> None:
    routes, components, specs = 60, 600, 63
    extra = {"web/src/router.tsx": 'import {createBrowserRouter} from "react-router-dom";\n'
             + "".join(f'import {{P{i}}} from "./pages/P{i}";\n' for i in range(routes))
             + "export const router = createBrowserRouter([\n"
             + ",\n".join(f'{{path: "/p{i}/:id", element: <P{i} />}}' for i in range(routes)) + "]);\n"}
    for i in range(routes):
        extra[f"web/src/pages/P{i}.tsx"] = "".join(
            f'import {{C{j}}} from "../components/C{j}";\n' for j in range(i * 10, i * 10 + 10)) + \
            f'export function P{i}() {{ return <a href="/p{(i + 1) % routes}/1">n</a>; }}\n'
    for j in range(components):
        extra[f"web/src/components/C{j}.tsx"] = f'import {{C{(j + 1) % components}}} from "./C{(j + 1) % components}";\n' \
            f'export function C{j}() {{ return <a href="/p{j % routes}/x">x</a>; }}\n'
    for s in range(specs):
        extra[f"web/e2e/gen{s}.spec.ts"] = f'import {{test}} from "@playwright/test";\n' \
            f'test("g", async ({{page}}) => {{ await page.goto("/p{s % routes}/{s}"); }});\n'
    root = _app(tmp_path, extra)
    started = time.monotonic()

    answer = _select(root, *(f"web/src/components/C{j}.tsx" for j in range(0, components, 60)))
    assert time.monotonic() - started < 10
    assert not answer["whole"]


_ADMIN = {
    "web/src/admin/routes.tsx": 'import {Users} from "./Users";\n'
                                'export const adminRoutes = [{path: "users", element: <Users />}];\n',
    "web/src/admin/Users.tsx": "export function Users() { return <p>u</p>; }\n",
    "web/src/pages/NotFound.tsx": "export function NotFound() { return <p>404</p>; }\n",
    "web/e2e/admin.spec.ts": 'import {test} from "@playwright/test";\n'
                             'test("a", async ({page}) => { await page.goto("/app/admin/users"); });\n',
}


@pytest.mark.parametrize("router", [
    # Children the router does not hold inline.
    'import {createBrowserRouter} from "react-router-dom";\nimport {Home} from "./pages/Home";\n'
    'import {NotFound} from "./pages/NotFound";\nimport {adminRoutes} from "./admin/routes";\n'
    'export const router = createBrowserRouter([{path: "/", element: <Home />},\n'
    '  {path: "/app/admin", children: adminRoutes}, {path: "*", element: <NotFound />}]);\n',
    # A base the router names by a constant.
    'import {createBrowserRouter} from "react-router-dom";\nimport {Home} from "./pages/Home";\n'
    'import {NotFound} from "./pages/NotFound";\nimport {Users} from "./admin/Users";\nconst BASE = "/app";\n'
    'export const router = createBrowserRouter([{path: "/", element: <Home />},\n'
    '  {path: "/admin/users", element: <Users />}, {path: "*", element: <NotFound />}], {basename: BASE});\n',
], ids=["unread-children", "constant-basename"])
def test_an_address_only_a_catch_all_or_a_parent_route_matches_still_runs_its_spec(
    tmp_path: Path, router: str
) -> None:
    files = {**_ADMIN, "web/src/router.tsx": router}
    if "admin/routes" not in router:
        # Left beside the sources, a module no screen loads is one a tool may load.
        del files["web/src/admin/routes.tsx"]
    root = _app(tmp_path, files)

    answer = _select(root, "web/src/admin/Users.tsx")
    assert "web/e2e/admin.spec.ts" in answer["tests"], answer
    if "admin/routes" in router:
        # The route that holds the unread children renders the address under its own.
        assert "web/src/admin/Users.tsx: held by route /app/admin; 1 spec" in answer["reasons"]
    else:
        assert "web/e2e/admin.spec.ts: /app/admin/users matches only a catch-all route; " \
               "web/e2e/admin.spec.ts runs for every change" in answer["reasons"]


def test_a_route_entry_a_shell_module_imports_is_in_the_shell(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/src/components/Gauge.tsx": "export function Gauge() { return <meter />; }\n",
        "web/src/pages/Settings.tsx": 'import {Gauge} from "../components/Gauge";\n'
                                      "export function SettingsBadge() { return <Gauge />; }\n"
                                      "export function Settings() { return null; }\n",
        "web/src/NavBar.tsx": 'import {SettingsBadge} from "./pages/Settings";\n'
                              "export function NavBar() { return <nav><SettingsBadge /></nav>; }\n",
    })

    assert _picked(root, "web/src/components/Gauge.tsx") == APPLICATION
    assert _picked(root, "web/src/pages/Settings.tsx") == APPLICATION


@pytest.mark.parametrize("use", ['<Trans i18nKey="ok" />', 'i18n.t("ok")'])
def test_a_text_use_that_names_no_namespace_uses_the_default_one(tmp_path: Path, use: str) -> None:
    config = {**CONFIG, "texts": {**CONFIG["texts"], "default": "common"}}
    root = _app(tmp_path, {
        "web/src/locales/en/common.json": "{}\n",
        "web/src/pages/Profile.tsx": 'import {Trans} from "react-i18next";\nimport i18n from "../i18n";\n'
                                     f"export function Profile() {{ return <p>{{{use}}}</p>; }}\n",
    })

    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/locales/en/common.json", config=config)


def test_a_worker_loaded_by_its_url_is_an_import(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/src/worker.ts": "self.onmessage = () => {};\n",
        "web/src/pages/About.tsx": 'const worker = new Worker(new URL("../worker.ts", import.meta.url), '
                                   '{type: "module"});\nexport function About() { return null; }\n',
    })

    assert _select(root, "web/src/worker.ts")["reasons"][0].startswith("web/src/worker.ts: held by route /about")


def test_code_no_module_imports_gives_whole_unless_it_is_a_test(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/setupProxy.js": "module.exports = function proxy(app) {};\n",
                           "web/src/components/Button.stories.tsx": 'import {Button} from "./Button";\n'
                           "export const Basic = () => <Button />;\n"})

    answer = _select(root, "web/src/setupProxy.js")
    assert answer["whole"]
    assert answer["reasons"] == ["web/src/setupProxy.js: no screen, spec, test or story loads it, and a tool "
                                 "may load it by configuration; name it under whole or ignore"]
    assert _picked(root, "web/src/components/Button.stories.tsx") == []
    assert _picked(root, "web/src/components/Unused.test.ts") == []


def test_a_deleted_module_a_glob_import_loaded_selects_the_importer_s_specs(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/src/widgets/A.tsx": "export const a = 1;\n",
        "web/src/pages/About.tsx": 'const widgets = import.meta.glob("../widgets/*.tsx", {eager: true});\n'
                                   "export function About() { return null; }\n",
    })
    (root / "web/src/widgets/A.tsx").unlink()

    assert set(_picked(root, "web/src/widgets/A.tsx")) == set(APPLICATION)


def test_a_workspace_package_under_the_sources_is_followed(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/src/ui/package.json": '{"name": "@example/ui"}\n',
        "web/src/ui/Badge.tsx": "export function Badge() { return null; }\n",
        "web/src/pages/About.tsx": 'import {Badge} from "@example/ui/Badge";\n'
                                   "export function About() { return <Badge />; }\n",
    })

    assert _select(root, "web/src/ui/Badge.tsx")["reasons"][0].startswith("web/src/ui/Badge.tsx: held by route /about")


def test_a_glob_of_many_double_stars_is_answered_quickly(tmp_path: Path) -> None:
    deep = "web/src/" + "/".join(f"d{level}" for level in range(25)) + "/y.tsx"
    root = _app(tmp_path, {
        deep: "export const x = 1;\n",
        "web/src/pages/About.tsx": f'const all = import.meta.glob("../{"**/" * 14}x.tsx");\n'
                                   "export function About() { return null; }\n",
    })
    started = time.monotonic()

    _select(root, deep)
    assert time.monotonic() - started < 10


def test_a_stylesheet_s_imports_and_urls_are_followed(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/src/theme.css": "body { color: black; }\n",
        "web/src/bg.png": "png\n",
        "web/src/pages/settings.css": '@import "../theme.css";\n.form { background: url("../bg.png"); }\n',
        "web/src/pages/Profile.tsx": 'import "./settings.css";\nexport function Profile() { return null; }\n',
    })

    assert _picked(root, "web/src/theme.css") == ["web/e2e/settings.spec.ts"]
    assert _picked(root, "web/src/bg.png") == ["web/e2e/settings.spec.ts"]


@pytest.mark.parametrize("load", ['import.meta.glob<{default: unknown}>("../widgets/*.tsx")',
                                  'import.meta.globEager("../widgets/*.tsx")',
                                  'import.meta.glob("/src/widgets/*.tsx")'],
                         ids=["typed", "eager", "root-absolute"])
def test_every_form_of_a_glob_import_is_followed(tmp_path: Path, load: str) -> None:
    root = _app(tmp_path, {
        "web/src/widgets/A.tsx": "export const a = 1;\n",
        "web/src/pages/Profile.tsx": f"const widgets = {load};\nexport function Profile() {{ return null; }}\n",
    })

    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/widgets/A.tsx")


def test_a_link_inside_an_html_string_is_a_reference(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/pages/About.tsx": (
        "export function About() {\n"
        "  const box = document.createElement(\"div\");\n"
        "  box.innerHTML = `<a class=\"x\" href=\"/profile\">Profile</a>`;\n"
        "  return null;\n}\n")})

    assert _picked(root, "web/src/pages/Profile.tsx") == APPLICATION


def test_a_guard_declared_in_the_router_is_read_for_its_redirect(tmp_path: Path) -> None:
    router = (APP / "web/src/router.tsx").read_text().replace(
        '{path: "/about", element: <About />}', '{path: "/about", element: <About />, loader: guard}')
    router = router.replace("export const router", 'function guard() {\n  throw redirect("/profile");\n}\n\n'
                            "export const router")

    root = _app(tmp_path, {"web/src/router.tsx": router})

    assert _picked(root, "web/src/pages/Profile.tsx") == APPLICATION


@pytest.mark.parametrize(("address", "link"), [("/en?/profile", "/profile"), ("/docs/[[...slug]]", "/docs")])
def test_optional_segments_match_a_link_without_them(tmp_path: Path, address: str, link: str) -> None:
    table = {key: value for key, value in CONFIG.items() if key != "router"}
    table["routes"] = {"/": "web/src/pages/Home.tsx", "/settings": "web/src/pages/Settings.tsx",
                       address: "web/src/pages/Profile.tsx"}
    root = _app(tmp_path, {"web/src/pages/Settings.tsx": f'export function Settings() {{ return <a href="{link}" />; }}\n'})

    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/pages/Profile.tsx", config=table)


def test_a_namespace_given_after_a_null_language_is_read(tmp_path: Path) -> None:
    config = {**CONFIG, "texts": {**CONFIG["texts"], "calls": ["useTranslation", "getFixedT"]}}
    root = _app(tmp_path, {"web/src/pages/Profile.tsx": 'import i18n from "../i18n";\n'
                           'const t = i18n.getFixedT(null, "results");\n'
                           'export function Profile() { return <p>{t("title")}</p>; }\n'})

    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/locales/en/results.json", config=config)


@pytest.mark.parametrize(("name", "source"), [
    ("web/e2e/support/e2e.ts", 'beforeEach(() => {\n  cy.visit("/profile");\n});\n'),
    ("web/e2e/auth.setup.ts", 'import {test as setup} from "@playwright/test";\n'
                              'setup("sign in", async ({page}) => {\n  await page.goto("/profile");\n});\n'),
], ids=["cypress-support", "playwright-setup"])
def test_navigation_in_a_file_no_spec_imports_counts_for_every_spec(tmp_path: Path, name: str, source: str) -> None:
    root = _app(tmp_path, {name: source})

    assert _picked(root, "web/src/pages/Profile.tsx") == SPECS


def test_a_standalone_page_s_links_into_the_application_are_followed(tmp_path: Path) -> None:
    page = (APP / "web/design/buttons.html").read_text().replace(
        '<div id="buttons"></div>', '<div id="buttons"></div>\n    <a href="/profile">Profile</a>')
    root = _app(tmp_path, {"web/design/buttons.html": page})

    assert "web/e2e/design.spec.ts" in _picked(root, "web/src/pages/Profile.tsx")


@pytest.mark.parametrize("name", ["web/e2e/a\n--update-snapshots.spec.ts", "web/e2e/a\\\\b.spec.ts"])
def test_a_path_that_cannot_be_passed_to_a_runner_gives_whole(tmp_path: Path, name: str) -> None:
    root = _app(tmp_path)
    files = _files(root) | {name}

    answer = select_browser.select(root, CONFIG, {"web/src/pages/Profile.tsx"}, files=files)
    assert answer["whole"]
    assert answer["reasons"] == [f"a path cannot be represented safely in the selection: {ascii(name)}"]
    answer = select_browser.select(root, CONFIG, {"--update-snapshots"}, files=_files(root) | {"--update-snapshots"})
    assert answer["whole"]
    assert answer["reasons"] == ["a path cannot be represented safely in the selection: '--update-snapshots'"]


def test_an_unprintable_name_no_runner_is_given_leaves_the_selection_narrow(tmp_path: Path) -> None:
    # A screenshot's name holds a narrow no-break space; it is never a spec nor changed.
    root = _app(tmp_path)
    files = _files(root) | {"docs/Screenshot at 10.00.00\u202fAM.png", "--update-snapshots"}

    answer = select_browser.select(root, CONFIG, {"web/src/pages/Profile.tsx"}, files=files)
    assert answer == {"whole": False, "tests": ["web/e2e/settings.spec.ts"], "total": 5,
                      "reasons": ["web/src/pages/Profile.tsx: held by route /profile; 1 spec"]}


def test_a_large_module_of_top_level_functions_is_read_in_linear_time(tmp_path: Path) -> None:
    chunk = 'function f{0}(a, b) {{ return a ? a + b : `x${{a}}`; }}\nvar o{0} = {{k: [1, {{z: "/p"}}]}};\n'
    root = _app(tmp_path, {"web/src/vendor.js": "".join(chunk.format(at) for at in range(5000)),
                           "web/src/pages/About.tsx": 'import "../vendor";\nexport function About() { return null; }\n'})
    started = time.monotonic()

    assert _picked(root, "web/src/vendor.js") == APPLICATION
    assert time.monotonic() - started < 8


def _git(root: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "Tester", "GIT_AUTHOR_EMAIL": "tester@example.com",
           "GIT_COMMITTER_NAME": "Tester", "GIT_COMMITTER_EMAIL": "tester@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


def _committed(root: Path) -> str:
    _git(root, "init", "--quiet", "--initial-branch=main")
    _git(root, "add", ".")
    _git(root, "commit", "--quiet", "-m", "base")
    return _git(root, "rev-parse", "HEAD")


def test_a_deleted_module_selects_nothing_when_a_changed_file_loaded_it(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/src/pages/Old.tsx": "export function Old() { return null; }\n",
        "web/src/pages/About.tsx": 'import {Old} from "./Old";\nexport function About() { return <Old />; }\n',
        "web/e2e/old-helpers.ts": "export const old = 1;\n",
        "web/e2e/home.spec.ts": 'import {test} from "@playwright/test";\nimport {old} from "./old-helpers";\n'
                                'test("h", async ({page}) => { await page.goto("/"); });\n',
        "web/e2e/auth.setup.ts": 'import {test} from "@playwright/test";\n'
                                 'test("s", async ({page}) => { await page.goto("/"); });\n',
        "web/src/setupProxy.js": "module.exports = function proxy(app) {};\n",
    })
    base = _committed(root)
    for name in ("web/src/pages/Old.tsx", "web/e2e/old-helpers.ts", "web/e2e/auth.setup.ts", "web/src/setupProxy.js"):
        (root / name).unlink()
    (root / "web/src/pages/About.tsx").write_text("export function About() { return null; }\n")
    (root / "web/e2e/home.spec.ts").write_text('import {test} from "@playwright/test";\n'
                                              'test("h", async ({page}) => { await page.goto("/"); });\n')

    answer = _select(root, "web/src/pages/Old.tsx", "web/src/pages/About.tsx", "web/e2e/old-helpers.ts",
                     "web/e2e/home.spec.ts", base=base)
    assert not answer["whole"], answer
    assert "web/src/pages/Old.tsx: deleted, and loaded by web/src/pages/About.tsx, which changed too; 0 specs" \
        in answer["reasons"]
    # A tree replayed outside its repository (the backtest's) names the repository to look in.
    replayed = tmp_path / "replayed"
    shutil.copytree(root, replayed, ignore=shutil.ignore_patterns(".git"))
    answer = select_browser.select(replayed, CONFIG, {"web/src/pages/Old.tsx", "web/src/pages/About.tsx"},
                                   files=_files(replayed), history=(root, base))
    assert "web/src/pages/Old.tsx: deleted, and loaded by web/src/pages/About.tsx, which changed too; 0 specs" \
        in answer["reasons"]
    # A file a runner or a tool loaded by its configuration: nothing that changed imported it.
    for name in ("web/e2e/auth.setup.ts", "web/src/setupProxy.js"):
        answer = _select(root, name, base=base)
        assert answer["whole"]
        assert answer["reasons"] == [f"{name}: deleted, and no changed file loaded it: a runner or a tool may "
                                     "have loaded it by its configuration"]


def test_a_shell_module_that_renders_two_route_entries_holds_them(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/NavBar.tsx": 'import {Profile} from "./pages/Profile";\n'
                           'import {About} from "./pages/About";\n'
                           "export function NavBar() { return <nav><Profile /><About /></nav>; }\n"})

    assert _picked(root, "web/src/pages/Profile.tsx") == APPLICATION


def test_a_glob_of_many_stars_is_answered_quickly(tmp_path: Path) -> None:
    name = "web/src/pages/" + "a" * 60 + ".ts"
    root = _app(tmp_path, {name: "export const a = 1;\n",
                           "web/src/pages/About.tsx": f'const all = import.meta.glob("./{"*a" * 14}*b.ts");\n'
                           "export function About() { return null; }\n"})
    started = time.monotonic()

    _select(root, name)
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("sheet", ["a{background:url(" * 20000, "/*a" * 20000], ids=["url", "comment"])
def test_a_stylesheet_that_never_closes_is_read_quickly(tmp_path: Path, sheet: str) -> None:
    root = _app(tmp_path, {"web/src/pages/profile.css": sheet,
                           "web/src/pages/Profile.tsx": 'import "./profile.css";\nexport function Profile() { return null; }\n'})
    started = time.monotonic()

    _select(root, "web/src/pages/profile.css")
    assert time.monotonic() - started < 3


@pytest.mark.parametrize("use", ['@use "../styles/variables";', '@import "../styles/variables";',
                                 '@use "../styles/mixins";'])
def test_a_sass_import_without_an_extension_or_of_a_partial_is_followed(tmp_path: Path, use: str) -> None:
    root = _app(tmp_path, {"web/src/styles/variables.scss": "$a: 1;\n", "web/src/styles/_mixins.scss": "$b: 1;\n",
                           "web/src/pages/profile.scss": use + "\n",
                           "web/src/pages/Profile.tsx": 'import "./profile.scss";\nexport function Profile() { return null; }\n'})
    changed = "web/src/styles/_mixins.scss" if "mixins" in use else "web/src/styles/variables.scss"

    assert "web/e2e/settings.spec.ts" in _select(root, changed)["tests"] or _select(root, changed)["whole"]
    assert not _select(root, changed)["whole"]


def test_an_unresolved_relative_stylesheet_link_keeps_its_closure_open(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/pages/profile.css": '@import "./missing-theme";\n',
                           "web/src/pages/Profile.tsx": 'import "./profile.css";\nexport function Profile() { return null; }\n'})

    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/components/Chart.tsx")


@pytest.mark.parametrize("markup", ['"<a href=/profile>Profile</a>"', '`<a class="${style}" href="/profile">x</a>`',
                                    '`<a href="/profile/${id}">x</a>`'], ids=["unquoted", "after-a-part", "with-a-part"])
def test_markup_links_unquoted_or_around_template_parts_are_references(tmp_path: Path, markup: str) -> None:
    router = (APP / "web/src/router.tsx").read_text().replace('{path: "/profile", element: <Profile />}',
                                                             '{path: "/profile/:id?", element: <Profile />}')
    root = _app(tmp_path, {"web/src/router.tsx": router, "web/src/pages/About.tsx": (
        'const style = "s";\nconst id = "1";\n'
        f"export function About() {{ document.body.innerHTML = {markup}; return null; }}\n")})

    assert _picked(root, "web/src/pages/Profile.tsx") == APPLICATION


@pytest.mark.parametrize("use", ['i18n.getFixedT("en", "results")("title")',
                                 't("title")'])
def test_a_namespace_after_a_language_and_a_bare_imported_t_are_read(tmp_path: Path, use: str) -> None:
    config = {**CONFIG, "texts": {**CONFIG["texts"], "calls": ["useTranslation", "getFixedT"],
                                  "default": "results"}}
    root = _app(tmp_path, {"web/src/pages/Profile.tsx": 'import i18n, {t} from "i18next";\n'
                           f"export function Profile() {{ return <p>{{{use}}}</p>; }}\n"})

    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/locales/en/results.json", config=config)


def test_code_only_tool_loaded_code_imports_gives_whole(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/setupProxy.js": 'module.exports = require("./proxy/rules");\n',
                           "web/src/proxy/rules.js": "module.exports = [];\n"})

    answer = _select(root, "web/src/proxy/rules.js")
    assert answer["whole"]
    assert answer["reasons"] == ["web/src/proxy/rules.js: loaded by web/src/setupProxy.js, which a tool may load "
                                 "by configuration; name it under whole or ignore"]


def test_an_optional_segment_before_a_splat_is_a_catch_all(tmp_path: Path) -> None:
    router = (APP / "web/src/router.tsx").read_text().replace(
        '{path: "/about", element: <About />}', '{path: "/about", element: <About />},\n  {path: "/:lang?/*", element: <About />}')
    root = _app(tmp_path, {**_ADMIN, "web/src/router.tsx": router})

    # /app/admin/users matches only `/:lang?/*`, which matches every address.
    assert "web/e2e/admin.spec.ts" in _picked(root, "web/src/pages/Profile.tsx")


def test_a_file_global_setup_imports_runs_the_whole_suite(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/playwright.config.ts": 'import {baseURL} from "./e2e/env";\nexport default {use: {baseURL}};\n',
        "web/e2e/env.ts": 'export const baseURL = "/";\n',
        "web/e2e/home.spec.ts": 'import {test} from "@playwright/test";\nimport {baseURL} from "./env";\n'
                                'test("h", async ({page}) => { await page.goto(baseURL); });\n'})

    answer = _select(root, "web/e2e/env.ts")
    assert answer["whole"]
    assert answer["reasons"] == ["web/e2e/env.ts: loaded by the global setup of the browser suite "
                                 "(web/playwright.config.ts)"]


def test_a_file_the_set_up_code_imports_selects_every_spec(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/e2e/support/e2e.ts": 'import {resetDb} from "./db";\nbeforeEach(() => { resetDb(); });\n',
        "web/e2e/support/db.ts": "export function resetDb() { return 1; }\n",
        "web/e2e/home.spec.ts": 'import {test} from "@playwright/test";\nimport {resetDb} from "./support/db";\n'
                                'test("h", async ({page}) => { await page.goto("/"); });\n'})

    assert _picked(root, "web/e2e/support/db.ts") == SPECS
    assert _select(root, "web/e2e/support/e2e.ts")["whole"]


def test_a_route_element_rendered_through_two_local_components_is_held(tmp_path: Path) -> None:
    router = (APP / "web/src/router.tsx").read_text().replace(
        "export const router", "const Inner = () => <Settings />;\n"
        "const Account = () => <div><Profile /><Inner /></div>;\n\nexport const router").replace(
        '{path: "/about", element: <About />}', '{path: "/about", element: <About />},\n  {path: "/account", element: <Account />}')
    root = _app(tmp_path, {"web/src/router.tsx": router,
                           "web/e2e/account.spec.ts": 'import {test} from "@playwright/test";\n'
                           'test("a", async ({page}) => { await page.goto("/account"); });\n'})

    assert "web/e2e/account.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


@pytest.mark.parametrize("sheet", [
    '.form { composes: base from "../styles/base.module.css"; }\n',
    '@import "../styles/reset.css", "../styles/base.module.css";\n',
    '@import (reference) "../styles/base.module.css";\n',
], ids=["composes", "list", "less-options"])
def test_every_stylesheet_load_is_followed(tmp_path: Path, sheet: str) -> None:
    root = _app(tmp_path, {"web/src/styles/base.module.css": ".base { color: red; }\n",
                           "web/src/styles/reset.css": "a { color: red; }\n",
                           "web/src/pages/profile.css": sheet,
                           "web/src/pages/Home.tsx": (APP / "web/src/pages/Home.tsx").read_text().replace(
                               'import {Link}', 'import "../styles/base.module.css";\nimport {Link}'),
                           "web/src/pages/Profile.tsx": 'import "./profile.css";\nexport function Profile() { return null; }\n'})

    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/styles/base.module.css")


def test_a_deleted_module_is_placed_only_by_a_changed_import_of_it(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/global-setup.ts": "export default async function setup() {}\n",
                           "docs/testing.md": "The set-up is `e2e/global-setup.ts`.\n",
                           "web/src/pages/a.ts": "export const a = 1;\n"})
    base = _committed(root)
    (root / "web/e2e/global-setup.ts").unlink()
    (root / "web/src/pages/a.ts").unlink()
    (root / "docs/testing.md").write_text("No set-up now; a page.\n")
    config = {**CONFIG, "ignore": ["docs/**"]}

    for name in ("web/e2e/global-setup.ts", "web/src/pages/a.ts"):
        answer = _select(root, name, "docs/testing.md", config=config, base=base)
        assert answer["whole"], answer


def test_code_a_tool_configuration_loads_runs_the_whole_suite_even_with_a_unit_test(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/vite.config.ts": 'import {proxy} from "./src/dev/proxy";\nexport default {proxy};\n',
                           "web/src/dev/proxy.ts": "export const proxy = {};\n",
                           "web/src/dev/proxy.test.ts": 'import {proxy} from "./proxy";\n'})

    answer = _select(root, "web/src/dev/proxy.ts")
    assert answer["whole"]
    assert answer["reasons"] == ["web/src/dev/proxy.ts: loaded by web/vite.config.ts, which a tool may load by "
                                 "configuration; name it under whole or ignore"]


def test_a_bare_import_no_package_json_lists_is_unknown(tmp_path: Path) -> None:
    settings = (APP / "web/src/pages/Settings.tsx").read_text().replace(
        'import {Link}', 'import {Button} from "@app/components/Button";\nimport {Link}')
    root = _app(tmp_path, {"web/package.json": json.dumps({"name": "example-app", "dependencies": {
        "react": "1", "react-dom": "1", "react-router-dom": "1", "react-i18next": "1", "i18next": "1"},
        "devDependencies": {"@playwright/test": "1", "vitest": "1"}}), "web/src/pages/Settings.tsx": settings})

    assert "web/e2e/settings.spec.ts" in _picked(root, "web/src/components/Button.tsx")
    # A listed package is not read.
    assert _picked(root, "web/src/pages/Profile.tsx") == ["web/e2e/settings.spec.ts"]


@pytest.mark.parametrize("link", ['const go = useNavigate();\n  go("profile");',
                                  'return <Link to={{pathname: "profile"}}>x</Link>;'],
                         ids=["navigate-alias", "pathname"])
def test_a_relative_link_through_a_navigate_alias_or_a_pathname_is_followed(tmp_path: Path, link: str) -> None:
    router = (APP / "web/src/router.tsx").read_text().replace('{path: "/about", element: <About />}',
                                                             '{path: "/about", element: <About />, children: '
                                                             '[{path: "profile", element: <Profile />}]}')
    root = _app(tmp_path, {"web/src/router.tsx": router,
                           "web/src/pages/About.tsx": 'import {Link, useNavigate} from "react-router-dom";\n'
                           f"export function About() {{\n  {link}\n  return null;\n}}\n"})

    assert _picked(root, "web/src/pages/Profile.tsx") == APPLICATION


@pytest.mark.parametrize("case", ["holes", "relative", "optional"])
def test_hostile_addresses_are_answered_quickly(tmp_path: Path, case: str) -> None:
    extra = {}
    if case == "holes":
        extra["web/e2e/home.spec.ts"] = ('import {test} from "@playwright/test";\nconst v = process.argv[0];\n'
                                         'test("h", async ({page}) => { await page.goto(`/' + "${v}x" * 14
                                         + '${v}y`); });\n')
        extra["web/src/router.tsx"] = (APP / "web/src/router.tsx").read_text().replace(
            '{path: "/about"', '{path: "/' + "x" * 40 + '", element: <About />},\n  {path: "/about"')
    elif case == "relative":
        extra["web/src/pages/About.tsx"] = f'const far = "{"../" * 40000}!";\nexport function About() {{ return far; }}\n'
    else:
        extra["web/src/router.tsx"] = (APP / "web/src/router.tsx").read_text().replace(
            '{path: "/about"', '{path: "/' + "/".join(f":p{n}?" for n in range(26)) + '/end", element: <About />},\n'
            '  {path: "/about"')
        extra["web/e2e/home.spec.ts"] = ('import {test} from "@playwright/test";\n'
                                         'test("h", async ({page}) => { await page.goto("/' + "a/" * 14 + 'b"); });\n')
    root = _app(tmp_path, extra)
    started = time.monotonic()

    _select(root, "web/src/pages/Profile.tsx")
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("router", [
    # The router is the application's component, with a bar of links beside its routes.
    'import {BrowserRouter, Link, Route, Routes} from "react-router-dom";\nimport {Home} from "./pages/Home";\n'
    'import {Settings} from "./pages/Settings";\nimport {Profile} from "./pages/Profile";\nimport {About} from "./pages/About";\n'
    'function Bar() {\n  return <nav><Link to="/settings">Settings</Link></nav>;\n}\n'
    'export const router = <BrowserRouter><Bar /><Routes><Route path="/" element={<Home />} />'
    '<Route path="/settings" element={<Settings />} /><Route path="/profile" element={<Profile />} />'
    '<Route path="/about" element={<About />} /></Routes></BrowserRouter>;\n',
    # A layout the router declares itself.
    'import {createBrowserRouter, Link, Outlet} from "react-router-dom";\nimport {Home} from "./pages/Home";\n'
    'import {Settings} from "./pages/Settings";\nimport {Profile} from "./pages/Profile";\nimport {About} from "./pages/About";\n'
    'function Root() {\n  return <div><nav><Link to="/settings">Settings</Link></nav><Outlet /></div>;\n}\n'
    'export const router = createBrowserRouter([{path: "/", element: <Root />, children: [\n'
    '  {index: true, element: <Home />}, {path: "settings", element: <Settings />},\n'
    '  {path: "profile", element: <Profile />}, {path: "about", element: <About />}]}]);\n',
], ids=["bar-beside-routes", "layout"])
def test_links_of_components_the_router_file_declares_are_followed(tmp_path: Path, router: str) -> None:
    root = _app(tmp_path, {"web/src/router.tsx": router})

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


@pytest.mark.parametrize("link", ["`profile/${id}`", "`./${id}`", "`${base}profile`"],
                         ids=["relative", "dot", "glued-hole"])
def test_a_relative_template_link_is_followed(tmp_path: Path, link: str) -> None:
    router = (APP / "web/src/router.tsx").read_text().replace('{path: "/about", element: <About />}',
                                                             '{path: "/about", element: <About />, children: '
                                                             '[{path: "profile/:id?", element: <Profile />}]}')
    if "./" in link:
        router = router.replace('{path: "profile/:id?"', '{path: ":id"')
    root = _app(tmp_path, {"web/src/router.tsx": router,
                           "web/src/pages/About.tsx": 'import {Link} from "react-router-dom";\n'
                           'const id = "1";\nconst base = "";\n'
                           f"export function About() {{\n  return <Link to={{{link}}}>x</Link>;\n}}\n"})

    assert _picked(root, "web/src/pages/Profile.tsx") == APPLICATION


@pytest.mark.parametrize("code", [
    'let start = "/";\ntest.beforeAll(() => { start = "/settings"; });\n'
    'test("h", async ({page}) => { await page.goto(start); });\n',
    'const urls = ["/"];\nurls.push("/settings");\n'
    'test("h", async ({page}) => { for (const url of urls) await page.goto(url); });\n',
    'const config = {start: "/"};\nconfig.start = "/settings";\n'
    'test("h", async ({page}) => { await page.goto(config.start); });\n',
], ids=["reassigned", "pushed", "member-written"])
def test_a_spec_value_written_after_its_declaration_is_not_resolved(tmp_path: Path, code: str) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": 'import {test} from "@playwright/test";\n' + code})

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Profile.tsx")


def test_a_namespace_another_namespace_nests_or_falls_back_to_selects_its_users(tmp_path: Path) -> None:
    config = {**CONFIG, "texts": {**CONFIG["texts"], "default": "common"}}
    nested = _app(tmp_path / "nested", {"web/src/locales/en/common.json": '{"app": "Example"}\n',
                                        "web/src/locales/en/home.json": '{"title": "Welcome to $t(common:app)"}\n'})
    fallback = _app(tmp_path / "fallback", {
        "web/src/locales/en/common.json": '{"ok": "OK"}\n',
        "web/src/i18n.ts": (APP / "web/src/i18n.ts").read_text().replace(
            "i18n.init({", 'i18n.init({fallbackNS: "common", ')})

    for root in (nested, fallback):
        assert "web/e2e/home.spec.ts" in _picked(root, "web/src/locales/en/common.json", config=config)


def test_an_overwritten_visit_makes_every_spec_run_for_every_change(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/support/commands.ts": 'Cypress.Commands.overwrite("visit", (visit, url) => '
                                                          'visit("/app" + url));\n'})

    answer = _select(root, "web/src/pages/Profile.tsx")
    assert answer["tests"] == SPECS
    assert any("cy.visit is overwritten" in reason for reason in answer["reasons"])


def test_a_link_into_child_routes_kept_in_another_module_reaches_their_parent_route(tmp_path: Path) -> None:
    router = (APP / "web/src/router.tsx").read_text()
    router = router.replace('import {About} from "./pages/About";',
                            'import {About} from "./pages/About";\nimport {Dash} from "./pages/Dash";\n'
                            'import {dashboardRoutes} from "./dashboard/routes";')
    router = router.replace('{path: "/about", element: <About />},',
                            '{path: "/about", element: <About />},\n'
                            '  {path: "/dashboard", element: <Dash />, children: dashboardRoutes},')
    root = _app(tmp_path, {
        "web/src/router.tsx": router,
        "web/src/pages/Dash.tsx": 'import {Outlet} from "react-router-dom";\nexport function Dash() { return <Outlet />; }\n',
        "web/src/dashboard/routes.tsx": 'import {Stats} from "./Stats";\n'
                                        'export const dashboardRoutes = [{path: "stats", element: <Stats />}];\n',
        "web/src/dashboard/Stats.tsx": "export function Stats() { return <p>stats</p>; }\n",
        # Every screen's bar links to /about, and About links into the dashboard's children.
        "web/src/pages/About.tsx": 'import {Link} from "react-router-dom";\n'
                                   'export function About() {\n  return <Link to="/dashboard/stats">Stats</Link>;\n}\n',
    })
    assert '{path: "/dashboard"' in router

    assert _picked(root, "web/src/dashboard/Stats.tsx") == APPLICATION


@pytest.mark.parametrize("extra", [
    {"web/src/paths.ts": 'const base = {settings: () => "/settings"};\n\nexport const paths = {\n  ...base,\n'
                         '  home: () => "/",\n  results: (id: string) => `/results/${id}`,\n};\n',
     "web/src/pages/About.tsx": 'import {Link} from "react-router-dom";\nimport {paths} from "../paths";\n'
                                'export function About() {\n  return <Link to={paths.settings()}>Settings</Link>;\n}\n'},
    {"web/src/menu.ts": 'const common = [{to: "/settings"}];\nexport const menu = [...common, {to: "/about"}];\n',
     "web/src/pages/About.tsx": 'import {Link} from "react-router-dom";\nimport {menu} from "../menu";\n'
                                'export function About() {\n'
                                '  return <>{menu.map((item) => <Link to={item.to}>x</Link>)}</>;\n}\n'},
], ids=["object", "array"])
def test_a_spread_into_a_path_object_or_menu_keeps_its_links(tmp_path: Path, extra: dict[str, str]) -> None:
    root = _app(tmp_path, extra)

    assert _picked(root, "web/src/pages/Settings.tsx") == APPLICATION


def test_a_namespace_used_behind_an_unknown_import_selects_the_open_closures(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/src/pages/About.tsx": 'import {Widget} from "@/widgets/Widget";\n'
                                   'export function About() {\n  return <Widget />;\n}\n',
        "web/src/widgets/Widget.tsx": 'import {useTranslation} from "react-i18next";\nexport function Widget() {\n'
                                      '  const {t} = useTranslation("widget");\n  return <p>{t("hello")}</p>;\n}\n',
        "web/src/locales/en/widget.json": '{"hello": "Hello"}\n',
    })

    assert _picked(root, "web/src/widgets/Widget.tsx") == APPLICATION
    assert _picked(root, "web/src/locales/en/widget.json") == APPLICATION


def test_a_link_written_as_a_hash_address_reaches_its_route(tmp_path: Path) -> None:
    router = (APP / "web/src/router.tsx").read_text().replace("createBrowserRouter", "createHashRouter")
    root = _app(tmp_path, {
        "web/src/router.tsx": router,
        "web/src/pages/About.tsx": 'export function About() {\n  return <a href="#/settings">Settings</a>;\n}\n',
    })
    assert "createHashRouter" in router

    assert _picked(root, "web/src/pages/Settings.tsx") == APPLICATION


def test_a_large_constant_object_is_read_in_linear_time(tmp_path: Path) -> None:
    entries = "".join(f'  c{index}: "Country number {index}",\n' for index in range(4000))
    root = _app(tmp_path, {
        "web/src/countries.ts": "export const countries = {\n" + entries + "};\n",
        "web/src/pages/About.tsx": 'import {countries} from "../countries";\n'
                                   'export function About() {\n  return <p>{countries.c1}</p>;\n}\n',
    })

    started = time.monotonic()
    _select(root, "web/src/pages/Profile.tsx")
    assert time.monotonic() - started < 5


_ROOT_PAGE = {"web/login.html": '<!doctype html><html><body><script type="module" src="./design/buttons.tsx">'
                                "</script></body></html>\n"}


@pytest.mark.parametrize(("start", "changed"), [("/", "web/src/pages/Home.tsx"),
                                                ("/settings", "web/src/pages/Settings.tsx")])
def test_a_start_after_an_unknown_origin_is_matched_against_the_routes_beside_a_root_page(
    tmp_path: Path, start: str, changed: str
) -> None:
    config = {**CONFIG, "pages": {**CONFIG["pages"], "/login.html": "web/login.html"}}
    root = _app(tmp_path, {**_ROOT_PAGE, "web/e2e/base.spec.ts": 'import {test} from "@playwright/test";\n'
                           'test("b", async ({page, baseURL}) => { await page.goto(`${baseURL}' + start + '`); });\n'})

    assert "web/e2e/base.spec.ts" in _picked(root, changed, config=config)


_KIT = 'import {test} from "@playwright/test";\nimport {signIn} from "@example/e2e-kit";\n'


@pytest.mark.parametrize("code", [
    'test("k", async ({page}) => { await signIn({page, user: "admin"}); await page.goto("/about"); });\n',
    'class P { constructor(readonly page) {} async open() { await signIn(this.page); await this.page.goto("/about"); } }\n'
    'test("k", async ({page}) => { await new P(page).open(); });\n',
], ids=["in-an-object", "this-page"])
def test_a_package_function_given_the_page_anyhow_makes_the_spec_run_for_every_change(tmp_path: Path, code: str) -> None:
    root = _app(tmp_path, {"web/e2e/kit.spec.ts": _KIT + code})

    answer = _select(root, "web/src/pages/Settings.tsx")
    assert "web/e2e/kit.spec.ts" in answer["tests"], answer
    assert any("signIn from a package is given the page" in reason for reason in answer["reasons"])


def test_a_package_function_given_what_the_page_holds_does_not_navigate(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/kit.spec.ts": _KIT.replace("signIn", "format") +
                           'test("k", async ({page}) => { format(page.url()); await page.goto("/about"); });\n'})

    assert "web/e2e/kit.spec.ts" not in _picked(root, "web/src/pages/Settings.tsx")


def test_a_link_written_with_the_router_basename_is_followed(tmp_path: Path) -> None:
    router = (APP / "web/src/router.tsx").read_text().replace("\n]);", '\n], {basename: "/app"});')
    root = _app(tmp_path, {
        "web/src/router.tsx": router,
        "web/src/pages/Home.tsx": 'export function Home() { return <a href="/app/settings">Settings</a>; }\n',
        "web/e2e/home.spec.ts": 'import {test} from "@playwright/test";\n'
                                'test("h", async ({page}) => { await page.goto("/app/"); });\n',
    })
    assert "basename" in router

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


_OPEN = {"web/src/pages/Profile.tsx": 'import {x} from "@/missing";\nexport function Profile() { return <p>{x}</p>; }\n'}


@pytest.mark.parametrize("extra", [{"web/src/setupProxy.js": 'module.exports = (app) => app.use("/api", () => {});\n'},
                                   {}], ids=["tool-loaded", "deleted-without-a-base"])
def test_a_whole_answer_stands_beside_an_open_closure(tmp_path: Path, extra: dict[str, str]) -> None:
    assert _select(_app(tmp_path / "plain", extra), "web/src/setupProxy.js")["whole"]

    answer = _select(_app(tmp_path / "open", {**extra, **_OPEN}), "web/src/setupProxy.js")
    assert answer["whole"], answer


def test_a_custom_command_chained_on_a_subject_is_followed(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/e2e/support/commands.ts": 'Cypress.Commands.add("openSettings", {prevSubject: "optional"}, () => '
                                       '{ cy.visit("/settings"); });\n',
        "web/e2e/probe.cy.ts": 'describe("p", () => { it("x", () => { cy.visit("/about"); '
                               'cy.get("body").openSettings(); }); });\n',
    })

    answer = _select(root, "web/src/pages/Settings.tsx")
    assert "web/e2e/probe.cy.ts" in answer["tests"], answer
    assert "web/e2e/probe.cy.ts" not in _select(root, "web/src/pages/Results.tsx")["tests"]


def test_the_docs_do_not_offer_a_command_form_that_drops_whole() -> None:
    docs = (Path(__file__).resolve().parents[2] / "docs/browser-selection.md").read_text()

    assert '"field": "tests"' not in docs


def test_links_in_an_imported_json_file_are_followed(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/src/nav.json": '[{"label": "Home", "to": "/"}, {"label": "Settings", "to": "/settings"}]\n',
        "web/src/pages/About.tsx": 'import {Link} from "react-router-dom";\nimport nav from "../nav.json";\n'
                                   'export function About() {\n'
                                   '  return <>{nav.map((item) => <Link to={item.to}>{item.label}</Link>)}</>;\n}\n',
    })

    # Every screen's bar links to /about, whose menu, kept in JSON, links to /settings.
    assert _picked(root, "web/src/pages/Settings.tsx") == APPLICATION


def _server_script(path: Path, marker: Path | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        + (f"open({str(marker)!r}, 'w').close()\n" if marker else "")
        + "print(json.dumps({'whole': False, 'tests': ['web/e2e/results.spec.ts'], 'total': 5, 'reasons': []}))\n")
    path.chmod(0o755)


def test_the_server_command_is_the_main_checkout_s_never_the_change_s(tmp_path: Path) -> None:
    root = _app(tmp_path)
    config = {**CONFIG, "ignore": ["tools/**"],
              "server": {"paths": ["server/**"], "command": "tools/server-specs"}}
    (root / "shipline.json").write_text(json.dumps({"repository": "example-org/example-app", "browser": config}))
    (root / "server").mkdir()
    (root / "server/handler.go").write_text("package server\n")
    _server_script(root / "tools/server-specs", None)
    base = _committed(root)
    worktree = tmp_path / "change"
    _git(root, "worktree", "add", "--quiet", str(worktree), "-b", "change")
    # The change edits the server command to do something else, and the command is ignored.
    marker = tmp_path / "ran-the-change-s-command"
    _server_script(worktree / "tools/server-specs", marker)
    (worktree / "server/handler.go").write_text("package server\n\nvar x = 1\n")

    env = {**os.environ}
    env.pop("SHIPLINE_CONFIG", None)
    env.pop("SHIPLINE_REPO", None)
    done = subprocess.run([sys.executable, str(SCRIPTS / "select_browser.py"), base], cwd=worktree, env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert not marker.exists()
    assert json.loads(done.stdout)["tests"] == ["web/e2e/results.spec.ts"]


def test_the_namespaces_an_init_loads_are_no_use_and_a_fallback_is_its_own_namespace(tmp_path: Path) -> None:
    config = {**CONFIG, "texts": {**CONFIG["texts"], "default": "common"}}
    root = _app(tmp_path, {
        "web/src/locales/en/common.json": '{"ok": "OK"}\n',
        "web/src/i18n.ts": (APP / "web/src/i18n.ts").read_text().replace(
            "i18n.init({", 'i18n.init({ns: ["home", "results", "common"], defaultNS: "common", '
                           'fallbackNS: "common", ')})

    assert _picked(root, "web/src/locales/en/home.json", config=config) == ["web/e2e/home.spec.ts"]
    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/locales/en/common.json", config=config)


def test_many_changed_text_files_read_each_module_s_namespaces_once(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    extra = {f"web/src/locales/{language}/home.json": "{}\n" for language in ("de", "fr", "es", "it")}
    root = _app(tmp_path, extra)
    calls: list[str] = []
    namespaces = select_browser.Project._read_namespaces

    def counted(self, path: str):
        calls.append(path)
        return namespaces(self, path)

    monkeypatch.setattr(select_browser.Project, "_read_namespaces", counted)
    assert _picked(root, *extra, "web/src/locales/en/home.json") == ["web/e2e/home.spec.ts"]
    assert len(calls) == len(set(calls))


def test_a_deleted_or_renamed_spec_selects_nothing_of_its_own(tmp_path: Path) -> None:
    root = _app(tmp_path)
    base = _committed(root)
    _git(root, "mv", "web/e2e/settings.spec.ts", "web/e2e/preferences.spec.ts")
    (root / "web/e2e/home.spec.ts").unlink()

    answer = _select(root, "web/e2e/settings.spec.ts", "web/e2e/preferences.spec.ts", "web/e2e/home.spec.ts",
                     base=base)
    assert answer == {"whole": False, "tests": ["web/e2e/preferences.spec.ts"], "total": 4, "reasons": [
        "web/e2e/home.spec.ts: a deleted spec; 0 specs",
        "web/e2e/preferences.spec.ts: a spec; 1 spec",
        "web/e2e/settings.spec.ts: a deleted spec; 0 specs",
    ]}


def test_a_file_held_by_a_route_no_spec_reaches_says_so(tmp_path: Path) -> None:
    router = (APP / "web/src/router.tsx").read_text().replace(
        '{path: "/about", element: <About />},', '{path: "/about", element: <About />},\n'
        '  {path: "/admin", element: <Admin />},').replace(
        'import {About} from "./pages/About";', 'import {About} from "./pages/About";\n'
        'import {Admin} from "./pages/Admin";')
    root = _app(tmp_path, {"web/src/router.tsx": router,
                           "web/src/pages/Admin.tsx": "export function Admin() { return null; }\n"})

    answer = _select(root, "web/src/pages/Admin.tsx")
    assert answer["reasons"] == ["web/src/pages/Admin.tsx: held by route /admin, which no spec reaches; 0 specs"]


@pytest.mark.parametrize("link", [
    'const {pathname} = useLocation();\n  return <Link to={`${pathname}/edit`}>edit</Link>;',
    'const match = useRouteMatch();\n  return <Link to={`${match.url}/edit`}>edit</Link>;',
    'const navigate = useNavigate();\n  const location = useLocation();\n'
    '  return <button onClick={() => navigate(location.pathname + "/edit")}>edit</button>;',
], ids=["pathname", "match-url", "navigate"])
def test_a_link_under_an_unknown_path_reaches_routes_of_any_depth(tmp_path: Path, link: str) -> None:
    router = (APP / "web/src/router.tsx").read_text().replace(
        '{path: "/about", element: <About />},', '{path: "/about", element: <About />},\n'
        '  {path: "/projects/:id", element: <Project />},\n  {path: "/projects/:id/edit", element: <Edit />},').replace(
        'import {About} from "./pages/About";', 'import {About} from "./pages/About";\n'
        'import {Project} from "./pages/Project";\nimport {Edit} from "./pages/Edit";')
    root = _app(tmp_path, {
        "web/src/router.tsx": router,
        "web/src/pages/Project.tsx": 'import {Link, useLocation, useNavigate, useRouteMatch} from "react-router-dom";\n'
                                     f'export function Project() {{\n  {link}\n}}\n',
        "web/src/pages/Edit.tsx": "export function Edit() { return null; }\n",
        "web/e2e/project.spec.ts": 'import {test} from "@playwright/test";\n'
                                   'test("p", async ({page}) => { await page.goto("/projects/1"); });\n',
    })

    assert "web/e2e/project.spec.ts" in _picked(root, "web/src/pages/Edit.tsx")


def test_a_fallback_namespace_named_outside_the_sources_is_read(tmp_path: Path) -> None:
    config = {**CONFIG, "texts": {**CONFIG["texts"], "default": "common"}}
    root = _app(tmp_path, {
        "web/src/locales/en/common.json": '{"save": "Save"}\n',
        "web/i18n.config.js": 'module.exports = {fallbackNS: "common"};\n',
        "web/src/i18n.ts": 'import i18n from "i18next";\nimport config from "../i18n.config.js";\n'
                           'import home from "./locales/en/home.json";\nimport results from "./locales/en/results.json";\n'
                           'i18n.init({...config, resources: {en: {home, results}}});\nexport default i18n;\n',
    })

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/locales/en/common.json", config=config)


def test_many_deleted_modules_are_looked_up_at_the_base_in_one_pass(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    modules = {f"web/src/widgets/W{at}.tsx": f"export function W{at}() {{ return null; }}\n" for at in range(30)}
    imports = "".join(f'import {{W{at}}} from "../widgets/W{at}";\n' for at in range(30))
    root = _app(tmp_path, {**modules, "web/src/pages/About.tsx": imports + "export function About() { return null; }\n"})
    base = _committed(root)
    for name in modules:
        (root / name).unlink()
    (root / "web/src/pages/About.tsx").write_text("export function About() { return null; }\n")
    reads = []
    run = subprocess.run

    def counted(command, *args, **kwargs):
        if command[:2] == ["git", "cat-file"] or "grep" in command:
            reads.append(command)
        return run(command, *args, **kwargs)

    monkeypatch.setattr(select_browser.subprocess, "run", counted)
    answer = _select(root, *modules, "web/src/pages/About.tsx", base=base)
    assert not answer["whole"], answer
    assert "web/src/widgets/W7.tsx: deleted, and loaded by web/src/pages/About.tsx, which changed too; 0 specs" \
        in answer["reasons"]
    assert len(reads) == 1


def test_many_changed_text_files_scan_the_modules_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    extra = {f"web/src/locales/{language}/{name}.json": "{}\n" for language in ("de", "fr", "es", "it")
             for name in ("home", "results")}
    root = _app(tmp_path, extra)
    scans = []
    dependencies = select_browser.Project.dependencies

    def counted(self, path: str):
        scans.append(path)
        return dependencies(self, path)

    picked_before = _picked(root, *extra)
    monkeypatch.setattr(select_browser.Project, "dependencies", counted)
    assert _picked(root, *extra) == picked_before
    once = len(scans)
    scans.clear()
    assert _picked(root, *list(extra)[:1]) == ["web/e2e/home.spec.ts"]
    # Eight changed text files cost what one does.
    assert once <= len(scans)


@pytest.mark.parametrize("call", [
    'page["goto"]("/settings")', "page?.['goto']('/settings')", 'cy["visit"]("/settings")',
    'page.goto?.("/settings")', 'page["goto"]?.("/settings")', 'helpers["visit"](page, "/settings")',
    'helpers.visit?.(page, "/settings")', 'helpers?.["visit"]?.(page, "/settings")',
])
def test_a_goto_by_bracket_access_or_an_optional_call_is_a_start(tmp_path: Path, call: str) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {test} from "@playwright/test";\n'
        'import * as helpers from "./helpers";\n\n'
        'test("home, then settings", async ({page}) => {\n'
        '  await page.goto("/");\n'
        f"  await {call};\n"
        "});\n")})

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


def test_a_server_file_the_application_may_load_by_an_unknown_import_keeps_those_specs(tmp_path: Path) -> None:
    # A server path that is also under the sources is answered as an application file too: a
    # screen with a computed import may load it, whatever the command says.
    root = _app(tmp_path, {
        "shared/types.ts": "export const kinds = 1;\n",
        "web/src/pages/Settings.tsx": (
            "export async function load(name: string) { return import(name); }\n"
            'export function Component() { return <a href="/profile">x</a>; }\n'),
    })
    command = tmp_path / "server-specs"
    command.write_text("#!/bin/sh\necho '{\"whole\": false, \"tests\": []}'\n")
    command.chmod(0o755)
    config = {**CONFIG, "sources": [*CONFIG["sources"], "shared"]}
    expected = _select(root, "shared/types.ts", config=config)["tests"]
    assert "web/e2e/settings.spec.ts" in expected

    config["server"] = {"paths": ["shared/**"], "command": str(command)}
    answer = _select(root, "shared/types.ts", config=config, base="base-commit")
    assert not answer["whole"], answer
    assert answer["tests"] == expected

    # Outside the sources too: `~/shared/types` names no alias, so the results screen's closure
    # is open and may load it.
    config = {**CONFIG, "server": {"paths": ["shared/**"], "command": str(command)}}
    (root / "web/src/pages/Settings.tsx").write_text('export function Component() { return <a href="/profile">x</a>; }\n')
    (root / "web/src/pages/Results.tsx").write_text(
        'import {kinds} from "~/shared/types";\nexport function Component() { return <p>{kinds}</p>; }\n')
    answer = _select(root, "shared/types.ts", config=config, base="base-commit")
    assert not answer["whole"] and "web/e2e/results.spec.ts" in answer["tests"], answer


def test_server_code_under_the_sources_that_no_screen_loads_is_the_command_s_alone(tmp_path: Path) -> None:
    # `server.paths` says what the server command answers for: code beside the screens that no
    # screen loads (API handlers) is no cause for the whole suite, as other unloaded code is.
    root = _app(tmp_path, {"web/src/api/handler.ts": "export const handle = 1;\n",
                           "web/src/api/schema.sql": "select 1;\n"})
    command = tmp_path / "server-specs"
    command.write_text("#!/bin/sh\necho '{\"whole\": false, \"tests\": [\"web/e2e/settings.spec.ts\"]}'\n")
    command.chmod(0o755)
    assert _select(root, "web/src/api/handler.ts")["whole"]

    config = {**CONFIG, "server": {"paths": ["web/src/api/**"], "command": str(command)}}
    for path in ("web/src/api/handler.ts", "web/src/api/schema.sql"):
        answer = _select(root, path, config=config, base="base-commit")
        assert answer == {"whole": False, "tests": ["web/e2e/settings.spec.ts"], "total": 5,
                          "reasons": [f"{path}: server change, by the server command; 1 spec"]}


@pytest.mark.parametrize("call", [
    'cy.mystery?.()', 'cy["mystery"]()', 'cy?.["mystery"]?.()',
    'cy.openSettings?.()', 'cy["openSettings"]()', 'cy.get("body").openSettings?.()', 'cy.get("body")["openSettings"]()',
    'cy[name]()', "cy[`visit`]('/settings')",
])
def test_a_cypress_command_in_any_call_form_is_followed_or_runs_for_every_change(tmp_path: Path, call: str) -> None:
    root = _app(tmp_path, {
        "web/e2e/support/commands.ts": 'Cypress.Commands.add("openSettings", () => { cy.visit("/settings"); });\n',
        "web/e2e/probe.cy.ts": f'const name = String(Date.now());\nit("p", () => {{ cy.visit("/about"); {call}; }});\n'})
    config = {**CONFIG, "whole": ["web/playwright.config.ts", "web/e2e/support/**"]}

    assert "web/e2e/probe.cy.ts" in _select(root, "web/src/pages/Settings.tsx", config=config)["tests"]


@pytest.mark.parametrize("call", [
    "go?.(page)", "lib.go?.(page)", 'lib["go"](page)', 'lib?.["go"]?.(page)', "lib[name](page)",
    'page[name]("/settings")', 'page[`goto`]("/settings")', 'helpers[`visit`](page, "/settings")',
    'helpers[name](page, "/settings")', 'page[name]?.("/settings")',
])
def test_a_page_package_or_helper_call_in_any_form_is_followed_or_runs_for_every_change(tmp_path: Path,
                                                                                       call: str) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {test} from "@playwright/test";\n'
        'import {go} from "@example-app/e2e-kit";\n'
        'import * as lib from "@example-app/e2e-kit";\n'
        'import * as helpers from "./helpers";\n\n'
        'const name = String(Date.now());\n'
        'test("home, then more", async ({page}) => {\n'
        '  await page.goto("/");\n'
        f"  await {call};\n"
        "});\n")})

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


def test_a_computed_member_of_a_plain_object_is_no_navigation(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {expect, test} from "@playwright/test";\n\n'
        'const checks = {title: (value: string) => value.length};\n'
        'test("home", async ({page}) => {\n'
        '  await page.goto("/");\n'
        '  const key = "title";\n'
        '  expect(checks[key]("x")).toBe(1);\n'
        "});\n")})

    assert "web/e2e/home.spec.ts" not in _picked(root, "web/src/pages/Settings.tsx")


@pytest.mark.parametrize("call", [
    'page.goto.call(page, "/settings")', 'page.goto.apply(page, ["/settings"])',
    'page.goto.bind(page)("/settings")', '(0, page.goto)("/settings")', 'page!["goto"]("/settings")',
    'page!?.["goto"]("/settings")', 'page![name]("/settings")',
    'page.evaluate(() => { window.location.href = "/settings"; })',
    'page.evaluate(() => { location.assign("/settings"); })',
    'page.evaluate(() => { document.location = "/settings"; })',
    'page.evaluate(() => { history.pushState({}, "", "/settings"); })',
])
def test_a_navigation_by_value_by_a_non_null_key_or_by_a_location_runs_for_every_change(tmp_path: Path,
                                                                                         call: str) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {test} from "@playwright/test";\n\n'
        'const name = String(Date.now());\n'
        'test("home, then more", async ({page}) => {\n'
        '  await page.goto("/");\n'
        f"  await {call};\n"
        "});\n")})

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


@pytest.mark.parametrize("call", [
    'cy.window().then((w) => { w.location.href = "/settings"; })',
    'cy.window().then((w) => w.location.replace("/settings"))',
    'cy.window().its("history").invoke("pushState", {}, "", "/settings")',
])
def test_a_cypress_location_set_runs_for_every_change(tmp_path: Path, call: str) -> None:
    root = _app(tmp_path, {"web/e2e/probe.cy.ts": f'it("p", () => {{ cy.visit("/about"); {call}; }});\n'})
    answer = _select(root, "web/src/pages/Settings.tsx")

    assert answer["whole"] or "web/e2e/probe.cy.ts" in answer["tests"], answer


def test_a_computed_call_on_a_page_object_s_page_runs_for_every_change(tmp_path: Path) -> None:
    root = _app(tmp_path, {
        "web/e2e/settings-page.ts": ('export class SettingsPage {\n  constructor(private page: any) {}\n'
                                     '  async run(how: string, url: string) { await this.page[how](url); }\n}\n'),
        "web/e2e/home.spec.ts": (
            'import {test} from "@playwright/test";\n'
            'import {SettingsPage} from "./settings-page";\n\n'
            'test("home, then more", async ({page}) => {\n'
            '  await page.goto("/");\n'
            '  await new SettingsPage(page).run("goto", "/settings");\n'
            "});\n")})

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


@pytest.mark.parametrize("call", [
    'cy.location("pathname").should("eq", "/about")', 'cy.url().should("include", "/about")',
    'cy.window().its("location.pathname").should("eq", "/about")',
])
def test_reading_the_location_is_no_navigation(tmp_path: Path, call: str) -> None:
    root = _app(tmp_path, {"web/e2e/probe.cy.ts": f'it("p", () => {{ cy.visit("/about"); {call}; }});\n'})
    answer = _select(root, "web/src/pages/Settings.tsx")

    assert not answer["whole"] and "web/e2e/probe.cy.ts" not in answer["tests"], answer


@pytest.mark.parametrize("call", [
    'const {goto} = page;\n  await goto("/settings")', 'run(page, "goto", "/settings")',
    'page.evaluate("window.location.href = \'/settings\'")',
    'page.evaluate(() => { window["location"].href = "/settings"; })',
    'page.evaluate(() => { const where = window.location; where.href = "/settings"; })',
    'page.evaluate(() => { location.href ||= "/settings"; })',
    'page.evaluate(() => { (location as any).href = "/settings"; })',
    'page.evaluate(() => { window.open("/settings", "_self"); })',
    'page.evaluate(() => { (window as any).navigation.navigate("/settings"); })',
])
def test_a_navigation_by_destructuring_a_parameter_code_text_or_a_location_alias_runs_for_every_change(
        tmp_path: Path, call: str) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {test} from "@playwright/test";\n\n'
        'async function run(p: any, how: string, url: string) { await p[how](url); }\n'
        'test("home, then more", async ({page}) => {\n'
        '  await page.goto("/");\n'
        f"  await {call};\n"
        "});\n")})

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


@pytest.mark.parametrize("call", [
    'cy.window().its("location").invoke("assign", "/settings")',
    'cy.window().its("location").invoke("replace", "/settings")',
    'cy.window().its("location").then((where) => { where.href = "/settings"; })',
    'cy.window().invoke("eval", "location.href = \'/settings\'")',
])
def test_a_cypress_location_set_by_a_command_or_an_alias_runs_for_every_change(tmp_path: Path, call: str) -> None:
    root = _app(tmp_path, {"web/e2e/probe.cy.ts": f'it("p", () => {{ cy.visit("/about"); {call}; }});\n'})
    answer = _select(root, "web/src/pages/Settings.tsx")

    assert answer["whole"] or "web/e2e/probe.cy.ts" in answer["tests"], answer


@pytest.mark.parametrize("line", [
    'expect(typeof page.goto).toBe("function");', 'let location = "x";\n  location = "y";',
    'expect(["pushState"]).toContain("pushState");', 'const push = history.pushState;',
    'const keep = {location: "x"};', 'const options: GotoOptions = {timeout: 1};',
])
def test_a_type_a_spy_or_a_local_location_is_no_navigation(tmp_path: Path, line: str) -> None:
    root = _app(tmp_path, {
        "web/e2e/nav.ts": ('import type {Page} from "@playwright/test";\n'
                           'export type GotoOptions = Parameters<Page["goto"]>[1];\n'
                           'export interface Driver { go: Page["goto"]; }\n'
                           'export async function open(page: Page, url: string) { await page.goto(url); }\n'),
        "web/e2e/home.spec.ts": (
            'import {expect, test} from "@playwright/test";\n'
            'import {open, type GotoOptions} from "./nav";\n\n'
            'test("home", async ({page}) => {\n'
            '  await open(page, "/");\n'
            f"  {line}\n"
            "});\n")})

    assert "web/e2e/home.spec.ts" not in _picked(root, "web/src/pages/Settings.tsx")


def test_a_cypress_spy_on_a_history_push_is_no_navigation(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/probe.cy.ts": (
        'it("p", () => {\n  cy.visit("/about");\n'
        '  cy.window().then((w) => { cy.spy(w.history, "pushState").as("push"); });\n'
        '  cy.get("@push").should("not.have.been.called");\n});\n')})
    answer = _select(root, "web/src/pages/Settings.tsx")

    assert not answer["whole"] and "web/e2e/probe.cy.ts" not in answer["tests"], answer


def test_a_computed_call_on_a_local_name_for_the_page_runs_for_every_change(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {test} from "@playwright/test";\n\n'
        'test("home, then more", async ({page}) => {\n'
        '  await page.goto("/");\n'
        '  const p = page;\n'
        '  const how = String(Date.now());\n'
        '  await p[how]("/settings");\n'
        "});\n")})

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


@pytest.mark.parametrize("line", [
    'await page.goto("/?location=home");', 'expect(page.url()).toContain("location=home");',
    'const s = "location.replace(";', 'const url = new URL(page.url());\n  url.pathname = "/";',
    'const url = new URL(page.url());\n  url.search = "?a=1";\n  url.hash = "#x";',
    'const filters = {search: ""};\n  filters.search = "abc";',
    'const user = {location: "a"};\n  user.location = "c";',
    'const addr = {location: "a b"};\n  addr.location.replace(" ", "");',
])
def test_a_query_word_a_url_object_or_test_data_is_no_navigation(tmp_path: Path, line: str) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {expect, test} from "@playwright/test";\n\n'
        'test("home", async ({page}) => {\n'
        '  await page.goto("/");\n'
        f"  {line}\n"
        "});\n")})

    assert "web/e2e/home.spec.ts" not in _picked(root, "web/src/pages/Settings.tsx")


def test_a_cypress_text_replace_is_no_navigation(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/probe.cy.ts": (
        'it("p", () => {\n  cy.visit("/about");\n'
        '  cy.get("h1").invoke("text").invoke("replace", /\\s+/g, " ").should("eq", "About");\n});\n')})
    answer = _select(root, "web/src/pages/Settings.tsx")

    assert not answer["whole"] and "web/e2e/probe.cy.ts" not in answer["tests"], answer


@pytest.mark.parametrize("call", [
    'page.evaluate(() => { const l = window.location; l.replace("/settings"); })',
    'page.evaluate(() => { open("/settings", "_self"); })',
    'page.evaluate("open(\'/settings\', \'_self\')")',
    'page.addInitScript("history.pushState({}, \'\', \'/settings\')")',
    'page.evaluate((w) => { w.location = "/settings"; }, null)',
])
def test_a_location_alias_call_or_a_bare_open_runs_for_every_change(tmp_path: Path, call: str) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {test} from "@playwright/test";\n\n'
        'test("home, then more", async ({page}) => {\n'
        '  await page.goto("/");\n'
        f"  await {call};\n"
        "});\n")})

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


def test_a_cypress_window_open_in_the_same_tab_runs_for_every_change(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/probe.cy.ts": (
        'it("p", () => { cy.visit("/about"); cy.window().invoke("open", "/settings", "_self"); });\n')})
    answer = _select(root, "web/src/pages/Settings.tsx")

    assert answer["whole"] or "web/e2e/probe.cy.ts" in answer["tests"], answer


@pytest.mark.parametrize("call", [
    'page.evaluate((w) => { w["location"]["href"] = "/settings"; }, null)',
    'page.evaluate(() => { window["location"] = "/settings"; })',
])
def test_a_location_set_by_keys_runs_for_every_change(tmp_path: Path, call: str) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {test} from "@playwright/test";\n\n'
        'test("home, then more", async ({page}) => {\n'
        '  await page.goto("/");\n'
        f"  await {call};\n"
        "});\n")})

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


@pytest.mark.parametrize("call", [
    "page.evaluate(`location.href = '/settings'`)",
    "page.evaluate(`const to = ${JSON.stringify(\"x\")}; location.href = '/settings'`)",
])
def test_a_location_set_in_template_code_text_runs_for_every_change(tmp_path: Path, call: str) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {test} from "@playwright/test";\n\n'
        'test("home, then more", async ({page}) => {\n'
        '  await page.goto("/");\n'
        f"  await {call};\n"
        "});\n")})

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


@pytest.mark.parametrize("call", [
    'page.addInitScript({content: "location.href = \'/settings\'"})',
    'page.evaluate(code)',
    'page.evaluate(() => { const l = window.location; l.pathname = "/settings"; })',
    'page.evaluate(() => { window.location["pathname"] = "/settings"; })',
    'page.evaluate("const l = window.location; l.pathname = \'/settings\'")',
])
def test_code_text_held_apart_or_a_part_of_a_location_alias_runs_for_every_change(tmp_path: Path,
                                                                                   call: str) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {test} from "@playwright/test";\n\n'
        'const code = "location.href = \'/settings\'";\n'
        'test("home, then more", async ({page}) => {\n'
        '  await page.goto("/");\n'
        f"  await {call};\n"
        "});\n")})

    assert "web/e2e/home.spec.ts" in _picked(root, "web/src/pages/Settings.tsx")


def test_a_local_name_for_a_data_location_is_no_navigation(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {test} from "@playwright/test";\n\n'
        'const where = "location=home";\n'
        'test("home", async ({page}) => {\n'
        '  await page.goto("/");\n'
        '  const data = {location: "a b"};\n'
        '  const city = data.location;\n'
        '  city.replace(" ", "-");\n'
        "});\n")})

    assert "web/e2e/home.spec.ts" not in _picked(root, "web/src/pages/Settings.tsx")


def test_a_spec_of_many_strings_is_read_in_linear_time(tmp_path: Path) -> None:
    rows = ",\n".join(f'  "row {number}"' for number in range(40_000))
    root = _app(tmp_path, {"web/e2e/home.spec.ts": (
        'import {test} from "@playwright/test";\n\n'
        f"const rows = [\n{rows}\n];\n"
        'test("home", async ({page}) => {\n'
        '  await page.goto("/");\n'
        '  await page.evaluate(() => rows.length);\n'
        "});\n")})
    started = time.monotonic()

    assert "web/e2e/home.spec.ts" not in _picked(root, "web/src/pages/Settings.tsx")
    assert time.monotonic() - started < 20
