# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The parts of FLUID 0.7.7 that are tools, where a 0.8.0 contract still writes them.

In 0.8.0 such a part belongs into an extension; this package reads those of
:mod:`fluid_build._forge_extensions`. Most of the old places are refused by the 0.8.0 schema. A
few stand in objects that take any member, so the schema accepts them and Forge would act on
them. Both kinds are refused here, in the same words. Standard library only, as
:mod:`fluid_build._schema_versions`, which asks this module for a contract of 0.8.0.
"""

from __future__ import annotations

from typing import Any, Iterator, List, Mapping, Tuple

from ._schema_versions import at_least

#: The first version in which these parts have left the contract.
SINCE = "0.8.0-preview"

Path = Tuple[Any, ...]

#: Each old place, ``*`` for every item of a list, and what stands there.
_MEMBERS = {
    "alerts": "alerts",
    "privacy": "the privacy policy",
    "builds/*/properties/package": "a Spark package",
    "builds/*/properties/stream": "a Kafka stream",
    "builds/*/properties/mapping": "record mapping",
    "builds/*/properties/parameters/spark": "Spark settings",
    "builds/*/properties/parameters/flink/management": "a managed Flink job",
    "builds/*/properties/sink/changes": "change handling of a sink",
    "builds/*/execution/runtime/resources/computeClass": "a compute class",
    "builds/*/execution/orchestration/airflow/poolPerOutputTable": "Airflow pools",
    "builds/*/execution/orchestration/airflow/taskRunner": "an Airflow task runner",
    "orchestration/airflow/poolPerOutputTable": "Airflow pools",
    "orchestration/airflow/taskRunner": "an Airflow task runner",
    "consumers/*/audience": "the audience of a consumer",
    "consumers/*/clearance": "the clearance of a consumer",
    "exposes/*/producer": "the producer of an output",
    "exposes/*/profile": "an exposure profile",
    "exposes/*/iceberg/maintenance": "upkeep of Iceberg tables",
    "exposes/*/binding/properties/registry": "a schema registry",
    "exposes/*/contract/invariants": "invariants",
    "exposes/*/contract/dq/rules/*/check": "the condition of a quality rule",
    "exposes/*/contract/dq/rules/*/group": "a quality rule over groups of rows",
    "exposes/*/contract/dq/rules/*/when": "the filter of a quality rule",
    "exposes/*/policy/privacy/contributorKey": "the contributor key",
    "exposes/*/policy/privacy/perturbation": "perturbation of values",
    "exposes/*/policy/privacy/sensitiveSums": "the protection of sensitive sums",
    "exposes/*/semantics/entities/*/lifecycle": "the life cycle of an entity",
    "exposes/*/semantics/relationships/*/minChildren": "the fewest children of a relationship",
}
#: The containers 0.7.7 added under ``packaging``: in 0.8.0 the object takes any name.
_CONTAINERS = (
    "athenaWorkgroup",
    "emrApplication",
    "kmsKey",
    "lfTagVocabulary",
    "mwaaEnvironment",
    "schemaRegistry",
)
for _name in _CONTAINERS:
    _MEMBERS[f"packaging/containers/{_name}"] = f"the {_name} container"
    _MEMBERS[f"exposes/*/binding/packaging/containers/{_name}"] = f"the {_name} container"
# A legacy ``build:`` holds what an item of ``builds`` holds.
_MEMBERS.update(
    {
        f"build/{place[len('builds/*/') :]}": name
        for place, name in list(_MEMBERS.items())
        if place.startswith("builds/*/")
    }
)

#: The old places that stand in an object the 0.8.0 schema lets take any member (``packaging.
#: containers`` takes any name). The specification gives such a part no meaning, only advice, so
#: the check of a contract (``FluidSchemaManager.validate_contract``) accepts it and judges the
#: rest without it. ``fluid validate`` and every command that acts refuse it like the others.
_ADVISED_PLACES = (
    "builds/*/properties/parameters/spark",
    "builds/*/properties/parameters/flink/management",
    "builds/*/execution/runtime/resources/computeClass",
    "builds/*/execution/orchestration/airflow/poolPerOutputTable",
    "builds/*/execution/orchestration/airflow/taskRunner",
    "orchestration/airflow/poolPerOutputTable",
    "orchestration/airflow/taskRunner",
    "exposes/*/iceberg/maintenance",
    "exposes/*/binding/properties/registry",
    "exposes/*/binding/properties/topic",
    *(f"packaging/containers/{name}" for name in _CONTAINERS),
    *(f"exposes/*/binding/packaging/containers/{name}" for name in _CONTAINERS),
)
_ADVISED = frozenset(_ADVISED_PLACES) | {
    place.replace("builds/*/", "build/", 1) for place in _ADVISED_PLACES
}

#: Members of a column, at whatever depth of a schema it stands.
_COLUMN_MEMBERS = {
    "identifierFormat": "the format of an identifier",
    "placeholders": "placeholder rules",
    "protobuf": "Protobuf field numbers",
    "sharedAttribute": "a shared attribute",
}

#: A value that asks for a tool, where the member itself stays.
_VALUES = {
    "exposes/*/kind": (("data_profile",), "a data profile output"),
    "exposes/*/contract/dq/rules/*/type": (("condition",), "a condition rule"),
    "exposes/*/policy/privacy/masking/*/strategy": (
        ("permute", "scale", "shift"),
        "perturbation of values",
    ),
}


def _at(node: Any, names: List[str], path: Path = ()) -> Iterator[Tuple[Path, Any]]:
    """Every value of ``node`` at ``names``, with its path."""
    if not names:
        yield path, node
        return
    name, rest = names[0], names[1:]
    if name == "*":
        if isinstance(node, list):
            for index, item in enumerate(node):
                yield from _at(item, rest, (*path, index))
    elif isinstance(node, Mapping) and name in node:
        yield from _at(node[name], rest, (*path, name))


def _columns(columns: Any, path: Path) -> Iterator[Tuple[Path, str]]:
    """The tool members of ``columns`` and of the columns nested in them."""
    if not isinstance(columns, list):
        return
    pending = [(column, (*path, index)) for index, column in enumerate(columns)]
    while pending:
        node, where = pending.pop(0)
        if not isinstance(node, Mapping):
            continue
        for member, name in _COLUMN_MEMBERS.items():
            if member in node:
                yield (*where, member), name
        fields = node.get("fields")
        if isinstance(fields, list):
            pending.extend((item, (*where, "fields", i)) for i, item in enumerate(fields))
        pending.extend(
            (node[key], (*where, key)) for key in ("element", "key", "value") if key in node
        )


def _kafka_topics(contract: Mapping[str, Any]) -> Iterator[Tuple[Path, str]]:
    """``binding.properties.topic`` of a Kafka topic expose: what Forge creates a topic from."""
    for path, binding in _at(contract, ["exposes", "*", "binding"]):
        properties = binding.get("properties") if isinstance(binding, Mapping) else None
        if isinstance(properties, Mapping) and "topic" in properties:
            # As ``iac.kafka_topics.is_kafka_topic`` reads it, which the import rules keep out
            # of reach from here: a test holds the two together.
            platform = str(binding.get("platform") or "").strip().lower()
            if platform == "kafka" and binding.get("format") == "kafka_topic":
                yield (*path, "properties", "topic"), "a Kafka topic's settings"


def tool_parts(contract: Any) -> List[Tuple[Path, str]]:
    """The path and the name of each tool part a contract of 0.8.0 writes at its old place."""
    if not isinstance(contract, Mapping) or not at_least(contract.get("fluidVersion"), SINCE):
        return []
    found = [
        (path, name)
        for place, name in _MEMBERS.items()
        for path, _value in _at(contract, place.split("/"))
    ]
    for path, columns in _at(contract, ["exposes", "*", "contract", "schema"]):
        found.extend(_columns(columns, path))
    for place, (values, name) in _VALUES.items():
        found.extend(
            (path, name) for path, value in _at(contract, place.split("/")) if value in values
        )
    found.extend(_kafka_topics(contract))
    return sorted(found, key=lambda part: [str(step).zfill(6) for step in part[0]])


def pointer(path: Path) -> str:
    """``path`` as a JSON Pointer."""
    return "".join(f"/{str(step).replace('~', '~0').replace('/', '~1')}" for step in path)


def message(contract: Mapping[str, Any], path: Path, name: str) -> str:
    """What a person reads about one part: where it stands, why it is refused, what to do."""
    from ._forge_extensions import place_in_extension

    version = str(contract.get("fluidVersion"))[:64]
    stands = place_in_extension(contract, path)
    if stands is not None:
        extension, place = stands
        return (
            f"{pointer(path)}: in fluidVersion {version} this part ({name}) stands in the "
            f"extension {extension}, at {pointer(place)}."
        )
    what = f"this part ({name}) has no place here in fluidVersion {version}"
    if _is_changes(path):
        # One text for a sink that names ``changes`` and for one that needs it and cannot:
        # :mod:`fluid_build.build_runners._sink_changes` reports the second.
        what = (
            "this version of Forge cannot apply changes to a table (sink.changes) for "
            f"fluidVersion {version} yet"
        )
    return (
        f"{pointer(path)}: {what}. It comes back as an extension of Forge, which this version "
        "does not read yet. Until then keep the contract on fluidVersion 0.7.7, where "
        "everything works as before."
    )


def _is_changes(path: Path) -> bool:
    return path[-2:] == ("sink", "changes")


def refusal(contract: Mapping[str, Any]) -> str:
    """Why no command acts on ``contract`` because of these parts, or ``""``."""
    parts = tool_parts(contract)
    said = [message(contract, path, name) for path, name in parts[:5]]
    if len(parts) > len(said):
        said.append(f"{len(parts) - len(said)} more parts stand at old places.")
    return " ".join(said)


def _without(node: Any, paths: List[Path]) -> Any:
    """``node`` without what stands at ``paths``; only the objects on the way are copied."""
    here = {path[0] for path in paths if len(path) == 1}
    below: dict = {}
    for path in paths:
        if len(path) > 1:
            below.setdefault(path[0], []).append(path[1:])
    if isinstance(node, Mapping):
        return {
            key: _without(value, below[key]) if key in below else value
            for key, value in node.items()
            if key not in here
        }
    return [_without(value, below[i]) if i in below else value for i, value in enumerate(node)]


def schema_errors(validator: Any, contract: Any) -> List[Any]:
    """``validator``'s errors on ``contract``, without the raw ones of a tool part.

    Each part is reported in its own words (:func:`message`), so the schema judges the contract
    without it. A member that is then missing is no second finding: one beside the part (a
    build's ``sql`` beside its ``stream``), or the ``requiredExtensions`` that 0.8.0 asks for
    where no ``sql`` is left. A value of :data:`_VALUES` goes the same way.
    """
    parts = tool_parts(contract)
    if not parts:
        return list(validator.iter_errors(contract))
    paths = [path for path, _name in parts]
    parents = {path[:-1] for path in paths}

    def follows(error: Any) -> bool:
        if error.validator != "required":
            return False
        where = tuple(error.absolute_path)
        return where in parents or (not where and "requiredExtensions" in error.validator_value)

    return [e for e in validator.iter_errors(_without(contract, paths)) if not follows(e)]


def advised(path: Path) -> bool:
    """Whether the check of a contract accepts the part at ``path`` (:data:`_ADVISED`)."""
    return "/".join("*" if isinstance(step, int) else step for step in path) in _ADVISED


def without_tool_parts(contract: Any) -> Any:
    """``contract`` without its tool parts, for a check that judges the rest of it; ``contract``
    itself when it has none. A ``sink.changes`` stays: without it the rest would be told that
    the sink needs it."""
    paths = [path for path, _name in tool_parts(contract) if not _is_changes(path)]
    return _without(contract, paths) if paths else contract
