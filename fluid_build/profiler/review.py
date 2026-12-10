# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The owner's review file: how far each released statistic lies from the measured one.

A profile released at a coarse, a distorted or a full tier is written for others. Beside it, for
the owner alone, goes a review file (``<profile>.inside-review.json``) holding, for each
statistic of a sensitive column that the profile releases, the relative distance between the
released figure and the exact one measured on the same records (no rounding, nothing merged or
folded): counts rounded to the base or to a share of their group, bins merged, levels folded,
values distorted. The same measure serves every tier, a distorted one included. A statistic
the profile withholds is not listed, and no measured value, released value or factor is
written, only the distances.

The file is never part of the profile, and anything that packs files refuses it
(:mod:`fluid_build.util.inside_only`). One layout serves every tier::

    {"insideOnly": true, "profileDigest": "sha256:...", "distances": [{"at", "relativeDistance"}]}

An entry of a scaled column that published no figure to compare also holds ``columnDistance``
and ``columnDistanceFrom`` (see :func:`build`).

Standard library only: nothing here is imported by ``fluid --help``.
"""

from __future__ import annotations

import json
from fractions import Fraction
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from fluid_build.util.inside_only import INSIDE_ONLY_KEY

__all__ = [
    "build",
    "count_distance",
    "count_distances",
    "format_distance",
    "is_released",
    "relative_distance",
    "resolve",
]

#: The level a coarse release gives the levels it does not list.
_OTHER = "other"

#: The keys of a statistic that hold what was measured, not what the statistic is.
_DATA_KEYS = frozenset(
    {
        "groups",
        "levels",
        "bins",
        "sampleSize",
        "disclosure",
        "status",
        "value",
        "values",
        "k",
        "binCounts",
        "levelCounts",
        "cellStatus",
        "distortion",
    }
)

_MISSING = object()


def relative_distance(released: Fraction, measured: Fraction) -> Fraction:
    """``|released - measured| / |measured|``; with a measured zero, 0 when equal and 1 else."""
    if measured == 0:
        return Fraction(0) if released == 0 else Fraction(1)
    return abs(released - measured) / abs(measured)


def format_distance(distance: Fraction) -> str:
    """A non-negative distance as an exact decimal string rounded to six places."""
    scaled = (distance.numerator * 10**6 * 2 + distance.denominator) // (2 * distance.denominator)
    return f"{scaled // 10**6}.{scaled % 10**6:06d}"


def build(
    digest: str,
    distances: Mapping[str, Fraction],
    basis: Optional[Mapping[str, Optional[Fraction]]] = None,
) -> bytes:
    """The bytes of the review file for the profile with *digest*.

    ``{insideOnly: true, profileDigest, distances: [{at, relativeDistance}]}``, sorted by ``at``:
    no measured value, no released value and no factor. The distances are the owner's, for
    deciding whether the profile may be shared.

    *basis* names the entries of a scaled column that published no figure to compare (a count
    beside withheld sums): such an entry's own distance of ``0.000000`` is no sign that the
    column was measured, so it also holds ``columnDistance``, the largest distance of the
    column's family, with ``columnDistanceFrom`` ``"family"``, or ``"none"`` without a
    ``columnDistance`` when nothing in the family could be compared. Entries not in *basis*
    keep exactly the two keys.
    """
    held = basis or {}
    listed: List[Dict[str, str]] = []
    for at, distance in sorted(distances.items()):
        item = {"at": at, "relativeDistance": format_distance(distance)}
        if at in held:
            lent = held[at]
            if lent is None:
                item["columnDistanceFrom"] = "none"
            else:
                item["columnDistance"] = format_distance(lent)
                item["columnDistanceFrom"] = "family"
        listed.append(item)
    body = {INSIDE_ONLY_KEY: True, "profileDigest": digest, "distances": listed}
    return (json.dumps(body, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("ascii")


# -- reading a document ----------------------------------------------------------------------------


def _walk(document: Any, at: str) -> Any:
    node = document
    for step in at.split("/")[1:]:
        step = step.replace("~1", "/").replace("~0", "~")
        if isinstance(node, list):
            if not step.isdigit() or int(step) >= len(node):
                return _MISSING
            node = node[int(step)]
        elif isinstance(node, Mapping) and step in node:
            node = node[step]
        else:
            return _MISSING
    return node


def resolve(document: Mapping[str, Any], at: str) -> Optional[Mapping[str, Any]]:
    """The statistic or metric at the RFC 6901 pointer *at*, or ``None``."""
    node = _walk(document, at)
    return node if isinstance(node, Mapping) else None


def is_released(node: Mapping[str, Any]) -> bool:
    """Whether a statistic or metric releases a figure: a free group, or a free metric.

    A statistic whose every group is withheld, and a metric that is withheld, release nothing.
    """
    groups = node.get("groups")
    if isinstance(groups, list):
        return any(isinstance(each, Mapping) and each.get("status") == "F" for each in groups)
    status = node.get("status")
    return status is None or status == "F"


def _identity(node: Mapping[str, Any]) -> Tuple[Tuple[str, str], ...]:
    """What a statistic is, apart from what was measured: its definition, grouping and so on."""
    return tuple(
        sorted(
            (key, json.dumps(value, sort_keys=True, default=str))
            for key, value in node.items()
            if key not in _DATA_KEYS
        )
    )


def _counterpart(
    measured: Mapping[str, Any], released: Mapping[str, Any], at: str
) -> Optional[Mapping[str, Any]]:
    """The statistic of *measured* that the one at *at* of *released* is the release of.

    A statistic in a list is found by what it is, in its order among those of one identity, since
    a tier leaves some statistics out and so moves the others' positions.
    """
    node = resolve(released, at)
    steps = at.rsplit("/", 1)
    if node is not None and len(steps) == 2 and steps[1].isdigit():
        here, there = _walk(released, steps[0]), _walk(measured, steps[0])
        if isinstance(here, list) and isinstance(there, list):
            identity = _identity(node)
            before = sum(
                1
                for each in here[: int(steps[1])]
                if isinstance(each, Mapping) and _identity(each) == identity
            )
            same = [
                each for each in there if isinstance(each, Mapping) and _identity(each) == identity
            ]
            return same[before] if before < len(same) else None
    return resolve(measured, at)


# -- the distance of counts ------------------------------------------------------------------------

_Pairs = List[Tuple[Fraction, Fraction]]


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _pair(pairs: _Pairs, released: Any, measured: Any) -> None:
    if _whole(released) and _whole(measured):
        pairs.append((Fraction(released), Fraction(measured)))


def _bin_pairs(
    node: Mapping[str, Any], there: Mapping[str, Any], counts: Sequence[Any], found: Sequence[Any]
) -> Optional[_Pairs]:
    """Each released bin's count with the sum of the measured bins it holds (merged bins)."""
    edges, wider = node.get("bins"), there.get("bins")
    if not isinstance(edges, list) or not isinstance(wider, list):
        return None
    if len(counts) != len(edges) - 1 or len(found) != len(wider) - 1:
        return None
    index = {str(edge): position for position, edge in enumerate(wider)}
    pairs: _Pairs = []
    for position, count in enumerate(counts):
        low, high = index.get(str(edges[position])), index.get(str(edges[position + 1]))
        if low is None or high is None or high <= low:
            return None
        parts = found[low:high]
        if count is None or any(each is None for each in parts):
            continue
        if _whole(count) and all(_whole(each) for each in parts):
            pairs.append((Fraction(count), Fraction(sum(parts))))
    return pairs


