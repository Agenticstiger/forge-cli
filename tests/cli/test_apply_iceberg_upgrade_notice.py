# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A plain Snowflake table that the contract now declares Iceberg is dropped by the plan:
`fluid plan --tofu` and `fluid apply` say so before the data-loss gate stops the run, and the
apply refuses the plan under `--allow-data-loss` too, because one apply cannot replace a table
by an Iceberg table of the same name."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.naming import safe_ident

pytestmark = [pytest.mark.unit, pytest.mark.provider]

KEY = safe_ident("gym_bookings_GYM_DB_CLASSES_BOOKINGS")
QUOTED = '"GYM_DB"."CLASSES"."BOOKINGS"'


def _contract(fmt: str = "iceberg") -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "platform": "snowflake",
        "format": fmt,
        "location": {"database": "GYM_DB", "schema": "CLASSES", "table": "BOOKINGS"},
    }
    if fmt == "iceberg":
        binding["icebergConfig"] = {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}
    return {
        "id": "gym.bookings",
        "name": "Bookings",
        "exposes": [
            {
                "exposeId": "bookings",
                "binding": binding,
                "contract": {"schema": [{"name": "BOOKING_ID", "type": "integer"}]},
            }
        ],
    }


def _notices(contract: Dict[str, Any], removals: List[Any]) -> List[str]:
    return list(get_iac_plugin("snowflake").removal_notices(contract, removals))


def test_a_replaced_plain_table_gets_one_line_with_the_way_forward() -> None:
    (line,) = _notices(_contract(), [(f"snowflake_table.{KEY}", "snowflake_table")])
    assert line.startswith(f"{QUOTED} is a plain table and the contract now declares it Iceberg.")
    assert "copy its rows" in line and f"DROP TABLE {QUOTED}" in line
    assert "--allow-data-loss" not in line


def _destroyed(*pairs: Any) -> List[Dict[str, Any]]:
    return [{"address": address, "type": kind, "before": {}} for address, kind in pairs]


def test_the_apply_refuses_to_replace_a_plain_table_by_an_iceberg_table() -> None:
    plugin = get_iac_plugin("snowflake")
    with pytest.raises(UnsupportedBindingError) as caught:
        plugin.prepare_destroys(
            _contract(), _destroyed((f"snowflake_table.{KEY}", "snowflake_table"))
        )
    assert caught.value.kind == "snowflake-iceberg-replacement"
    assert str(caught.value).startswith(f"{QUOTED}: a plain table the contract now declares")
    assert f"(DROP TABLE {QUOTED})" in " ".join(caught.value.remediation)


def test_a_dry_run_prints_the_refusal_and_raises_nothing() -> None:
    said: List[str] = []
    get_iac_plugin("snowflake").prepare_destroys(
        _contract(),
        _destroyed((f"snowflake_table.{KEY}", "snowflake_table")),
        say=said.append,
        dry_run=True,
    )
    assert len(said) == 1 and QUOTED in said[0]


def test_other_destroys_are_left_to_the_apply() -> None:
    plugin = get_iac_plugin("snowflake")
    plugin.prepare_destroys(_contract(), [])
    plugin.prepare_destroys(_contract(), _destroyed(("snowflake_view.other", "snowflake_view")))
    plugin.prepare_destroys(
        _contract("snowflake_table"), _destroyed((f"snowflake_table.{KEY}", "snowflake_table"))
    )


def test_nothing_is_said_when_no_table_is_replaced() -> None:
    assert _notices(_contract(), []) == []
    assert _notices(_contract(), [("snowflake_view.other", "snowflake_view")]) == []


def test_a_removed_plain_table_that_stays_plain_is_not_an_upgrade() -> None:
    contract = _contract("snowflake_table")
    assert _notices(contract, [(f"snowflake_table.{KEY}", "snowflake_table")]) == []


def test_a_removal_of_another_table_is_not_named() -> None:
    assert _notices(_contract(), [("snowflake_table.some_other_key", "snowflake_table")]) == []


