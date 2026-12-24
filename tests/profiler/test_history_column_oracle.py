# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An exhaustive audit of what a history's tracked categorical column lets a reader count.

A history writes, for each categorical column it tracks, ``initial`` (the level of each entity's
first version) and ``transitions`` (the changes between consecutive versions, grouped by the level
changed from). Beside the column's own published level histogram and the table's row count, a
reader can form from them every count of the column's *version table*: the versions at a level by
what came before them or what follows them, the unchanged pairs, the entities that last end at a
level, the changes into and out of a level, and so on. The profile therefore writes the two members
only when every count of that table passes the output check (:func:`fluid_build.profiler.history.
_checked_entries`), and writes both withheld whole otherwise.

This audit enumerates every world of a small universe (every multiset of member chains over a
column's levels, chains of at most ``maxlen`` versions, at most ``rows`` rows), profiles each
through the real profiler once, and groups the worlds by the document they publish: the worlds a
reader holding that document cannot tell apart. A count is *pinned* when every world of its group
gives it one value. The audit fails on a count that the rule protects (fewer than ``minimumCell``
records, or none where zeros are disclosive) that the document pins and the table's history-less
document (the same document with the history removed) does not. It also fails on a count the rule
protects in a world that a reader of the published counts can bound below ``minimumCell``: the
reader holds the world's baseline document and every count the members publish (no withheld count
and no decision), and its worlds are those that share the baseline and give each of those counts
the published value. The count fails when its largest value over them is below ``minimumCell`` and
the baseline's worlds alone do not bound it so.

Every baseline is a transform of the one document each world produces:

* ``H0``: the document without the table's ``history``;
* ``H1``: the document with the history's ``columns`` and ``reasons`` removed.

The counts judged, per tracked column, are the rows, first, last, stay, out, in and later counts at
each level, the change from each level to each other, the pair sums, and the totals (the unchanged
pairs, the changes, the entities that move, and the changes from a NULL where the column is
nullable); with two tracked columns also the pairs where both move, where none moves and where one
does, and the joint cells. A group is judged only where the universe holds all of it: every world
of it has at most ``rows - rounding base`` rows. A universe may fix its rows (``only_rows``), valid
at rounding base 1, where the published row count is exact.

A column that a declared ``endMarker`` or ``currentFlag`` names holds its marked value on a last
version alone; the profile withholds such a column whole, decided by the plan. Those universes
(``marker``) enumerate only the worlds that keep to the declaration, and so do those of a column
the lifecycle's ``transitions`` close (``transitions``), whose ruled-out moves are zeros the
contract states.

Each universe also names the mutants that must pin a count, so the audit is known to see what it is
for: the per-cell publication the profile had before (``per_cell``), a release whose model leaves out
the versions position by position, wider than what a reader knows (``no_walks``), no NULL gate
(``no_null_gate``), a release that writes the band of a withheld small change count
(``small_band``), a NULL gate that takes
the contract's word that a column is ``required`` over the records (``trusts_required``), the joint
check applied to a column a marker names (``joint_on_marker``), that check with the group a
marker empties left out of it (``exempt_structural``), and the decision that matches a marker's
value to a level by its spelling (``spelled_marker``): ``2.0`` names no level ``'2'`` there; and
a release that writes the ruled-out moves as zeros but leaves them out of the model it audits
against (``unheld_ruled_out``).

The default run holds two universes (about half a minute); the rest take longer, run with::

    FLUID_PROFILE_ORACLE=full pytest tests/profiler/test_history_column_oracle.py -n 3