def _level_pairs(
    node: Mapping[str, Any], there: Mapping[str, Any], counts: Sequence[Any], found: Sequence[Any]
) -> Optional[_Pairs]:
    """Each released level's count with the measured one; ``other`` with the folded levels' sum."""
    levels, wider = node.get("levels"), there.get("levels")
    if not isinstance(levels, list) or not isinstance(wider, list):
        return None
    if len(counts) != len(levels) or len(found) != len(wider):
        return None
    measured = dict(zip(wider, found, strict=True))
    listed = set(levels)
    pairs: _Pairs = []
    for level, count in zip(levels, counts, strict=True):
        if level == _OTHER and _OTHER not in measured:
            folded = [each for name, each in measured.items() if name not in listed]
            total: Any = None if any(each is None for each in folded) else sum(folded)
        elif level in measured:
            total = measured[level]
        else:
            return None
        if count is not None and total is not None:
            _pair(pairs, count, total)
    return pairs


def _count_pairs(node: Mapping[str, Any], there: Mapping[str, Any]) -> Optional[_Pairs]:
    """The released counts of a statistic with the counts measured for them, or ``None``.

    A count withheld on either side adds nothing: only what both publish is compared, so the
    distance never shows what the measured side would have published and the release left out.
    """
    pairs: _Pairs = []
    groups = node.get("groups")
    if not isinstance(groups, list):
        if node.get("definition") in ("count/1", "nullCount/1"):
            _pair(pairs, node.get("value"), there.get("value"))
        return pairs
    mine = {
        each.get("group"): each for each in there.get("groups", ()) if isinstance(each, Mapping)
    }
    for group in groups:
        if not isinstance(group, Mapping) or group.get("status") != "F":
            continue
        other = mine.get(group.get("group"))
        if other is None:
            return None
        if other.get("status") != "F":
            continue
        _pair(pairs, group.get("k"), other.get("k"))
        for field, spread in (("binCounts", _bin_pairs), ("levelCounts", _level_pairs)):
            counts, found = group.get(field), other.get(field)
            if counts is None:
                continue
            if not isinstance(counts, list) or not isinstance(found, list):
                return None
            more = spread(node, there, counts, found)
            if more is None:
                return None
            pairs.extend(more)
    return pairs


def count_distance(released: Mapping[str, Any], measured: Optional[Mapping[str, Any]]) -> Fraction:
    """The largest relative distance over the counts a released statistic holds.

    Each count is compared with the measured count of the same cell: a bin that merged several is
    compared with their sum, and the level ``other`` with the sum of the levels it folded. A
    statistic with no count is a distance of 0. A measured statistic that is not there, or that
    cannot be matched cell for cell, is a distance of 1 (the farthest): the two cannot be compared.
    """
    if measured is None:
        return Fraction(1)
    pairs = _count_pairs(released, measured)
    if pairs is None:
        return Fraction(1)
    return max((relative_distance(each, found) for each, found in pairs), default=Fraction(0))


def count_distances(
    released: Mapping[str, Any], measured: Mapping[str, Any]
) -> Dict[str, Fraction]:
    """The count distance of each released ``sensitiveStatistics`` entry of *released*, by ``at``.

    *measured* is the profile of the same records before the tier changed their counts (no
    rounding to a share, no merged bins, no folded levels). A statistic the profile withholds is
    not in the result.
    """
    block = released.get("confidentiality")
    entries = block.get("sensitiveStatistics", ()) if isinstance(block, Mapping) else ()
    found: Dict[str, Fraction] = {}
    for entry in entries:
        at = entry["at"]
        node = resolve(released, at)
        if node is None or not is_released(node):
            continue
        found[at] = count_distance(node, _counterpart(measured, released, at))
    return found
