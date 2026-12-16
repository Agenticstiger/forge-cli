# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate transformation`` stops on a name it cannot write safely, and writes nothing.

A dbt model file and a Dataform SQLX file are code that dbt and Dataform run when a project
compiles. A name that dbt or Dataform would read as code is refused by the writers, and a
name that would leave the output folder is refused before any file is written.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest

from tests.engines._cli_contract import write_contract

pytestmark = pytest.mark.unit

CLOSED_CALL = "x') }}{{ run_query('select 1') }}{{ ref('y"
CLOSED_STRING = 'o"+(console.log("x"))+"'


def dbt_product(depends_on: str) -> Dict[str, Any]:
    stages = [{"name": "first", "outputs": ["first"]}, {"name": "third", "dependsOn": [depends_on]}]
    build = {"id": "b", "engine": "dbt", "pattern": "multi-stage", "properties": {"stages": stages}}
    return {"builds": [build]}


def dataform_product(expose_id: str) -> Dict[str, Any]:
    build = {"id": "b", "engine": "dataform", "properties": {"dataset": "analytics"}}
    return {"builds": [build], "exposes": [{"exposeId": expose_id, "kind": "table"}]}


@pytest.mark.parametrize(
    ("make", "written", "name", "reason"),
    [
        pytest.param(
            dbt_product, "models/marts/third.sql", CLOSED_CALL, "cannot name a dbt node", id="dbt"
        ),
        pytest.param(
            dataform_product,
            "definitions/orders.sqlx",
            CLOSED_STRING,
            "cannot be written into a SQLX file",
            id="dataform-name",
        ),
        pytest.param(
            dataform_product,
            "definitions/orders.sqlx",
            "../../../outside",
            "generated_path_outside_output_dir",
            id="dataform-path",
        ),
    ],
)
def test_the_command_stops_and_writes_no_file(
    make, written: str, name: str, reason: str, tmp_path: Path, capsys
) -> None:
    from fluid_build.cli import main

    plain = write_contract(tmp_path, **make("first" if make is dbt_product else "orders"))
    assert main(["generate", "transformation", str(plain), "-o", str(tmp_path / "ok")]) == 0
    assert (tmp_path / "ok" / written).exists()

    stopped = write_contract(tmp_path, **make(name))
    assert main(["generate", "transformation", str(stopped), "-o", str(tmp_path / "bad")]) == 1
    assert reason in capsys.readouterr().err
    assert [path for path in (tmp_path / "bad").rglob("*") if path.is_file()] == []
    assert not (tmp_path.parent / "outside.sqlx").exists()
