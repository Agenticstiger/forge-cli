# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a program that uses Forge as a library reads of a contract's extensions of Forge."""

from __future__ import annotations

import builtins
import copy
import gc
import io
import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

import fluid_build.api as api
from fluid_build import _forge_extensions as ext
from tests.test_forge_extensions import CONDITION, PREVIEW, RULES, _contract, _new

pytestmark = pytest.mark.unit

_HERE = ("exposes", 0, "extensions", RULES)
_TOO_DEEP = "the contract is nested too deeply to be read"


def test_the_extensions_this_version_reads() -> None:
    records = {record.name: record for record in api.forge_extensions()}
    rules = records[RULES]

    assert (rules.name, rules.since, rules.protects, rules.required) == (
        RULES,
        "0.8.0-preview.1",
        False,
        "no",
    )
    assert rules.description == "Rules about valid data."
    always = {ext.PRIVACY, ext.PLACEHOLDERS, ext.PROFILES, ext.PRODUCERS}
    others = {RULES, ext.STREAMS, ext.SPARK, ext.KAFKA, ext.OPERATIONS, ext.SNOWFLAKE}
    assert set(records) == ext.names() == others | always
    assert {name for name, record in records.items() if record.protects} == {
        ext.PRIVACY,
        ext.PROFILES,
    }
    assert {name: record.required for name, record in records.items()} == {
        RULES: "no",
        ext.STREAMS: "when it says so",
        ext.SPARK: "no",
        ext.KAFKA: "no",
        ext.OPERATIONS: "no",
        ext.SNOWFLAKE: "no",
        **dict.fromkeys(always, "always"),
    }
    with pytest.raises(AttributeError):
        rules.name = "other"  # type: ignore[misc]


def test_the_records_come_from_the_table_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = {
        "com.example.later": {
            "since": "0.8.0",
            "protects": True,
            "required": "always",
            "description": "Later.",
            "moves": [],
        }
    }
    monkeypatch.setattr(ext, "_entries", lambda: rows)

    assert api.forge_extensions() == (
        api.ForgeExtension("com.example.later", "0.8.0", True, "always", "Later."),
    )


@pytest.mark.parametrize("seed", range(300))
def test_written_contract_gives_back_what_expand_took(seed: int) -> None:
    contract = _new(seed)
    before = copy.deepcopy(contract)

    read = api.expand_extensions(contract)

    assert api.written_contract(read) == before
    assert contract == before, "the input is not changed"
    assert json.dumps(api.written_contract(read), sort_keys=True) == json.dumps(
        before, sort_keys=True
    )


@pytest.mark.parametrize(
    "content",
    [
        {},
        {"invariants": []},
        {"invariants": None},
        {"conditions": [], "conditionPositions": []},
        {"lifecycle": {}},
        {"minChildren": {}},
    ],
    ids=str,
)
@pytest.mark.parametrize(
    "shape",
    [{}, {"contract": {}}, {"contract": {"dq": {"rules": []}}, "semantics": None}],
    ids=str,
)
def test_empty_objects_and_nulls_of_the_author_come_back(
    content: Dict[str, Any], shape: Dict[str, Any]
) -> None:
    contract = _contract({**shape, "extensions": {RULES: content}}, builds=[{}])

    assert api.written_contract(api.expand_extensions(contract)) == contract


@pytest.mark.parametrize(
    "contract",
    [
        _contract(
            {
                "contract": {"invariants": [{"id": "a"}]},
                "extensions": {RULES: {"invariants": [{"id": "a"}]}},
            }
        ),
        _contract(
            {
                "contract": {"dq": {"rules": [CONDITION]}},
                "extensions": {RULES: {"conditions": [CONDITION]}},
            }
        ),
        _contract(
            {
                "semantics": {"entities": [{"name": "loan", "lifecycle": {"activation": "a"}}]},
                "extensions": {RULES: {"lifecycle": {"loan": {"activation": "a"}}}},
            }
        ),
        _contract(
            {
                "semantics": {"relationships": [{"name": "branch", "minChildren": 1}]},
                "extensions": {RULES: {"minChildren": {"branch": 1}}},
            }
        ),
        _contract(
            {
                "contract": {
                    "schema": [
                        {
                            "name": "id",
                            "sharedAttribute": "branch",
                            "extensions": {RULES: {"sharedAttribute": "branch"}},
                        }
                    ]
                }
            }
        ),
    ],
    ids=["invariants", "condition", "lifecycle", "minChildren", "sharedAttribute"],
)
def test_the_same_part_at_both_places_is_refused_though_equal(contract: Dict[str, Any]) -> None:
    with pytest.raises(api.ExtensionNotRead, match="the contract has one at the old place too"):
        api.expand_extensions(contract)


