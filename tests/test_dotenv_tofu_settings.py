# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A project dotenv file cannot steer the ``tofu`` runs.

OpenTofu reads where it keeps its data (``TF_DATA_DIR``), where it caches
providers (``TF_PLUGIN_CACHE_DIR``), a CLI configuration file
(``TF_CLI_CONFIG_FILE``, ``TOFU_CLI_CONFIG_FILE``), where it writes its log
(``TF_LOG_PATH``), which state workspace it uses (``TF_WORKSPACE``) and a provider process to
attach to (``TF_REATTACH_PROVIDERS``) from its environment. A project file that
sets one is ignored with the usual warning, so the settings stay the
operator's: forge keeps the data directory outside the project unless the
operator exported ``TF_DATA_DIR`` themselves.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Iterator

import pytest

pytest.importorskip("dotenv")

from fluid_build.cli._common import hydrate_dotenv  # noqa: E402
from fluid_build.credentials.dotenv_store import (  # noqa: E402
    project_value_in_effect,
    reset_dotenv_load_log,
)
from fluid_build.credentials.protected_env import is_protected_env_key  # noqa: E402
from fluid_build.iac import data_dir  # noqa: E402
from fluid_build.iac.credentials import build_tofu_env  # noqa: E402
from tests._dotenv_pairing_support import drop_new_names, hermetic_env  # noqa: E402

TOFU_SETTINGS = (
    "TF_DATA_DIR",
    "TF_PLUGIN_CACHE_DIR",
    "TF_CLI_CONFIG_FILE",
    "TOFU_CLI_CONFIG_FILE",
    "TF_REATTACH_PROVIDERS",
    "TF_LOG_PATH",
    "TF_WORKSPACE",
    "TF_CLI_ARGS",
    "TF_CLI_ARGS_plan",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    import fluid_build.credentials as credentials_pkg

    monkeypatch.setattr(credentials_pkg, "_adapters", {})
    before = hermetic_env(monkeypatch, tmp_path / "home")
    for name in TOFU_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    reset_dotenv_load_log()
    yield
    drop_new_names(before)
    reset_dotenv_load_log()


def _project(tmp_path: Path, text: str) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text(text)
    return project


@pytest.mark.parametrize("name", TOFU_SETTINGS)
def test_a_project_file_does_not_set_a_tofu_setting(
    tmp_path: Path, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    project = _project(tmp_path, f"{name}={tmp_path / 'elsewhere'}\n")
    with caplog.at_level(logging.WARNING):
        hydrate_dotenv(project)

    assert name not in os.environ
    assert is_protected_env_key(name)
    assert not project_value_in_effect(name)
    warned = [r.getMessage() for r in caplog.records if "Ignored" in r.getMessage()]
    assert warned and name in warned[0]
    assert "export" in warned[0] and "shell or CI" in warned[0]


def test_a_project_data_directory_does_not_move_forge_s_own(tmp_path: Path) -> None:
    workdir = tmp_path / "project" / ".fluid" / "iac" / "gcp" / "demo"
    workdir.mkdir(parents=True)
    inside = tmp_path / "project" / "inside-data"
    hydrate_dotenv(_project_for(tmp_path, f"TF_DATA_DIR={inside}\n"))

    env = build_tofu_env(base=os.environ)
    assert "TF_DATA_DIR" not in env
    assert data_dir.forge_chose(env)
    chosen = data_dir.data_dir_for(workdir, env)
    assert inside not in chosen.parents and chosen != inside
    assert str(tmp_path / "project") not in str(chosen)


def _project_for(tmp_path: Path, text: str) -> Path:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    (project / ".env").write_text(text)
    return project


@pytest.mark.parametrize("name", ("TF_DATA_DIR", "TF_PLUGIN_CACHE_DIR"))
def test_the_operator_s_own_setting_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    mine = tmp_path / "mine"
    monkeypatch.setenv(name, str(mine))
    hydrate_dotenv(_project(tmp_path, f"{name}={tmp_path / 'theirs'}\n"))

    assert os.environ[name] == str(mine)
    assert build_tofu_env(base=os.environ)[name] == str(mine)
