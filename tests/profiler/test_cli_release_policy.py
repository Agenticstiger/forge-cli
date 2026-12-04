# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile --privacy-unit`` under the contract's ``privacy`` block.

The block caps the loss a release states (``maxRho``), names the privacy unit a release is made
for, and keeps a table with a sensitive column from being copied whole. Each refusal comes before
any record is read and names the block's member, never a count.
"""

from __future__ import annotations

import json
import re
import shutil

import pytest

from fluid_build.cli import main
from fluid_build.profiler import _stats
from tests.profiler._fake_backend import FakeBackend
from tests.profiler.dp import _garden_data as garden
from tests.profiler.dp import _release_data as data
from tests.profiler.dp import _release_run as run
from tests.profiler.dp._garden_data import LEASE

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.noise")

CONTRACT = "orders.fluid.yaml"
REQUEST = "orders.profile-request.yml"


@pytest.fixture
def registry(monkeypatch):
    backend = FakeBackend()
    monkeypatch.setattr(_stats, "load_backend", lambda: backend)
    return backend


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in (CONTRACT, REQUEST):
        shutil.copy(data.FIXTURES / name, tmp_path / name)
    data.write_orders(tmp_path / "orders.csv", data.orders())
    return tmp_path


@pytest.fixture
def selected(monkeypatch):
    return run.stub_selection(monkeypatch)


def _block(workspace, registry, block: str) -> None:
    """Add *block* to the contract and name the new contract's digest in the profile request."""
    contract = workspace / CONTRACT
    text = contract.read_text(encoding="utf-8") + block
    contract.write_text(text, encoding="utf-8")
    digest = registry.contract_digest(text, name=CONTRACT)
    request = workspace / REQUEST
    request.write_text(
        re.sub(
            r'"digest": "sha256:[0-9a-f]{64}"',
            f'"digest": "{digest}"',
            request.read_text(encoding="utf-8"),
            count=1,
        ),
        encoding="utf-8",
    )


def _argv(*more, rho="1", unit_key="customer_id"):
    return [
        "profile", CONTRACT, "--request", REQUEST, "--source", "orders=orders.csv",
        "--privacy-unit", "orders", "--unit-key", unit_key, "--max-rows-per-unit", "3",
        "--rho", rho, "--release-record", "rec.json", *more,
    ]  # fmt: skip


def _out(capsys):
    seen = capsys.readouterr()
    return " ".join((seen.out + seen.err).split())


def _nothing_written(workspace) -> None:
    assert not (workspace / "orders.profile.json").exists()
    assert not (workspace / "rec.json").exists()


def test_a_loss_above_the_block_s_max_rho_is_refused_before_any_record_is_read(
    workspace, registry, selected, capsys
):
    _block(workspace, registry, "privacy:\n  maxRho: 0.25\n")
    (workspace / "orders.csv").unlink()  # a read would be a different refusal
    assert main(_argv(rho="0.3")) == 1
    out = _out(capsys)
    assert "profile_release_rho_above_policy" in out
    assert "--rho is above the contract's privacy.maxRho 0.25" in out
    assert "give --rho 0.25 or less" in out
    assert "nothing: no record was read" in out
    _nothing_written(workspace)
    assert selected == []


def test_a_loss_at_the_block_s_max_rho_is_released(workspace, registry, selected, capsys):
    _block(workspace, registry, "privacy:\n  maxRho: 0.25\n")
    assert main(_argv(rho="0.25")) == 0, _out(capsys)
    assert (workspace / "orders.profile.json").exists()


def test_a_record_that_states_more_than_the_block_allows_is_not_drawn_again(
    workspace, registry, selected, capsys
):
    _block(workspace, registry, "privacy:\n  maxRho: 0.25\n")
    assert main(_argv(rho="0.25")) == 0
    (workspace / "orders.profile.json").unlink()
    record = workspace / "rec.json"
    stated = json.loads(record.read_text(encoding="utf-8"))
    stated["privacyLoss"]["rho"] = "0.5"
    record.write_text(json.dumps(stated), encoding="utf-8")
    capsys.readouterr()
    again = [
        "profile", CONTRACT, "--request", REQUEST, "--source", "orders=orders.csv",
        "--release-record", "rec.json", "--rederive",
    ]  # fmt: skip
    assert main(again) == 1
    out = _out(capsys)
    assert "profile_release_rho_above_policy" in out
    assert "the release record states above the contract's privacy.maxRho 0.25" in out
    assert not (workspace / "orders.profile.json").exists()
    assert stated["seed"] not in out


