# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Forge's own extensions of a 0.8.0 contract: each part comes to the place where the engines
read it, and the written form comes back exactly.

Most of it runs on some hundred made-up contracts with the parts of every extension in each of
its places.
"""

from __future__ import annotations

import copy
import itertools
import json
import random
from typing import Any, Callable, Dict, Iterator, List, Tuple

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build._tool_parts import tool_parts

pytestmark = pytest.mark.unit

PREVIEW = "0.8.0-preview.1"
RULES = "io.github.agenticstiger.forge.data-rules"
SEEDS = range(300)


def _some(rng: random.Random, most: int) -> range:
    return range(rng.randint(0, most))


def _column(rng: random.Random, name: str, depth: int = 0) -> Dict[str, Any]:
    column: Dict[str, Any] = {"name": name, "type": rng.choice(["string", "integer", "date"])}
    if rng.random() < 0.3:
        column["identifierFormat"] = [{"prefixes": ["LIB-"], "mask": "9999"}]
    if rng.random() < 0.3:
        column["sharedAttribute"] = rng.choice(["branch", "city"])
    if rng.random() < 0.2:
        column["extensions"] = {"com.example.costs": {"note": name}}
    if rng.random() < 0.3:
        column["protobuf"] = {"field": rng.randint(1, 99)}
    if rng.random() < 0.3:
        column["placeholders"] = {"values": [f"TBD_{name}"], "mustBe": rng.randint(0, 3)}
    if depth < 2 and rng.random() < 0.3:
        column["fields"] = [_column(rng, f"{name}_{i}", depth + 1) for i in _some(rng, 3)]
    if depth < 2 and rng.random() < 0.2:
        column["element"] = _column(rng, f"{name}_item", depth + 1)
    return column


def _rule(rng: random.Random, index: int) -> Dict[str, Any]:
    rule: Dict[str, Any] = {"id": f"rule_{index}", "severity": rng.choice(["warn", "error"])}
    if rng.random() < 0.5:
        return {**rule, "type": "condition", "check": f"loan_id > {index}"}
    return {**rule, "type": "uniqueness", "selector": "loan_id"}


def _expose(rng: random.Random, name: str) -> Dict[str, Any]:
    shape: Dict[str, Any] = {"schema": [_column(rng, f"c{i}") for i in _some(rng, 4)]}
    if rng.random() < 0.5:
        shape["invariants"] = [{"id": f"inv_{i}", "check": "a <= b"} for i in _some(rng, 3)]
    if rng.random() < 0.7:
        shape["dq"] = {"rules": [_rule(rng, i) for i in _some(rng, 6)]}
        if rng.random() < 0.3:
            shape["dq"]["monitoring"] = {"enabled": True}
    expose = {
        "exposeId": name,
        "kind": "table",
        "binding": _binding(rng, name),
        "contract": shape,
    }
    if rng.random() < 0.5:
        entities = [{"name": f"e{i}", "type": "natural"} for i in _some(rng, 3)]
        ties = [{"name": f"r{i}", "to": "branches"} for i in _some(rng, 3)]
        for entity in entities:
            if rng.random() < 0.5:
                entity["lifecycle"] = {"activation": "opened"}
        for tie in ties:
            if rng.random() < 0.5:
                tie["minChildren"] = rng.randint(0, 2)
        expose["semantics"] = {"entities": entities, "relationships": ties}
    if rng.random() < 0.7:
        expose["policy"] = _policy(rng)
    if rng.random() < 0.2:
        expose["producer"] = {"kind": "external", "system": name}
    if rng.random() < 0.2:
        expose["kind"] = "data_profile"
        expose["profile"] = {"source": name, "disclosure": {"minCellSize": rng.randint(5, 50)}}
    return expose


def _mask(rng: random.Random, number: int) -> Dict[str, Any]:
    """A mask of the core, or one that distorts."""
    strategy = rng.choice(["hash", "mask", "encrypt", "scale", "shift", "permute"])
    mask: Dict[str, Any] = {"column": f"c{number}", "strategy": strategy}
    if strategy in ("scale", "shift", "permute") and rng.random() < 0.6:
        variable = "FLUID_DISTORTION_EXAMPLE"
        mask["params"] = {"family": f"f{number}", "secretEnv": variable}
    return mask


def _policy(rng: random.Random) -> Dict[str, Any]:
    """A policy with some masks and the parts beside them, or without a ``privacy``."""
    policy: Dict[str, Any] = {}
    if rng.random() < 0.3:
        policy["classification"] = "Confidential"
    privacy: Dict[str, Any] = {}
    masks = [_mask(rng, i) for i in _some(rng, 5)]
    if masks:
        privacy["masking"] = masks
    if rng.random() < 0.4:
        privacy["contributorKey"] = ["c0"]
    if rng.random() < 0.3:
        privacy["sensitiveSums"] = "perturb"
        privacy["perturbation"] = {"groupBy": ["c1"], "basePercent": 12}
    if rng.random() < 0.2:
        privacy["rowLevelPolicy"] = "c0 = 'x'"
    if privacy:
        policy["privacy"] = privacy
    return policy


def _consumer(rng: random.Random, number: int) -> Dict[str, Any]:
    consumer: Dict[str, Any] = {"name": f"reader_{number}", "type": "application"}
    if rng.random() < 0.6:
        consumer["audience"] = rng.choice(["internal", "external"])
    if rng.random() < 0.6:
        consumer["clearance"] = rng.choice(["public", "internal", "confidential", "restricted"])
    return consumer


def _binding(rng: random.Random, name: str) -> Dict[str, Any]:
    """A binding with a topic and a registry, or one whose ``topic`` is something else."""
    platform = rng.choice(["local", "kafka", "Kafka"])
    binding: Dict[str, Any] = {"platform": platform}
    if platform != "local" and rng.random() < 0.8:
        binding["format"] = "kafka_topic"
    properties: Dict[str, Any] = {}
    if rng.random() < 0.6:
        properties["topic"] = {"partitions": rng.randint(1, 9), "key": [name]}
    if rng.random() < 0.4:
        properties["registry"] = {"kind": "glue", "subject": name}
    if rng.random() < 0.3:
        properties["compression"] = "zstd"
    if properties or rng.random() < 0.2:
        binding["properties"] = properties
    return binding


def _build(rng: random.Random, number: int) -> Dict[str, Any]:
    """A build with some of the parts of the streams and Spark extensions."""
    build: Dict[str, Any] = {"id": f"build_{number}"}
    properties: Dict[str, Any] = {}
    if rng.random() < 0.7:
        properties["sql"] = "SELECT 1"
    if rng.random() < 0.3:
        properties["package"] = {"uri": f"s3://example/{number}.zip", "entryPoint": "a:run"}
    if rng.random() < 0.5:
        properties["stream"] = {"topic": f"loans.{number}", "schema": [_column(rng, "id")]}
    if rng.random() < 0.3:
        properties["mapping"] = {"columns": [{"name": "id", "from": "loan_id"}]}
    if rng.random() < 0.3:
        properties["sink"] = {"changes": rng.choice(["append", "apply"])}
        if rng.random() < 0.5:
            properties["sink"]["format"] = "iceberg"
    parameters: Dict[str, Any] = {}
    if rng.random() < 0.5:
        parameters["spark"] = {"runtime": "local", "sparkConf": {"a.b": str(number)}}
    if rng.random() < 0.5:
        flink: Dict[str, Any] = {"management": rng.choice(["operator", "session"])}
        if rng.random() < 0.5:
            flink["source"] = {"bootstrapServers": "localhost:9092"}
        parameters["flink"] = flink
    if parameters or rng.random() < 0.2:
        properties["parameters"] = parameters
    if properties or rng.random() < 0.2:
        build["properties"] = properties
    return build


def _orchestration(rng: random.Random, *, runner: bool) -> Dict[str, Any]:
    """An ``orchestration`` of 0.7.7, with the Airflow settings of the operations extension;
    ``runner``: a build's, which alone may name a task runner."""
    airflow: Dict[str, Any] = {}
    if rng.random() < 0.5:
        airflow["poolPerOutputTable"] = rng.choice([True, False])
    if runner and rng.random() < 0.5:
        airflow["taskRunner"] = {"kind": rng.choice(["bash", "container"])}
    if rng.random() < 0.3:
        airflow["dagId"] = "loans"
    held: Dict[str, Any] = {"engine": "airflow"}
    if airflow or rng.random() < 0.2:
        held["airflow"] = airflow
    return held


