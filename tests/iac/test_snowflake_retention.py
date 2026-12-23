# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``binding.properties.data_retention_time_in_days`` on a Snowflake expose: the Time Travel
retention the module writes on the table it creates, refused when it is no whole number of days
from 0 to 90, or when the module creates no table to set it on."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance
from fluid_build.iac.naming import safe_ident

pytestmark = [pytest.mark.unit, pytest.mark.provider]

FIELD = "exposes[loans].binding.properties.data_retention_time_in_days"
KEY = safe_ident("silver_shelf_loans_SHELF_DB_LENDING_LOANS")


_ABSENT = object()


def _contract(retention: Any = _ABSENT, *, fmt: str = "snowflake_table", **binding: Any) -> Dict:
    location = {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"}
    location.update(binding.pop("location", {}))
    properties: Dict[str, Any] = dict(binding.pop("properties", {}))
    if retention is not _ABSENT:
        properties["data_retention_time_in_days"] = retention
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "binding": {
            "platform": "snowflake",
            "format": fmt,
            "location": location,
            "properties": properties,
            **binding,
        },
        "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
    }
    if fmt == "snowflake_view":
        expose["binding"]["location"] = {
            "database": "SHELF_DB",
            "schema": "LENDING",
            "view": "LOANS_V",
            "query": "SELECT 1 AS LOAN_ID",
        }
    return {"id": "silver.shelf.loans", "name": "Loans", "exposes": [expose]}


def _emit(contract: Dict[str, Any]) -> Dict[str, Any]:
    return get_iac_plugin("snowflake").emit(contract)


def _errors(contract: Dict[str, Any]) -> List[str]:
    errors, _ = validate_governance(contract)
    return errors


@pytest.mark.parametrize("days", [0, 1, 7, 90])
def test_a_declared_retention_is_written_on_the_table(days: int) -> None:
    """Up to a day as the number; more, as the expression that keeps a transient table's own
    retention (``test_snowflake_retention_transient.py``), which ends in the declared days."""
    contract = _contract(days)
    assert _errors(contract) == []
    written = _emit(contract)["snowflake_table"][KEY]["data_retention_time_in_days"]
    if days <= 1:
        assert written == days
    else:
        assert str(written).endswith(f": {days}}}")


def test_without_the_property_the_table_has_no_retention_attribute() -> None:
    contract = _contract()
    assert "data_retention_time_in_days" not in contract["exposes"][0]["binding"]["properties"]
    table = _emit(contract)["snowflake_table"][KEY]
    assert "data_retention_time_in_days" not in table


def test_a_null_value_declares_nothing() -> None:
    contract = _contract(None)
    assert _errors(contract) == []
    assert "data_retention_time_in_days" not in _emit(contract)["snowflake_table"][KEY]


def test_a_changed_retention_is_planned_not_hidden() -> None:
    table = _emit(_contract(7))["snowflake_table"][KEY]
    assert "data_retention_time_in_days" not in table["lifecycle"]["ignore_changes"]


@pytest.mark.parametrize(
    "bad",
    [True, False, 7.5, 7.0, "7", "{{ env.LOAN_DAYS }}", -1, 91, 365, [7], {"days": 7}],
)
def test_a_value_that_is_no_whole_number_of_days_is_refused_at_validate_and_at_emit(
    bad: Any,
) -> None:
    contract = _contract(bad)
    joined = " ".join(_errors(contract))
    assert FIELD in joined, joined
    assert "0 to 90" in joined, joined
    with pytest.raises(UnsupportedBindingError) as caught:
        _emit(contract)
    assert FIELD in str(caught.value)


def test_a_refusal_does_not_show_the_text_a_value_holds() -> None:
    held = "shelf-card-0123456789"
    contract = _contract(held)
    joined = " ".join(_errors(contract))
    assert FIELD in joined and held not in joined, joined
    with pytest.raises(UnsupportedBindingError) as caught:
        _emit(contract)
    shown = str(caught.value) + " ".join(caught.value.remediation)
    assert held not in shown


def test_a_number_out_of_range_is_shown() -> None:
    joined = " ".join(_errors(_contract(120)))
    assert "120" in joined


def test_retention_on_a_view_is_refused() -> None:
    contract = _contract(7, fmt="snowflake_view")
    joined = " ".join(_errors(contract))
    assert FIELD in joined and "view" in joined, joined
    with pytest.raises(UnsupportedBindingError):
        _emit(contract)