CI runs them on a pull request that touches the profiler's history, references, runner or
disclosure modules or this file (``.github/workflows/profile-oracle.yml``), and on request.
"""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
import os
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

import pytest

from fluid_build.profiler import disclosure, history, runner, sources
from fluid_build.profiler._stats import load_backend

pytestmark = [pytest.mark.unit, pytest.mark.slow]

pytest.importorskip("flux_stats.fidelity")

#: A version's values: one level (or ``None``) for a single tracked column, a tuple for two.
Value = Any
World = Tuple[Tuple[Value, ...], ...]
Query = Tuple[str, Callable[[World], int]]

FULL = os.environ.get("FLUID_PROFILE_ORACLE") == "full"
needs_full = pytest.mark.skipif(not FULL, reason="set FLUID_PROFILE_ORACLE=full to run it")

TABLE = "card"
#: The mark of a row outside the history in a world: a one-row chain of ``OUTSIDE + level``.
OUTSIDE = "~"
SECOND = ("X", "Y")


@dataclass(frozen=True)
class Universe:
    name: str
    levels: Tuple[str, ...]
    maxlen: int
    rows: int
    minimum_cell: int
    rounding: int
    zeros: bool
    #: The column may hold NULL in the records.
    nulls: bool = False
    #: The contract declares the column ``required`` whatever the records hold.
    required: bool = False
    #: A second tracked column, on these levels: worlds are chains of pairs.
    second: Tuple[str, ...] = ()
    #: Only the worlds with exactly this many rows (valid at rounding base 1).
    only_rows: Optional[int] = None
    #: The contract declares the column's last level a lifecycle value (``endMarker`` or
    #: ``currentFlag``): it is on a last version alone, and only the worlds that keep to that are
    #: enumerated.
    marker: str = ""
    #: The value the marker is written with, where it is not the last level as it stands: the
    #: same value spelled another way (``2.0`` for the level ``"2"``).
    marker_value: Any = None
    #: The fewest worlds in which a tracked column publishes its ``initial``.
    published: int = 1
    #: The mutants that must pin a count in this universe.
    mutants: Tuple[str, ...] = ()
    #: Rows outside the history (no start): a world may hold single rows at each level that no
    #: entity's version holds.
    outside: bool = False
    #: The moves the lifecycle's ``transitions`` list for the column; every other change is ruled
    #: out, and only the worlds that keep to that are enumerated.
    transitions: Tuple[Tuple[str, str], ...] = ()


D1 = Universe("d1", ("A", "B"), 3, 5, 2, 1, True, published=0, mutants=("per_cell",))
D2 = Universe("d2", ("A", "B"), 2, 7, 3, 1, False, published=15, mutants=("per_cell", "small_band"))
F1 = Universe("f1", ("A", "B"), 3, 8, 3, 1, False, published=40, mutants=("no_walks",))
F2 = Universe("f2", ("A", "B", "C"), 2, 7, 3, 1, False, published=30)
F3 = Universe("f3", ("A", "B"), 3, 13, 2, 1, True, only_rows=12, published=5)
F4 = Universe(
    "f4", ("A", "B"), 2, 7, 3, 1, False, nulls=True, published=15, mutants=("no_null_gate",)
)
F5 = Universe("f5", ("A", "B"), 2, 7, 3, 1, False, second=SECOND, only_rows=6, published=100)
M1 = Universe(
    "m1",
    ("A", "B"),
    3,
    13,
    3,
    1,
    False,
    only_rows=12,
    published=0,
    marker="endMarker",
    mutants=("joint_on_marker",),
)
M2 = Universe(
    "m2",
    ("A", "B"),
    3,
    13,
    2,
    1,
    True,
    only_rows=12,
    published=0,
    marker="endMarker",
    mutants=("exempt_structural", "credited_cap"),
)
M3 = replace(M1, name="m3", marker="currentFlag")
M4 = replace(
    M1,
    name="m4",
    levels=("1", "2"),
    marker_value=2.0,
    mutants=("spelled_marker",),
)
#: A column the lifecycle's transitions close: A may move to B, and B never moves back.
T1 = replace(
    M2,
    name="t1",
    marker="",
    transitions=(("A", "B"),),
    published=33,
    mutants=("unheld_ruled_out",),
)
#: A second tracked column beside a column of three levels.
F7 = Universe("f7", ("A", "B", "C"), 2, 5, 2, 1, False, second=SECOND, only_rows=4, published=1)
#: Counts that pass the threshold but round to zero under base 5 (1 and 2).
Z1 = Universe("z1", ("A", "B"), 2, 11, 2, 5, False, published=300)
#: Rows that no entity's version holds, beside the history's.
O1 = Universe("o1", ("A", "B"), 2, 7, 3, 1, False, outside=True, published=40)
F6 = Universe(
    "f6",
    ("A", "B"),
    2,
    7,
    3,
    1,
    False,
    nulls=True,
    required=True,
    published=15,
    mutants=("trusts_required",),
)


def _worlds(universe: Universe) -> List[World]:
    """Every multiset of member chains: chains of at most ``maxlen`` versions, ``rows`` rows."""
    letters: List[Value] = list(universe.levels) + ([None] if universe.nulls else [])
    alphabet: List[Value] = (
        list(itertools.product(universe.levels, universe.second)) if universe.second else letters
    )
    types = [
        each
        for size in range(1, universe.maxlen + 1)
        for each in itertools.product(alphabet, repeat=size)
    ]
    if universe.outside:
        types += [(OUTSIDE + level,) for level in universe.levels]
    found: List[World] = []

    def extend(at: int, left: int, held: Tuple[Tuple[Value, ...], ...]) -> None:
        if at == len(types):
            if universe.only_rows is None or left == universe.rows - universe.only_rows:
                found.append(held)
            return
        for count in range(left // len(types[at]) + 1):
            extend(at + 1, left - count * len(types[at]), held + (types[at],) * count)

    extend(0, universe.rows, ())
    if universe.marker:
        marked = universe.levels[-1]  # on a last version alone, as the contract declares
        found = [world for world in found if all(marked not in chain[:-1] for chain in world)]
    if universe.transitions:
        allowed = set(universe.transitions)  # and staying at a level, always allowed
        found = [
            world
            for world in found
            if all(
                a == b or (a, b) in allowed
                for chain in world
                for a, b in zip(chain, chain[1:], strict=False)
            )
        ]
    return found


def _enum(levels: Sequence[str]) -> str:
    return "enum(" + ",".join(f"'{each}'" for each in levels) + ")"


def _contract(universe: Universe) -> Dict[str, Any]:
    schema: List[Dict[str, Any]] = [
        {"name": "member_id", "type": "integer", "required": True},
        {"name": "valid_from", "type": "date", **({} if universe.outside else {"required": True})},
        {"name": "valid_to", "type": "date"},
        {
            "name": "tier",
            "type": _enum(universe.levels),
            **({"required": True} if universe.required or not universe.nulls else {}),
        },
    ]
    if universe.second:
        schema.append({"name": "plan", "type": _enum(universe.second), "required": True})
    entity: Dict[str, Any] = {"name": "member", "type": "natural", "expr": "member_id"}
    if universe.marker:
        entity["lifecycle"] = {
            universe.marker: {
                "column": "tier",
                "value": (
                    universe.levels[-1] if universe.marker_value is None else universe.marker_value
                ),
            },
        }
    if universe.transitions:
        entity["lifecycle"] = {
            "transitions": [{"column": "tier", "from": a, "to": b} for a, b in universe.transitions]
        }
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": TABLE,
                "kind": "table",
                "semantics": {
                    "entities": [entity],
                    "dimensions": [
                        {
                            "name": "valid_from",
                            "type": "time",
                            "typeParams": {
                                "timeGranularity": "day",
                                "validityParams": {"isStart": True},
                            },
                        },
                        {
                            "name": "valid_to",
                            "type": "time",
                            "typeParams": {
                                "timeGranularity": "day",
                                "validityParams": {"isEnd": True, "chain": "nextStart"},
                            },
                        },
                    ],
                },
                "contract": {"schema": schema},
            }
        ],
    }


class _Audit:
    """The worlds of a universe, each profiled once through the real profiler."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, universe: Universe) -> None:
        self.universe = universe
        self.rule = disclosure.DisclosureRule(
            universe.name,
            universe.minimum_cell,
            universe.zeros,
            universe.rounding,
            2,
            "0.90",
            "0.10",
        )
        self.backend = load_backend()
        self.contract = _contract(universe)
        self.current: Dict[str, World] = {}
        monkeypatch.setattr(sources, "read_columns", self._read)

    def _read(
        self,
        source: str,
        names: Sequence[str],
        *,
        table: Any = None,
        cwd: Any = None,
        offsets: Any = None,
        scales: Any = None,
    ) -> Any:
        rows: List[Dict[str, Any]] = []
        for member, chain in enumerate(self.current["world"]):
            begins = date(2020, 1, 1) + timedelta(days=member % 90)
            if _is_outside(chain):
                rows.append(
                    {
                        "member_id": member,
                        "valid_from": None,
                        "valid_to": None,
                        "tier": chain[0][len(OUTSIDE) :],
                        "plan": "X",
                    }
                )
                continue
            for place, held in enumerate(chain):
                last = place == len(chain) - 1
                tier, plan = held if self.universe.second else (held, "X")
                rows.append(
                    {
                        "member_id": member,
                        "valid_from": begins.isoformat(),
                        "valid_to": None if last else (begins + timedelta(days=30)).isoformat(),
                        "tier": tier,
                        "plan": plan,
                    }
                )
                begins += timedelta(days=30)
        return sources.SourceColumns(
            TABLE, len(rows), {name: [row[name] for row in rows] for name in names}
        )

    def profile(self, world: World) -> Dict[str, Any]:
        self.current["world"] = world
        result = runner.profile_exposes(
            self.contract,
            [runner.ExposeSource(TABLE, TABLE)],
            backend=self.backend,
            rule=self.rule,
        )
        document: Dict[str, Any] = json.loads(result.canonical)
        return document


