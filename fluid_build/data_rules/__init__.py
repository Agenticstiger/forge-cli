# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Rules about valid data in a FLUID contract (``RFC-data-rules.md``, schema 0.7.7).

``exposes[].contract.invariants[]`` (checks, derived columns, summaries,
functional dependencies, each with a band of violating rows), the dq rules of
``type: condition`` (a check, with a share of satisfying rows and groups of rows), and the column and
relationship keys ``identifierFormat``, ``placeholders``, ``sharedAttribute`` and
``sharedColumns``. :func:`lint_contract` is the v1 validator lint that
``fluid validate`` runs; :mod:`fluid_build.data_rules._masks` compiles the
identifier formats into the one regex every consumer matches.

Standard library only (with :mod:`fluid_build.fluid_sql`), imported by
``fluid validate`` when it runs, never by ``fluid --help``.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, List, Mapping

from .._schema_versions import at_least
from ._lint import Finding, lint

#: The first schema that carries these fields.
FIRST_VERSION = "0.7.7"


def rules_apply(contract: Any) -> bool:
    """Whether ``contract`` declares a schema (0.7.7 or later) that carries these fields."""
    return isinstance(contract, Mapping) and at_least(contract.get("fluidVersion"), FIRST_VERSION)


def lint_contract(contract: Mapping[str, Any]) -> List[Finding]:
    """The data-rules findings for ``contract``; none below 0.7.7, where the schema
    refuses the fields and says to declare 0.7.7 as the ``fluidVersion``. From 0.8 on the rules
    are read from Forge's extension, and a finding names its place there.

    Raises:
        ExtensionNotRead: the extension holds something that cannot be read.
    """
    from .._forge_extensions import for_engines, written_path

    if not rules_apply(contract):
        return []
    read = for_engines(contract)
    findings = lint(read)
    if read is contract:  # a command has read the extensions already
        return findings
    from .. import _written_places

    return [
        replace(
            found,
            label=_written_places.text(found.label, read),
            path=written_path(read, found.path),
            message=_written_places.text(found.message, read),
            fix=_written_places.text(found.fix, read),
        )
        for found in findings
    ]


__all__ = ["FIRST_VERSION", "Finding", "lint_contract", "rules_apply"]
