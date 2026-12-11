# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` of a contract outside the working directory runs in the contract's folder.

``fluid apply /abs/contract.fluid.yaml`` from another folder used to open the contract's relative
files and write ``runtime/`` and ``.fluid/`` relative to the working directory: from an empty
folder the default mode failed with "file system operations are disabled" and left a ``runtime/``
behind, and from ``/`` the run ended in ``Read-only file system: '/runtime'``. The contract's
folder is the project then, as it is for ``fluid ship``; a contract below the working directory
keeps that directory as the project root.
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import List

import pytest

pytest.importorskip("duckdb")

pytestmark = [pytest.mark.integration]

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _fluid(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(_REPO_ROOT), env.get("PYTHONPATH")]))
    env["COLUMNS"] = "200"
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    res = _fluid("init", "qs", "--quickstart", "--yes", cwd=scratch)
    assert res.returncode == 0, res.stdout + res.stderr
    return scratch / "qs"


@pytest.fixture
def elsewhere(tmp_path: Path) -> Path:
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    return folder


def _listing(folder: Path) -> List[str]:
    return sorted(p.name for p in folder.iterdir())


@pytest.mark.parametrize("flags", [(), ("--mode", "amend-and-build")], ids=["default", "build"])
def test_an_absolute_contract_path_from_an_empty_folder(
    project: Path, elsewhere: Path, flags: tuple
) -> None:
    res = _fluid("apply", str(project / "contract.fluid.yaml"), "--yes", *flags, cwd=elsewhere)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Unknown error" not in res.stdout + res.stderr
    assert _listing(elsewhere) == [], "nothing is created in the working directory"
    assert (project / "runtime").is_dir(), "runtime/ is beside the contract"
    assert (project / "output" / "customer_360.parquet").is_file()
    assert (project / "output" / "high_value_customers.parquet").is_file()


