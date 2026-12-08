"""`install-timer` makes systemd run the tick every 3 minutes and creates the two labels."""

import shutil
import subprocess
from pathlib import Path

import pytest
from workflow_harness import SCRIPTS, Workflow, install_shipline, make_workflow, neighbour


@pytest.fixture
def workflow(workflow: Workflow) -> Workflow:
    """Installed from a Shipline checkout of its own, as a repository installs it."""
    install_shipline(workflow)
    return workflow


# The repository's units, named after it on GitHub (`.github/runner/settings.sh`).
_UNIT = "shipline-tick-example-org-example-app"


def _units(workflow: Workflow) -> Path:
    return Path(workflow.env["HOME"]) / ".config" / "systemd" / "user"


def test_the_service_runs_the_tick_of_the_main_checkout(workflow: Workflow) -> None:
    done = workflow.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    service = (_units(workflow) / f"{_UNIT}.service").read_text().splitlines()
    assert "Type=oneshot" in service
    assert f"WorkingDirectory={workflow.repo}" in service
    assert f'Environment="SHIPLINE_REPO={workflow.repo}"' in service
    assert f'ExecStart="{workflow.home}/bin/shipline" tick' in service


def test_the_service_finds_the_same_programs_as_the_one_who_installed_it(
    workflow: Workflow,
) -> None:
    """systemd gives a service a short `PATH` without `gh`, `claude` or the repository's tools."""
    workflow.run_script("install-timer")

    service = (_units(workflow) / f"{_UNIT}.service").read_text().splitlines()
    assert f'Environment="PATH={workflow.env["PATH"]}"' in service


def test_the_service_looks_for_sessions_where_the_one_who_installed_it_keeps_them(
    workflow: Workflow,
) -> None:
    """Without it the tick would see no session and start a second worker for each draft."""
    workflow.run_script("install-timer")

    service = (_units(workflow) / f"{_UNIT}.service").read_text().splitlines()
    assert f'Environment="TMUX_TMPDIR={workflow.env["TMUX_TMPDIR"]}"' in service


def test_the_service_names_no_folder_of_sockets_when_the_default_one_is_used(
    workflow: Workflow,
) -> None:
    env = {key: value for key, value in workflow.env.items() if key != "TMUX_TMPDIR"}
    workflow.env.clear()
    workflow.env.update(env)

    workflow.run_script("install-timer")

    assert "TMUX_TMPDIR" not in (_units(workflow) / f"{_UNIT}.service").read_text()


def test_the_service_leaves_the_sessions_it_started_running(workflow: Workflow) -> None:
    """By default systemd ends every process a service leaves behind, the workers included."""
    workflow.run_script("install-timer")

    service = (_units(workflow) / f"{_UNIT}.service").read_text().splitlines()
    assert "KillMode=process" in service


def test_the_service_tags_its_lines_with_the_identifier_the_journal_export_names(
    workflow: Workflow,
) -> None:
    """systemd would tag them `shipline`, after the launcher, and `journalctl -t tick` would
    find none of a child's lines that journald keeps without the unit's fields."""
    workflow.run_script("install-timer")

    service = (_units(workflow) / f"{_UNIT}.service").read_text().splitlines()
    assert "SyslogIdentifier=tick" in service
    compare = SCRIPTS.parents[1] / "tools" / "compare-shadow"
    help_text = subprocess.run(
        ["python3", str(compare), "--help"], capture_output=True, text=True, timeout=60, check=True
    ).stdout
    for export in (help_text, (SCRIPTS / "README.md").read_text(), compare.read_text()):
        assert "journalctl --user -t tick " in export


def test_the_timer_fires_every_3_minutes(workflow: Workflow) -> None:
    workflow.run_script("install-timer")

    timer = (_units(workflow) / f"{_UNIT}.timer").read_text().splitlines()
    assert "OnCalendar=*:0/3" in timer
    assert "AccuracySec=10s" in timer
    assert "WantedBy=timers.target" in timer


def test_the_timer_is_loaded_and_switched_on(workflow: Workflow) -> None:
    workflow.run_script("install-timer")

    assert workflow.calls("systemctl") == [
        "systemctl --user daemon-reload",
        f"systemctl --user enable --now {_UNIT}.timer",
    ]


