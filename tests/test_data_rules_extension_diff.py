# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid diff --baseline`` grades a change of the data rules in the extension of 0.8.0 as it
grades the same change in FLUID 0.7.7, and names the place in the extension."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build.api.changelog import compare_contracts
from fluid_build.cli import main
from tests.data_rules_product import PREVIEW, RULES, old_product

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

Product = Dict[str, Any]
Edit = Callable[[Product], Any]


def _moved(old: Product) -> Product:
    new, left = ext.into_extensions(old)
    assert left == [], left
    return {**new, "fluidVersion": PREVIEW}


def _sales(product: Product) -> Dict[str, Any]:
    return product["exposes"][1]


def _condition(product: Product) -> Dict[str, Any]:
    return _sales(product)["contract"]["dq"]["rules"][0]


def _invariant(product: Product) -> Dict[str, Any]:
    return _sales(product)["contract"]["invariants"][0]


def _life(product: Product) -> Dict[str, Any]:
    return product["exposes"][2]["semantics"]["entities"][0]["lifecycle"]


def _relationship(product: Product) -> Dict[str, Any]:
    return _sales(product)["semantics"]["relationships"][0]


def _column(product: Product) -> Dict[str, Any]:
    return _sales(product)["contract"]["schema"][0]


def _area(product: Product) -> Dict[str, Any]:
    return _sales(product)["contract"]["schema"][2]


def _nothing(product: Product) -> None:
    pass


_ANOTHER = {"id": "tax_known", "type": "condition", "severity": "error", "check": "tax >= 0"}
_MOVES = [
    {"column": "status", "from": "a", "to": "b"},
    {"column": "status", "from": "b", "to": "c"},
]

#: ``(name, what the baseline has, what the new contract changes)`` for each of the six parts.
CHANGES: List[Tuple[str, Edit, Edit]] = [
    ("condition removed", _nothing, lambda p: _sales(p)["contract"]["dq"]["rules"].pop(0)),
    ("condition added", _nothing, lambda p: _sales(p)["contract"]["dq"]["rules"].append(_ANOTHER)),
    (
        "condition stricter",
        lambda p: _condition(p).update(severity="warn"),
        lambda p: _condition(p).update(severity="error"),
    ),
    (
        "condition looser",
        lambda p: _condition(p).update(threshold=1.0, operator=">="),
        lambda p: _condition(p).update(threshold=0.5, severity="warn"),
    ),
    ("invariant removed", _nothing, lambda p: _sales(p)["contract"].pop("invariants")),
    (
        "invariant added",
        _nothing,
        lambda p: _sales(p)["contract"]["invariants"].append({"id": "t", "check": "tax >= 0"}),
    ),
    (
        "invariant stricter",
        lambda p: _invariant(p).update(severity="warning"),
        lambda p: _invariant(p).update(severity="error"),
    ),
    ("invariant looser", _nothing, lambda p: _invariant(p).update(severity="info")),
    (
        "lifecycle removed",
        _nothing,
        lambda p: p["exposes"][2]["semantics"]["entities"][0].pop("lifecycle"),
    ),
    (
        "lifecycle added",
        lambda p: p["exposes"][2]["semantics"]["entities"][0].pop("lifecycle"),
        lambda p: p["exposes"][2]["semantics"]["entities"][0].update(
            lifecycle={"activation": "joined"}
        ),
    ),
    (
        "lifecycle stricter",
        lambda p: _life(p).update(transitions=list(_MOVES)),
        lambda p: _life(p).update(transitions=_MOVES[:1]),
    ),
    (
        "lifecycle looser",
        lambda p: _life(p).update(transitions=_MOVES[:1]),
        lambda p: _life(p).update(transitions=list(_MOVES)),
    ),
    ("minChildren removed", _nothing, lambda p: _relationship(p).pop("minChildren")),
    (
        "minChildren added",
        lambda p: _relationship(p).pop("minChildren"),
        lambda p: _relationship(p).update(minChildren=1),
    ),
    ("minChildren stricter", _nothing, lambda p: _relationship(p).update(minChildren=2)),
    (
        "minChildren looser",
        lambda p: _relationship(p).update(minChildren=2),
        lambda p: _relationship(p).update(minChildren=1),
    ),
    ("identifierFormat removed", _nothing, lambda p: _column(p).pop("identifierFormat")),
    (
        "identifierFormat added",
        lambda p: _column(p).pop("identifierFormat"),
        lambda p: _column(p).update(identifierFormat=[{"mask": "9999"}]),
    ),
    (
        "identifierFormat stricter",
        _nothing,
        lambda p: _column(p).update(identifierFormat=[{"prefixes": ["MKFMT-"], "mask": "999"}]),
    ),
    (
        "identifierFormat looser",
        _nothing,
        lambda p: _column(p).update(identifierFormat=[{"mask": "9999"}]),
    ),
    ("sharedAttribute removed", _nothing, lambda p: _area(p).pop("sharedAttribute")),
    (
        "sharedAttribute added",
        _nothing,
        lambda p: _sales(p)["contract"]["schema"][3].update(sharedAttribute="amount"),
    ),
    ("sharedAttribute changed", _nothing, lambda p: _area(p).update(sharedAttribute="region")),
]


