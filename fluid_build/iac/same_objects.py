# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a plugin's ``same_objects`` finds in a saved plan: the resources the state holds at
an address the module no longer declares, and what must happen to each so that no live object
is destroyed at one address while another declares it."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Tuple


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
