# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A state that holds the Glue database and table beside a table that Redshift Serverless keeps,
with the real ``tofu`` against moto: the next apply forgets both, destroys neither, and leaves
what somebody else put into that database.

moto answers the Redshift Serverless calls with another service (``test_iac_moto_e2e.py``), so
the module of these tests leaves the namespace and the workgroup out.

Skipped unless ``tofu`` is on PATH and moto's ``server`` extra is installed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.iac.providers import aws, aws_redshift
from tests.iac.test_iac_aws_table_adoption_moto import (  # noqa: F401 - fixtures
    _LOG,
    _SKIP,
    _SKIP_REASON,
    _account,
    _apply_args,
    _boto,
    _sidecar,
    _state_addresses,
    _summary,
    _write_plan,
    moto_endpoint,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.aws,
    pytest.mark.skipif(_SKIP, reason=_SKIP_REASON),
]

CID = "garden.reads"
SCHEMA = {"schema": [{"name": "id", "type": "bigint", "required": True}]}


def _expose(expose_id: str, **location: Any) -> Dict[str, Any]:
    binding = {"platform": "aws", "format": "parquet", "location": location}
    return {"exposeId": expose_id, "kind": "table", "binding": binding, "contract": SCHEMA}


def _contract(**extra: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": CID,
        "name": "Garden reads",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": [
            _expose(
                "beds", namespace="garden-ns", workgroup="wg", database="harvest", table="beds"
            ),
            _expose("seeds", database="shed", table="seeds", bucket="garden-shed", path="seeds/"),
        ],
        **extra,
    }


def _of_harvest(addresses: List[str]) -> List[str]:
    return [address for address in addresses if "harvest" in address]


def test_an_earlier_state_forgets_both_and_nothing_is_deleted(
    moto_endpoint: str, tmp_path: Path, capfd, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(aws, "_emit_redshift_serverless", lambda *_a: None)
    workdir = _sidecar(tmp_path, CID, moto_endpoint)
    plan = _write_plan(tmp_path / "contract.json", _contract())
    with monkeypatch.context() as earlier:
        earlier.setattr(aws_redshift, "keeps_table", lambda *_a: False)
        assert engine.apply_via_opentofu(_apply_args(plan, tmp_path), _LOG) == 0
    assert len(_of_harvest(_state_addresses(workdir))) == 2
    glue = _boto("glue", moto_endpoint)
    glue.create_table(DatabaseName="harvest", TableInput={"Name": "theirs"})
    capfd.readouterr()

    # No --allow-data-loss: nothing is lost.
    assert engine.apply_via_opentofu(_apply_args(plan, tmp_path), _LOG) == 0

    out = capfd.readouterr().out
    assert _summary(out) == ("0", "0", "0")
    said = " ".join(out.split())
    assert "state: forgets 2 resource(s), nothing is destroyed:" in said
    assert _of_harvest(_state_addresses(workdir)) == []
    assert _state_addresses(workdir), "the other table is still managed"
    live = {table["Name"] for table in glue.get_tables(DatabaseName="harvest")["TableList"]}
    assert live == {"beds", "theirs"}

    assert engine.apply_via_opentofu(_apply_args(plan, tmp_path, dry_run=True), _LOG) == 0
    out = capfd.readouterr().out
    assert _summary(out) == ("0", "0", "0") and "nothing is destroyed" not in out


def test_a_contract_that_names_a_bucket_takes_the_table_up_again(
    moto_endpoint: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live table carries this product's marker, so no flag is asked for."""
    monkeypatch.setattr(aws, "_emit_redshift_serverless", lambda *_a: None)
    workdir = _sidecar(tmp_path, CID, moto_endpoint)
    plan = _write_plan(tmp_path / "contract.json", _contract())
    with monkeypatch.context() as earlier:
        earlier.setattr(aws_redshift, "keeps_table", lambda *_a: False)
        assert engine.apply_via_opentofu(_apply_args(plan, tmp_path), _LOG) == 0
    assert engine.apply_via_opentofu(_apply_args(plan, tmp_path), _LOG) == 0
    assert _of_harvest(_state_addresses(workdir)) == []

    contract = _contract()
    contract["exposes"][0]["binding"]["location"]["bucket"] = "garden-shed"
    again = _write_plan(tmp_path / "contract.json", contract)
    assert engine.apply_via_opentofu(_apply_args(again, tmp_path), _LOG) == 0
    assert len(_of_harvest(_state_addresses(workdir))) == 2
