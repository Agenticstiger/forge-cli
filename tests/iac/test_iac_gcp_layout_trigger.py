# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which live BigQuery tables a plan replaces only for a lost record, read from the plan.

``gcp_layout_trigger`` and what ``cli/_apply_table_layout`` makes of it, on plans written here.
What the provider and the real ``tofu`` plan: ``test_iac_gcp_layout_after_lost_state.py``.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict, List

import pytest

from fluid_build._contract_loader import CLIError
from fluid_build.cli import _apply_table_layout as table_layout
from fluid_build.iac import build_module, get_iac_plugin
from fluid_build.iac.providers import gcp_layout_trigger
from fluid_build.iac.providers.gcp_layout_trigger import known_layouts, replaced_layouts

pytestmark = [pytest.mark.unit, pytest.mark.gcp]

LABELS = {
    "managed_by": "fluid",
    "fluid_product_id": "garden_orders",
    "fluid_product_hash": "c3b0c4eb408f",
    "fluid_contract": "garden_orders",
    "fluid_env": "prod",
}
MARKER = "terraform_data.garden_orders_decimal_parameters"
FIELDS = [
    {"name": "id", "type": "STRING", "mode": "REQUIRED"},
    {"name": "day", "type": "DATE", "mode": "NULLABLE"},
    {"name": "amount", "type": "NUMERIC", "mode": "NULLABLE", "precision": "18", "scale": "4"},
]


def _address(name: str) -> str:
    return f"google_bigquery_table.garden_orders_{name}"


def _own(name: str) -> str:
    return f"terraform_data.garden_orders_{name}_partitioning"


def _values(name: str, **over: Any) -> Dict[str, Any]:
    return {
        "project": "garden",
        "dataset_id": "sales",
        "table_id": name,
        "effective_labels": dict(LABELS),
        "time_partitioning": [{"type": "DAY", "field": "day", "expiration_ms": 0}],
        "range_partitioning": [],
        "schema": json.dumps(FIELDS),
        **over,
    }


def _table(name: str = "orders", *, live: Any = None, declared: Any = None, **change: Any) -> Any:
    before, after = _values(name, **(live or {})), _values(name, **(declared or {}))
    after["time_partitioning"] = (declared or {}).get(
        "time_partitioning", [{"type": "DAY", "field": "day", "require_partition_filter": None}]
    )
    return {
        "address": _address(name),
        "mode": "managed",
        "type": "google_bigquery_table",
        "action_reason": change.pop("reason", "replace_by_triggers"),
        "change": {
            "actions": change.pop("actions", ["delete", "create"]),
            "before": before,
            "after": after,
            **change,
        },
    }


def _data(address: str, actions: Any = ("create",), before: Any = None) -> Dict[str, Any]:
    value = {"decimals": "parameterised"} if address == MARKER else {"type": "DAY", "field": "day"}
    return {
        "address": address,
        "mode": "managed",
        "type": "terraform_data",
        "change": {"actions": list(actions), "before": before, "after": {"input": value}},
    }


def _plan(*changes: Dict[str, Any], triggers: Any = None) -> Dict[str, Any]:
    names = [c["address"].split("garden_orders_")[1] for c in changes]
    listed = [_data(MARKER), *(_data(_own(n)) for n in names)] if triggers is None else triggers
    return {"resource_changes": [*changes, *listed]}


def test_a_table_as_declared_is_known_with_both_triggers():
    (found,) = known_layouts(_plan(_table()), {}).values()
    assert (found.address, found.table) == (_address("orders"), "garden.sales.orders")
    assert found.triggers == (_own("orders"), MARKER)
    assert found.keys == (("day", "DAY"),) and found.sizes == (("amount", "NUMERIC(18, 4)"),)


