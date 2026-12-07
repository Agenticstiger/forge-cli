# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ``confidentiality`` block of a profile (PROFILE-SPEC §5c, format 1-7-0) and the coarse tier.

A profile that asks for a tier states how confidential its source is and what was done to the
numbers before they were released. This module holds the pieces that are plain functions of the
contract and the document, with nothing but the standard library:

* the classification of each table and the sensitivity of each column, read from the contract,
  and the set of sensitive columns (:func:`sensitive_columns`);
* ``sensitiveStatistics``: every statistic and column metric that involves a sensitive column,
  as RFC 6901 pointers (:func:`sensitive_statistics`), and the block itself (:func:`build_block`);
* the coarse tier's limits (:class:`Coarsening`), the merge of two asks into the stricter
  (:func:`stricter`), and the functions that hold a block, a list of levels and a count to them
  (:func:`coarsen_block`, :func:`coarse_levels`, :func:`merge_edges`, :func:`share_base`);
* :func:`check_coarse`, which reads a finished document and refuses one that keeps a limit
  nowhere else keeps.

A column is sensitive when its sensitivity is ``confidential`` or ``restricted``, or when its
table's classification is. A column of sensitivity ``pii``, ``phi`` or ``pseudonymized`` is not
sensitive in this sense: its floor is the grade's.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from fractions import Fraction
from typing import (
    Any,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from fluid_build.util.ref_confinement import format_pointer

__all__ = [
    "CLASSIFICATIONS",
    "COARSE_UNBINNED_METRICS",
    "DEFAULT_COARSENING",
    "OTHER",
    "Coarsening",
    "ConfidentialityError",
    "Release",
    "build_block",
    "FAMILY_ID",
    "check_coarse",
    "coarse_levels",
    "effective_release",
    "coarsen_block",
    "drop_uncoarsenable",
    "merge_edges",
    "parse_tier",
    "refuse_declared_other",
    "sensitive_columns",
    "sensitive_statistics",
    "share_base",
    "stricter",
    "table_classifications",
]

#: A classification, in rising order.
CLASSIFICATIONS: Tuple[str, ...] = ("public", "internal", "confidential", "restricted")
_SENSITIVE_CLASSES = frozenset({"confidential", "restricted"})

#: The values of FLUID's ``sensitivityLevel``.
SENSITIVITIES = frozenset(
    "none internal confidential restricted pii phi cleartext treated anonymized "
    "pseudonymized tokenized encrypted".split()
)
_SENSITIVE_LEVELS = frozenset({"confidential", "restricted"})

#: The level that stands for the levels a coarse release does not list.
OTHER = "other"

#: The column metrics a coarse profile does not hold for a sensitive column: a finer curve, or
#: the true number of levels, than the limits allow.
COARSE_UNBINNED_METRICS = frozenset({"quantiles", "distinctCount"})

#: A family's id: 1 to 64 ASCII characters, a letter first, then letters, digits, ``.``, ``_``
#: or ``-`` (PROFILE-SPEC §5c).
FAMILY_ID = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,63}")

_TIER_FORMS = {
    "full": ("full",),
    "coarse": ("coarse",),
    "distorted": ("distorted",),
    "coarse,distorted": ("coarse", "distorted"),
}


class ConfidentialityError(ValueError):
    """A release the confidentiality block cannot state or keep. The message names where."""

    def __init__(self, event: str, message: str, next_step: Optional[str] = None):
        super().__init__(message)
        self.event = event
        #: What to do about it, when the refusal has one: shown as the ``next:`` line.
        self.next_step = next_step


@dataclass(frozen=True)
class Coarsening:
    """The limits a coarse release keeps (PROFILE-SPEC §5c): bins, levels and the share step."""

    max_bins: int
    max_levels: int
    share_step: str

    def __post_init__(self) -> None:
        for name, value in (("maxBins", self.max_bins), ("maxLevels", self.max_levels)):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 1000:
                raise ConfidentialityError(
                    "profile_coarsening_invalid", f"{name} is a whole number from 1 to 1000"
                )
        try:
            step = Fraction(self.share_step)
        except (ValueError, ZeroDivisionError, TypeError):
            step = Fraction(-1)
        if not isinstance(self.share_step, str) or not 0 < step <= 1:
            raise ConfidentialityError(
                "profile_coarsening_invalid", "shareStep is a decimal string above 0 and at most 1"
            )

    @property
    def step(self) -> Fraction:
        return Fraction(self.share_step)

    def to_document(self) -> Dict[str, Any]:
        return {
            "maxBins": self.max_bins,
            "maxLevels": self.max_levels,
            "shareStep": self.share_step,
        }


#: The limits of ``--tier coarse``; an ask may only tighten them (:func:`stricter`).
DEFAULT_COARSENING = Coarsening(max_bins=5, max_levels=10, share_step="0.05")


def stricter(first: Coarsening, second: Coarsening) -> Coarsening:
    """The stricter of two sets of limits: fewer bins, fewer levels, a larger share step."""
    step = first.share_step if first.step >= second.step else second.share_step
    return Coarsening(
        max_bins=min(first.max_bins, second.max_bins),
        max_levels=min(first.max_levels, second.max_levels),
        share_step=step,
    )


