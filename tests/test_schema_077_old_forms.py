# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""0.7.7 takes what 0.7.6 took in three places, and ``fluid validate`` warns there.

The length of an Airflow id, the levels of an ``enum`` column type and the length of a
version. A contract that is valid as 0.7.6 stays valid when only its ``fluidVersion``
changes.
"""

from __future__ import annotations

import json
import random
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import pytest
import yaml

import fluid_build
from fluid_build.cli import main
from fluid_build.cli._validate_old_forms import old_forms
from fluid_build.data_rules import _model as data_rules_model
from fluid_build.distortion._apply import declared_levels
from fluid_build.engines.dbt.models import _sql_type as _dbt_model_type
from fluid_build.fluid_sql._types import column_type
from fluid_build.iac.providers.aws import _hive_type
from fluid_build.iac.providers.databricks import _column_type as _databricks_column_type
from fluid_build.iac.providers.databricks_dbt_tests import _databricks_type
from fluid_build.iac.providers.gcp import _bq_parameters, _bq_sql_type, _bq_type
from fluid_build.iac.providers.snowflake import _sf_type
from fluid_build.providers.local.iceberg_publish import _iceberg_type
from fluid_build.providers.odcs.mappers.types import (
    fluid_to_logical,
    fluid_to_physical,
    logical_type_options,
)
from fluid_build.providers.snowflake.util.types import map_fluid_type_to_snowflake
from fluid_build.util.type_table import sql_type

pytestmark = pytest.mark.unit

_CODE = "ERR_CONTRACT_OLD_FORM"

#: ``enum`` types 0.7.6 took and the 0.7.7 level grammar cannot read.
OLD_ENUMS = [
    "enum('it's')",
    "enum('a)",
    "enum('a'b')",
    "enum(a'b')",
    "enum('a' 'b')",
    "enum(a,,b)",
    "enum('a',)",
    "enum(,a)",
    "enum('a\tb')",
    "enum('a\nb')",
    "ENUM ( 'a' \"b\" )",
]


@pytest.fixture(autouse=True)
def _outside_the_repository(tmp_path, monkeypatch):
    # ``fluid validate`` reads the workspace it runs in. The empty ``pyproject.toml`` ends
    # the search for a consumed product here; without it, it climbs above the test's directory.
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)


def _type_pattern(version: str = "0.7.7") -> "re.Pattern[str]":
    path = Path(fluid_build.__file__).parent / "schemas" / f"fluid-schema-{version}.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    return re.compile(schema["$defs"]["column"]["properties"]["type"]["anyOf"][1]["pattern"])


def _contract(
    *,
    dag_id: str = "nightly",
    task_id: str = "extract",
    build_dag_id: str = "load",
    column_type: str = "string",
    version: str = "1.0.0",
    consumes: bool = False,
) -> Dict[str, Any]:
    # ``type`` and ``operator`` both: 0.7.6 holds a task without one of them to every rule.
    task = {
        "taskId": task_id,
        "type": "bash",
        "operator": "BashOperator",
        "params": {"bash_command": "true"},
    }
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "gold.sales.daily",
        "name": "Daily sales",
        "metadata": {
            "layer": "Gold",
            "owner": {"team": "sales-platform", "email": "sales-platform@example.org"},
        },
        "orchestration": {"engine": "airflow", "airflow": {"dagId": dag_id, "tasks": [task]}},
        "builds": [
            {
                "id": "load",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "select 1"},
                "execution": {
                    "orchestration": {
                        "engine": "airflow",
                        "airflow": {
                            "dagId": build_dag_id,
                            "taskGroups": [{"groupId": "g", "tasks": [dict(task)]}],
                        },
                    }
                },
            }
        ],
        "exposes": [
            {
                "exposeId": "daily_sales",
                "kind": "table",
                "version": version,
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "data/daily_sales.csv"},
                },
                "contract": {"schema": [{"name": "stage", "type": column_type}]},
            }
        ],
    }
    if consumes:
        # only where a test reads it: the composition rule searches the disk for the product
        upstream = {"productId": "bronze.sales.orders", "exposeId": "orders"}
        contract["consumes"] = [{**upstream, "contractVersion": version}]
    return contract


def _validate(
    contract: Dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture
) -> Tuple[int, Dict[str, Any]]:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    capsys.readouterr()
    code = main(["validate", str(path), "--offline", "--format", "json"])
    out = capsys.readouterr().out
    return code, json.loads(out[out.index("{") :])


def _old_form_warnings(report: Dict[str, Any]) -> List[str]:
    return sorted(i["pointer"] for i in report["issues"] if i["code"] == _CODE)


def _as_both(contract: Dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture) -> List[str]:
    """The paths 0.7.7 warns at, for a contract that is valid as 0.7.6 and as 0.7.7."""
    code, report = _validate(contract, tmp_path, capsys)
    assert code == 0, report["issues"]
    assert _old_form_warnings(report) == []
    code, report = _validate({**contract, "fluidVersion": "0.7.7"}, tmp_path, capsys)
    assert code == 0, report["issues"]
    return _old_form_warnings(report)


def test_a_contract_in_neither_old_form_is_not_warned(tmp_path, capsys):
    assert (
        _as_both(_contract(dag_id="a" * 250, column_type="enum('a', 'b')"), tmp_path, capsys) == []
    )


@pytest.mark.parametrize(
    "over, paths",
    [
        ({"dag_id": "a" * 251}, ["/orchestration/airflow/dagId"]),
        (
            {"task_id": "a" * 251},
            [
                "/builds/0/execution/orchestration/airflow/taskGroups/0/tasks/0/taskId",
                "/orchestration/airflow/tasks/0/taskId",
            ],
        ),
        ({"build_dag_id": "a" * 251}, ["/builds/0/execution/orchestration/airflow/dagId"]),
    ],
    ids=["dagId", "taskId", "dagId of a build"],
)
def test_a_long_airflow_id_is_warned_not_refused(over, paths, tmp_path, capsys):
    assert _as_both(_contract(**over), tmp_path, capsys) == paths


def test_a_long_version_is_warned_not_refused(tmp_path, capsys):
    version = "1.0.0-" + "a" * 251
    assert len(version) == 257
    assert _as_both(_contract(version=version, consumes=True), tmp_path, capsys) == [
        "/consumes/0/contractVersion",
        "/exposes/0/version",
    ]


def test_a_long_contract_version_is_warned_not_refused(tmp_path, capsys):
    # The root ``version`` is new in 0.7.7, so 0.7.6 has nothing to compare it with.
    contract = {**_contract(), "fluidVersion": "0.7.7", "version": "1.0.0-" + "a" * 251}
    code, report = _validate(contract, tmp_path, capsys)
    assert code == 0, report["issues"]
    assert _old_form_warnings(report) == ["/version"]


@pytest.mark.parametrize("column_type", OLD_ENUMS)
def test_an_enum_as_0_7_6_took_it_is_warned_not_refused(column_type, tmp_path, capsys):
    assert _as_both(_contract(column_type=column_type), tmp_path, capsys) == [
        "/exposes/0/contract/schema/0/type"
    ]


def test_the_enum_warning_names_the_column_and_not_the_type(tmp_path, capsys):
    contract = {**_contract(column_type="enum(a,,b)"), "fluidVersion": "0.7.7"}
    code, report = _validate(contract, tmp_path, capsys)
    assert code == 0, report["issues"]
    (issue,) = [i for i in report["issues"] if i["code"] == _CODE]
    assert "daily_sales" in issue["message"] and "'stage'" in issue["message"]
    assert "a,,b" not in issue["message"]


def test_a_nested_column_is_found_by_the_walk():
    # Nested columns are new in 0.7.7, so this has no 0.7.6 side.
    stage = {"name": "stage", "type": "enum(a,,b)"}
    order = {"name": "order", "type": "struct", "fields": [stage]}
    tags = {"name": "tags", "type": "array", "element": {"type": "enum('a)"}}
    contract = {"exposes": [{"exposeId": "e", "contract": {"schema": [order, tags]}}]}
    assert [(pointer, message.split(":")[0]) for message, pointer, _ in old_forms(contract)] == [
        ("/exposes/0/contract/schema/0/fields/0/type", "expose 'e', column 'stage'"),
        ("/exposes/0/contract/schema/1/element/type", "expose 'e', column 'tags'"),
    ]


@pytest.mark.parametrize(
    "contract",
    [
        {},
        {"exposes": "x", "builds": {}, "consumes": 3, "orchestration": [], "version": 3},
        {"exposes": [None, {"contract": {"schema": [1, {"type": 2, "fields": "x"}]}}]},
        {"builds": [{"properties": {"stream": {"schema": {}, "key": []}}}]},
        {"orchestration": {"airflow": {"tasks": "x", "taskGroups": [3, {"tasks": {}}]}}},
    ],
)
def test_a_shape_the_schema_refuses_stops_nothing(contract):
    assert old_forms(contract) == []


#: Old-form enums with a marker where a level would be: none of it may reach a type name.
_MARKED = [
    "enum(zzq'zzq)",
    "enum('zzq' 'zzq')",
    "enum(,zzq)",
    "enum(zzq\"',)",
    "ENUM\n( zzq -- zzq' )",
]


def _type_mappers() -> Dict[str, Callable[[str], Any]]:
    """Every function that turns a declared column type into the type a warehouse, a query
    or an exported document gets."""
    adapters = (None, "bigquery", "databricks", "duckdb", "redshift", "snowflake")
    return {
        "dbt": lambda t: [sql_type(t, adapter) for adapter in adapters],
        "dbt models": _dbt_model_type,
        "snowflake plan": map_fluid_type_to_snowflake,
        "snowflake iac": _sf_type,
        "glue": _hive_type,
        "bigquery": lambda t: [_bq_type(t), _bq_sql_type(t), _bq_parameters(t)],
        "databricks": lambda t: _databricks_column_type(t, "column", []),
        "databricks dbt tests": _databricks_type,
        "odcs": lambda t: [
            *(fluid_to_physical(t, p) for p in (None, "snowflake", "bigquery", "databricks")),
            fluid_to_logical(t),
            logical_type_options(t),
        ],
        "iceberg": _iceberg_type,
        "fluid sql": column_type,
    }


@pytest.mark.parametrize("declared", _MARKED)
@pytest.mark.parametrize("name", sorted(_type_mappers()))
def test_no_text_of_an_old_form_enum_reaches_a_type_name(name, declared):
    assert _type_pattern().search(declared), "the schema takes it"
    assert "zzq" not in repr(_type_mappers()[name](declared)).lower()


def test_every_enum_0_7_6_takes_0_7_7_takes_too():
    """Each code point where a list has one, then generated lists."""
    old, new = _type_pattern("0.7.6"), _type_pattern("0.7.7")
    places = ("enum({})", "enum(a{}b)", "enum('{}')", "enum{}(a,,b)", "enum(a,,b){}", "{}num(,a)")
    lost = [
        (hex(code), place)
        for code in range(sys.maxunicode + 1)
        for place in places
        if old.search(place.format(chr(code))) and not new.search(place.format(chr(code)))
    ]
    assert lost == [], lost[:10]
    atoms = [
        "a",
        "Z",
        "0",
        "_",
        "-",
        "'",
        '"',
        ",",
        " ",
        "\t",
        "\n",
        "''",
        "(",
        ")",
        ".",
        ";",
        "\x85",
    ]
    heads = ["enum(", "ENUM (", " enum\n(", "enum((", "enu(", "string(", "varchar("]
    rng, taken = random.Random(77), 0
    for _ in range(40_000):
        body = "".join(rng.choice(atoms) for _ in range(rng.randint(0, 8)))
        value = rng.choice(heads) + body + rng.choice([")", ")", ")", "", ") "])
        if old.search(value):
            taken += 1
            assert new.search(value), value
    assert taken > 4_000, taken


def test_every_place_that_holds_a_version_or_a_stream_column_is_read():
    version = "1.0.0-" + "a" * 251
    column = {"name": "stage", "type": "enum(a,,b)"}
    contract = {
        "machineLearning": {"models": [{"version": version}]},
        "build": {
            "id": "one",
            "properties": {"stream": {"schema": [column], "key": {"schema": [column]}}},
            "execution": {"orchestration": {"airflow": {"dagId": "a" * 251}}},
        },
    }
    assert [pointer for _, pointer, _ in old_forms(contract)] == [
        "/build/execution/orchestration/airflow/dagId",
        "/machineLearning/models/0/version",
        "/build/properties/stream/schema/0/type",
        "/build/properties/stream/key/schema/0/type",
    ]


def test_a_long_name_is_cut_in_the_message():
    name = "n" * 100_000
    schema = [{"name": name, "type": "enum(a,,b)"}]
    contract = {"exposes": [{"exposeId": name, "contract": {"schema": schema}}]}
    ((message, _, _),) = old_forms(contract)
    assert len(message) < 1_000


@pytest.mark.parametrize(
    "declared, levels",
    [
        ("enum('a', 'b', 'c')", ("a", "b", "c")),
        ("enum(a,,b)", ("a", "b")),
        ("enum('it's', 'x', 'y')", ()),
        ("enum(a' b', c, d)", ()),
    ],
)
def test_a_relabelling_reads_no_level_that_kept_its_quotes(declared, levels):
    contract = {
        "exposes": [
            {"exposeId": "e", "contract": {"schema": [{"name": "stage", "type": declared}]}}
        ]
    }
    (model,) = data_rules_model.build(contract)
    assert declared_levels(model, "stage") == levels
