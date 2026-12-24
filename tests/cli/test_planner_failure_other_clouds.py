# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A GCP or Snowflake planner that fails stops ``generate iac`` and ``apply``, as AWS's does, and
the Snowflake planner takes the table names the module takes. Offline: no account is asked."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import generate_iac, main
from fluid_build.cli._apply_opentofu_engine import emit_module
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.governance_validation import check_planner
from fluid_build.providers._plan_validation import PlannerFailedError
from fluid_build.providers.snowflake.plan.planner import plan_actions, tasks_left_out_before
from fluid_build.providers.snowflake.util.types import map_fluid_type_to_snowflake
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = [pytest.mark.unit]

LOG = logging.getLogger("test.planner_failure_other_clouds")

_LOCATIONS: Dict[str, Dict[str, Any]] = {
    "snowflake": {
        "account": "library-main",
        "database": "SHELF_DB",
        "schema": "LENDING",
        "table": "LOAN_EVENTS",
    },
    "gcp": {
        "project": "library-1",
        "dataset": "library",
        "table": "loans",
        "region": "europe-west1",
    },
}
_FORMATS = {"snowflake": "snowflake_table", "gcp": "bigquery_table"}


def _contract(cloud: str = "snowflake", platform: str = "", **location: str) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {
            "layer": "Silver",
            "owner": {"team": "desk", "email": "desk@library.example.org"},
        },
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "version": "1.0.0",
                "binding": {
                    "platform": platform or cloud,
                    "format": _FORMATS[cloud],
                    "location": {**_LOCATIONS[cloud], **location},
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }
    if cloud == "snowflake":
        contract["builds"] = [
            {
                "id": "load",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS id"},
                "outputs": ["loans"],
                "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "snowflake"}},
            }
        ]
        tasks = [{"name": "ROLLUP", "sql": "SELECT 1", "schedule": "USING CRON 0 6 * * * UTC"}]
        contract["orchestration"] = {"engine": "none", "tasks": tasks}
    return contract


def _with_a_sql_build(contract: Dict[str, Any]) -> Dict[str, Any]:
    build = dict(_contract("snowflake")["builds"][0])
    build["execution"] = {"trigger": {"type": "manual"}, "runtime": {"platform": "gcp"}}
    return {**contract, "builds": [build]}