def test_only_what_the_plan_creates_is_taken_out():
    held = _data(MARKER, ["no-op"], {"input": {}})
    (found,) = known_layouts(_plan(_table(), triggers=[held, _data(_own("orders"))]), {}).values()
    assert found.triggers == (_own("orders"),) and found.what == "partitioning"
    held = _data(_own("orders"), ["no-op"], {"input": {}})
    (found,) = known_layouts(_plan(_table(), triggers=[held, _data(MARKER)]), {}).values()
    assert found.triggers == (MARKER,) and found.what == "decimal precision"


def _fields(index: int, **over: Any) -> Dict[str, Any]:
    fields = copy.deepcopy(FIELDS)
    fields[index].update(over)
    return {"schema": json.dumps([{k: v for k, v in f.items() if v is not None} for f in fields])}


def _expires(days: int) -> Dict[str, Any]:
    block = {"type": "DAY", "field": "day", "expiration_ms": days * 86_400_000}
    return {"time_partitioning": [block]}


@pytest.mark.parametrize(
    "table, triggers",
    [
        (_table(replace_paths=[["schema"]]), None),
        (_table(live={"time_partitioning": []}), None),
        (_table(live={"time_partitioning": [{"type": "HOUR", "field": "day"}]}), None),
        (_table(live={"time_partitioning": [{"type": "DAY", "field": "due"}]}), None),
        (_table(live={"time_partitioning": "?"}), None),
        (_table(live=_expires(90), declared=_expires(30)), None),
        (_table(declared=_expires(30)), None),
        (_table(live={"view": [{"query": "SELECT 1"}]}), None),
        (_table(live={"materialized_view": [{"query": "SELECT 1"}]}), None),
        (_table(live={"external_data_configuration": [{"autodetect": True}]}), None),
        (_table(live={"schema": json.dumps([*FIELDS, {"name": "extra", "type": "STRING"}])}), None),
        (_table(live={"schema": json.dumps(FIELDS[:2])}), None),
        (_table(live=_fields(1, mode="REQUIRED")), None),
        (_table(live=_fields(1, mode="REPEATED")), None),
        (_table(live=_fields(2, precision="20")), None),
        (_table(live={"time_partitioning": [], "range_partitioning": [{"field": "id"}]}), None),
        (_table(live=_fields(2, precision=None, scale=None)), None),
        (_table(live=_fields(2, scale="2")), None),
        (_table(live=_fields(0, mode="NULLABLE")), None),
        (_table(live=_fields(1, type="TIMESTAMP")), None),
        (_table(live={"schema": "["}), None),
        (_table(live={"schema": None}), None),
        (_table(declared={"schema": None}), None),
        (_table(live={"project": "another"}), None),
        (_table(live={"dataset_id": "another"}), None),
        (_table(declared={"table_id": None}), None),
        (_table(live={"effective_labels": None}), None),
        (_table(live={"effective_labels": {**LABELS, "managed_by": "hand"}}), None),
        (_table(live={"effective_labels": {**LABELS, "fluid_product_id": "other"}}), None),
        (_table(live={"effective_labels": {**LABELS, "fluid_product_hash": "0"}}), None),
        (_table(live={"effective_labels": {"managed_by": "fluid"}}), None),
        (_table(), []),
        (_table(), [_data(_own("orders"))]),
        (_table(), [_data(_own("orders"), ["update"], {"input": {}}), _data(MARKER)]),
        (_table(), [_data(_own("orders")), _data(MARKER, ["update"], {"input": {}})]),
        (_table(), [_data(_own("orders"), ["delete", "create"], {"input": {}}), _data(MARKER)]),
    ],
)
def test_a_table_of_which_one_condition_is_not_seen_stays_replaced(table, triggers):
    plan = _plan(table, triggers=triggers)
    assert known_layouts(plan, {}) == {}
    (entry,) = replaced_layouts(plan, {})
    assert "deletes BigQuery table" in entry.why and " and makes it again: " in entry.why


