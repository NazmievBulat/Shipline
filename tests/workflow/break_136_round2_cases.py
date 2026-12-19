"""Second-round breaking cases for `shipline select browser` (pull request 136), by the breaker.

Each case adds a spec to the fixture app that starts on `/` (which cannot reach `/settings`) and
also reaches `/settings` by one more call form; a change to the settings screen must select that
spec, or give `whole`. Leaving it out is an unsafe skip. Run them alone:
`python -m pytest tests/workflow/break_136_round2_cases.py`.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from break_136_browser_cases import CONFIG, _app, _git, _repo, _select, _server_command  # noqa: E402

SPEC = "web/e2e/extra.spec.ts"
SETTINGS = "web/src/pages/Settings.tsx"

HEAD = 'import {test} from "@playwright/test";\n'


def _picked(answer: dict, spec: str = SPEC) -> bool:
    return answer["whole"] or spec in answer["tests"]


def _run(tmp_path: Path, files: dict[str, str]) -> dict:
    root = _app(tmp_path, files)
    return _select(root, SETTINGS)


def test_control_a_spec_on_home_only_is_not_selected_for_settings(tmp_path: Path) -> None:
    # Without the extra call, the spec starting on `/` does not reach /settings: the cases below
    # mean something.
    answer = _run(tmp_path, {SPEC: HEAD + 'test("x", async ({page}) => {\n  await page.goto("/");\n});\n'})
    assert SPEC not in answer["tests"] and not answer["whole"], answer


FORMS = {
    "plain": 'await page.goto("/settings");',
    "optional_call": 'await page.goto?.("/settings");',
    "bracket": 'await page["goto"]("/settings");',
    "optional_bracket": 'await page?.["goto"]?.("/settings");',
    "template_key": 'await page[`goto`]("/settings");',
    "computed_key": 'const how = "goto";\n  await page[how]("/settings");',
    "call_method": 'await page.goto.call(page, "/settings");',
    "apply_method": 'await page.goto.apply(page, ["/settings"]);',
    "bound": 'const go = page.goto.bind(page);\n  await go("/settings");',
    "non_null_bracket": 'await page!["goto"]("/settings");',
    "non_null_dot": 'await page!.goto("/settings");',
    "cast_bracket": 'await (page as any)["goto"]("/settings");',
    "comma_call": 'await (0, page.goto)("/settings");',
    "location_in_page": 'await page.evaluate(() => { window.location.href = "/settings"; });',
    "url_object": 'await page.goto(new URL("/settings", "http://localhost").toString());',
}


@pytest.mark.parametrize("form", sorted(FORMS))
def test_a_second_navigation_in_any_call_form_reaches_settings(tmp_path: Path, form: str) -> None:
    text = HEAD + ('test("x", async ({page}) => {\n  await page.goto("/");\n  await page.click("body");\n  '
                   + FORMS[form] + '\n});\n')
    answer = _run(tmp_path, {SPEC: text})
    assert _picked(answer), (form, answer)


NAV = "web/e2e/nav.ts"
HELPER_FORMS = {
    "object_dot": ('export const nav = {\n  open(page: any, url: string) { return page.goto(url); },\n};\n',
                   'import {nav} from "./nav";\n', 'await nav.open(page, "/settings");'),
    "object_bracket": ('export const nav = {\n  open(page: any, url: string) { return page.goto(url); },\n};\n',
                       'import {nav} from "./nav";\n', 'await nav["open"](page, "/settings");'),
    "object_optional_bracket": (
        'export const nav = {\n  open(page: any, url: string) { return page.goto(url); },\n};\n',
        'import {nav} from "./nav";\n', 'await nav?.["open"]?.(page, "/settings");'),
    "namespace_bracket": ('export function open(page: any, url: string) { return page.goto(url); }\n',
                          'import * as nav from "./nav";\n', 'await nav["open"](page, "/settings");'),
    "namespace_computed": ('export function open(page: any, url: string) { return page.goto(url); }\n',
                           'import * as nav from "./nav";\n', 'const k = "open";\n  await nav[k](page, "/settings");'),
    "default_object": ('export default {\n  open(page: any, url: string) { return page.goto(url); },\n};\n',
                       'import nav from "./nav";\n', 'await nav.open(page, "/settings");'),
    "default_object_bracket": ('export default {\n  open(page: any, url: string) { return page.goto(url); },\n};\n',
                               'import nav from "./nav";\n', 'await nav["open"](page, "/settings");'),
    "class_page_object": ('export class SettingsPage {\n  constructor(private page: any) {}\n'
                          '  async open() { await this.page.goto("/settings"); }\n}\n',
                          'import {SettingsPage} from "./nav";\n', 'await new SettingsPage(page).open();'),
    "class_page_object_bracket": ('export class SettingsPage {\n  constructor(private page: any) {}\n'
                                  '  async open() { await this.page["goto"]("/settings"); }\n}\n',
                                  'import {SettingsPage} from "./nav";\n',
                                  'const p = new SettingsPage(page);\n  await p["open"]();'),
    "class_page_object_computed_on_this_page": (
        'export class SettingsPage {\n  constructor(private page: any) {}\n'
        '  async run(how: string, url: string) { await this.page[how](url); }\n}\n',
        'import {SettingsPage} from "./nav";\n', 'await new SettingsPage(page).run("goto", "/settings");'),
    "barrel_reexport": ('export * from "./nav2";\n', 'import {open} from "./nav";\n', 'await open(page, "/settings");'),
    "arrow_const": ('export const open = (page: any, url: string) => page.goto(url);\n',
                    'import {open} from "./nav";\n', 'await open(page, "/settings");'),
    "fixture_extend": ('import {test as base} from "@playwright/test";\n'
                       'export const test = base.extend({\n  settings: async ({page}: any, use: any) => {\n'
                       '    await page.goto("/settings");\n    await use(page);\n  },\n});\n',
                       'import {test as t2} from "./nav";\n', 'void t2;'),
}


@pytest.mark.parametrize("form", sorted(HELPER_FORMS))
def test_a_helper_reached_in_any_call_form_reaches_settings(tmp_path: Path, form: str) -> None:
    helper, imports, call = HELPER_FORMS[form]
    files = {NAV: helper,
             SPEC: HEAD + imports + ('test("x", async ({page}) => {\n  await page.goto("/");\n  '
                                     + call + '\n});\n')}
    if form == "barrel_reexport":
        files["web/e2e/nav2.ts"] = 'export function open(page: any, url: string) { return page.goto(url); }\n'
    answer = _run(tmp_path, files)
    assert _picked(answer), (form, answer)


CY = {
    "visit_object": 'cy.visit({url: "/settings"});',
    "visit_bracket": 'cy["visit"]("/settings");',
    "visit_optional": 'cy?.visit?.("/settings");',
    "custom_bracket": 'cy["openSettings"]();',
    "custom_on_subject_bracket": 'cy.get("body")["openSettings"]();',
    "location_window": 'cy.window().then((w) => { w.location.href = "/settings"; });',
}


@pytest.mark.parametrize("form", sorted(CY))
def test_a_cypress_spec_in_any_call_form_reaches_settings(tmp_path: Path, form: str) -> None:
    files = {
        "web/e2e/support.ts": 'Cypress.Commands.add("openSettings", () => { cy.visit("/settings"); });\n',
        "web/e2e/extra.cy.ts": 'import "./support";\ndescribe("x", () => {\n  it("y", () => {\n'
                               '    cy.visit("/");\n    ' + CY[form] + '\n  });\n});\n',
    }
    answer = _run(tmp_path, files)
    assert _picked(answer, "web/e2e/extra.cy.ts"), (form, answer)


# -- Done means 6 at its edges, after the round-2 fix --------------------------------------------

SHARED = {
    "shared/format.ts": 'export function format(value: number) { return value.toFixed(2); }\n',
    "web/src/pages/Settings.tsx": (
        'import {Link} from "react-router-dom";\nimport {format} from "../../../shared/format";\n\n'
        'export function Settings() {\n  return <form>{format(1)}<Link to="/profile">Profile</Link></form>;\n}\n'),
}


def test_a_held_server_file_with_a_command_that_says_whole_is_whole(tmp_path: Path) -> None:
    root = _app(tmp_path, SHARED)
    command = _server_command(root, {"whole": True, "tests": []})
    config = {**CONFIG, "server": {"paths": ["shared/**"], "command": command}}
    assert _select(root, "shared/format.ts", config=config, base="HEAD")["whole"]


def test_a_held_server_file_with_a_failing_command_is_whole(tmp_path: Path) -> None:
    root = _app(tmp_path, SHARED)
    command = _server_command(root, "nope", code=3)
    config = {**CONFIG, "server": {"paths": ["shared/**"], "command": command}}
    assert _select(root, "shared/format.ts", config=config, base="HEAD")["whole"]


def test_two_server_files_one_held_one_not_keep_the_held_files_specs(tmp_path: Path) -> None:
    root = _app(tmp_path, {**SHARED, "shared/other.ts": "export const x = 1;\n"})
    command = _server_command(root, {"whole": False, "tests": []})
    config = {**CONFIG, "server": {"paths": ["shared/**"], "command": command}}
    answer = _select(root, "shared/format.ts", "shared/other.ts", config=config, base="HEAD")
    assert answer["whole"] or "web/e2e/settings.spec.ts" in answer["tests"], answer


def test_a_held_server_file_beside_a_screen_change_keeps_both(tmp_path: Path) -> None:
    root = _app(tmp_path, SHARED)
    command = _server_command(root, {"whole": False, "tests": []})
    config = {**CONFIG, "server": {"paths": ["shared/**"], "command": command}}
    answer = _select(root, "shared/format.ts", "web/src/pages/Results.tsx", config=config, base="HEAD")
    assert answer["whole"] or {"web/e2e/settings.spec.ts", "web/e2e/results.spec.ts"} <= set(answer["tests"]), answer


def test_a_held_server_file_without_a_base_is_whole(tmp_path: Path) -> None:
    root = _app(tmp_path, SHARED)
    command = _server_command(root, {"whole": False, "tests": []})
    config = {**CONFIG, "server": {"paths": ["shared/**"], "command": command}}
    answer = _select(root, "shared/format.ts", config=config, base=None)
    assert answer["whole"] or "web/e2e/settings.spec.ts" in answer["tests"], answer


def test_a_server_path_inside_sources_imported_by_a_screen_keeps_its_specs(tmp_path: Path) -> None:
    files = {
        "web/src/api/client.ts": 'export const get = (u: string) => fetch(u);\n',
        "web/src/pages/Settings.tsx": (
            'import {Link} from "react-router-dom";\nimport {get} from "../api/client";\n\n'
            'export function Settings() {\n  void get;\n  return <form><Link to="/profile">P</Link></form>;\n}\n'),
    }
    root = _app(tmp_path, files)
    command = _server_command(root, {"whole": False, "tests": []})
    config = {**CONFIG, "server": {"paths": ["web/src/api/**"], "command": command}}
    answer = _select(root, "web/src/api/client.ts", config=config, base="HEAD")
    assert answer["whole"] or "web/e2e/settings.spec.ts" in answer["tests"], answer


def test_a_server_path_that_is_a_spec_helper_keeps_its_specs(tmp_path: Path) -> None:
    # A helper on the spec side listed under server paths too: its specs still import it.
    root = _app(tmp_path)
    command = _server_command(root, {"whole": False, "tests": []})
    config = {**CONFIG, "server": {"paths": ["web/e2e/helpers.ts"], "command": command}}
    answer = _select(root, "web/e2e/helpers.ts", config=config, base="HEAD")
    assert answer["whole"] or {"web/e2e/helper.spec.ts", "web/e2e/settings.spec.ts"} <= set(answer["tests"]), answer


def test_a_server_file_a_whole_file_imports_is_whole(tmp_path: Path) -> None:
    files = {"shared/base-url.ts": 'export const baseURL = "http://localhost:3000";\n',
             "web/playwright.config.ts": 'import {baseURL} from "../shared/base-url";\nexport default {use: {baseURL}};\n'}
    root = _app(tmp_path, files)
    command = _server_command(root, {"whole": False, "tests": []})
    config = {**CONFIG, "server": {"paths": ["shared/**"], "command": command}}
    assert _select(root, "shared/base-url.ts", config=config, base="HEAD")["whole"]


def test_concurrent_selections_with_a_server_file_agree(tmp_path: Path) -> None:
    root = _app(tmp_path, SHARED)
    command = _server_command(root, {"whole": False, "tests": ["web/e2e/home.spec.ts"]}, sleep=0.3)
    config = {**CONFIG, "server": {"paths": ["shared/**"], "command": command}}
    answers: list[dict] = []
    errors: list[BaseException] = []

    def one() -> None:
        try:
            answers.append(_select(root, "shared/format.ts", config=config, base="HEAD"))
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=one) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors, errors
    assert all(answer == answers[0] for answer in answers), answers
    assert answers[0]["whole"] or {"web/e2e/settings.spec.ts", "web/e2e/home.spec.ts"} <= set(answers[0]["tests"])


# -- The tokenizer on the new member paths: no crash ---------------------------------------------

ODD = [
    'await page[',
    'await page["goto"',
    'await page["goto"](',
    'await page?.[',
    'x = [page]["goto"]("/settings")',
    'return ["a"]["b"]("/x")',
    'await page[["goto"][0]]("/settings")',
    'await page[`go${"to"}`]("/settings")',
    'await page[/goto/.source]("/settings")',
]


@pytest.mark.parametrize("text", ODD)
def test_odd_member_shapes_do_not_crash(tmp_path: Path, text: str) -> None:
    spec = HEAD + 'test("x", async ({page}) => {\n  await page.goto("/");\n  ' + text + '\n});\n'
    answer = _run(tmp_path, {SPEC: spec})
    assert set(answer) == {"whole", "tests", "total", "reasons"}, answer