_MANAGED = {"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}}


def test_retention_on_an_iceberg_table_in_snowflakes_catalog_is_written_on_it() -> None:
    contract = _contract(3, fmt="iceberg", location={"catalog": "snowflake"}, **_MANAGED)
    assert _errors(contract) == []
    resources = _emit(contract)
    (table,) = resources["snowflake_iceberg_table"].values()
    assert table["data_retention_time_in_days"] == 3
    assert "data_retention_time_in_days" not in table["lifecycle"]["ignore_changes"]


def test_retention_on_an_iceberg_table_the_module_does_not_create_is_refused() -> None:
    contract = _contract(
        3,
        fmt="iceberg",
        location={
            "catalog": "glue",
            "glue_database": "shelf",
            "warehouse": "s3://shelf-archive/lending/",
            "iam_role_arn": "arn:aws:iam::123456789012:role/shelf-snowflake",
        },
    )
    joined = " ".join(_errors(contract))
    assert FIELD in joined and "Iceberg" in joined, joined
    with pytest.raises(UnsupportedBindingError):
        _emit(contract)


def test_the_refusal_of_another_property_names_the_retention_property() -> None:
    contract = _contract(properties={"transient": True})
    joined = " ".join(_errors(contract))
    assert "data_retention_time_in_days" in joined, joined


_REFUSED = (
    "001008 (22023): SQL compilation error:\ninvalid value [7] for parameter "
    "'DATA_RETENTION_TIME_IN_DAYS'"
)


@pytest.mark.parametrize(
    "address",
    [
        "snowflake_table.shelf_loans",
        "snowflake_iceberg_table.shelf_loans",
        "module.shelf.snowflake_table.shelf_loans",
    ],
)
def test_a_refused_retention_gets_the_way_on(address: str) -> None:
    hints = get_iac_plugin("snowflake").apply_failure_hints(address, _REFUSED)
    joined = " ".join(hints)
    assert "7 days" in joined and address in joined
    assert "Enterprise Edition" in joined
    # An Iceberg table is never transient: its hint names the edition alone.
    assert ("transient" in joined) is ("iceberg" not in address)
    assert "data_retention_time_in_days" in joined


@pytest.mark.parametrize(
    ("address", "detail"),
    [
        ("snowflake_table.shelf_loans", "002003 (02000): Object does not exist"),
        ("snowflake_schema.shelf_lending", _REFUSED),
        ("", _REFUSED),
        ("snowflake_table.shelf_loans", "invalid value [7] for parameter 'MAX_DATA_EXTENSION'"),
        ("data.snowflake_table.shelf_loans", _REFUSED),
    ],
)
def test_another_failure_gets_no_retention_hint(address: str, detail: str) -> None:
    assert get_iac_plugin("snowflake").apply_failure_hints(address, detail) == []


def test_keeps_more_than_a_day_reads_only_a_valid_value() -> None:
    from fluid_build.iac.providers.snowflake_retention import keeps_more_than_a_day

    def expose(value: Any) -> Dict[str, Any]:
        return {"binding": {"properties": {"data_retention_time_in_days": value}}}

    assert keeps_more_than_a_day(expose(2)) and keeps_more_than_a_day(expose(90))
    for value in (0, 1, None, True, "7", 7.0, 91):
        assert not keeps_more_than_a_day(expose(value)), value
    assert not keeps_more_than_a_day({"binding": {}}) and not keeps_more_than_a_day({})


_UNSEEN = (
    "003041 (42710): SQL compilation error: Table 'BOOK_LOANS' already exists, but current "
    "role has no privileges on it. If this is unexpected and you cannot resolve this "
    "problem, contact your system admin"
)


def test_a_table_the_apply_role_cannot_see_gets_the_ownership_way_on() -> None:
    from fluid_build.iac.providers.snowflake_retention import ownership_hint

    hint = ownership_hint({"address": "snowflake_table.shelf_loans", "summary": _UNSEEN})
    assert hint is not None
    assert "grant that role to the role fluid apply runs as" in hint
    assert "Until then the whole module stops on it, not only this table." in hint
    assert "The table BOOK_LOANS already exists" in hint
    assert "SHOW TABLES as a role that can see the table" in hint


@pytest.mark.parametrize(
    ("said", "kind"),
    [("Table", "table"), ("View", "view"), ("Schema", "schema"), ("Stream", "object")],
)
def test_the_ownership_way_on_first_asks_whose_the_object_is(said: str, kind: str) -> None:
    """Granting the owner role to the role that applies lets this product change the object,
    so the hint says to make sure it is this product's first, and what to do when it is not."""
    from fluid_build.iac.providers.snowflake_retention import ownership_hint

    text = _UNSEEN.replace("Table 'BOOK_LOANS'", f"{said} 'BOOK_LOANS'")
    hint = ownership_hint({"address": "snowflake_table.shelf_loans", "summary": text})
    assert hint is not None
    first = hint.index("First make sure it is this product's")
    other = hint.index(f"give the contract's {kind} another name")
    grant = hint.index("grant that role to the role fluid apply runs as")
    assert first < other < grant
    assert "adopt" not in hint.lower()


@pytest.mark.parametrize(
    "text",
    [
        "002002 (42710): SQL compilation error: Object 'BOOK_LOANS' already exists.",
        _REFUSED,
        "003001 (42501): SQL access control error: Insufficient privileges to operate on table",
        "",
    ],
)
def test_another_failure_gets_no_ownership_hint(text: str) -> None:
    from fluid_build.iac.providers.snowflake_retention import ownership_hint

    assert ownership_hint({"address": "snowflake_table.x", "summary": "", "detail": text}) is None
    assert ownership_hint({"address": "snowflake_table.x", "summary": text, "detail": ""}) is None
