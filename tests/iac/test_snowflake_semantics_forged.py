# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Data Vault contract forge writes from a Snowflake catalog counts its hubs' rows.

The contract comes from the emitter as ``fluid forge data-model from-source`` calls it: the
logical agent over a catalog, then ``build_contract_from_logical``. Its measure is ``count``
over ``*``. A hub is placed on a table of its own, as an operator does before apply.

The last group builds one contract of each shape the emitters write, from a garden model, and
runs ``fluid validate``, ``fluid generate iac`` and the plan notices over it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import main
from fluid_build.copilot.agents.base import StageSession
from fluid_build.copilot.agents.logical_agent import LogicalAgent
from fluid_build.copilot.catalog.models import (
    CatalogColumn,
    CatalogForeignKey,
    CatalogScope,
    CatalogTable,
)
from fluid_build.copilot.schemas.data_model import (
    DimensionalModel,
    DimensionTable,
    DV2Model,
    FactTable,
    FieldDefinition,
    HubDefinition,
    LinkDefinition,
    SatelliteDefinition,
)
from fluid_build.copilot.schemas.osi import (
    OSIDataset,
    OSIDimension,
    OSIExpression,
    OSIExpressionDialect,
    OSIField,
    OSIMetric,
    OSISemanticModel,
)
from fluid_build.copilot.schemas.stage_outputs import LogicalDraft
from fluid_build.copilot.store.backends.null import NullBackend
from fluid_build.forge_datamodel.emit.fluid_contract import build_contract_from_logical
from fluid_build.iac import build_module
from fluid_build.iac.providers import snowflake_semantics as sem
from fluid_build.iac.providers.snowflake import (
    SnowflakeIacPlugin,
    validate_snowflake_column_types,
)

pytestmark = [pytest.mark.unit, pytest.mark.snowflake]


def _table(name: str, columns: List[tuple], **more: Any) -> CatalogTable:
    return CatalogTable(
        fqn=f"LIBRARY.CIRC.{name}",
        database="LIBRARY",
        schema="CIRC",
        name=name,
        columns=[CatalogColumn(name=c, data_type=t) for c, t in columns],
        **more,
    )


_TABLES = (
    _table(
        "MEMBERS",
        [("MEMBER_ID", "VARCHAR"), ("FULL_NAME", "VARCHAR"), ("JOINED_DATE", "VARCHAR")],
        primary_key_columns=["MEMBER_ID"],
    ),
    _table(
        "LOANS",
        [("LOAN_ID", "VARCHAR"), ("MEMBER_ID", "VARCHAR"), ("DAYS_OUT", "NUMBER")],
        primary_key_columns=["LOAN_ID"],
        foreign_keys=[
            CatalogForeignKey(
                from_columns=["MEMBER_ID"], to_table="MEMBERS", to_columns=["MEMBER_ID"]
            )
        ],
    ),
)


class _Catalog:
    name = "snowflake"

    def __init__(self, *tables: CatalogTable) -> None:
        self.tables = tables or _TABLES

    def list_tables(self, scope: CatalogScope) -> List[CatalogTable]:
        return list(self.tables)

    def get_table(self, fqn: str) -> CatalogTable:
        return next(t for t in self.tables if t.fqn == fqn)


def _forged_hubs(tmp_path: Path) -> Dict[str, Any]:
    session = StageSession(store=NullBackend(), workspace_root=tmp_path)
    logical = LogicalAgent().from_catalog(
        session,
        name="library",
        adapter=_Catalog(),
        scope=CatalogScope(database="LIBRARY", schema="CIRC"),
        technique="data_vault_2",
    )
    contract = build_contract_from_logical(logical)
    contract["exposes"] = [
        e for e in contract["exposes"] if e["labels"]["dataVaultArtifactType"] == "hub"
    ]
    for expose in contract["exposes"]:
        expose["binding"]["location"]["table"] = expose["exposeId"].upper()
    return contract


def test_the_hubs_of_a_forged_vault_contract_pass_validate_and_the_emit(tmp_path: Path) -> None:
    contract = _forged_hubs(tmp_path)
    measures = [m for e in contract["exposes"] for m in e["semantics"]["measures"]]
    assert {"name": "record_count", "agg": "count", "expr": "*"} in measures
    errors, _warnings = validate_snowflake_column_types(contract)
    assert errors == []
    module = build_module(SnowflakeIacPlugin(), contract)
    assert "snowflake_semantic_view" in module
    assert "COUNT(1)" in module


_TYPED = (
    ("LIFETIME_VALUE", "NUMBER(10,2)"),
    ("DAYS_OUT", "NUMBER(10,0)"),
    ("IS_CANDIDATE", "BOOLEAN"),
    ("ORDER_DATE_KEY", "NUMBER(8,0)"),
    ("START_TIME", "TIME"),
    ("BIRTH_DATE", "DATE"),
)


