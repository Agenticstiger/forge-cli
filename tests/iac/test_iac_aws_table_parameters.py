# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The parameters of a partitioned Glue table: the ``ignore_changes`` entry of each key,
the live ones a plan would remove, and the projection changes the data-loss gate reads.

``tests/iac/test_iac_aws_partition_plan_moto.py`` and
``tests/iac/test_iac_aws_kept_parameters_moto.py`` run them with the real ``tofu``.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional, Sequence

import pytest

from fluid_build.iac.module import render_tofu_json
from fluid_build.iac.providers.aws_table_parameters import (
    AWS_SET_PARAMETERS,
    ignored_parameters,
    parameter_reference,
    projection_changes,
    unwritten_parameters,
)

pytestmark = pytest.mark.unit

ADDRESS = "aws_glue_catalog_table.t"
TRIGGER = "terraform_data.t_partitioning"


#: The type of each key the projections below are of.
KEY_TYPES = {"region": "string", "shard": "int", "day": "date", "live": "boolean"}


def _plan(
    before: Dict[str, str],
    after: Dict[str, str],
    actions: Sequence[str] = ("update",),
    keys: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """The plan of one table. Its partition ``keys`` are those ``before`` projects."""
    if keys is None:
        found = {key.split(".")[1] for key in before if key.startswith("projection.")}
        keys = {name: KEY_TYPES[name] for name in sorted(found - {"enabled"})}
    held = [{"name": name, "type": type_} for name, type_ in keys.items()]
    table = {"database_name": "sales", "name": "orders", "partition_keys": held}
    return {
        "resource_changes": [
            {
                "address": ADDRESS,
                "type": "aws_glue_catalog_table",
                "change": {
                    "actions": list(actions),
                    "before": {**table, "parameters": before},
                    "after": {**table, "parameters": after},
                },
            }
        ]
    }


def _made_with(plan: Dict[str, Any], projection: Dict[str, str]) -> Dict[str, Any]:
    """``plan`` with the table's layout trigger, which recorded ``projection``."""
    held = {"input": {"partition_keys": [], "projection": projection}}
    change = {"actions": ["no-op"], "before": held, "after": held}
    trigger = {"address": TRIGGER, "type": "terraform_data", "change": change}
    return {"resource_changes": [trigger, *plan["resource_changes"]]}


def _enum(values: str) -> Dict[str, str]:
    return {
        "projection.enabled": "true",
        "projection.region.type": "enum",
        "projection.region.values": values,
    }


def _integer(bounds: str, **more: str) -> Dict[str, str]:
    return {
        "projection.enabled": "true",
        "projection.shard.type": "integer",
        "projection.shard.range": bounds,
        **{f"projection.shard.{key}": value for key, value in more.items()},
    }


# ── ignore_changes entries ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "key, spelled",
    [
        ("forge.pii.e_mail", "forge.pii.e_mail"),
        ('a"b', r"a\u0022b"),
        ("a\\b", r"a\u005cb"),
        ("${file(x)}", r"\u0024\u007bfile\u0028x\u0029\u007d"),
        ("%{if}", r"\u0025\u007bif\u007d"),
        ("$${x}", r"\u0024\u0024\u007bx\u007d"),
        ("a\nb", r"a\u000ab"),
        ("é", r"\u00e9"),
        ("\U0001f600", r"\U0001f600"),
    ],
)
def test_a_key_is_spelled_so_that_no_character_ends_the_string(key, spelled):
    reference = parameter_reference(key)
    assert reference == f'parameters["{spelled}"]'
    # The module writer escapes ``${`` and ``%{`` once more: there are none left to escape.
    assert json.loads(render_tofu_json({"x": [reference]}))["x"] == [reference]


def test_the_projection_is_never_ignored_and_what_aws_sets_always_is():
    entries = ignored_parameters(["managed_by", "projection.enabled", "classification"])
    assert entries == sorted(entries)
    assert 'parameters["managed_by"]' in entries
    assert not [entry for entry in entries if "projection." in entry]
    assert {parameter_reference(key) for key in AWS_SET_PARAMETERS} <= set(entries)
    assert len(entries) == len(set(entries))


# ── live parameters the module does not write ──────────────────────────────


def test_a_live_parameter_the_plan_removes_is_named_with_its_entry():
    before = {"managed_by": "fluid", "owner": "finance", 'a"b': "1", **_enum("eu")}
    plan = _made_with(_plan(before, {"managed_by": "fluid"}), _enum("eu"))
    (hold,) = unwritten_parameters(plan).values()
    assert hold.table == "sales.orders"
    assert hold.drift == ('a"b', "owner")
    assert hold.attributes == (r'parameters["a\u0022b"]', 'parameters["owner"]')


