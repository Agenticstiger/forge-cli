# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What an imported contract makes ``fluid apply`` run, said once after the import.

The ODCS files of a bundle can carry a contract's ``builds`` and ``orchestration``, and a bundle
can come from somebody else, so its reader is told that there is something to read first.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from typing import Any, List


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _builds(contract: Mapping[str, Any]) -> List[Any]:
    builds = contract.get("builds")
    found = list(builds) if isinstance(builds, list) else []
    return [*found, contract["build"]] if contract.get("build") else found


def _view_queries(contract: Mapping[str, Any]) -> int:
    """The exposes whose binding holds the SQL of a view that apply creates."""
    from fluid_build.policy._common import list_at, mapping_at

    return sum(
        bool(mapping_at(expose, "binding", "properties").get("query"))
        for expose in list_at(contract, "exposes")
    )


def what_runs(contract: Mapping[str, Any]) -> List[str]:
    """The parts of ``contract`` that run something at ``fluid apply``, each with its count.

    Only names of this module's own go into the text: the document may be anybody's.
    """
    from fluid_build.build_runners._release_kinds import build_kind

    parts: List[str] = []
    builds = _builds(contract)
    if builds:
        # ``embedded-sql-<platform>`` ends in the document's own text.
        kinds = {
            "embedded-sql" if kind.startswith("embedded-sql") else kind
            for kind in map(build_kind, builds)
        }
        parts.append(f"{_count(len(builds), 'build')} ({', '.join(sorted(kinds))})")
    if contract.get("orchestration"):
        parts.append("1 orchestration block")
    overlays = contract.get("environments")
    changed = [
        overlay
        for overlay in (overlays.values() if isinstance(overlays, Mapping) else ())
        if isinstance(overlay, Mapping)
        and what_runs({key: value for key, value in overlay.items() if key != "environments"})
    ]
    if changed:
        parts.append(f"{_count(len(changed), 'environment overlay')} with such blocks")
    queries = _view_queries(contract)
    if queries:
        parts.append(f"{queries} view {'query' if queries == 1 else 'queries'}")
    return parts


def note_what_runs(contract: Mapping[str, Any]) -> None:
    """Say on stderr what the imported ``contract`` brings that runs, if it brings anything.

    Not on stdout: that may be the contract itself.
    """
    parts = what_runs(contract)
    if parts:
        sys.stderr.write(
            f"⚠️  The imported contract brings {', '.join(parts)}. `fluid apply` runs what is in "
            "them: read them before you apply.\n"
        )