@dataclass(frozen=True)
class Release:
    """The tier a profile is released at, and its limits when it is coarse."""

    tiers: Tuple[str, ...]
    coarsening: Optional[Coarsening] = None

    @property
    def coarse(self) -> bool:
        return "coarse" in self.tiers

    @property
    def distorted(self) -> bool:
        return "distorted" in self.tiers


def effective_release(flag: Optional[Release], request: Any) -> Optional[Release]:
    """The release a profile is made at, from ``--tier`` (*flag*) and its request: the stricter.

    *request* is the request the profile answers, or ``None``. A request that names nothing of
    format 1-5-0 (no ``tier``, ``coarsening`` or ``transforms``) leaves the *flag* as it is, and
    with no flag either the profile holds no block. Else the profile is coarse when the flag or
    the request says so, distorted when the flag says so or the request names a transform, and
    ``full`` when neither. Its limits are the stricter of the profiler's and the request's
    (:func:`stricter`): a limit the request leaves out is the profiler's, and a looser one is
    ignored. A *flag* that is weaker than the request is refused, naming both.
    """
    if request is None or not request.names_confidentiality:
        return flag
    asks_coarse = request.tier == "coarse"
    asks_distorted = bool(request.transforms)
    if flag is not None:
        missing = [
            what
            for what, asked, held in (
                ("the coarse tier", asks_coarse, flag.coarse),
                ("transforms, a distorted tier", asks_distorted, flag.distorted),
            )
            if asked and not held
        ]
        if missing:
            raise ConfidentialityError(
                "profile_tier_weaker_than_request",
                f"--tier {','.join(flag.tiers)} is weaker than the request, which asks for "
                + " and ".join(missing)
                + ": a profile is released at the stricter of the two",
            )
    coarse = asks_coarse or (flag is not None and flag.coarse)
    distorted = asks_distorted or (flag is not None and flag.distorted)
    tiers = tuple(
        name for name, held in (("coarse", coarse), ("distorted", distorted)) if held
    ) or ("full",)
    limits: Optional[Coarsening] = None
    if coarse:
        limits = flag.coarsening if flag is not None and flag.coarsening else DEFAULT_COARSENING
        asked = request.coarsening
        if asked is not None:
            limits = stricter(
                limits,
                Coarsening(
                    max_bins=asked.max_bins or limits.max_bins,
                    max_levels=asked.max_levels or limits.max_levels,
                    share_step=asked.share_step or limits.share_step,
                ),
            )
    return Release(tiers, limits)


def parse_tier(text: str) -> Tuple[str, ...]:
    """``--tier``: ``full``, ``coarse``, ``distorted`` or ``coarse,distorted``; else refused."""
    key = ",".join(part.strip() for part in text.split(","))
    if key not in _TIER_FORMS:
        raise ConfidentialityError(
            "profile_tier_invalid",
            f"{text!r} is not a tier: full, coarse, distorted or coarse,distorted",
        )
    return _TIER_FORMS[key]


# -- the contract: classifications and sensitivities -----------------------------------------


def _exposes(contract: Mapping[str, Any]) -> Dict[str, Mapping[str, Any]]:
    found: Dict[str, Mapping[str, Any]] = {}
    exposes = contract.get("exposes")
    for item in exposes if isinstance(exposes, list) else ():
        if isinstance(item, Mapping) and isinstance(item.get("exposeId"), str):
            found[item["exposeId"]] = item
    return found


def _stated_classification(contract: Mapping[str, Any], expose: Mapping[str, Any]) -> Optional[str]:
    policy = expose.get("policy")
    stated = policy.get("classification") if isinstance(policy, Mapping) else None
    if stated is None:
        metadata = contract.get("metadata")
        stated = metadata.get("classification") if isinstance(metadata, Mapping) else None
    if stated is None:
        return None
    lowered = str(stated).lower()
    if lowered not in CLASSIFICATIONS:
        raise ConfidentialityError(
            "profile_classification_invalid",
            f"a classification in the contract is not one of {', '.join(CLASSIFICATIONS)}",
        )
    return lowered


def table_classifications(
    contract: Mapping[str, Any], expose_ids: Sequence[str]
) -> Tuple[str, Dict[str, str]]:
    """``(the block's classification, each table's own)`` for the tables *expose_ids*.

    A table's own is ``exposes[].policy.classification``, else ``metadata.classification``, else
    ``internal``; the block's is the highest of them.
    """
    exposes = _exposes(contract)
    own = {
        each: _stated_classification(contract, exposes[each]) or "internal"
        for each in expose_ids
        if each in exposes
    }
    top = max(own.values(), key=CLASSIFICATIONS.index, default="internal")
    return top, own


def column_sensitivities(contract: Mapping[str, Any], expose_id: str) -> Dict[str, str]:
    """The sensitivity each column of one expose declares, by column."""
    expose = _exposes(contract).get(expose_id, {})
    declared = expose.get("contract")
    schema = declared.get("schema") if isinstance(declared, Mapping) else None
    found: Dict[str, str] = {}
    for entry in schema if isinstance(schema, list) else ():
        if not isinstance(entry, Mapping) or not isinstance(entry.get("name"), str):
            continue
        level = entry.get("sensitivity")
        if level is None:
            continue
        if not isinstance(level, str) or level not in SENSITIVITIES:
            # named, never the value: a contract can hold a list or a mapping here
            raise ConfidentialityError(
                "profile_sensitivity_invalid",
                f"{expose_id}.{entry['name']} declares a sensitivity FLUID does not know",
            )
        found[entry["name"]] = str(level)
    return found