# -- the counts a reader can form -----------------------------------------------------------------


def _is_outside(chain: Sequence[Any]) -> bool:
    return isinstance(chain[0], str) and chain[0].startswith(OUTSIDE)


def _outside_rows(world: World, level: str) -> int:
    return sum(1 for chain in world if _is_outside(chain) and chain[0] == OUTSIDE + level)


def _pairs(chain: Sequence[Any]) -> Sequence[Tuple[Any, Any]]:
    return list(zip(chain, chain[1:], strict=False))


def _column_queries(
    prefix: str, levels: Sequence[str], nulls: bool, project: Callable[[World], List[List[Any]]]
) -> List[Query]:
    """Every count of one tracked column's version table that a world has, by name.

    A level's rows count the rows outside the history too; every other count is of the versions.
    """
    found: List[Query] = []

    def add(name: str, count: Callable[[List[List[Any]]], int]) -> None:
        found.append((prefix + name, lambda w, count=count: count(project(w))))

    def add_rows(name: str, held: Sequence[str]) -> None:
        found.append(
            (
                prefix + name,
                lambda w, held=held: sum(c.count(k) for c in project(w) for k in held)
                + sum(_outside_rows(w, k) for k in held),
            )
        )

    for k in levels:
        add_rows(f"rows@{k}", (k,))
        add(f"first@{k}", lambda p, k=k: sum(1 for c in p if c[0] == k))
        add(f"last@{k}", lambda p, k=k: sum(1 for c in p if c[-1] == k))
        add(f"stay@{k}", lambda p, k=k: sum(1 for c in p for a, b in _pairs(c) if a == b == k))
        add(
            f"out@{k}",
            lambda p, k=k: sum(
                1 for c in p for a, b in _pairs(c) if a == k and b is not None and b != k
            ),
        )
        add(f"in@{k}", lambda p, k=k: sum(1 for c in p for a, b in _pairs(c) if b == k and a != k))
        add(f"later@{k}", lambda p, k=k: sum(c[1:].count(k) for c in p))
        for other in levels:
            if other != k:
                add(
                    f"{k}->{other}",
                    lambda p, k=k, o=other: sum(
                        1 for c in p for a, b in _pairs(c) if (a, b) == (k, o)
                    ),
                )
    for first, second in itertools.combinations(levels, 2):
        add_rows(f"rows@{first}+{second}", (first, second))
        add(
            f"first@{first}+{second}",
            lambda p, a=first, b=second: sum(1 for c in p if c[0] in (a, b)),
        )
        add(
            f"{first}<->{second}",
            lambda p, a=first, b=second: sum(
                1 for c in p for x, y in _pairs(c) if {x, y} == {a, b}
            ),
        )
    add("changes", lambda p: sum(1 for c in p for a, b in _pairs(c) if a != b and b is not None))
    add(
        "movers", lambda p: sum(1 for c in p if any(a != b and b is not None for a, b in _pairs(c)))
    )
    add(
        "unchanged",
        lambda p: sum(1 for c in p for a, b in _pairs(c) if not (b is not None and a != b)),
    )
    add("stays", lambda p: sum(1 for c in p for a, b in _pairs(c) if a == b and a is not None))
    if nulls:
        add(
            "fromNull",
            lambda p: sum(1 for c in p for a, b in _pairs(c) if a is None and b is not None),
        )
    return found