def test_without_an_old_spelling_only_the_products_labels_count(monkeypatch):
    """The registry drops the old spellings in a later release."""
    old = _table(
        live={"effective_labels": {k: LABELS[k] for k in ("managed_by", "fluid_contract")}}
    )
    assert known_layouts(_plan(old), {})
    monkeypatch.setattr(gcp_layout_trigger, "_OLD_PRODUCT", ())
    assert known_layouts(_plan(old), {}) == {}
    assert known_layouts(_plan(_table()), {})


def test_a_replacement_no_trigger_asked_for_is_not_ours():
    plan = _plan(_table(reason="replace_because_cannot_update"))
    assert known_layouts(plan, {}) == {} and replaced_layouts(plan, {}) == []


@pytest.mark.parametrize(
    "live",
    [
        {"effective_labels": {**LABELS, "fluid_env": "dev", "team": "sales"}},
        {"effective_labels": {k: LABELS[k] for k in ("managed_by", "fluid_contract")}},
        _expires(30),
        {"schema": json.dumps([{**f, "description": "by hand", "policyTags": {}} for f in FIELDS])},
    ],
    ids=["environment and other labels", "an earlier label", "an expiry less", "descriptions"],
)
def test_what_may_differ(live):
    """After a dbt build a table has the three product labels alone, for example."""
    three = {k: LABELS[k] for k in ("managed_by", "fluid_product_id", "fluid_product_hash")}
    assert known_layouts(_plan(_table(live={"effective_labels": three})), {})
    assert known_layouts(_plan(_table(live=live)), {})
    assert known_layouts(_plan(_table(live=_expires(30), declared=_expires(90))), {}), "longer"


def _said(table: Any, tables: Any = None) -> Any:
    (entry,) = replaced_layouts(_plan(table), tables or {})
    return entry.why.partition("makes it again: ")[2], entry.keep, entry.record


@pytest.mark.parametrize(
    "table, why, keep",
    [
        (
            _table(live={"schema": json.dumps([*FIELDS, {"name": "extra", "type": "STRING"}])}),
            "the contract does not name its column extra",
            "declare extra",
        ),
        (
            _table(live={"schema": json.dumps(FIELDS[:2])}),
            "it has no column amount",
            "take amount out of the contract for this apply, and add it afterwards",
        ),
        (
            _table(live=_fields(1, mode="REPEATED")),
            "column day is REPEATED, and the contract declares it NULLABLE",
            "declare day as the table has it",
        ),
        (
            _table(live=_expires(90), declared=_expires(30)),
            "its partitions expire after 90 days, and the contract lets them expire after 30 days, "
            "which deletes the older ones at once",
            "declare the retention that the table has",
        ),
        (
            _table(live={"time_partitioning": [{"type": "MONTH", "field": "day"}]}),
            "it is partitioned by MONTH on day, and the contract declares it partitioned by DAY on "
            "day",
            "",
        ),
        (
            _table(replace_paths=[["schema"]]),
            "the provider cannot change its schema to what the contract declares",
            "",
        ),
        (
            _table(live={"time_partitioning": [{"type": "HOUR"}], **_fields(0, mode="NULLABLE")}),
            "it is partitioned by HOUR of ingestion, and the contract declares it partitioned by "
            "DAY on day, and column id is NULLABLE, and the contract declares it REQUIRED",
            "",
        ),
    ],
)
def test_the_gate_names_each_difference_and_only_a_way_that_works(table, why, keep):
    assert _said(table) == (why, keep, "")


def test_the_flag_is_not_offered_where_the_provider_refuses_to_delete():
    """After an import the state has the provider's ``deletion_protection``."""
    held = _table(live={**_fields(0, mode="NULLABLE"), "deletion_protection": True})
    free = _table("refunds", live=_fields(0, mode="NULLABLE"))
    _why, ways = table_layout.explain(replaced_layouts(_plan(held), {}), "tofu -chdir=x")
    assert "bq rm -t garden:sales.orders" in ways[-1] and "does not do it" in ways[-1]
    assert "or fluid plan --tofu for a saved plan" in ways[-1]
    _why, ways = table_layout.explain(replaced_layouts(_plan(held, free), {}), "tofu -chdir=x")
    assert "Once the others are settled, --allow-data-loss deletes garden.sales.refunds" in ways[-1]