@pytest.mark.parametrize(
    "before, after, actions",
    [
        (_enum("eu"), _enum("eu,us"), ["update"]),
        ({"projection.enabled": "false"}, _enum("eu"), ["update"]),  # the contract decides
        ({"owner": "a"}, {"owner": "b"}, ["update"]),
        ({"owner": "a"}, {}, ["delete", "create"]),
        ({"owner": "a"}, {}, ["no-op"]),
    ],
)
def test_nothing_else_is_kept(before, after, actions):
    assert unwritten_parameters(_plan(before, after, actions)) == {}


DATE = {
    "projection.enabled": "true",
    "projection.day.type": "date",
    "projection.day.format": "yyyy-MM-dd",
    "projection.day.range": "1970-01-01,NOW",
    "projection.day.interval": "1",
    "projection.day.interval.unit": "DAYS",
}
INJECTED = {"projection.enabled": "true", "projection.region.type": "injected"}


def _kept(plan: Dict[str, Any]) -> Sequence[str]:
    return [name for hold in unwritten_parameters(plan).values() for name in hold.drift]


@pytest.mark.parametrize("recorded", [None, {}], ids=["no-trigger", "none-recorded"])
@pytest.mark.parametrize(
    "live",
    [
        INJECTED,
        {**DATE, "projection.day.range": "NOW-3YEARS,NOW"},
        DATE,  # forge's own form, but forge never wrote one
        _enum("eu,us"),
        {**_enum("eu"), "projection.enabled": "false"},
    ],
    ids=["injected", "date", "forge-date", "enum", "off"],
)
def test_a_projection_set_by_hand_is_kept_when_the_contract_declares_none(live, recorded):
    plan = _plan({"managed_by": "fluid", **live}, {"managed_by": "fluid"})
    if recorded is not None:
        plan = _made_with(plan, recorded)

    assert _kept(plan) == sorted(live)


LIVE = {
    "projection.enabled": "true",
    "projection.live.type": "enum",
    "projection.live.values": "true,false",
}


@pytest.mark.parametrize(
    "recorded, live, keys",
    [
        (_enum("eu"), INJECTED, None),
        ({**_enum("eu"), **DATE}, {**_enum("eu"), "projection.day.type": "injected"}, None),
        (_enum("eu"), _enum("e u"), None),
        (_enum("eu"), {**_enum("eu"), "projection.region.digits": "2"}, None),
        (_integer("1,12"), _integer("01,12"), None),
        (_integer("0,12"), _integer("-0,12"), None),
        (_integer("0,12"), _integer("0,12", digits="2"), None),
        (DATE, {**DATE, "projection.day.interval.unit": "MONTHS"}, None),
        (LIVE, {**LIVE, "projection.live.values": "true"}, None),
        (_enum("eu"), {**_enum("eu"), "projection.enabled": "false"}, None),
        # A form forge writes, but not for a key of this type.
        (_enum("2023"), _enum("1,5"), {"region": "int"}),
        (_enum("2023"), _enum("2023-01-01"), {"region": "date"}),
        (_integer("0,9"), _integer("2020,2030"), {"shard": "string"}),
        # Not every key is projected.
        (_enum("eu"), _enum("eu"), {"region": "string", "day": "date"}),
        # The keys changed since: the record is of a table that is gone.
        (_enum("eu"), _integer("0,9"), None),
    ],
)
def test_what_forge_cannot_have_written_is_kept_whatever_the_trigger_records(recorded, live, keys):
    assert _kept(_made_with(_plan(live, {}, keys=keys), recorded)) == sorted(live)


@pytest.mark.parametrize(
    "recorded, live",
    [
        (_enum("eu"), _enum("eu")),
        (_enum("eu"), _enum("eu,us")),  # widened in place, or set by hand: not told apart
        (_integer("0,9"), _integer("-5,12")),
        (DATE, DATE),
        (LIVE, LIVE),
        ({**_enum("eu"), **_integer("0,1")}, {**_enum("eu"), **_integer("0,9")}),
    ],
)
def test_a_projection_forge_wrote_and_the_contract_drops_waits_for_the_gate(recorded, live):
    plan = _made_with(_plan(live, {}), recorded)

    assert _kept(plan) == []
    (line,) = projection_changes(plan)
    assert "projection is turned off;" in line
    assert "To keep it, declare the values of every key in the contract" in line


