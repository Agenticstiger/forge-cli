# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The shared grant definitions live in one stdlib leaf; the old modules re-export them."""

from __future__ import annotations

import subprocess
import sys

import pytest

from fluid_build.iac import access, principals
from fluid_build.iac.providers import gcp_governance
from fluid_build.providers import _access_grants as leaf


def test_old_modules_export_the_leaf_definitions():
    assert access.GrantScope is leaf.GrantScope
    assert access.parse_grant_scope is leaf.parse_grant_scope
    assert principals.logical_key is leaf.logical_key
    assert gcp_governance.READ_VERBS is leaf.READ_VERBS
    assert {"GrantScope", "parse_grant_scope"} <= set(access.__all__)
    assert "logical_key" in principals.__all__


def test_logical_key_spells_the_prefix_one_way():
    assert leaf.logical_key(" serviceaccount:loader@library.test ") == (
        "serviceAccount:loader@library.test"
    )
    assert leaf.logical_key("Group:Readers@library.test") == "group:Readers@library.test"
    assert leaf.logical_key("readers@library.test") == "readers@library.test"
    assert leaf.logical_key(None) == ""


def test_grant_scope_reads_the_resources_it_can_place():
    assert leaf.parse_grant_scope(()).covers("orders")
    assert leaf.parse_grant_scope(["$.exposes[*]"]).covers("orders")
    one = leaf.parse_grant_scope(["$.exposes[?(@.exposeId=='orders')]"])
    assert one.covers("orders") and not one.covers("returns")
    assert not leaf.parse_grant_scope(["$.exposes[0]"]).covers("orders")


def test_the_leaf_imports_only_the_standard_library():
    code = (
        "import sys; import fluid_build.providers._access_grants; "
        "print('fluid_build.iac' in sys.modules)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_read_grant_scope_reads_resources_as_a_contract_holds_them():
    """Before the schema vets it: absent is every expose, a string is one resource, and
    anything but a list of strings stays one unevaluable resource, never every expose
    and never a string read character by character."""
    one = "$.exposes[?(@.exposeId=='orders')]"
    assert leaf.read_grant_scope(None) == leaf.GrantScope()
    assert leaf.read_grant_scope([]).unevaluable == ("[]",)
    assert not leaf.read_grant_scope([]).covers("orders")
    assert leaf.read_grant_scope([one]) == leaf.parse_grant_scope([one])
    assert leaf.read_grant_scope(one) == leaf.parse_grant_scope([one])
    assert leaf.read_grant_scope("") == leaf.parse_grant_scope([""])
    for raw in ({"exposeId": "orders"}, [one, 5], 5, True, (one,)):
        scope = leaf.read_grant_scope(raw)
        assert scope.unevaluable == (repr(raw),)
        assert not scope.covers("orders")


_ORDERS = "$.exposes[?(@.exposeId=='orders')]"
_GRANTEE = "group:analysts@example.com"


@pytest.mark.parametrize(
    "raw",
    [None, [], [_ORDERS], _ORDERS, "", {}, False, 0, 5, True, [_ORDERS, 5], {"exposeId": "orders"}],
    ids=[
        "absent",
        "empty-list",
        "list",
        "string",
        "blank-string",
        "empty-mapping",
        "false",
        "zero",
        "number",
        "true",
        "non-string-item",
        "mapping",
    ],
)
def test_the_iac_grant_model_reads_resources_as_read_grant_scope_does(raw):
    """One reading of ``resources`` for the emitters, the Lakekeeper compiler and the
    policy compiler. A blank string, an empty mapping or ``false`` used to read as every
    expose there, a number raised, and a string was read character by character."""
    entry = {"principal": "group:x@example.com", "permissions": ["read"], "resources": raw}
    (grant,) = access.normalize_access_grants({"accessPolicy": {"grants": [entry]}})
    assert grant.scope == leaf.read_grant_scope(raw)


def _every_row_readers(raw, expose_id="orders"):
    grant = {"principal": _GRANTEE, "permissions": ["read"], "resources": raw}
    return leaf.every_row_readers(
        {"exposeId": expose_id}, contract={"accessPolicy": {"grants": [grant]}}
    )


@pytest.mark.parametrize("raw", ["", {}, False, 0], ids=["blank", "mapping", "false", "zero"])
def test_a_resources_value_that_is_not_a_list_makes_no_every_row_reader(raw):
    """The gateway serves every row only to a grant whose scope covers the expose; a scope
    it cannot read covers none, so the row filters still apply."""
    assert _every_row_readers(raw) == frozenset()


def test_a_scope_written_as_one_string_makes_an_every_row_reader_of_that_expose_only():
    assert _every_row_readers(_ORDERS) == frozenset({_GRANTEE})
    assert _every_row_readers(_ORDERS, expose_id="returns") == frozenset()
