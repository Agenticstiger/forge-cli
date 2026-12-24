# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The stop before an apply that would drop a semantic view, through ``fluid apply``.

``tofu`` is faked: the state holds the views an earlier apply made, and each plan removes them.
"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import main
from fluid_build.forge.core.plan_digest import TOFU_PLAN_FIELD, inject_digests

from .test_snowflake_ownership_engine import _args, tofu  # noqa: F401 - the fixture
from .test_snowflake_semantics import _contract, _module

pytestmark = [pytest.mark.unit, pytest.mark.snowflake]

_LOG = logging.getLogger("test.iac.snowflake_semantics")
_VIEW = "snowflake_semantic_view"
_LINE = "no semantic view is written for it"


def _product(*, semantics: str = "fit") -> Dict[str, Any]:
    """The garden's two tables, the sites joining the countries: ``fit`` as they are,
    ``broken`` with one dimension no view holds, ``governed`` with a row filter, ``removed``
    with the semantics taken out."""
    contract = _contract()
    contract.update(
        fluidVersion="0.7.7",
        kind="DataProduct",
        name="Garden visits",
        domain="garden",
        metadata={"layer": "Gold", "owner": {"team": "garden"}},
    )
    sites = contract["exposes"][0]
    for expose in contract["exposes"]:
        expose["kind"] = "table"
    if semantics == "broken":
        sites["semantics"]["dimensions"][0]["expr"] = "CURRENT_ROLE()"
    elif semantics == "governed":
        sites["policy"] = {
            "authz": {"rowFilters": [{"principal": "group:visitors", "where": "status = 'open'"}]}
        }
    elif semantics == "removed":
        for expose in contract["exposes"]:
            expose.pop("semantics")
    return contract


@pytest.fixture
def held(tofu, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    """The state holds the views of the fitting contract; a plan removes those the module it
    is given no longer writes."""
    views: List[str] = [f"{_VIEW}.{key}" for key in _module(_contract())[_VIEW]]
    tofu["exists"] = set()
    runner = engine.runner

    def _gone(workdir: str) -> List[str]:
        module = json.loads((Path(workdir) / "main.tf.json").read_text(encoding="utf-8"))
        written = module["resource"].get(_VIEW, {})
        return [a for a in views if a.partition(".")[2] not in written]

    def tofu_plan(workdir, *, out_file="tfplan", env=None):
        (Path(workdir) / out_file).write_bytes(b"saved plan")
        gone = _gone(workdir)
        tofu["shown"] = {
            "resource_changes": [
                {
                    "address": address,
                    "mode": "managed",
                    "type": _VIEW,
                    "change": {"actions": ["delete"], "before": {}, "after": None},
                }
                for address in gone
            ],
            "prior_state": {"values": {"root_module": {}}},
        }
        events = [
            {
                "type": "planned_change",
                "change": {
                    "action": "delete",
                    "resource": {"addr": address, "resource_type": _VIEW},
                },
            }
            for address in gone
        ]
        changes = {"add": 0, "change": 0, "remove": len(gone)}
        events.append({"type": "change_summary", "changes": changes})
        return runner.TofuResult("plan", 0, "", "", events=events)

    monkeypatch.setattr(runner, "tofu_plan", tofu_plan)
    monkeypatch.setenv("COLUMNS", "2000")
    return tofu


def _written(tmp_path: Path, contract: Dict[str, Any]) -> str:
    path = tmp_path / "contract.fluid.yaml"  # a .json input is read as a saved plan
    path.write_text(json.dumps(contract), encoding="utf-8")
    return str(path)


def _said(capfd: pytest.CaptureFixture) -> str:
    out, err = capfd.readouterr()
    return " ".join((out + err).split())


_STOPS = {"broken": "CURRENT_ROLE", "governed": "row filters"}


@pytest.mark.parametrize("semantics", sorted(_STOPS))
def test_fluid_apply_stops_before_anything_is_applied(
    semantics: str, held, tmp_path: Path, capfd: pytest.CaptureFixture
) -> None:
    contract = _written(tmp_path, _product(semantics=semantics))

    assert main(["apply", contract, "--yes"]) == 1

    said = _said(capfd)
    assert held["apply"] == 0
    assert "would drop the semantic view GARDEN.CORE.SITES_SEMANTIC_MODEL" in said
    assert "the view and the grants on it would go. Nothing was changed." in said
    assert _STOPS[semantics] in said
    assert "which drops the view" in said
    assert "Traceback" not in said and "Unexpected error" not in said
    assert said.count(f"{_LINE}, as its semantics") == 1


@pytest.mark.parametrize("semantics", sorted(_STOPS))
def test_a_saved_plan_says_the_apply_will_stop_and_the_apply_does(
    semantics: str, held, tmp_path: Path, capfd: pytest.CaptureFixture
) -> None:
    contract = _product(semantics=semantics)
    out = tmp_path / "plan.json"

    record = engine.plan_with_opentofu(_args(tmp_path, contract=contract), _LOG, contract, str(out))

    said = _said(capfd)
    assert "note: the apply will stop: The apply would drop the semantic view" in said
    assert said.count(_LINE) == 1 and held["apply"] == 0

    plan = inject_digests({"contract": copy.deepcopy(contract), TOFU_PLAN_FIELD: record})
    out.write_text(json.dumps(plan), encoding="utf-8")

    assert main(["apply", str(out), "--yes"]) == 1

    said = _said(capfd)
    assert "would drop the semantic view GARDEN.CORE.SITES_SEMANTIC_MODEL" in said
    assert said.count(_LINE) == 1 and held["apply"] == 0


def test_taking_the_semantics_out_drops_the_view_without_a_stop(
    held, tmp_path: Path, capfd: pytest.CaptureFixture
) -> None:
    contract = _written(tmp_path, _product(semantics="removed"))

    assert main(["apply", contract, "--yes"]) == 0

    said = _said(capfd)
    assert held["apply"] == 1
    assert "would drop" not in said and _LINE not in said
