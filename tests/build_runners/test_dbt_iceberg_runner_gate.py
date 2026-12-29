# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The runner's Iceberg gate: which contract it reads, when it refuses, and where it sits in
``execute_dbt_build``."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

import pytest
import yaml

from fluid_build.build_runners.dbt import runner

pytestmark = pytest.mark.unit

OLD_DBT = """Plugins:
  - snowflake: 1.12.6 - Up to date!
"""


def _contract(
    managed: bool = True, outputs: Optional[list] = None, product_id: str = "silver.shelf.loans"
) -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "platform": "snowflake",
        "format": "iceberg",
        "location": {
            "database": "SHELF_DB",
            "schema": "LENDING",
            "table": "LOANS",
            "catalog": "snowflake",
        },
    }
    if managed:
        binding["icebergConfig"] = {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}
    build: Dict[str, Any] = {
        "id": "loans",
        "engine": "dbt",
        "pattern": "embedded-logic",
        "properties": {"sql": "SELECT 1 AS BOOK_ID"},
        "execution": {"runtime": {"platform": "snowflake"}},
    }
    if outputs is not None:
        build["outputs"] = outputs
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": product_id,
        "name": "Shelf loans",
        "exposes": [
            {"exposeId": "loans", "kind": "table", "binding": binding},
            {
                "exposeId": "returns",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "RETURNS"},
                },
            },
        ],
        "builds": [build],
    }


def _write(directory: Path, name: str, contract: Dict[str, Any]) -> Path:
    path = directory / name
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    return path


def _host_with_old_snowflake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        runner, "_dbt_launch", lambda build: runner._DbtLaunch("host", executable="dbt")
    )
    monkeypatch.setattr(runner, "_dbt_version_output", lambda executable, *a, **k: OLD_DBT)


def _gate(directory: Path, contract: Dict[str, Any]) -> None:
    runner._refuse_unbuildable_iceberg(contract["builds"][0], directory)


# ── which contract the gate reads ──────────────────────────────────────────


def test_the_one_contract_declaring_the_build_is_the_gates(tmp_path: Path) -> None:
    contract = _contract()
    _write(tmp_path, "loans.fluid.yaml", contract)
    _write(tmp_path, "other.fluid.yaml", {**_contract(), "builds": [{"id": "returns"}]})
    found = runner._contract_of_build(tmp_path, contract["builds"][0])
    assert found is not None and found["id"] == "silver.shelf.loans"


def test_two_contracts_with_the_build_id_give_none(tmp_path: Path) -> None:
    contract = _contract()
    _write(tmp_path, "a.fluid.yaml", contract)
    _write(tmp_path, "b.fluid.yml", _contract(managed=False))
    assert runner._contract_of_build(tmp_path, contract["builds"][0]) is None


def test_an_unreadable_file_beside_a_good_one_is_skipped(tmp_path: Path) -> None:
    contract = _contract()
    (tmp_path / "a.fluid.yaml").write_text("exposes: [unclosed\n  - {", encoding="utf-8")
    _write(tmp_path, "b.fluid.yaml", contract)
    found = runner._contract_of_build(tmp_path, contract["builds"][0])
    assert found is not None and found["id"] == "silver.shelf.loans"


def test_a_build_without_an_id_gives_none(tmp_path: Path) -> None:
    _write(tmp_path, "loans.fluid.yaml", _contract())
    assert runner._contract_of_build(tmp_path, {"engine": "dbt"}) is None


# ── when the gate refuses ──────────────────────────────────────────────────


def test_a_managed_iceberg_build_is_refused_on_an_old_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract()
    _write(tmp_path, "loans.fluid.yaml", contract)
    _host_with_old_snowflake(monkeypatch)
    with pytest.raises(RuntimeError, match="1.12.6"):
        _gate(tmp_path, contract)


def test_a_build_whose_outputs_name_another_expose_is_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract(outputs=["returns"])
    _write(tmp_path, "loans.fluid.yaml", contract)
    _host_with_old_snowflake(monkeypatch)
    _gate(tmp_path, contract)


def test_an_illegal_volume_name_is_left_to_validate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract()
    contract["exposes"][0]["binding"]["icebergConfig"] = {
        "properties": {"external_volume": "shelf-vol"}
    }
    _write(tmp_path, "loans.fluid.yaml", contract)
    _host_with_old_snowflake(monkeypatch)
    _gate(tmp_path, contract)


def test_a_container_launch_is_not_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    contract = _contract()
    _write(tmp_path, "loans.fluid.yaml", contract)
    _host_with_old_snowflake(monkeypatch)
    monkeypatch.setattr(runner, "_dbt_launch", lambda build: runner._DbtLaunch("container"))
    _gate(tmp_path, contract)


def test_two_sibling_contracts_sharing_the_build_id_are_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract()
    _write(tmp_path, "a.fluid.yaml", contract)
    _write(tmp_path, "b.fluid.yaml", _contract(product_id="silver.shelf.other"))
    _host_with_old_snowflake(monkeypatch)
    _gate(tmp_path, contract)


# ── where the gate sits ────────────────────────────────────────────────────


def test_a_refusal_ends_the_build_before_a_dbt_command_is_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "dbt_project.yml").write_text("name: shelf\nprofile: shelf\n", encoding="utf-8")

    def _refuse(build: Any, contract_dir: Any, contract: Any) -> None:
        raise RuntimeError("x")

    def _must_not_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no dbt command may be built after a refusal")

    monkeypatch.setattr(runner, "_refuse_unbuildable_iceberg", _refuse)
    monkeypatch.setattr(runner, "build_dbt_command", _must_not_run)
    build = {"id": "loans", "engine": "dbt", "properties": {}}
    assert runner.execute_dbt_build(build, project, project) == 1


def test_a_contract_the_gate_cannot_read_never_fails_the_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fluid_build.build_runners.dbt import runner

    broken = {
        "id": "shelf.loans",
        "exposes": [
            {
                "exposeId": "loans",
                "binding": {
                    "platform": "snowflake",
                    "format": "iceberg",
                    "location": "SHELF_DB.LENDING.LOANS",
                },
            }
        ],
        "builds": [
            {"id": "loans", "engine": "dbt", "pattern": "embedded-logic", "outputs": ["loans"]}
        ],
    }
    monkeypatch.setattr(runner, "_contract_of_build", lambda directory, build: broken)
    runner._refuse_unbuildable_iceberg(broken["builds"][0], tmp_path)
