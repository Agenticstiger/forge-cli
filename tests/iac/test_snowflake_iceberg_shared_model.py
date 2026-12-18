# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An embedded dbt model that writes several exposes, one of them Iceberg, is refused.

The one model names one catalog at most, so dbt would build the Iceberg table of such an
expose as a plain table. ``fluid validate``, the module's emit and dbt generation all read
the same decision."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from fluid_build.engines.dbt import DbtEngine
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance

pytestmark = [pytest.mark.unit, pytest.mark.provider]

KIND = "snowflake-iceberg-shared-model"
MANAGED = {"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}}


def _expose(expose_id: str, fmt: str = "snowflake_table") -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "platform": "snowflake",
        "format": fmt,
        "location": {"database": "SHELF_DB", "schema": "LENDING", "table": expose_id.upper()},
    }
    if fmt == "iceberg":
        binding["location"]["catalog"] = "snowflake"
        binding.update(MANAGED)
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": binding,
        "contract": {"schema": [{"name": "BOOK_ID", "type": "integer"}]},
    }


def _build(
    pattern: str = "embedded-logic", engine: str = "dbt", outputs: Optional[List[str]] = None
) -> Dict[str, Any]:
    build: Dict[str, Any] = {
        "id": "loans_build",
        "pattern": pattern,
        "engine": engine,
        "properties": {"sql": "SELECT 7 AS BOOK_ID"},
        "execution": {"runtime": {"platform": "snowflake"}},
    }
    if outputs is not None:
        build["outputs"] = outputs
    return build


def _contract(exposes: List[Dict[str, Any]], build: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "silver.shelf.loans",
        "name": "Shelf loans",
        "exposes": exposes,
        "builds": [build],
    }


def _shared(build: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return _contract([_expose("loans", "iceberg"), _expose("returns")], build or _build())


def _kinds(contract: Dict[str, Any]) -> List[str]:
    errors, _ = validate_governance(contract)
    return [e for e in errors if KIND in e or "one model" in e]


def test_validate_reports_the_shared_model() -> None:
    (error,) = _kinds(_shared())
    assert "builds[loans_build] is an embedded-logic dbt build that writes 2 exposes" in error
    assert "(loans, returns) with its one model" in error
    assert "exposes[loans] as a plain table" in error
    assert "Give the Iceberg expose a build of its own" in error


def test_emit_refuses_the_shared_model() -> None:
    with pytest.raises(UnsupportedBindingError) as caught:
        get_iac_plugin("snowflake").emit(_shared())
    assert caught.value.kind == KIND
    assert "with its one model" in str(caught.value)
    assert "name only it in the build's outputs" in " ".join(caught.value.remediation)


def test_generation_raises_the_shared_model_refusal() -> None:
    contract = _shared()
    with pytest.raises(UnsupportedBindingError) as caught:
        DbtEngine().generate(contract, contract["builds"][0])
    assert caught.value.kind == KIND


def test_a_build_that_names_one_expose_in_its_outputs_is_fine() -> None:
    contract = _shared(_build(outputs=["loans"]))
    assert _kinds(contract) == []
    get_iac_plugin("snowflake").emit(contract)
    DbtEngine().generate(contract, contract["builds"][0])


def test_a_hybrid_build_is_not_refused() -> None:
    assert _kinds(_shared(_build(pattern="hybrid-reference"))) == []


def test_a_build_writing_two_plain_tables_is_not_refused() -> None:
    contract = _contract([_expose("loans"), _expose("returns")], _build())
    assert _kinds(contract) == []
    DbtEngine().generate(contract, contract["builds"][0])


def test_a_build_of_another_engine_is_not_refused() -> None:
    assert _kinds(_shared(_build(engine="sql"))) == []


def _two_builds() -> Dict[str, Any]:
    """A build that names the Iceberg expose, and a build with no outputs beside it."""
    named = _build(outputs=["loans"])
    rest = _build()
    rest["id"] = "returns_build"
    contract = _contract([_expose("loans", "iceberg"), _expose("returns")], named)
    contract["builds"].append(rest)
    return contract


def test_a_build_with_no_outputs_writes_only_what_no_other_build_names() -> None:
    contract = _two_builds()
    assert _kinds(contract) == []
    named, rest = contract["builds"]
    files = DbtEngine().generate(contract, rest)
    files = getattr(files, "files", files)
    assert not any("catalog_name" in text for name, text in files.items() if name.endswith(".sql"))
    files = DbtEngine().generate(contract, named)
    files = getattr(files, "files", files)
    assert any("catalog_name" in text for name, text in files.items() if name.endswith(".sql"))


def test_a_copy_of_the_build_is_judged_like_the_build() -> None:
    import copy

    from fluid_build.engines.dbt.catalogs_yml import refuse_unbuildable_iceberg

    contract = _two_builds()
    with pytest.raises(RuntimeError):
        refuse_unbuildable_iceberg(contract, copy.deepcopy(contract["builds"][0]), "1.12.6")
    refuse_unbuildable_iceberg(contract, copy.deepcopy(contract["builds"][1]), "1.12.6")
