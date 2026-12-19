"""Breaking tests for pull request 129: `shipline load-trial`.

Each test tries to make the trial lie or do harm: a pass reported for a run that never showed
the rate, a stand-in GitHub that rate-limits while the tickets open, a trial stopped halfway
(Ctrl-C during a tick, a kill, a stop while the tickets open), tickets an earlier run left open,
a report at its edges (no merge, one merge, a run past midnight), the owner's own account or
another repository reached by mistake, and the stand-in model's answers.

GitHub, the tick and `shipline` are the stand-ins of tests/workflow/test_load_trial.py; the
stand-in model is the trial's own.
"""

import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from workflow.test_load_trial import (  # noqa: F401  (`setup` is a fixture)
    LAUNCHER,
    REPOSITORY,
    SCRIPTS,
    Setup,
    load_trial,
    setup,
    tiny_run,
)

TRIAL_ARGS = (
    "--tickets", "10", "--shared", "0.2", "--worker-minutes", "0", "--reviewer-minutes", "0",
    "--tick-seconds", "0", "--open-seconds", "0", "--poll-seconds", "0",
)


def _popen(made: Setup, *extra: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-B", str(SCRIPTS / "load_trial.py"), "run", "--repository", REPOSITORY,
         "--checkout", str(made.checkout), "--folder", str(made.root / "trial"), *TRIAL_ARGS,
         *extra],
        cwd=made.root, env=made.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def _wait_for(check, seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("waited too long")
        time.sleep(0.1)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _program(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o755)
    return path


def _slow_tick(made: Setup) -> Path:
    """A tick that takes 20 s and says when it ended."""
    return _program(
        made.root / "slow-tick",
        "#!/bin/bash\n"
        'echo $$ > "$TRIAL_ROOT/tick.pid"\n'
        "sleep 20\n"
        'touch "$TRIAL_ROOT/tick-outlived-the-trial"\n',
    )


# A pass reported for a run that never showed the rate.


def _folder_of(tmp: Path, *, start: float, end: float, ended: str, merged: list[float],
               opened: int) -> Path:
    folder = tmp / "trial"
    folder.mkdir()
    events = load_trial.Events(folder)
    rows = [{"at": start - 60, "event": "ticket-opened", "number": n, "shared": False}
            for n in range(1, opened + 1)]
    rows += [{"at": start + 1, "event": "tick", "exit": 0, "seconds": 1, "started": []}]
    with events.path.open("w") as out:
        out.writelines(json.dumps(row) + "\n" for row in rows)
    load_trial.write_settings(folder, {
        "repository": REPOSITORY, "start": start, "end": end, "ended": ended, "hours": 2,
        "tickets": {str(n): {} for n in range(1, opened + 1)}, "tick_seconds": 180,
        "worker_seconds": 600, "reviewer_seconds": 300,
    })
    pulls = [{"number": n, "merged_at": at} for n, at in enumerate(merged, 1)]
    pulls += [{"number": n, "merged_at": None} for n in range(len(merged) + 1, opened + 1)]
    load_trial._write_json(folder / "collected.json", {"pulls": pulls, "runs": [], "requests": []})
    return folder


def test_a_two_hour_trial_stopped_by_hand_after_two_minutes_does_not_pass(tmp_path: Path) -> None:
    """200 tickets, a two-hour run stopped by hand after two minutes, one merge: one merge in two
    minutes is 30 an hour, so a target of 20 'passes' though nothing at the repository's scale
    was ever shown."""
    start = 1_800_000_000.0
    folder = _folder_of(tmp_path, start=start, end=start + 120, ended="stopped by hand",
                        merged=[start + 100], opened=200)

    code = load_trial.report(folder, 20)

    text = (folder / "report.md").read_text()
    assert "ended: stopped by hand" in text
    assert code != 0 and "pass: " not in text, text.split("## Target")[-1]


# A trial stopped halfway.


def test_ctrl_c_during_a_tick_ends_the_tick_too(setup: Setup) -> None:
    setup.env["SHIPLINE_LOAD_TRIAL_TICK"] = str(_slow_tick(setup))
    trial = _popen(setup, "--hours", "1")
    pid = None
    try:
        _wait_for(lambda: (setup.root / "tick.pid").exists() and (setup.root / "tick.pid").read_text().strip())
        pid = int((setup.root / "tick.pid").read_text())
        trial.send_signal(signal.SIGINT)
        trial.communicate(timeout=60)

        # The trial wrote its report as stopped by hand...
        assert "ended: stopped by hand" in (setup.root / "trial" / "report.md").read_text()
        # ...but the tick it was running is still at work on the trial's repository.
        time.sleep(1)
        assert not _alive(pid), "the tick outlived the trial that ran it"
    finally:
        trial.kill()
        if pid and _alive(pid):
            os.killpg(pid, signal.SIGKILL)


def test_a_trial_killed_during_a_tick_can_still_report_what_it_measured(setup: Setup) -> None:
    setup.env["SHIPLINE_LOAD_TRIAL_TICK"] = str(_slow_tick(setup))
    trial = _popen(setup, "--hours", "1")
    pid = None
    try:
        _wait_for(lambda: (setup.root / "tick.pid").exists() and (setup.root / "tick.pid").read_text().strip())
        pid = int((setup.root / "tick.pid").read_text())
        trial.send_signal(signal.SIGTERM)
        trial.communicate(timeout=60)
    finally:
        trial.kill()
        if pid and _alive(pid):
            os.killpg(pid, signal.SIGKILL)

    again = setup.run("report", str(setup.root / "trial"))

    assert again.returncode == 0, again.stderr
    numbers = json.loads((setup.root / "trial" / "report.json").read_text())
    assert numbers["tickets"] == 10


def test_a_trial_stopped_while_it_opens_its_tickets_keeps_track_of_them(setup: Setup) -> None:
    """Opening 200 tickets takes ten minutes: a stop then leaves open drafts on the repository
    that the trial folder must name, or nothing can report, resume or close them."""
    trial = _popen(setup, "--hours", "1", "--open-seconds", "0.5")
    try:
        _wait_for(lambda: (setup.root / "github.json").exists()
                  and len(setup.github()["pulls"]) >= 3)
        trial.send_signal(signal.SIGINT)
        trial.communicate(timeout=60)
    finally:
        trial.kill()
    opened = {number for number, pull in setup.github()["pulls"].items() if pull["state"] == "open"}
    assert opened

    settings = json.loads((setup.root / "trial" / "trial.json").read_text())
    again = setup.run("report", str(setup.root / "trial"))

    assert opened <= set(settings["tickets"]), (
        f"open drafts {sorted(opened, key=int)} on the trial's repository; the trial folder names "
        f"{sorted(settings['tickets'])}; `report` says: {again.stderr.strip()}"
    )


def test_tickets_an_earlier_run_left_open_are_not_counted_as_this_run_s_starts(setup: Setup) -> None:
    (setup.root / "hold-starts").touch()
    first = tiny_run(setup, "--hours", "0.0005")
    assert first.returncode == 0, first.stdout + first.stderr
    left = {int(n) for n, pull in setup.github()["pulls"].items() if pull["state"] == "open"}
    assert len(left) == 10
    (setup.root / "hold-starts").unlink()
    (setup.root / "trial").rename(setup.root / "first-trial")

    second = tiny_run(setup, "--hours", "0.001")

    assert second.returncode == 0, second.stdout + second.stderr
    trial = setup.root / "trial"
    numbers = json.loads((trial / "report.json").read_text())
    started = [n for row in load_trial.Events(trial).read() if row["event"] == "tick"
               for n in row.get("started", [])]
    own = {int(n) for n in json.loads((trial / "trial.json").read_text())["tickets"]}
    assert numbers["starts"]["tickets"] == len([n for n in started if n in own]), (
        f"started {started}, of which {sorted(set(started) & left)} are the first run's tickets; "
        f"the report counts {numbers['starts']['tickets']} starts"
    )


# A stand-in GitHub that rate-limits.


def test_a_secondary_limit_while_the_tickets_open_does_not_lose_the_ones_opened(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After four pull requests GitHub refuses creation with its secondary limit, longer than
    the trial's three tries: the four are open on the repository; the trial must still know
    them."""
    import github_budget

    real = setup.bin / "gh-real"
    (setup.bin / "gh").rename(real)
    _program(
        setup.bin / "gh",
        "#!/bin/bash\n"
        'if [[ "$*" == *"-X POST repos/example/trial-app/pulls "* ]]; then\n'
        '  made=$(jq ".pulls | length" "$TRIAL_ROOT/github.json" 2>/dev/null || echo 0)\n'
        '  if (( made >= 4 )); then\n'
        '    echo "gh $*" >> "$TRIAL_ROOT/calls.log"\n'
        '    echo "HTTP 403: You have exceeded a secondary rate limit. Please wait a few minutes'
        ' before you try again." >&2\n'
        "    exit 1\n"
        "  fi\n"
        "fi\n"
        f'exec {real} "$@"\n',
    )
    for key, value in setup.env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(load_trial, "RETRY_SECONDS", 0)
    monkeypatch.setattr(github_budget, "delay", lambda *_, **__: 0)
    monkeypatch.chdir(setup.root)

    code = load_trial.main(["run", "--repository", REPOSITORY, "--checkout", str(setup.checkout),
                            "--folder", str(setup.root / "trial"), *TRIAL_ARGS, "--hours", "0.01"])

    assert code == 2
    opened = {n for n, pull in setup.github()["pulls"].items() if pull["state"] == "open"}
    assert opened == {"1", "2", "3", "4"}
    settings = json.loads((setup.root / "trial" / "trial.json").read_text())
    assert opened <= set(settings["tickets"]), (
        f"four drafts open on the repository, the trial folder names {sorted(settings['tickets'])}"
    )


# The owner's account or another repository reached by mistake.


def test_a_tick_longer_than_five_minutes_still_reads_the_trial_s_unused_usage(tmp_path: Path) -> None:
    """The trial writes its 0% usage file once, as each tick starts. `usage` trusts that file for
    5 minutes; a tick at load runs longer (the trial allows 15). Past that, `usage` must not ask
    Anthropic with the owner's own sign-in, nor read the owner's real figures."""
    folder = tmp_path / "trial"
    folder.mkdir()
    usage = load_trial._usage(folder)
    then = time.time() - 301
    os.utime(usage, (then, then))
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "owner-sign-in"}}))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(checkout)], check=True)
    (checkout / "shipline.json").write_text(
        json.dumps({"repository": REPOSITORY, "session_prefix": "trial"}))
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    asked = tmp_path / "asked-anthropic"
    resets = datetime.fromtimestamp(time.time() + 3600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _program(
        bin_folder / "curl",
        "#!/bin/bash\n"
        f'echo "$*" >> {asked}\n'
        f"cat >> {asked}\n"
        f'echo \'{{"five_hour":{{"utilization":97,"resets_at":"{resets}"}},'
        f'"seven_day":{{"utilization":60,"resets_at":"{resets}"}}}}\'\n',
    )
    env = {
        "PATH": f"{bin_folder}:{os.path.dirname(sys.executable)}:{os.environ['PATH']}",
        "HOME": str(home),
        "SHIPLINE_REPO": str(checkout),
        "WORKFLOW_USAGE_CACHE": str(usage),
        "LANG": "C.UTF-8",
    }

    done = subprocess.run(["bash", str(SCRIPTS / "usage")], env=env, capture_output=True,
                          text=True, timeout=30, check=False)

    said = asked.read_text() if asked.exists() else ""
    assert "owner-sign-in" not in said and "anthropic" not in said, (
        f"usage asked: {said.splitlines()[:1]} and printed {done.stdout.split()[:2]}"
    )
    assert done.stdout.split()[:2] == ["five_hour", "0"], done.stdout


def test_a_mistyped_repository_beside_a_trial_s_checkout_gets_no_write(setup: Setup) -> None:
    """The checkout is a trial's; `--repository` names another, real repository (a typo). The
    trial refuses it, but only after it has written to it."""
    seeded = tiny_run(setup, "--hours", "0.0005")
    assert seeded.returncode == 0, seeded.stdout + seeded.stderr
    (setup.root / "trial").rename(setup.root / "first-trial")
    real = setup.bin / "gh-real"
    (setup.bin / "gh").rename(real)
    _program(
        setup.bin / "gh",
        "#!/bin/bash\n"
        'if [[ "$*" == *"repos/example/real-app"* ]]; then\n'
        '  echo "gh $*" >> "$TRIAL_ROOT/real-app.log"\n'
        '  if [[ "$*" == *contents* ]]; then echo "HTTP 404: Not Found" >&2; exit 1; fi\n'
        '  echo "{}"; exit 0\n'
        "fi\n"
        f'exec {real} "$@"\n',
    )

    done = setup.run(
        "run", "--repository", "example/real-app", "--checkout", str(setup.checkout),
        "--folder", str(setup.root / "trial"), *TRIAL_ARGS, "--hours", "0.001",
    )

    assert done.returncode == 2, done.stdout + done.stderr
    log = setup.root / "real-app.log"
    calls = log.read_text().splitlines() if log.exists() else []
    writes = [line for line in calls if "-X POST" in line or "-X PATCH" in line]
    assert writes == [], f"written to the other repository before it was refused: {writes}"


def test_every_claude_the_scripts_call_is_answered_by_the_stand_in(setup: Setup) -> None:
    """The tick's and the sessions' forms of `claude`, run with the tick's PATH: a `claude`
    later on the PATH, as the owner's own would be, is never reached, and none of them hangs."""
    done = tiny_run(setup, "--hours", "0.0005")
    assert done.returncode == 0, done.stdout + done.stderr
    trial = setup.root / "trial"
    owner = setup.root / "owner-bin"
    owner.mkdir()
    reached = setup.root / "owner-claude-reached"
    _program(owner / "claude", f"#!/bin/bash\ntouch {reached}\n")
    env = {**setup.env, "PATH": f"{trial / 'bin'}:{owner}:{setup.env['PATH']}",
           "WORKFLOW_SESSION": "trial-wake"}
    forms = [
        ["agents", "--json"],
        ["-p", "--model", "claude-haiku-5-5", "--setting-sources", "", "a message to the orchestrator"],
        ["-p", "--tools", "", "Which files does this change? files/x/ticket-001.txt"],
        ["--effort", "low", "--cloud", "Implement pull request 1"],
    ]
    for words in forms:
        subprocess.run(["claude", *words], env=env, cwd=setup.checkout, capture_output=True,
                       text=True, timeout=30, stdin=subprocess.DEVNULL, check=False)

    assert not reached.exists()
    assert "--cloud" in (SCRIPTS / "session").read_text()


# The report at its edges.


def _numbers(start: float, end: float, merged: list[float | None], ready: dict[int, float]) -> dict:
    events = [{"at": start - 30, "event": "ticket-opened", "number": n, "shared": False}
              for n in range(1, len(merged) + 1)]
    events += [{"at": at, "event": "ready", "number": n} for n, at in ready.items()]
    events += [{"at": start + 1, "event": "tick", "exit": 0, "seconds": 1, "started": []}]
    pulls = [{"number": n, "merged_at": at} for n, at in enumerate(merged, 1)]
    return load_trial.measure(events, start=start, end=end, pulls=pulls, requests=[], runs=[],
                              worker_seconds=600, reviewer_seconds=300, tick_seconds=180)


def test_a_run_with_no_merge_reports_none_and_fails() -> None:
    start = 1_800_000_000.0
    numbers = _numbers(start, start + 7200, [None, None], {1: start + 600})

    text = load_trial.render(numbers, REPOSITORY, 20)

    assert numbers["merges"] == 0 and numbers["merges_per_hour"] == 0
    assert numbers["ready_to_merged"] == {"count": 0, "median": None, "worst": None,
                                          "waiting": 1, "waiting_longest": 6600.0}
    assert numbers["ci"]["per_merge"] is None
    assert "Median none, worst none, of 0 merged" in text
    assert "fail: 0.0 merges an hour against a target of 20" in text


def test_one_merge_is_its_own_median_and_worst() -> None:
    start = 1_800_000_000.0
    numbers = _numbers(start, start + 3600, [start + 900], {1: start + 600})

    assert numbers["ready_to_merged"]["median"] == numbers["ready_to_merged"]["worst"] == 300
    assert numbers["merges_per_hour"] == 1
    assert [half["merges"] for half in numbers["halves"]] == [1, 0]


def test_a_run_past_midnight_puts_each_merge_in_its_half_hour() -> None:
    start = datetime(2026, 12, 8, 23, 40, 0, tzinfo=UTC).timestamp()
    midnight = datetime(2026, 12, 9, 0, 0, 0, tzinfo=UTC).timestamp()
    merged = [midnight - 1, midnight + 1, start + 1800, start + 7200, start + 7201]
    numbers = _numbers(start, start + 7200, merged, {n: start + 60 for n in range(1, 6)})

    assert numbers["merges"] == 4  # the last one is after the run's end
    assert [half["merges"] for half in numbers["halves"]] == [2, 1, 0, 1]
    assert numbers["merges_per_hour"] == 2
    text = load_trial.render(numbers, REPOSITORY, None)
    assert "2026-12-08 23:40 to 2026-12-09 01:40 UTC, 2.00 hours" in text
    assert "| 23:40 | 00:10 | 2 | 4.0 |" in text and "| 01:10 | 01:40 | 1 | 2.0 |" in text


def test_a_merge_in_the_run_s_first_second_is_counted_and_never_before_it() -> None:
    start = 1_800_000_000.7
    numbers = _numbers(start, start + 3600, [1_800_000_000.0, 1_799_999_999.0], {})

    assert numbers["merges"] == 1
    assert numbers["halves"][0]["merges"] == 1


def test_ready_to_merged_is_never_negative() -> None:
    """A conflict or fix round marks a ticket ready again; a merge between two readies keeps
    to the ready before it."""
    start = 1_800_000_000.0
    numbers = _numbers(start, start + 3600, [start + 1000], {1: start + 400})
    later = load_trial.measure(
        [*[{"at": start - 30, "event": "ticket-opened", "number": 1, "shared": False}],
         {"at": start + 400, "event": "ready", "number": 1},
         {"at": start + 1200, "event": "ready", "number": 1}],
        start=start, end=start + 3600, pulls=[{"number": 1, "merged_at": start + 1000}],
        requests=[], runs=[],
    )

    assert numbers["ready_to_merged"]["median"] == 600
    assert later["ready_to_merged"]["worst"] == 600


# What it costs.


def test_the_stand_ins_make_the_github_calls_the_docs_say(setup: Setup) -> None:
    """docs/load-trial.md: two calls for a worker, five or more for a reviewer (its handoff's
    own besides), and the trial's own about one a ticket and one a tick."""
    done = tiny_run(setup, "--hours", "0.05")
    assert done.returncode == 0, done.stdout + done.stderr

    calls = setup.calls("gh ")
    worker = [line for line in calls if line.endswith('"\\(.state) \\(.draft)"')
              or line.startswith("gh pr ready")]
    reviewer = [line for line in calls if "check-runs" in line or "/reviews" in line
                or line.endswith('"\\(.state) \\(.head.sha)"')]
    ticks = len(setup.calls("tick"))
    own = [line for line in calls if line.startswith("gh api") and line not in worker + reviewer]

    assert len(worker) == 2 * 10
    assert len(reviewer) >= 4 * 10
    # Ten creations, the marker and the label, one open list a tick, and a few at the end.
    assert len(own) <= 10 + 2 + ticks + 4, own


def test_shipline_load_trial_report_runs_through_the_launcher(setup: Setup) -> None:
    done = tiny_run(setup, "--hours", "0.0005")
    assert done.returncode == 0, done.stdout + done.stderr

    again = subprocess.run(["bash", str(LAUNCHER), "load-trial", "report", str(setup.root / "trial")],
                           env=setup.env, capture_output=True, text=True, timeout=60, check=False)

    assert again.returncode == 0, again.stderr