@pytest.mark.parametrize("live", [{}, _fields(0, mode="NULLABLE")], ids=["equal", "a column"])
@pytest.mark.parametrize("protected", [True, False])
def test_another_products_table_is_named_so_first_and_no_way_deletes_it(live, protected):
    foreign = {**LABELS, "fluid_product_id": "other"}
    table = _table(live={**live, "effective_labels": foreign, "deletion_protection": protected})
    why, keep, record = _said(table)
    assert why.startswith("its labels name another product") and record == ""
    _why, ways = table_layout.explain(replaced_layouts(_plan(table), {}), "tofu -chdir=x")
    assert ways == ["To keep garden.sales.orders, name another table in the contract"]


def test_the_record_by_hand_is_offered_where_no_other_product_is_named():
    for labels, said in (
        ({"team": "sales"}, "its labels name no product"),
        ({**LABELS, "managed_by": "hand"}, "its labels do not say that forge manages it"),
    ):
        why, keep, record = _said(_table(live={"effective_labels": labels}))
        assert said in why and MARKER in record and keep == ""


def _with(fields: List[Dict[str, Any]], **over: Any) -> Dict[str, Any]:
    return {"schema": json.dumps(fields), **over}


DUE = {"name": "due", "type": "DATE", "mode": "NULLABLE"}
FEE = {"name": "fee", "type": "RECORD", "mode": "NULLABLE", "fields": [DUE]}
MONTHLY = {"time_partitioning": [{"type": "DAY", "expiration_ms": 30 * 86_400_000}]}


@pytest.mark.parametrize(
    "live, declared, way, followed",
    [
        (_with([*FIELDS, DUE]), {}, "declare due", _with([*FIELDS, DUE])),
        ({}, _with([*FIELDS, DUE]), "take due out of the contract", {}),
        (
            {},
            _with([*FIELDS, {**DUE, "mode": "REQUIRED"}]),
            "take due out of the contract for this apply, and add it afterwards without "
            "required: true",
            {},
        ),
        (_fields(0, mode="NULLABLE"), {}, "id without required: true", _fields(0, mode="NULLABLE")),
        (_fields(1, mode="REQUIRED"), {}, "day with required: true", _fields(1, mode="REQUIRED")),
        ({}, _fields(1, mode="REPEATED"), "declare day as the table has it", {}),
        ({}, _fields(0, mode="REPEATED"), "declare id as the table has it", {}),
        (_fields(1, name="Day"), {}, "declare Day", _fields(1, name="Day")),
        (_with([*FIELDS, {**DUE, "name": "fee"}]), _with([*FIELDS, FEE]), "fee as the table", None),
        (_with([*FIELDS, FEE]), {}, "declare fee", _with([*FIELDS, FEE])),
        (_fields(2, scale="2"), {}, "amount as the table has it", _fields(2, scale="2")),
        (_expires(90), _expires(30), "declare the retention that the table has", _expires(90)),
        ({}, _expires(30), "take the retention out of the contract", {}),
        (MONTHLY, {}, "out of its binding, and declare a retention of 30 days", MONTHLY),
    ],
)
def test_the_way_the_gate_names_keeps_the_table(live, declared, way, followed):
    """One way for one difference, and with the contract changed as it says the table is kept."""
    why, keep, _record = _said(_table(live=live, declared=declared))
    assert way in keep and ", and " not in why.replace(", and the contract", "")
    followed = live if followed is None else followed
    assert known_layouts(_plan(_table(live=live, declared=followed)), {})


def test_no_way_is_named_where_no_contract_has_that_table():
    """Partitioned by ingestion time without an expiry, or not by day."""
    for block in ({"type": "DAY"}, {"type": "MONTH", "field": "day"}):
        why, keep, _record = _said(_table(live={"time_partitioning": [block]}))
        assert "the contract declares it partitioned by DAY on day" in why and keep == ""


