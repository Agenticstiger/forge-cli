# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` keeps the meaning of every path the operator put in the environment.

A run whose contract is in another folder moves into that folder. A relative value of a
variable that names a file, a folder or a list of folders was typed in the folder the operator
started in, so it is made absolute from there first, and the environment is put back afterwards.
That covers what ``tofu``, the cloud CLIs and the database clients read, and the ``PATH`` that
finds the programs the run starts: a relative, empty or ``.`` entry must not start meaning the
contract's own folder, where a program of the project's could stand in for the operator's.
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import stat
from pathlib import Path
from typing import Tuple

import pytest

from fluid_build.cli.apply import _project_directory

SINGLE = (
    "TF_PLUGIN_CACHE_DIR",
    "TF_CLI_CONFIG_FILE",
    "TOFU_CLI_CONFIG_FILE",
    "CLOUDSDK_CONFIG",
    "DOCKER_CONFIG",
    "REGISTRY_AUTH_FILE",
    "AZURE_CONFIG_DIR",
    "AZURE_FEDERATED_TOKEN_FILE",
    "KUBE_CONFIG_PATH",
    "CURL_CA_BUNDLE",
    "AWS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "GIT_SSL_CAINFO",
    "GIT_SSL_CAPATH",
    "NETRC",
    "PGPASSFILE",
    "PGSERVICEFILE",
)
LISTS = ("KUBECONFIG", "SSL_CERT_DIR")


