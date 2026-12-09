# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Entities of the exact match: the unit's rows with the rows that reach them."""

from __future__ import annotations

import pytest

from fluid_build.profiler.audit import entities

pytestmark = pytest.mark.unit


def _contract(*exposes):
    return {"exposes": [dict(each) for each in exposes]}


def _rel(to, source, target):
    return {
        "name": f"to_{to}",
        "to": to,
        "fromColumns": source,
        "toColumns": target,
        "cardinality": "many_to_one",
    }


def test_plan_links_takes_the_shortest_chain_and_skips_a_malformed_relationship():
    contract = _contract(
        {"exposeId": "a"},
        {"exposeId": "b", "relationships": [_rel("a", ["x"], ["id"])]},
        {"exposeId": "c", "relationships": [_rel("b", ["y"], ["bid"]), _rel("a", ["z"], ["id"])]},
        {"exposeId": "d", "relationships": [_rel("a", ["p", "q"], ["id"])]},
        {"exposeId": "e", "relationships": [_rel("elsewhere", ["x"], ["id"])]},
    )
    links = entities.plan_links(contract, "a")
    assert set(links) == {"b", "c"}
    assert links["c"].parent == "a"


def test_join_key_reads_two_spellings_of_a_number_as_one_and_a_missing_value_as_none():
    assert entities.join_key(1) == entities.join_key("1.0") == entities.join_key(1.0)
    assert entities.join_key(None) is None
    assert entities.join_key("a") != entities.join_key("b")


def test_join_key_keeps_identifiers_that_are_not_plain_numbers_apart():
    # zip codes and account numbers: leading zeros and spaces make two keys, not one
    assert entities.join_key("007") != entities.join_key("7")
    assert entities.join_key(" 7 ") != entities.join_key("7")
    assert entities.join_key("+7") != entities.join_key("7")
    assert entities.join_key("7") == entities.join_key(7) == entities.join_key("7.0")
    assert entities.join_key("-3") == entities.join_key(-3)


def _table(rows, **join):
    return entities.Table([tuple(each) for each in rows], join)


def test_an_orphan_row_and_a_null_key_belong_to_no_entity():
    plan = entities.Plan("u", None, {"c": entities.Link("c", "u", ("fk",), ("id",))})
    tables = {
        "u": _table([("a",), ("b",)], id=["1", "2"]),
        "c": _table([("x",), ("y",), ("z",)], fk=["1", "9", None]),
    }
    got = entities.fingerprints(plan, tables)
    assert got[0] == ((("a",),), (("x",),))
    assert got[1] == ((("b",),), ())