def sensitive_columns(
    contract: Mapping[str, Any], expose_ids: Sequence[str]
) -> Dict[str, FrozenSet[str]]:
    """The sensitive columns of each of *expose_ids* (those of the contract's own columns)."""
    _, own = table_classifications(contract, expose_ids)
    exposes = _exposes(contract)
    found: Dict[str, FrozenSet[str]] = {}
    for expose_id in expose_ids:
        expose = exposes.get(expose_id, {})
        declared = expose.get("contract")
        schema = declared.get("schema") if isinstance(declared, Mapping) else None
        names = [
            entry["name"]
            for entry in (schema if isinstance(schema, list) else ())
            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
        ]
        levels = column_sensitivities(contract, expose_id)
        whole = own.get(expose_id) in _SENSITIVE_CLASSES
        found[expose_id] = frozenset(
            name for name in names if whole or levels.get(name) in _SENSITIVE_LEVELS
        )
    return found


def refuse_unlabelled_derived(
    contract: Mapping[str, Any],
    expose_ids: Sequence[str],
    sensitive: Mapping[str, FrozenSet[str]],
) -> None:
    """Refuse, before any record is read, a column derived from a sensitive one with no label.

    A coarse profile holds the sensitive columns to its limits, and a column the contract derives
    from one (a FLUID SQL ``derive`` expression or a summary; a ``check`` equality is not read) carries its values at the same grain.
    One that states no sensitivity of its own, in a table that is not sensitive whole, is taken
    for a public one by default, so it is refused: label it (any value FLUID knows is accepted, unlike the distorted tier). The derive is
    read as the distortion plan reads it (:func:`fluid_build.distortion._apply.derived_from`).
    """
    from fluid_build.distortion._apply import DistortionRefused, derived_from

    held = [(table, name) for table in expose_ids for name in sorted(sensitive.get(table, ()))]
    if not held:
        return
    try:
        derived = derived_from(contract, held)
    except DistortionRefused:
        raise ConfidentialityError(
            "profile_coarse_derived_unreadable",
            "the contract's model cannot be built, so a coarse profile cannot tell which columns "
            "are derived from a sensitive one",
            "correct the contract so that fluid validate passes, then profile again",
        ) from None
    for table, name in sorted(derived):
        if table not in expose_ids or name in sensitive.get(table, frozenset()):
            continue
        if name in column_sensitivities(contract, table):
            continue  # an explicit label, public or not, is the contract's own word
        raise ConfidentialityError(
            "profile_coarse_derived_not_sensitive",
            f"{table}.{name} is derived from a sensitive column and states no sensitivity, so a "
            "coarse profile cannot tell whether it is sensitive",
            "label it in the contract: sensitivity confidential (or restricted) to hold it to the "
            "coarse limits, or a non-sensitive one (internal or cleartext) to say it is not "
            "sensitive",
        )


# -- the block ---------------------------------------------------------------------------------


def _is_statistic(node: Any) -> bool:
    return isinstance(node, Mapping) and "definition" in node


def _involved(table: str, statistic: Mapping[str, Any]) -> Set[Tuple[str, str]]:
    """The columns, beyond its own, that a statistic groups by or counts per."""
    found: Set[Tuple[str, str]] = set()
    by = statistic.get("groupBy")
    if isinstance(by, str):
        found.add((table, by))
    bins = statistic.get("groupByBins")
    if isinstance(bins, Mapping) and isinstance(bins.get("column"), str):
        found.add((table, bins["column"]))
    per = statistic.get("per")
    for each in per if isinstance(per, list) else ():
        if isinstance(each, str):
            found.add((table, each))
    link = statistic.get("groupByLink")
    if isinstance(link, Mapping) and isinstance(link.get("column"), str):
        parent = link.get("parent")
        target = parent.get("table") if isinstance(parent, Mapping) else None
        if isinstance(target, str):
            found.add((target, link["column"]))
    return found


def _definitions(node: Any, steps: Tuple[Any, ...]) -> Iterator[Tuple[Tuple[Any, ...], Any]]:
    """Each statistic or metric below *node*, with its steps from the root.

    A statistic is an object whose ``definition`` field is a string (``"levelHistogram/1"``). A
    key that is merely named ``definition`` (a column, a table, a tracked column) holds an object,
    never a string, so it is walked into, not taken for a statistic.
    """
    if isinstance(node, Mapping):
        if isinstance(node.get("definition"), str):
            yield steps, node
            return
        for key, value in node.items():
            yield from _definitions(value, (*steps, key))
    elif isinstance(node, (list, tuple)):
        for index, value in enumerate(node):
            yield from _definitions(value, (*steps, index))


def _held(
    document: Mapping[str, Any],
    sensitive: Mapping[str, FrozenSet[str]],
    only: Optional[Iterable[str]] = None,
) -> Set[Tuple[str, str]]:
    """The sensitive columns the document holds, of the tables in *only* (all when ``None``)."""
    tables = document.get("tables", {})
    wanted = None if only is None else set(only)
    found: Set[Tuple[str, str]] = set()
    for table, names in sensitive.items():
        if wanted is not None and table not in wanted:
            continue
        columns = tables.get(table, {}).get("columns", {}) if isinstance(tables, Mapping) else {}
        found |= {(table, column) for column in names if column in columns}
    return found