def test_the_units_go_where_the_owner_keeps_his_configuration(workflow: Workflow) -> None:
    elsewhere = workflow.root / "config"

    workflow.run_script("install-timer", env={"XDG_CONFIG_HOME": str(elsewhere)})

    assert (elsewhere / "systemd" / "user" / f"{_UNIT}.timer").is_file()
    assert not _units(workflow).exists()


def test_installing_from_a_worktree_still_points_at_the_main_checkout(workflow: Workflow) -> None:
    worktree = workflow.add_worktree(7)

    done = workflow.run_script("install-timer", cwd=worktree)

    assert done.returncode == 0, done.stderr
    service = (_units(workflow) / f"{_UNIT}.service").read_text().splitlines()
    assert f"WorkingDirectory={workflow.repo}" in service
    assert f'Environment="SHIPLINE_REPO={workflow.repo}"' in service


def test_both_labels_are_created_when_they_are_missing(workflow: Workflow) -> None:
    (workflow.state / "labels").write_text("bug\n")

    done = workflow.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    assert (workflow.state / "labels").read_text().splitlines() == ["bug", "workflow", "audited"]


def test_a_label_that_exists_is_not_created_again(workflow: Workflow) -> None:
    (workflow.state / "labels").write_text("workflow\n")

    workflow.run_script("install-timer")

    created = [call.split()[3] for call in workflow.calls("gh label create")]
    assert created == ["audited"]


def test_a_label_with_a_longer_name_does_not_count_as_the_label(workflow: Workflow) -> None:
    (workflow.state / "labels").write_text("workflow-old\nnot-audited\n")

    workflow.run_script("install-timer")

    assert (workflow.state / "labels").read_text().splitlines()[2:] == ["workflow", "audited"]


def test_the_labels_are_created_with_a_colour_and_what_they_mean(workflow: Workflow) -> None:
    workflow.run_script("install-timer")

    assert workflow.calls("gh label create") == [
        "gh label create workflow --color 1D76DB --description "
        "Picked up by the workflow: gets a worker, a review and a merge",
        "gh label create audited --color 0E8A16 --description Its audit left nothing open",
    ]


def test_nothing_is_installed_when_the_labels_cannot_be_read(workflow: Workflow) -> None:
    (workflow.state / "fail-gh-labels").touch()

    done = workflow.run_script("install-timer")

    assert done.returncode != 0
    assert "cannot read the labels" in done.stderr
    assert workflow.calls("gh label create") == []
    assert workflow.calls("systemctl") == []
    assert not _units(workflow).exists()


def test_nothing_is_installed_when_a_label_cannot_be_created(workflow: Workflow) -> None:
    (workflow.state / "fail-gh-label-create").touch()

    done = workflow.run_script("install-timer")

    assert done.returncode != 0
    assert workflow.calls("systemctl") == []
    assert not _units(workflow).exists()


def test_a_percent_sign_in_the_path_reaches_the_tick_as_it_is(workflow: Workflow) -> None:
    """systemd reads `%` as the start of a placeholder; doubled, it stands for itself."""
    path = workflow.env["PATH"] + ":/opt/100%/bin"

    workflow.run_script("install-timer", env={"PATH": path})

    service = (_units(workflow) / f"{_UNIT}.service").read_text()
    assert ":/opt/100%%/bin" in service


_ANALYZE = shutil.which("systemd-analyze")
# Environment prerequisite: systemd-analyze must be installed to verify systemd units.
_needs_systemd = pytest.mark.skipif(_ANALYZE is None, reason="systemd-analyze is not installed")  # noqa: TID251


@_needs_systemd
def test_systemd_reads_the_timer_as_every_3_minutes(workflow: Workflow) -> None:
    workflow.run_script("install-timer")
    timer = (_units(workflow) / f"{_UNIT}.timer").read_text().splitlines()
    calendar = next(line for line in timer if line.startswith("OnCalendar=")).split("=", 1)[1]

    read = subprocess.run(
        [str(_ANALYZE), "calendar", calendar], capture_output=True, text=True, check=False
    )

    assert read.returncode == 0, read.stderr
    assert "Normalized form: *-*-* *:00/3:00" in read.stdout