def _queries(universe: Universe) -> List[Query]:
    if not universe.second:
        return _column_queries(
            "",
            universe.levels,
            universe.nulls,
            lambda w: [list(chain) for chain in w if not _is_outside(chain)],
        )

    def part(at: int) -> Callable[[World], List[List[Any]]]:
        return lambda w: [[held[at] for held in chain] for chain in w]

    found = _column_queries("tier.", universe.levels, False, part(0))
    found += _column_queries("plan.", universe.second, False, part(1))
    found.append(
        (
            "both",
            lambda w: sum(1 for c in w for a, b in _pairs(c) if a[0] != b[0] and a[1] != b[1]),
        )
    )
    found.append(("none", lambda w: sum(1 for c in w for a, b in _pairs(c) if a == b)))
    found.append(
        (
            "only.tier",
            lambda w: sum(1 for c in w for a, b in _pairs(c) if a[0] != b[0] and a[1] == b[1]),
        )
    )
    found.append(
        (
            "only.plan",
            lambda w: sum(1 for c in w for a, b in _pairs(c) if a[0] == b[0] and a[1] != b[1]),
        )
    )
    for k in universe.levels:
        for x in universe.second:
            found.append((f"cell@{k}{x}", lambda w, k=k, x=x: sum(c.count((k, x)) for c in w)))
    return found


# -- the documents ----------------------------------------------------------------------------------


def _digest(document: Dict[str, Any]) -> bytes:
    return hashlib.sha256(json.dumps(document, sort_keys=True).encode("utf-8")).digest()


def _variants(document: Dict[str, Any]) -> Dict[str, bytes]:
    """The document's identity, and the identity of its baselines (a transform of it each)."""
    shown = _digest(document)
    bare = copy.deepcopy(document)
    bare["tables"][TABLE].pop("history", None)
    thin = copy.deepcopy(document)
    held = thin["tables"][TABLE].get("history")
    if held is not None:
        held.pop("columns", None)
        held.pop("reasons", None)
    return {"full": shown, "H0": _digest(bare), "H1": _digest(thin)}


def _published(document: Dict[str, Any]) -> int:
    """Whether a tracked column of the table's history publishes any group of its ``initial``."""
    columns = document["tables"][TABLE].get("history", {}).get("columns", {})
    return int(
        any(
            group["status"] == "F"
            for column in columns.values()
            for group in column["initial"]["groups"]
        )
    )


def _versions_bound(document: Dict[str, Any]) -> int:
    """The most versions an entity holds in a world whose tracked column is released: the bound
    the document's ``versionsPerEntity`` writes, or the public cap where it writes none."""
    entry = document["tables"][TABLE].get("history", {}).get("versionsPerEntity")
    bound = None if entry is None else history._published_longest(entry)
    return history.MOST_VERSIONS if bound is None else bound


def _longest(world: World) -> int:
    return max((len(chain) for chain in world), default=0)


def _protected(value: int, rule: Any) -> bool:
    return value < rule.minimum_cell and (value > 0 or rule.zeros_disclosive)


def _pins(
    worlds: Sequence[World],
    shown: Dict[World, bytes],
    baseline: Dict[World, bytes],
    queries: Sequence[Query],
    values: Dict[World, Tuple[int, ...]],
    rule: Any,
    rows: int,
) -> List[str]:
    """Each protected count the documents in *shown* pin that those in *baseline* do not."""
    by_shown: Dict[bytes, List[World]] = defaultdict(list)
    by_baseline: Dict[bytes, List[World]] = defaultdict(list)
    for world in worlds:
        by_shown[shown[world]].append(world)
        by_baseline[baseline[world]].append(world)
    held: Dict[Tuple[bytes, int], bool] = {}

    def baseline_pins(key: bytes, at: int) -> bool:
        if (key, at) not in held:
            held[(key, at)] = len({values[w][at] for w in by_baseline[key]}) == 1
        return held[(key, at)]

    found: List[str] = []
    for group in by_shown.values():
        if any(sum(len(chain) for chain in world) > rows - rule.rounding_base for world in group):
            continue  # a larger world, outside the universe, may publish this document too
        for at, (name, _) in enumerate(queries):
            seen = {values[world][at] for world in group}
            if len(seen) != 1:
                continue
            (value,) = seen
            if not _protected(value, rule):
                continue  # not a count the rule protects
            if not all(baseline_pins(baseline[world], at) for world in group):
                found.append(f"{name} = {value} in worlds like {group[0]}")
    return found


#: A count a history's members publish: its column, member, group and place in the group.
Place = Tuple[str, ...]


