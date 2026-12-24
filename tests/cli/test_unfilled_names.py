# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A name or a place that still holds a placeholder stops plan, apply and generate iac.

A variable whose name looks like a credential's is not filled in, so a table named
``{{ env.TEAM_KEY }}`` would be another table than the one that exists. Nothing here starts
OpenTofu or reaches a cloud.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.iac import runner
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.unfilled_names import refuse_unfilled_names, unfilled_names

pytestmark = [pytest.mark.unit]

_HELD = "{{ env.TEAM_KEY }}"
_VALUE = "members-from-the-shell"

#: Per cloud: a binding with plain names, and the location fields a placeholder may stand in.
_CLOUDS: Dict[str, Any] = {
    "aws": (
        "parquet",
        {
            "bucket": "library-data",
            "path": "loans/",
            "database": "library",
            "table": "loans",
            "region": "eu-west-1",
        },
        ("bucket", "path", "database", "table", "region"),
    ),
    "gcp": (
        "bigquery_table",
        {"project": "library-1", "dataset": "library", "table": "loans", "region": "europe-west1"},
        ("project", "dataset", "table", "region"),
    ),
    "snowflake": (
        "snowflake_table",
        {"account": "library-main", "database": "LIBRARY", "schema": "PUBLIC", "table": "LOANS"},
        ("account", "database", "schema", "table"),
    ),
    "databricks": (
        "delta_table",
        {"database": "library", "schema": "public", "table": "loans"},
        ("database", "schema", "table"),
    ),
}
_FIELDS = [(cloud, field) for cloud, (_f, _l, fields) in _CLOUDS.items() for field in fields]


def _document(cloud: str, **location: str) -> Dict[str, Any]:
    form, plain, _fields = _CLOUDS[cloud]
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {
            "layer": "Bronze",
            "owner": {"team": "desk", "email": "desk@library.example.org"},
        },
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "version": "1.0.0",
                "binding": {
                    "platform": cloud,
                    "format": form,
                    "location": {**plain, **location},
                },
                "contract": {"schema": [{"name": "id", "type": "integer", "required": True}]},
            }
        ],
    }


def _write(folder: Path, document: Dict[str, Any]) -> Path:
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _the_variable_is_set(monkeypatch, tmp_path):
    monkeypatch.setenv("TEAM_KEY", _VALUE)
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "warehouse-1")
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def started(monkeypatch) -> list:
    """Every OpenTofu command that would have started, bar the version check."""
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


def _assert_refused(code: int, shown: str, field: str) -> None:
    flat = " ".join(shown.split())
    assert code == 1, shown
    assert f"exposes[0].binding.location.{field} needs TEAM_KEY" in flat, shown
    assert "rename the variable" in flat, shown
    assert _VALUE not in shown


