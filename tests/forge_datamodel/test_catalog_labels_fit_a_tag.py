# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a catalog reports goes into labels a warehouse takes as tags.

A label becomes a tag on Snowflake and on Databricks, and a tag value holds 256 characters. The
contract keeps as many names as fit; the model file beside it keeps them all.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.cli import main
from fluid_build.copilot.agents.base import StageSession
from fluid_build.copilot.catalog.models import (
    CatalogColumn,
    CatalogLineage,
    CatalogScope,
    CatalogTable,
    LineageRef,
)
from fluid_build.copilot.store.backends.null import NullBackend
from fluid_build.forge_datamodel.emit.labels import joined
from fluid_build.forge_datamodel.from_catalog.pipeline import run_from_catalog

pytestmark = pytest.mark.unit

_UPSTREAM = [f"LIBRARY.LANDING.LOANS_OF_BRANCH_{number:02d}" for number in range(40)]
_CLASSES = [f"library_confidentiality_class_{number:02d}" for number in range(20)]


class _Catalog:
    def __init__(self, name: str) -> None:
        self.name = name

    def list_tables(self, scope: CatalogScope) -> List[CatalogTable]:
        return [self._table("LOANS", "PT1H"), self._table("MEMBERS", "PT24H")]

    def get_table(self, fqn: str) -> CatalogTable:
        return next(t for t in self.list_tables(CatalogScope()) if t.fqn == fqn)

    @staticmethod
    def _table(name: str, freshness: str) -> CatalogTable:
        return CatalogTable(
            fqn=f"LIBRARY.CIRC.{name}",
            database="LIBRARY",
            schema="CIRC",
            name=name,
            columns=[CatalogColumn(name=f"{name}_ID", data_type="VARCHAR")],
            primary_key_columns=[f"{name}_ID"],
            classifications=_CLASSES,
            freshness_sla=freshness,
            lineage=CatalogLineage(
                upstream=[LineageRef(fqn=n, kind="upstream") for n in _UPSTREAM]
            ),
        )


def _forged(
    source: str, folder: Path, technique: str = "flat"
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The contract and the model ``from-source`` writes for a catalog of two tables."""
    result = run_from_catalog(
        StageSession(store=NullBackend(), workspace_root=folder),
        name="library",
        adapter=_Catalog(source),
        scope=CatalogScope(database="LIBRARY", schema="CIRC"),
        technique=technique,
    ).coordinator
    return result.contract, result.logical.model_dump(mode="json", by_alias=True)


@pytest.mark.parametrize("source", ["snowflake", "unity"])
def test_forty_upstream_tables_give_a_contract_that_validates(
    source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)
    contract, model = _forged(source, tmp_path)
    if source == "unity":
        # What an operator adds for Databricks: the dbt project, and where it and the
        # statements run.
        (tmp_path / "dbt_project").mkdir()
        (tmp_path / "dbt_project" / "dbt_project.yml").write_text("name: library\n")
        contract["builds"][0]["execution"] = {"runtime": {"platform": "databricks"}}
        monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "0123456789abcdef")
    path = tmp_path / "contract.fluid.json"
    path.write_text(json.dumps(contract), encoding="utf-8")

    code = main(["validate", str(path)])

    assert code == 0, capfd.readouterr().out[-3000:]
    assert {expose["binding"]["platform"] for expose in contract["exposes"]} == {
        "databricks" if source == "unity" else "snowflake"
    }
    kept, more = contract["labels"]["catalogLineageUpstream"].split(" and ")
    names = kept.split(",")
    assert names == _UPSTREAM[: len(names)] and more == f"{40 - len(names)} more"
    assert contract["labels"]["catalogClassifications"].endswith(" more")
    assert contract["labels"]["freshnessSlaSet"] == "PT1H,PT24H"
    assert model["source_summary"]["lineage_upstream"] == _UPSTREAM
    assert model["source_summary"]["classifications"] == _CLASSES


@pytest.mark.parametrize("source", ["snowflake", "unity"])
@pytest.mark.parametrize("technique", ["data_vault_2", "dimensional", "flat"])
def test_no_label_is_too_long_for_a_tag(
    technique: str,
    source: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)
    contract, model = _forged(source, tmp_path, technique)
    path = tmp_path / "contract.fluid.json"
    path.write_text(json.dumps(contract), encoding="utf-8")

    main(["validate", str(path)])

    # Whatever else such a contract still needs, it is not a shorter label.
    said = capfd.readouterr().out
    assert "Validation completed" in said and "256" not in said
    assert {k: v for k, v in contract["labels"].items() if len(str(v)) > 256} == {}
    record = model["source_summary"]["forge_record"]
    assert [stage["agent"] for stage in record["stages"]] == ["LogicalAgent", "ContractForgeAgent"]
    assert contract["labels"]["agenticStageManifest"] == "logical,contract"
    if technique == "flat":
        assert "provenance" not in contract["labels"] or record["provenance"]
    else:
        assert contract["labels"]["provenance"].startswith(f"{len(record['provenance'])} claims, ")


@pytest.mark.parametrize(
    ("names", "value"),
    [
        (["a" * 128, "b" * 127], "a" * 128 + "," + "b" * 127),
        (["a" * 128, "b" * 128], "a" * 128 + " and 1 more"),
        (["a" * 246, "b" * 20], "2 more"),
        (["a" * 257], "1 more"),
    ],
)
def test_a_name_is_whole_or_counted(names: List[str], value: str) -> None:
    assert joined(names) == value
    assert len(value) <= 256
