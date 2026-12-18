# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The data profile output port (``kind: data_profile``, ``RFC-data-profile-port.md``, 0.7.7).

A ``data_profile`` expose publishes aggregate statistics about another expose of the same
contract and never a row. The contract holds only the declaration (its ``profile`` block);
the numbers are written to the port's binding as profile states. :func:`lint_contract` is
the check ``fluid validate`` runs on the declarations: the rules the JSON Schema cannot
state, each naming its field, the rule and the fix, and never a data value.

Standard library only, imported by ``fluid validate`` when it runs, never by ``fluid --help``.
"""

from __future__ import annotations

from typing import Any, List, Mapping

from ._lint import (
    KIND,
    PROFILE_BINDING_KEYS,
    PROFILE_FORMATS,
    PROFILE_LOCATION_KEYS,
    PROFILE_PLATFORMS,
    Finding,
    lint,
    provider_refusals,
)

#: The first schema that carries the kind (a preview: ``PREVIEW_VERSIONS``).
FIRST_VERSION = (0, 7, 7)


def _version(contract: Mapping[str, Any]) -> tuple:
    parts = str(contract.get("fluidVersion") or "").strip().split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return ()
    return tuple(int(part) for part in parts)


def lint_contract(contract: Any) -> List[Finding]:
    """The data profile findings for ``contract``; none below 0.7.7, where the schema
    refuses the kind and the block and says to declare 0.7.7 as the ``fluidVersion``."""
    if not isinstance(contract, Mapping):
        return []
    version = _version(contract)
    if not version or version < FIRST_VERSION:
        return []
    return lint(contract)


def is_profile(expose: Any) -> bool:
    """Whether ``expose`` is a ``kind: data_profile`` expose: its states are written by a
    profile run, never landed by a build, so no build planner or engine models it."""
    return isinstance(expose, Mapping) and expose.get("kind") == KIND


def without_profiles(contract: Any) -> Any:
    """``contract`` with its ``kind: data_profile`` exposes left out, for a code path that
    models the rows a build writes; the same object when it holds none."""
    if not isinstance(contract, Mapping):
        return contract
    exposes = contract.get("exposes")
    if not isinstance(exposes, list) or not any(is_profile(e) for e in exposes):
        return contract
    return {**contract, "exposes": [e for e in exposes if not is_profile(e)]}


__all__ = [
    "FIRST_VERSION",
    "KIND",
    "PROFILE_BINDING_KEYS",
    "PROFILE_LOCATION_KEYS",
    "PROFILE_FORMATS",
    "PROFILE_PLATFORMS",
    "Finding",
    "provider_refusals",
    "is_profile",
    "lint_contract",
    "without_profiles",
]
