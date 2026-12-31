# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column type that is not one data type: in a 0.8.0 contract ``fluid validate`` and every
command that acts refuse it, and in a task's columns ``fluid generate schedule`` does."""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build import _column_type_gate, _schema_versions
from fluid_build._contract_loader import read_upstream_contract
from fluid_build.providers.local.column_types import local_type_refusals
from fluid_build.util.one_type import is_one_type
from tests.cli import test_unknown_version_stops_every_command as every_command

pytestmark = pytest.mark.unit

#: The empty project folder of that test, a fixture.
work = every_command.work

PREVIEW = "0.8.0-preview.1"
BAD = "int, extra_column int"
REFUSAL = "does not read as one data type"


def _contract(kind: str = BAD, version: str = PREVIEW) -> Dict[str, Any]:
    contract = {**copy.deepcopy(every_command._BASE), "fluidVersion": version}
    contract["exposes"][0]["contract"]["schema"] = [{"name": "id", "type": kind}]
    return contract


@pytest.mark.parametrize(
    ("kind", "one"),
    [
        ("ARRAY(NUMBER NOT NULL)", True),  # Snowflake's structured types
        ("MAP(VARCHAR, NUMBER(10,2) NOT NULL)", True),
        ("OBJECT(size NUMBER NOT NULL, label VARCHAR)", True),
        ("NUMBER NOT NULL", False),  # a constraint of a column is no part of its type
        ("ARRAY(NUMBER NOT)", False),
        ("ARRAY(NUMBER NOT NULL DEFAULT 1)", False),
    ],
)
def test_not_null_belongs_to_a_part_of_a_type_only(kind: str, one: bool) -> None:
    assert is_one_type(kind) is one


class TestTheGate:
    def test_validate_names_the_place_of_the_column(self, work, capfd, caplog) -> None:
        every_command._write(_contract())

        code, said = every_command._run(
            ["validate", every_command.CONTRACT, "--offline"], capfd, caplog
        )

        assert code == 1, said[-2000:]
        assert "/exposes/0/contract/schema/0/type" in said and REFUSAL in said, said[-2000:]
        assert "'id'" in said and "int, extra_column int" in said, said[-2000:]
        assert "no command of this data-product-forge" not in said, said[-2000:]

    def test_spec_only_accepts_it_as_the_specification_does(self, work, capfd, caplog) -> None:
        every_command._write(_contract())

        code, said = every_command._run(
            ["validate", every_command.CONTRACT, "--spec-only"], capfd, caplog
        )

        assert code == 0, said[-2000:]

    def test_a_type_that_is_one_passes(self, work, capfd, caplog) -> None:
        every_command._write(_contract("decimal(18,4)"))

        code, said = every_command._run(
            ["validate", every_command.CONTRACT, "--offline"], capfd, caplog
        )

        assert code == 0, said[-2000:]

    def test_nested_columns_and_fields_inside_a_type_text_count(self) -> None:
        columns: List[Dict[str, Any]] = [
            {"name": "a", "type": "struct", "fields": [{"name": "b", "type": BAD}]},
            {"name": "c", "type": "array", "element": {"type": BAD}},
            {"name": "d", "type": "map", "key": {"type": "string"}, "value": {"type": BAD}},
            {"name": "e", "type": "struct<f:int default 1>"},
            {"name": "g", "type": "array<struct<h:int>>"},
        ]
        contract = _contract()
        contract["exposes"][0]["contract"]["schema"] = columns

        paths = [path[3:] for path, _message in _column_type_gate.unread_types(contract)]

        assert sorted(paths) == [
            ("schema", 0, "fields", 0, "type"),
            ("schema", 1, "element", "type"),
            ("schema", 2, "value", "type"),
            ("schema", 3, "type"),
        ]

    @pytest.mark.parametrize("version", ["0.7.5", "0.7.6", "0.7.7"])
    def test_an_older_contract_is_read_as_before(self, version: str) -> None:
        assert _schema_versions.why_not_act(_contract(BAD, version)) is None

    def test_a_column_that_points_back_at_itself_is_no_hang(self) -> None:
        column: Dict[str, Any] = {"name": "a", "type": BAD}
        column["fields"] = [column]
        contract = _contract()
        contract["exposes"][0]["contract"]["schema"] = [column]

        assert len(_column_type_gate.unread_types(contract)) == 1

    def test_an_upstream_contract_is_read_without_a_warning(self, work, caplog) -> None:
        every_command._write(_contract())

        with caplog.at_level(logging.WARNING):
            read_upstream_contract(every_command.CONTRACT, None, logging.getLogger("test"))

        assert "does not know" not in caplog.text

    @pytest.mark.parametrize("command", sorted(every_command.ACTS))
    def test_a_command_that_acts_refuses_before_it_writes(
        self, command, work, monkeypatch, capfd, caplog
    ) -> None:
        every_command._write(_contract())
        if command == "compute resolve":
            Path("fluid.compute.yaml").write_text(every_command._POLICY, encoding="utf-8")
        bundle = ""
        if "{b}" in every_command.ACTS[command]:
            bundle = every_command._bundle_as_a_newer_forge_would(monkeypatch)
        args = [
            a.replace("{c}", every_command.CONTRACT).replace("{b}", bundle)
            for a in every_command.ACTS[command]
        ]
        before = every_command._files(work)

        code, said = every_command._run([*command.split(), *args], capfd, caplog)

        assert code == 1, f"exit {code}: {said[-2000:]}"
        assert REFUSAL in said, said[-2000:]
        assert every_command._files(work) == before, "something was written before the refusal"


def _bigquery(kind: str) -> Dict[str, Any]:
    contract = _contract(kind)
    del contract["builds"]
    contract["exposes"][0]["binding"] = {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {"project": "garden-project", "dataset": "shop", "table": "orders"},
    }
    return contract