def _member_counts(document: Dict[str, Any]) -> Dict[Place, Any]:
    """Every count the tracked columns' members publish with status ``F``, by its place.

    The cells of ``initial`` and ``transitions``, each published group's size, and each member's
    ``sampleSize`` band. What is withheld, and why, is left out.
    """
    found: Dict[Place, Any] = {}
    columns = document["tables"][TABLE].get("history", {}).get("columns", {})
    for column, entry in columns.items():
        for member in ("initial", "transitions"):
            held = entry[member]
            band = held.get("sampleSize")
            if band is not None and band != {"min": 0}:
                found[(column, member, "sampleSize")] = json.dumps(band, sort_keys=True)
            for group in held.get("groups", ()):
                if group.get("status") != "F":
                    continue
                key = (column, member, str(group.get("group")))
                found[(*key, "k")] = group.get("k")
                counts = group.get("levelCounts", ())
                statuses = group.get("cellStatus") or ["F"] * len(counts)
                for at, (count, status) in enumerate(zip(counts, statuses, strict=True)):
                    if status == "F":
                        found[(*key, str(at))] = count
    return found


def _bounds_small(
    worlds: Sequence[World],
    shown: Dict[World, Dict[Place, Any]],
    revealed: Dict[World, Dict[Place, Any]],
    baseline: Dict[World, bytes],
    queries: Sequence[Query],
    values: Dict[World, Tuple[int, ...]],
    rule: Any,
    rows: int,
    bounds: Dict[World, int],
) -> List[str]:
    """Each protected count a reader of the published counts can bound below ``minimumCell``.

    The reader of world W holds W's baseline document and every count the members publish with
    status ``F``; it knows nothing of what is withheld or why. Its worlds are those that share the
    baseline and give each of those counts the value W's document writes (*revealed*: each world's
    counts as its members would write them were each published, by the profile that wrote
    *shown*). A count the rule protects in W
    fails when its largest value over them is below ``minimumCell`` and the baseline's worlds alone
    do not bound it so. A reader who knows the rule knows too that a released column holds no
    entity past the bound its document writes, or past the public cap (*bounds*): its worlds are
    only those that hold none. (The worlds' revealed counts are written by the same profile, so a
    world past the cap reveals none and agrees with no released document either way.)
    """
    by_baseline: Dict[bytes, List[World]] = defaultdict(list)
    for world in worlds:
        by_baseline[baseline[world]].append(world)
    small: Dict[Tuple[bytes, int], bool] = {}

    def baseline_small(key: bytes, at: int) -> bool:
        if (key, at) not in small:
            small[(key, at)] = _protected(max(values[w][at] for w in by_baseline[key]), rule)
        return small[(key, at)]

    found: List[str] = []
    for world in worlds:
        told = shown[world]
        reader = [
            other
            for other in by_baseline[baseline[world]]
            if all(revealed[other].get(place) == value for place, value in told.items())
            and (not told or _longest(other) <= bounds[world])
        ]
        # a profile writes each count it publishes as it would with every count published, so
        # the world agrees with itself; one that does not is read by the wrong profile
        assert world in reader, f"the revealed counts of {world} disagree with its document"
        if any(sum(len(chain) for chain in each) > rows - rule.rounding_base for each in reader):
            continue  # a larger world, outside the universe, may agree too
        for at, (name, _) in enumerate(queries):
            if not _protected(values[world][at], rule):
                continue
            largest = max(values[other][at] for other in reader)
            if largest < rule.minimum_cell and not baseline_small(baseline[world], at):
                found.append(f"{name} <= {largest} in world {world}")
    return found


# -- the mutants ------------------------------------------------------------------------------------


def _per_cell(
    context: Any, window: Any, column: Any, stations: Any
) -> Dict[str, Any]:  # pragma: no cover - the mutant
    """What a history wrote before: each member checked on its own, cell by cell."""
    return {
        "initial": history._initial(context, column, stations),
        "transitions": _exempt_transitions(context, window, column, stations),
    }


def _trusts_required(context: Any, column: Any) -> bool:  # pragma: no cover - the mutant
    """The NULL gate that takes the contract's ``required`` over what the records hold."""
    if history._required(context, column.name):
        return True
    table = context.stage.tables_doc[context.expose_id]
    count = table.get("columns", {}).get(column.name, {}).get("metrics", {}).get("count", {})
    return bool(
        count.get("status") == "F"
        and count.get("value") is not None
        and count.get("value") == table.get("rowCount")
    )


def _final_levels(window: Any, column: Any) -> FrozenSet[int]:
    """The levels of *column* a declared marker's value spells, as the mutants read a marker.

    A declared ``endMarker`` holds its value on the final version only, and a ``currentFlag`` on
    the last version only, so no change leaves that value. The profile does not read the value:
    the marker names the column. The mutants below match it by its spelling.
    """
    found: Set[int] = set()
    for declared in (window.end_marker, window.current_flag):
        if declared is None or declared[0] != column.name:
            continue
        value = declared[1]
        spelled = {str(value)} | (
            {"true" if value else "false"} if isinstance(value, bool) else set()
        )
        found.update(at for at, level in enumerate(column.levels) if level in spelled)
    return frozenset(found)


def _unmarked(window: Any) -> Any:
    """*window* with no ``endMarker`` and no ``currentFlag``."""
    return replace(window, end_marker=None, current_flag=None)


def _unmarked_entries(
    context: Any, window: Any, column: Any, stations: Any
) -> Dict[str, Any]:  # pragma: no cover - the mutant
    """The check of a tracked column that leaves out what a declared marker says of it."""
    return history._checked_entries(context, _unmarked(window), column, stations)


def _spelled_entries(
    context: Any, window: Any, column: Any, stations: Any
) -> Dict[str, Any]:  # pragma: no cover - the mutant
    """The decision that matches a marker's value to a level by its spelling.

    A marker spelled as its level names that level; one spelled another way is read as naming
    none, and the column is checked as if no marker were declared.
    """
    if _final_levels(window, column):
        return history._checked_entries(context, window, column, stations)
    return history._checked_entries(context, _unmarked(window), column, stations)