def history_columns(history: Mapping[str, Any]) -> Set[str]:
    """The columns a table's ``history`` names: its entity, start, end and tracked columns."""
    found: Set[str] = set()
    entity = history.get("entity")
    for each in entity if isinstance(entity, list) else ():
        if isinstance(each, str):
            found.add(each)
    for key in ("start", "end"):
        if isinstance(history.get(key), str):
            found.add(history[key])
    tracked = history.get("columns")
    if isinstance(tracked, Mapping):
        found.update(each for each in tracked if isinstance(each, str))
    return found


def _in_table(
    document: Mapping[str, Any],
    steps: Tuple[Any, ...],
    statistic: Mapping[str, Any],
    sensitive: Mapping[str, FrozenSet[str]],
) -> Set[Tuple[str, str]]:
    table_id, section = steps[1], steps[2]
    table = document["tables"][table_id]
    if section == "columns":
        own = {(table_id, steps[3])}
        return own | _involved(table_id, statistic) if steps[4] == "statistics" else own
    if section == "columnPairs":
        pair = table["columnPairs"][steps[3]]
        both = {(table_id, each) for each in pair.get("columns", ())}
        return both | _involved(table_id, statistic)
    if section == "cliques":
        return {(table_id, each) for each in statistic.get("columns", ())}
    held = table.get(section)
    if section == "periods" and isinstance(held, list) and len(steps) > 3:
        # a monthly statistic of a number column (``of``) over the months of the period's column
        period = held[steps[3]]
        return {(table_id, period.get("column")), (table_id, statistic.get("of"))}
    entry = held[steps[3]] if isinstance(held, list) and len(steps) > 3 else held
    named: Set[Tuple[str, Any]]
    if section == "calendar" and isinstance(entry, Mapping):
        named = {(table_id, entry.get("column"))}
    elif section == "datePairs" and isinstance(entry, Mapping):
        named = {(table_id, entry.get("start")), (table_id, entry.get("end"))}
    elif section == "history" and isinstance(entry, Mapping):
        named = {(table_id, each) for each in history_columns(entry)}
    else:
        # a section this build does not know: every sensitive column of the table the document holds
        return _held(document, sensitive, [table_id]) | _involved(table_id, statistic)
    return {(table, column) for table, column in named if isinstance(column, str)} | _involved(
        table_id, statistic
    )


def _in_relationship(
    document: Mapping[str, Any], steps: Tuple[Any, ...], statistic: Mapping[str, Any]
) -> Set[Tuple[str, str]]:
    relationship = document["relationships"][steps[1]]
    parent = relationship.get("parent", {})
    child = relationship.get("child", {})
    parent_table, child_table = parent.get("table"), child.get("table")
    found: Set[Tuple[Any, Any]] = set()
    section = steps[2] if len(steps) > 2 else None
    entry: Any = relationship[section][steps[3]] if section in ("dates", "exposure") else {}
    if section == "dates":
        found.add((parent_table, entry.get("parent")))
        found.add((child_table, entry.get("child")))
    elif section == "exposure":
        found.add((parent_table, entry.get("start")))
        if entry.get("end") is not None:
            found.add((parent_table, entry["end"]))
    else:
        # a relationship statistic's groupBy and groupByBins are columns of the parent table
        found |= _involved(parent_table, statistic)
    return {
        (table, column)
        for table, column in found
        if isinstance(table, str) and isinstance(column, str)
    }


def _in_reads(
    document: Mapping[str, Any],
    sensitive: Mapping[str, FrozenSet[str]],
    given: Optional[Iterable[Tuple[str, str]]],
    unknown: Set[Tuple[str, str]],
) -> Set[Tuple[str, str]]:
    """The sensitive columns the document holds among the columns *given*; *unknown* if not given."""
    if given is None:
        return unknown
    held = _held(document, sensitive)
    return {(table, column) for table, column in given if (table, column) in held}


def _in_query(
    document: Mapping[str, Any],
    index: int,
    sensitive: Mapping[str, FrozenSet[str]],
    reads: Optional[Mapping[str, Iterable[Tuple[str, str]]]],
) -> Set[Tuple[str, str]]:
    """The sensitive columns the document holds that query *index* reads, filters on or groups by.

    A query whose reads are not given is taken to read every sensitive column the document
    holds: the block never states fewer than a query touches.
    """
    given = None
    if reads is not None:
        given = reads.get(document["queries"][index].get("name"))
    return _in_reads(document, sensitive, given, _held(document, sensitive))


def _in_fact(
    document: Mapping[str, Any],
    index: int,
    sensitive: Mapping[str, FrozenSet[str]],
    reads: Optional[Mapping[str, Iterable[Tuple[str, str]]]],
) -> Set[Tuple[str, str]]:
    """The sensitive columns the document holds that fact *index* reads.

    A fact whose columns are not given is taken to read every sensitive column of its table (the
    table its name starts with) that the document holds. When no table's name is a prefix of the
    fact's name (or the name is not a string), it is taken to read every sensitive column of every
    table the document holds, so the block over-lists and never under-lists.
    """
    name = document["invariants"][index].get("name")
    given = None if reads is None or not isinstance(name, str) else reads.get(name)
    tables = [
        table
        for table in document.get("tables", {})
        if isinstance(name, str) and name.startswith(f"{table}.")
    ]
    return _in_reads(document, sensitive, given, _held(document, sensitive, tables or None))