@_needs_systemd
def test_systemd_finds_nothing_wrong_in_the_units(workflow: Workflow) -> None:
    workflow.run_script("install-timer")
    units = _units(workflow)

    read = subprocess.run(
        [
            str(_ANALYZE),
            "--user",
            "verify",
            str(units / f"{_UNIT}.service"),
            str(units / f"{_UNIT}.timer"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    # Faults of other units on the machine are printed too. CI keeps the test's folder on a
    # drive that runs no programs, which is not a fault of the unit.
    about_ours = [
        line
        for line in (read.stdout + read.stderr).splitlines()
        if _UNIT in line and "is not executable" not in line
    ]
    assert about_ours == []


def test_a_checkout_in_a_folder_with_a_space_and_a_percent_sign_still_gets_its_tick(
    workflow: Workflow, tmp_path: Path
) -> None:
    """systemd splits a command at a space and reads `%` as the start of a placeholder."""
    odd = make_workflow(tmp_path / "my code 100%", workflow.bin)
    install_shipline(odd)

    done = odd.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    service = (_units(odd) / f"{_UNIT}.service").read_text().splitlines()
    escaped = str(odd.repo).replace("%", "%%")
    launcher = str(odd.home).replace("%", "%%") + "/bin/shipline"
    assert f"WorkingDirectory={escaped}" in service
    assert f'Environment="SHIPLINE_REPO={escaped}"' in service
    assert f'ExecStart="{launcher}" tick' in service


@_needs_systemd
def test_systemd_finds_nothing_wrong_with_a_checkout_in_an_odd_folder(
    workflow: Workflow, tmp_path: Path
) -> None:
    odd = make_workflow(tmp_path / "my code 100%", workflow.bin)
    install_shipline(odd)
    odd.run_script("install-timer")

    read = subprocess.run(
        [str(_ANALYZE), "--user", "verify", str(_units(odd) / f"{_UNIT}.service")],
        capture_output=True,
        text=True,
        check=False,
    )

    about_ours = [
        line
        for line in (read.stdout + read.stderr).splitlines()
        if _UNIT in line and "is not executable" not in line
    ]
    assert about_ours == []


def _other(workflow: Workflow, programs_folder: Path) -> Workflow:
    """A second repository on the same machine, installed from a Shipline checkout of its own."""
    other = neighbour(workflow, workflow.root / "other", programs_folder)
    install_shipline(other)
    return other


def _shipline_unit_of_before(workflow: Workflow) -> None:
    """The units an older Shipline wrote for this repository: `workflow-tick`."""
    units = _units(workflow)
    units.mkdir(parents=True, exist_ok=True)
    (units / "workflow-tick.service").write_text(
        "[Service]\nType=oneshot\n"
        f"WorkingDirectory={workflow.repo}\n"
        f'Environment="SHIPLINE_REPO={workflow.repo}"\n'
        f'ExecStart="{workflow.home}/bin/shipline" tick\n'
    )
    (units / "workflow-tick.timer").write_text("[Timer]\nOnCalendar=*:0/3\n")


def test_a_second_repository_s_install_leaves_the_first_one_s_timer_alone(
    workflow: Workflow, programs_folder: Path
) -> None:
    other = _other(workflow, programs_folder)
    assert workflow.run_script("install-timer").returncode == 0
    first = (_units(workflow) / f"{_UNIT}.service").read_text()

    done = other.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    assert (_units(workflow) / f"{_UNIT}.service").read_text() == first
    assert (_units(workflow) / f"{_UNIT}.timer").is_file()
    second = (_units(workflow) / "shipline-tick-example-org-other-app.service").read_text()
    assert f'Environment="SHIPLINE_REPO={other.repo}"' in second.splitlines()
    assert other.calls("systemctl") == [
        "systemctl --user daemon-reload",
        "systemctl --user enable --now shipline-tick-example-org-other-app.timer",
    ]


def test_an_installation_of_before_moves_to_the_new_names_without_a_gap(
    workflow: Workflow,
) -> None:
    """The new timer runs before the old one stops, so no tick is missed between."""
    _shipline_unit_of_before(workflow)

    done = workflow.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    assert workflow.calls("systemctl") == [
        "systemctl --user daemon-reload",
        f"systemctl --user enable --now {_UNIT}.timer",
        "systemctl --user disable --now workflow-tick.timer",
        "systemctl --user daemon-reload",
    ]
    assert not (_units(workflow) / "workflow-tick.service").exists()
    assert not (_units(workflow) / "workflow-tick.timer").exists()
    assert (_units(workflow) / f"{_UNIT}.timer").is_file()
    assert list(_units(workflow).glob("*.before-shipline")) == []


def test_an_installation_of_before_keeps_working_until_it_is_installed_again(
    workflow: Workflow,
) -> None:
    _shipline_unit_of_before(workflow)
    before = (_units(workflow) / "workflow-tick.service").read_text()

    done = workflow.shipline("tick")

    assert done.returncode == 0, done.stderr
    assert (_units(workflow) / "workflow-tick.service").read_text() == before
    assert workflow.calls("systemctl") == []


def test_the_units_of_before_of_another_repository_are_left_alone(
    workflow: Workflow, programs_folder: Path
) -> None:
    other = _other(workflow, programs_folder)
    _shipline_unit_of_before(workflow)
    before = (_units(workflow) / "workflow-tick.service").read_text()

    done = other.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    assert (_units(workflow) / "workflow-tick.service").read_text() == before
    assert "workflow-tick" not in "\n".join(other.calls("systemctl"))


def test_a_new_installation_records_a_session_prefix_from_its_repository_s_name(
    workflow: Workflow,
) -> None:
    done = workflow.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    assert (workflow.repo / ".local/workflow/session-prefix").read_text() == "exampleapp\n"


def test_an_installation_of_before_keeps_its_unprefixed_session_names(workflow: Workflow) -> None:
    _shipline_unit_of_before(workflow)

    workflow.run_script("install-timer")

    assert not (workflow.repo / ".local/workflow/session-prefix").exists()


def test_an_installation_that_has_run_here_before_keeps_its_unprefixed_session_names(
    workflow: Workflow,
) -> None:
    (workflow.repo / ".local/workflow").mkdir(parents=True)

    workflow.run_script("install-timer")

    assert not (workflow.repo / ".local/workflow/session-prefix").exists()


def test_an_installation_whose_sessions_have_worktrees_keeps_its_unprefixed_session_names(
    workflow: Workflow,
) -> None:
    """A session that runs from a worktree keeps its name, and the installation still sees it."""
    workflow.add_worktree(7)
    workflow.running("ticket-7")

    workflow.run_script("install-timer")

    assert not (workflow.repo / ".local/workflow/session-prefix").exists()
    listed = workflow.run("list")
    assert [line.split()[0] for line in listed.stdout.splitlines()] == ["ticket-7"]


def test_a_session_prefix_named_in_shipline_json_is_not_recorded(workflow: Workflow) -> None:
    config = workflow.repo / "shipline.json"
    config.write_text(config.read_text().replace("{", '{"session_prefix": "app",', 1))

    workflow.run_script("install-timer")

    assert not (workflow.repo / ".local/workflow/session-prefix").exists()


def test_a_second_repository_of_the_same_name_gets_a_prefix_of_its_own(
    workflow: Workflow, programs_folder: Path
) -> None:
    other = neighbour(workflow, workflow.root / "other", programs_folder, "other-org/example-app")
    install_shipline(other)
    assert workflow.run_script("install-timer").returncode == 0

    done = other.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    assert (other.repo / ".local/workflow/session-prefix").read_text() == "exampleapp2\n"


def test_the_prefix_of_another_installation_is_read_with_its_own_configuration(
    workflow: Workflow, programs_folder: Path
) -> None:
    """The first names its prefix in a configuration file of its own; the second, installed
    without it, still sees that prefix as taken."""
    other = neighbour(workflow, workflow.root / "other", programs_folder, "other-org/example-app")
    install_shipline(other)
    named = workflow.root / "first.json"
    named.write_text(
        (workflow.repo / "shipline.json").read_text().replace("{", '{"session_prefix": "exampleapp",', 1)
    )
    assert workflow.run_script("install-timer", env={"SHIPLINE_CONFIG": str(named)}).returncode == 0
    assert not (workflow.repo / ".local/workflow/session-prefix").exists()

    done = other.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    assert (other.repo / ".local/workflow/session-prefix").read_text() == "exampleapp2\n"


def _same_named(workflow: Workflow, programs_folder: Path) -> Workflow:
    other = neighbour(workflow, workflow.root / "other", programs_folder, "other-org/example-app")
    install_shipline(other)
    return other


def test_a_repository_installed_again_derives_a_new_prefix_when_a_neighbour_has_its_own(
    workflow: Workflow, programs_folder: Path
) -> None:
    """Uninstalled, it keeps its record; a neighbour of the same name took the prefix since."""
    other = _same_named(workflow, programs_folder)
    assert workflow.run_script("install-timer").returncode == 0
    assert workflow.run_script("uninstall").returncode == 0
    assert other.run_script("install-timer").returncode == 0
    assert (other.repo / ".local/workflow/session-prefix").read_text() == "exampleapp\n"

    done = workflow.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    assert (workflow.repo / ".local/workflow/session-prefix").read_text() == "exampleapp2\n"
    assert "the sessions of other-org/example-app are named exampleapp-ticket-N too" in done.stdout
    assert "exampleapp2-ticket-N" in done.stdout
    assert (_units(workflow) / f"{_UNIT}.timer").is_file()


def test_a_repository_installed_again_with_worktrees_keeps_its_prefix_and_is_refused(
    workflow: Workflow, programs_folder: Path
) -> None:
    """A session may still run under the old name: renamed, its own tick would not see it."""
    other = _same_named(workflow, programs_folder)
    assert workflow.run_script("install-timer").returncode == 0
    assert workflow.run_script("uninstall").returncode == 0
    assert other.run_script("install-timer").returncode == 0
    workflow.add_worktree(7)

    done = workflow.run_script("install-timer")

    assert done.returncode != 0
    assert "other-org/example-app" in done.stderr
    assert ".claude/worktrees" in done.stderr
    assert (workflow.repo / ".local/workflow/session-prefix").read_text() == "exampleapp\n"
    assert not (_units(workflow) / f"{_UNIT}.timer").exists()


def test_a_repository_beside_another_s_own_timer_of_before_gets_a_prefix(
    workflow: Workflow, programs_folder: Path
) -> None:
    """That timer runs the other repository's own copy of the scripts, unprefixed."""
    other = _same_named(workflow, programs_folder)
    units = _units(workflow)
    units.mkdir(parents=True, exist_ok=True)
    (units / "workflow-tick.service").write_text(
        f"[Service]\nWorkingDirectory={workflow.root / 'elsewhere'}\n"
        "ExecStart=scripts/workflow/tick\n"
    )
    (other.repo / ".local/workflow").mkdir(parents=True)

    done = other.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    assert (other.repo / ".local/workflow/session-prefix").read_text() == "exampleapp\n"
    assert (units / "workflow-tick.service").exists()


def test_an_unprefixed_repository_beside_an_unprefixed_installation_gets_a_prefix(
    workflow: Workflow, programs_folder: Path
) -> None:
    """Two installations without a prefix would share every session name."""
    other = _same_named(workflow, programs_folder)
    (workflow.repo / ".local/workflow").mkdir(parents=True)
    assert workflow.run_script("install-timer").returncode == 0
    assert not (workflow.repo / ".local/workflow/session-prefix").exists()
    (other.repo / ".local/workflow").mkdir(parents=True)

    done = other.run_script("install-timer")

    assert done.returncode == 0, done.stderr
    assert (other.repo / ".local/workflow/session-prefix").read_text() == "exampleapp\n"


def test_a_session_prefix_named_in_shipline_json_that_a_neighbour_has_is_refused(
    workflow: Workflow, programs_folder: Path
) -> None:
    other = _same_named(workflow, programs_folder)
    assert workflow.run_script("install-timer").returncode == 0
    config = other.repo / "shipline.json"
    config.write_text(config.read_text().replace("{", '{"session_prefix": "exampleapp",', 1))

    done = other.run_script("install-timer")

    assert done.returncode != 0
    assert "session_prefix" in done.stderr
    assert "example-org/example-app" in done.stderr
    assert not (_units(other) / "shipline-tick-other-org-example-app.service").exists()
    assert not (other.repo / ".local/workflow/session-prefix").exists()


def test_two_installs_at_the_same_moment_both_finish_and_link_the_launcher(
    workflow: Workflow, programs_folder: Path
) -> None:
    """Started together, before the link `~/.local/bin/shipline` exists."""
    other = _same_named(workflow, programs_folder)
    meet = workflow.root / "meet"
    meet.mkdir()
    for made in (workflow, other):
        real = made.bin / "gh.real"
        (made.bin / "gh").rename(real)
        made.fake(
            "gh",
            "#!/bin/bash\n"
            f'touch "{meet}/reached-$$"\n'
            # Both meet here, or the test fails: never passes without the overlap.
            "for _ in $(seq 3000); do\n"
            f'  [ "$(ls "{meet}" | wc -l)" -ge 2 ] && exec "{real}" "$@"\n'
            "  /bin/sleep 0.02\n"
            "done\n"
            "echo 'the other install never came' >&2\n"
            "exit 1\n",
        )
    running = [
        subprocess.Popen(
            ["bash", str(made.script.parent / "install-timer")],
            cwd=made.repo,
            env=made.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for made in (workflow, other)
    ]
    outputs = [process.communicate(timeout=120)[0] for process in running]

    assert [process.returncode for process in running] == [0, 0], outputs
    assert (Path(workflow.env["HOME"]) / ".local/bin/shipline").is_symlink()
    prefixes = {
        (made.repo / ".local/workflow/session-prefix").read_text() for made in (workflow, other)
    }
    assert prefixes == {"exampleapp\n", "exampleapp2\n"}


def test_uninstall_switches_off_only_its_own_repository_s_timer(
    workflow: Workflow, programs_folder: Path
) -> None:
    other = _other(workflow, programs_folder)
    assert workflow.run_script("install-hooks").returncode == 0
    assert workflow.run_script("install-timer").returncode == 0
    assert other.run_script("install-timer").returncode == 0
    settings = Path(workflow.env["HOME"]) / ".claude" / "settings.json"
    hooks = settings.read_text()

    done = other.shipline("uninstall", "--repo", str(other.repo), cwd=workflow.root)

    assert done.returncode == 0, done.stderr
    assert not (_units(workflow) / "shipline-tick-example-org-other-app.service").exists()
    assert not (_units(workflow) / "shipline-tick-example-org-other-app.timer").exists()
    assert (_units(workflow) / f"{_UNIT}.service").is_file()
    assert (_units(workflow) / f"{_UNIT}.timer").is_file()
    assert other.calls("systemctl")[-2:] == [
        "systemctl --user disable --now shipline-tick-example-org-other-app.timer",
        "systemctl --user daemon-reload",
    ]
    # The hooks serve the repository still installed.
    assert settings.read_text() == hooks
    assert (Path(workflow.env["HOME"]) / ".local/bin/shipline").is_symlink()


def test_uninstall_of_the_last_repository_takes_the_hooks_off_too(workflow: Workflow) -> None:
    assert workflow.run_script("install-hooks").returncode == 0
    assert workflow.run_script("install-timer").returncode == 0

    done = workflow.shipline("uninstall")

    assert done.returncode == 0, done.stderr
    assert not (_units(workflow) / f"{_UNIT}.service").exists()
    settings = Path(workflow.env["HOME"]) / ".claude" / "settings.json"
    assert "notify" not in settings.read_text()
    assert not (Path(workflow.env["HOME"]) / ".local/bin/shipline").exists()


def test_uninstall_takes_off_an_installation_of_before(workflow: Workflow) -> None:
    _shipline_unit_of_before(workflow)

    done = workflow.shipline("uninstall")

    assert done.returncode == 0, done.stderr
    assert not (_units(workflow) / "workflow-tick.service").exists()
    assert workflow.calls("systemctl") == [
        "systemctl --user disable --now workflow-tick.timer",
        "systemctl --user daemon-reload",
    ]
