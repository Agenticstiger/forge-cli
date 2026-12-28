# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One live object, two addresses: no plan destroys it at one and declares it at the other.

OpenTofu orders a destroy and a create at two addresses in no way, so the destroy can take
what the create has just made; when the state holds both addresses it skips a ``moved``
block and plans the destroy alone. The plugin reads the saved plan and says what must become
of each resource whose address the module no longer declares (``same_objects``,
:class:`~fluid_build.iac.same_objects.SameObjects`). When the plan does otherwise it is made
again with a ``moved`` or a ``removed`` block for each, for this run only: the pattern of
:mod:`._apply_table_hold`. What the plugin cannot decide, and a plan that still does
otherwise, are refused.

``fluid apply`` (its dry run and the apply after a build too) and ``fluid plan --tofu`` run
it in the engine's ``_plan_holding_tables``, ``fluid diff`` and ``fluid verify
--state-drift`` in ``_diff_state``. ``fluid apply plan.json`` makes no plan of its own, so
it only refuses.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

from fluid_build._contract_loader import CLIError
from fluid_build.cli.console import cprint_literal
from fluid_build.iac.module import write_module
from fluid_build.iac.same_objects import SameObjects
from fluid_build.util.excerpt import excerpt

from ._logging import info


def may_find(plugin: Any, removals: Iterable[Tuple[str, str]]) -> bool:
    """Does the plan destroy or replace a resource of a type the plugin compares?
    ``removals`` are its ``(address, type)`` pairs."""
    types = getattr(plugin, "same_object_types", None) or ()
    return callable(getattr(plugin, "same_objects", None)) and any(
        kind in types for _address, kind in removals
    )


def found(plugin: Any, shown: Any) -> SameObjects:
    """What the plan, as ``tofu show -json`` prints it, must do. What cannot be decided is
    refused here."""
    find = getattr(plugin, "same_objects", None)
    if not callable(find) or not isinstance(shown, Mapping):
        return SameObjects()
    pairs = find(shown)
    if not isinstance(pairs, SameObjects):
        return SameObjects()
    if pairs.uncertain:
        raise _refused(
            "one live object has two addresses, and the plan does not show which one it "
            "belongs to: " + "; ".join(pairs.uncertain),
            pairs.uncertain,
        )
    return pairs


def readable(shown: Any) -> None:
    """A plan that removes such a resource must be readable, to know that nothing else of it
    declares the same object."""
    if not isinstance(shown, Mapping):
        raise _refused("the plan removes access resources and could not be read back", ())


def follow(module_path: Path, pairs: SameObjects) -> bool:
    """Write the ``moved`` and ``removed`` blocks that make the plan do what ``pairs`` says
    into the module at ``module_path``. Returns whether there was anything to change."""
    if not pairs:
        return False
    document = json.loads(module_path.read_text(encoding="utf-8"))
    # The state decides, not the module's own blocks: none of them says anything about an
    # address of ``pairs``, and none moves to one that ``pairs`` moves to.
    decided = {_resource(a) for a in (*pairs.moved, *pairs.forgotten, *pairs.destroyed)}
    taken = {_resource(address) for address in pairs.moved.values()}
    document["moved"] = [
        block
        for block in document.get("moved") or []
        if _resource(str(block.get("from"))) not in decided
        and _resource(str(block.get("to"))) not in taken
    ] + [{"from": old, "to": new} for old, new in sorted(pairs.moved.items())]
    removed = list(document.get("removed") or [])
    listed = {str(block.get("from")) for block in removed}
    # OpenTofu takes a whole resource here, never one instance of it, and no address twice.
    document["removed"] = removed + [
        {"from": address, "lifecycle": {"destroy": False}}
        for address in sorted({_resource(old) for old in pairs.forgotten} - listed)
    ]
    for key in ("moved", "removed"):
        if not document[key]:
            del document[key]
    write_module(module_path, json.dumps(document, indent=2))
    return True


def _resource(address: str) -> str:
    """The resource of an address, without the ``[0]`` of an instance."""
    return address.split("[", 1)[0]


def check(plugin: Any, shown: Any) -> None:
    """The plan must do what :func:`found` says, and must be readable to say so."""
    readable(shown)
    left = found(plugin, shown)
    if left:
        pairs = {**left.moved, **left.forgotten}
        raise _refused(
            "the plan can destroy a live object at one address while another declares it: "
            + "; ".join(f"{excerpt(old)} and {excerpt(new)}" for old, new in sorted(pairs.items())),
            sorted(pairs),
        )


def say(logger: logging.Logger, pairs: SameObjects) -> None:
    """Name what the run forgets: the state held one object twice."""
    for old, new in sorted(pairs.forgotten.items()):
        cprint_literal(
            f"  state:       forgets {excerpt(old)}, nothing destroyed: {excerpt(new)} is the "
            "same live object",
            soft_wrap=True,
        )
    if pairs:
        info(
            logger,
            "state_follows_same_objects",
            moved=dict(pairs.moved),
            forgotten=dict(pairs.forgotten),
        )


def moves_in(shown: Any) -> List[Tuple[str, str]]:
    """The ``(old, new)`` addresses of what a saved plan moves in the state."""
    changes = shown.get("resource_changes") if isinstance(shown, Mapping) else None
    return [
        (str(change["previous_address"]), str(change.get("address") or ""))
        for change in changes or []
        if isinstance(change, Mapping) and change.get("previous_address")
    ]


def say_moves(moves: Iterable[Tuple[str, str]]) -> None:
    """List what the plan moves: new names in the state. A move changes nothing in the cloud
    by itself; what else the plan does is in its counts."""
    listed = sorted(set(moves))
    if not listed:
        return
    cprint_literal(
        f"  moved:       {len(listed)} resource(s) have a new address in the state; the move "
        "itself changes nothing in the cloud:"
    )
    for old, new in listed:
        cprint_literal(f"                 {excerpt(old)} -> {excerpt(new)}", soft_wrap=True)


def _refused(error: str, details: Sequence[str]) -> CLIError:
    context: Dict[str, Any] = {
        "error": f"{error}; nothing was applied",
        "addresses": list(details),
        "remediation": [
            "For a saved plan, make it again: `fluid plan --tofu`",
            "Otherwise look at both in the live service. A grant stays live when its address "
            "leaves the state, and nothing revokes it later. So first revoke there each "
            "permission and column that the contract does not give its principal on that table",
            "Then take the address the contract no longer declares out of the state with "
            "`tofu state rm`, which revokes nothing, and run the command again",
        ],
    }
    return CLIError(1, "same_object_destroyed", context)