@pytest.fixture(autouse=True)
def _an_account_in_the_environment(monkeypatch, tmp_path):
    for name, value in {
        "SNOWFLAKE_ACCOUNT": "library-main",
        "SNOWFLAKE_DATABASE": "SHELF_DB",
        "SNOWFLAKE_SCHEMA": "LENDING",
        "SNOWFLAKE_WAREHOUSE": "LIBRARY_WH",
        "GOOGLE_CLOUD_PROJECT": "library-1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(tmp_path)


def _write(folder: Path, contract: Dict[str, Any]) -> str:
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return str(path)


def _run(capsys, *argv: str) -> tuple:
    code = main(list(argv))
    out = capsys.readouterr()
    return code, out.out + out.err


_PLANNERS = {
    "snowflake": "fluid_build.providers.snowflake.provider.plan_actions",
    "gcp": "fluid_build.providers.gcp.provider.plan_actions",
}


def _break(monkeypatch, cloud: str, text: str = "a-value-of-the-contract") -> None:
    def _raise(*_a, **_k):
        raise KeyError(text)

    monkeypatch.setattr(_PLANNERS[cloud], _raise)


class TestAPlannerThatFails:
    @pytest.mark.parametrize("cloud,name", [("snowflake", "Snowflake"), ("gcp", "GCP")])
    def test_generate_iac_writes_no_module(self, tmp_path, monkeypatch, capsys, cloud, name):
        _break(monkeypatch, cloud)
        out = tmp_path / "iac"
        path = _write(tmp_path, _contract(cloud))
        code, shown = _run(capsys, "generate", "iac", path, "--out", str(out))
        assert code == 1 and f"could not be planned for {name}" in " ".join(shown.split()), shown
        assert not out.exists()

    @pytest.mark.parametrize("cloud", ["snowflake", "gcp"])
    def test_apply_builds_no_module(self, monkeypatch, cloud):
        _break(monkeypatch, cloud)
        with pytest.raises(PlannerFailedError) as stopped:
            emit_module(get_iac_plugin(cloud), _contract(cloud), None, LOG)
        assert "KeyError" in str(stopped.value)
        assert "a-value-of-the-contract" not in str(stopped.value)

    @pytest.mark.parametrize("cloud", ["snowflake", "gcp"])
    def test_plan_writes_no_plan(self, tmp_path, monkeypatch, capsys, cloud):
        _break(monkeypatch, cloud)
        out = tmp_path / "plan.json"
        code, shown = _run(capsys, "plan", _write(tmp_path, _contract(cloud)), "--out", str(out))
        assert code == 1 and not out.exists(), shown

    def test_a_product_without_an_id_is_said_so(self, monkeypatch):
        _break(monkeypatch, "snowflake")
        contract = _contract()
        del contract["id"]
        with pytest.raises(PlannerFailedError, match="a product without an `id` could not be"):
            generate_iac.native_actions(contract, LOG, offline=True)

    def test_the_module_of_another_cloud_is_not_stopped(self, monkeypatch):
        _break(monkeypatch, "snowflake")
        assert generate_iac.native_actions(_contract(), LOG, offline=True, target="gcp") == []

    def test_a_project_that_nobody_named_is_still_best_effort(self, monkeypatch):
        from fluid_build.providers.gcp.util.config import no_adc_lookup

        for name in ("GOOGLE_CLOUD_PROJECT", "FLUID_PROJECT", "GCLOUD_PROJECT"):
            monkeypatch.delenv(name, raising=False)
        contract = _contract("gcp")
        del contract["exposes"][0]["binding"]["location"]["project"]
        with no_adc_lookup():
            assert generate_iac.native_actions(contract, LOG, offline=True, target="gcp") == []

    @pytest.mark.parametrize("cloud,name", [("snowflake", "Snowflake"), ("gcp", "GCP")])
    def test_validate_says_it_before(self, tmp_path, monkeypatch, capsys, cloud, name):
        path = _write(tmp_path, _contract(cloud))
        assert _run(capsys, "validate", path)[0] == 0

        def _raise(*_a, **_k):
            raise KeyError("x")

        monkeypatch.setattr(f"fluid_build.providers.{cloud}.plan.planner.plan_actions", _raise)
        code, shown = _run(capsys, "validate", path)
        assert code == 1 and f"The {name} planner stopped with KeyError" in shown, shown

    def test_the_emitter_s_own_refusal_comes_first(self, tmp_path, monkeypatch, capsys):
        """It names the field; the planner's failure on the same field only its class."""
        contract = _contract()
        contract["orchestration"]["tasks"] = None
        path = _write(tmp_path, contract)
        for argv in (["generate", "iac", path, "--out", str(tmp_path / "iac")], ["validate", path]):
            code, shown = _run(capsys, *argv)
            assert code == 1 and "orchestration.tasks" in shown, shown
            assert "could not be planned" not in shown and "planner stopped" not in shown, shown

    def test_only_the_cloud_that_plans_is_checked(self):
        check_planner(_contract("gcp"), "snowflake")
        check_planner({"exposes": None}, "gcp")


class TestCheckPlanner:
    """``fluid validate`` plans what ``apply`` would: placeholders filled in."""

    def _planner(self, monkeypatch, refuse) -> List[str]:
        """Records the table each run is given, and fails where ``refuse(table)``."""
        seen: List[str] = []

        def _plan(contract, *_a, **_k):
            seen.append(contract["exposes"][0]["binding"]["location"]["table"])
            if refuse(seen[-1]):
                raise KeyError("x")
            return []

        monkeypatch.setattr("fluid_build.providers.snowflake.plan.planner.plan_actions", _plan)
        return seen

    def test_a_variable_that_is_set_is_filled_in(self, monkeypatch):
        monkeypatch.setenv("LIBRARY_TABLE", "LOANS")
        seen = self._planner(monkeypatch, lambda table: True)
        with pytest.raises(KeyError):
            check_planner(_contract(table="{{ env.LIBRARY_TABLE }}"), "snowflake")
        assert seen == ["LOANS"]

    @pytest.mark.parametrize("refused", ["placeholder", "1"])
    def test_an_error_that_a_value_would_end_is_not_reported(self, monkeypatch, refused):
        monkeypatch.delenv("LIBRARY_TABLE", raising=False)
        self._planner(monkeypatch, lambda table: table == refused)
        check_planner(_contract(table="{{ env.LIBRARY_TABLE }}"), "snowflake")

    def test_an_error_that_no_value_ends_is_reported(self, monkeypatch):
        monkeypatch.delenv("LIBRARY_TABLE", raising=False)
        self._planner(monkeypatch, lambda table: True)
        with pytest.raises(KeyError):
            check_planner(_contract(table="{{ env.LIBRARY_TABLE }}"), "snowflake")


class TestATypeTheModuleTakes:
    @pytest.mark.parametrize(
        "declared,written",
        [
            ("varchar(max)", "VARCHAR"),
            ("char(max)", "VARCHAR"),
            ("binary(max)", "BINARY"),
            ("VARBINARY(MAX)", "BINARY"),
            ("varchar()", "VARCHAR"),
            ("decimal( )", "NUMBER(38,10)"),
        ],
    )
    def test_is_planned_too(self, declared, written):
        contract = _contract()
        contract["exposes"][0]["contract"]["schema"][0]["type"] = declared
        module, _actions = emit_module(get_iac_plugin("snowflake"), contract, None, LOG)
        assert "snowflake_task" in json.loads(module)["resource"]
        assert map_fluid_type_to_snowflake(declared) == written


class TestABigQueryName:
    @pytest.mark.parametrize(
        "field,name",
        [("table", "loan-events"), ("table", "loan events"), ("project", "example.com:library")],
    )
    def test_that_the_module_takes_does_not_stop_it(self, field, name):
        contract = _with_a_sql_build(_contract("gcp", **{field: name}))
        module, _actions = emit_module(get_iac_plugin("gcp"), contract, None, LOG)
        (table,) = json.loads(module)["resource"]["google_bigquery_table"].values()
        assert table["table_id" if field == "table" else field] == name

    def test_the_sql_quotes_what_is_no_plain_name_only(self):
        from fluid_build.providers.gcp.plan.planner import plan_actions as plan_gcp

        def _sql(**location: str) -> str:
            contract = _with_a_sql_build(_contract("gcp", **location))
            actions = plan_gcp(contract, "library-1", "europe-west1", LOG)
            return next(a["sql"] for a in actions if a["op"] == "bq.sql.execute")

        assert _sql().startswith("INSERT INTO `library-1.library.loans`\n")
        assert _sql(table="loan`s").startswith("INSERT INTO `library-1`.`library`.`loan\\`s`\n")

    def test_the_plan_adds_nothing_to_its_module(self, monkeypatch):
        """So nothing new appears where an earlier release went on without the plan."""
        contract = _with_a_sql_build(_contract("gcp", table="loan-events"))
        contract["orchestration"] = {"engine": "airflow", "schedule": "0 6 * * *"}
        assert FluidSchemaManager().validate_contract(contract, offline_only=True).is_valid
        planned, actions = emit_module(get_iac_plugin("gcp"), contract, None, LOG)
        monkeypatch.setattr(engine, "native_actions", lambda *_a, **_k: [])
        unplanned, _none = emit_module(get_iac_plugin("gcp"), contract, None, LOG)
        assert actions and planned == unplanned

    @pytest.mark.parametrize("value", [None, "library-2"])
    def test_validate_reads_a_placeholder_as_apply_does(self, tmp_path, monkeypatch, capsys, value):
        monkeypatch.delenv("LIBRARY_PROJECT", raising=False)
        if value:
            monkeypatch.setenv("LIBRARY_PROJECT", value)
        contract = _with_a_sql_build(_contract("gcp", project="{{ env.LIBRARY_PROJECT }}"))
        code, shown = _run(capsys, "validate", _write(tmp_path, contract))
        assert code == 0 and "planner stopped" not in shown, shown


class TestTheNameOfThePlatform:
    @pytest.mark.parametrize("platform", ["bigquery", "gcs", "google", "GCP"])
    def test_a_google_service_is_planned_as_gcp(self, monkeypatch, platform):
        asked: List[str] = []

        class Native:
            def plan(self, contract: Any) -> list:
                return []

        monkeypatch.setattr(
            "fluid_build.cli._common.build_provider",
            lambda name, *_a: asked.append(name) or Native(),
        )
        generate_iac.native_actions(_contract("gcp", platform), LOG, offline=True)
        assert asked == ["gcp"]


class TestATableNameThatNeedsQuotes:
    @pytest.mark.parametrize(
        "field,name",
        [
            ("table", "LOAN-EVENTS"),
            ("table", "Loan Events"),
            ("schema", "LENDING-2"),
            ("database", "SHELF-DB"),
        ],
    )
    def test_the_module_keeps_its_task(self, field, name):
        module, _actions = emit_module(
            get_iac_plugin("snowflake"), _contract(**{field: name}), None, LOG
        )
        (task,) = json.loads(module)["resource"]["snowflake_task"].values()
        assert task["name"] == "ROLLUP" and task["started"] is True

    def _load(self, contract: Dict[str, Any]) -> Dict[str, Any]:
        actions = plan_actions(contract, "a", "w", None, "PUBLIC", None)
        return next(a for a in actions if a["op"] == "sf.sql.execute")

    def test_the_sql_quotes_what_is_no_plain_name_only(self):
        assert self._load(_contract())["sql"].startswith(
            "INSERT INTO SHELF_DB.LENDING.LOAN_EVENTS\n"
        )
        quoted = self._load(_contract(table='LOAN"; DROP TABLE X --'))
        assert quoted["sql"].startswith('INSERT INTO SHELF_DB.LENDING."LOAN""; DROP TABLE X --"\n')
        assert quoted["quoted_names"] == ['LOAN"; DROP TABLE X --']
        assert "quoted_names" not in self._load(_contract())


class TestPlanNamesTheTask:
    def _plan(self, tmp_path, capsys, contract) -> str:
        path = _write(tmp_path, contract)
        code, shown = _run(capsys, "plan", path, "--out", str(tmp_path / "p.json"))
        assert code == 0, shown
        return " ".join(shown.split())

    def test_that_an_earlier_release_left_out(self, tmp_path, capsys):
        shown = self._plan(tmp_path, capsys, _contract(table="LOAN-EVENTS"))
        assert "the Snowflake task ROLLUP is part of this plan" in shown
        assert "because of the name LOAN-EVENTS" in shown and "it starts by itself" in shown

    @pytest.mark.parametrize("command", [("apply", "--dry-run"), ("plan", "--tofu")])
    def test_and_so_does_what_opens_the_engine(self, tmp_path, monkeypatch, capsys, command):
        """``apply`` and ``plan --tofu`` build the module there; stopped before ``tofu init``."""
        from fluid_build.cli._common import CLIError
        from fluid_build.iac import runner

        def _stop(_eng):
            raise CLIError(1, "stopped_by_the_test", {})

        monkeypatch.setattr(runner, "tofu_path", lambda: "/nonexistent/tofu")
        monkeypatch.setattr(runner, "require_tofu_version", lambda: None)
        monkeypatch.setattr(engine, "_refuse_unsupported_host", _stop)
        verb, flag = command
        code, shown = _run(capsys, verb, _write(tmp_path, _contract(table="LOAN-EVENTS")), flag)
        assert code == 1 and "stopped_by_the_test" in shown, shown
        assert "the Snowflake task ROLLUP is part of this plan" in " ".join(shown.split())

    @pytest.mark.parametrize("declared", ["varchar(max)", "VARBINARY(MAX)", "decimal( )"])
    def test_that_a_column_s_type_had_cost(self, tmp_path, capsys, declared):
        contract = _contract()
        contract["exposes"][0]["contract"]["schema"][0]["type"] = declared
        shown = self._plan(tmp_path, capsys, contract)
        assert "the Snowflake task ROLLUP is part of this plan" in shown
        assert f"because of the column type {declared}" in shown

    @pytest.mark.parametrize("declared", ["varchar(20)", "decimal(18, 2)", "string"])
    def test_and_no_other_type_does(self, tmp_path, capsys, declared):
        contract = _contract()
        contract["exposes"][0]["contract"]["schema"][0]["type"] = declared
        assert "ROLLUP" not in self._plan(tmp_path, capsys, contract)

    def test_one_that_is_not_enabled_does_not_start(self, tmp_path, capsys):
        contract = _contract(table="LOAN-EVENTS")
        contract["orchestration"]["tasks"][0]["enabled"] = False
        shown = self._plan(tmp_path, capsys, contract)
        assert "suspended, as enabled: false asks" in shown and "starts by itself" not in shown

    def test_and_says_nothing_where_the_task_was_there(self, tmp_path, capsys):
        assert "ROLLUP" not in self._plan(tmp_path, capsys, _contract())

    @pytest.mark.parametrize("cloud,said", [("snowflake", True), ("gcp", False)])
    def test_only_for_the_module_that_holds_it(self, capsys, cloud, said):
        """The first expose's cloud plans, whatever cloud the module is for."""
        from fluid_build.cli.plan import note_tasks_left_out_before

        actions = [
            {"op": "sf.sql.execute", "quoted_names": ["LOAN-EVENTS"]},
            {"op": "sf.task.ensure", "name": "ROLLUP"},
        ]
        note_tasks_left_out_before(get_iac_plugin(cloud), _contract(), actions)
        assert ("ROLLUP" in capsys.readouterr().out) is said

    def test_a_name_that_is_not_filled_in_here_says_nothing(self):
        actions = [{"op": "sf.sql.execute", "quoted_names": ["{{ env.LOANS }}"]}]
        assert tasks_left_out_before([*actions, {"op": "sf.task.ensure", "name": "X"}]) == []
