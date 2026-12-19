"""Breaking tests for pull request 134, round five.

Round five decides which files a `data.paths` glob matches are data only and which are code
that reads what it names: a closed list of languages loaded by module (Go, TypeScript and
JavaScript, `.py`, `.rb` and the like) and CI workflows are readers, every other file in a data
glob stays data. It also places, in the job matrix, a changed data file that nothing names but
that a graph holds (a loader, an embedded file) through that graph.

These tests push on:

- a reader that `data.readers` declares explicitly, but that a data glob also matches: a seed
  script, an SQL seed or a Makefile beside the scenarios. The docs give `data.readers` as the
  way to declare a reader that lists a folder;
- a Dockerfile beside the scenarios that copies one in, which the docs list as a reader;
- the new graph placement at its edges: an embedded file deleted, an embedded file in a
  package no test imports, and controls;
- two selections at once.

Fixture repositories come from `selection_break_134.py`; Go runs for real when installed.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from workflow.selection_break_134 import Repo, _names, needs_go

REPOSITORY = "example-org/example-app"


# 1. A reader `data.readers` declares, that a data glob also matches.


_SEED = {
    "seed.sh": "#!/bin/sh\nfor f in fixtures/*.json; do load \"$f\"; done\n",
    "seed.sql": "-- loads every scenario in the folder\nSELECT load_all('fixtures');\n",
    "Makefile": "seed:\n\tfor f in $(wildcard fixtures/*.json); do load $$f; done\n",
}


def _declared_repo(tmp_path: Path, reader: str, *, inside: bool = True) -> tuple[Repo, str]:
    """`fixtures/` holds the scenario `basic.json`. A seed reader lists the folder, so it is
    declared in `data.readers`. `api/check.py` names the scenario as well, so the change has
    another reader that reaches a job of its own."""
    folder = "fixtures" if inside else "tools"
    path = f"{folder}/{reader}"
    files = {
        "fixtures/basic.json": '{"a":1}\n',
        path: _SEED[reader],
        "api/check.py": 'SCENARIO = "basic.json"\n',
    }
    return Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "data": {"paths": ["fixtures/**"], "readers": {"fixtures/*.json": [path]}},
        "jobs": {
            "CI: seed": {"paths": [path]},
            "CI: api": {"paths": ["api/**"]},
            "CI: image": {"paths": ["image/**"], "image": "example-app"},
        },
    }), path


@pytest.mark.parametrize("reader", sorted(_SEED))
def test_a_declared_reader_outside_the_data_glob_is_a_reader(tmp_path: Path, reader: str) -> None:
    """The control: a declared reader outside the glob reads the scenario and keeps its job."""
    made, path = _declared_repo(tmp_path, reader, inside=False)
    base = made.git("rev-parse", "HEAD")
    made.commit({"fixtures/basic.json": '{"a":2}\n'})
    data = made.answer("data", base)
    assert data["whole"] or path in data["tests"], data
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: seed" in _names(plan), plan


@pytest.mark.parametrize("reader", sorted(_SEED))
def test_a_declared_reader_inside_the_data_glob_is_still_a_reader(tmp_path: Path, reader: str) -> None:
    """Done 3: data maps "to the code and specs that read them, found by the path or file name
    in their source, or by explicit globs in `shipline.json`". The docs send a reader that lists
    a folder to `data.readers`. Here the declared seed reader sits beside the scenarios, so
    `fixtures/**` also matches it; the scenario's change must still reach it."""
    made, path = _declared_repo(tmp_path, reader)
    base = made.git("rev-parse", "HEAD")
    made.commit({"fixtures/basic.json": '{"a":2}\n'})
    data = made.answer("data", base)
    assert data["whole"] or path in data["tests"], data


@pytest.mark.parametrize("reader", sorted(_SEED))
def test_a_declared_reader_inside_the_data_glob_keeps_its_job(tmp_path: Path, reader: str) -> None:
    """The job matrix form of the same case: the job that runs the declared seed reader must
    not be skipped while another reader's job runs."""
    made, _ = _declared_repo(tmp_path, reader)
    base = made.git("rev-parse", "HEAD")
    made.commit({"fixtures/basic.json": '{"a":2}\n'})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: seed" in _names(plan), plan


def test_a_declared_reader_inside_the_data_glob_changed_alone_keeps_its_job(tmp_path: Path) -> None:
    """The control: the seed script, changed itself, runs its own job."""
    made, path = _declared_repo(tmp_path, "seed.sh")
    base = made.git("rev-parse", "HEAD")
    made.commit({path: _SEED["seed.sh"] + "# x\n"})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: seed" in _names(plan), plan


# 2. A Dockerfile beside the scenarios.