def test_no_contract_keeps_an_ingestion_time_table_that_never_expires():
    live, declared = {"time_partitioning": [{"type": "DAY"}]}, MONTHLY
    why, keep, _record = _said(_table(live=live, declared=declared))
    assert "its partitions expire never" in why and keep == ""


def test_an_encryption_the_provider_cannot_give_has_a_way():
    table = _table(replace_paths=[["encryption_configuration", 0, "kms_key_name"]])
    why, keep, _record = _said(table)
    assert "cannot give a table that exists the encryption" in why
    assert keep == "declare the encryption that the table has"


def test_a_view_is_named_as_one():
    why, keep, _record = _said(_table(live={"view": [{"query": "SELECT 1"}]}))
    assert why == "it is a view or an external table, with no rows of its own" and keep == ""
    (entry,) = replaced_layouts(_plan(_table(live={"view": [{"query": "SELECT 1"}]})), {})
    assert "with its rows" not in entry.why
    (entry,) = replaced_layouts(_plan(_table(live=_fields(0, mode="NULLABLE"))), {})
    assert (
        "deletes BigQuery table garden.sales.orders with its rows and makes it again" in entry.why
    )


def test_a_binding_without_a_project_leaves_it_to_the_provider():
    assert known_layouts(_plan(_table(declared={"project": None})), {})
    assert (
        known_layouts(_plan(_table(live={"project": None}, declared={"project": None})), {}) == {}
    )


def test_columns_the_plan_hides_come_from_the_module():
    tables = {"garden_orders_orders": {"schema": json.dumps(FIELDS)}}
    hidden = _table(declared={"schema": None})
    assert known_layouts(_plan(hidden), tables)
    assert known_layouts(_plan(hidden), {}) == {}
    for live in (_fields(0, mode="NULLABLE"), _fields(1, mode="REPEATED"), _fields(1, name="due")):
        table = _table(live=live, declared={"schema": None})
        assert known_layouts(_plan(table), tables) == {}
        assert _said(table, tables)[1], "the gate names a way from the module's columns"
    no_columns = {"garden_orders_orders": {"table_id": "orders"}}
    assert known_layouts(_plan(hidden), no_columns), "a contract that names none"


def test_the_names_bigquery_gives_types_are_the_same_types():
    live = _fields(1, type="INTEGER")
    assert known_layouts(_plan(_table(live=live, declared=_fields(1, type="INT64"))), {})


def test_nested_decimals_count():
    def nested(**size: Any) -> Dict[str, Any]:
        inner = {"name": "net", "type": "NUMERIC", "mode": "NULLABLE", **size}
        fee = {"name": "fee", "type": "RECORD", "mode": "NULLABLE", "fields": [inner]}
        return {"schema": json.dumps([*FIELDS[:2], fee])}

    precise = nested(precision="12", scale="2")
    assert known_layouts(_plan(_table(live=precise, declared=precise)), {})
    plan = _plan(_table(live=nested(), declared=precise))
    assert known_layouts(plan, {}) == {}
    assert "column fee.net is NUMERIC, and the contract declares NUMERIC(12, 2)" in (
        replaced_layouts(plan, {})[0].why
    )


# ── two tables that share the marker ─────────────────────────────────────


def _two() -> Dict[str, Any]:
    schema = [{"name": "day", "type": "date"}, {"name": "amount", "type": "decimal(18,4)"}]
    return {
        "fluidVersion": "0.7.7",
        "id": "garden.orders",
        "exposes": [
            {
                "exposeId": name,
                "binding": {
                    "platform": "gcp",
                    "format": "bigquery_table",
                    "location": {
                        "project": "garden",
                        "dataset": "sales",
                        "table": name,
                        "partitionBy": ["day"],
                    },
                },
                "contract": {"schema": schema},
            }
            for name in ("orders", "refunds")
        ],
    }


def _named(path: Any) -> Dict[str, List[str]]:
    tables = json.loads(path.read_text())["resource"]["google_bigquery_table"]
    return {
        name: (body.get("lifecycle") or {}).get("replace_triggered_by") or []
        for name, body in tables.items()
    }


