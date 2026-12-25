# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``pr-<number>`` environments are reserved for previews: no command reads an overlay of that
name, nor falls back to the base contract for it."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml

from fluid_build._contract_loader import CLIError, load_contract_with_overlay
from fluid_build.loader import compose_contract

pytestmark = pytest.mark.unit

_BASE = {
    "fluidVersion": "0.7.7",
    "kind": "DataProduct",
    "id": "gym.visits",
    "name": "Gym visits",
    "exposes": [],
}


def _contract(tmp_path: Path, overlay: str = "") -> Path:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_BASE), encoding="utf-8")
    if overlay:
        (tmp_path / "overlays").mkdir()
        (tmp_path / "overlays" / f"{overlay}.yaml").write_text(
            yaml.safe_dump({"name": "x"}), encoding="utf-8"
        )
    return path


@pytest.mark.parametrize("env", ["pr-7", "PR-7", "pr-007"])
def test_a_reserved_environment_is_refused_without_an_overlay(tmp_path: Path, env: str) -> None:
    with pytest.raises(CLIError) as caught:
        compose_contract(_contract(tmp_path), env)
    assert caught.value.event == "contract_env_reserved"
    assert "is reserved" in caught.value.context["error"] and env in caught.value.context["error"]


def test_an_overlay_file_of_a_reserved_name_is_never_read(tmp_path: Path) -> None:
    with pytest.raises(CLIError, match="reserved"):
        compose_contract(_contract(tmp_path, overlay="pr-7"), "pr-7")


def test_the_command_loader_refuses_it_too(tmp_path: Path) -> None:
    with pytest.raises(CLIError) as caught:
        load_contract_with_overlay(str(_contract(tmp_path)), "pr-12", logging.getLogger("t"))
    assert caught.value.event == "contract_env_reserved"


@pytest.mark.parametrize("env", ["prod", "pr", "preview", "pr-x"])
def test_other_environments_load_as_before(tmp_path: Path, env: str) -> None:
    assert compose_contract(_contract(tmp_path), env).document["id"] == "gym.visits"


@pytest.mark.parametrize(
    "argv",
    [
        ["validate", "{c}", "--offline", "--env", "pr-7"],
        ["plan", "{c}", "--env", "pr-7", "--out", "{d}/plan.json"],
        ["apply", "{c}", "--env", "pr-7", "--dry-run"],
        ["verify", "{c}", "--env", "pr-7"],
        ["bundle", "{c}", "--env", "pr-7", "--out", "{d}/b.tgz"],
    ],
    ids=["validate", "plan", "apply", "verify", "bundle"],
)
def test_every_command_that_reads_an_environment_refuses_a_reserved_one(
    tmp_path: Path, argv: list, capsys: pytest.CaptureFixture
) -> None:
    from fluid_build.cli import main

    contract = _contract(tmp_path)
    args = [a.format(c=contract, d=tmp_path) for a in argv]
    assert main(args) != 0
    out = capsys.readouterr()
    assert "is reserved" in out.out + out.err


def test_the_contract_api_refuses_it_with_its_event(tmp_path: Path) -> None:
    from fluid_build.api.contract import ContractLoadError, load_contract

    with pytest.raises(ContractLoadError) as caught:
        load_contract(_contract(tmp_path), env="pr-7")
    assert caught.value.event == "contract_env_reserved"


@pytest.mark.parametrize("value", ["pr-7", "PR-12"])
def test_a_generated_pipeline_refuses_a_reserved_default_environment(value: str) -> None:
    from fluid_build.forge.core.pipeline_systems._base import check_env_name

    with pytest.raises(ValueError, match="is reserved"):
        check_env_name("--fluid-env-default", value)
    assert check_env_name("--fluid-env-default", "prod") == "prod"
