# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What an extension of Forge in a 0.8 contract says, compared as FLUID 0.7.7 has it.

:func:`~.changelog.compare_contracts` grades each part at its place of 0.7.7, so the same change
has the same grade in both versions, and a move between them changes no rule. A finding about a
part that the author keeps in the extension then names its place there.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Tuple

from .._forge_extensions import (
    DATA_RULES,
    OPERATIONS,
    SINCE,
    ExtensionNotRead,
    at_old_places_only,
    for_engines,
    held_below,
    written_path,
)
from .._schema_versions import at_least
from .changelog_rules import iter_expose_pairs
from .changelog_types import ChangelogReport

#: The parts of a semantic model that the data rules hold: ``(list, member)``.
_SEMANTIC = {"lifecycle": "entities", "minChildren": "relationships"}


class Side(NamedTuple):
    """One of the two contracts of a comparison."""

    #: What the rules compare: each part at its place of 0.7.7, and no extension of Forge.
    compared: Mapping[str, Any]
    #: The form for the engines, whose paths lead back to the file; ``None`` for a contract
    #: with nothing in an extension of Forge, which is compared as it is.
    engines: Optional[Mapping[str, Any]] = None


def side(contract: Mapping[str, Any]) -> Side:
    """``contract``, in either form, as it is compared. One whose extension cannot be read (a
    comparison with ``validate=False``) is compared as it is, so the extension shows as changed."""
    if not at_least(contract.get("fluidVersion"), SINCE):
        return Side(contract)
    try:
        engines = for_engines(contract)
    except ExtensionNotRead:
        return Side(contract)
    compared = at_old_places_only(engines)
    return Side(contract) if compared is contract else Side(compared, engines)


def name_written_places(report: ChangelogReport, baseline: Side, new: Side) -> None:
    """Give each change about a part of an extension the place it has in that extension. The new
    contract names it where both keep it there."""
    if baseline.engines is None and new.engines is None:
        return
    places: Dict[str, str] = _build_places(baseline, new)
    for _id, index, old_expose, new_expose in iter_expose_pairs(baseline.compared, new.compared):
        if old_expose is None or new_expose is None:
            continue
        for each, expose in ((baseline, old_expose), (new, new_expose)):
            places.update(_places(each, index, expose))
        places.update(_semantic_place(index, (baseline, old_expose), (new, new_expose)))
        places.update(_upkeep_place(index, (baseline, old_expose), (new, new_expose)))
    for change in (*report.breaking, *report.non_breaking, *report.info):
        for old, place in places.items():
            if change.path == old or change.path.startswith(f"{old}."):
                field, moved = (text.split(".", 1)[1] for text in (old, place))
                change.path = place + change.path[len(old) :]
                if change.description.startswith(f"{field} of "):
                    change.description = moved + change.description[len(field) :]


def _build_places(baseline: Side, new: Side) -> Dict[str, str]:
    """``{the path a change has: the place in the extension}`` of each part of a build that the
    streams or Spark extension holds. A change numbers a build as the new contract does."""
    builds = {str(b.get("id")): (i, b) for i, b in enumerate(_builds(new.compared))}
    found: Dict[str, str] = {}
    for side_ in (new, baseline):
        for build in _builds(side_.engines or {}):
            index, there = builds.get(str(build.get("id")), (None, None))
            if index is None:
                continue
            for old, written in held_below(build):
                if side_ is baseline and new.engines is None and _stands(there, old):
                    continue  # the new contract keeps it at its place of 0.7.7
                found.setdefault(
                    f"builds[{index}].{_dotted(old)}", f"builds[{index}].{_dotted(written)}"
                )
    return found


