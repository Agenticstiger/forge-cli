# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A copy of one fact kept in two exposes moves with its original or the plan refuses."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

pytest.importorskip("duckdb")

from fluid_build.distortion import _apply, _keys  # noqa: E402
from tests.distortion import _world  # noqa: E402

pytestmark = pytest.mark.unit

ENV = {_keys.DEFAULT_SECRET_ENV: _world.SECRET}


def _expose(expose_id: str, schema: List[Dict[str, Any]], rules=(), **extra: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": f"./out/{expose_id}.parquet"},
        },
        "policy": {"privacy": {"masking": list(rules)}},
        "contract": {"schema": schema, "invariants": extra.pop("invariants", [])},
    }
    body.update(extra)
    return body


def _world_of(variant: str, member_rules=(), joined_type: str = "DATE") -> Dict[str, Any]:
    loans_schema = [
        {"name": "loan_id", "type": "INTEGER"},
        {"name": "member_id", "type": "INTEGER"},
        {"name": "borrowed_on", "type": "DATE"},
        {"name": "member_joined", "type": "DATE"},
    ]
    members_schema: List[Dict[str, Any]] = [
        {"name": "member_id", "type": "INTEGER"},
        {"name": "member_joined", "type": joined_type},
    ]
    rel: Dict[str, Any] = {
        "name": "member",
        "to": "members",
        "fromColumns": ["member_id"],
        "toColumns": ["member_id"],
        "cardinality": "many_to_one",
    }
    if variant == "shared":
        rel["sharedColumns"] = ["member_joined"]
    elif variant == "attribute":
        loans_schema[3]["sharedAttribute"] = "joined"
        members_schema[1]["sharedAttribute"] = "joined"
    elif variant == "as_of":
        members_schema = [
            {"name": "member_id", "type": "INTEGER"},
            {"name": "valid_from", "type": "DATE"},
            {"name": "valid_to", "type": "DATE"},
        ]
        rel["asOf"] = "borrowed_on"
    loans = _expose("loans", loans_schema, [{"column": "borrowed_on", "strategy": "shift"}])
    loans["semantics"] = {"relationships": [rel]}
    members = _expose("members", members_schema, member_rules)
    if variant == "as_of":
        members["semantics"] = {
            "entities": [{"name": "member", "type": "natural", "expr": "member_id"}],
            "dimensions": [
                {
                    "name": "begins",
                    "type": "time",
                    "expr": "valid_from",
                    "typeParams": {"validityParams": {"isStart": True}},
                },
                {
                    "name": "ends",
                    "type": "time",
                    "expr": "valid_to",
                    "typeParams": {"validityParams": {"isEnd": True}},
                },
            ],
        }
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "exposes": [loans, members],
    }


def _plan(doc: Dict[str, Any], landed: Optional[str] = None):
    return _apply.DistortionPlan.build(doc, environ=ENV, landed=landed)


@pytest.mark.parametrize("variant", ["shared", "attribute"])
def test_a_copied_date_whose_original_does_not_move_refuses(variant):
    with pytest.raises(_apply.DistortionRefused) as raised:
        _plan(_world_of(variant))
    text = str(raised.value)
    assert "members.member_joined" in text and "shift rule" in text and "params.family" in text


@pytest.mark.parametrize("variant", ["shared", "attribute"])
def test_the_same_refusal_holds_when_a_landing_plans_one_expose(variant):
    with pytest.raises(_apply.DistortionRefused, match="members.member_joined"):
        _plan(_world_of(variant), landed="loans")


@pytest.mark.parametrize("variant", ["shared", "attribute"])
def test_both_sides_distorted_in_one_family_is_fine(variant):
    rules = [{"column": "member_joined", "strategy": "shift"}]
    assert _plan(_world_of(variant, rules)) is not None


@pytest.mark.parametrize("variant", ["shared", "attribute"])
def test_a_distorted_copy_tied_across_kinds_refuses(variant):
    doc = _world_of(variant, joined_type="VARCHAR")
    for landed in (None, "loans"):
        with pytest.raises(_apply.DistortionRefused) as raised:
            _plan(doc, landed=landed)
        text = str(raised.value)
        assert "members.member_joined" in text and "another kind" in text


def test_a_shared_attribute_joins_both_sides_into_one_family():
    rules = [{"column": "member_joined", "strategy": "shift"}]
    plan = _plan(_world_of("attribute", rules))
    keys = {plan.targets[("loans", "borrowed_on")].family.key}
    keys.add(plan.targets[("members", "member_joined")].family.key)
    assert len(keys) == 1


