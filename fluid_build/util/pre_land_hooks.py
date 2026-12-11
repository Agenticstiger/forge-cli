# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which builds run the pre-land hooks that ``properties.preLand`` names.

Only the DuckDB acquisition runner builds a hook chain from ``properties.preLand``. The other
runners never read it, so a contract that named ``dlp_scan`` on a dlt build landed its rows with
no scan and said nothing. ``fluid validate``, ``fluid plan`` and ``fluid apply`` read this module
through the contract checks, and the dispatcher reads it again for a contract that reached it
another way. Standard library only.
"""

from __future__ import annotations

from typing import Any, List, Mapping, Optional

#: The one engine whose acquisition runner starts the hooks of ``properties.preLand``.
PRE_LAND_ENGINE = "duckdb"


def _listed(names: List[str]) -> str:
    """``a``, ``a and b``, ``a, b and c``."""
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def pre_land_problem(build: Any, index: Optional[int] = None) -> Optional[str]:
    """Why ``build`` may not name ``properties.preLand``, or ``None`` when it may.

    A build may when a hook runs for it (an acquisition build on the DuckDB engine) or when it
    names none. The text names the build (``builds[i]`` when its place is known), the hooks and
    the runner, and says what runs hooks today, so a build is never left to land without a hook
    it names. ``index`` is the build's place in ``builds``.
    """
    if not isinstance(build, Mapping):
        return None
    properties = build.get("properties")
    names = properties.get("preLand") if isinstance(properties, Mapping) else None
    if not isinstance(names, list) or not names:
        return None
    engine = str(build.get("engine") or "").strip().lower()
    pattern = str(build.get("pattern") or "").strip().lower()
    if engine == PRE_LAND_ENGINE and pattern == "acquisition":
        return None
    label = f"builds[{index}]" if index is not None else "build"
    if build.get("id"):
        label = f"{label} {str(build['id'])!r}"
    hooks = _listed([str(name) for name in names])
    without = "it" if len(names) == 1 else "them"
    if engine == PRE_LAND_ENGINE:
        # its engine is the one that runs them, its pattern is not
        kind = f"a build of pattern {pattern!r}" if pattern else "a build with no pattern"
        return (
            f"{label}: properties.preLand names {hooks}, and {kind} does "
            f"not run pre-land hooks, though its engine is {PRE_LAND_ENGINE}. Only acquisition "
            f"builds on the {PRE_LAND_ENGINE} engine run them today, so this build would land its "
            f"rows without {without} and nothing would say so. Make it an acquisition build, or "
            "remove preLand from it once you have decided that no hook should run."
        )
    return (
        f"{label}: properties.preLand names {hooks}, and the {engine or 'build'} runner does not "
        f"run pre-land hooks. Only builds on the {PRE_LAND_ENGINE} engine run them today, so this "
        f"build would land its rows without {without} and nothing would say so. Run the build on "
        f"the {PRE_LAND_ENGINE} engine, or remove preLand from it once you have decided that no "
        "hook should run."
    )
