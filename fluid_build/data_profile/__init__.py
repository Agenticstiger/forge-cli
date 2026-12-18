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

from ._lint import KIND, Finding, lint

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


__all__ = ["FIRST_VERSION", "KIND", "Finding", "lint_contract"]