def _builds(contract: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    builds = contract.get("builds")
    return [b for b in builds if isinstance(b, Mapping)] if isinstance(builds, list) else []


def _stands(node: Any, place: Tuple[Any, ...]) -> bool:
    for step in place:
        if not isinstance(node, Mapping) or step not in node:
            return False
        node = node[step]
    return True


def _position(side_: Side, expose: Any) -> int:
    """Where ``expose``, one of ``side_.compared``, stands among its exposes."""
    return next(i for i, each in enumerate(side_.compared["exposes"]) if each is expose)


def _places(side_: Side, index: int, expose: Any) -> Iterator[Tuple[str, str]]:
    """``(the path a change has, the place in the extension)`` of each condition rule and of the
    invariants of one expose; ``index`` is its number in the report."""
    if side_.engines is None:
        return
    position = _position(side_, expose)
    at = ("exposes", position, "contract")
    rules = ((side_.engines["exposes"][position].get("contract") or {}).get("dq") or {}).get(
        "rules"
    )
    for number, rule in enumerate(rules or []):
        written = written_path(side_.engines, (*at, "dq", "rules", number))
        if written[2] == "extensions":
            name = rule.get("id")
            yield (
                f"exposes[{index}].contract.dq.rules.{name}",
                f"exposes[{index}].{_dotted(written[2:-1])}.{name}",
            )
    written = written_path(side_.engines, (*at, "invariants"))
    if written[2] == "extensions":
        yield f"exposes[{index}].contract.invariants", f"exposes[{index}].{_dotted(written[2:])}"


def _semantic_place(
    index: int, old: Tuple[Side, Any], new: Tuple[Side, Any]
) -> List[Tuple[str, str]]:
    """The place of a ``semantics`` change that is one of the extension's parts alone."""
    before, after = (expose.get("semantics") for _side, expose in (old, new))
    if _without_parts(before) != _without_parts(after):
        return []  # the semantic model itself changed too
    changed = [part for part in _SEMANTIC if _part(before, part) != _part(after, part)]
    for side_, expose in (new, old):
        if side_.engines is None or not changed:
            continue
        held = side_.engines["exposes"][_position(side_, expose)].get("extensions") or {}
        if DATA_RULES in held:
            one = (changed[0],) if len(changed) == 1 else ()
            place = _dotted(("extensions", DATA_RULES, *one))
            return [(f"exposes[{index}].semantics", f"exposes[{index}].{place}")]
    return []


def _upkeep_place(
    index: int, old: Tuple[Side, Any], new: Tuple[Side, Any]
) -> List[Tuple[str, str]]:
    """The place of an ``iceberg`` change that is the upkeep of the table alone."""
    before, after = (expose.get("iceberg") for _side, expose in (old, new))
    rest, upkeep = zip(*map(_apart, (before, after)), strict=True)
    if rest[0] != rest[1] or upkeep[0] == upkeep[1]:
        return []
    for side_, expose in (new, old):
        if side_.engines is None:
            continue
        held = side_.engines["exposes"][_position(side_, expose)].get("extensions") or {}
        if "icebergMaintenance" in (held.get(OPERATIONS) or {}):
            place = _dotted(("extensions", OPERATIONS, "icebergMaintenance"))
            return [(f"exposes[{index}].iceberg", f"exposes[{index}].{place}")]
    return []


def _apart(iceberg: Any) -> Tuple[Any, Any]:
    """``iceberg`` without the upkeep, and the upkeep; no block is an empty one."""
    if not isinstance(iceberg, Mapping):
        return iceberg or {}, None
    rest = {key: value for key, value in iceberg.items() if key != "maintenance"}
    return rest, iceberg.get("maintenance")


def _entries(semantics: Any, listed: str) -> List[Any]:
    entries = semantics.get(listed) if isinstance(semantics, Mapping) else None
    return entries if isinstance(entries, list) else []


def _part(semantics: Any, part: str) -> List[Tuple[Any, Any]]:
    """``(the entry's name, its part)`` of each entry that has one."""
    return [
        (entry.get("name"), entry[part])
        for entry in _entries(semantics, _SEMANTIC[part])
        if isinstance(entry, Mapping) and part in entry
    ]


def _without_parts(semantics: Any) -> Any:
    """``semantics`` without the parts the extension holds."""
    if not isinstance(semantics, Mapping):
        return semantics
    out = dict(semantics)
    for part, listed in _SEMANTIC.items():
        if listed in out:
            out[listed] = [
                {key: value for key, value in entry.items() if key != part}
                for entry in _entries(semantics, listed)
                if isinstance(entry, Mapping)
            ]
    return out


def _dotted(path: Tuple[Any, ...]) -> str:
    return ".".join(str(step) for step in path)
