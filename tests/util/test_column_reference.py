# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One reading of ``labels.references``: ``<product id>[.<expose id>].<column>``."""

from __future__ import annotations

import pytest

from fluid_build.util.column_reference import (
    REFERENCE_ALLOWLIST_ENV,
    ReferenceScope,
    interpretations,
    reference_refusal,
    split_reference,
)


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


# ── the products a contract's reference rules may read ─────────────────────


def test_the_scope_is_the_contract_its_consumes_and_the_operators_list() -> None:
    contract = {
        "id": " library.loans ",
        "consumes": [
            {"productId": "library.branches", "exposeId": "branches"},
            {"productId": "library.members"},
            {"exposeId": "no-product"},
            "not-a-mapping",
            {"productId": ""},
        ],
    }
    environ = {REFERENCE_ALLOWLIST_ENV: " library.codes ,, library.codes ,"}
    scope = ReferenceScope.of(contract, environ)
    assert scope.own == "library.loans"
    assert scope.consumed == ("library.branches", "library.members")
    assert scope.operator == ("library.codes",)
    for product in ("library.loans", "library.branches", "library.members", "library.codes"):
        assert scope.allows(product)
        assert scope.refusal(product) is None
    assert not scope.allows("library")
    assert not scope.allows("library.branches.branches")
    assert not scope.allows("")


@pytest.mark.parametrize("contract", [None, [], {"id": 3, "consumes": "library.branches"}])
def test_a_malformed_contract_scopes_to_nothing(contract) -> None:
    scope = ReferenceScope.of(contract, {})
    assert (scope.own, scope.consumed, scope.operator) == ("", (), ())
    assert not scope.allows("library.branches")
    assert not scope.may_name("library.branches")


def test_an_unset_allow_list_adds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(REFERENCE_ALLOWLIST_ENV, raising=False)
    assert ReferenceScope.of({"id": "library.loans"}).operator == ()


def test_may_name_is_a_whole_product_id_or_one_and_a_dot() -> None:
    scope = ReferenceScope("library.loans", ("library.branches",))
    assert scope.may_name("library.branches")
    assert scope.may_name("library.branches.main")
    assert scope.may_name("library.loans.loans")
    assert not scope.may_name("library.branchesx")
    assert not scope.may_name("library")


def test_a_refusal_names_the_product_and_the_fix() -> None:
    assert ReferenceScope("library.loans").refusal("hr.salaries") == (
        "hr.salaries is not this product and consumes[] does not list it (list it in "
        f"consumes[], or, as the operator, in {REFERENCE_ALLOWLIST_ENV})"
    )


def test_no_scope_refuses_every_product() -> None:
    assert "no contract to scope" in str(reference_refusal(None, "library.loans"))
    assert reference_refusal(ReferenceScope("library.loans"), "library.loans") is None


def test_the_allow_list_is_a_name_project_files_cannot_set() -> None:
    from fluid_build.credentials.protected_env import is_protected_env_key

    assert is_protected_env_key(REFERENCE_ALLOWLIST_ENV)
