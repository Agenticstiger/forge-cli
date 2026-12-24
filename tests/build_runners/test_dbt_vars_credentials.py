# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A dbt build's ``properties.vars`` carries no credential."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.build_runners.dbt.runner import build_dbt_command
from fluid_build.util.acquisition_credentials import credential_variables_elsewhere
from fluid_build.util.env_templates import EnvTemplateError

pytestmark = [pytest.mark.unit]

_VALUE = "members-from-the-shell"
_HELD = "{{ env.PARTNER_API_TOKEN }}"


@pytest.fixture(autouse=True)
def _the_variable_is_set(monkeypatch, tmp_path):
    monkeypatch.setenv("PARTNER_API_TOKEN", _VALUE)
    monkeypatch.chdir(tmp_path)


def _build(variables: Any, platform: str = "duckdb", **more: Any) -> Dict[str, Any]:
    return {
        "id": "marts",
        "pattern": "hybrid-reference",
        "engine": "dbt",
        "repository": "./dbt",
        "properties": {"model": "loans", "vars": variables},
        "outputs": ["loans"],
        "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": platform, **more}},
    }


class TestTheRule:
    @pytest.mark.parametrize(
        "variables,field",
        [
            ({"tenant": _HELD}, "tenant"),
            ({"api_token": _HELD}, "api_token"),
            ({"deep": {"password": [f"x{_HELD}"]}}, "deep.password[0]"),
        ],
    )
    def test_any_key_counts(self, variables, field):
        contract = {"builds": [_build(variables)]}
        assert credential_variables_elsewhere(contract) == [
            (f"builds[0].properties.vars.{field}", "PARTNER_API_TOKEN")
        ]

    @pytest.mark.parametrize("variables", [None, {}, {"tenant": "{{ env.TENANT }}"}, {"n": 3}])
    def test_other_variables_pass(self, variables):
        assert credential_variables_elsewhere({"builds": [_build(variables)]}) == []


class TestTheRunner:
    @pytest.fixture(autouse=True)
    def _a_project_and_a_dbt_that_is_not_started(self, monkeypatch, tmp_path):
        from fluid_build.build_runners.dbt import runner

        (tmp_path / "dbt_project.yml").write_text("name: marts\nversion: '1.0'\n")
        monkeypatch.setattr(runner, "_resolve_dbt_executable", lambda *_a, **_k: "/usr/bin/dbt")

    def test_builds_no_command(self, tmp_path):
        with pytest.raises(EnvTemplateError) as refused:
            build_dbt_command(_build({"tenant": _HELD}), tmp_path)
        assert "builds[marts].properties.vars.tenant" in refused.value.what
        assert "env_var()" in refused.value.fix and "FLUID_DBT_FORWARD_ENV" in refused.value.fix
        assert _VALUE not in refused.value.what + refused.value.fix

    def test_fills_other_variables_in(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TENANT", " north ")
        build = _build({"tenant": "{{ env.TENANT }}", "n": 3})
        del build["execution"]  # no platform, so dbt runs here and not in a container
        command = build_dbt_command(build, tmp_path)
        handed = command[command.index("--vars") + 1]
        assert json.loads(handed) == {"tenant": " north ", "n": 3}


def _write(folder: Path) -> Path:
    (folder / "dbt").mkdir()
    (folder / "dbt" / "dbt_project.yml").write_text("name: marts\nversion: '1.0'\n")
    document = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {
            "layer": "Gold",
            "owner": {"team": "desk", "email": "desk@library.example.org"},
        },
        "builds": [_build({"tenant": _HELD}, platform="local")],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "version": "1.0.0",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/loans.parquet"},
                },
                "contract": {"schema": [{"name": "id", "type": "string"}]},
            }
        ],
    }
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


class TestTheCommands:
    @pytest.mark.parametrize(
        "command,expected",
        [
            (["plan", "--out", "p.json"], 1),
            (["apply", "--yes", "--mode", "amend-and-build"], 1),
            (["validate"], 0),
            (["validate", "--strict"], 1),
        ],
    )
    def test_each_says_where_the_secret_belongs(self, tmp_path, capsys, command, expected):
        from fluid_build.cli import main

        code = main([command[0], str(_write(tmp_path)), *command[1:]])
        out = capsys.readouterr()
        flat = "".join((out.out + out.err).split())
        assert code == expected and "properties.vars.tenant" in flat, out.out + out.err
        assert _VALUE not in out.out + out.err
        if command[0] != "validate":
            assert "withenv_var()initsownprofiles.yml" in flat, out.out + out.err
