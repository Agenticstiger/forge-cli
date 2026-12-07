# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Cell perturbation in a profile: a sensitive sum dominance would withhold, released with noise.

An expose opts in with ``policy.privacy.sensitiveSums: perturb``. Its sensitive number columns
then have their sum released with keyed noise (:mod:`fluid_build.distortion._cells`) where the
output check would have withheld it for dominance: the cells of one grouping and their total
together, so the figures add up and none of them is the measured one. A grouping that cannot be
released this way (a small cell, a cell of two values, a negative contributor total, a cell the
audit refuses) is written exactly as it is without the opt-in, and the profile names why.

This module holds the opt-in, its refusals (all before any record is read) and the release.
The runner calls :func:`prepare` before it reads anything and :func:`apply` for each table.

**What is released.** For each sensitive number column, one grouping: the first declared grouped
``mean`` of the column in the order the block lists them, or the single cell of all records when
there is none. Its units are contributors (the contract's ``contributorKey``). Every cell is
perturbed together with a total that is the exact sum of the released cells, and the total is
what the ungrouped ``sum`` and the ungrouped ``mean/1`` of the column state. Each group's mean is
written as the registry spells a mean, from the released sum and never from the measured one.
None of the cells is withheld, so secondary suppression does not run on the grouping. The
released cells and the total are audited together with every other grouped mean of the column.

**When it does not apply.** A cell the output check withholds as small or as holding two values,
a contributor total below zero, rows no group holds that cannot be read, or an audit that fails:
the column is then written as it is without the opt-in, byte for byte, and the profile names the
column and the reason (never a value). No draw is made again.
"""

from __future__ import annotations

import datetime as dt
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from fluid_build.distortion import _cells
from fluid_build.distortion._keys import (
    DistortionError,
    DistortionKey,
    DistortionSecretMissing,
    SecretSource,
    read_key,
)
from fluid_build.policy._common import iter_exposes
from fluid_build.profiler import confidentiality, disclosure, holding
from fluid_build.profiler import review as review_file
from fluid_build.util.ref_confinement import format_pointer

__all__ = [
    "ExposeOptIn",
    "Outcome",
    "PerturbationRefused",
    "apply",
    "opted_in",
    "prepare",
    "scale_of",
]

_OPT_IN = "perturb"
_MEMBERS = frozenset({"basePercent", "secretEnv", "secretKeyring"})
_DISTORTING = frozenset({"scale", "shift", "permute"})
_INTEGER_TYPES = frozenset(
    "int integer int2 int4 int8 int16 int32 int64 tinyint smallint mediumint bigint long "
    "longint serial bigserial".split()
)
_SCALED_TYPES = frozenset("decimal dec numeric number".split())


class PerturbationRefused(Exception):
    """A cell perturbation the contract cannot ask for. ``event`` is a stable code."""

    def __init__(self, event: str, message: str):
        super().__init__(message)
        self.event = event


@dataclass(frozen=True)
class ExposeOptIn:
    """One expose that opts in: its key, its noise table, the base share and the columns."""

    key: DistortionKey = field(repr=False)
    table: _cells.NoiseTable = field(repr=False)
    base: Fraction
    #: The sensitive number columns whose sum is perturbed, each with its decimal scale.
    scales: Mapping[str, int]


def scale_of(type_name: Any) -> Optional[int]:
    """The decimal scale a column type states: 0 for a whole number type, ``None`` if unstated."""
    text = re.sub(r"\s+", "", str(type_name or "").lower())
    base = re.sub(r"\(.*\)$", "", text)
    if base in _INTEGER_TYPES:
        return 0
    if base not in _SCALED_TYPES:
        return None
    stated = re.fullmatch(r"[a-z]+\((\d+)(?:,(\d+))?\)", text)
    if stated is None:
        return None
    return int(stated.group(2) or 0)


def _privacy(expose: Mapping[str, Any]) -> Mapping[str, Any]:
    policy = expose.get("policy")
    found = policy.get("privacy") if isinstance(policy, Mapping) else None
    return found if isinstance(found, Mapping) else {}


def _asks(privacy: Mapping[str, Any], where: str) -> bool:
    """Whether the expose opts in; a value that is not one of the two is refused."""
    stated = privacy.get("sensitiveSums", "suppress")
    if stated not in ("suppress", _OPT_IN):
        raise PerturbationRefused(
            "profile_perturbation_invalid",
            f"{where}.sensitiveSums is suppress or perturb",
        )
    return bool(stated == _OPT_IN)


def opted_in(contract: Mapping[str, Any], expose_ids: Sequence[str]) -> bool:
    """Whether any of *expose_ids* opts in to cell perturbation (a plain read of the contract)."""
    wanted = set(expose_ids)
    return any(
        _privacy(expose).get("sensitiveSums") == _OPT_IN
        for expose in iter_exposes(dict(contract))
        if expose.get("exposeId") in wanted
    )


def _base(perturbation: Mapping[str, Any], where: str) -> Fraction:
    raw = perturbation.get("basePercent", 10)
    if isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal)):
        raise PerturbationRefused(
            "profile_perturbation_invalid", f"{where}.basePercent is a number from 10 to 100"
        )
    try:
        return _cells.validate_base(Fraction(str(raw)) / 100)
    except (ValueError, ZeroDivisionError):
        raise PerturbationRefused(
            "profile_perturbation_invalid",
            f"{where}.basePercent is a number from 10 to 100: the base may widen, not narrow",
        ) from None


def _source(perturbation: Mapping[str, Any], where: str) -> SecretSource:
    try:
        return SecretSource(perturbation.get("secretEnv"), perturbation.get("secretKeyring"))
    except DistortionError as exc:
        raise PerturbationRefused("profile_perturbation_invalid", f"{where}: {exc}") from None


def _scales(expose: Mapping[str, Any], sensitive: FrozenSet[str]) -> Dict[str, int]:
    """The sensitive columns of the expose that hold numbers of a stated scale, by column."""
    body = expose.get("contract")
    schema = body.get("schema") if isinstance(body, Mapping) else None
    found: Dict[str, int] = {}
    for entry in schema if isinstance(schema, list) else ():
        if not isinstance(entry, Mapping) or entry.get("name") not in sensitive:
            continue
        scale = scale_of(entry.get("type"))
        if scale is not None:
            found[str(entry["name"])] = scale
    return found


def _refuse_distorted(privacy: Mapping[str, Any], scales: Mapping[str, int], where: str) -> None:
    rules = privacy.get("masking")
    for rule in rules if isinstance(rules, list) else ():
        if (
            isinstance(rule, Mapping)
            and rule.get("strategy") in _DISTORTING
            and rule.get("column") in scales
        ):
            raise PerturbationRefused(
                "profile_perturbation_scaled_column",
                f"{where}: column {rule['column']} is sensitive and a {rule['strategy']} rule "
                "moves it, so its sum is not also perturbed. Use one or the other for a column.",
            )


def prepare(
    contract: Mapping[str, Any],
    expose_ids: Sequence[str],
    contributor_keys: Mapping[str, Tuple[str, ...]],
    sensitive: Mapping[str, FrozenSet[str]],
) -> Dict[str, ExposeOptIn]:
    """The exposes of *expose_ids* that opt in, each with its key, or the refusal.

    Every refusal is of the contract and the environment alone: nothing has been read. The
    secret is read here, once for each expose, and named only by where it was looked for.
    """
    wanted = set(expose_ids)
    found: Dict[str, ExposeOptIn] = {}
    for expose in iter_exposes(dict(contract)):
        expose_id = expose.get("exposeId")
        if not isinstance(expose_id, str) or expose_id not in wanted:
            continue
        privacy = _privacy(expose)
        where = f"exposes[{expose_id}].policy.privacy"
        asked = _asks(privacy, where)
        perturbation = privacy.get("perturbation")
        if not asked:
            if perturbation is not None:
                raise PerturbationRefused(
                    "profile_perturbation_not_opted_in",
                    f"{where}.perturbation is set and sensitiveSums is not perturb: set "
                    "sensitiveSums to perturb, or remove perturbation",
                )
            continue
        if perturbation is None:
            perturbation = {}
        if not isinstance(perturbation, Mapping) or set(perturbation) - _MEMBERS:
            raise PerturbationRefused(
                "profile_perturbation_invalid",
                f"{where}.perturbation holds basePercent, secretEnv and secretKeyring only",
            )
        if expose_id not in contributor_keys:
            raise PerturbationRefused(
                "profile_perturbation_needs_contributor_key",
                f"{where}.sensitiveSums is perturb and the expose declares no contributorKey: "
                "declare the primary key columns as contributorKey, so that each record is its "
                "own unit",
            )
        base = _base(perturbation, f"{where}.perturbation")
        source = _source(perturbation, f"{where}.perturbation")
        scales = _scales(expose, sensitive.get(expose_id, frozenset()))
        _refuse_distorted(privacy, scales, where)
        try:
            key = read_key(source)
        except DistortionSecretMissing as exc:
            raise PerturbationRefused("profile_perturbation_secret_missing", str(exc)) from None
        found[expose_id] = ExposeOptIn(key, _cells.NoiseTable(key), base, scales)
    return found


#: The contributor whose key has a null part; every record of it is one unit.
_NULL_KEY = "\x00null"
_LEFT_OUT_UNREAD = "rows no group holds cannot be read, so the sum is withheld"
_NOT_FORMED = (
    "the cells of the grouping do not add up to the column's total, so the sum is withheld"
)
_NO_OWNERS = "the groups do not name their contributors, so the sum is withheld"
_CANNOT_STATE = "a cell the output check withheld is too small to state, so the sum is withheld"

_Mean = Tuple[Any, Any, Dict[str, Any]]


@dataclass(frozen=True)
class Outcome:
    """What a table's release did: the pointers it perturbed, and how far each lies."""

    perturbed: Tuple[Tuple[str, Fraction], ...] = ()


def _text(part: Any) -> str:
    """The canonical text of one key value: the same value gives the same text from any source."""
    if isinstance(part, bool):
        return "true" if part else "false"
    if isinstance(part, Decimal):
        return format(part.normalize(), "f")
    if isinstance(part, (dt.datetime, dt.date)):
        return part.isoformat()
    if isinstance(part, (bytes, bytearray)):
        return bytes(part).hex()
    return str(part)


def _parts(key: holding.Key) -> Tuple[str, ...]:
    return (_NULL_KEY,) if key is None else tuple(_text(each) for each in key)


class _Cells:
    """The cells of one grouping: each a mapping of contributor to its non-zero total."""

    def __init__(self) -> None:
        self.totals: List[Dict[holding.Key, holding.Exact]] = []

    def add(self, owners: Sequence[holding.Key], values: Sequence[Fraction]) -> None:
        found = holding.totals_by_contributor(owners, values)
        self.totals.append({key: total for key, total in found.items() if total != 0})

    def release(
        self, opt: ExposeOptIn, expose_id: str, rule: disclosure.DisclosureRule, scale: int
    ) -> _cells.GroupingRelease:
        keyed = []
        for totals in self.totals:
            units = [_cells.unit_key(opt.key, expose_id, _parts(key)) for key in totals]
            keyed.append((_cells.cell_key(units), list(totals.values())))
        merged = holding.merge_totals(self.totals)
        whole = [total for total in merged.values() if total != 0]
        return _cells.release_grouping(keyed, opt.table, rule, opt.base, scale, total_units=whole)


def _retally(tally: "Counter[str]", old: str) -> None:
    """A figure that was withheld under *old* is published now."""
    if old == disclosure.FREE:
        return
    tally[old] -= 1
    if tally[old] <= 0:
        del tally[old]
    tally[disclosure.FREE] += 1


def _is_grouped(statistic: Any) -> bool:
    return bool(statistic.group_by is not None or statistic.grouping is not None)


def _other_totals(others: Sequence[_Mean]) -> List[Fraction]:
    """The exact sum of the published cells of each other grouped mean of the column."""
    found: List[Fraction] = []
    for _, measured, entry in others:
        published = Fraction(0)
        for group, written in zip(measured.groups, entry["groups"], strict=True):
            if written.get("status") == disclosure.FREE:
                published += sum((Fraction(value) for value in group.values), Fraction(0))
        found.append(published)
    return found


def _written_small(entries: Sequence[Mapping[str, Any]]) -> bool:
    """Whether any written group was withheld for being too small to state."""
    return any(
        each.get("status") in (disclosure.SMALL_COUNT, disclosure.WITHHELD)
        for entry in entries
        for each in entry["groups"]
    )


def apply(
    opt: ExposeOptIn,
    expose_id: str,
    read: Any,
    columns_doc: Dict[str, Dict[str, Any]],
    means: Sequence[_Mean],
    backend: Any,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    fractional_bits: int,
) -> Outcome:
    """Release each sensitive column's sum of this table with cell perturbation, in place.

    *read* holds the table's records and their contributors, *columns_doc* the table as the
    checks wrote it, and *means* every declared mean as ``(statistic, measured, written entry)``.
    A column that cannot be released so stays as the checks wrote it, and is named in the
    owners' notes. The counts of withheld statistics in *tally* follow what is written.
    """
    perturbed: List[Tuple[str, Fraction]] = []
    for name in sorted(opt.scales):
        done = _column(
            opt, expose_id, read, columns_doc, means, backend, rule, tally, fractional_bits, name
        )
        perturbed.extend(done)
    return Outcome(tuple(perturbed))


def _column(
    opt: ExposeOptIn,
    expose_id: str,
    read: Any,
    columns_doc: Dict[str, Dict[str, Any]],
    means: Sequence[_Mean],
    backend: Any,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    fractional_bits: int,
    name: str,
) -> List[Tuple[str, Fraction]]:
    doc = columns_doc.get(name)
    owners = read.owners
    raw = read.values.get(name)
    if doc is None or doc.get("domain") != "number" or owners is None or raw is None:
        return []
    if len(owners.keys) != len(raw):
        return []
    positions = [at for at, value in enumerate(raw) if value is not None]
    exact = [backend.read_value("number", raw[at], column=name, row_index=at) for at in positions]
    held = [owners.keys[at] for at in positions]
    mine = [each for each in means if each[0].column == name]
    grouped = [each for each in mine if _is_grouped(each[0])]
    chosen = grouped[0] if grouped else None
    cells = _Cells()
    if chosen is None:
        cells.add(held, exact)
    else:
        _, measured, entry = chosen
        if measured.left_out_unread:
            return _decline(owners, name, _LEFT_OUT_UNREAD)
        left = measured.left_out
        every = [*measured.groups, *([left] if left is not None and left.values else [])]
        if any(len(each.owners) != len(each.values) or not each.owners for each in every):
            return _decline(owners, name, _NO_OWNERS)
        for each in every:
            cells.add(each.owners, each.values)
    measured_total = sum(exact, Fraction(0))
    formed = sum((sum(t.values(), Fraction(0)) for t in cells.totals), Fraction(0))
    if formed != measured_total:
        return _decline(owners, name, _NOT_FORMED)
    release = cells.release(opt, expose_id, rule, opt.scales[name])
    if release.withheld or release.total is None or release.total_audit is None:
        return _decline(owners, name, release.reason)
    if chosen is not None and _written_small([chosen[2]]):
        return _decline(owners, name, _CANNOT_STATE)
    failed = _cells.audit(release.cells, release.total_audit, rule, _other_totals(grouped[1:]))
    if failed is not None:
        return _decline(owners, name, failed)
    return _write(
        expose_id, name, doc, chosen, release, measured_total, len(exact), backend, rule, tally,
        fractional_bits,
    )  # fmt: skip


def _decline(owners: Any, name: str, reason: str) -> List[Tuple[str, Fraction]]:
    owners.decline(f"{name} cell perturbation", reason)
    return []


def _write(
    expose_id: str,
    name: str,
    doc: Dict[str, Any],
    chosen: Optional[_Mean],
    release: _cells.GroupingRelease,
    measured_total: Fraction,
    present: int,
    backend: Any,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    fractional_bits: int,
) -> List[Tuple[str, Fraction]]:
    """Write the released figures of one column over what the checks wrote, and name them."""
    assert release.total is not None
    released_total = Fraction(release.total)
    grid = backend.encoder(fractional_bits)
    mean = next(each for each in backend.statistics() if each.identifier == "mean/1")

    def on_grid(figure: Fraction) -> str:
        spelled: str = mean.measure("", [grid(figure)])["Sx"]
        return spelled

    found: List[Tuple[str, Fraction]] = []
    base = ("tables", expose_id, "columns", name)
    metric = next((each for each in backend.metrics() if each.name == "sum"), None)
    written = doc.get("metrics", {}).get("sum")
    if metric is not None and written is not None:
        _retally(tally, written["status"])
        written["status"] = disclosure.FREE
        written.update(metric.spell(released_total))
        found.append(
            (
                format_pointer((*base, "metrics", "sum")),
                review_file.relative_distance(released_total, measured_total),
            )
        )
    statistics = doc.get("statistics", [])
    for position, entry in enumerate(statistics):
        if entry.get("definition") != "mean/1" or any(
            key in entry for key in ("groupBy", "groupByBins", "groupByLink")
        ):
            continue
        if chosen is not None and entry is chosen[2]:
            continue
        for each in entry["groups"]:
            _retally(tally, each["status"])
        entry["groups"] = [
            {
                "group": each.get("group", ""),
                "k": disclosure.round_count(present, rule),
                "Sx": on_grid(released_total),
                "status": disclosure.FREE,
            }
            for each in entry["groups"][:1]
        ]
        found.append(
            (
                format_pointer((*base, "statistics", position)),
                review_file.relative_distance(released_total, measured_total),
            )
        )
    if chosen is not None:
        _, measured, entry = chosen
        farthest = Fraction(0)
        # the cell of the rows no group holds, if any, is last and has no group to write
        for at, (group, value) in enumerate(zip(measured.groups, release.values, strict=False)):
            was = entry["groups"][at]
            _retally(tally, was["status"])
            published = dict(group.document)
            published["k"] = disclosure.round_count(group.k, rule)
            published["Sx"] = on_grid(Fraction(value))
            entry["groups"][at] = {**published, "status": disclosure.FREE}
            measured_here = sum((Fraction(each) for each in group.values), Fraction(0))
            farthest = max(farthest, review_file.relative_distance(Fraction(value), measured_here))
        position = next(at for at, each in enumerate(statistics) if each is entry)
        found.append((format_pointer((*base, "statistics", position)), farthest))
    return found