def _pair(setup: Edit, change: Edit) -> Tuple[Product, Product]:
    baseline = old_product()
    setup(baseline)
    new = copy.deepcopy(baseline)
    change(new)
    return baseline, new


def _diff(folder: Path, baseline: Product, new: Product) -> Tuple[int, Dict[str, Any]]:
    folder.mkdir(parents=True, exist_ok=True)
    for name, contract in (("baseline", baseline), ("new", new)):
        (folder / f"{name}.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    argv = ["diff", "--baseline", str(folder / "baseline.fluid.yaml")]
    argv += [str(folder / "new.fluid.yaml"), "--fail-on-breaking", "--out", str(folder / "d.json")]
    code = main(argv)
    return code, json.loads((folder / "d.json").read_text(encoding="utf-8"))


def _grades(report: Dict[str, Any]) -> List[Tuple[str, str]]:
    return sorted(
        (severity, change["kind"])
        for severity in ("breaking", "non_breaking", "info")
        for change in report[severity]
    )


def _paths(report: Dict[str, Any]) -> List[str]:
    return [
        change["path"]
        for severity in ("breaking", "non_breaking", "info")
        for change in report[severity]
    ]


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)


#: The parts a comparison of two 0.7.7 contracts says nothing about.
_NOT_SEEN = ("identifierFormat", "sharedAttribute")


@pytest.mark.parametrize("name, setup, change", CHANGES, ids=[c[0] for c in CHANGES])
def test_the_same_change_has_the_same_grade_in_both_versions(
    tmp_path: Path, name: str, setup: Edit, change: Edit
) -> None:
    baseline, new = _pair(setup, change)
    assert baseline != new, "the change has to change something"

    old_code, old = _diff(tmp_path / "old", baseline, new)
    code, report = _diff(tmp_path / "new", _moved(baseline), _moved(new))

    assert (code, _grades(report)) == (old_code, _grades(old))
    assert bool(_grades(old)) is not name.startswith(_NOT_SEEN), _grades(old)
    # Beside the rule itself, 0.7.7 says that no version tells of a breaking change.
    of_rules = [path for path in _paths(report) if not path.endswith(".version")]
    assert all(f".extensions.{RULES}" in path for path in of_rules), of_rules


@pytest.mark.parametrize(
    "name, place",
    [
        ("condition removed", f"exposes[1].extensions.{RULES}.conditions.total_adds_up"),
        ("condition stricter", f"exposes[1].extensions.{RULES}.conditions.total_adds_up.severity"),
        ("invariant removed", f"exposes[1].extensions.{RULES}.invariants"),
        ("lifecycle removed", f"exposes[2].extensions.{RULES}.lifecycle"),
        ("minChildren looser", f"exposes[1].extensions.{RULES}.minChildren"),
    ],
)
def test_the_finding_names_the_place_in_the_extension(name: str, place: str) -> None:
    (setup, change), *_ = [(s, c) for n, s, c in CHANGES if n == name]
    baseline, new = _pair(setup, change)

    report = compare_contracts(_moved(baseline), _moved(new))

    found = [*report.breaking, *report.non_breaking, *report.info]
    assert place in [c.path for c in found], [c.path for c in found]
    for each in found:
        assert "contract.invariants of" not in each.description
        assert not each.description.startswith("semantics of")


def test_a_core_rule_and_a_semantic_model_of_the_author_keep_their_places() -> None:
    def change(product: Product) -> None:
        del _sales(product)["contract"]["dq"]["rules"][1]
        _sales(product)["semantics"]["name"] = "sales_facts"
        _relationship(product)["minChildren"] = 2

    baseline, new = _pair(_nothing, change)

    report = compare_contracts(_moved(baseline), _moved(new))

    assert [c.path for c in report.breaking] == ["exposes[1].contract.dq.rules.sale_has_id"]
    assert "exposes[1].semantics" in [c.path for c in report.info]


@pytest.mark.parametrize("back", [False, True], ids=["to the extension", "back to 0.7.7"])
def test_a_move_between_the_versions_removes_no_rule(tmp_path: Path, back: bool) -> None:
    pair: Tuple[Product, Product] = (old_product(), _moved(old_product()))
    if back:
        pair = (pair[1], pair[0])

    code, report = _diff(tmp_path, *pair)

    assert code == 0 and report["breaking"] == [], report
    assert not [kind for _severity, kind in _grades(report) if "rule" in kind]
    assert not [
        path
        for path in _paths(report)
        if any(part in path for part in ("invariants", "semantics", "extensions", "schema"))
    ], _paths(report)


def test_contract_tests_compares_the_columns_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its baseline holds no data rule, so a move to the extension passes it."""
    for name, contract in (("old", old_product()), ("new", _moved(old_product()))):
        (tmp_path / f"{name}.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))

    assert main(["contract-tests", "old.fluid.yaml", "--write-baseline", "base.json"]) == 0
    assert main(["contract-tests", "new.fluid.yaml", "--baseline", "base.json"]) == 0
