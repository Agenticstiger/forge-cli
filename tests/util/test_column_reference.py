# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One reading of ``labels.references``: ``<product id>[.<expose id>].<column>``."""

from __future__ import annotations

import pytest

from fluid_build.util.column_reference import interpretations, split_reference


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("branches.branch_id", ("branches", "branch_id")),
        ("example.branches_v1.branch_id", ("example.branches_v1", "branch_id")),
        ("example.branches_v1.main.branch_id", ("example.branches_v1.main", "branch_id")),
        ("  a.b  ", ("a", "b")),
        ("a", None),
        ("a.", None),
        (".a", None),
        ("   ", None),
        ("", None),
        (None, None),
        (42, None),
    ],
)
def test_the_last_dot_splits_the_column_off(text, expected) -> None:
    assert split_reference(text) == expected


PRODUCTS = {"demo.leases": {"leases", "lease_change"}, "demo": {"leases"}, "other": set()}


def test_a_head_that_is_a_product_has_one_reading() -> None:
    assert interpretations("other", PRODUCTS) == [("other", None)]


def test_a_head_naming_an_expose_of_a_product_reads_as_that_expose() -> None:
    assert interpretations("demo.leases.lease_change", PRODUCTS) == [
        ("demo.leases", "lease_change")
    ]


def test_a_dotted_expose_id_is_read_whole() -> None:
    products = {"demo": {"a.b"}}
    assert interpretations("demo.a.b", products) == [("demo", "a.b")]


def test_a_head_two_products_could_own_has_two_readings_never_one_picked_by_length() -> None:
    readings = interpretations("demo.leases", PRODUCTS)
    assert sorted(readings, key=str) == sorted([("demo.leases", None), ("demo", "leases")], key=str)


def test_a_head_no_product_owns_has_no_reading() -> None:
    assert interpretations("nowhere.thing", PRODUCTS) == []
    assert interpretations("demo.missing", PRODUCTS) == []
    assert interpretations("", PRODUCTS) == []


def test_a_product_is_not_a_prefix_of_one_that_merely_starts_with_its_name() -> None:
    assert interpretations("demolition.x", {"demo": {"x"}}) == []
