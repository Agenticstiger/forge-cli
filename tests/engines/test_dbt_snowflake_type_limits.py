# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""On Snowflake a dbt model refuses the column arguments the Snowflake emitter refuses.

A model types its columns with the table the emitter writes its tables with, so a length
or a time a Snowflake type cannot take (``varchar(0)``, ``time(12)``, ``binary(67108865)``)
was dropped from a model's casts, or written into them as declared, where the emitter now
refuses it. dbt refuses it too, with the emitter's reason. Other adapters keep their rule.
"""

from __future__ import annotations

import pytest

from fluid_build.engines.dbt import DbtEngine, _types
from fluid_build.iac.providers import snowflake

pytestmark = [pytest.mark.unit]


def _build_contract(*types: str):
    schema = [{"name": f"c{i}", "type": t} for i, t in enumerate(types)]
    build = {"engine": "dbt", "execution": {"runtime": {"platform": "snowflake"}}}
    contract = {"exposes": [{"exposeId": "e", "contract": {"schema": schema}}], "builds": [build]}
    return contract, build


def test_a_snowflake_model_refuses_what_the_emitter_refuses():
    contract, build = _build_contract("varchar(255)", "time(12)", "varchar(0)")
    with pytest.raises(ValueError) as caught:
        DbtEngine().generate(contract, build)
    message = str(caught.value)
    assert message.startswith("dbt cannot type 2 columns of expose 'e' on snowflake as declared:")
    assert (
        "column 'c1' is declared 'time(12)', whose fractional-second digits a Snowflake TIME "
        "cannot hold" in message
    )
    assert "column 'c2' is declared 'varchar(0)', whose length a Snowflake VARCHAR" in message
    assert "'c0'" not in message


@pytest.mark.parametrize(
    "declared", ["time(12)", "varchar(0)", "binary(67108865)", "timestamp(x)", "decimal(40,2)"]
)
def test_the_reason_is_the_emitters(declared):
    outcome = snowflake._sf_outcome(declared)
    with pytest.raises(ValueError) as caught:
        _types.refuse_type_arguments("e", [{"name": "c", "type": declared}], "snowflake")
    assert f"is declared {declared!r}, {outcome.why}. {outcome.fix}" in str(caught.value)


@pytest.mark.parametrize("adapter", ["duckdb", "redshift", "databricks", None])
def test_another_adapter_keeps_its_rule(adapter):
    columns = [{"name": "c0", "type": "time(12)"}, {"name": "c1", "type": "varchar(0)"}]
    _types.refuse_type_arguments("e", columns, adapter)


def test_a_model_snowflake_can_type_generates():
    contract, build = _build_contract("varchar(134217728)", "time(9)", "varchar(max)")
    files = DbtEngine().generate(contract, build)
    models = [
        text for path, text in files.items() if path.startswith("models/") and path.endswith(".sql")
    ]
    assert models
    casts = "\n".join(models)
    assert "varchar(134217728)" in casts and "time(9)" in casts


def _expose(*types: str):
    return {
        "exposeId": "e",
        "contract": {"schema": [{"name": f"c{i}", "type": t} for i, t in enumerate(types)]},
    }


def test_an_unmapped_type_names_a_holding_type_on_snowflake_only():
    (snow,) = _types._unmapped_columns(_expose("bit"), "snowflake")
    assert snow.endswith(
        "instead: boolean for a true or false value, or binary for a string of bits."
    )
    (duck,) = _types._unmapped_columns(_expose("bignumeric"), "duckdb")
    assert duck.endswith(
        "(string, integer, float, decimal(p,s), boolean, date, timestamp) instead."
    )


def test_year_is_an_integer_and_draws_no_precision_warning():
    # year is NUMBER(38,0) on Snowflake now, and an integer means scale 0.
    contract, build = _build_contract("year", "number")
    warnings = _types.precision_warnings(contract, build)
    assert [w for w in warnings if "'number'" in w]
    assert not [w for w in warnings if "'year'" in w]