def sensitive_statistics(
    document: Mapping[str, Any],
    sensitive: Mapping[str, FrozenSet[str]],
    reads: Optional[Mapping[str, Iterable[Tuple[str, str]]]] = None,
    facts_read: Optional[Mapping[str, Iterable[Tuple[str, str]]]] = None,
) -> List[Dict[str, Any]]:
    """The ``sensitiveStatistics`` entries of *document*: each statistic and metric that
    involves a sensitive column, sorted by ``at`` by code point, ``columns`` sorted and distinct.

    Every object that holds ``definition``, anywhere in the document (the tables' columns,
    column pairs, cliques, calendars, periods, date pairs and histories, the relationships'
    statistics, dates and exposure, the reference tables), is a statistic or a metric. One
    involves the column whose list holds it, the other column of a ``columnPairs`` entry or a
    clique, the column its ``groupBy``, ``groupByBins``, ``per`` or ``groupByLink`` names, the
    columns a date pair, a calendar entry or a period names, and the dates and the lifetime of
    a relationship's dates and exposure.

    A consumer query involves the sensitive columns it reads, filters on or groups by: *reads*
    gives them for each query (by name) as ``(exposeId, column)`` pairs. A query that *reads*
    does not give involves every sensitive column the document holds. A fact involves the
    sensitive columns it reads: *facts_read* gives them for each fact (by name); a fact it does
    not give involves every sensitive column of its table that the document holds.
    """
    reached: Dict[str, Set[Tuple[str, str]]] = {}
    for top, part in document.items():
        if top == "confidentiality":
            continue
        for steps, statistic in _definitions(part, (top,)):
            at = format_pointer(steps)
            if top == "tables":
                involved = _in_table(document, steps, statistic, sensitive)
            elif top == "relationships":
                involved = _in_relationship(document, steps, statistic)
            elif top == "queries" and len(steps) > 1 and isinstance(steps[1], int):
                involved = _in_query(document, steps[1], sensitive, reads)
            elif top == "invariants" and len(steps) > 1 and isinstance(steps[1], int):
                involved = _in_fact(document, steps[1], sensitive, facts_read)
            else:
                # a section that holds no column of its own (a reference table is released only
                # where no column is sensitive): every sensitive column the document holds
                involved = _held(document, sensitive)
            reached[at] = involved
    entries: List[Dict[str, Any]] = []
    for at in sorted(reached):
        hit = sorted(
            (table, column)
            for table, column in reached[at]
            if column in sensitive.get(table, frozenset())
        )
        if hit:
            entries.append(
                {"at": at, "columns": [{"table": table, "column": column} for table, column in hit]}
            )
    return entries


def _with_perturbed(
    statistics: Sequence[Dict[str, Any]], perturbed: Iterable[str], tiers: List[str]
) -> List[str]:
    """*tiers*, with ``distorted`` beside them when a statistic carries cell perturbation.

    Each statistic of *statistics* that *perturbed* points at is marked ``perturbed``.
    """
    marked = set(perturbed)
    hit = [each for each in statistics if each["at"] in marked]
    for each in hit:
        each["perturbed"] = True
    if not hit:
        return tiers
    return [name for name in _TIERS if name in {*tiers, "distorted"} and name != "full"]


def build_block(
    *,
    document: Mapping[str, Any],
    contract: Mapping[str, Any],
    expose_ids: Sequence[str],
    sensitive: Mapping[str, FrozenSet[str]],
    release: Release,
    transforms: Sequence[Mapping[str, str]] = (),
    reads: Optional[Mapping[str, Iterable[Tuple[str, str]]]] = None,
    facts_read: Optional[Mapping[str, Iterable[Tuple[str, str]]]] = None,
    perturbed: Iterable[str] = (),
) -> Dict[str, Any]:
    """The ``confidentiality`` block for *document*, keys in the spec's order.

    ``tables`` lists a table whose classification differs from the block's, and the columns
    that declare a sensitivity, each only where the document holds the table and the column.
    ``transforms`` are the columns a distorted release moved, each ``{table, column, kind,
    family}``: those the document holds, sorted by table and then column; a distorted release
    that moved none the document holds is refused. ``reads`` gives, for each consumer query the
    document holds (by name), the ``(exposeId, column)`` pairs it reads, filters on or groups by;
    ``facts_read`` gives the same for each fact the document holds. ``perturbed`` holds the
    pointers of the statistics whose figures carry cell perturbation: each such entry of
    ``sensitiveStatistics`` is marked ``perturbed``, and the tier then names ``distorted``
    (beside ``coarse`` where the release is coarse) with no ``transforms`` of its own.
    """
    top, own = table_classifications(contract, expose_ids)
    statistics = sensitive_statistics(document, sensitive, reads, facts_read)
    tiers = _with_perturbed(statistics, perturbed, list(release.tiers))
    block: Dict[str, Any] = {"classification": top, "tier": tiers}
    tables: Dict[str, Any] = {}
    held = document.get("tables", {})
    for expose_id in expose_ids:
        if expose_id not in held:
            continue
        entry: Dict[str, Any] = {}
        if own.get(expose_id, top) != top:
            entry["classification"] = own[expose_id]
        levels = {
            name: level
            for name, level in column_sensitivities(contract, expose_id).items()
            if name in held[expose_id].get("columns", {})
        }
        if levels:
            entry["columns"] = dict(sorted(levels.items()))
        if entry:
            tables[expose_id] = entry
    if tables:
        block["tables"] = tables
    if release.distorted:
        block["transforms"] = _held_transforms(document, transforms)
    if release.coarse:
        assert release.coarsening is not None
        block["coarsening"] = release.coarsening.to_document()
    if statistics:
        block["sensitiveStatistics"] = statistics
    return block