def test_a_forged_vault_contract_with_a_grain_over_a_number_gets_no_view(tmp_path: Path) -> None:
    catalog = _Catalog(
        _table("VISITS", [("VISIT_ID", "VARCHAR"), *_TYPED], primary_key_columns=["VISIT_ID"])
    )
    session = StageSession(store=NullBackend(), workspace_root=tmp_path)
    logical = LogicalAgent().from_catalog(
        session,
        name="library",
        adapter=catalog,
        scope=CatalogScope(database="LIBRARY", schema="CIRC"),
        technique="data_vault_2",
    )
    contract = build_contract_from_logical(logical)
    contract["exposes"] = [
        e for e in contract["exposes"] if e["labels"]["dataVaultArtifactType"] == "satellite"
    ]
    (expose,) = contract["exposes"]
    expose["binding"]["location"]["table"] = expose["exposeId"].upper()
    # Its entity names the table and no column, which no view takes: left to the operator here.
    expose["semantics"].pop("entities")
    assert sem.plan_semantic_views(contract).views == []
    (line,) = [n for n in sem.notices(contract) if "no semantic view is written" in n]
    assert "not known to be a date, timestamp or time" in line


def test_a_dimensional_contract_with_one_name_twice_gets_no_view_and_stops_nothing() -> None:
    """A model with no metrics of its own takes them from the fact's measures, one of which is
    named like a column the expose holds as a dimension."""
    logical = LogicalDraft(
        name="library",
        technique="dimensional",
        dimensional=DimensionalModel(
            facts=[
                FactTable(
                    name="fact_loans",
                    grain_statement="one row per loan",
                    measures=[FieldDefinition(name="days_out", data_type="NUMBER")],
                )
            ],
            dimensions=[DimensionTable(name="dim_member", natural_keys=["member_id"])],
        ),
        osi=OSISemanticModel(
            name="library",
            datasets=[
                OSIDataset(
                    name="loans",
                    primary_key=["loan_id"],
                    fields=[
                        OSIField(name="loan_id", data_type="TEXT"),
                        OSIField(name="days_out", data_type="NUMBER"),
                    ],
                )
            ],
        ),
        source_summary={"source_kind": "catalog", "source_catalog_name": "snowflake"},
    )
    contract = build_contract_from_logical(logical)
    contract["exposes"][0]["binding"]["location"] = {
        "database": "LIBRARY",
        "schema": "CIRC",
        "table": "LOANS",
    }
    assert validate_snowflake_column_types(contract)[0] == []
    module = build_module(SnowflakeIacPlugin(), contract)
    assert "snowflake_table" in module and '"snowflake_semantic_view"' not in module
    (line,) = [n for n in sem.notices(contract) if "no semantic view is written" in n]
    assert "one namespace" in line


# ── one contract of each shape the emitters write ──────────────────────


def _field(name: str, type_: str, grain: str = "") -> OSIField:
    time = {"dimension": OSIDimension(is_time=True, grain=grain)} if grain else {}
    return OSIField(name=name, data_type=type_, **time)


def _metric(name: str, expr: str) -> OSIMetric:
    dialect = OSIExpressionDialect(dialect="ANSI_SQL", expression=expr)
    return OSIMetric(name=name, description=name, expression=OSIExpression(dialects=[dialect]))


_BEDS = OSIDataset(
    name="beds",
    source="beds",
    primary_key=["bed_id"],
    fields=[_field("bed_id", "TEXT"), _field("zone", "TEXT"), _field("planted_date", "TEXT")],
)
_READINGS = OSIDataset(
    name="readings",
    source="readings",
    primary_key=["reading_id"],
    fields=[
        _field("reading_id", "TEXT"),
        _field("bed_id", "TEXT"),
        _field("read_at", "TIMESTAMP_NTZ", "day"),
        _field("liters", "NUMBER(10,2)"),
    ],
)
_TOTAL = _metric("total_liters", "SUM(liters)")
_COUNT = _metric("reading_count", "COUNT(*)")

_VAULT = DV2Model(
    hubs=[
        HubDefinition(
            entity_name="bed",
            hub_table_name="hub_bed",
            business_key_columns=["bed_id"],
            mapped_source_tables=["beds"],
        ),
        HubDefinition(
            entity_name="reading",
            hub_table_name="hub_reading",
            business_key_columns=["reading_id"],
            mapped_source_tables=["readings"],
        ),
    ],
    links=[
        LinkDefinition(
            link_name="reading_bed",
            link_table_name="lnk_reading_bed",
            hubs_involved=["hub_reading", "hub_bed"],
        )
    ],
    satellites=[
        SatelliteDefinition(
            entity_name="bed",
            satellite_table_name="sat_bed",
            parent_hub="hub_bed",
            attributes=["zone", "planted_date", "load_date"],
            mapped_source_tables=["beds"],
        )
    ],
)
_STAR = DimensionalModel(
    facts=[
        FactTable(
            name="fact_readings",
            grain_statement="one row per reading",
            measures=[FieldDefinition(name="liters", data_type="NUMBER(10,2)")],
            foreign_keys=["bed_id"],
            degenerate_dimensions=["read_at"],
        )
    ],
    dimensions=[DimensionTable(name="dim_bed", natural_keys=["bed_id"])],
)


