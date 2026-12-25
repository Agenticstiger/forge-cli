# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Parameters someone else set on a partitioned Glue table outlive a change of its
projection, with the real ``tofu`` against moto.

The table's own parameters are ignored by key, so the plan would remove a live one the
module does not name. Each command that plans makes the plan again with it left alone:
``fluid apply``, ``fluid plan --tofu`` and the apply of its saved plan, and ``fluid diff``.
One of the parameters has a key with every character that could end or open something in
an OpenTofu expression. A projection set by hand is one of them where the contract declares
none.

Skipped unless ``tofu`` is on PATH and moto's ``server`` extra is installed;
``iac-tests.yml`` Stage 1 installs both and fails if this file only skipped.
"""

from __future__ import annotations

from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, Mapping

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import _diff_state
from fluid_build.cli._common import CLIError
from fluid_build.iac.naming import safe_ident
from tests.iac.test_iac_aws_table_adoption_moto import (  # noqa: F401 - fixtures
    _LOG,
    _SKIP,
    _SKIP_REASON,
    DATABASE,
    TABLE,
    _account,
    _apply_args,
    _boto,
    _contract,
    _saved_plan,
    _shown,
    _sidecar,
    _table_address,
    _write_plan,
    moto_endpoint,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.aws,
    pytest.mark.skipif(_SKIP, reason=_SKIP_REASON),
]

HOSTILE = 'a"b\\c ${path.module} %{ if true }'
#: ``UPDATED_BY_CRAWLER`` is AWS's own: the module names it, so no second plan is for it.
THEIRS = {"owner_team": "finance", HOSTILE: "kept", "UPDATED_BY_CRAWLER": "orders-crawler"}


def _partitioned(cid: str, regions: str = "") -> Dict[str, Any]:
    """A table partitioned by ``region``, projected when the contract gives its values."""
    rules = [{"type": "enum", "constraint": regions}] if regions else []
    region = {"name": "region", "type": "string", "required": True, "validationRules": rules}
    return _contract(
        f"{cid.replace('.', '-')}-data",
        cid,
        format_="parquet",
        path="silver/events/",
        schema=[{"name": "id", "type": "bigint", "required": True}, region],
        partition_by=["region"],
    )


def _table(endpoint: str) -> Dict[str, Any]:
    table: Dict[str, Any] = _boto("glue", endpoint).get_table(DatabaseName=DATABASE, Name=TABLE)[
        "Table"
    ]
    return table


def _made_then_marked(
    endpoint: str,
    tmp_path: Path,
    cid: str,
    regions: str = "eu | us",
    theirs: Mapping[str, str] = MappingProxyType(THEIRS),
) -> Dict[str, Any]:
    """The table forge makes, then the parameters someone else sets. Returns the table."""
    _sidecar(tmp_path, cid, endpoint)
    made = _write_plan(tmp_path / "contract.json", _partitioned(cid, regions))
    assert engine.apply_via_opentofu(_apply_args(made, tmp_path), _LOG) == 0
    table = _table(endpoint)
    fields = ("Name", "TableType", "StorageDescriptor", "PartitionKeys", "Parameters")
    table_input = {key: table[key] for key in fields}
    table_input["Parameters"] = {**table["Parameters"], **theirs}
    _boto("glue", endpoint).update_table(DatabaseName=DATABASE, TableInput=table_input)
    return _table(endpoint)


def _assert_widened_and_kept(endpoint: str, before: Dict[str, Any]) -> None:
    after = _table(endpoint)
    assert after["CreateTime"] == before["CreateTime"], "the table was replaced"
    expected = {**before["Parameters"], "projection.region.values": "eu,us,apac"}
    assert after["Parameters"] == expected


def test_an_apply_keeps_them_and_updates_the_projection(
    moto_endpoint: str, tmp_path: Path, capfd
) -> None:
    cid = "iac.kept.apply"
    before = _made_then_marked(moto_endpoint, tmp_path, cid)
    capfd.readouterr()

    changed = _write_plan(tmp_path / "contract.json", _partitioned(cid, "eu | us | apac"))
    assert engine.apply_via_opentofu(_apply_args(changed, tmp_path), _LOG) == 0

    _assert_widened_and_kept(moto_endpoint, before)
    out = " ".join(capfd.readouterr().out.split())
    assert f"owner_team on {DATABASE}.{TABLE}" in out
    assert "UPDATED_BY_CRAWLER" not in out
    # The next run changes nothing.
    version = _table(moto_endpoint)["VersionId"]
    assert engine.apply_via_opentofu(_apply_args(changed, tmp_path), _LOG) == 0
    assert _table(moto_endpoint)["VersionId"] == version


def test_a_saved_plan_keeps_them(moto_endpoint: str, tmp_path: Path) -> None:
    cid = "iac.kept.saved"
    before = _made_then_marked(moto_endpoint, tmp_path, cid)

    plan = _saved_plan(tmp_path, _partitioned(cid, "eu | us | apac"))

    assert _shown(tmp_path, plan)[_table_address(cid)]["actions"] == ["update"]
    args = _apply_args(plan, tmp_path, no_verify_plan_binding=False)
    assert engine.apply_via_opentofu(args, _LOG) == 0
    _assert_widened_and_kept(moto_endpoint, before)


def test_a_dropped_value_waits_for_the_flag(moto_endpoint: str, tmp_path: Path) -> None:
    cid = "iac.kept.gate"
    before = _made_then_marked(moto_endpoint, tmp_path, cid)

    narrowed = _write_plan(tmp_path / "contract.json", _partitioned(cid, "eu"))
    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_apply_args(narrowed, tmp_path), _LOG)

    assert raised.value.event == "opentofu_data_loss_gate"
    assert "the projection of region drops us" in raised.value.context["error"]
    assert _table(moto_endpoint)["Parameters"] == before["Parameters"]


def _assert_nothing_to_change(report: Any) -> None:
    """By what the report names and not by ``plan_exit_code``: the wrapper that setup-opentofu
    puts around ``tofu`` answers 0 for a plan with changes too. A parameter the apply would
    remove is ``drift``, anything else it would change is ``pending``."""
    assert report.checked, report.detail
    assert {resource.status for resource in report.resources} == {"match"}, report.to_dict()


def test_a_diff_reports_no_pending_change_for_them(moto_endpoint: str, tmp_path: Path) -> None:
    cid = "iac.kept.diff"
    _made_then_marked(moto_endpoint, tmp_path, cid)
    module = tmp_path / ".fluid" / "iac" / "aws" / safe_ident(cid) / "main.tf.json"
    applied = module.read_bytes()

    args = _apply_args(tmp_path / "contract.json", tmp_path)
    report = _diff_state.check_state_drift(_partitioned(cid, "eu | us"), args, _LOG)

    _assert_nothing_to_change(report)
    assert module.read_bytes() == applied  # put back as the apply left it


INJECTED = {"projection.enabled": "true", "projection.region.type": "injected"}


def test_a_projection_set_by_hand_is_kept_where_the_contract_declares_none(
    moto_endpoint: str, tmp_path: Path, capfd
) -> None:
    """The contract cannot say ``injected``. No apply stops, and no plan has a change."""
    cid = "iac.kept.injected"
    before = _made_then_marked(moto_endpoint, tmp_path, cid, regions="", theirs=INJECTED)
    assert INJECTED.items() <= before["Parameters"].items()
    capfd.readouterr()

    contract = _partitioned(cid)
    plan = _write_plan(tmp_path / "contract.json", contract)
    assert engine.apply_via_opentofu(_apply_args(plan, tmp_path), _LOG) == 0

    out = " ".join(capfd.readouterr().out.split())
    assert f"projection.enabled, projection.region.type on {DATABASE}.{TABLE}" in out
    after = _table(moto_endpoint)
    assert (after["VersionId"], after["Parameters"]) == (before["VersionId"], before["Parameters"])
    args = _apply_args(tmp_path / "contract.json", tmp_path)
    _assert_nothing_to_change(_diff_state.check_state_drift(contract, args, _LOG))


def test_a_projection_the_contract_drops_waits_for_the_flag(
    moto_endpoint: str, tmp_path: Path
) -> None:
    """Forge wrote it, so it is not kept as someone else's: the trigger in the state says so."""
    cid = "iac.kept.dropped"
    before = _made_then_marked(moto_endpoint, tmp_path, cid, theirs={})
    assert before["Parameters"]["projection.enabled"] == "true"

    plan = _write_plan(tmp_path / "contract.json", _partitioned(cid))
    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_apply_args(plan, tmp_path), _LOG)

    assert raised.value.event == "opentofu_data_loss_gate"
    assert "Athena partition projection is turned off" in raised.value.context["error"]
    assert _table(moto_endpoint)["Parameters"] == before["Parameters"]
