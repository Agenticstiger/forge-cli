# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` and ``fluid generate iac`` judge a Snowflake Iceberg table's columns alike.

Both reach the same findings, so what validate refuses, generate iac refuses too, and validate
prints the warning for a declared length an Iceberg table does not keep.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from fluid_build.cli import build_parser, generate_iac
from fluid_build.cli._common import CLIError
from fluid_build.cli.validate import run as validate_run

pytestmark = [pytest.mark.unit, pytest.mark.provider]


def _contract(columns: List[Tuple[str, str]]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.plots",
        "name": "Garden plots",
        "description": "plots of the community garden",
        "domain": "garden",
        "metadata": {"layer": "Silver", "owner": {"team": "growers"}},
        "exposes": [
            {
                "exposeId": "plots",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "iceberg",
                    "location": {"database": "GARDEN_DB", "schema": "BEDS", "table": "PLOTS"},
                    "icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}},
                },
                "contract": {"schema": [{"name": n, "type": t} for n, t in columns]},
            }
        ],
    }


def _write(tmp_path: Path, contract: Dict[str, Any]) -> Path:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return path


def _validate(tmp_path: Path, contract: Dict[str, Any], capsys: Any) -> Tuple[int, str]:
    args = build_parser().parse_args(["validate", str(_write(tmp_path, contract)), "--offline"])
    rc = validate_run(args, logging.getLogger("test"))
    captured = capsys.readouterr()
    # The console wraps long lines to its width.
    return rc, " ".join((captured.out + captured.err).split())


def _generate_args(tmp_path: Path, contract: Dict[str, Any]) -> argparse.Namespace:
    return argparse.Namespace(
        contract=str(_write(tmp_path, contract)),
        provider="snowflake",
        out=str(tmp_path / "iac"),
        env=None,
    )


def test_validate_refuses_a_column_an_iceberg_table_cannot_hold(tmp_path: Path, capsys) -> None:
    contract = _contract([("PLOT_ID", "integer"), ("NOTES", "json")])
    rc, output = _validate(tmp_path, contract, capsys)
    assert rc == 1, output
    assert "a Snowflake Iceberg table cannot hold its columns as declared" in output, output
    assert "'NOTES' is declared 'json'" in output, output


def test_generate_iac_refuses_the_same_column(tmp_path: Path) -> None:
    contract = _contract([("PLOT_ID", "integer"), ("NOTES", "json")])
    with pytest.raises(CLIError) as caught:
        generate_iac.run(_generate_args(tmp_path, contract), logging.getLogger("test"))
    assert caught.value.event == "unsupported_binding"
    assert caught.value.context["kind"] == "column-type"
    assert "'NOTES' is declared 'json'" in caught.value.context["error"]
    assert not (tmp_path / "iac" / "main.tf.json").exists()


def test_validate_prints_the_warning_for_a_length_an_iceberg_table_does_not_keep(
    tmp_path: Path, capsys
) -> None:
    contract = _contract([("PLOT_ID", "integer"), ("CODE", "varchar(8)")])
    rc, output = _validate(tmp_path, contract, capsys)
    assert rc == 0, output
    assert (
        "column 'CODE' is declared 'varchar(8)', a length an Iceberg table does not keep; it is "
        "written as 'VARCHAR(134217728)'. Declare it 'string' with no length."
    ) in output, output


def test_generate_iac_writes_the_iceberg_types_and_catalog(tmp_path: Path) -> None:
    contract = _contract([("PLOT_ID", "integer"), ("CODE", "varchar(8)"), ("SOWN_AT", "timestamp")])
    assert generate_iac.run(_generate_args(tmp_path, contract), logging.getLogger("test")) == 0
    module = json.loads((tmp_path / "iac" / "main.tf.json").read_text(encoding="utf-8"))
    (table,) = module["resource"]["snowflake_iceberg_table"].values()
    assert {column["name"]: column["type"] for column in table["column"]} == {
        "PLOT_ID": "NUMBER(38,0)",
        "CODE": "VARCHAR(134217728)",
        "SOWN_AT": "TIMESTAMP_NTZ(6)",
    }
    assert table["catalog"] == "SNOWFLAKE"