def _operate(contract: Dict[str, Any], rng: random.Random) -> Dict[str, Any]:
    """``contract`` with the parts of the operations and Snowflake extensions in places."""
    if rng.random() < 0.5:
        routes = [{"name": f"r{i}", "kind": "slack"} for i in _some(rng, 3)]
        contract["alerts"] = {"sla": "PT4H", "routes": routes}
    if rng.random() < 0.6:
        contract["orchestration"] = _orchestration(rng, runner=False)
    for build in contract["builds"]:
        execution: Dict[str, Any] = {}
        if rng.random() < 0.4:
            execution["orchestration"] = _orchestration(rng, runner=True)
        if rng.random() < 0.4:
            execution["runtime"] = {"resources": {"computeClass": rng.choice(["s", "l"])}}
            if rng.random() < 0.5:
                execution["runtime"]["platform"] = "snowflake"
        if execution or rng.random() < 0.1:
            build["execution"] = execution
    for expose in contract["exposes"]:
        if rng.random() < 0.4:
            expose["iceberg"] = {"maintenance": {"backend": "glue", "runEveryHours": 12}}
            if rng.random() < 0.5:
                expose["iceberg"]["writeFormat"] = "parquet"
    return contract


def _old(seed: int) -> Dict[str, Any]:
    """A contract of 0.7.7 with the parts of every extension wherever it takes them."""
    rng = random.Random(seed)
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "builds": [_build(rng, i) for i in _some(rng, 3)],
        "exposes": [_expose(rng, f"out_{i}") for i in range(rng.randint(1, 3))],
    }
    if rng.random() < 0.3:
        contract["privacy"] = {"minimumCellSize": rng.randint(10, 90)}
    if rng.random() < 0.5:
        contract["consumers"] = [_consumer(rng, i) for i in _some(rng, 3)]
    return _operate(contract, random.Random(f"operations {seed}"))