def _held_transforms(
    document: Mapping[str, Any], transforms: Sequence[Mapping[str, str]]
) -> List[Dict[str, str]]:
    """The *transforms* of columns the document holds, sorted by table and column."""
    held = document.get("tables", {})
    found = [
        {key: each[key] for key in ("table", "column", "kind", "family")}
        for each in transforms
        if each["column"] in held.get(each["table"], {}).get("columns", {})
    ]
    found.sort(key=lambda each: (each["table"], each["column"]))
    if not found:
        raise ConfidentialityError(
            "profile_distorted_no_transform",
            "no column a rule distorts is in the profile, so the profile has nothing to state "
            "as distorted",
        )
    return found


# -- the coarse tier ---------------------------------------------------------------------------


def merge_edges(edges: Sequence[str], max_bins: int) -> List[str]:
    """*edges* cut to at most *max_bins* bins: every k-th edge kept, both ends kept.

    The smallest k that leaves at most *max_bins* bins; bins already few enough are unchanged.
    """
    bins = len(edges) - 1
    if bins <= max_bins:
        return list(edges)
    step = math.ceil(bins / max_bins)
    kept = list(edges[::step])
    if kept[-1] != edges[-1]:
        kept.append(edges[-1])
    return kept


def coarse_levels(
    counts: Mapping[str, int], max_levels: int
) -> Optional[Tuple[List[str], Dict[str, str]]]:
    """The levels a coarse release lists, and where each declared level goes.

    ``None`` when the levels are no more than *max_levels*. Else the *max_levels* most frequent
    (ties by code point) are kept and the rest are ``other``; the list is sorted by code point.
    """
    if len(counts) <= max_levels:
        return None
    ranked = sorted(counts, key=lambda level: (-counts[level], level))
    kept = set(ranked[:max_levels])
    listed = sorted([*kept, OTHER])
    return listed, {level: (level if level in kept else OTHER) for level in counts}


def refuse_declared_other(levels_by_column: Mapping[str, Sequence[str]]) -> None:
    """Refuse, before any record is read, a sensitive column that declares a level ``other``."""
    for name, levels in levels_by_column.items():
        if OTHER in levels:
            raise ConfidentialityError(
                "profile_coarse_declares_other",
                f"column {name!r} declares a level named {OTHER!r}, which a coarse profile uses "
                "for the levels it does not list",
            )


def share_base(rounding_base: int, share_step: Fraction, k: int) -> int:
    """The base each published count of a group of *k* records is a multiple of."""
    return max(rounding_base, math.ceil(share_step * k))


def coarsen_block(
    block: Mapping[str, Any],
    sensitive: FrozenSet[str],
    coarsening: Coarsening,
    levels: Mapping[str, Sequence[str]],
) -> Dict[str, Any]:
    """A declared block with the limits applied to its sensitive columns.

    Bin edges are merged to at most ``maxBins`` bins; a column in *levels* declares those levels
    (the ones it keeps, and ``other``); a statistic grouped by a sensitive column is left out,
    since the size of each group is a count of that column finer than the limits allow.
    """
    properties: List[Dict[str, Any]] = []
    for each in block["properties"]:
        column, by = each["column"], each.get("groupBy")
        if by in sensitive:
            continue
        changed = dict(each)
        if column in sensitive and "bins" in each:
            changed["bins"] = merge_edges(each["bins"], coarsening.max_bins)
        properties.append(changed)
    columns = dict(block["columns"])
    for name, listed in levels.items():
        columns[name] = {"support": {"values": list(listed)}, "maxCardinality": len(listed)}
    return {**block, "columns": columns, "properties": properties}


def drop_uncoarsenable(
    tables: Dict[str, Dict[str, Any]], sensitive: Mapping[str, FrozenSet[str]]
) -> None:
    """Take out, in place, what a coarse profile leaves out of a sensitive column.

    A ``calendar`` entry of a sensitive column (its levels are fixed, and past the limit) and a
    ``datePairs`` entry that names a sensitive column.
    """
    for table_id, table in tables.items():
        held = sensitive.get(table_id, frozenset())
        if not held:
            continue
        if "calendar" in table:
            kept = [each for each in table["calendar"] if each.get("column") not in held]
            _replace_or_drop(table, "calendar", kept)
        if "datePairs" in table:
            kept = [
                each
                for each in table["datePairs"]
                if each.get("start") not in held and each.get("end") not in held
            ]
            _replace_or_drop(table, "datePairs", kept)