class TestEachCloud:
    @pytest.mark.parametrize("cloud,field", _FIELDS)
    def test_generate_iac_refuses_and_writes_no_module(self, tmp_path, capsys, cloud, field):
        path = _write(tmp_path, _document(cloud, **{field: _HELD}))
        code, shown = _run(["generate", "iac", path, "--out", tmp_path / "iac"], capsys)
        _assert_refused(code, shown, field)
        assert not (tmp_path / "iac").exists()

    @pytest.mark.parametrize("cloud", sorted(_CLOUDS))
    def test_plan_refuses_and_writes_no_plan(self, tmp_path, capsys, started, cloud):
        path = _write(tmp_path, _document(cloud, table=_HELD))
        code, shown = _run(["plan", path, "--out", tmp_path / "plan.json"], capsys)
        _assert_refused(code, shown, "table")
        assert not (tmp_path / "plan.json").exists()
        assert started == []

    @pytest.mark.parametrize("cloud", sorted(_CLOUDS))
    def test_apply_stops_before_any_state_is_read(self, tmp_path, capsys, started, cloud):
        """So a table that exists is not planned anew under the placeholder's name."""
        path = _write(tmp_path, _document(cloud, table=_HELD))
        code, shown = _run(["apply", path, "--yes"], capsys)
        _assert_refused(code, shown, "table")
        assert started == []
        assert list(tmp_path.rglob("main.tf.json")) == []

    @pytest.mark.parametrize("cloud", sorted(_CLOUDS))
    def test_plain_names_still_give_a_module(self, tmp_path, capsys, cloud):
        path = _write(tmp_path, _document(cloud))
        code, shown = _run(["generate", "iac", path, "--out", tmp_path / "iac"], capsys)
        assert code == 0, shown

    def test_a_variable_with_another_name_is_filled_in(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setenv("TEAM_TABLE", "loans_2")
        path = _write(tmp_path, _document("aws", table="{{ env.TEAM_TABLE }}"))
        code, shown = _run(["generate", "iac", path, "--out", tmp_path / "iac"], capsys)
        assert code == 0, shown
        assert "loans_2" in (tmp_path / "iac" / "main.tf.json").read_text()


class TestPlanWithAnotherVariableUnset:
    def test_an_unset_variable_does_not_turn_the_refusal_into_a_warning(
        self, tmp_path, capsys, monkeypatch, started
    ):
        monkeypatch.delenv("LIBRARY_BUCKET", raising=False)
        document = _document("aws", table=_HELD, bucket="{{ env.LIBRARY_BUCKET }}")
        code, shown = _run(
            ["plan", _write(tmp_path, document), "--out", tmp_path / "plan.json"], capsys
        )
        _assert_refused(code, shown, "table")


class TestWhatCounts:
    def test_ids_the_whole_binding_and_the_builds_resources(self):
        contract = {
            "id": f"library.{_HELD}",
            "packaging": {"mode": "shared", "pool": _HELD},
            "exposes": [
                {
                    "exposeId": _HELD,
                    "id": _HELD,
                    "binding": {
                        "encryption": {"kms": "{{ env.FLUID_ENCRYPTION_KEY }}"},
                        "location": {"paths": ["plain", _HELD]},
                    },
                }
            ],
            "builds": [{"execution": {"runtime": {"resources": {"warehouse": _HELD}}}}],
        }
        assert unfilled_names(contract) == [
            ("id", "TEAM_KEY"),
            ("packaging.pool", "TEAM_KEY"),
            ("exposes[0].exposeId", "TEAM_KEY"),
            ("exposes[0].id", "TEAM_KEY"),
            ("exposes[0].binding.encryption.kms", "FLUID_ENCRYPTION_KEY"),
            ("exposes[0].binding.location.paths[1]", "TEAM_KEY"),
            ("builds[0].execution.runtime.resources.warehouse", "TEAM_KEY"),
        ]

    def test_texts_labels_connections_and_other_placeholders_do_not(self):
        contract = {
            "id": "library.loans",
            "description": _HELD,
            "exposes": [
                {
                    "exposeId": "loans",
                    "description": _HELD,
                    "labels": {"team": _HELD},
                    "binding": {
                        "labels": {"team": _HELD},
                        "tags": [_HELD],
                        "description": _HELD,
                        "comment": _HELD,
                        "properties": {"password": "{{ env.PGPASSWORD }}"},
                        "location": {"table": "{{ env.TABLE }}", "kms": "{{ env.KMS_KEY }}"},
                    },
                }
            ],
            "builds": [
                {"properties": {"source": {"connection": {"password": "{{ env.PGPASSWORD }}"}}}}
            ],
        }
        assert unfilled_names(contract) == []
        refuse_unfilled_names(contract)

    @pytest.mark.parametrize("shape", [{}, {"exposes": None, "builds": ["x"]}, {"exposes": [1]}])
    def test_a_contract_without_these_blocks(self, shape):
        assert unfilled_names(shape) == []

    def test_a_long_list_is_counted(self):
        exposes = [{"exposeId": _HELD} for _ in range(9)]
        with pytest.raises(UnsupportedBindingError, match="and 3 more"):
            refuse_unfilled_names({"exposes": exposes})


class TestVerify:
    @pytest.mark.parametrize("field", ["database", "schema", "table"])
    def test_snowflake_is_not_asked_for_a_value(self, tmp_path, capsys, monkeypatch, field):
        from fluid_build.cli import verify

        asked: list = []

        def _verify(**kwargs):
            asked.append({key: kwargs[key] for key in ("database", "schema", "table")})
            return {"status": "error", "error": "not asked", "exists": False}

        monkeypatch.setattr(verify, "verify_snowflake_table", _verify)
        path = _write(tmp_path, _document("snowflake", **{field: _HELD}))
        report = tmp_path / "report.json"
        _code, shown = _run(["verify", path, "--out", report], capsys)
        assert asked and asked[0][field] == _HELD
        assert _VALUE not in shown + report.read_text()


class TestSnowflakeSettings:
    def test_a_credential_setting_still_reads_its_variable(self, monkeypatch):
        from fluid_build.providers.snowflake.util.config import _normalize_value

        monkeypatch.setenv("SNOWFLAKE_PASSWORD", "made-up")
        written = "{{ env.SNOWFLAKE_PASSWORD }}"
        assert _normalize_value("password", written) == "made-up"
        assert _normalize_value("database", written) == written


class TestADatasetNameOfARunner:
    @pytest.mark.parametrize(
        "engine,setting",
        [("dlt", "dataset_name"), ("dlt", "pipeline_name"), ("meltano", "dataset_name")],
    )
    @pytest.mark.parametrize("on_its_own", [True, False])
    def test_is_refused_as_written(self, engine, setting, on_its_own):
        from fluid_build.build_runners.base import _refuse_credential_names as check
        from fluid_build.util.env_templates import EnvTemplateError

        build = {"id": "b", "properties": {engine: {setting: f"raw_{_HELD}"}}}
        contract, alone = ({}, build) if on_its_own else ({"builds": [build]}, {})
        with pytest.raises(EnvTemplateError) as refused:
            check(contract, alone)
        assert f"properties.{engine}.{setting}" in refused.value.what
        assert "TEAM_KEY" in refused.value.what and _VALUE not in str(refused.value)

    def test_a_connection_and_a_plain_name_pass(self):
        from fluid_build.build_runners.base import _refuse_credential_names as check

        source = {"connection": {"password": "{{ env.PGPASSWORD }}"}}
        dlt = {"dataset_name": "raw_{{ env.STAGE }}"}
        check({"builds": [{"properties": {"source": source, "dlt": dlt}}, "x"]}, None)


class TestALocalContract:
    def _local(self, tmp_path: Path) -> Path:
        document = _document("aws")
        document["exposes"][0]["binding"] = {
            "platform": "local",
            "format": "csv",
            "location": {"path": f"out/{_HELD}/loans.csv"},
        }
        return _write(tmp_path, document)

    @pytest.mark.parametrize("command", [["apply", "--yes"], ["verify"], ["diff"]])
    def test_no_path_is_named_after_a_value(self, tmp_path, capsys, command):
        name, *flags = command
        code, shown = _run([name, self._local(tmp_path), *flags], capsys)
        # diff reads only: it reports the expose as an error and exits 0.
        assert (code == 0) == (name == "diff") and "TEAM_KEY" in shown, shown
        assert _VALUE not in shown
        assert [p for p in tmp_path.rglob("*") if _VALUE in str(p)] == []

    @pytest.mark.parametrize("chosen", [[], ["--build-id", "count"]])
    def test_an_inline_sql_build_writes_no_file_named_after_a_value(self, tmp_path, capsys, chosen):
        path = self._local(tmp_path)
        document = yaml.safe_load(path.read_text())
        document["builds"] = [
            {
                "id": "count",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS id"},
                "outputs": ["loans"],
                "execution": {
                    "trigger": {"type": "manual"},
                    "runtime": {"platform": "local"},
                },
            }
        ]
        mode = ["--mode", "amend-and-build"]
        code, shown = _run(["apply", _write(tmp_path, document), "--yes", *mode, *chosen], capsys)
        assert code == 1 and "TEAM_KEY" in shown, shown
        assert _VALUE not in shown
        assert [p for p in tmp_path.rglob("*") if _VALUE in str(p)] == []

    def test_verify_does_not_print_a_value_as_an_iceberg_table(self, tmp_path, capsys):
        document = _document("aws")
        document["exposes"][0]["binding"] = {
            "platform": "local",
            "format": "iceberg",
            "location": {
                "catalog": "lakekeeper",
                "uri": "http://127.0.0.1:9/catalog",
                "warehouse": "library",
                "database": "bronze",
                "table": _HELD,
            },
        }
        _code, shown = _run(["verify", _write(tmp_path, document)], capsys)
        assert "TEAM_KEY" in shown and _VALUE not in shown, shown


class TestEveryPlaceAsksTheSameRule:
    """``TEAM_KEY`` is held back by the wider rule only."""

    def test_the_resolver_and_what_waits_for_a_value(self):
        from fluid_build.util.env_templates import missing_fields, render_contract

        assert render_contract({"a": _HELD}) == {"a": _HELD}
        assert missing_fields({"a": _HELD}, environ={}) == {}

    def test_a_url_of_an_acquisition(self):
        from fluid_build.util.env_templates import EnvTemplateError, check_host_templates

        with pytest.raises(EnvTemplateError):
            check_host_templates({"uri": f"https://catalog.example/{_HELD}/c"})

    def test_dbt_names(self):
        from fluid_build.engines.dbt.profiles import contract_jinja
        from fluid_build.engines.dbt.schema_yml import _snowflake_name_jinja

        assert contract_jinja(_HELD)[0] is None
        assert _snowflake_name_jinja(_HELD, "table")[0] is None

    def test_the_dbt_runner_looks_for_the_value_as_well(self):
        from fluid_build.build_runners.dbt.profiles import _credentials_in

        assert _credentials_in(f"x_{_VALUE}") == {"TEAM_KEY"}

    @pytest.mark.parametrize("name", ["KMS_KEY", "GIT_AUTHOR_NAME"])
    def test_the_dbt_runner_does_not_look_for_these(self, monkeypatch, name):
        from fluid_build.build_runners.dbt.profiles import _credentials_in

        monkeypatch.setenv(name, "library-shelf")
        assert _credentials_in("x_library-shelf") == set()

    def test_a_snowflake_region_an_export_and_a_location(self):
        from fluid_build.build_runners._embedded_sql_io import ConsumesResolutionError, _resolve_env
        from fluid_build.cli._verify_athena import _unresolved_template
        from fluid_build.iac.providers.snowflake_region import names_a_secret
        from fluid_build.providers._export_safety import _text_is_internal
        from fluid_build.providers.local.iceberg_publish import _credential_problem

        assert names_a_secret(_HELD) and _text_is_internal(_HELD)
        assert "looks like a credential" in (_unresolved_template("table", _HELD) or "")
        with pytest.raises(ConsumesResolutionError):
            _resolve_env(_HELD, field_name="path", where="consumes[0]")
        binding = {"location": {"uri": f"https://c/{_HELD}", "namespace": "n", "table": "t"}}
        assert _credential_problem({"exposeId": "loans", "binding": binding}) is not None


class TestWhatIsWritten:
    @pytest.mark.parametrize(
        "name", ["FLUID_ENCRYPTION_KEY", "APP_PWD", "GCP_SERVICE_ACCOUNT_JSON"]
    )
    def test_a_value_reaches_no_text_of_a_module(self, tmp_path, capsys, monkeypatch, name):
        monkeypatch.setenv(name, "a-value-to-keep")
        document = _document("aws")
        document["exposes"][0]["contract"]["schema"][0]["description"] = f"{{{{ env.{name} }}}}"
        path = _write(tmp_path, document)
        code, shown = _run(["generate", "iac", path, "--out", tmp_path / "iac"], capsys)
        module = (tmp_path / "iac" / "main.tf.json").read_text()
        assert code == 0 and "a-value-to-keep" not in module + shown
        assert name in module and json.loads(module)