def _new(seed: int) -> Dict[str, Any]:
    moved, left = ext.into_extensions(_old(seed))
    assert left == []
    new = {**moved, "fluidVersion": PREVIEW}
    required = [name for name, _path in ext.required_by(new)]
    return {**new, "requiredExtensions": required} if required else new


def _without_ours(node: Any) -> Any:
    """``node`` without the content of Forge's extensions, without an object that held nothing
    else, and without the entry of ``requiredExtensions``."""
    if isinstance(node, list):
        return [_without_ours(item) for item in node]
    if not isinstance(node, dict):
        return node
    out = {key: _without_ours(value) for key, value in node.items()}
    out.pop("requiredExtensions", None)
    out.pop(ext.READ_MARK, None)  # that the contract was judged
    held = out.get("extensions")
    if isinstance(held, dict) and ext.names() & set(held):
        out["extensions"] = {k: v for k, v in held.items() if k not in ext.names()}
        if not out["extensions"]:
            del out["extensions"]
    return out


def _leaves(node: Any, path: Tuple[Any, ...] = ()) -> Iterator[Tuple[Tuple[Any, ...], Any]]:
    """Every value of a contract that is no object and no list, outside of the extensions."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key not in ("extensions", ext.READ_MARK):
                yield from _leaves(value, (*path, key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _leaves(value, (*path, index))
    else:
        yield path, node


def _at(node: Any, path: Tuple[Any, ...]) -> Any:
    for step in path:
        node = node[step]
    return node


@pytest.mark.parametrize("seed", SEEDS)
def test_the_engines_read_what_0_7_7_had_and_the_written_form_comes_back(seed: int) -> None:
    old, new = _old(seed), _new(seed)
    before = copy.deepcopy(new)

    read = ext.for_engines(new)

    assert _without_ours(read) == {**old, "fluidVersion": PREVIEW}
    assert ext.as_written(read) == before == new, "nothing may change the contract that came in"
    assert tool_parts(new) == [], "a part stayed at its old place"
    assert (read is new) is (not ext.used(new))
    assert ext.for_engines(read) == read and ext.as_written(new) is new


def test_the_made_up_contracts_hold_every_part_of_the_table() -> None:
    seen = set()
    for seed in SEEDS:
        for move in ext.moves(_old(seed)):
            seen.add((move.target[1], move.target[2]))

    assert seen >= {
        (name, row["new"].split("/")[0])
        for name, entry in ext._entries().items()
        for row in entry["moves"]
    }


def test_an_object_that_two_extensions_made_goes_away_in_either_order() -> None:
    content = {
        ext.SPARK: {"parameters": {"runtime": "local"}},
        ext.STREAMS: {"flinkManagement": "operator"},
    }
    for order in (list(content), list(content)[::-1]):
        build = {"id": "load", "extensions": {name: content[name] for name in order}}
        new = {"fluidVersion": PREVIEW, "builds": [build], "requiredExtensions": [ext.STREAMS]}

        read = ext.for_engines(new)

        assert set(read["builds"][0]["properties"]["parameters"]) == {"spark", "flink"}
        assert ext.as_written(read) == new


@pytest.mark.parametrize("empty", [False, True], ids=["nothing else", "an empty object"])
def test_two_extensions_at_one_object_take_nothing_of_each_other(empty: bool) -> None:
    """Privacy with profiles at an output, and with operations at the contract, in each order."""
    mask = {"column": "day", "strategy": "shift"}
    output = {
        ext.PRIVACY: {"masking": [mask], "contributorKey": ["card"]},
        ext.PROFILES: {"kind": "data_profile", "profile": {"source": "loans"}},
        ext.OPERATIONS: {"icebergMaintenance": {"backend": "glue"}},
        RULES: {"invariants": []},
    }
    contract = {
        ext.PRIVACY: {"privacy": {"minimumCell": 10}},
        ext.OPERATIONS: {"alerts": {"routes": []}, "airflow": {"poolPerOutputTable": True}},
    }
    more = {"policy": {"privacy": {}}, "iceberg": {}, "contract": {}} if empty else {}
    for names, above in itertools.product(
        itertools.permutations(output), itertools.permutations(contract)
    ):
        expose = {"kind": "other", **more, "extensions": {name: output[name] for name in names}}
        new = _contract(
            expose,
            extensions={name: contract[name] for name in above},
            orchestration={"engine": "airflow"},
            requiredExtensions=[ext.PRIVACY, ext.PROFILES],
        )

        read = ext.for_engines(new)

        seen = read["exposes"][0]
        assert (seen["kind"], seen["profile"]) == ("data_profile", {"source": "loans"})
        assert seen["policy"] == {"privacy": {"contributorKey": ["card"], "masking": [mask]}}
        assert seen["iceberg"] == {"maintenance": {"backend": "glue"}}
        assert (read["privacy"], read["alerts"]) == ({"minimumCell": 10}, {"routes": []})
        assert ext.as_written(read) == new
        assert list(ext.as_written(read)["exposes"][0]["extensions"]) == list(names)
        old = ext.at_old_places_only(read)
        assert ext.at_old_places_only(ext.for_engines(ext.into_extensions(old)[0])) == old


@pytest.mark.parametrize("seed", SEEDS)
def test_each_value_is_found_where_its_author_wrote_it(seed: int) -> None:
    new = _new(seed)
    read = ext.for_engines(new)

    for path, value in _leaves(read):
        assert _at(new, ext.written_path(read, path)) == value, path


def _in_any_order(new: Dict[str, Any], rng: random.Random) -> int:
    """Write the conditions and the masks of each output in another order, each with its place
    among the others: the same contract for the engines. How many lists have an order that does
    not rise."""
    found = 0
    for expose in new["exposes"]:
        rules = _at(expose, ("contract",)).get("dq", {}).get("rules", [])
        masks = expose.get("policy", {}).get("privacy", {}).get("masking", [])
        for name, member, positions, core in (
            (RULES, "conditions", "conditionPositions", rules),
            (ext.PRIVACY, "masking", "maskingPositions", masks),
        ):
            held = expose.get("extensions", {}).get(name, {})
            ours = held.get(member, [])
            places = held.get(positions) or [len(core) + i for i in range(len(ours))]
            pairs = list(zip(places, ours, strict=True))
            rng.shuffle(pairs)
            if pairs:
                held[positions] = [place for place, _entry in pairs]
                held[member] = [entry for _place, entry in pairs]
                found += held[positions] != sorted(places)
    return found


def test_the_conditions_and_masks_may_stand_in_any_order() -> None:
    shuffled = 0
    for seed in range(120):
        new = _new(seed)
        before = ext.for_engines(copy.deepcopy(new))
        shuffled += _in_any_order(new, random.Random(seed))

        read = ext.for_engines(new)

        assert _without_ours(read) == _without_ours(before)
        assert ext.as_written(read) == new
        for path, value in _leaves(read):
            assert _at(new, ext.written_path(read, path)) == value, (seed, path)
    assert shuffled > 20


def test_a_name_that_is_filled_in_later_goes_back_too() -> None:
    """The name of a relationship may be a template: a command fills it in between."""
    ties = [{"name": "{{ env.TIE }}", "to": "branches"}, {"name": "card", "to": "cards"}]
    held = {"minChildren": {"card": 2, "{{ env.TIE }}": 1}}
    new = _contract({"semantics": {"relationships": ties}, "extensions": {RULES: held}})

    read = ext.for_engines(new)
    read = json_like(read, lambda text: text.replace("{{ env.TIE }}", "branch"))
    ties = ext.as_written(read)["exposes"][0]["semantics"]["relationships"]

    assert [tie["minChildren"] for tie in read["exposes"][0]["semantics"]["relationships"]] == [
        1,
        2,
    ]
    assert ties == [{"name": "branch", "to": "branches"}, {"name": "card", "to": "cards"}]
    path = ("exposes", 0, "semantics", "relationships", 0, "minChildren")
    assert ext.written_path(read, path)[-2:] == ("minChildren", "{{ env.TIE }}")


def json_like(node: Any, text: Callable[[str], str]) -> Any:
    """``node`` built anew with ``text`` made of each value that is a text, as templates are
    filled in and logins are masked: no key changes, and nothing else."""
    if isinstance(node, dict):
        return {key: json_like(value, text) for key, value in node.items()}
    if isinstance(node, list):
        return [json_like(value, text) for value in node]
    return text(node) if isinstance(node, str) else node


@pytest.mark.parametrize(
    ("name", "meant"),
    [
        ("io.github.agenticstiger.forge.data-rule", f"Did you mean {RULES}?"),
        ("IO.github.agenticstiger.forge.data-rules", f"Did you mean {RULES}?"),
        (
            "io.github.agenticstiger.forge.kafak",
            "Did you mean io.github.agenticstiger.forge.kafka?",
        ),
    ],
)
def test_a_name_of_forge_that_it_does_not_read_is_told(name: str, meant: str) -> None:
    new = _contract({"extensions": {name: {"invariants": []}, "com.example.forge.data-rules": {}}})

    ((path, said),) = ext.unread(new)

    assert path == ("exposes", 0, "extensions", name)
    assert said.endswith(f"so it has no effect. {meant}")
    assert ext.for_engines(new) is new
    assert ext.unread({**new, "fluidVersion": "0.7.7"}) == []


@pytest.mark.parametrize(
    ("name", "meant"),
    [
        ("io.github.agenticstiger.forge.privcy", ext.PRIVACY),
        ("io.github.agenticstiger.forge.Privacy", ext.PRIVACY),
        ("IO.github.agenticstiger.forge.privacy", ext.PRIVACY),
        ("io.github.agenticstiger.forge.privacy-rules", ext.PRIVACY),
        ("io.github.agenticstiger.forgeprivacy", ext.PRIVACY),
        ("io.github.agenticstiger.privacy", ext.PRIVACY),
        ("io.github.agenticstigr.forge.privacy", ext.PRIVACY),
        ("com.github.agenticstiger.forge.privacy", ext.PRIVACY),
        ("org.agenticstiger.forge.privacy", ext.PRIVACY),
        ("io..github.agenticstiger.forge.privacy", ext.PRIVACY),
        ("io.github.agenticstiger.forge.privacy ", ext.PRIVACY),
        ("io.github.agenticstiger.forge.profile", ext.PROFILES),
        ("io.github.agenticstigerforge.profiles", ext.PROFILES),
        ("forge.privacy", ext.PRIVACY),
        ("io.github.forge.privacy", ext.PRIVACY),
        ("agenticstiger.forge.profile", ext.PROFILES),
        ("privacy", ext.PRIVACY),
        ("io.github.agenticstiger.forge.masking", ext.PRIVACY),
        ("io.github.agenticstiger.forge.maskng", ext.PRIVACY),
        ("io.github.agenticstiger.forge.clearance", ext.PRIVACY),
        ("io.github.agenticstiger.forge.consumers", ext.PRIVACY),
        ("io.github.agenticstiger.forge.hidden", ext.PRIVACY),  # for what it holds
        ("io.github.agenticstiger.masking", ext.PRIVACY),
        ("io.github.agenticstiger.froge.privacy", ext.PRIVACY),
        ("io.github.privacy", ext.PRIVACY),
    ],
)
@pytest.mark.parametrize("where", ["contract", "consumer", "output", "environment"])
def test_a_name_that_is_nearly_one_that_protects_is_refused(
    name: str, meant: str, where: str
) -> None:
    held = {"extensions": {name: {"masking": []}}}
    places: Dict[str, Tuple[Dict[str, Any], Tuple[Any, ...]]] = {
        "contract": (_contract({}, **held), ()),
        "consumer": (_contract({}, consumers=[held]), ("consumers", 0)),
        "output": (_contract(held), ("exposes", 0)),
        "environment": (_contract({}, environments={"prod": held}), ("environments", "prod")),
    }
    new, owner = places[where]

    ((path, said),) = ext.misnamed(new)

    assert path == (*owner, "extensions", name) and said.endswith(f"Write {meant}.")
    assert ext.unread(new) == [], "said once"
    assert said in _refused(new)
    assert ext.as_written(ext.for_findings(new)) == new, "a check that only reports says it"
    assert ext.for_engines({**new, "fluidVersion": "0.7.7"}) == {**new, "fluidVersion": "0.7.7"}


@pytest.mark.parametrize(
    "name",
    [
        "io.github.agenticstiger.forge.producer",
        "io.github.agenticstiger.forge.placeholder",
        "io.github.agenticstiger.forge.data-rule",
        "io.github.agenticstiger.costs",
        "com.example.privacy",
        "org.example.forge.profiles",
        "io.github.agenticstiger.flux.masking",
        "io.github.agenticstiger.command-center.consumers",
    ],
)
def test_another_name_is_passed_over_as_fluid_lets_a_tool_do(name: str) -> None:
    new = _contract({"extensions": {name: {}}})

    assert ext.misnamed(new) == []
    assert ext.for_engines(new) is new


@pytest.mark.parametrize("name", ["packaging", "operation", "streams2", "alerts", "contracts"])
def test_a_name_of_forge_that_says_nothing_of_protection_is_told(name: str) -> None:
    new = _contract({"extensions": {f"io.github.agenticstiger.forge.{name}": {"note": 1}}})

    assert ext.misnamed(new) == [] and len(ext.unread(new)) == 1
    assert ext.for_engines(new) is new


@pytest.mark.parametrize(
    "name, ours",
    [
        ("org.example.privacy", ext.PRIVACY),
        ("io.github.agenticstiger.flux.masking", ext.PRIVACY),
        ("io.github.agenticstiger.flux.privacy", ext.PRIVACY),
        ("io.github.agenticstiger.command-center.clearance", ext.PRIVACY),
        ("io.github.agenticstiger.command-center.consumers", ext.PRIVACY),
        ("io.github.agenticstiger.flux.profiles", ext.PROFILES),
        ("org.example.forge.privacy", ext.PRIVACY),
        ("com.acme.privacy-rules.v2", ext.PRIVACY),
        ("org.example.profiles", ext.PROFILES),
        ("org.example.profile", ext.PROFILES),
    ],
)
def test_an_extension_of_somebody_else_that_is_named_for_protection_is_told(
    name: str, ours: str
) -> None:
    """A tool may pass over it, and the author may have meant the one of Forge: said where the
    object has none of ours, and refused nowhere."""
    new = _contract({"extensions": {name: {"masking": []}}})

    ((path, said),) = ext.unread(new)

    assert path == ("exposes", 0, "extensions", name) and said.endswith(f"write {ours}.")
    assert ext.misnamed(new) == [] and ext.for_engines(new) is new
    assert ext.unread({**new, "fluidVersion": "0.7.7"}) == []
    new["exposes"][0]["extensions"][ours] = {"contributorKey": ["a"]}
    assert ext.unread(new) == []
    binding = _contract({"binding": {"extensions": {name: {}}}})
    assert ext.unread(binding) == [], "ours has no place at a binding"
    assert len(ext.unread(_contract({}, consumers=[{"extensions": {name: {}}}]))) == (
        ours == ext.PRIVACY
    )


@pytest.mark.parametrize("value", [None, [], ["a"], "a text", 0])
def test_extensions_that_are_no_object_are_refused_wherever_one_may_stand(value: Any) -> None:
    held = {"extensions": value}
    column = {"name": "a", "fields": [{"name": "b", **held}]}
    for new, at in (
        (_contract({}, **held), ""),
        (_contract(held), "/exposes/0"),
        (_contract({"binding": held}), "/exposes/0/binding"),
        (_contract({"contract": {"schema": [column]}}), "/exposes/0/contract/schema/0/fields/0"),
        (_contract({}, consumers=[held]), "/consumers/0"),
        (_contract({}, consumes=[held]), "/consumes/0"),
        (_contract({}, builds=[held]), "/builds/0"),
    ):
        assert _refused(new).startswith(f"{at}/extensions: this is an object")
        assert ext.as_written(ext.for_findings(new)) == new
        older = {**new, "fluidVersion": "0.7.7"}
        assert ext.for_engines(older) is older


def test_a_refusal_cuts_a_name_that_is_too_long_to_read() -> None:
    new = _contract({"extensions": {RULES: {"a" * 300_000: 1}}})

    with pytest.raises(ext.ExtensionNotRead) as caught:
        ext.for_engines(new)

    assert len(str(caught.value)) < 500 and "(300000 characters)" in str(caught.value)
    assert caught.value.path[-1] == "a" * 300_000


@pytest.mark.parametrize("seed", range(40))
def test_a_piece_of_the_form_for_the_engines_goes_back_too(seed: int) -> None:
    """A step of a plan repeats an output or a column: no mark and no part may stay in it."""
    new = _new(seed)
    read = ext.for_engines(new)

    steps = [{"op": "make", "expose": copy.deepcopy(e), "n": 1} for e in read["exposes"]]

    assert ext.as_written(steps) == [{"op": "make", "expose": e, "n": 1} for e in new["exposes"]]
    assert ext.READ_MARK not in json.dumps(ext.as_written(steps))


def _contract(expose: Dict[str, Any], **more: Any) -> Dict[str, Any]:
    return {"fluidVersion": PREVIEW, "id": "library.loans", "exposes": [expose], **more}


CONDITION = {"id": "ok", "type": "condition", "check": "loan_id > 0"}


@pytest.mark.parametrize(
    "shape",
    [
        {},
        {"dq": {}},
        {"dq": {"rules": []}},
        {"dq": {"monitoring": {"enabled": True}}},
        {"schema": []},
    ],
    ids=str,
)
def test_an_empty_object_of_the_author_stays(shape: Dict[str, Any]) -> None:
    content = {"conditions": [CONDITION], "invariants": []}
    for expose in ({"contract": shape}, {} if not shape else {"contract": shape}):
        new = _contract({**expose, "extensions": {RULES: content}})
        read = ext.for_engines(new)
        assert read["exposes"][0]["contract"]["dq"]["rules"] == [CONDITION]
        assert ext.as_written(read) == new


def test_an_object_that_two_outputs_share_is_changed_in_one() -> None:
    """A YAML alias makes one object of two places; the rules belong to one of them."""
    new = yaml.safe_load(f"""