def _replace_or_drop(table: Dict[str, Any], key: str, kept: List[Any]) -> None:
    if kept:
        table[key] = kept
    else:
        del table[key]


# -- reading a finished document ---------------------------------------------------------------


def _refuse(where: str, rule: str) -> ConfidentialityError:
    return ConfidentialityError(
        "profile_coarse_limit_broken", f"{where}: {rule} (a coarse profile keeps its limits)"
    )


def _listed(group: Mapping[str, Any]) -> int:
    members = group.get("support")
    return len(members) if isinstance(members, list) else 0


def _check_statistic(
    where: str, own: bool, statistic: Mapping[str, Any], held: FrozenSet[str],
    table_id: str, limits: Coarsening, sensitive: Mapping[str, FrozenSet[str]],
) -> None:  # fmt: skip
    """Check one statistic of a column; *own* says the column holding it is sensitive.

    *held* is the sensitive set of the table the statistic is in, and *sensitive* that of every
    table: a ``groupByLink`` column is a column of the link's parent table.
    """
    definition = statistic.get("definition")
    by = statistic.get("groupBy")
    grouped_by_sensitive = isinstance(by, str) and by in held
    bins = statistic.get("groupByBins")
    binned_by_sensitive = isinstance(bins, Mapping) and bins.get("column") in held
    per = statistic.get("per")
    per_sensitive = any(each in held for each in (per if isinstance(per, list) else ()))
    if own and (grouped_by_sensitive or binned_by_sensitive or per_sensitive):
        raise _refuse(where, "a statistic involves two sensitive columns")
    link = statistic.get("groupByLink")
    linked_by_sensitive = False
    if isinstance(link, Mapping):
        parent = link.get("parent")
        target = parent.get("table") if isinstance(parent, Mapping) else None
        linked_by_sensitive = link.get("column") in sensitive.get(str(target), frozenset())
    if grouped_by_sensitive or binned_by_sensitive or linked_by_sensitive:
        raise _refuse(where, "a statistic grouped by a sensitive column")
    if own and definition == "quantile/1":
        raise _refuse(where, "a quantile/1 of a sensitive column is not binned")
    if own and definition in ("marginalHistogram/1", "quantile/2"):
        if len(statistic.get("bins", ())) - 1 > limits.max_bins:
            raise _refuse(where, "more bins than maxBins")
    if own and definition == "levelHistogram/1":
        listed = statistic.get("levels", ())
        if len(listed) > limits.max_levels + 1 or (
            len(listed) > limits.max_levels and OTHER not in listed
        ):
            raise _refuse(where, "more levels than maxLevels")
    if own and definition == "support/1":
        for group in statistic.get("groups", ()):
            if _listed(group) > limits.max_levels + 1:
                raise _refuse(where, "more members than maxLevels")
    if per_sensitive and len(statistic.get("groups", ())) > limits.max_levels + 1:
        raise _refuse(where, "more groups than maxLevels")


def check_coarse(
    document: Mapping[str, Any],
    sensitive: Mapping[str, FrozenSet[str]],
    limits: Coarsening,
    queried: Optional[Mapping[str, Iterable[Tuple[str, str]]]] = None,
    facts_read: Optional[Mapping[str, Iterable[Tuple[str, str]]]] = None,
) -> None:
    """Refuse a document that holds, of a sensitive column, what a coarse profile does not.

    *queried* gives, for each consumer query the document holds (by name), the
    ``(exposeId, column)`` pairs the query reads. A query that reads a sensitive column, or one
    whose reads are not given while a column is sensitive, is refused: a query counts a column
    at the rounding base, finer than the limits allow.

    More bins than ``maxBins``, more levels, members or groups than ``maxLevels`` (and ``other``),
    a ``quantile/1`` statistic, a ``quantiles`` or ``distinctCount`` metric, a statistic that
    involves two sensitive columns, and any history, clique or column pair that names a
    sensitive column beyond those limits. Fail closed: a form this build does not coarsen is
    refused, never written.
    """
    anywhere = any(sensitive.values())
    for table_id, table in document.get("tables", {}).items():
        held = sensitive.get(table_id, frozenset())
        if not anywhere:
            continue
        for name, column in table.get("columns", {}).items():
            own = name in held
            where = f"tables.{table_id}.columns.{name}"
            if own:
                for metric in column.get("metrics", {}):
                    if metric in COARSE_UNBINNED_METRICS:
                        raise _refuse(f"{where}.metrics.{metric}", "a metric that is not binned")
            for index, statistic in enumerate(column.get("statistics", ())):
                _check_statistic(
                    f"{where}.statistics[{index}]",
                    own,
                    statistic,
                    held,
                    table_id,
                    limits,
                    sensitive,
                )
        for index, pair in enumerate(table.get("columnPairs", ())):
            if sum(1 for each in pair.get("columns", ()) if each in held) >= 2:
                raise _refuse(f"tables.{table_id}.columnPairs[{index}]", "two sensitive columns")
        for index, clique in enumerate(table.get("cliques", ())):
            where = f"tables.{table_id}.cliques[{index}]"
            named = [each for each in clique.get("columns", ()) if each in held]
            if len(named) >= 2:
                raise _refuse(where, "two sensitive columns")
            if named:
                _check_clique_domains(where, clique, held, limits)
        history = table.get("history")
        if isinstance(history, Mapping) and history_columns(history) & held:
            raise _refuse(f"tables.{table_id}.history", "a history of a sensitive column")
        for section, fields in (("calendar", ("column",)), ("datePairs", ("start", "end"))):
            for each in table.get(section) or ():
                if isinstance(each, Mapping) and any(each.get(field) in held for field in fields):
                    raise _refuse(
                        f"tables.{table_id}.{section}", "a sensitive column is not released"
                    )
                if section != "datePairs" or not isinstance(each, Mapping):
                    continue
                for statistic in each.get("statistics", ()):
                    by = statistic.get("groupBy") if isinstance(statistic, Mapping) else None
                    if not isinstance(statistic, Mapping) or (
                        by is not None and not isinstance(by, str)
                    ):
                        raise _refuse(
                            f"tables.{table_id}.{section}", "a malformed date pair statistic"
                        )
                    if by in held:
                        raise _refuse(
                            f"tables.{table_id}.{section}",
                            "a statistic grouped by a sensitive column",
                        )
        for position, period in enumerate(table.get("periods", ())):
            if period.get("column") in held:
                raise _refuse(
                    f"tables.{table_id}.periods[{position}]", "months of a sensitive column"
                )
    _check_relationships(document, sensitive, limits)
    _check_queries(document, sensitive, queried)
    _check_facts(document, sensitive, facts_read)
    for entry in sensitive_statistics(document, sensitive, queried, facts_read):
        if len(entry["columns"]) > 1:
            raise _refuse(entry["at"], "a statistic involves two sensitive columns")


