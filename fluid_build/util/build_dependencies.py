# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``builds[].dependencies``: the one reader, and the order a run of several builds takes.

The meaning is the schema's. ``success`` (also when ``condition`` is missing): the other
build ended without a failure. ``completion``: it has ended, failed or been skipped.
``always``: without waiting for it. Stdlib only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Sequence, Set, Tuple

CONDITIONS = ("success", "completion", "always")


class DependencyError(ValueError):
    """A ``dependencies`` block that cannot be read."""


def _read(build: Mapping[str, Any], build_id: Any) -> Tuple[List[Tuple[str, str]], List[str]]:
    """The entries of :func:`build_dependencies`, and what is wrong with each that is none."""
    raw = build.get("dependencies")
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        wrong = f"build {build_id!r}: dependencies must be a list of {{buildId, condition}} entries"
        return [], [wrong]
    out: List[Tuple[str, str]] = []
    problems: List[str] = []
    for index, entry in enumerate(raw):
        where = f"build {build_id!r}: dependencies[{index}]"
        upstream = entry.get("buildId") if isinstance(entry, dict) else None
        condition = (entry.get("condition") if isinstance(entry, dict) else None) or "success"
        if not isinstance(upstream, str) or not upstream:
            problems.append(
                f"{where} names no buildId; set it to the id of the build this one runs after"
            )
        elif not isinstance(condition, str) or condition not in CONDITIONS:
            problems.append(
                f"{where}: condition {condition!r} is not one of success, completion, always"
            )
        elif (upstream, condition) not in out:
            out.append((upstream, condition))
    return out, problems


def build_dependencies(build: Mapping[str, Any], build_id: Any) -> List[Tuple[str, str]]:
    """``(upstream build id, condition)`` for each ``builds[].dependencies`` entry, deduplicated.
    Raises :class:`DependencyError` for the first entry that cannot be read."""
    entries, problems = _read(build, build_id)
    if problems:
        raise DependencyError(problems[0])
    return entries


@dataclass(frozen=True)
class BuildGraph:
    """How a run of several builds takes them."""

    #: Positions in the given builds, in run order.
    order: Tuple[int, ...]
    #: Position -> the ids of the builds that must end without a failure before it runs.
    needs: Dict[int, Tuple[str, ...]]
    #: Position -> the positions of the builds that must have ended before it runs.
    waits: Dict[int, Tuple[int, ...]]
    #: What was passed over and why, one text each; empty when every entry holds.
    problems: Tuple[str, ...] = ()

    @property
    def warning(self) -> str:
        """The one warning about :attr:`problems`, or ``""``."""
        if not self.problems:
            return ""
        return (
            f"builds[].dependencies: {'; '.join(self.problems)}. These entries are passed over, "
            "and the builds they name run in the order of the contract."
        )


def build_graph(builds: Sequence[Any]) -> BuildGraph:
    """The order and the waits of ``builds``.

    A build runs after the builds it waits for; beside that the given order stays. An entry
    that names no build, one that is part of a cycle and one that cannot be read are passed
    over and named in :attr:`BuildGraph.problems`.
    """
    ids = [str(b.get("id") or "") if isinstance(b, Mapping) else "" for b in builds]
    positions: Dict[str, List[int]] = {}
    for position, build_id in enumerate(ids):
        if build_id:
            positions.setdefault(build_id, []).append(position)
    problems: List[str] = []
    # position -> {(upstream position, condition)}; ``always`` waits for nothing.
    waits: Dict[int, List[Tuple[int, str]]] = {}
    for position, build in enumerate(builds):
        if not isinstance(build, Mapping):
            continue
        entries, unread = _read(build, ids[position] or "unknown")
        problems.extend(unread)
        for upstream, condition in entries:
            if upstream not in positions:
                problems.append(f"build {ids[position]!r} names {upstream!r}, which is no build")
            elif condition != "always":
                waits.setdefault(position, []).extend(
                    (other, condition) for other in positions[upstream]
                )

    def reaches(start: int, goal: int) -> bool:
        seen: Set[int] = set()
        stack = [start]
        while stack:
            node = stack.pop()
            if node == goal:
                return True
            if node not in seen:
                seen.add(node)
                stack.extend(other for other, _condition in waits.get(node, ()))
        return False

    kept: Dict[int, List[Tuple[int, str]]] = {}
    cycle: Set[int] = set()
    for position, entries in waits.items():
        for upstream, condition in entries:
            if reaches(upstream, position):
                cycle.update((position, upstream))
            else:
                kept.setdefault(position, []).append((upstream, condition))
    if cycle:
        names = ", ".join(repr(ids[p]) for p in sorted(cycle))
        problems.append(f"the dependencies of {names} form a cycle")

    order: List[int] = []
    placed: Set[int] = set()
    while len(order) < len(builds):
        # The first build, in the given order, that waits for nothing still to come.
        ready = next(
            p
            for p in range(len(builds))
            if p not in placed and all(other in placed for other, _c in kept.get(p, ()))
        )
        order.append(ready)
        placed.add(ready)
    needs = {
        position: tuple(dict.fromkeys(ids[u] for u, c in entries if c == "success"))
        for position, entries in kept.items()
    }
    ends = {position: tuple(dict.fromkeys(u for u, _c in kept[position])) for position in kept}
    return BuildGraph(tuple(order), needs, ends, tuple(dict.fromkeys(problems)))