def _image_repo(tmp_path: Path, folder: str) -> Repo:
    """The image's Dockerfile copies `basic.json` in by name. The docs: "build files such as a
    `Makefile` or `Dockerfile` ... can all be readers"."""
    files = {
        "fixtures/basic.json": '{"a":1}\n',
        f"{folder}/Dockerfile": "FROM scratch\nCOPY basic.json /scenarios/basic.json\n",
        "api/check.py": 'SCENARIO = "basic.json"\n',
    }
    return Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "data": {"paths": ["fixtures/**"]},
        "jobs": {
            "CI: image": {"paths": [f"{folder}/Dockerfile"], "image": "example-app"},
            "CI: api": {"paths": ["api/**"]},
        },
    })


def test_a_dockerfile_outside_the_data_glob_rebuilds_its_image(tmp_path: Path) -> None:
    made = _image_repo(tmp_path, "image")
    base = made.git("rev-parse", "HEAD")
    made.commit({"fixtures/basic.json": '{"a":2}\n'})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: image" in _names(plan), plan


def test_a_dockerfile_inside_the_data_glob_rebuilds_its_image(tmp_path: Path) -> None:
    """Done 8: "an image is rebuilt only when its build inputs changed". The Dockerfile copies
    the changed scenario; moving it beside the scenarios must not skip the rebuild."""
    made = _image_repo(tmp_path, "fixtures")
    base = made.git("rev-parse", "HEAD")
    made.commit({"fixtures/basic.json": '{"a":2}\n'})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: image" in _names(plan), plan


# 3. A file a graph holds that nothing names.


def _embed_repo(tmp_path: Path, *, tested: bool = True) -> Repo:
    files = {
        "server/go.mod": "module example-app\n\ngo 1.21\n",
        "server/assets/assets.go": ('package assets\nimport "embed"\n'
                                    '//go:embed scenarios/*.json\nvar FS embed.FS\n'),
        "server/assets/scenarios/one.json": '{"a":1}\n',
        "server/assets/scenarios/two.json": '{"b":1}\n',
        "server/leaf/leaf.go": "package leaf\nconst V = 1\n",
        "server/leaf/leaf_test.go": 'package leaf\nimport "testing"\nfunc TestV(t *testing.T) {}\n',
    }
    if tested:
        files["server/assets/assets_test.go"] = 'package assets\nimport "testing"\nfunc TestFS(t *testing.T) { _ = FS }\n'
    return Repo(tmp_path, files, {
        "repository": REPOSITORY,
        "go": {"module": "server"},
        "data": {"paths": ["server/assets/scenarios/**"]},
        "jobs": {
            "CI: go": {"shards": [{"go": ["./assets"]}, {"go": ["./leaf"]}]},
            "CI: image": {"paths": ["image/**"], "image": "example-app"},
        },
    })


@needs_go
def test_an_embedded_file_nothing_names_runs_its_package_shard(tmp_path: Path) -> None:
    """The control for round five's placement: the embedding package's shard runs."""
    made = _embed_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/assets/scenarios/one.json": '{"a":2}\n'})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: go (1 of 2)" in _names(plan), plan


@needs_go
def test_a_deleted_embedded_file_is_not_placed_by_a_graph_that_no_longer_holds_it(tmp_path: Path) -> None:
    """A deleted scenario is not in the graph any more and nothing names it: it must not be
    skipped. The embedding package's shard runs, or the whole matrix does."""
    made = _embed_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.git("rm", "--quiet", "server/assets/scenarios/two.json")
    made.git("commit", "--quiet", "-m", "Drop a scenario")
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: go (1 of 2)" in _names(plan), plan


@needs_go
def test_an_embedded_file_in_a_package_without_tests_keeps_its_shard(tmp_path: Path) -> None:
    """The embedding package has no test file: the shard that covers the package still runs,
    or the whole matrix does; the change may not be placed as reaching nothing."""
    made = _embed_repo(tmp_path, tested=False)
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/assets/scenarios/one.json": '{"a":2}\n'})
    plan = made.answer("jobs", base)
    assert plan["whole"] or "CI: go (1 of 2)" in _names(plan), plan


@needs_go
def test_an_embedded_file_and_a_go_selector_agree(tmp_path: Path) -> None:
    """`select go` narrows to the embedding package; the matrix must not narrow further."""
    made = _embed_repo(tmp_path)
    base = made.git("rev-parse", "HEAD")
    made.commit({"server/assets/scenarios/one.json": '{"a":2}\n'})
    go = made.answer("go", base)
    assert go["whole"] or "./assets" in go["tests"], go


# 4. Two at once.


def test_two_selections_at_once_agree_on_a_declared_reader(tmp_path: Path) -> None:
    made, _ = _declared_repo(tmp_path, "seed.sh")
    base = made.git("rev-parse", "HEAD")
    made.commit({"fixtures/basic.json": '{"a":2}\n'})
    with ThreadPoolExecutor(4) as pool:
        plans = list(pool.map(lambda _: made.answer("jobs", base), range(4)))
    assert all(plan == plans[0] for plan in plans), plans