def _grouped_by(name: str, levels: Sequence[str], group_by: str) -> Any:
    return history.DeclaredStatistic(
        identifier="levelHistogram/1",
        kind="levelHistogram",
        column=name,
        group_by=group_by,
        shape={"levels": list(levels)},
        columns=(),
        read_as={},
    )


def _level_tables(context: Any, column: Any, table: Any) -> List[Tuple[Any, Any]]:
    """The versions of *column* as two groupBy level histograms, each beside its own histogram.

    One groups the versions by what came before them (the entity's start, or a level, the unchanged
    versions included), the other by what follows them (a level, or the entity's end). The versions
    after, or followed by, a NULL, and the values of rows outside the history, are the rows no
    group holds. Every count of the version table is a cell of one of them. The group keys are
    internal and never written.
    """
    backend = context.stage.backend
    levels = list(column.levels)
    size = len(levels)

    def keyed(label: str, at: int) -> str:
        return f"\x00{label}:{at}"

    def left_out(counts: Sequence[int]) -> Optional[Any]:
        return backend.count_levels(counts, levels) if any(counts) else None

    before = [backend.count_levels(table.first, levels, keyed("start", 0))]
    before += [
        backend.count_levels(table.pairs[j], levels, keyed("before", j)) for j in range(size)
    ]
    after = [
        backend.count_levels([table.pairs[k][j] for k in range(size)], levels, keyed("after", j))
        for j in range(size)
    ]
    after.append(backend.count_levels(table.last, levels, keyed("end", 0)))
    return [
        (
            _grouped_by(column.name, levels, "\x00before"),
            history.MeasuredStatistic(
                groups=tuple(before),
                left_out=left_out([table.from_null[k] + table.outside[k] for k in range(size)]),
            ),
        ),
        (
            _grouped_by(column.name, levels, "\x00after"),
            history.MeasuredStatistic(
                groups=tuple(after),
                left_out=left_out([table.to_null[k] + table.outside[k] for k in range(size)]),
            ),
        ),
    ]


def _exempt_passes(
    context: Any, window: Any, column: Any, stations: Any
) -> bool:  # pragma: no cover - the mutant
    """The check every count of the version table passed before cell-level release, with a level the contract empties left out of the check.

    The group of versions that follow a marked value is empty by the contract, and where the
    records leave it empty the mutant drops it from the check and lets a cell of none pass.
    """
    from fluid_build.profiler import dates

    if not history._holds_no_null(context, column):
        return False
    stage = context.stage
    formed = runner.column_edge_statistics(
        history._formed_block(context), context.read, stage.backend, column.name
    )
    if any(measured.left_out_unread for _, measured in formed):
        return False
    table = history._version_table(column, stations)
    final = {at for at in _final_levels(window, column) if sum(table.pairs[at]) == 0}
    (before, before_measured), (after, after_measured) = _level_tables(context, column, table)
    dropped = {f"\x00before:{at}" for at in final}
    before_measured = replace(
        before_measured,
        groups=tuple(each for each in before_measured.groups if each.key not in dropped),
    )
    rule = stage.rule
    if final and rule.zeros_disclosive:
        rule = replace(rule, zeros_disclosive=False)
        cells: List[int] = []
        for each in before_measured.groups:
            cells += [each.k, *each.cells]
        for each in after_measured.groups:
            cells.append(each.k)
            end = each.key.startswith("\x00end")
            cells += [c for at, c in enumerate(each.cells) if end or at not in final]
        for left in (before_measured.left_out, after_measured.left_out):
            if left is not None:
                cells += list(left.cells)
        if 0 in cells:  # a cell of none beyond the emptied level still discloses
            return False
    total = runner._column_total(*formed[0]) if formed else table.records
    decisions = dates.checked(
        [*formed, (before, before_measured), (after, after_measured)],
        name="versions",
        total=total,
        rule=rule,
        backend=stage.backend,
        timed=context.timed,
        what="the history of",
    )
    written = runner._edge_decisions(formed, stage.backend, stage.rule)
    for at in range(len(formed)):
        now, then = decisions[at], written[at]
        if dict(now.group_status) != dict(then.group_status) or dict(now.cell_status) != dict(
            then.cell_status
        ):
            return False
    return all(
        status == disclosure.FREE
        for decision in decisions[len(formed) :]
        for status in (
            *decision.group_status.values(),
            *(s for each in decision.cell_status.values() for s in each),
        )
    )


def _exempt_transitions(
    context: Any, window: Any, column: Any, stations: Any
) -> Dict[str, Any]:  # pragma: no cover - the mutant
    """:func:`history._transitions` with the group a marker empties out of its check, as zeros."""
    backend = context.stage.backend
    levels, size = column.levels, len(column.levels)
    moves, from_null = history._move_counts(column, stations)
    total = from_null + sum(sum(each) for each in moves)
    name = f"{context.expose_id}.{column.name} transitions"
    slots = [str(place) for place in range(size - 1)]
    final = _final_levels(window, column)
    kept = {
        level: (
            []
            if at in final and not any(moves[at])
            else [place for place in range(size) if place != at]
        )
        for at, level in enumerate(levels)
    }
    seen = history.MeasuredStatistic(
        groups=tuple(
            backend.count_levels([moves[at][place] for place in kept[level]], slots, level)
            for at, level in enumerate(levels)
            if kept[level]
        ),
        left_out=(
            backend.count_levels([from_null, *([0] * (size - 2))], slots) if from_null else None
        ),
    )
    decision = context.check(
        history._level_statistic(name, slots, column.name), seen, name=name, total=total
    )
    statistic = history._level_statistic(name, levels, column.name)
    measured = history.MeasuredStatistic(
        groups=tuple(
            backend.count_levels(moves[at], levels, level) for at, level in enumerate(levels)
        )
    )
    return context.entry(statistic, measured, history._expanded(decision, kept, size))