def test_the_marker_goes_out_of_the_known_table_alone(tmp_path):
    """The other table has a decimal without precision: it must stay replaced."""
    module = tmp_path / "main.tf.json"
    module.write_text(build_module(get_iac_plugin("gcp"), _two()))
    bare = _table("refunds", live=_fields(2, precision=None, scale=None))
    known = known_layouts(_plan(_table(), bare), {})
    assert set(known) == {_address("orders")}
    both = [_own("orders"), MARKER], [_own("refunds"), MARKER]
    assert tuple(_named(module).values()) == both
    assert table_layout.follow(module, known)
    assert _named(module) == {"garden_orders_orders": [], "garden_orders_refunds": both[1]}
    resources = json.loads(module.read_text())["resource"]["terraform_data"]
    assert {f"terraform_data.{name}" for name in resources} >= {*both[0], *both[1]}


def test_the_gate_offers_no_record_by_hand_while_another_table_differs():
    """Recorded for one, the marker would be there for the other too, whose decimals BigQuery
    then refuses to change at the apply."""
    unlabelled = _table(live={"effective_labels": {}})
    bare = _table("refunds", live=_fields(2, precision=None, scale=None))
    (alone,) = replaced_layouts(_plan(unlabelled), {})
    assert alone.record.split() == [_own("orders"), MARKER]
    why, ways = table_layout.explain([alone], "tofu -chdir=x")
    assert "its labels name no product" in why
    assert f"apply -target={_own('orders')} -target={MARKER})" in ways[0]
    first, second = replaced_layouts(_plan(unlabelled, bare), {})
    assert first.record == second.record == ""
    _why, ways = table_layout.explain([first, second], "tofu -chdir=x")
    assert ways[0].startswith("To keep garden.sales.orders, settle the other tables")
    assert not any("-target" in way for way in ways)


# ── the plan made again, and a saved one ─────────────────────────────────


def _again(**over: Any) -> Dict[str, Any]:
    return _plan(_table(actions=["update"], reason=None, **over))


@pytest.mark.parametrize(
    "plan, says",
    [
        (_plan(_table()), "the plan would delete/create"),
        (_plan(), "the plan would leave it out"),
        (_again(live={"time_partitioning": []}), "it is not as it was"),
        (_again(declared={"time_partitioning": []}), "declares it not partitioned"),
        (_again(live=_fields(2, scale="2")), "it is not as it was"),
        (_again(declared=_fields(2, scale="2")), "declares NUMERIC(18, 2)"),
        (_again(declared=_expires(30)), "deletes the older ones at once"),
        (_again(declared={"dataset_id": "another"}), "would move it"),
        (
            _plan(_table(actions=["update"], reason=None), triggers=[_data(_own("orders"))]),
            "does not record its partitioning and decimal precision",
        ),
        (None, "could not be read back"),
    ],
)
def test_a_plan_that_is_not_shown_to_keep_the_table_is_refused(plan, says):
    plugin = get_iac_plugin("gcp")
    known = known_layouts(_plan(_table()), {})
    record = json.loads(json.dumps(table_layout.record_field(known)))
    for check in (
        lambda: table_layout.check(plugin, plan, known),
        lambda: table_layout.check_bound(plugin, plan, record),
    ):
        with pytest.raises(CLIError) as raised:
            check()
        assert raised.value.event == "table_layout_not_kept"
        assert says in raised.value.context["error"]
        assert MARKER in str(raised.value.context["remediation"])


def test_a_plan_that_keeps_it_passes_also_from_its_record():
    plugin = get_iac_plugin("gcp")
    known = known_layouts(_plan(_table()), {})
    record = json.loads(json.dumps(table_layout.record_field(known)))
    for plan in (_again(), _again(declared={"schema": None})):
        table_layout.check(plugin, plan, known)
        table_layout.check_bound(plugin, plan, record)
