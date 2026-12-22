# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every command that accepts or reports a plan digest checks that it covers the text as written.

The rule is tested in ``tests/forge/test_plan_text_digest.py``. Here, one test for each place:
``fluid apply`` of a plan on its native and its OpenTofu engine, ``fluid apply`` of a sealed release
with and without the digest it is expected to have, ``fluid runs verify-release``, the release and
the journal ``fluid ship`` writes, and ``fluid plan``, which makes the digests.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import pytest
import yaml

from fluid_build.api.release import verify_release
from fluid_build.cli import _apply_opentofu_engine as tofu_engine
from fluid_build.cli import _ship_journal, _ship_release, build_parser
from fluid_build.cli import _ship_stages as st
from fluid_build.cli import apply as apply_mod
from fluid_build.cli import plan as plan_mod
from fluid_build.cli._common import CLIError
from fluid_build.forge.core.plan_digest import compute_plan_digest, inject_digests
from tests.cli._release_tars import seal

LOG = logging.getLogger("test_plan_text_digest_places")
pytestmark = pytest.mark.unit

COMPOSED, DECOMPOSED = "caf\u00e9", "cafe\u0301"
UNBOUND = "apply_plan_digest_plan_text_unbound"


def _contract(name: str = COMPOSED) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "example.library_loans",
        "name": name,
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "data-platform"}},
        "builds": [
            {
                "id": "loans",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS id"},
                "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "local"}},
                "outputs": ["loans"],
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/loans.csv"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }


def _changed(plan: Dict[str, Any]) -> Dict[str, Any]:
    """The plan with other text under the same ``planDigest``."""
    plan["contract"]["name"] = DECOMPOSED
    assert compute_plan_digest(plan) == plan["planDigest"]
    return plan


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("FLUID_ENV", "FLUID_PROVIDER", "FLUID_RUN_ID", "FLUID_EXPECT_RELEASE_DIGEST"):
        monkeypatch.delenv(name, raising=False)
    folder = tmp_path / "work"
    (folder / "runtime").mkdir(parents=True)
    monkeypatch.chdir(folder)
    return folder


# ── a plan ─────────────────────────────────────────────────────────────────


def _native(path: Path) -> None:
    args = argparse.Namespace(contract=str(path), no_verify_plan_binding=False)
    apply_mod._verify_plan_digests(json.loads(path.read_text()), args, LOG)


def _opentofu(path: Path) -> None:
    args = argparse.Namespace(contract=str(path), no_verify_plan_binding=False, bundle=None)
    tofu_engine._verify_plan_binding_for_opentofu(args, LOG)


@pytest.mark.parametrize("engine", [_native, _opentofu], ids=["native", "opentofu"])
def test_apply_of_a_plan(work: Path, engine: Callable[[Path], None]) -> None:
    contract = {**_contract(), "builds": []}
    path = Path("runtime/plan.json")
    for name in (COMPOSED, DECOMPOSED):
        path.write_text(json.dumps(inject_digests({"contract": {**contract, "name": name}})))
        engine(path)
    path.write_text(json.dumps(_changed(inject_digests({"contract": contract}))))
    with pytest.raises(CLIError) as err:
        engine(path)
    assert (err.value.event, err.value.exit_code) == (UNBOUND, 1)
    assert "contract.name" in str(err.value.context["error"])


# ── a sealed release ───────────────────────────────────────────────────────


def _sealed(folder: Path, name: str, *, change: bool) -> str:
    """A release whose files all match its index, and its digest. ``change``: its plan holds other
    text than the one that was sealed."""
    index = seal(folder, _contract(name))
    if change:
        plan = _changed(json.loads((folder / "plan.json").read_text()))
        data = json.dumps(plan, indent=2, sort_keys=True).encode()
        (folder / "plan.json").write_bytes(data)
        index["files"]["plan.json"] = "sha256:" + hashlib.sha256(data).hexdigest()
        (folder / "release.json").write_text(json.dumps(index))
    return str(index["identity_digest"])


def test_verify_release_says_where_and_what_to_do(work: Path) -> None:
    for name in (COMPOSED, DECOMPOSED):
        _sealed(work / f"rel-{len(name)}", name, change=False)
        assert verify_release(work / f"rel-{len(name)}").intact
    _sealed(work / "changed", COMPOSED, change=True)
    result = verify_release(work / "changed")
    assert result.status == "not-intact" and result.exit_code == 1
    (problem,) = result.problems
    assert "contract.name" in problem and "Seal the release again" in problem
    assert "caf" not in problem


@pytest.mark.parametrize("text_digest", [None, "", "sha256:" + "0" * 64])
def test_verify_release_says_to_seal_again_for_a_text_digest_that_was_edited(
    work: Path, text_digest: Optional[str]
) -> None:
    folder = work / "rel"
    index = seal(folder, _contract(DECOMPOSED))
    plan = json.loads((folder / "plan.json").read_text())
    del plan["textDigest"]
    if text_digest is not None:
        plan["textDigest"] = text_digest
    data = json.dumps(plan).encode()
    (folder / "plan.json").write_bytes(data)
    index["files"]["plan.json"] = "sha256:" + hashlib.sha256(data).hexdigest()
    (folder / "release.json").write_text(json.dumps(index))
    result = verify_release(folder)
    assert result.status == "not-intact"
    (problem,) = result.problems
    assert "Seal the release again" in problem


@pytest.mark.parametrize("text_digest", ["", "sha256:" + "0" * 64])
def test_verify_release_says_so_for_another_text_digest_too(work: Path, text_digest: str) -> None:
    folder = work / "rel"
    fields = {"textDigest": text_digest}
    seal(folder, _contract(COMPOSED), plan_fields=fields)
    result = verify_release(folder)
    assert result.status == "not-intact"
    (problem,) = result.problems
    assert "textDigest" in problem and "Seal the release again" in problem


@pytest.mark.parametrize("pinned", [False, True], ids=["no-digest-given", "digest-given"])
def test_apply_of_a_release(work: Path, pinned: bool) -> None:
    for number, (name, change) in enumerate(
        [(COMPOSED, False), (DECOMPOSED, False), (COMPOSED, True)]
    ):
        folder = work / f"rel-{number}"
        digest = _sealed(folder, name, change=change)
        flags = ["--expect-release-digest", digest] if pinned else []
        args = build_parser().parse_args(
            ["apply", str(folder), "--env", "dev", "--yes", "--dry-run", *flags]
        )
        if not change:
            assert apply_mod.run(args, LOG) == 0
            continue
        with pytest.raises(CLIError) as err:
            apply_mod.run(args, LOG)
        assert err.value.event == "apply_release_not_intact"
        assert "Seal the release again" in json.dumps(err.value.context)


# ── fluid ship ─────────────────────────────────────────────────────────────


def _runtime_plan(work: Path, *, change: bool) -> Dict[str, Any]:
    plan = inject_digests({"contract": _contract()})
    plan["bundleDigest"] = "sha256:" + "0" * 64
    if change:
        plan = _changed(plan)
    (work / st.PLAN_PATH).write_text(json.dumps(plan))
    return plan


def test_a_release_is_not_sealed_with_such_a_plan(work: Path) -> None:
    plan = _runtime_plan(work, change=False)
    assert _ship_release._plan_digests(work)["plan_digest"] == plan["planDigest"]
    _runtime_plan(work, change=True)
    with pytest.raises(_ship_release.ReleaseError, match="contract.name"):
        _ship_release._plan_digests(work)


@pytest.mark.parametrize("name", ["Loans, edited", "cut \ud83d"], ids=["edited", "no-utf-8"])
def test_a_release_is_not_sealed_with_a_plan_that_has_another_digest(work: Path, name: str) -> None:
    plan = _runtime_plan(work, change=False)
    plan["contract"]["name"] = name
    (work / st.PLAN_PATH).write_text(json.dumps(plan))
    with pytest.raises(_ship_release.ReleaseError, match="Plan again") as err:
        _ship_release._plan_digests(work)
    assert "--no-verify-plan-binding" not in str(err.value)


def test_the_journal_names_no_digest_for_such_a_plan(work: Path) -> None:
    plan = _runtime_plan(work, change=False)
    assert _ship_journal.plan_digests(work)["planDigest"] == plan["planDigest"]
    _runtime_plan(work, change=True)
    assert _ship_journal.plan_digests(work) == {}


# ── fluid plan ─────────────────────────────────────────────────────────────


def _planned(contract: Dict[str, Any]) -> Dict[str, Any]:
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract, allow_unicode=True))
    out = Path("runtime/plan.json")
    args = build_parser().parse_args(["plan", "contract.fluid.yaml", "--out", str(out)])
    assert plan_mod.run(args, LOG) == 0
    plan: Dict[str, Any] = json.loads(out.read_text())
    return plan


@pytest.mark.parametrize(("name", "records"), [(COMPOSED, False), (DECOMPOSED, True)])
def test_a_plan_made_by_fluid_plan_is_accepted_as_it_was_written(
    work: Path, name: str, records: bool
) -> None:
    plan = _planned(_contract(name))
    assert plan["contract"]["name"] == name
    assert ("textDigest" in plan) is records
    _native(Path("runtime/plan.json"))


def test_fluid_plan_refuses_two_keys_that_are_one_and_writes_no_plan(work: Path) -> None:
    contract = _contract()
    contract["builds"][0]["properties"]["parameters"] = {COMPOSED: "a", DECOMPOSED: "b"}
    with pytest.raises(CLIError) as err:
        _planned(contract)
    assert (err.value.event, err.value.exit_code) == ("plan_keys_collide", 1)
    assert "contract.builds[0].properties.parameters" in str(err.value.context["error"])
    assert not Path("runtime/plan.json").exists()
