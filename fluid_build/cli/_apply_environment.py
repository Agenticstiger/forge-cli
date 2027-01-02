# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Why a plan for an environment can remove the tables of the base contract, and how to keep them.

Up to 0.59.0, ``--env`` applied nothing of a contract's own ``environments`` block. An environment
that is described only there was applied with the base contract, so its state names the tables of
the base contract. Now the entry counts: the next plan makes the tables of the environment and
removes those. The data-loss gate refuses that plan (``_enforce_data_loss_gate``). This module
gives the gate the reason, and the way on that deletes nothing, where the plan itself shows that
it removes them. A later plan that removes a table of the environment is no such case: to move its
state away would leave that table without one.
"""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING, Any, Iterator, List, Mapping, Optional, Tuple

from fluid_build._schema_versions import from_08_on

if TYPE_CHECKING:
    from ._apply_opentofu_engine import StateTarget

#: The members of a location that name something, each with the attributes that hold that name in a
#: resource: one of them is enough, because a ``table_id`` is the name in BigQuery and a number of
#: its own in Databricks. Any other attribute can hold such a word by chance, as a tag does.
_NAMED_BY = (
    (("project",), ("project",)),
    (("catalog", "database"), ("catalog_name",)),
    (("database",), ("database", "database_name")),
    (("dataset",), ("dataset_id",)),
    (("schema",), ("schema", "schema_name")),
    (("bucket",), ("bucket",)),
    (("table", "topic", "bucket"), ("name", "table_id")),
)


def explain(
    args: Any, contract: Mapping[str, Any], target: "StateTarget", shown: Any
) -> Optional[Tuple[str, List[str]]]:
    """``(why, the ways on)`` for the gate's message, or ``None`` when the plan (``shown``, as
    ``tofu show -json`` prints it) removes nothing that is at a place of the base contract and at
    none of the environment's."""
    env = getattr(target, "env", None)
    if not env or not from_08_on(contract.get("fluidVersion")) or not isinstance(shown, Mapping):
        return None
    now = _places(contract)
    before = _places_without_the_environment(args, env)
    if not any(_is_at(held, before) and not _is_at(held, now) for held in _removed(shown)):
        return None
    why = (
        f"these are tables of the base contract: up to forge-cli 0.59.0, --env {env} applied the "
        f"base contract, and nothing of its environments.{env}, which says where this "
        "environment is"
    )
    return why, [
        f"To keep them, move the state of this environment away ({target.location}) and run the "
        f"command again: it makes the tables of {env}, and the old ones stay with their rows. No "
        "state holds them then, until a run without --env takes them over",
        "To delete them with every row, run fluid apply with --allow-data-loss",
    ]


def _removed(shown: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """What each resource held that the plan deletes, one it makes anew at its address too."""
    changes = shown.get("resource_changes")
    for entry in changes if isinstance(changes, list) else []:
        change = entry.get("change") if isinstance(entry, Mapping) else None
        if isinstance(change, Mapping) and "delete" in (change.get("actions") or []):
            if isinstance(change.get("before"), Mapping):
                yield change["before"]


def _is_at(held: Mapping[str, Any], places: List[Mapping[str, Any]]) -> bool:
    """Whether the resource that ``held`` these values is at one of ``places``: some attribute
    says so, and none says another name."""
    for place in places:
        said = []
        for members, attributes in _NAMED_BY:
            named = next((place[member] for member in members if place.get(member)), None)
            names = [str(held[name]).casefold() for name in attributes if held.get(name)]
            if named and names:
                said.append(str(named).casefold() in names)  # a warehouse may fold a name
        if said and all(said):
            return True
    return False


def _places(contract: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    exposes = contract.get("exposes")
    bindings = [
        expose.get("binding")
        for expose in (exposes if isinstance(exposes, list) else [])
        if isinstance(expose, Mapping)
    ]
    locations = [b.get("location") for b in bindings if isinstance(b, Mapping)]
    return [location for location in locations if isinstance(location, Mapping)]


def _places_without_the_environment(args: Any, env: str) -> List[Mapping[str, Any]]:
    """The places of the contract as it is without ``--env``. Empty when its file has no entry
    ``env``, is gone or cannot be read."""
    from fluid_build._contract_loader import resolve_contract_env_templates
    from fluid_build.iac.source import source_contract_file
    from fluid_build.loader import compose_contract, has_environment

    with suppress(Exception):
        for given in (getattr(args, "contract", None), getattr(args, "bundle", None)):
            source = source_contract_file(given)
            if source is not None:
                base = compose_contract(source).document
                if has_environment(base, env):
                    return _places(resolve_contract_env_templates(base))
                break
    return []
