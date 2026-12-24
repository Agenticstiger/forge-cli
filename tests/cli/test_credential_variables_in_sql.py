# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""SQL text that names a credential-shaped variable is refused before anything runs it.

Nothing here starts OpenTofu or reaches a cloud.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.engines.dbt.models import _generate_embedded
from fluid_build.engines.dbt.sources import ModelCredentialError, model_sql
from fluid_build.iac import runner
from fluid_build.iac.unfilled_names import credential_variables_in_sql

pytestmark = [pytest.mark.unit]

_VALUE = "members-from-the-shell"
_NAMES = ["TEAM_KEY", "PARTNER_API_TOKEN", "AWS_SECRET_ACCESS_KEY"]
_BINDINGS: Dict[str, Dict[str, Any]] = {
    "local": {"platform": "local", "format": "csv", "location": {"path": "out/loans.csv"}},
    "aws": {
        "platform": "aws",
        "format": "parquet",
        "location": {
            "bucket": "library-data",
            "path": "loans/",
            "database": "library",
            "table": "loans",
            "region": "eu-west-1",
        },
    },
    "gcp": {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {
            "project": "library-1",
            "dataset": "library",
            "table": "loans",
            "region": "europe-west1",
        },
    },
    "snowflake": {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {
            "account": "library-main",
            "database": "LIBRARY",
            "schema": "PUBLIC",
            "table": "LOANS",
        },
    },
}


def _held(name: str = "TEAM_KEY") -> str:
    return f"{{{{ env.{name} }}}}"


def _build(properties: Dict[str, Any], platform: str = "local") -> Dict[str, Any]:
    return {
        "id": "count",
        "pattern": "multi-stage" if "stages" in properties else "embedded-logic",
        "engine": "sql",
        "properties": properties,
        "outputs": ["loans"],
        "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": platform}},
    }


def _write(folder: Path, cloud: str, properties: Dict[str, Any]) -> Path:
    document = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {
            "layer": "Bronze",
            "owner": {"team": "desk", "email": "desk@library.example.org"},
        },
        "builds": [_build(properties, "snowflake" if cloud == "snowflake" else "local")],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "version": "1.0.0",
                "binding": _BINDINGS[cloud],
                "contract": {"schema": [{"name": "id", "type": "string"}]},
            }
        ],
    }
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _the_variables_are_set(monkeypatch, tmp_path):
    for name in _NAMES:
        monkeypatch.setenv(name, _VALUE)
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _no_opentofu(monkeypatch) -> list:
    calls: list = []

    def _record(name):
        def _call(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"{name} was started")

        return _call

    for name in dir(runner):
        if name.startswith("tofu_") and name not in {"tofu_path", "tofu_platform"}:
            if callable(getattr(runner, name)):
                monkeypatch.setattr(runner, name, _record(name))
    monkeypatch.setattr(runner, "tofu_path", lambda: "/nonexistent/tofu")
    monkeypatch.setattr(runner, "require_tofu_version", lambda *_a, **_k: None)
    return calls


def _run(argv, capsys):
    from fluid_build.cli import main

    code = main([str(a) for a in argv])
    out = capsys.readouterr()
    return code, out.out + out.err


def _files_holding_the_value(folder: Path) -> list:
    return [
        p
        for p in folder.rglob("*")
        if _VALUE in p.name or (p.is_file() and _VALUE.encode() in p.read_bytes())
    ]


