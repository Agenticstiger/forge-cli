# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A consumers entry is read as the schema states it: nothing that is off turns the gate off."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List

import pytest

from fluid_build.policy import clearance
from tests.policy import _consumers

pytestmark = pytest.mark.unit

BASE = {"name": "c", "type": "application"}

#: (entry, a word the refusal must name)
BAD_ENTRIES = [
    ({**BASE, "clearence": "public"}, "clearence"),
    ({**BASE, "audiance": "external", "clearance": "public"}, "audiance"),
    ({**BASE, "x-note": "free text"}, "x-note"),
    ({**BASE, "audience": None}, "audience"),
    ({**BASE, "clearance": None}, "clearance"),
    ({**BASE, "audience": "External"}, "audience"),
    ({**BASE, "audience": "EXTERNAL", "clearance": "public"}, "audience"),
    ({**BASE, "clearance": "Public"}, "clearance"),
    ({**BASE, "clearance": "INTERNAL"}, "clearance"),
    ({**BASE, "clearance": ["public"]}, "clearance"),
    ({**BASE, "audience": 1}, "audience"),
    ({**BASE, "audience": ""}, "audience"),
    ({**BASE, "exposeIds": "dues"}, "exposeIds"),
]

#: a block or an entry that cannot be read as a list of named mappings
BAD_BLOCKS: List[Any] = [
    {"name": "c", "type": "application", "clearance": "public"},
    "c",
    7,
    None,
    ["c"],
    [{**BASE}, "other"],
    [{"type": "application", "clearance": "public"}],
    [{"name": 7, "type": "application"}],
    [{"name": None, "type": "application"}],
    [{**BASE}, ["c"]],
]


@pytest.mark.parametrize(("entry", "named"), BAD_ENTRIES)
def test_an_entry_that_is_not_stated_well_is_refused_naming_the_consumer_and_field(entry, named):
    built = _consumers.with_listed([entry])
    with pytest.raises(clearance.ClearanceError) as raised:
        clearance.consumer(built, "c")
    assert raised.value.event == "consumer_declaration_invalid"
    assert "'c'" in str(raised.value) and named in str(raised.value)


@pytest.mark.parametrize("block", BAD_BLOCKS)
def test_a_block_that_is_malformed_is_refused_as_malformed_not_as_unknown(block):
    built = _consumers.with_listed(block)
    with pytest.raises(clearance.ClearanceError) as raised:
        clearance.consumer(built, "c")
    assert raised.value.event == "consumer_declaration_invalid"
    assert "malformed" in str(raised.value)


def test_no_block_is_an_unknown_consumer_as_before():
    built = _consumers.contract([])
    del built["consumers"]
    with pytest.raises(clearance.ClearanceError) as raised:
        clearance.consumer(built, "c")
    assert raised.value.event == "consumer_unknown"


def test_a_consumer_that_states_neither_field_is_still_served():
    built = _consumers.with_listed([{**BASE}, {**BASE, "name": "d", "description": "a board"}])
    for name in ("c", "d"):
        who = clearance.consumer(built, name)
        assert not clearance.declares_clearance(who)
        assert clearance.decide(built, who, ["dues"], None).allowed


@pytest.mark.parametrize("key", sorted(clearance.KNOWN_KEYS))
def test_every_key_the_schema_allows_is_read(key):
    entry = {**BASE, key: "x"}
    if key == "exposeIds":
        entry[key] = ["dues"]
    if key in ("audience", "clearance"):
        entry[key] = "internal"
    entry["name"] = "c"
    assert clearance.consumer(_consumers.with_listed([entry]), "c").name == "c"


def test_the_known_keys_are_those_of_the_schema():
    schema = json.loads(
        (Path(clearance.__file__).parents[1] / "schemas" / "fluid-schema-0.7.7.json").read_text(
            encoding="utf-8"
        )
    )
    reference = schema["$defs"]["consumerRef"]
    assert reference["additionalProperties"] is False
    assert set(clearance.KNOWN_KEYS) == set(reference["properties"])


def test_a_field_not_stated_well_in_another_entry_does_not_refuse_this_one():
    built = _consumers.with_listed([{**BASE}, {**BASE, "name": "d", "clearence": "public"}])
    assert clearance.consumer(built, "c").name == "c"
    with pytest.raises(clearance.ClearanceError):
        clearance.consumer(built, "d")


def test_the_dead_helpers_are_gone():
    from fluid_build.profiler import distorted

    assert not hasattr(clearance, "consumers_of")
    assert not hasattr(distorted, "moved_columns")