def _exempt_entries(
    context: Any, window: Any, column: Any, stations: Any
) -> Dict[str, Any]:  # pragma: no cover - the mutant
    if _exempt_passes(context, window, column, stations):
        entries = {
            "initial": history._initial(context, column, stations),
            "transitions": _exempt_transitions(context, window, column, stations),
        }
        if all(history._written_in_full(entry) for entry in entries.values()):
            return entries
    return history._withheld_entries(context, column)


_RELEASED = history._released_entries


def _small_band_entries(
    context: Any, column: Any, stations: Any, marker: Any, **kwargs: Any
) -> Any:  # pragma: no cover - the mutant
    """A release that writes the band of a withheld change count the rule protects.

    The band every small count shares pins no value, yet tells a reader the count is small.
    """
    found = _RELEASED(context, column, stations, marker, **kwargs)
    if found is None:
        return found
    table = history._version_table(column, stations)
    size = len(table.first)
    moved = sum(table.pairs[j][k] for j in range(size) for k in range(size) if j != k)
    rule = context.stage.rule
    held = found["transitions"]
    if held.get("sampleSize") == {"min": 0} and not disclosure.check_count(moved, rule).published:
        held["sampleSize"] = disclosure.sample_size(moved, rule)
    return found


_BUILT = history._version_model


def _credited_model(
    table: Any, walks: Any, structural: Any, published: Any, ruled: Any = frozenset()
) -> Any:
    """The models of a version table, with its readers told that no walk holds a second version."""  # pragma: no cover - the mutant
    from fluid_build.profiler import cell_suppression

    found = _BUILT(table, walks, structural, published, ruled)
    if found is None:
        return found
    reader, targets, told, doc = found
    size = len(table.first)
    pairs = cell_suppression.Sum(tuple(range(2 * size, 2 * size + size * size)))
    none = cell_suppression.Fact(pairs, 0, 0)
    return reader.holding(none), targets, told, tuple(each.holding(none) for each in doc)


def _unheld_model(
    table: Any, walks: Any, structural: Any, published: Any, ruled: Any = frozenset()
) -> Any:  # pragma: no cover - the mutant
    """The models of a version table without the moves the contract rules out."""
    return _BUILT(table, walks, structural, published)


def _mutate(monkeypatch: pytest.MonkeyPatch, mutant: str) -> None:
    if mutant == "per_cell":
        monkeypatch.setattr(history, "_entries", _per_cell)
    elif mutant == "no_walks":
        # the release's model without the versions position by position: wider than a reader
        monkeypatch.setattr(history, "_by_position", lambda facts, cells, walks, size: cells)
    elif mutant == "credited_cap":
        # the public cap inside the ladder, at two, and the release's readers credited with a
        # tighter one: walks of one version, no pair at all, known before anything is released.
        # The gap is deliberate: crediting them with the cap itself changes no decision here, as
        # the release's own model holds each walk; the credit is what gives counts away.
        monkeypatch.setattr(history, "MOST_VERSIONS", 2)
        monkeypatch.setattr(history, "_version_model", _credited_model)
    elif mutant == "no_null_gate":
        monkeypatch.setattr(history, "_holds_no_null", lambda context, column: True)
    elif mutant == "joint_on_marker":
        # the column a marker names, checked as if no marker were declared
        monkeypatch.setattr(history, "_entries", _unmarked_entries)
    elif mutant == "spelled_marker":
        monkeypatch.setattr(history, "_entries", _spelled_entries)
    elif mutant == "exempt_structural":
        monkeypatch.setattr(history, "_entries", _exempt_entries)
    elif mutant == "small_band":
        monkeypatch.setattr(history, "_released_entries", _small_band_entries)
    elif mutant == "unheld_ruled_out":
        # the ruled-out moves written as zeros, but left out of what the release audits against
        monkeypatch.setattr(history, "_version_model", _unheld_model)
    elif mutant == "trusts_required":
        monkeypatch.setattr(history, "_holds_no_null", _trusts_required)
    else:  # pragma: no cover - a typo in a universe
        raise AssertionError(mutant)


