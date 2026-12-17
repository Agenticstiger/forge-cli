# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` and ``fluid verify`` agree on the tags of an expose's relation.

The emitter sets every tag ``expose_tags`` names on the table or view it creates for the expose,
and ``fluid verify`` reads those tags only where apply created the relation: a table, a view with
a body, and an Iceberg table in Snowflake's own catalog. An Iceberg table in a Glue or REST
catalog is the build's, so neither side tags it.
"""

from __future__ import annotations

from typing import Any, Dict, Set

import pytest

from fluid_build.cli._verify_snowflake_governance import _apply_creates, _attribution_tags
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.naming import safe_ident, tofu_ref
from fluid_build.iac.providers.snowflake_tags import expose_tags, tag_key

pytestmark = [pytest.mark.unit, pytest.mark.provider]

CID = safe_ident("library.loans")
MANAGED = {"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}}
GLUE = {
    "catalog": "glue",
    "iam_role_arn": "arn:aws:iam::123456789012:role/library-reader",
    "account": "123456789012",
}


def _contract(fmt: str, location: Dict[str, Any], **binding: Any) -> Dict[str, Any]:
    return {
        "id": "library.loans",
        "name": "Library loans",
        "metadata": {"owner": {"team": "circulation"}},
        "exposes": [
            {
                "exposeId": "loans",
                "labels": {"zone": "north"},
                "policy": {"classification": "Internal"},
                "binding": {
                    "platform": "snowflake",
                    "format": fmt,
                    "location": {"database": "LIBRARY_DB", "schema": "LENDING", **location},
                    **binding,
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
    }


CASES = {
    "plain table": ("snowflake_table", _contract("snowflake_table", {"table": "LOANS"})),
    "view": (
        "snowflake_view",
        _contract("snowflake_view", {"view": "LOANS", "query": "SELECT 1 AS LOAN_ID"}),
    ),
    "Snowflake-cataloged Iceberg table": (
        "snowflake_iceberg_table",
        _contract("iceberg", {"table": "LOANS"}, **MANAGED),
    ),
}


def _tags_on(resources: Dict[str, Any], rtype: str, names: Set[str]) -> Set[str]:
    """The names, of ``names``, whose tag the emitter sets on the expose's relation."""
    relation = tofu_ref(
        f"{rtype}.{safe_ident(f'{CID}_LIBRARY_DB_LENDING_LOANS')}.fully_qualified_name"
    )
    by_ref = {tofu_ref(f"snowflake_tag.{tag_key(CID, n)}.fully_qualified_name"): n for n in names}
    return {
        by_ref[body["tag_id"]]
        for body in (resources.get("snowflake_tag_association") or {}).values()
        if relation in body["object_identifiers"] and body["tag_id"] in by_ref
    }


@pytest.mark.parametrize("case", sorted(CASES))
def test_apply_sets_every_tag_verify_expects_on_the_relation(case: str) -> None:
    rtype, contract = CASES[case]
    expected = expose_tags(contract, contract["exposes"][0])
    assert "ZONE" in {name.upper() for name in expected}, expected
    resources = get_iac_plugin("snowflake").emit(contract)
    assert _tags_on(resources, rtype, set(expected)) == set(expected)
    assert _apply_creates(contract["exposes"][0]) is True


def test_an_iceberg_table_in_a_glue_catalog_is_tagged_by_neither_side() -> None:
    contract = _contract("iceberg", {"table": "LOANS", **GLUE})
    expose = contract["exposes"][0]
    resources = get_iac_plugin("snowflake").emit(contract)
    assert not resources.get("snowflake_iceberg_table") and not resources.get("snowflake_table")
    names = set(expose_tags(contract, expose))
    for rtype in ("snowflake_table", "snowflake_iceberg_table"):
        assert _tags_on(resources, rtype, names) == set()

    assert _apply_creates(expose) is False

    def no_query(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("verify read a table apply never creates")

    row = _attribution_tags(
        no_query, contract, expose, "LIBRARY_DB", '"LIBRARY_DB"."LENDING"."LOANS"'
    )
    assert row is not None and row["status"] == "skip", row
    assert row["message"] == (
        "fluid apply does not create this Iceberg table (its build creates it through the "
        "catalog-linked database), so it sets no tag on it"
    )


def test_a_view_without_a_body_is_skipped_as_a_view() -> None:
    contract = _contract("snowflake_view", {"view": "LOANS"})
    expose = contract["exposes"][0]
    assert _apply_creates(expose) is False

    def no_query(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("verify read a view apply never creates")

    row = _attribution_tags(
        no_query, contract, expose, "LIBRARY_DB", '"LIBRARY_DB"."LENDING"."LOANS"'
    )
    assert row is not None and row["message"] == (
        "fluid apply does not create this view (its build does), so it sets no tag on it"
    )