def _check_queries(
    document: Mapping[str, Any],
    sensitive: Mapping[str, FrozenSet[str]],
    queried: Optional[Mapping[str, Iterable[Tuple[str, str]]]],
) -> None:
    """Refuse a consumer query that reads a sensitive column, or whose reads are not known."""
    if not any(sensitive.values()):
        return
    for index, query in enumerate(document.get("queries", ())):
        reads = None if queried is None else queried.get(query.get("name"))
        where = f"queries[{index}]"
        if reads is None:
            raise _refuse(where, "a query whose reads are not known")
        if any(column in sensitive.get(table, frozenset()) for table, column in reads):
            raise _refuse(where, "a query that reads a sensitive column")


def _check_facts(
    document: Mapping[str, Any],
    sensitive: Mapping[str, FrozenSet[str]],
    facts_read: Optional[Mapping[str, Iterable[Tuple[str, str]]]],
) -> None:
    """Refuse a fact that reads a sensitive column, or whose reads are not known."""
    if not any(sensitive.values()):
        return
    for index, fact in enumerate(document.get("invariants", ())):
        name = fact.get("name") if isinstance(fact, Mapping) else None
        reads = None if facts_read is None or not isinstance(name, str) else facts_read.get(name)
        where = f"invariants[{index}]"
        if reads is None:
            raise _refuse(where, "a fact whose reads are not known")
        if any(column in sensitive.get(table, frozenset()) for table, column in reads):
            raise _refuse(where, "a fact that reads a sensitive column")


def _check_relationships(
    document: Mapping[str, Any], sensitive: Mapping[str, FrozenSet[str]], limits: Coarsening
) -> None:
    """Refuse a relationship that holds, of a sensitive column, a date, an exposure or a grouped
    statistic: none of them is held to a coarse profile's limits."""
    for index, relationship in enumerate(document.get("relationships", ())):
        parent = relationship.get("parent", {}).get("table")
        child = relationship.get("child", {}).get("table")
        held_parent = sensitive.get(parent, frozenset())
        held_child = sensitive.get(child, frozenset())
        where = f"relationships[{index}]"
        for position, entry in enumerate(relationship.get("dates", ())):
            if entry.get("parent") in held_parent or entry.get("child") in held_child:
                raise _refuse(f"{where}.dates[{position}]", "dates of a sensitive column")
        for position, entry in enumerate(relationship.get("exposure", ())):
            if entry.get("start") in held_parent or entry.get("end") in held_parent:
                raise _refuse(f"{where}.exposure[{position}]", "an exposure of a sensitive column")
        for position, statistic in enumerate(relationship.get("statistics", ())):
            _check_statistic(
                f"{where}.statistics[{position}]", False, statistic,
                held_parent, parent, limits, sensitive,
            )  # fmt: skip


def _check_clique_domains(
    where: str, clique: Mapping[str, Any], held: FrozenSet[str], limits: Coarsening
) -> None:
    columns = clique.get("columns", ())
    domains = clique.get("domains")
    if isinstance(domains, list):
        for name, domain in zip(columns, domains, strict=False):
            if name not in held or not isinstance(domain, Mapping):
                continue
            if len(domain.get("bins", ())) - 1 > limits.max_bins:
                raise _refuse(where, "more bins than maxBins")
            if len(domain.get("levels", ())) > limits.max_levels + 1:
                raise _refuse(where, "more levels than maxLevels")
    levels = clique.get("levels")
    if isinstance(levels, list):
        for name, listed in zip(columns, levels, strict=False):
            if name in held and len(listed) > limits.max_levels + 1:
                raise _refuse(where, "more levels than maxLevels")