class TestBigQueryNames:
    def test_plan_refuses_a_name_bigquery_does_not_have(self, work, capfd, caplog) -> None:
        every_command._write(_bigquery("mood"))
        before = every_command._files(work)

        code, said = every_command._run(
            ["plan", every_command.CONTRACT, "--out", "plan.json"], capfd, caplog
        )

        assert code == 1, said[-2000:]
        assert "'id'" in said and "'mood'" in said, said[-2000:]
        assert "string, integer, bigint, numeric" in said, said[-2000:]
        assert every_command._files(work) == before

    def test_plan_takes_a_name_it_has(self, work, capfd, caplog) -> None:
        every_command._write(_bigquery("string"))

        code, said = every_command._run(
            ["plan", every_command.CONTRACT, "--out", "plan.json"], capfd, caplog
        )

        assert code == 0, said[-2000:]


def _tasks(kind: str, version: str) -> Dict[str, Any]:
    contract = _contract("integer", version)
    del contract["builds"]
    contract["exposes"][0]["binding"] = {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "SHOP", "schema": "SALES", "table": "ORDERS"},
    }
    contract["orchestration"] = {
        "engine": "airflow",
        "schedule": "0 2 * * *",
        "tasks": [
            {
                "taskId": "make_table",
                "type": "provider_action",
                "action": "sf.table.create_table",
                "params": {
                    "database": "SHOP",
                    "schema": "SALES",
                    "table": "ORDERS",
                    "columns": [{"name": "who", "type": kind}],
                },
            }
        ],
    }
    return contract


SCHEDULE = ["generate", "schedule", every_command.CONTRACT, "--scheduler", "airflow", "-o", "dags"]


@pytest.mark.parametrize("version", ["0.7.6", "0.7.7", PREVIEW])
class TestATaskColumn:
    @pytest.mark.parametrize(
        "kind", ["int, extra_column int", "string default current_user()", "int) as select (1"]
    )
    def test_the_schedule_is_refused(self, version, kind, work, capfd, caplog) -> None:
        every_command._write(_tasks(kind, version))

        code, said = every_command._run(SCHEDULE, capfd, caplog)

        assert code == 1, said[-2000:]
        assert "'make_table'" in said and "'who'" in said and REFUSAL in said, said[-2000:]
        assert every_command._files(work) == [every_command.CONTRACT]

    def test_a_type_that_is_one_is_written(self, version, work, capfd, caplog) -> None:
        every_command._write(_tasks("NUMBER(10,2)", version))

        code, said = every_command._run(SCHEDULE, capfd, caplog)

        assert code == 0, said[-2000:]
        [dag] = Path("dags").glob("*.py")
        assert "(who NUMBER(10,2))" in dag.read_text(encoding="utf-8")


def _on_local(kind: str, version: str = PREVIEW, **binding: Any) -> Dict[str, Any]:
    contract = _contract(kind, version)
    contract["exposes"][0]["binding"] = {
        "platform": "local",
        "format": "csv",
        "location": {"path": "./out/a.csv"},
        **binding,
    }
    return contract


class TestALocalFile:
    """A text that is one type, and one DuckDB has none of."""

    WORDS = "DuckDB cannot hold its columns as declared"

    def test_validate_names_it_in_the_words_of_the_clouds(self, work, capfd, caplog) -> None:
        every_command._write(_on_local("bananas"))

        code, said = every_command._run(
            ["validate", every_command.CONTRACT, "--offline"], capfd, caplog
        )

        assert code == 1, said[-2000:]
        assert self.WORDS in said, said[-2000:]
        assert "'id' is declared 'bananas', which DuckDB has no column type for" in said

    def test_spec_only_accepts_it(self, work, capfd, caplog) -> None:
        every_command._write(_on_local("bananas"))

        code, said = every_command._run(
            ["validate", every_command.CONTRACT, "--spec-only"], capfd, caplog
        )

        assert code == 0, said[-2000:]

    @pytest.mark.parametrize(
        "kind",
        [
            "string",
            "integer",
            "number",
            "decimal(12,2)",
            "varchar(10)",
            "hugeint",
            "utinyint",
            "geometry",
            "integer[]",
            "varchar[3][]",
            "timestamp with time zone",
            "interval day to second",
            "enum('a','b')",
            "array<string>",
            "struct<a:int>",
            "map<string,int>",
        ],
    )
    def test_a_type_duckdb_knows_passes(self, kind: str) -> None:
        assert local_type_refusals(_on_local(kind)) == []

    @pytest.mark.parametrize("kind", ["bananas", "geography", "bananas[]", "library.money_t"])
    def test_a_type_duckdb_does_not_know_is_refused(self, kind: str) -> None:
        (refusal,) = local_type_refusals(_on_local(kind))
        assert self.WORDS in refusal and kind in refusal

    def test_a_nested_column_counts(self) -> None:
        contract = _on_local("string")
        contract["exposes"][0]["contract"]["schema"] = [
            {"name": "a", "type": "struct", "fields": [{"name": "b", "type": "bananas"}]}
        ]

        (refusal,) = local_type_refusals(contract)

        assert "'b' is declared 'bananas'" in refusal

    def test_a_text_that_is_not_one_type_is_said_once(self) -> None:
        assert local_type_refusals(_on_local(BAD)) == []

    @pytest.mark.parametrize("version", ["0.7.6", "0.7.7"])
    def test_an_older_contract_is_read_as_before(self, version: str) -> None:
        assert local_type_refusals(_on_local("bananas", version)) == []

    def test_a_topic_has_type_names_of_its_own(self) -> None:
        contract = _on_local("bananas", format="kafka_topic")

        assert local_type_refusals(contract) == []