def test_the_engine_prints_each_line_as_a_note(monkeypatch: pytest.MonkeyPatch) -> None:
    printed: List[str] = []
    monkeypatch.setattr(engine, "cprint_literal", printed.append)
    plugin = SimpleNamespace(removal_notices=lambda contract, removals: ["a table is dropped"])
    engine._report_removal_notices(plugin, {}, [("a", "b")], logging.getLogger("t"))
    assert printed == ["  note: a table is dropped"]


def test_a_failing_hook_never_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(contract: Any, removals: Any) -> List[str]:
        raise RuntimeError("no")

    engine._report_removal_notices(
        SimpleNamespace(removal_notices=boom), {}, [], logging.getLogger("t")
    )
    engine._report_removal_notices(SimpleNamespace(), {}, [], logging.getLogger("t"))


@pytest.mark.parametrize("enforce", [True, False])
def test_the_review_prints_the_notice_before_the_data_loss_gate(
    monkeypatch: pytest.MonkeyPatch, enforce: bool
) -> None:
    order: List[str] = []
    monkeypatch.setattr(engine, "cprint_literal", lambda text: order.append(text))
    monkeypatch.setattr(engine, "cprint", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_shown_for_review", lambda *a, **k: {})
    monkeypatch.setattr(engine, "_in_place_changes", lambda *a, **k: [])
    monkeypatch.setattr(engine, "_report_suppressed_drift", lambda *a, **k: None)
    monkeypatch.setattr(engine._table_hold, "review", lambda *a, **k: [])
    monkeypatch.setattr(engine, "_planned_destroys", lambda *a, **k: [])

    def gate(*a: Any, **k: Any) -> None:
        order.append("GATE")
        raise SystemExit(2)

    monkeypatch.setattr(engine, "_enforce_data_loss_gate", gate)
    eng = SimpleNamespace(
        plugin=get_iac_plugin("snowflake"),
        contract=_contract(),
        provider="snowflake",
        workdir=".",
        env={},
        module=None,
        target=SimpleNamespace(place=None),
    )
    changes = {"add": 1, "change": 0, "remove": 1}
    removals = [(f"snowflake_table.{KEY}", "snowflake_table")]
    args = SimpleNamespace(allow_data_loss=False)
    try:
        engine._review_plan(
            eng, args, logging.getLogger("t"), changes, removals, enforce=enforce, shown={}
        )
    except SystemExit:
        pass
    notes = [o for o in order if QUOTED in o]
    assert len(notes) == 1 and notes[0].startswith("  note: ")
    if enforce:
        assert order.index("GATE") > order.index(notes[0])


def _external(catalog: str = "glue") -> Dict[str, Any]:
    contract = _contract()
    binding = contract["exposes"][0]["binding"]
    binding["location"]["catalog"] = catalog
    binding.pop("icebergConfig", None)
    return contract


def test_a_removed_plain_table_in_a_glue_catalog_is_named_with_the_way_forward() -> None:
    (line,) = _notices(_external(), [(f"snowflake_table.{KEY}", "snowflake_table")])
    assert line.startswith(f"{QUOTED} is a plain table an earlier release made")
    assert "glue catalog" in line and "plain table an earlier release made" in line
    assert "no longer creates it" in line and "catalog-linked database" in line
    assert "copy its rows" in line.lower() and "--allow-data-loss" in line
    assert "DROP TABLE" not in line


def test_a_removed_plain_table_in_a_rest_catalog_names_the_kind() -> None:
    (line,) = _notices(_external("lakekeeper"), [(f"snowflake_table.{KEY}", "snowflake_table")])
    assert QUOTED in line and "Glue" not in line


def test_the_external_catalog_notice_needs_a_removed_plain_table() -> None:
    assert _notices(_external(), []) == []
    assert _notices(_external(), [("snowflake_table.some_other_key", "snowflake_table")]) == []
    assert _notices(_external(), [(f"snowflake_view.{KEY}", "snowflake_view")]) == []


def test_the_apply_does_not_refuse_the_external_catalog_case() -> None:
    # No table of the same name is created, so the plain one can go under --allow-data-loss.
    get_iac_plugin("snowflake").prepare_destroys(
        _external(), _destroyed((f"snowflake_table.{KEY}", "snowflake_table"))
    )


def _renamed(database: str, schema: str, table: str, fmt: str = "iceberg") -> Dict[str, Any]:
    contract = _contract(fmt)
    contract["exposes"][0]["binding"]["location"] = {
        "database": database,
        "schema": schema,
        "table": table,
    }
    return contract


def test_a_lower_case_name_is_written_quoted_as_the_module_creates_it() -> None:
    contract = _renamed("library_db", "lending", "book_loans")
    key = safe_ident("gym_bookings_library_db_lending_book_loans")
    removals = [(f"snowflake_table.{key}", "snowflake_table")]
    (line,) = _notices(contract, removals)
    assert line.startswith('"library_db"."lending"."book_loans" is a plain table')
    assert 'DROP TABLE "library_db"."lending"."book_loans")' in line
    with pytest.raises(UnsupportedBindingError) as caught:
        get_iac_plugin("snowflake").prepare_destroys(contract, _destroyed(*removals))
    assert str(caught.value).startswith('"library_db"."lending"."book_loans": a plain table')
    assert 'DROP TABLE "library_db"."lending"."book_loans")' in " ".join(caught.value.remediation)


def test_an_embedded_double_quote_is_doubled() -> None:
    contract = _renamed("GYM_DB", "CLASSES", 'BOOK"INGS')
    key = safe_ident('gym_bookings_GYM_DB_CLASSES_BOOK"INGS')
    (line,) = _notices(contract, [(f"snowflake_table.{key}", "snowflake_table")])
    assert line.startswith('"GYM_DB"."CLASSES"."BOOK""INGS" is a plain table')
    assert 'DROP TABLE "GYM_DB"."CLASSES"."BOOK""INGS")' in line


def test_the_refusal_names_each_table_of_a_plan_that_replaces_several() -> None:
    contract = _contract()
    second = {**contract["exposes"][0], "exposeId": "passes"}
    second["binding"] = {
        **second["binding"],
        "location": {"database": "GYM_DB", "schema": "CLASSES", "table": "PASSES"},
    }
    contract["exposes"].append(second)
    other = safe_ident("gym_bookings_GYM_DB_CLASSES_PASSES")
    destroyed = _destroyed(
        (f"snowflake_table.{KEY}", "snowflake_table"),
        (f"snowflake_table.{other}", "snowflake_table"),
    )
    with pytest.raises(UnsupportedBindingError) as caught:
        get_iac_plugin("snowflake").prepare_destroys(contract, destroyed)
    text = str(caught.value) + " ".join(caught.value.remediation)
    assert QUOTED in text and '"GYM_DB"."CLASSES"."PASSES"' in text
    assert f"DROP TABLE {QUOTED}" in text and 'DROP TABLE "GYM_DB"."CLASSES"."PASSES"' in text


def test_a_plain_table_of_another_name_in_state_is_not_refused() -> None:
    # "BOOKINGS-V1" and "BOOKINGS_V1" fold to one resource key, but they are two tables.
    contract = _contract()
    contract["exposes"][0]["binding"]["location"]["table"] = "BOOKINGS_V1"
    key = safe_ident("gym_bookings_GYM_DB_CLASSES_BOOKINGS_V1")
    held = {"database": "GYM_DB", "schema": "CLASSES", "name": "BOOKINGS-V1"}
    destroyed = [{"address": f"snowflake_table.{key}", "type": "snowflake_table", "before": held}]
    get_iac_plugin("snowflake").prepare_destroys(contract, destroyed)
    held["name"] = "BOOKINGS_V1"
    with pytest.raises(UnsupportedBindingError) as caught:
        get_iac_plugin("snowflake").prepare_destroys(contract, destroyed)
    assert '"GYM_DB"."CLASSES"."BOOKINGS_V1"' in str(caught.value)
