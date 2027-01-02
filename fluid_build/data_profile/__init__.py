# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The data profile output port (``kind: data_profile``, ``RFC-data-profile-port.md``, 0.7.7).

A ``data_profile`` expose publishes aggregate statistics about another expose of the same
contract and never a row. The contract holds only the declaration (its ``profile`` block);
the numbers are written to the port's binding as profile states. :func:`lint_contract` is
the check ``fluid validate`` runs on the declarations: the rules the JSON Schema cannot
state, each naming its field, the rule and the fix, and never a data value.

No third-party import; imported by the commands that read a contract, never by ``fluid --help``.
"""

from __future__ import annotations

from dataclasses import replace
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


def lint_contract(contract: Any) -> List[Finding]:
    """The data profile findings for ``contract``; none below 0.7.7, where the schema
    refuses the kind and the block and says to declare 0.7.7 as the ``fluidVersion``
    (the version rule is the data rules', ``fluid_build.data_rules.rules_apply``)."""
    from fluid_build.data_rules import rules_apply

    if not rules_apply(contract):
        return []
    from fluid_build._forge_extensions import for_engines, written_path

    read = for_engines(contract)
    findings = lint(read)
    if read is contract:  # a command has read the extensions already
        return findings
    return [replace(found, path=written_path(read, found.path)) for found in findings]


def is_profile(expose: Any) -> bool:
    """Whether ``expose`` is a ``kind: data_profile`` expose: its states are written by a
    profile run, never landed by a build, so no build planner or engine models it."""
    from fluid_build._forge_extensions import refuse_unread

    refuse_unread(expose)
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
