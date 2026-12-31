# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The five rules of consistency of FLUID 0.8, which a JSON Schema cannot state.

``problems(contract)`` is for a contract that the schema accepts. It names the
place of each problem and the rule. A contract with a problem is not consistent,
and a tool treats that as an error.

The rules are a part of 0.8, like its schema. A tool goes by the ``fluidVersion``
of the contract: one that says 0.7.6 is checked without them.

The rules look at the contract as it is written. A tool that applies the changes
for an environment checks the result once more.

Taken over from conformance/consistency.py of the FLUID specification, Copyright 2025 The FLUID
Authors, Apache-2.0 (SPDX-License-Identifier: Apache-2.0), rules and
order unchanged: change it there, and then here. Left out is its own comparison of versions:
``fluid_build._spec_results.has_rules`` asks that.

Prior art: some schema languages can state the first two rules, for example
``uniqueKeys`` in json-everything (https://github.com/json-everything/json-everything,
MIT). Few validators know such a keyword, so the rules are code. The OpenAPI
Specification also has rules in its text that its schema cannot state, such as a
unique ``operationId``.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, Tuple

RULES = {
    "output-id": "two outputs have the same exposeId",
    "build-id": "two builds have the same id",
    "build-output": "a build or one of its transformations names an output that the contract does not have",
    "unused-extension": "a required extension is not used anywhere in the contract",
    "open-gap": "an extension stands in for a missing contract or sql, and none of the extensions there is required",
}

Place = Tuple[str, Dict[str, Any]]


def _list(owner: Place, member: str) -> Iterator[Place]:
    """Each object of a list, with its place."""
    where, node = owner
    for i, value in enumerate(node.get(member, [])):
        yield f"{where}/{member}/{i}", value


def _environments(contract: Dict[str, Any]) -> Iterator[Place]:
    for name, value in contract.get("environments", {}).items():
        # In YAML a name can be read as a number, and here it is a text.
        yield "/environments/" + str(name).replace("~", "~0").replace("/", "~1"), value


def _builds(contract: Dict[str, Any]) -> Iterator[Place]:
    if "build" in contract:
        yield "/build", contract["build"]
    yield from _list(("", contract), "builds")


def _same_id(places: List[Place], member: str, rule: str) -> Iterator[Tuple[str, str]]:
    seen = set()
    for where, node in places:
        value = node.get(member)
        if value is not None and value in seen:
            yield f"{where}/{member}", rule
        seen.add(value)


def _columns(nodes: List[Dict[str, Any]]) -> Iterator[Dict[str, Any]]:
    """Each column, and the columns inside of it. A nested type is no column, but its fields are."""
    for node in nodes:
        yield node
        yield from _columns(
            [
                *node.get("fields", []),
                *(node[part] for part in ("element", "key", "value") if part in node),
            ]
        )


def _can_have_extensions(contract: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    """Every object of the contract that may have the member extensions."""
    yield contract
    environments = [node for _, node in _environments(contract)]
    yield from environments
    for owner in [contract, *environments]:
        for _, output in _list(("", owner), "exposes"):
            yield output
            yield output.get("binding", {})
            yield from _columns(
                [column for _, column in _list(("", output.get("contract", {})), "schema")]
            )
    yield from (build for _, build in _builds(contract))
    for member in ("consumes", "consumers"):
        yield from (node for _, node in _list(("", contract), member))


def _found(contract: Dict[str, Any]) -> Iterator[Tuple[str, str]]:
    root = ("", contract)
    outputs = list(_list(root, "exposes"))
    builds = list(_builds(contract))

    for places in [
        outputs,
        *(list(_list(environment, "exposes")) for environment in _environments(contract)),
    ]:
        yield from _same_id(places, "exposeId", "output-id")
    yield from _same_id(builds, "id", "build-id")

    known = {output["exposeId"] for _, output in outputs}
    # The stages of a multi-stage build are left out. A stage can also name what only
    # a later stage reads, and that is no output of the contract.
    for where, node in [
        place for build in builds for place in (build, *_list(build, "transformations"))
    ]:
        for i, name in enumerate(node.get("outputs", [])):
            if name not in known:
                yield f"{where}/outputs/{i}", "build-output"

    required = contract.get("requiredExtensions", [])
    used = {name for node in _can_have_extensions(contract) for name in node.get("extensions", {})}
    for i, name in enumerate(required):
        if name not in used:
            yield f"/requiredExtensions/{i}", "unused-extension"

    gaps = [place for place in outputs if "contract" not in place[1]]
    gaps += [
        (where, build)
        for where, build in builds
        if build.get("pattern") == "embedded-logic"
        and "properties" in build
        and "sql" not in build["properties"]
    ]
    for where, node in gaps:
        if not set(node.get("extensions", {})) & set(required):
            yield f"{where}/extensions", "open-gap"


def problems(contract: Dict[str, Any]) -> List[Dict[str, str]]:
    """Every problem of a valid contract, sorted by the text of the pointer. Empty when it is consistent."""
    return [{"pointer": pointer, "rule": rule} for pointer, rule in sorted(set(_found(contract)))]