def test_the_refusal_says_the_places_the_author_wrote() -> None:
    contract = _contract({"extensions": {RULES: {"conditions": [{"type": "uniqueness"}]}}})

    with pytest.raises(api.ExtensionNotRead) as caught:
        api.expand_extensions(contract)

    assert caught.value.path == (*_HERE, "conditions", 0)
    assert caught.value.pointer == f"/exposes/0/extensions/{RULES}/conditions/0"
    assert caught.value.why == "only entries of type condition stand here."
    assert str(caught.value) == f"{caught.value.pointer}: {caught.value.why}"


def test_a_path_of_the_expanded_contract_is_found_in_the_written_one() -> None:
    read = api.expand_extensions(
        _contract({"extensions": {RULES: {"conditions": [CONDITION]}}}, builds=[])
    )

    path = ["exposes", 0, "contract", "dq", "rules", 0, "check"]
    assert api.written_path(read, path) == (*_HERE, "conditions", 0, "check")
    assert api.written_path(read, ["builds"]) == ("builds",)


@pytest.mark.parametrize(
    "shape",
    [
        {"contract": {"extensions": {RULES: {"invariants": []}}}},
        {"semantics": {"extensions": {RULES: {}}}},
        {"semantics": {"entities": [{"name": "a", "extensions": {RULES: []}}]}},
        {"contract": {"dq": {"rules": [{"id": "a", "extensions": {RULES: {}}}]}}},
    ],
    ids=["the shape", "semantics", "an entity", "a rule"],
)
def test_an_extension_where_nothing_reads_it_is_not_passed_over(shape: Dict[str, Any]) -> None:
    with pytest.raises(api.ExtensionNotRead, match="has no meaning at this place"):
        api.expand_extensions(_contract(shape))


def test_what_an_environment_says_is_read_once_it_is_chosen() -> None:
    contract = _contract({}, environments={"prod": {"extensions": {RULES: {}}}})

    assert api.expand_extensions(contract) is contract


@pytest.mark.parametrize("seal", [ext._BY_FORGE, True, None], ids=["the number", "true", "none"])
def test_no_author_writes_the_mark(seal: Any) -> None:
    """Also not with everything a real one holds, as a file gives it."""
    mark = json.loads(json.dumps({"at": "exposes/*", "made": [], "put": {}, "by": seal}))
    content = {ext.READ_MARK: mark, "invariants": [{"id": "a"}]}
    contract = _contract(
        {"contract": {"invariants": [{"id": "b"}]}, "extensions": {RULES: content}}
    )

    with pytest.raises(api.ExtensionNotRead) as caught:
        api.expand_extensions(contract)
    assert caught.value.path == (*_HERE, ext.READ_MARK)
    assert "has no such member here" in str(caught.value)
    assert api.written_contract(contract) == contract


def test_the_expanded_form_is_not_taken_again() -> None:
    """``written_contract`` of what ``expand_extensions`` gives is what it took, always."""
    read = api.expand_extensions(_contract({"extensions": {RULES: {"invariants": []}}}))

    with pytest.raises(api.ExtensionNotRead):
        api.expand_extensions(read)


@pytest.mark.parametrize("version", ["0.7.7", "0.7.5", None, "soon"], ids=str)
def test_a_contract_before_0_8_comes_back_as_the_same_object(version: Any) -> None:
    contract = {
        **_contract({"extensions": {RULES: {ext.READ_MARK: {}, "invariants": []}}}),
        "fluidVersion": version,
    }

    assert api.expand_extensions(contract) is contract
    assert api.written_contract(contract) is contract