def test_the_run_from_an_unwritable_working_directory(project: Path, elsewhere: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can write anywhere")
    elsewhere.chmod(0o555)
    try:
        res = _fluid("apply", str(project / "contract.fluid.yaml"), "--yes", cwd=elsewhere)
    finally:
        elsewhere.chmod(0o755)
    assert res.returncode == 0, res.stdout + res.stderr
    assert (project / "runtime").is_dir()


def test_a_relative_report_means_the_folder_the_operator_typed_it_in(
    project: Path, elsewhere: Path
) -> None:
    res = _fluid(
        "apply",
        str(project / "contract.fluid.yaml"),
        "--yes",
        "--report",
        "mine.html",
        cwd=elsewhere,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert (elsewhere / "mine.html").is_file()
    assert not (project / "mine.html").exists()


def test_a_contract_in_the_working_directory_is_unchanged(project: Path) -> None:
    res = _fluid("apply", "contract.fluid.yaml", "--yes", cwd=project)
    assert res.returncode == 0, res.stdout + res.stderr
    assert (project / "runtime").is_dir()


def test_a_contract_below_the_working_directory_keeps_it_as_the_project_root(
    project: Path,
) -> None:
    root = project.parent
    res = _fluid("apply", "qs/contract.fluid.yaml", "--yes", "--mode", "amend", cwd=root)
    text = res.stdout + res.stderr
    # Only the rule is pinned here: the working directory stays the root, as ship's does. A
    # contract that reads relative files in its SQL (the quickstart) needs its own folder as the
    # working directory, so its exit code is not asserted.
    assert "(the contract's directory)" not in text
    assert (root / "runtime").is_dir() and not (project / "runtime").exists()


def test_the_workspace_state_is_the_same_whether_the_run_starts_inside_or_outside(
    project: Path, elsewhere: Path
) -> None:
    """A hosting service runs with the contract's folder as the working directory and reads
    ``.fluid/`` there. A run from elsewhere writes to, and reads from, that same ``.fluid/``."""
    inside = _fluid("apply", "contract.fluid.yaml", "--yes", cwd=project)
    assert inside.returncode == 0, inside.stdout + inside.stderr
    state = project / ".fluid"
    assert state.is_dir()
    before = {p.name: p.read_bytes() for p in state.iterdir() if p.is_file()}
    assert before, "a run leaves its state in the project folder"

    outside = _fluid("apply", str(project / "contract.fluid.yaml"), "--yes", cwd=elsewhere)
    assert outside.returncode == 0, outside.stdout + outside.stderr
    assert _listing(elsewhere) == []
    after = {p.name: p.read_bytes() for p in state.iterdir() if p.is_file()}
    for name, content in before.items():
        if name == "run-id.txt":
            assert after[name] == content, "the same workspace run id is found again"


class TestWhatTheOperatorTypedKeepsItsMeaning:
    """``_project_directory`` unit rows: everything it changes is put back, nothing is guessed."""

    @staticmethod
    def _args(contract: Path, **extra: object) -> argparse.Namespace:
        base = dict(
            contract=str(contract),
            bundle=None,
            provider_config=None,
            state_file=None,
            report="runtime/apply_report.html",
            workspace_dir=Path("."),
        )
        base.update(extra)
        return argparse.Namespace(**base)

    @pytest.fixture
    def folders(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple:
        project = tmp_path / "project"
        project.mkdir()
        (project / "contract.fluid.yaml").write_text("fluidVersion: '0.7.7'\n", encoding="utf-8")
        here = tmp_path / "ops"
        here.mkdir()
        monkeypatch.chdir(here)
        return project, here

    def test_paths_and_environment_files_are_absolute_from_where_they_were_typed(
        self, folders: tuple, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli.apply import _project_directory

        project, here = folders
        monkeypatch.setenv("FLUID_SECRETS_FILE", "secrets.env")
        monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", f"data{os.pathsep}/srv/lake")
        monkeypatch.setenv("DBT_PROFILES_DIR", ".")
        args = self._args(
            project / "contract.fluid.yaml",
            state_file=Path("state.json"),
            report="mine.html",
            bundle="b.tgz",
        )
        with _project_directory(args, logging.getLogger("t")):
            assert Path.cwd().resolve() == project.resolve()
            assert args.contract == "contract.fluid.yaml"
            assert (
                Path(args.state_file) == here.resolve() / "state.json"
                or Path(args.state_file) == here / "state.json"
            )
            assert args.report == str(here / "mine.html")
            assert args.bundle == str(here / "b.tgz")
            assert os.environ["FLUID_SECRETS_FILE"] == str(here / "secrets.env")
            assert os.environ["FLUID_DUCKDB_ALLOWED_DIRS"] == os.pathsep.join(
                [str(here / "data"), "/srv/lake"]
            )
            assert os.environ["DBT_PROFILES_DIR"] == str(here)
            assert Path(args._invocation_dir).resolve() == here.resolve()
        assert Path.cwd().resolve() == here.resolve()
        assert os.environ["FLUID_SECRETS_FILE"] == "secrets.env"  # pragma: allowlist secret
        assert os.environ["DBT_PROFILES_DIR"] == "."
        assert args.report == "mine.html" and args.bundle == "b.tgz"
        assert args.contract == str(project / "contract.fluid.yaml")
        assert not hasattr(args, "_invocation_dir")

    def test_a_home_relative_value_means_the_operators_home_not_a_folder_named_tilde(
        self, folders: tuple, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli.apply import _project_directory

        project, here = folders
        home = here / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "~/creds")
        monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", f"~/lake{os.pathsep}data")
        with _project_directory(
            self._args(project / "contract.fluid.yaml"), logging.getLogger("t")
        ):
            assert os.environ["AWS_SHARED_CREDENTIALS_FILE"] == str(home / "creds")
            assert os.environ["FLUID_DUCKDB_ALLOWED_DIRS"] == os.pathsep.join(
                [str(home / "lake"), str(here / "data")]
            )
        assert os.environ["AWS_SHARED_CREDENTIALS_FILE"] == "~/creds"

    def test_the_environment_is_put_back_even_when_restoring_the_arguments_fails(
        self, folders: tuple, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli.apply import _project_directory

        project, here = folders
        monkeypatch.setenv("FLUID_SECRETS_FILE", "secrets.env")

        locked = []

        class _Args(argparse.Namespace):
            def __setattr__(self, name: str, value: object) -> None:
                if name == "report" and locked:
                    raise AttributeError("read-only")
                super().__setattr__(name, value)

        args = _Args(**vars(self._args(project / "contract.fluid.yaml", report="mine.html")))
        with pytest.raises(AttributeError):
            with _project_directory(args, logging.getLogger("t")):
                locked.append(True)
        assert os.environ["FLUID_SECRETS_FILE"] == "secrets.env"  # pragma: allowlist secret
        assert Path.cwd().resolve() == here.resolve()

    def test_a_bundle_or_a_plan_is_not_a_contract_and_moves_nothing(self, folders: tuple) -> None:
        from fluid_build.cli.apply import _project_directory

        project, here = folders
        for name in ("b.tgz", "plan.json", "contract.fluid.json"):
            args = self._args(project / name)
            with _project_directory(args, logging.getLogger("t")):
                assert Path.cwd().resolve() == here.resolve(), name

    def test_a_worker_thread_keeps_its_working_directory(self, folders: tuple) -> None:
        """The working directory is process-wide: only the main thread may move it."""
        from fluid_build.cli.apply import _project_directory

        project, here = folders
        seen: List[Path] = []

        def work() -> None:
            args = self._args(project / "contract.fluid.yaml")
            with _project_directory(args, logging.getLogger("t")):
                seen.append(Path.cwd().resolve())

        thread = threading.Thread(target=work)
        thread.start()
        thread.join()
        assert seen == [here.resolve()]

    def test_a_folder_that_cannot_be_entered_runs_where_it_was_started(
        self, folders: tuple, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli.apply import _project_directory

        project, here = folders

        def refuse(path: object) -> None:
            raise PermissionError("denied")

        monkeypatch.setattr(os, "chdir", refuse)
        args = self._args(project / "contract.fluid.yaml")
        with _project_directory(args, logging.getLogger("t")):
            assert Path.cwd().resolve() == here.resolve()