def test_an_as_of_tie_to_a_window_that_does_not_move_refuses():
    with pytest.raises(_apply.DistortionRefused, match="members.valid_from"):
        _plan(_world_of("as_of"))


def test_an_as_of_tie_with_the_window_distorted_in_the_family_is_fine():
    rules = [{"column": "valid_from", "strategy": "shift"}]
    assert _plan(_world_of("as_of", rules)) is not None


class TestFamilyLabelFromNamedRules:
    def _family(self, extra_first_date: bool):
        doc = _world_of("plain")
        loans = doc["exposes"][0]
        loans["contract"]["schema"] = [
            c for c in loans["contract"]["schema"] if c["name"] != "member_joined"
        ]
        if extra_first_date:
            loans["contract"]["schema"].append({"name": "a_returned_on", "type": "DATE"})
        plan = _plan(doc)
        return plan.targets[("loans", "borrowed_on")].family

    def test_adding_a_date_that_sorts_first_keeps_the_drawn_offset(self):
        before = self._family(False)
        after = self._family(True)
        assert after.key == before.key and after.label == before.label == "loans.borrowed_on"


@pytest.mark.parametrize("variant", ["shared", "attribute"])
@pytest.mark.parametrize("joined_type", ["TIME", "BOOLEAN", "JSON", "INTERVAL", "BLOB"])
def test_a_distorted_copy_tied_to_a_column_with_no_type_class_refuses(variant, joined_type):
    doc = _world_of(variant, joined_type=joined_type)
    for landed in (None, "loans"):
        with pytest.raises(_apply.DistortionRefused, match="members.member_joined"):
            _plan(doc, landed=landed)


def _scaled_copies(variant: str, own_type: str, other_type: str) -> Dict[str, Any]:
    """``loans.member_joined`` and ``members.member_joined``: one fact, both scaled."""
    doc = _world_of(variant, [{"column": "member_joined", "strategy": "scale"}])
    loans, members = doc["exposes"]
    loans["policy"]["privacy"]["masking"].append({"column": "member_joined", "strategy": "scale"})
    loans["contract"]["schema"][3]["type"] = own_type
    members["contract"]["schema"][1]["type"] = other_type
    return doc


@pytest.mark.parametrize("variant", ["shared", "attribute"])
@pytest.mark.parametrize(
    ("own", "other"),
    [
        ("DECIMAL(10,2)", "DECIMAL(12,4)"),
        ("DECIMAL(10,2)", "INTEGER"),
        ("DOUBLE", "DECIMAL(10,2)"),
        ("FLOAT", "DOUBLE"),
        ("DOUBLE", "FLOAT"),
        ("FLOAT", "FLOAT(53)"),
        ("FLOAT(53)", "FLOAT"),
        ("FLOAT(24)", "FLOAT(25)"),
        ("float(1)", "double precision"),
    ],
)
def test_scaled_copies_declared_with_different_types_refuse(variant, own, other):
    doc = _scaled_copies(variant, own, other)
    for landed in (None, "loans"):
        with pytest.raises(_apply.DistortionRefused) as raised:
            _plan(doc, landed=landed)
        text = str(raised.value)
        assert "member_joined" in text and "declared type" in text


@pytest.mark.parametrize("variant", ["shared", "attribute"])
def test_scaled_copies_declared_with_one_type_are_fine(variant):
    assert _plan(_scaled_copies(variant, "DECIMAL(10,2)", "decimal(10, 2)")) is not None


@pytest.mark.parametrize("variant", ["shared", "attribute"])
@pytest.mark.parametrize(
    ("own", "other"),
    [
        ("DOUBLE", "DOUBLE"),
        ("DOUBLE", "float8"),
        ("DOUBLE", "FLOAT(53)"),
        ("float(25)", "DOUBLE PRECISION"),
        ("FLOAT", "FLOAT(24)"),
        ("FLOAT", "real"),
        ("FLOAT(1)", "float4"),
        ("float(" + "9" * 5000 + ")", "DOUBLE"),  # past int()'s digit limit: still 64 bits
    ],
)
def test_scaled_copies_of_one_float_type_are_fine(variant, own, other):
    assert _plan(_scaled_copies(variant, own, other)) is not None


@pytest.mark.parametrize("variant", ["shared", "attribute"])
def test_scaled_copies_that_round_at_one_scale_are_fine_with_different_precision(variant):
    doc = _scaled_copies(variant, "DECIMAL(10,2)", "DECIMAL(12,2)")
    for landed in (None, "loans"):
        assert _plan(doc, landed=landed) is not None