def test_it_reads_the_table_once_and_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLUID_EXAMPLE", "filled")
    contract = _contract(
        {"extensions": {RULES: {"invariants": [{"id": "a", "check": "{{ env.FLUID_EXAMPLE }}"}]}}}
    )
    opened: List[str] = []
    real = builtins.open, io.open

    def noted(file: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(os.fspath(file))
        return real[1](file, *args, **kwargs)

    def no_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no network")

    ext._document.cache_clear()
    ext._table.cache_clear()
    monkeypatch.setattr(builtins, "open", noted)
    monkeypatch.setattr(io, "open", noted)
    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)

    for _ in range(3):
        read = api.expand_extensions(contract)
        api.written_contract(read)
        api.forge_extensions()

    assert [Path(name).name for name in opened] == ["forge-extensions.json"]
    assert read["exposes"][0]["contract"]["invariants"][0]["check"] == "{{ env.FLUID_EXAMPLE }}"


def _deep(levels: int) -> Dict[str, Any]:
    column: Dict[str, Any] = {"name": "leaf", "type": "string"}
    for level in range(levels):
        column = {"name": f"c{level}", "type": "array", "element": column}
    return _contract({"contract": {"schema": [column]}})


def _too_deep(call: Any, contract: Any) -> None:
    with pytest.raises(api.ExtensionNotRead) as caught:
        call(contract)
    assert (caught.value.path, caught.value.pointer, caught.value.why) == ((), "", _TOO_DEEP)


def test_a_contract_nested_too_deeply_is_refused() -> None:
    contract = _deep(5_000)

    _too_deep(api.expand_extensions, contract)
    _too_deep(api.written_contract, contract)


@pytest.mark.parametrize("left", [40, 80, 200])
def test_however_deep_the_caller_stands(left: int) -> None:
    contract = _deep(5_000)

    def further(levels: int) -> None:
        if levels:
            further(levels - 1)
        else:
            _too_deep(api.expand_extensions, contract)
            _too_deep(api.written_contract, contract)

    depth, frame = 0, sys._getframe()
    while frame:
        depth, frame = depth + 1, frame.f_back
    further(sys.getrecursionlimit() - depth - left)


def _seconds_for(entities: int) -> float:
    """The time of the processor for a contract with so many entities, there and back. Without
    Python's garbage collector: with many tests behind it, one pass of it can take seconds."""
    names = [f"e{i}" for i in range(entities)]
    contract = _contract(
        {
            "semantics": {"entities": [{"name": name} for name in names]},
            "extensions": {RULES: {"lifecycle": {name: {"activation": "a"} for name in names}}},
        }
    )
    gc.disable()
    try:
        started = time.process_time()
        read = api.expand_extensions(contract)
        assert api.written_contract(read) == contract
        ext.into_extensions({**read, "fluidVersion": "0.7.7"})
        taken = time.process_time() - started
    finally:
        gc.enable()
    assert read["exposes"][0]["semantics"]["entities"][-1]["lifecycle"] == {"activation": "a"}
    return taken


def test_ten_times_the_entities_take_ten_times_as_long() -> None:
    _seconds_for(200)  # what is loaded and kept once
    few, many = (min(_seconds_for(n) for _ in range(3)) for n in (2_000, 20_000))

    # Ten times as long, and not a hundred times, on a slow machine too.
    assert many < 40 * max(few, 0.01)


def test_columns_that_one_alias_repeats_are_read_once() -> None:
    column: Dict[str, Any] = {"name": "leaf", "extensions": {RULES: {"sharedAttribute": "a"}}}
    for level in range(40):
        column = {"name": f"c{level}", "fields": [column, column]}
    contract = _contract({"contract": {"schema": [column]}})
    started = time.perf_counter()

    read = api.expand_extensions(contract)
    written = api.written_contract(read)

    assert time.perf_counter() - started < 60
    node = written["exposes"][0]["contract"]["schema"][0]
    while "fields" in node:
        node = node["fields"][1]
    assert node == {"name": "leaf", "extensions": {RULES: {"sharedAttribute": "a"}}}
    assert PREVIEW == written["fluidVersion"]
