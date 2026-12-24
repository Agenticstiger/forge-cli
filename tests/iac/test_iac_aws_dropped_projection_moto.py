# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract that drops its partition keys, with the real ``tofu`` against moto.

The projection forge wrote goes with the keys under ``--allow-data-loss``, a parameter set
by hand stays, and the next plan is empty; without the flag nothing changes; a projection
set by hand stays and is named.

Skipped unless ``tofu`` is on PATH and moto's ``server`` extra is installed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import _diff_state
from fluid_build.cli._common import CLIError
from fluid_build.iac import runner
from tests.iac.test_iac_aws_kept_parameters_moto import (  # noqa: F401 - fixtures
    INJECTED,
    _made_then_marked,
    _partitioned,
    _table,
)
from tests.iac.test_iac_aws_table_adoption_moto import (  # noqa: F401 - fixtures
    _LOG,
    _SKIP,
    _SKIP_REASON,
    DATABASE,
    TABLE,
    _account,
    _apply_args,
    _boto,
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

HAND = {"owner_team": "library"}


def _unpartitioned(cid: str) -> Dict[str, Any]:
    contract = _partitioned(cid)
    del contract["exposes"][0]["binding"]["location"]["partitionBy"]
    return contract


def _projection(table: Dict[str, Any]) -> Dict[str, str]:
    return {k: v for k, v in table["Parameters"].items() if k.startswith("projection.")}


def test_the_projection_forge_wrote_goes_with_the_keys(
    moto_endpoint: str, tmp_path: Path, capfd
) -> None:
    cid = "iac.dropped.written"
    before = _made_then_marked(moto_endpoint, tmp_path, cid, theirs=HAND)
    assert _projection(before)
    contract = _unpartitioned(cid)
    plan = _write_plan(tmp_path / "contract.json", contract)
    capfd.readouterr()

    args = _apply_args(plan, tmp_path, allow_data_loss=True)
    assert engine.apply_via_opentofu(args, _LOG) == 0

    out = " ".join(capfd.readouterr().out.split())
    assert f"projection.region.values on {DATABASE}.{TABLE}" in out
    assert "removed with the partition keys" in out
    assert "Athena partition projection is turned off" not in out
    after = _table(moto_endpoint)
    assert after["Parameters"] == {
        k: v for k, v in before["Parameters"].items() if not k.startswith("projection.")
    }
    assert not after.get("PartitionKeys")

    assert engine.apply_via_opentofu(_apply_args(plan, tmp_path, dry_run=True), _LOG) == 0
    assert _summary(capfd.readouterr().out) == ("0", "0", "0")


def test_without_the_flag_nothing_changes(moto_endpoint: str, tmp_path: Path) -> None:
    cid = "iac.dropped.gate"
    before = _made_then_marked(moto_endpoint, tmp_path, cid, theirs=HAND)
    plan = _write_plan(tmp_path / "contract.json", _unpartitioned(cid))

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_apply_args(plan, tmp_path), _LOG)

    assert raised.value.event == "opentofu_data_loss_gate"
    error = raised.value.context["error"]
    assert "partition" in error and "projection is turned off" not in error
    after = _table(moto_endpoint)
    assert (after["VersionId"], after["Parameters"]) == (before["VersionId"], before["Parameters"])


def test_a_projection_set_by_hand_stays_and_is_named(
    moto_endpoint: str, tmp_path: Path, capfd
) -> None:
    """Forge projected nothing for these keys, so its record holds no projection."""
    cid = "iac.dropped.hand"
    before = _made_then_marked(moto_endpoint, tmp_path, cid, regions="", theirs=INJECTED)
    plan = _write_plan(tmp_path / "contract.json", _unpartitioned(cid))
    capfd.readouterr()

    args = _apply_args(plan, tmp_path, allow_data_loss=True)
    assert engine.apply_via_opentofu(args, _LOG) == 0

    out = " ".join(capfd.readouterr().out.split())
    assert f"projection.enabled, projection.region.type on {DATABASE}.{TABLE}" in out
    assert "forge cannot tell who wrote it" in out
    assert _projection(_table(moto_endpoint)) == _projection(before)


def test_a_dropped_expose_takes_its_partitioned_table_with_it(
    moto_endpoint: str, tmp_path: Path, capfd
) -> None:
    """Nothing else changes, so no other review reads the plan back."""
    cid = "iac.dropped.expose"
    _made_then_marked(moto_endpoint, tmp_path, cid, theirs=HAND)
    contract = _partitioned(cid)
    expose = contract["exposes"][0]
    expose["exposeId"] = "other"
    expose["binding"]["location"] = {
        key: value
        for key, value in expose["binding"]["location"].items()
        if key not in ("table", "partitionBy")
    }
    plan = _write_plan(tmp_path / "contract.json", contract)
    capfd.readouterr()

    args = _apply_args(plan, tmp_path, allow_data_loss=True)
    assert engine.apply_via_opentofu(args, _LOG) == 0

    glue = _boto("glue", moto_endpoint)
    assert glue.get_tables(DatabaseName=DATABASE)["TableList"] == []


def test_a_diff_shows_what_the_apply_would_do(moto_endpoint: str, tmp_path: Path) -> None:
    cid = "iac.dropped.diff"
    before = _made_then_marked(moto_endpoint, tmp_path, cid, theirs=HAND)
    args = _apply_args(tmp_path / "contract.json", tmp_path)

    report = _diff_state.check_state_drift(_unpartitioned(cid), args, _LOG)

    assert report.checked, report.detail
    # By what it names and not by ``plan_exit_code``: the wrapper that setup-opentofu puts
    # around ``tofu`` answers 0 for a plan with changes.
    pending = {r.address.partition(".")[0]: r.planned for r in report.with_status("pending")}
    assert set(pending) == {"aws_glue_catalog_table", "terraform_data"}, report.to_dict()
    changed = [path for path in pending["aws_glue_catalog_table"] if path.startswith("parameters[")]
    assert changed == [
        "parameters['projection.enabled']",
        "parameters['projection.region.type']",
        "parameters['projection.region.values']",
    ]
    assert _table(moto_endpoint)["Parameters"] == before["Parameters"]


def test_the_trigger_goes_before_the_table_is_updated(
    moto_endpoint: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenTofu's order: an apply that fails at the update has already lost the trigger, so
    the next run keeps the projection and names it."""
    cid = "iac.dropped.order"
    _made_then_marked(moto_endpoint, tmp_path, cid, theirs=HAND)
    plan = _write_plan(tmp_path / "contract.json", _unpartitioned(cid))
    events = []
    apply = runner.tofu_apply

    def recorded(*args: Any, **kwargs: Any) -> Any:
        result = apply(*args, **kwargs)
        events.extend(result.events)
        return result

    monkeypatch.setattr(runner, "tofu_apply", recorded)
    args = _apply_args(plan, tmp_path, allow_data_loss=True)
    assert engine.apply_via_opentofu(args, _LOG) == 0

    order = [
        (event["type"], event["hook"]["resource"]["resource_type"])
        for event in events
        if event.get("type") in ("apply_start", "apply_complete")
    ]
    gone = order.index(("apply_complete", "terraform_data"))
    assert gone < order.index(("apply_start", "aws_glue_catalog_table")), order