def test_the_record_is_matched_by_the_names_of_the_keys():
    """Not by their order or type: a change of either leaves the names in the record."""
    both = {**_enum("eu"), **_integer("0,9")}
    reordered = _plan(both, {}, keys={"shard": "int", "region": "string"})
    assert _kept(_made_with(reordered, both)) == []

    was_a_string = {**_integer("0,9"), "projection.shard.type": "enum"}
    assert _kept(_made_with(_plan(_integer("0,9"), {}), was_a_string)) == []


def test_every_projection_the_emitter_writes_counts_as_written_by_it():
    from fluid_build.iac.providers.aws_layout import glue_layout, projection_can_be_written

    def column(name: str, type_: str, *rules: Dict[str, str]) -> Dict[str, Any]:
        return {"name": name, "type": type_, "required": True, "validationRules": list(rules)}

    keys = [
        column("region", "string", {"type": "enum", "constraint": "eu | us-1 | a.b_c"}),
        column("shard", "integer", {"type": "range", "constraint": "between -7 and 0"}),
        column("day", "date"),
        column("live", "boolean"),
    ]
    location = {"database": "d", "table": "t", "partitionBy": [key["name"] for key in keys]}
    binding = {"platform": "aws", "format": "parquet", "location": location}
    schema = [{"name": "id", "type": "string"}, *keys]
    layout = glue_layout({"binding": binding, "contract": {"schema": schema}}, 0, binding)

    settings: Dict[str, Dict[str, str]] = {}
    for key, value in layout.projection.items():
        if key != "projection.enabled":
            name, _, setting = key.split(".", 1)[1].partition(".")
            settings.setdefault(name, {})[setting] = value
    assert sorted(settings) == ["day", "live", "region", "shard"]
    types = {key.name: key.hive_type for key in layout.keys}
    assert all(projection_can_be_written(types[name], found) for name, found in settings.items())


@pytest.mark.parametrize("plan", [{}, {"resource_changes": [None, {"type": "x"}]}])
def test_a_plan_with_no_glue_table_names_nothing(plan):
    assert unwritten_parameters(plan) == {}
    assert projection_changes(plan) == []


# ── the data-loss gate ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "before, after",
    [
        (_enum("eu,us"), _enum("eu,us,apac")),
        (_enum("eu,us"), _enum("us,eu")),  # the order hides nothing
        (_enum("eu,us"), _enum("eu,us")),
        (_integer("0,15"), _integer("0,31")),
        (_integer("0,15"), _integer("-1,15")),
        ({}, {}),
        ({"projection.enabled": "false"}, {}),
    ],
)
def test_a_change_that_keeps_every_projected_value_passes(before, after):
    assert projection_changes(_plan(before, after)) == []


@pytest.mark.parametrize(
    "before, after, says",
    [
        (_enum("eu,us"), _enum("eu"), "the projection of region drops us;"),
        (_enum("eu,us"), _enum("eu,US"), "the projection of region drops us;"),
        (_integer("0,15"), _integer("0,14"), "the range of shard goes from 0,15 to 0,14;"),
        (_integer("0,15"), _integer("1,31"), "the range of shard goes from 0,15 to 1,31;"),
        (_integer("0,NOW"), _integer("0,99"), "the range of shard goes from 0,NOW to 0,99;"),
        (_integer("01,12"), _integer("1,12"), "the range of shard goes from 01,12 to 1,12;"),
        (_integer("0,9"), _integer("0,99", digits="2"), "changes its digits, range;"),
        (_enum("1,2"), {**_enum("1,2"), "projection.region.type": "integer"}, "changes its type;"),
        ({**_enum("eu"), **_integer("0,9")}, _enum("eu"), "the projection of shard changes its"),
        (_enum("eu"), {}, "projection is turned off;"),
        ({}, _enum("eu"), "projection is turned on;"),
    ],
)
def test_a_change_not_proven_to_widen_is_a_line_for_the_gate(before, after, says):
    (line,) = projection_changes(_plan(before, after))
    assert line.startswith("Glue table sales.orders: ")
    assert says in line


def test_a_dropped_value_is_said_to_stay_in_s3_and_not_be_read():
    (line,) = projection_changes(_plan(_enum("eu,us"), _enum("eu")))
    assert "stay in S3, but Athena no longer reads them" in line


def test_a_replaced_table_is_left_to_the_count_of_removals():
    assert projection_changes(_plan(_enum("eu,us"), _enum("eu"), ["delete", "create"])) == []


def test_a_live_value_is_quoted_on_one_line_and_the_rest_are_counted():
    before = _enum(",".join(["bad\nvalue\x1b[2J", *(f"v{n}" for n in range(20))]))
    (line,) = projection_changes(_plan(before, _enum("eu")))
    assert line.isprintable()
    assert "bad\\nvalue\\x1b[2J" in line and "and 11 more" in line