def _draft(technique: str, datasets: List[OSIDataset], metrics: tuple = (), **shape: Any) -> Any:
    model = OSISemanticModel(
        name="garden", description="Garden", datasets=datasets, metrics=list(metrics)
    )
    draft = LogicalDraft(
        name="garden", description="Garden readings", technique=technique, osi=model, **shape
    )
    draft.source_summary.update(
        {
            "source_kind": "catalog",
            "source_catalog_name": "snowflake",
            "source_database": "GARDEN",
            "source_schema": "RAW",
            "source_table_bindings": {
                t: {"database": "GARDEN", "schema": "RAW", "table": t.upper()}
                for t in ("beds", "readings")
            },
        }
    )
    return draft


#: Each shape: how it is built, the tables that get a view, and for each table that gets none a
#: part of the reason.
_SHAPES = {
    "flat, one table": (
        lambda: _draft("flat", [_READINGS], (_TOTAL, _COUNT)),
        {"readings"},
        {},
    ),
    "flat, one table, no metric": (lambda: _draft("flat", [_BEDS]), {"beds"}, {}),
    "flat, two tables": (
        lambda: _draft("flat", [_BEDS, _READINGS], (_TOTAL, _COUNT)),
        {"readings"},
        {"beds": "measures[0].expr reads 'liters'"},
    ),
    "data vault": (
        lambda: _draft("data_vault_2", [_BEDS, _READINGS], dv2=_VAULT),
        {"hub_bed", "hub_reading", "lnk_reading_bed"},
        {"sat_bed": "entities[0].expr reads 'bed'"},
    ),
    "data vault with metrics": (
        lambda: _draft("data_vault_2", [_BEDS, _READINGS], (_TOTAL,), dv2=_VAULT),
        {"hub_bed", "hub_reading", "lnk_reading_bed"},
        {"sat_bed": "entities[0].expr reads 'bed'"},
    ),
    "dimensional": (
        lambda: _draft("dimensional", [_READINGS], dimensional=_STAR),
        set(),
        {"garden": "share one namespace"},
    ),
    "dimensional, two tables, metrics": (
        lambda: _draft("dimensional", [_BEDS, _READINGS], (_TOTAL, _COUNT), dimensional=_STAR),
        set(),
        {"garden": "reads 'liters'"},
    ),
    "no dataset": (lambda: _draft("flat", []), set(), {}),
}


def _written(shape: str) -> Dict[str, Any]:
    """The contract the emitter writes, with what an operator fills in before apply: the owning
    team, and a table of its own for each expose (the emitter leaves some without a name, and
    binds a hub and its satellite to one source table)."""
    contract = build_contract_from_logical(_SHAPES[shape][0]())
    contract["metadata"]["owner"]["team"] = "garden"
    for expose in contract["exposes"]:
        location = expose["binding"].setdefault("location", {})
        location.setdefault("database", "GARDEN")
        location.setdefault("schema", "RAW")
        location["table"] = expose["exposeId"].upper()
    return contract


@pytest.mark.parametrize("shape", _SHAPES)
def test_each_forged_shape_validates_emits_and_names_each_table_without_a_view_once(
    shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    _build, with_view, without = _SHAPES[shape]
    contract = _written(shape)
    path = tmp_path / "contract.fluid.json"
    path.write_text(json.dumps(contract, default=str), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "1000")

    assert main(["validate", str(path)]) == 0
    said = " ".join(capfd.readouterr().out.split())
    assert said.count("no semantic view is written for it") == len(without)

    strict = main(["validate", str(path), "--strict"])
    said = " ".join(capfd.readouterr().out.split())
    if shape == "dimensional":
        # The fact's measure is named like one of its columns, which validate warns about for
        # any platform; the note about the view is not what fails here.
        assert strict != 0 and "has the same name as dimension" in said
    else:
        assert strict == 0, said[-3000:]

    assert main(["generate", "iac", str(path), "--out", str(tmp_path / "out")]) == 0
    module = json.loads((tmp_path / "out" / "main.tf.json").read_text(encoding="utf-8"))
    views = module["resource"].get("snowflake_semantic_view", {}).values()
    tables = {e["exposeId"]: e["binding"]["location"]["table"] for e in contract["exposes"]}
    assert sorted(v["name"] for v in views) == sorted(
        f"{tables[expose]}_SEMANTIC_MODEL" for expose in with_view
    )

    notices = SnowflakeIacPlugin().plan_notices(contract)
    none = [n for n in notices if "no semantic view is written for it" in n]
    assert len(none) == len(without)
    for expose, reason in without.items():
        (line,) = [n for n in notices if n.startswith(f"exposes[{expose}] (table ")]
        assert line in none and reason in line
    for expose in with_view:
        (line,) = [n for n in notices if f"exposes[{expose}]: semantics become" in n]
    if shape == "no dataset":
        (line,) = [n for n in notices if "exposes[garden]" in n]
        assert "no dimension and no metric" in line
