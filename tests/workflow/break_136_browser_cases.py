"""Breaking cases for `shipline select browser` (pull request 136), written by the breaker.

Each case copies the fixture single-page app of `browser_selection_cases.py`, changes it, and
reads the selector's answer. Run them alone:
`python -m pytest tests/workflow/break_136_browser_cases.py`.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/workflow"
APP = Path(__file__).resolve().parent / "fixtures/browser-app"
sys.path.insert(0, str(SCRIPTS))
import select_browser  # noqa: E402
import workflow_config  # noqa: E402

CONFIG = {
    "specs": ["web/e2e"],
    "sources": ["web/src", "web/design", "web/index.html"],
    "shell": "web/index.html",
    "router": "web/src/router.tsx",
    "pages": {"/design/*.html": "web/design/*.html"},
    "whole": ["web/playwright.config.ts"],
    "texts": {"files": "web/src/locales/*/{namespace}.json", "calls": ["useTranslation"]},
}
APPLICATION = ["web/e2e/helper.spec.ts", "web/e2e/home.spec.ts", "web/e2e/results.spec.ts",
               "web/e2e/settings.spec.ts"]
RESULTS = ["web/e2e/helper.spec.ts", "web/e2e/home.spec.ts", "web/e2e/results.spec.ts"]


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


def _select(root: Path, *changed: str, config: dict | None = None, base: str | None = None,
            files: set[str] | None = None) -> dict:
    return select_browser.select(root, CONFIG if config is None else config, set(changed),
                                 files=_files(root) if files is None else files, base=base)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "example", "GIT_AUTHOR_EMAIL": "example@example.invalid",
                               "GIT_COMMITTER_NAME": "example",
                               "GIT_COMMITTER_EMAIL": "example@example.invalid"}).stdout


def _repo(root: Path) -> str:
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return _git(root, "rev-parse", "HEAD").strip()


def _server_command(root: Path, answer: dict | str, *, sleep: float = 0, code: int = 0) -> str:
    script = root / "tools/server-specs"
    script.parent.mkdir(parents=True, exist_ok=True)
    text = answer if isinstance(answer, str) else json.dumps(answer)
    script.write_text("#!/bin/sh\n" + (f"sleep {sleep}\n" if sleep else "")
                      + f"printf '%s' '{text}'\nexit {code}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return "tools/server-specs"


# -- Done means 6: server changes ------------------------------------------------------------


SHARED = {
    "shared/format.ts": 'export function format(value: number) { return value.toFixed(2); }\n',
    "web/src/pages/Results.tsx": (
        'import {useTranslation} from "react-i18next";\n'
        'import {Chart} from "../components/Chart";\n'
        'import {format} from "../../../shared/format";\n\n'
        'export function Component() {\n'
        '  const {t} = useTranslation("results");\n'
        '  const ratio = 3 / 4;\n'
        '  return <section title={t("title")}><Chart ratio={ratio} />{format(ratio)}</section>;\n'
        '}\n'),
}


def test_a_server_file_the_application_links_without_a_command_runs_the_whole_suite(tmp_path: Path) -> None:
    root = _app(tmp_path, SHARED)
    config = {**CONFIG, "server": {"paths": ["shared/**"]}}

    answer = _select(root, "shared/format.ts", config=config, base="HEAD")
    assert answer["whole"], answer


def test_a_server_file_the_application_links_still_selects_its_screens_with_a_command(tmp_path: Path) -> None:
    # Done means 6: "a configured command MAY ADD specs for a changed server package". A shared
    # file the results screen imports is in that route's closure; the command's answer adds to
    # what the application side selects, it cannot take the screen's specs away.
    root = _app(tmp_path, SHARED)
    command = _server_command(root, {"whole": False, "tests": []})
    config = {**CONFIG, "server": {"paths": ["shared/**"], "command": command}}

    answer = _select(root, "shared/format.ts", config=config, base="HEAD")
    assert answer["whole"] or set(RESULTS) <= set(answer["tests"]), answer


def test_a_server_command_that_hangs_past_its_timeout_runs_the_whole_suite(tmp_path: Path,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    root = _app(tmp_path, {"server/handler.go": "package server\n"})
    command = _server_command(root, {"whole": False, "tests": []}, sleep=5)
    config = {**CONFIG, "server": {"paths": ["server/**"], "command": command}}
    monkeypatch.setattr(select_browser, "COMMAND_SECONDS", 1)

    started = time.monotonic()
    answer = _select(root, "server/handler.go", config=config, base="HEAD")
    assert answer["whole"], answer
    assert time.monotonic() - started < 4.5
    assert answer["reasons"] == ["server/handler.go: the server command failed"]


@pytest.mark.parametrize("output", [
    "not json", "[]", '{"tests": []}', '{"whole": "no", "tests": []}', '{"whole": false, "tests": "x"}',
    '{"whole": false, "tests": ["web/src/pages/Home.tsx"]}', '{"whole": false, "tests": ["../escape.spec.ts"]}',
    '{"whole": false, "tests": [1]}', '{"whole": false, "tests": [null]}',
])
def test_a_server_answer_that_cannot_be_read_runs_the_whole_suite(tmp_path: Path, output: str) -> None:
    root = _app(tmp_path, {"server/handler.go": "package server\n"})
    command = _server_command(root, output)
    config = {**CONFIG, "server": {"paths": ["server/**"], "command": command}}

    answer = _select(root, "server/handler.go", config=config, base="HEAD")
    assert answer["whole"], answer


def test_a_server_command_that_fails_halfway_runs_the_whole_suite(tmp_path: Path) -> None:
    # It prints a good answer and then exits non-zero: the answer is not trusted.
    root = _app(tmp_path, {"server/handler.go": "package server\n"})
    command = _server_command(root, {"whole": False, "tests": []}, code=3)
    config = {**CONFIG, "server": {"paths": ["server/**"], "command": command}}

    answer = _select(root, "server/handler.go", config=config, base="HEAD")
    assert answer["whole"], answer


def test_a_server_answer_adds_to_the_application_specs(tmp_path: Path) -> None:
    root = _app(tmp_path, {"server/handler.go": "package server\n"})
    command = _server_command(root, {"whole": False, "tests": ["web/e2e/design.spec.ts"]})
    config = {**CONFIG, "server": {"paths": ["server/**"], "command": command}}

    answer = _select(root, "server/handler.go", "web/src/pages/Profile.tsx", config=config, base="HEAD")
    assert not answer["whole"], answer
    assert answer["tests"] == ["web/e2e/design.spec.ts", "web/e2e/settings.spec.ts"]


def test_the_server_command_is_given_only_the_server_files_and_the_base(tmp_path: Path) -> None:
    root = _app(tmp_path, {"server/a.go": "package server\n", "server/b b.go": "package server\n"})
    script = root / "tools/server-specs"
    script.parent.mkdir(parents=True)
    script.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$(dirname "$0")/args.txt"\n'
                      'cat "$3" > "$(dirname "$0")/files.txt"\nprintf \'{"whole": false, "tests": []}\'\n')
    script.chmod(0o755)
    config = {**CONFIG, "server": {"paths": ["server/**"], "command": "tools/server-specs"}}

    answer = _select(root, "server/a.go", "server/b b.go", "web/src/pages/Profile.tsx", config=config,
                     base="abc123")
    assert not answer["whole"], answer
    args = (root / "tools/args.txt").read_text().splitlines()
    assert args[:2] == ["abc123", "--files-from"]
    assert (root / "tools/files.txt").read_text().splitlines() == ["server/a.go", "server/b b.go"]


# -- two runs at once ------------------------------------------------------------------------


def test_two_selections_at_once_give_the_answers_each_gives_alone(tmp_path: Path) -> None:
    root = _app(tmp_path)
    cases = ["web/src/pages/Results.tsx", "web/src/pages/Profile.tsx", "web/src/NavBar.tsx",
             "web/src/locales/en/home.json", "web/design/buttons.tsx", "web/e2e/helpers.ts"]
    alone = {case: _select(root, case) for case in cases}
    together: dict[str, list[dict]] = {case: [] for case in cases}

    def run(case: str) -> None:
        together[case].append(_select(root, case))

    threads = [threading.Thread(target=run, args=(case,)) for case in cases * 4]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for case in cases:
        assert together[case] == [alone[case]] * 4


def test_two_command_lines_at_once_in_one_checkout_agree(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "shipline.json").write_text(json.dumps({"browser": CONFIG}))
    base = _repo(root)
    (root / "web/src/pages/Profile.tsx").write_text("export function Profile() { return <p>Changed</p>; }\n")
    script = SCRIPTS / "select_browser.py"

    runs = [subprocess.Popen([sys.executable, str(script), base], cwd=root, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True) for _ in range(4)]
    answers = []
    for run in runs:
        out, err = run.communicate(timeout=60)
        assert run.returncode == 0, err
        answers.append(json.loads(out))
    assert all(answer == answers[0] for answer in answers)
    assert answers[0]["tests"] == ["web/e2e/settings.spec.ts"], answers[0]


# -- the command line ------------------------------------------------------------------------


def test_the_command_line_without_a_browser_section_runs_the_whole_suite(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "shipline.json").write_text("{}")
    base = _repo(root)

    done = subprocess.run([sys.executable, str(SCRIPTS / "select_browser.py"), base], cwd=root,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["whole"] is True


def test_the_command_line_with_an_unknown_base_runs_the_whole_suite(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "shipline.json").write_text(json.dumps({"browser": CONFIG}))
    _repo(root)

    done = subprocess.run([sys.executable, str(SCRIPTS / "select_browser.py"), "no-such-ref"], cwd=root,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["whole"] is True


def test_the_command_line_with_an_option_shaped_base_does_not_run_git_options(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "shipline.json").write_text(json.dumps({"browser": CONFIG}))
    _repo(root)

    done = subprocess.run([sys.executable, str(SCRIPTS / "select_browser.py"), "--", "--output=/dev/null"],
                          cwd=root, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["whole"] is True


def test_the_command_line_reads_a_nul_separated_files_from_list(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "shipline.json").write_text(json.dumps({"browser": CONFIG}))
    base = _repo(root)
    listing = tmp_path / "changed.txt"
    listing.write_bytes(b"web/src/pages/Profile.tsx\0")

    done = subprocess.run([sys.executable, str(SCRIPTS / "select_browser.py"), base, "--files-from",
                           str(listing)], cwd=root, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["tests"] == ["web/e2e/settings.spec.ts"]


def test_the_command_line_with_a_missing_files_from_list_runs_the_whole_suite(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "shipline.json").write_text(json.dumps({"browser": CONFIG}))
    base = _repo(root)

    done = subprocess.run([sys.executable, str(SCRIPTS / "select_browser.py"), base, "--files-from",
                           str(tmp_path / "missing.txt")], cwd=root, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["whole"] is True


def test_the_command_line_with_an_empty_files_from_list_selects_nothing(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "shipline.json").write_text(json.dumps({"browser": CONFIG}))
    base = _repo(root)
    listing = tmp_path / "changed.txt"
    listing.write_text("")

    done = subprocess.run([sys.executable, str(SCRIPTS / "select_browser.py"), base, "--files-from",
                           str(listing)], cwd=root, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    answer = json.loads(done.stdout)
    assert answer["whole"] is False and answer["tests"] == []


def test_the_command_line_with_a_files_from_list_that_is_not_utf8_runs_the_whole_suite(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "shipline.json").write_text(json.dumps({"browser": CONFIG}))
    base = _repo(root)
    listing = tmp_path / "changed.txt"
    listing.write_bytes(b"web/src/\xff.tsx\n")

    done = subprocess.run([sys.executable, str(SCRIPTS / "select_browser.py"), base, "--files-from",
                           str(listing)], cwd=root, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["whole"] is True


def test_the_command_line_sees_a_committed_new_route_spec(tmp_path: Path) -> None:
    # A spec added by the change selects itself.
    root = _app(tmp_path)
    (root / "shipline.json").write_text(json.dumps({"browser": CONFIG}))
    base = _repo(root)
    (root / "web/e2e/about.spec.ts").write_text(
        'import {test} from "@playwright/test";\n\ntest("about", async ({page}) => {\n'
        '  await page.goto("/about");\n});\n')
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "spec")

    done = subprocess.run([sys.executable, str(SCRIPTS / "select_browser.py"), base], cwd=root,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    answer = json.loads(done.stdout)
    assert answer["tests"] == ["web/e2e/about.spec.ts"], answer
    assert answer["total"] == 6


# -- settings: missing or out of range --------------------------------------------------------


def _load(tmp_path: Path, browser: object) -> dict | None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "shipline.json").write_text(json.dumps({"browser": browser}))
    return workflow_config.load(tmp_path).browser


def test_a_valid_browser_setting_loads(tmp_path: Path) -> None:
    # The refusals below are only worth something if a good one loads in the same way.
    assert _load(tmp_path, CONFIG) == CONFIG


@pytest.mark.parametrize("browser", [
    [], "web/e2e", {"sources": ["web/src"]}, {"specs": ["web/e2e"]},
    {"specs": [], "sources": ["web/src"]}, {"specs": ["web/e2e"], "sources": []},
    {"specs": ["/abs"], "sources": ["web/src"]}, {"specs": ["../out"], "sources": ["web/src"]},
    {"specs": ["web/e2e"], "sources": ["web/src"], "router": "web/src/*.tsx"},
    {"specs": ["web/e2e"], "sources": ["web/src"], "routes": {"reports": "web/src/r.tsx"}},
    {"specs": ["web/e2e"], "sources": ["web/src"], "routes": {}},
    {"specs": ["web/e2e"], "sources": ["web/src"], "pages": {"/a/*.html": "web/a.html"}},
    {"specs": ["web/e2e"], "sources": ["web/src"], "texts": {"files": "web/x.json", "calls": ["t"]}},
    {"specs": ["web/e2e"], "sources": ["web/src"],
     "texts": {"files": "web/{namespace}/{namespace}.json", "calls": ["t"]}},
    {"specs": ["web/e2e"], "sources": ["web/src"], "texts": {"files": "web/{namespace}.json", "calls": []}},
    {"specs": ["web/e2e"], "sources": ["web/src"], "texts": {"files": "web/{namespace}.json",
                                                           "calls": ["use(x)"]}},
    {"specs": ["web/e2e"], "sources": ["web/src"], "server": {"command": "x"}},
    {"specs": ["web/e2e"], "sources": ["web/src"], "server": {"paths": ["server/**"], "command": "'"}},
    {"specs": ["web/e2e"], "sources": ["web/src"], "server": {"paths": ["server/**"], "command": " "}},
    {"specs": ["web/e2e"], "sources": ["web/src"], "aliases": {"./": "web/src/"}},
    {"specs": ["web/e2e"], "sources": ["web/src"], "aliases": {"@/": "../web/src/"}},
    {"specs": ["web/e2e"], "sources": ["web/src"], "whole": "web/playwright.config.ts"},
    {"specs": ["web/e2e"], "sources": ["web/src"], "unknown": 1},
    {"specs": ["web/e2e"], "sources": ["web/src", 7]},
    {"specs": ["web/e2e"], "sources": ["web/src\nx"]},
])
def test_a_browser_setting_out_of_range_is_refused(tmp_path: Path, browser: object) -> None:
    with pytest.raises(workflow_config.ConfigError):
        _load(tmp_path, browser)


def test_the_example_browser_settings_load_and_name_files_the_example_config_keeps(tmp_path: Path) -> None:
    example = json.loads((SCRIPTS.parents[1] / "examples/shipline.json").read_text())
    assert _load(tmp_path, example["browser"]) == example["browser"]


def test_an_omitted_browser_section_is_none_and_selects_the_whole_suite(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "shipline.json").write_text("{}")
    assert workflow_config.load(tmp_path).browser is None
    root = _app(tmp_path)
    assert _select(root, "web/src/pages/Profile.tsx", config=None or {})["whole"]


def test_a_router_that_is_missing_runs_the_whole_suite(tmp_path: Path) -> None:
    root = _app(tmp_path)
    config = {**CONFIG, "router": "web/src/missing-router.tsx"}

    assert _select(root, "web/src/pages/Profile.tsx", config=config)["whole"]


def test_a_shell_that_is_missing_does_not_narrow(tmp_path: Path) -> None:
    root = _app(tmp_path)
    config = {**CONFIG, "shell": "web/missing.html"}

    answer = _select(root, "web/src/NavBar.tsx", config=config)
    assert answer["whole"] or set(answer["tests"]) >= set(APPLICATION), answer


def test_a_route_table_entry_that_is_missing_does_not_narrow(tmp_path: Path) -> None:
    root = _app(tmp_path)
    config = {**CONFIG, "routes": {"/reports/*": "web/src/reports/index.tsx"}}
    (root / "web/e2e/reports.spec.ts").write_text(
        'import {test} from "@playwright/test";\n\ntest("r", async ({page}) => {\n'
        '  await page.goto("/reports/2020");\n});\n')

    answer = _select(root, "web/src/components/Button.tsx", config=config)
    assert answer["whole"] or "web/e2e/reports.spec.ts" in answer["tests"], answer


def test_specs_that_are_tests_globs_matching_nothing_run_the_whole_suite(tmp_path: Path) -> None:
    root = _app(tmp_path)
    config = {**CONFIG, "tests": ["web/e2e/**/*.cy.ts"]}

    answer = _select(root, "web/src/pages/Profile.tsx", config=config)
    assert answer["whole"], answer
    assert answer["total"] == 0


def test_a_spec_outside_the_spec_roots_is_not_counted(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/other/x.spec.ts": 'import {test} from "@playwright/test";\n'})
    answer = _select(root, "web/src/pages/Profile.tsx")
    assert answer["total"] == 5


# -- Done means 2: starts at their edges -------------------------------------------------------


def _spec(root: Path, name: str, body: str) -> str:
    path = f"web/e2e/{name}"
    (root / path).write_text('import {test} from "@playwright/test";\n\n'
                             f'test("x", async ({{page}}) => {{\n{body}\n}});\n')
    return path


def test_a_goto_of_an_environment_variable_names_its_file_and_line(tmp_path: Path) -> None:
    root = _app(tmp_path)
    spec = _spec(root, "env.spec.ts", "  await page.goto(process.env.TARGET!);")

    answer = _select(root, "web/src/pages/Profile.tsx")
    assert not answer["whole"]
    assert spec in answer["tests"]
    assert f"{spec}:4: a goto destination cannot be resolved; {spec} runs for every change" in answer["reasons"]


def test_a_template_part_matches_exactly_one_segment(tmp_path: Path) -> None:
    root = _app(tmp_path)
    # `/results/${a}/${b}` has two segments after results; /results/:id takes one. By the
    # builder's choice an address no route takes starts on the route that leads it.
    spec = _spec(root, "deep.spec.ts", "  const a = 1, b = 2;\n  await page.goto(`/results/${a}/${b}`);")

    assert spec in _select(root, "web/src/pages/Results.tsx")["tests"]
    assert spec not in _select(root, "web/src/pages/Profile.tsx")["tests"]


def test_a_relative_goto_against_base_url_is_not_lost(tmp_path: Path) -> None:
    # Playwright resolves `goto("settings")` against `baseURL`: it opens /settings.
    root = _app(tmp_path)
    spec = _spec(root, "relative.spec.ts", '  await page.goto("settings");')

    answer = _select(root, "web/src/pages/Settings.tsx")
    assert not answer["whole"] and spec in answer["tests"], answer


def test_a_goto_with_an_empty_address_opens_the_base_url(tmp_path: Path) -> None:
    # `page.goto("")` and `cy.visit("")` open the base URL, the home route.
    root = _app(tmp_path)
    spec = _spec(root, "empty.spec.ts", '  await page.goto("");')

    answer = _select(root, "web/src/pages/Home.tsx")
    assert not answer["whole"] and spec in answer["tests"], answer


def test_a_helper_reassigning_its_address_is_not_resolved_to_the_first_value(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/later.ts": (
        'import type {Page} from "@playwright/test";\n'
        'let target = "/about";\n'
        'export function retarget(where: string) { target = where; }\n'
        'export async function go(page: Page) { await page.goto(target); }\n')})
    spec = _spec(root, "later.spec.ts", '  retarget("/profile");\n  await go(page);')
    (root / spec).write_text('import {go, retarget} from "./later";\n' + (root / spec).read_text())

    answer = _select(root, "web/src/pages/Profile.tsx")
    assert not answer["whole"] and spec in answer["tests"], answer


def test_a_second_goto_after_the_first_is_followed(tmp_path: Path) -> None:
    root = _app(tmp_path)
    spec = _spec(root, "two.spec.ts", '  await page.goto("/about");\n  await page.goto("/profile");')

    assert spec in _select(root, "web/src/pages/Profile.tsx")["tests"]


def test_a_goto_in_a_before_each_hook_is_a_start(tmp_path: Path) -> None:
    root = _app(tmp_path)
    path = "web/e2e/hook.spec.ts"
    (root / path).write_text(
        'import {test} from "@playwright/test";\n\n'
        'test.beforeEach(async ({page}) => { await page.goto("/profile"); });\n'
        'test("x", async ({page}) => { await page.getByRole("link").click(); });\n')

    assert path in _select(root, "web/src/pages/Profile.tsx")["tests"]


def test_a_page_reload_or_go_back_does_not_widen(tmp_path: Path) -> None:
    root = _app(tmp_path)
    spec = _spec(root, "back.spec.ts", '  await page.goto("/about");\n  await page.reload();\n  await page.goBack();')

    answer = _select(root, "web/src/pages/Profile.tsx")
    assert spec not in answer["tests"], answer


def test_a_window_location_assignment_in_a_spec_is_not_lost(tmp_path: Path) -> None:
    # `page.evaluate(() => location.href = "/profile")` is documented as a limit; a
    # `page.goto` beside it still places the spec.
    root = _app(tmp_path)
    spec = _spec(root, "eval.spec.ts", '  await page.goto("/profile");\n'
                                       '  await page.evaluate(() => { window.location.href = "/about"; });')

    assert spec in _select(root, "web/src/pages/Profile.tsx")["tests"]


def test_a_spec_opening_another_page_through_the_context_is_a_start(tmp_path: Path) -> None:
    root = _app(tmp_path)
    spec = _spec(root, "context.spec.ts", '  const other = await page.context().newPage();\n'
                                          '  await other.goto("/profile");')

    assert spec in _select(root, "web/src/pages/Profile.tsx")["tests"]


# -- Done means 3 and 4: reach ---------------------------------------------------------------


def test_a_link_inside_a_comment_is_not_a_reference(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "web/src/pages/About.tsx").write_text(
        '// <Link to="/profile">old link</Link>\n/* navigate("/profile") */\n'
        'export function About() {\n  return <p>About example-app</p>;\n}\n')

    answer = _select(root, "web/src/pages/Profile.tsx")
    # Only settings links to the profile; the bar's /about must not reach it through a comment.
    assert answer["tests"] == ["web/e2e/settings.spec.ts"], answer


def test_a_route_reached_through_two_links_is_reached(tmp_path: Path) -> None:
    # / links to /results/:id (path builder); results now links to /profile: home reaches
    # the profile transitively.
    root = _app(tmp_path)
    (root / "web/src/pages/Results.tsx").write_text(
        'import {Link} from "react-router-dom";\nimport {useTranslation} from "react-i18next";\n'
        'import {Chart} from "../components/Chart";\n\nexport function Component() {\n'
        '  const {t} = useTranslation("results");\n'
        '  return <section title={t("title")}><Chart ratio={1} /><Link to="/profile">p</Link></section>;\n}\n')

    answer = _select(root, "web/src/pages/Profile.tsx")
    assert set(answer["tests"]) >= {"web/e2e/home.spec.ts", "web/e2e/results.spec.ts",
                                    "web/e2e/helper.spec.ts", "web/e2e/settings.spec.ts"}, answer


def test_a_standalone_page_is_not_reached_by_an_application_link_to_its_address(tmp_path: Path) -> None:
    # Done means 3: standalone entry pages are reached only when a spec names their address.
    root = _app(tmp_path)
    (root / "web/src/pages/About.tsx").write_text(
        'export function About() {\n  return <a href="/design/buttons.html">design</a>;\n}\n')

    answer = _select(root, "web/design/buttons.tsx")
    assert answer["tests"] == ["web/e2e/design.spec.ts"], answer


def test_a_shell_only_file_does_not_select_a_spec_of_a_standalone_page_only(tmp_path: Path) -> None:
    root = _app(tmp_path)
    answer = _select(root, "web/src/main.tsx")
    assert answer["tests"] == APPLICATION, answer
    answer = _select(root, "web/src/i18n.ts")
    assert answer["tests"] == APPLICATION, answer


def test_a_component_imported_by_both_the_shell_and_a_standalone_page_selects_both(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "web/src/NavBar.tsx").write_text(
        'import {Link} from "react-router-dom";\nimport {Button} from "./components/Button";\n\n'
        'export function NavBar() {\n  return <nav><Link to="/about">a</Link><Button label="x" /></nav>;\n}\n')

    answer = _select(root, "web/src/components/Button.tsx")
    assert answer["tests"] == sorted(APPLICATION + ["web/e2e/design.spec.ts"]), answer


def test_a_new_route_no_spec_reaches_selects_nothing(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "web/src/pages/Admin.tsx").write_text('export function Admin() { return <p>admin</p>; }\n')
    router = (root / "web/src/router.tsx").read_text()
    router = router.replace('import {About} from "./pages/About";',
                            'import {About} from "./pages/About";\nimport {Admin} from "./pages/Admin";')
    router = router.replace('{path: "/about", element: <About />},',
                            '{path: "/about", element: <About />},\n  {path: "/admin", element: <Admin />},')
    (root / "web/src/router.tsx").write_text(router)

    answer = _select(root, "web/src/pages/Admin.tsx")
    assert not answer["whole"] and answer["tests"] == [], answer


def test_a_changed_router_does_not_select_nothing(tmp_path: Path) -> None:
    # The router decides every route; a change to it cannot select no spec at all.
    root = _app(tmp_path)
    answer = _select(root, "web/src/router.tsx")
    assert answer["whole"] or set(answer["tests"]) >= set(APPLICATION), answer


def test_a_changed_path_builder_selects_the_specs_that_navigate_by_it(tmp_path: Path) -> None:
    # helper.spec goes to paths.results(id); home links by paths.results. A change to
    # paths.ts may move the results address: those specs must run.
    root = _app(tmp_path)
    answer = _select(root, "web/src/paths.ts")
    assert answer["whole"] or set(answer["tests"]) >= {"web/e2e/helper.spec.ts", "web/e2e/home.spec.ts"}, answer


def test_a_deleted_route_page_without_a_base_runs_the_whole_suite(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "web/src/pages/Profile.tsx").unlink()

    answer = _select(root, "web/src/pages/Profile.tsx")
    assert answer["whole"], answer


def test_a_deleted_spec_selects_nothing_and_does_not_count(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "web/e2e/home.spec.ts").unlink()

    answer = _select(root, "web/e2e/home.spec.ts")
    assert not answer["whole"] and answer["tests"] == [] and answer["total"] == 4, answer


def test_a_deleted_helper_does_not_select_nothing(tmp_path: Path) -> None:
    # The helper was deleted; the specs that imported it still exist and now fail to import:
    # they must run (or the whole suite).
    root = _app(tmp_path)
    (root / "web/e2e/helpers.ts").unlink()

    answer = _select(root, "web/e2e/helpers.ts")
    assert answer["whole"] or {"web/e2e/helper.spec.ts", "web/e2e/settings.spec.ts"} <= set(answer["tests"]), answer


# -- Done means 5: texts ---------------------------------------------------------------------


def test_a_text_file_of_another_locale_selects_the_same_specs(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/locales/de/home.json": '{"title": "Start"}\n'})
    assert _select(root, "web/src/locales/de/home.json")["tests"] == ["web/e2e/home.spec.ts"]


def test_a_namespace_used_by_a_shell_module_selects_every_application_spec(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/locales/en/nav.json": '{"about": "About"}\n'})
    (root / "web/src/NavBar.tsx").write_text(
        'import {Link} from "react-router-dom";\nimport {useTranslation} from "react-i18next";\n\n'
        'export function NavBar() {\n  const {t} = useTranslation("nav");\n'
        '  return <nav><Link to="/about">{t("about")}</Link></nav>;\n}\n')

    assert _select(root, "web/src/locales/en/nav.json")["tests"] == APPLICATION


def test_a_namespace_list_selects_each_namespace(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/locales/en/profile.json": '{"x": "y"}\n'})
    (root / "web/src/pages/Profile.tsx").write_text(
        'import {useTranslation} from "react-i18next";\n'
        'export function Profile() {\n  const {t} = useTranslation(["profile", "results"]);\n'
        '  return <p>{t("x")}</p>;\n}\n')

    assert _select(root, "web/src/locales/en/profile.json")["tests"] == ["web/e2e/settings.spec.ts"]
    assert "web/e2e/settings.spec.ts" in _select(root, "web/src/locales/en/results.json")["tests"]


def test_a_namespace_held_in_a_constant_is_followed(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/locales/en/profile.json": '{"x": "y"}\n'})
    (root / "web/src/pages/Profile.tsx").write_text(
        'import {useTranslation} from "react-i18next";\nconst NS = "profile";\n'
        'export function Profile() {\n  const {t} = useTranslation(NS);\n  return <p>{t("x")}</p>;\n}\n')

    answer = _select(root, "web/src/locales/en/profile.json")
    assert answer["whole"] or answer["tests"] == ["web/e2e/settings.spec.ts"], answer


def test_a_namespace_given_by_a_variable_does_not_lose_its_users(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/locales/en/profile.json": '{"x": "y"}\n'})
    (root / "web/src/pages/Profile.tsx").write_text(
        'import {useTranslation} from "react-i18next";\n'
        'export function Profile({ns}: {ns: string}) {\n  const {t} = useTranslation(ns);\n'
        '  return <p>{t("x")}</p>;\n}\n')

    answer = _select(root, "web/src/locales/en/profile.json")
    assert answer["whole"] or "web/e2e/settings.spec.ts" in answer["tests"], answer


def test_a_texts_pattern_with_the_namespace_as_a_folder(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/i18n/results/en.json": '{"title": "Results"}\n'})
    config = {**CONFIG, "texts": {"files": "web/src/i18n/{namespace}/*.json", "calls": ["useTranslation"]}}

    answer = _select(root, "web/src/i18n/results/en.json", config=config)
    assert answer["whole"] or answer["tests"] == RESULTS, answer


def test_a_text_file_changed_with_the_module_that_uses_it(tmp_path: Path) -> None:
    root = _app(tmp_path)
    answer = _select(root, "web/src/locales/en/home.json", "web/src/pages/Profile.tsx")
    assert answer["tests"] == ["web/e2e/home.spec.ts", "web/e2e/settings.spec.ts"], answer


# -- what the change must not break ------------------------------------------------------------


def test_a_changed_shipline_json_or_workflow_runs_the_whole_suite(tmp_path: Path) -> None:
    root = _app(tmp_path)
    assert _select(root, "shipline.json")["whole"]
    assert _select(root, ".github/workflows/ci.yml")["whole"]
    assert _select(root, ".github/workflows/sub/x.yml")["whole"]


def test_an_ignored_file_beside_a_changed_screen_keeps_the_screen(tmp_path: Path) -> None:
    root = _app(tmp_path)
    config = {**CONFIG, "ignore": ["**/*.md"]}
    answer = _select(root, "README.md", "web/src/pages/Profile.tsx", config=config)
    assert answer["tests"] == ["web/e2e/settings.spec.ts"], answer


def test_an_ignore_glob_does_not_hide_a_whole_file(tmp_path: Path) -> None:
    root = _app(tmp_path)
    config = {**CONFIG, "ignore": ["web/**"]}
    answer = _select(root, "web/playwright.config.ts", config=config)
    assert answer["whole"], answer


def test_a_spec_changed_and_its_screen_changed(tmp_path: Path) -> None:
    root = _app(tmp_path)
    answer = _select(root, "web/e2e/design.spec.ts", "web/src/pages/Profile.tsx")
    assert answer["tests"] == ["web/e2e/design.spec.ts", "web/e2e/settings.spec.ts"], answer


def test_the_answer_lists_each_spec_once_sorted_and_only_specs(tmp_path: Path) -> None:
    root = _app(tmp_path)
    answer = _select(root, *sorted(_files(root) - {"web/playwright.config.ts"}))
    if not answer["whole"]:
        assert answer["tests"] == sorted(set(answer["tests"]))
        assert all(test.endswith(".spec.ts") for test in answer["tests"])


def test_a_huge_file_does_not_stall_the_selector(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/components/Big.tsx": "export const big = [" + "1," * 3_000_000 + "];\n"})
    started = time.monotonic()
    _select(root, "web/src/pages/Profile.tsx")
    assert time.monotonic() - started < 30


def test_a_deeply_nested_expression_does_not_crash(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/deep.spec.ts": 'import {test} from "@playwright/test";\n'
                           'test("x", async ({page}) => { await page.goto(' + "(" * 5000 + '"/about"'
                           + ")" * 5000 + "); });\n"})
    answer = _select(root, "web/src/pages/Profile.tsx")
    # Either the deep spec is placed or the whole suite runs; never an exception.
    assert isinstance(answer["whole"], bool)
    assert answer["whole"] or "web/e2e/settings.spec.ts" in answer["tests"]


def test_a_file_that_is_not_utf8_does_not_crash(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "web/src/components/Latin.tsx").write_bytes(b'export const x = "\xe9";\n')
    answer = _select(root, "web/src/components/Latin.tsx")
    assert isinstance(answer["whole"], bool)


def test_a_symlinked_source_outside_the_checkout_is_not_read(tmp_path: Path) -> None:
    outside = tmp_path / "outside.tsx"
    outside.write_text('export const x = "/profile";\n')
    root = _app(tmp_path)
    (root / "web/src/components/Link.tsx").symlink_to(outside)
    answer = _select(root, "web/src/components/Link.tsx")
    assert isinstance(answer["whole"], bool)


# -- more edges ------------------------------------------------------------------------------


def test_control_a_shared_file_outside_server_paths_selects_the_screens_that_import_it(tmp_path: Path) -> None:
    # The control for the server case above: the same file, named a source, selects the
    # results screen's specs. So the closure holds it; only the server branch drops them.
    root = _app(tmp_path, SHARED)
    config = {**CONFIG, "sources": [*CONFIG["sources"], "shared"]}

    answer = _select(root, "shared/format.ts", config=config)
    assert not answer["whole"] and answer["tests"] == RESULTS, answer


def test_a_cypress_visit_is_a_start(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/profile.cy.ts": 'describe("p", () => {\n  it("x", () => {\n'
                                                      '    cy.visit("/profile");\n    cy.get("p").should("exist");\n'
                                                      '  });\n});\n'})
    answer = _select(root, "web/src/pages/Profile.tsx")
    assert answer["tests"] == ["web/e2e/profile.cy.ts", "web/e2e/settings.spec.ts"], answer


def test_a_renamed_screen_with_a_base_selects_its_specs(tmp_path: Path) -> None:
    root = _app(tmp_path)
    base = _repo(root)
    (root / "web/src/pages/Profile.tsx").rename(root / "web/src/pages/Account.tsx")
    router = (root / "web/src/router.tsx").read_text().replace('"./pages/Profile"', '"./pages/Account"')
    (root / "web/src/router.tsx").write_text(router)

    answer = _select(root, "web/src/pages/Profile.tsx", "web/src/pages/Account.tsx", "web/src/router.tsx",
                     base=base)
    assert answer["whole"] or "web/e2e/settings.spec.ts" in answer["tests"], answer


def test_a_whole_file_imported_by_a_spec_helper_runs_the_whole_suite(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/e2e/env.ts": 'export const base = "http://example-app.localhost";\n'})
    (root / "web/playwright.config.ts").write_text(
        'import {defineConfig} from "@playwright/test";\nimport {base} from "./e2e/env";\n\n'
        'export default defineConfig({testDir: "e2e", use: {baseURL: base}});\n')

    answer = _select(root, "web/e2e/env.ts")
    assert answer["whole"], answer


def test_a_route_table_route_beside_the_router_is_a_start(tmp_path: Path) -> None:
    root = _app(tmp_path, {"web/src/reports/index.tsx": 'export default function Reports() { return null; }\n'})
    config = {**CONFIG, "routes": {"/reports/*": "web/src/reports/index.tsx"}}
    spec = _spec(root, "reports.spec.ts", '  await page.goto("/reports/2020");')

    answer = _select(root, "web/src/reports/index.tsx", config=config)
    assert not answer["whole"] and answer["tests"] == [spec], answer


@pytest.mark.parametrize("address", ["/profile/", "/profile?x=1#top", "http://example-app.localhost:5173/profile",
                                     "//example-app.localhost/profile", "/PROFILE", "/profile/../profile"])
def test_an_address_variant_of_the_profile_still_selects_its_spec(tmp_path: Path, address: str) -> None:
    root = _app(tmp_path)
    spec = _spec(root, "variant.spec.ts", f'  await page.goto("{address}");')

    answer = _select(root, "web/src/pages/Profile.tsx")
    assert answer["whole"] or spec in answer["tests"], answer


def test_a_template_link_from_a_screen_reaches_the_route_it_names(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "web/src/pages/Profile.tsx").write_text(
        'import {Link} from "react-router-dom";\nexport function Profile({id}: {id: string}) {\n'
        '  return <Link to={`/results/${id}`}>r</Link>;\n}\n')

    assert "web/e2e/settings.spec.ts" in _select(root, "web/src/pages/Results.tsx")["tests"]


def test_a_navigate_call_from_a_screen_reaches_the_route_it_names(tmp_path: Path) -> None:
    root = _app(tmp_path)
    (root / "web/src/pages/Profile.tsx").write_text(
        'import {useNavigate} from "react-router-dom";\nexport function Profile() {\n'
        '  const navigate = useNavigate();\n  return <button onClick={() => navigate("/about")}>a</button>;\n}\n'
        'export function Leave() {\n  const go = useNavigate();\n  go("/results/1");\n  return null;\n}\n')

    assert "web/e2e/settings.spec.ts" in _select(root, "web/src/pages/Results.tsx")["tests"]


def test_a_deleted_module_with_a_base_git_cannot_read_runs_the_whole_suite(tmp_path: Path) -> None:
    # The base lookup fails halfway (an unknown commit): no narrower answer is proven.
    root = _app(tmp_path)
    _repo(root)
    (root / "web/src/components/Chart.tsx").unlink()

    answer = _select(root, "web/src/components/Chart.tsx", "web/src/pages/Results.tsx",
                     base="0000000000000000000000000000000000000000")
    assert answer["whole"] or set(RESULTS) <= set(answer["tests"]), answer


def test_a_deleted_module_its_changed_importer_named_at_the_base_is_placed_by_the_importer(tmp_path: Path) -> None:
    root = _app(tmp_path)
    base = _repo(root)
    (root / "web/src/components/Chart.tsx").unlink()
    (root / "web/src/pages/Results.tsx").write_text(
        'import {useTranslation} from "react-i18next";\n\nexport function Component() {\n'
        '  const {t} = useTranslation("results");\n  return <section title={t("title")} />;\n}\n')

    answer = _select(root, "web/src/components/Chart.tsx", "web/src/pages/Results.tsx", base=base)
    assert not answer["whole"] and answer["tests"] == RESULTS, answer