fluidVersion: {PREVIEW}
exposes:
  - exposeId: loans
    contract: &shape {{schema: [{{name: loan_id, type: integer}}], dq: {{rules: []}}}}
    extensions: {{{RULES}: {{conditions: [{{id: ok, type: condition, check: loan_id > 0}}]}}}}
  - exposeId: returns
    contract: *shape
""")
    read = ext.for_engines(new)
    assert [len(e["contract"]["dq"]["rules"]) for e in read["exposes"]] == [1, 0]
    assert ext.as_written(read) == new


def test_places_say_where_each_rule_stands() -> None:
    core = [{"id": "a", "type": "uniqueness"}, {"id": "b", "type": "uniqueness"}]
    ours = [{**CONDITION, "id": "x"}, {**CONDITION, "id": "y"}]
    content = {"conditions": ours, "conditionPositions": [3, 0]}
    new = _contract({"contract": {"dq": {"rules": core}}, "extensions": {RULES: content}})
    read = ext.for_engines(new)
    assert [r["id"] for r in read["exposes"][0]["contract"]["dq"]["rules"]] == ["y", "a", "b", "x"]
    assert ext.as_written(read) == new


def _refused(new: Dict[str, Any]) -> str:
    with pytest.raises(ext.ExtensionNotRead) as caught:
        ext.for_engines(new)
    return str(caught.value)


_HERE = f"/exposes/0/extensions/{RULES}"


@pytest.mark.parametrize(
    "content, said",
    [
        ([], f"{_HERE}: an extension is an object"),
        ({"invariant": []}, f"{_HERE}/invariant: this extension has no such member here"),
        ({"identifierFormat": []}, f"{_HERE}/identifierFormat: this extension has no such member"),
        ({"conditions": {}}, f"{_HERE}/conditions: this is a list"),
        ({"conditions": [{"type": "uniqueness"}]}, f"{_HERE}/conditions/0: only entries of type"),
        ({"conditionPositions": [0]}, f"{_HERE}/conditions: this is a list"),
        ({"conditions": [CONDITION], "conditionPositions": []}, f"{_HERE}/conditionPositions: "),
        ({"conditions": [CONDITION], "conditionPositions": [True]}, "a whole number from 0 on"),
        ({"conditions": [CONDITION], "conditionPositions": [3]}, "the list has only 2 entries"),
        ({"conditions": [CONDITION] * 2, "conditionPositions": [1, 1]}, "one place for each"),
        ({"lifecycle": {"member": {}}}, f"{_HERE}/lifecycle/member: no entry has this name"),
        ({"lifecycle": {"loan": {}}}, f"{_HERE}/lifecycle/loan: 2 entries have this name"),
        ({"lifecycle": []}, f"{_HERE}/lifecycle: this is an object"),
        ({"minChildren": {"branch": 1}}, "one at the old place too, semantics.relationships[]"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_what_has_no_place_is_refused(content: Any, said: str) -> None:
    semantics = {
        "entities": [{"name": "loan"}, {"name": "loan"}],
        "relationships": [{"name": "branch", "minChildren": 1}],
    }
    shape = {"dq": {"rules": [{"id": "a", "type": "uniqueness"}]}}
    expose = {"contract": shape, "semantics": semantics, "extensions": {RULES: content}}
    assert said in _refused(_contract(expose))


@pytest.mark.parametrize(
    "shape", [{"invariants": []}, {"dq": {"rules": [CONDITION]}}], ids=["invariants", "condition"]
)
def test_a_part_in_both_places_is_refused(shape: Dict[str, Any]) -> None:
    content = {"invariants": [], "conditions": [{**CONDITION, "id": "other"}]}
    said = _refused(_contract({"contract": shape, "extensions": {RULES: content}}))
    assert "the contract has one at the old place too" in said


@pytest.mark.parametrize("shape", [{"dq": None}, {"dq": {"rules": {}}}, {"dq": []}], ids=str)
def test_a_place_that_cannot_take_the_part_is_refused(shape: Dict[str, Any]) -> None:
    said = _refused(_contract({"contract": shape, "extensions": {RULES: {"conditions": []}}}))
    assert "of this output cannot take it" in said


OURS: Dict[str, Any] = {"extensions": {RULES: {"invariants": []}}}


@pytest.mark.parametrize(
    "new",
    [
        _contract({}, **OURS),
        _contract({"binding": OURS}),
        _contract({}, builds=[OURS]),
        _contract({}, build=OURS),
        _contract({}, consumes=[OURS]),
        _contract({}, consumers=[OURS]),
        _contract({"contract": {"schema": [{"fields": [OURS]}]}}),
    ],
    ids=["contract", "binding", "builds", "build", "consumes", "consumers", "column"],
)
def test_an_extension_at_the_wrong_place_is_refused(new: Dict[str, Any]) -> None:
    said = _refused(new)
    assert "has no meaning at this place" in said or "has no such member here" in said


@pytest.mark.parametrize("version", ["0.7.7", "0.7.5", None, "", 7, "soon"], ids=str)
def test_an_older_contract_is_left_alone(version: Any) -> None:
    contract = {**_contract({**OURS}), "fluidVersion": version}
    assert ext.for_engines(contract) is contract
    assert ext.as_written(contract) is contract


@pytest.mark.parametrize("value", [None, [], "text", {"exposes": None}, {"exposes": [None, 3]}])
def test_what_is_no_contract_passes(value: Any) -> None:
    for given in (value, {"fluidVersion": PREVIEW, **value} if isinstance(value, dict) else value):
        assert ext.for_engines(given) == given and ext.as_written(given) == given


def test_a_name_that_two_entries_have_keeps_the_part_where_it_is() -> None:
    entities: List[Dict[str, Any]] = [
        {"name": "loan", "lifecycle": {"activation": "a"}},
        {"name": "loan"},
        {"lifecycle": {"activation": "b"}},
    ]
    old = {"fluidVersion": "0.7.7", "exposes": [{"semantics": {"entities": entities}}]}
    new, left = ext.into_extensions(old)
    assert new == old
    assert [where for where, _why in left] == [
        "/exposes/0/semantics/entities/0/lifecycle",
        "/exposes/0/semantics/entities/2/lifecycle",
    ]


@pytest.mark.parametrize("seed", range(40))
def test_a_move_says_where_a_part_stood_and_where_it_stands(seed: int) -> None:
    old = _old(seed)
    new, left = ext.into_extensions(old)

    found = ext.moves(old)

    for move in found:
        assert _at(new, (*move.owner, *move.target)) == _at(old, move.source)
    assert ext.moves(new) == [] and left == []
    assert set(ext.places(new)) == {(*move.owner, *move.target[:2]) for move in found}


def test_a_part_that_has_to_stay_is_no_move() -> None:
    """Two entities with one name: :func:`into_extensions` leaves the life cycle of both."""
    entity = {"name": "card", "type": "natural", "lifecycle": {"activation": "since"}}
    old = _contract({"semantics": {"entities": [entity, entity]}}, fluidVersion="0.7.7")

    assert len(ext.into_extensions(old)[1]) == 2 and ext.moves(old) == []


def test_the_table_says_from_which_version_the_parts_are() -> None:
    assert ext.moved_from() == "0.7.7"
