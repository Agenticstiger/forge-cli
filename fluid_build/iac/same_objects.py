# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a plugin's ``same_objects`` finds in a saved plan: the resources the state holds at
an address the module no longer declares, and what must happen to each so that no live object
is destroyed at one address while another declares it."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Collection, Dict, List, Mapping, Optional, Tuple


@dataclass(frozen=True)
class SameObjects:
    """``moved`` is ``{address in the state: address that declares its object}``; a ``moved``
    block keeps the object. ``forgotten`` is the same for an object the declaring address has
    already, where OpenTofu skips a move: a ``removed`` block with ``destroy = false`` keeps
    it. ``destroyed`` are the addresses whose object nothing declares.

    ``settled``: the plan does all of this as it is. ``uncertain`` names, one line each, what
    cannot be decided from the plan."""

    moved: Dict[str, str] = field(default_factory=dict)
    forgotten: Dict[str, str] = field(default_factory=dict)
    destroyed: Tuple[str, ...] = ()
    settled: bool = True
    uncertain: Tuple[str, ...] = ()

    def __bool__(self) -> bool:
        """Is there anything the plan does not do as it is?"""
        return bool(self.uncertain) or not self.settled


@dataclass(frozen=True)
class Held:
    """One resource of the state, as the plan finds it."""

    kind: str
    values: Mapping[str, Any]
    #: Where the plan has it: its new address, ``None`` when it is destroyed or forgotten.
    now: Optional[str]
    forgotten: bool
    #: The module declares nothing at its address in the state, so it can be moved or
    #: forgotten.
    free: bool


#: ``{address: (type, values)}``.
Declared = Dict[str, Tuple[str, Mapping[str, Any]]]


def read_plan(plan: Mapping[str, Any], types: Collection[str]) -> Tuple[Dict[str, Held], Declared]:
    """``({address in the state: what it holds}, {address: what the module declares})`` of
    the resources of ``types`` in a saved plan."""
    held: Dict[str, Held] = {}
    declared: Declared = {}
    for change in plan.get("resource_changes") or []:
        if not isinstance(change, Mapping) or change.get("type") not in types:
            continue
        detail = change.get("change")
        if not isinstance(detail, Mapping) or change.get("mode", "managed") != "managed":
            continue
        actions = [str(action) for action in detail.get("actions") or []]
        address, kind = str(change.get("address") or ""), str(change["type"])
        before, after = detail.get("before"), detail.get("after")
        leaves = actions in (["delete"], ["forget"])
        if not leaves and isinstance(after, Mapping):
            declared[address] = (kind, after)
        if not isinstance(before, Mapping):
            continue
        origin = str(change.get("previous_address") or address)
        held[origin] = Held(
            kind=kind,
            values=before,
            now=None if leaves else address,
            forgotten=actions == ["forget"],
            # A ``count`` that became 0 leaves the resource declared: OpenTofu refuses to
            # move or forget it.
            free=(
                change.get("action_reason") in (None, "delete_because_no_resource_config")
                if leaves
                else origin != address
            ),
        )
    return held, declared