class TestABuildThatRunsHere:
    @pytest.mark.parametrize("name", _NAMES)
    def test_the_value_reaches_no_output(self, tmp_path, capsys, name):
        path = _write(tmp_path, "local", {"sql": f"SELECT '{_held(name)}' AS id"})
        code, shown = _run(["apply", path, "--yes", "--mode", "amend-and-build"], capsys)
        # The panel wraps a line anywhere, inside a name too.
        flat = "".join(shown.split())
        assert code == 1 and name in flat and "lookslikeacredential" in flat, shown
        assert _VALUE not in shown and _files_holding_the_value(tmp_path) == []

    @pytest.mark.parametrize("mode", [[], ["--mode", "amend-and-build"]])
    def test_the_sql_does_not_run_with_the_placeholder_either(self, tmp_path, capsys, mode):
        path = _write(tmp_path, "local", {"sql": f"SELECT '{_held()}' AS id"})
        code, shown = _run(["apply", path, "--yes", *mode], capsys)
        assert code == 1 and "TEAM_KEY" in shown, shown
        assert not (tmp_path / "out" / "loans.csv").exists()

    def test_a_parameter_beside_the_sql_counts(self, tmp_path, capsys):
        properties = {"sql": "SELECT 1 AS id", "parameters": {"tenant": _held()}}
        path = _write(tmp_path, "local", properties)
        code, shown = _run(["apply", path, "--yes", "--mode", "amend-and-build"], capsys)
        assert code == 1 and "properties.parameters.tenant" in "".join(shown.split()), shown

    @pytest.mark.parametrize("through", ["apply", "the runner alone"])
    def test_a_stage_named_after_a_value_is_not_read_back(self, tmp_path, capsys, through):
        """A stage without outputs is a table under its own name, and the next stage can list
        the tables."""
        from fluid_build.build_runners.base import _execute_embedded_sql_build

        look = "SELECT table_name AS id FROM information_schema.tables"
        stages = [
            {
                "name": _held("PARTNER_API_TOKEN"),
                "pattern": "embedded-logic",
                "properties": {"sql": "SELECT 1 AS x"},
            },
            {
                "name": "last",
                "pattern": "embedded-logic",
                "outputs": ["loans"],
                "properties": {"sql": look},
            },
        ]
        path = _write(tmp_path, "local", {"stages": stages})
        if through == "apply":
            code, shown = _run(["apply", path, "--yes", "--mode", "amend-and-build"], capsys)
        else:
            contract = yaml.safe_load(path.read_text())
            code = _execute_embedded_sql_build(contract["builds"][0], contract, tmp_path)
            shown = "".join(capsys.readouterr())
        assert code == 1 and "stages[0].name" in "".join(shown.split()), shown
        assert _files_holding_the_value(tmp_path) == []

    def test_no_field_of_a_build_that_runs_sql_is_filled_with_a_credential(self):
        from fluid_build.build_runners.base import _resolve_for_sql

        build = {"note": _held(), "properties": {"sql": "SELECT '{{ env.HOME_BRANCH }}'"}}
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("HOME_BRANCH", " north ")
            resolved = _resolve_for_sql(build)
        assert resolved == {"note": _held(), "properties": {"sql": "SELECT ' north '"}}

    def test_another_build_s_password_gets_no_word(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setenv("PGPASSWORD", "made-up")
        path = _write(tmp_path, "local", {"sql": "SELECT 1 AS id"})
        document = yaml.safe_load(path.read_text())
        source = {
            "kind": "postgres",
            "connection": {"host": "db.library.example", "password": "{{ env.PGPASSWORD }}"},
        }
        document["builds"].append(
            {
                "id": "land",
                "pattern": "acquisition",
                "engine": "duckdb",
                "properties": {"source": source},
                "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "local"}},
            }
        )
        from fluid_build.build_runners.base import _execute_embedded_sql_build

        code = _execute_embedded_sql_build(document["builds"][0], document, tmp_path)
        shown = "".join(capsys.readouterr())
        assert code == 0 and "PGPASSWORD" not in shown and "made-up" not in shown, shown

    def test_another_variable_is_filled_in(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setenv("BRANCH", "north")
        path = _write(tmp_path, "local", {"sql": "SELECT '{{ env.BRANCH }}' AS id"})
        code, shown = _run(["apply", path, "--yes", "--mode", "amend-and-build"], capsys)
        assert code == 0, shown
        assert "north" in (tmp_path / "out" / "loans.csv").read_text()


class TestTheStagesBeforeIt:
    @pytest.mark.parametrize("cloud", ["aws", "gcp", "snowflake"])
    @pytest.mark.parametrize(
        "command", [["plan", "--out", "p.json"], ["apply", "--yes"], ["generate", "iac"]]
    )
    def test_each_refuses_and_starts_nothing(self, tmp_path, capsys, _no_opentofu, cloud, command):
        path = _write(tmp_path, cloud, {"sql": f"SELECT 1 AS id WHERE 'x' = '{_held()}'"})
        words = command[:2] if command[0] == "generate" else command[:1]
        code, shown = _run([*words, path, *command[len(words) :]], capsys)
        flat = "".join(shown.split())
        assert code == 1 and "builds[0].properties.sqlneedsTEAM_KEY" in flat, shown
        assert _VALUE not in shown and _no_opentofu == []

    def test_plan_refuses_a_contract_that_builds_no_module(self, tmp_path, capsys):
        """A local contract, or a cloud one whose SQL runs here, never reaches the module."""
        path = _write(tmp_path, "local", {"sql": f"SELECT '{_held()}' AS id"})
        code, shown = _run(["plan", path, "--out", "p.json"], capsys)
        assert code == 1 and "credential_variable_refused" in shown, shown
        assert not (tmp_path / "p.json").exists()

    @pytest.mark.parametrize("sql", [True, False])
    def test_an_apply_mode_that_runs_no_sql_asks_about_names_only(self, tmp_path, sql):
        import logging

        from fluid_build.cli._common import CLIError
        from fluid_build.cli.apply import _gate_contract_for_apply

        log = logging.getLogger("test.credential_sql")
        in_sql = yaml.safe_load(_write(tmp_path, "aws", {"sql": _held()}).read_text())
        if sql:
            with pytest.raises(CLIError):
                _gate_contract_for_apply(in_sql, log, local_iceberg=False, sql=sql)
        else:
            _gate_contract_for_apply(in_sql, log, local_iceberg=False, sql=sql)
        in_sql["exposes"][0]["binding"]["location"]["table"] = _held()
        with pytest.raises(CLIError):
            _gate_contract_for_apply(in_sql, log, local_iceberg=False, sql=sql)

    @pytest.mark.parametrize("flags,expected", [([], 0), (["--strict"], 1)])
    def test_validate_warns(self, tmp_path, capsys, flags, expected):
        path = _write(tmp_path, "local", {"sql": f"SELECT '{_held()}' AS id"})
        code, shown = _run(["validate", path, *flags], capsys)
        flat = " ".join(shown.split())
        assert code == expected and "refuse a contract that needs one in SQL" in flat, shown


class TestADbtModel:
    @pytest.mark.parametrize(
        "written",
        [
            "'{{ env.TEAM_KEY }}'",
            "'${TEAM_KEY}'",
            "'{{ env_var('TEAM_KEY') }}'",
            "'{{ env_var ('TEAM_KEY') }}'",
            '"{{ env_var( "TEAM_KEY", \'x\') }}"',
        ],
    )
    def test_is_not_written_with_a_credential(self, written):
        build = _build({"sql": f"select {written} as id"})
        with pytest.raises(ModelCredentialError) as refused:
            _generate_embedded({"builds": [build], "exposes": []}, build)
        assert "properties.sql" in refused.value.what and "TEAM_KEY" in refused.value.what
        assert _VALUE not in str(refused.value)

    @pytest.mark.parametrize(
        "written",
        [
            "{{ env_var(var='BRANCH') }}",
            "{{ env_var('BRA' ~ 'NCH') }}",
            "{% set read = env_var %}{{ read('BRANCH') }}",
            "{% set branch = builtins.env_var('BRANCH') %}{{ branch }}",
            "{{ builtins['env_var']('BRANCH') }}",
            "{{ 'a}}' ~ env_var(name) }}",
        ],
    )
    def test_nor_with_a_variable_whose_name_is_not_written_out(self, written):
        with pytest.raises(ModelCredentialError, match="name written out"):
            model_sql(f"select '{written}' as id", "properties.sql")

    @pytest.mark.parametrize(
        "sql",
        [
            'select \'{{ env_var("BRANCH", "main") }}\' as id',
            "select '{{ env_var('BRANCH', env_var('REGION')) }}' as id",
            "select env_var from settings",
            "select '{{ my_env_var('BRANCH') }}' as id",
        ],
    )
    def test_another_text_is_written(self, sql):
        assert model_sql(sql, "properties.sql") == sql

    def test_nor_with_a_macro_that_wraps_it(self):
        with pytest.raises(ModelCredentialError, match="TEAM_KEY"):
            model_sql("select '{{ safe_env_var('TEAM_KEY') }}' as id", "properties.sql")

    def test_nor_is_a_stage_s_or_a_forged_one(self):
        from fluid_build.engines.base import TransformationIntent
        from fluid_build.engines.dbt.models import _generate_from_intent, _generate_multi_stage

        sql = f"select '{_held()}' as id"
        build = _build({"stages": [{"name": "one", "properties": {"sql": sql}}]})
        contract = {"builds": [build], "exposes": []}
        with pytest.raises(ModelCredentialError):
            _generate_multi_stage(contract, build)
        intent = TransformationIntent(stages=[{"name": "one", "sql": sql}])
        with pytest.raises(ModelCredentialError):
            _generate_from_intent(contract, intent)

    def test_keeps_refs_and_other_variables(self):
        text = model_sql("select * from {{ ref('a') }} where b = '{{ env.BRANCH }}'", "x")
        assert text == "select * from {{ ref('a') }} where b = '{{ env_var('BRANCH') }}'"


class TestWhatCounts:
    def test_stages_and_row_filters(self):
        contract = {
            "builds": [
                {
                    "properties": {
                        "stages": [
                            {"properties": {"sql": "select 1"}},
                            {"properties": {"sql": _held(), "parameters": {"a": [_held()]}}},
                        ]
                    }
                }
            ],
            "exposes": [
                {
                    "policy": {
                        "authz": {"rowFilters": [{"expression": f"t = '{_held()}'"}]},
                        "privacy": {"rowLevelPolicy": {"expression": _held()}},
                    }
                }
            ],
        }
        stage = "builds[0].properties.stages[1].properties"
        named = {"properties": {"stages": [{"name": _held(), "outputs": [_held()]}]}}
        assert [field for field, _name in credential_variables_in_sql({"builds": [named]})] == [
            "builds[0].properties.stages[0].name",
            "builds[0].properties.stages[0].outputs[0]",
        ]
        assert [field for field, _name in credential_variables_in_sql(contract)] == [
            f"{stage}.sql",
            f"{stage}.parameters.a[0]",
            "exposes[0].policy.authz.rowFilters[0].expression",
            "exposes[0].policy.privacy.rowLevelPolicy.expression",
        ]

    def test_tasks_rules_and_a_semantic_model(self):
        contract = {
            "orchestration": {
                "tasks": [{"name": "t", "sql": f"delete from x where k = {_held()}"}]
            },
            "exposes": [
                {
                    "semantics": {"metrics": [{"filter": _held(), "description": _held()}]},
                    "contract": {
                        "schema": [{"name": "id", "description": _held()}],
                        "dq": {"rules": [{"expression": _held()}]},
                        "invariants": [{"check": _held()}],
                    },
                }
            ],
        }
        assert [field for field, _name in credential_variables_in_sql(contract)] == [
            "exposes[0].semantics.metrics[0].filter",
            "exposes[0].contract.dq.rules[0].expression",
            "exposes[0].contract.invariants[0].check",
            "orchestration.tasks[0].sql",
        ]

    def test_parameters_beside_stages(self):
        properties = {"stages": [{"name": "one"}], "parameters": {"inputs": [{"path": _held()}]}}
        assert credential_variables_in_sql({"builds": [{"properties": properties}]}) == [
            ("builds[0].properties.parameters.inputs[0].path", "TEAM_KEY")
        ]

    def test_a_value_an_engine_quotes_is_masked(self):
        from fluid_build.build_runners.base import _register_placeholder_secrets
        from fluid_build.observability.secret_redactor import (
            forget_known_secrets,
            redact_secret_text,
        )

        try:
            _register_placeholder_secrets({"note": _held()})
            assert _VALUE not in redact_secret_text(f"no such table: {_VALUE}")
        finally:
            forget_known_secrets()

    def test_a_connection_and_a_credential_setting_do_not(self):
        source = {"connection": {"user": _held(), "password": _held("PARTNER_API_TOKEN")}}
        acquisition = {"properties": {"source": source, "parameters": {"x": _held()}}}
        signed_in = {"properties": {"sql": "select 1", "parameters": {"password": _held()}}}
        assert credential_variables_in_sql({"builds": [acquisition, signed_in, "x"]}) == []

    @pytest.mark.parametrize("shape", [{}, {"builds": None}, {"builds": [1], "exposes": [1]}])
    def test_other_shapes(self, shape):
        assert credential_variables_in_sql(shape) == []