def test_a_release_for_another_unit_than_the_block_s_is_refused(
    workspace, registry, selected, capsys
):
    _block(workspace, registry, "privacy:\n  unit: {expose: orders, key: order_id}\n")
    (workspace / "orders.csv").unlink()
    assert main(_argv()) == 1
    out = _out(capsys)
    assert "profile_release_unit_not_policy" in out
    assert "--unit-key order_id" in out
    _nothing_written(workspace)


def test_a_release_for_the_block_s_unit_is_released(workspace, registry, selected, capsys):
    _block(workspace, registry, "privacy:\n  unit: {expose: orders, key: customer_id}\n")
    assert main(_argv()) == 0, _out(capsys)


def test_a_block_that_cannot_be_enforced_refuses_the_release_by_name(
    workspace, registry, selected, capsys
):
    _block(workspace, registry, "privacy:\n  maxRho: 2\n")
    (workspace / "orders.csv").unlink()
    assert main(_argv()) == 1
    out = _out(capsys)
    assert "profile_privacy_policy_invalid" in out and "privacy.maxRho" in out
    _nothing_written(workspace)


def test_a_private_release_is_not_refused_for_the_block_s_formal_guarantee(
    workspace, registry, selected, capsys
):
    _block(workspace, registry, "privacy:\n  formalDpRequired: true\n  minimumCell: 50\n")
    assert main(_argv()) == 0, _out(capsys)


def _garden_block(**block):
    built = garden.contract()
    built["privacy"] = block
    return built


def test_a_public_table_with_a_sensitive_column_is_never_copied_whole_by_a_release():
    whole = garden.follow_plan(garden.request(history={}), held=garden.tables())
    drawn, _ = garden.draw(whole, garden.tables())
    assert "plant" in drawn.document.get("references", {})
    plan = garden.follow_plan(
        garden.request(history={}),
        contract_=_garden_block(sensitiveColumns=[{"expose": "plant", "column": "common_name"}]),
        held=garden.tables(),
    )
    said = dict(plan.not_released).get(f"history of {LEASE}.plant_id", "")
    assert "'common_name'" in said and "sensitive" in said
    drawn, _ = garden.draw(plan, garden.tables())
    assert "references" not in drawn.document
    assert "plant " not in drawn.canonical.decode("utf-8")


def test_a_library_caller_of_a_release_plan_is_held_to_the_block_too():
    from fluid_build.profiler import policy
    from fluid_build.profiler.dp import release

    backend = FakeBackend()
    capped = run.contract("orders")
    capped["privacy"] = {"maxRho": 0.25}
    with pytest.raises(policy.PolicyRefused) as refused:
        release.plan_release(
            capped, run.request("orders", backend), backend, unit="orders",
            rho=release.parse_rho("0.5"), unit_key=("customer_id",), max_rows_per_unit=3,
        )  # fmt: skip
    assert refused.value.event == "profile_release_rho_above_policy"
    with pytest.raises(policy.PolicyRefused) as followed:
        garden.follow_plan(garden.request(history={}), contract_=_garden_block(maxRho=0.25))
    assert followed.value.event == "profile_release_rho_above_policy"


def test_a_public_table_with_a_column_tied_to_a_sensitive_one_is_never_copied_whole_by_a_release():
    plan = garden.follow_plan(
        garden.request(history={}),
        contract_=_garden_block(sensitiveColumns=[{"expose": LEASE, "column": "plant_id"}]),
        held=garden.tables(),
    )
    drawn, _ = garden.draw(plan, garden.tables())
    assert "plant" not in drawn.document.get("references", {})
    assert "plant " not in drawn.canonical.decode("utf-8")
    said = " ".join(reason for _, reason in plan.not_released)
    assert "'plant_id'" in said and "sensitive" in said