def _run(universe: Universe, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    audit = _Audit(monkeypatch, universe)
    worlds = _worlds(universe)
    queries = _queries(universe)
    values = {world: tuple(count(world) for _, count in queries) for world in worlds}
    rule, rows = audit.rule, universe.rows

    def form() -> Tuple[Dict[str, Dict[World, Any]], int]:
        kept: Dict[str, Dict[World, Any]] = {
            "full": {},
            "H0": {},
            "H1": {},
            "counts": {},
            "bounds": {},
        }
        published = 0
        for world in worlds:
            document = audit.profile(world)
            published += _published(document)
            for name, digest in _variants(document).items():
                kept[name][world] = digest
            kept["counts"][world] = _member_counts(document)
            kept["bounds"][world] = _versions_bound(document)
        return kept, published

    def reveal() -> Dict[World, Any]:
        # every count of the members written, as a reader's worlds would hold it, by the same
        # profile that wrote the documents read beside it
        with monkeypatch.context() as patched:
            patched.setattr(history, "_passes_whole", lambda targets, cells, rule: True)
            revealed, _ = form()
        return revealed["counts"]

    kept, published = form()
    revealed = reveal()

    def given(
        shown: Dict[str, Dict[World, Any]], base: str, revealed: Dict[World, Any]
    ) -> List[str]:
        return _pins(worlds, shown["full"], kept[base], queries, values, rule, rows) + (
            _bounds_small(
                worlds,
                shown["counts"],
                revealed,
                kept[base],
                queries,
                values,
                rule,
                rows,
                shown["bounds"],
            )
        )

    pins = {f"full vs {base}": given(kept, base, revealed) for base in ("H0", "H1")}
    pins["H1 vs H0"] = _pins(worlds, kept["H1"], kept["H0"], queries, values, rule, rows)
    mutants: Dict[str, List[str]] = {}
    for mutant in universe.mutants:
        with monkeypatch.context() as patched:
            _mutate(patched, mutant)
            changed, _ = form()
            changed_revealed = reveal()
        mutants[mutant] = given(changed, "H0", changed_revealed)
    return {"worlds": len(worlds), "published": published, "pins": pins, "mutants": mutants}


def _audit_universe(universe: Universe, monkeypatch: pytest.MonkeyPatch) -> None:
    started = time.time()
    done = _run(universe, monkeypatch)
    assert done["worlds"] > 0
    for name, found in done["pins"].items():
        assert found == [], (name, found[:3])
    assert done["published"] >= universe.published, (done["published"], time.time() - started)
    print(  # the table of what each universe holds, in the report of a run with ``-rP``
        f"{universe.name}: {done['worlds']} worlds, {done['published']} publish, mutants pin "
        f"{ {mutant: len(done['mutants'][mutant]) for mutant in universe.mutants} }, "
        f"{time.time() - started:.0f}s"
    )
    for mutant in universe.mutants:
        assert done["mutants"][mutant], f"the {mutant} mutant gives no count away"


@needs_full
@pytest.mark.timeout(180)
def test_d1_a_tracked_column_pins_no_count_when_zeros_are_disclosive(monkeypatch):
    _audit_universe(D1, monkeypatch)


@needs_full
@pytest.mark.timeout(60)
def test_d1_a_tracked_column_pins_no_count_under_a_cap_inside_its_chains(monkeypatch):
    # The public cap at two, below the chains of three: a world with one is withheld whole, and a
    # reader of a released column knows that none holds three versions.
    monkeypatch.setattr(history, "MOST_VERSIONS", 2)
    _audit_universe(replace(D1, mutants=()), monkeypatch)


@needs_full
@pytest.mark.timeout(360)
def test_d2_a_tracked_column_pins_no_count_over_two_levels_of_chains_of_two(monkeypatch):
    _audit_universe(D2, monkeypatch)


@needs_full
@pytest.mark.timeout(1440)
def test_f1_a_tracked_column_pins_no_count_over_chains_of_three(monkeypatch):
    _audit_universe(F1, monkeypatch)


@needs_full
@pytest.mark.timeout(960)
def test_f2_a_tracked_column_pins_no_count_over_three_levels(monkeypatch):
    _audit_universe(F2, monkeypatch)


@needs_full
@pytest.mark.timeout(1800)
def test_f3_a_tracked_column_pins_no_count_in_tables_of_twelve_rows(monkeypatch):
    _audit_universe(F3, monkeypatch)


@needs_full
@pytest.mark.timeout(1860)
def test_f4_a_nullable_tracked_column_pins_no_count(monkeypatch):
    _audit_universe(F4, monkeypatch)


@needs_full
@pytest.mark.timeout(1440)
def test_f6_a_required_column_the_records_leave_null_pins_no_count(monkeypatch):
    _audit_universe(F6, monkeypatch)


@needs_full
@pytest.mark.timeout(840)
def test_z1_a_tracked_column_pins_no_count_that_rounds_to_zero(monkeypatch):
    _audit_universe(Z1, monkeypatch)


@needs_full
@pytest.mark.timeout(540)
def test_o1_a_tracked_column_pins_no_count_beside_rows_outside_the_history(monkeypatch):
    _audit_universe(O1, monkeypatch)


@needs_full
@pytest.mark.timeout(600)
def test_m1_a_column_an_end_marker_names_pins_no_count(monkeypatch):
    _audit_universe(M1, monkeypatch)


@needs_full
@pytest.mark.timeout(780)
def test_m2_a_column_an_end_marker_names_pins_no_count_where_zeros_are_disclosive(monkeypatch):
    _audit_universe(M2, monkeypatch)


@needs_full
@pytest.mark.timeout(900)
def test_t1_a_column_the_transitions_close_pins_no_count_where_zeros_are_disclosive(monkeypatch):
    _audit_universe(T1, monkeypatch)


@needs_full
@pytest.mark.timeout(600)
def test_m3_a_column_a_current_flag_names_pins_no_count(monkeypatch):
    _audit_universe(M3, monkeypatch)


@needs_full
@pytest.mark.timeout(660)
def test_m4_a_column_a_marker_names_pins_no_count_whatever_the_marker_s_spelling(monkeypatch):
    _audit_universe(M4, monkeypatch)


@needs_full
@pytest.mark.timeout(840)
def test_f5_two_tracked_columns_pin_no_count_or_joint_count(monkeypatch):
    _audit_universe(F5, monkeypatch)


@needs_full
@pytest.mark.timeout(960)
def test_f7_two_tracked_columns_pin_no_count_beside_three_levels(monkeypatch):
    _audit_universe(F7, monkeypatch)