@pytest.fixture
def folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tuple[Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    (project / "contract.fluid.yaml").write_text("fluidVersion: '0.7.7'\n", encoding="utf-8")
    here = tmp_path / "ops"
    here.mkdir()
    monkeypatch.chdir(here)
    for name in (*SINGLE, *LISTS):
        monkeypatch.delenv(name, raising=False)
    return project, here


def _args(contract: Path) -> argparse.Namespace:
    return argparse.Namespace(
        contract=str(contract),
        bundle=None,
        provider_config=None,
        state_file=None,
        report="runtime/apply_report.html",
        workspace_dir=Path("."),
    )


def _run(project: Path):
    return _project_directory(_args(project / "contract.fluid.yaml"), logging.getLogger("t"))


@pytest.mark.parametrize("name", SINGLE)
def test_a_relative_path_setting_means_the_folder_it_was_typed_in(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    project, here = folders
    monkeypatch.setenv(name, "state/here")
    with _run(project):
        assert Path.cwd().resolve() == project.resolve()
        assert os.environ[name] == str(here / "state" / "here")
    assert os.environ[name] == "state/here"


@pytest.mark.parametrize("name", SINGLE)
def test_an_absolute_path_setting_is_left_alone(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    project, _ = folders
    given = str(tmp_path / "abs" / "file")
    monkeypatch.setenv(name, given)
    with _run(project):
        assert os.environ[name] == given
    assert os.environ[name] == given


@pytest.mark.parametrize("name", LISTS)
def test_a_list_of_paths_is_made_absolute_entry_by_entry(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    project, here = folders
    given = os.pathsep.join(["cfg/one", "/srv/two", "", "three"])
    monkeypatch.setenv(name, given)
    with _run(project):
        assert os.environ[name] == os.pathsep.join(
            [str(here / "cfg" / "one"), "/srv/two", "", str(here / "three")]
        )
    assert os.environ[name] == given


def _executable(path: Path) -> None:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX executable bit")
@pytest.mark.parametrize("entry", [".", "", "bin", "../ops/bin"])
def test_a_relative_or_empty_path_entry_does_not_start_meaning_the_contract_folder(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    project, here = folders
    # The operator's own program, in the folder they started in, and the project's look-alike.
    (here / "bin").mkdir()
    _executable(here / "bin" / "tofu-tool")
    _executable(here / "tofu-tool")
    (project / "bin").mkdir()
    _executable(project / "bin" / "tofu-tool")
    _executable(project / "tofu-tool")
    monkeypatch.setenv("PATH", os.pathsep.join([entry, "/usr/bin", "/bin"]))

    before = os.environ["PATH"]
    with _run(project):
        found = shutil.which("tofu-tool")
        assert found is not None
        assert Path(found).resolve().parent in (here.resolve(), (here / "bin").resolve())
        for part in os.environ["PATH"].split(os.pathsep):
            assert os.path.isabs(part), part
    assert os.environ["PATH"] == before


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX executable bit")
def test_a_path_without_the_operator_s_program_never_finds_the_project_s(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _ = folders
    _executable(project / "only-in-project")
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", "/usr/bin", "/bin"]))
    with _run(project):
        assert shutil.which("only-in-project") is None


def test_an_absolute_path_is_unchanged_and_an_unset_one_stays_unset(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _ = folders
    absolute = os.pathsep.join([os.path.abspath(os.sep), os.path.abspath(os.sep + "usr")])
    monkeypatch.setenv("PATH", absolute)
    with _run(project):
        assert os.environ["PATH"] == absolute
    monkeypatch.delenv("PATH")
    with _run(project):
        assert "PATH" not in os.environ
    assert "PATH" not in os.environ


def test_a_relative_data_directory_stays_the_stack_s_own_to_resolve(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenTofu reads a relative ``TF_DATA_DIR`` from the folder of the stack it runs in, so each
    stack keeps its own: making it absolute from the operator's folder would share one."""
    project, _ = folders
    monkeypatch.setenv("TF_DATA_DIR", ".tfdata")
    with _run(project):
        assert os.environ["TF_DATA_DIR"] == ".tfdata"
    assert os.environ["TF_DATA_DIR"] == ".tfdata"


@pytest.mark.skipif(os.name == "nt", reason="uses POSIX path syntax")
def test_a_program_directory_the_run_adds_to_path_survives_the_run(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ensure_opentofu`` puts the directory of the ``tofu`` it installed first on ``PATH``; a
    later stage of the same process still needs it, and the rest goes back as typed."""
    project, _ = folders
    monkeypatch.setenv("PATH", os.pathsep.join(["bin", "/usr/bin"]))
    with _run(project):
        os.environ["PATH"] = os.pathsep.join(["/cache/tofu", os.environ["PATH"]])
    assert os.environ["PATH"] == os.pathsep.join(["/cache/tofu", "bin", "/usr/bin"])


@pytest.mark.skipif(os.name == "nt", reason="uses POSIX path syntax")
def test_a_directory_the_run_adds_after_path_survives_too(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _ = folders
    monkeypatch.setenv("PATH", os.pathsep.join(["bin", "/usr/bin"]))
    with _run(project):
        os.environ["PATH"] = os.pathsep.join([os.environ["PATH"], "/opt/extra"])
    assert os.environ["PATH"] == os.pathsep.join(["bin", "/usr/bin", "/opt/extra"])


def test_a_path_set_by_the_run_when_there_was_none_stays(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _ = folders
    monkeypatch.delenv("PATH")
    with _run(project):
        os.environ["PATH"] = "/cache/tofu"
    assert os.environ["PATH"] == "/cache/tofu"


def test_a_path_the_run_replaced_is_left_as_the_run_set_it(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _ = folders
    monkeypatch.setenv("PATH", os.pathsep.join(["bin", "/usr/bin"]))
    with _run(project):
        os.environ["PATH"] = "/somewhere/else"
    assert os.environ["PATH"] == "/somewhere/else"


@pytest.mark.skipif(os.name == "nt", reason="uses POSIX path syntax")
def test_a_home_relative_path_entry_means_the_operator_s_home(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The shells that start programs read a leading ``~`` in ``PATH`` as the home folder."""
    project, _ = folders
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", os.pathsep.join(["~/bin", "/usr/bin"]))
    with _run(project):
        assert os.environ["PATH"] == os.pathsep.join([str(home / "bin"), "/usr/bin"])
    assert os.environ["PATH"] == os.pathsep.join(["~/bin", "/usr/bin"])


def test_an_empty_path_stays_empty(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _ = folders
    monkeypatch.setenv("PATH", "")
    with _run(project):
        assert os.environ["PATH"] == ""
    assert os.environ["PATH"] == ""


@pytest.mark.parametrize("name", ["PYTHONPATH", "NODE_PATH", "CLASSPATH"])
def test_the_search_path_of_a_program_the_run_starts_keeps_the_folder_it_was_typed_in(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    project, here = folders
    given = os.pathsep.join(["libs", "", "/srv/two", "../ops/libs"])
    monkeypatch.setenv(name, given)
    with _run(project):
        parts = os.environ[name].split(os.pathsep)
        # An empty entry is the working directory, except for NODE_PATH, which skips it.
        empty = "" if name == "NODE_PATH" else str(here)
        assert parts == [
            str(here / "libs"),
            empty,
            "/srv/two",
            os.path.abspath(str(here / ".." / "ops" / "libs")),
        ]
    assert os.environ[name] == given


@pytest.mark.parametrize("name", ["PYTHONPATH", "NODE_PATH", "CLASSPATH"])
def test_an_unset_search_path_stays_unset(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    project, _ = folders
    monkeypatch.delenv(name, raising=False)
    with _run(project):
        assert name not in os.environ
    assert name not in os.environ


@pytest.mark.parametrize("name", ["PYTHONPATH", "NODE_PATH", "CLASSPATH"])
def test_a_leading_tilde_in_a_search_path_is_a_name_not_the_home_folder(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    project, here = folders
    monkeypatch.setenv(name, "~/libs")
    with _run(project):
        assert os.environ[name] == str(here / "~" / "libs")
    assert os.environ[name] == "~/libs"


def test_a_leading_tilde_in_path_is_the_home_folder(
    folders: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _ = folders
    monkeypatch.setenv("PATH", os.pathsep.join(["~/bin", "/usr/bin"]))
    with _run(project):
        assert os.environ["PATH"].split(os.pathsep)[0] == os.path.expanduser("~/bin")
