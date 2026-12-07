# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Cell perturbation: keyed noise on a sum that would otherwise be withheld for dominance.

A sum over the units of a cell (a contributor, or a record when none is declared) is released
with noise instead of being withheld when one or two units make it up. Small cells and cells
whose units hold two values stay withheld: noise does not hide a count.

**Keys.** Each unit has a 64-bit key derived from the secret. A cell's key is the sum of its
units' keys modulo 2**64, an integer, so neither the order of the units nor the way they are
sharded moves it, and the same set of units always lands on the same noise, in every
statistic and every run with the same secret. One unit more gives another key.

**Table.** The noise comes from a keyed table of 4096 rows. A row holds a mid-quantile of a
symmetric two-sided density on ``[-1, -h] U [h, 1]`` (the mirrored triangle with a hole of
the distortion scale draws, here as a share of the largest unit), kept as an exact fraction,
so the rows sum to exactly 0 and the multiset is symmetric. The order of the rows is keyed.
A cell reads the row its key's top twelve bits name, and a second, independent row for the
extra noise of a dominated cell.

**Noise.** Every cell moves by ``x1 * base * v`` (``x1`` the largest unit, ``v`` a row), so a
release does not show which cells were dominated. A dominated cell moves by
``s * (rest + x1 * p * (1 + |w| * EXTRA_SPREAD))`` instead, with ``s`` the sign of ``v``, ``rest`` what is
left after the two largest units, ``p`` the rule's p-ratio and ``w`` the extra row. Either sign
leaves the second-largest unit's estimate of the largest at least ``p * x1`` away from it.
The sum is rounded to the column's scale, half away from zero.

**Grouping.** The cells of one grouping are released together. If any cell is withheld the
grouping falls back whole. Otherwise its total is the exact sum of the released cells and gets
no noise of its own.

**Audit.** The cells as released are checked again before anything is written: the direct
estimate, the estimate by differencing against the total and against the sum of every other
released grouping of the same units, and that the cells add up to the total exactly. Any
failure sends the whole statistic back to suppression. A draw is never repeated, since which
draw was kept would leak.

Borrowed: the cell key method (Thompson, Broadfoot and Elazar 2013; Giessing and Tent 2019
for magnitude tables) and noise infusion (Evans, Zayatz and Slanta 1998). The code is new.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from fractions import Fraction
from typing import Iterable, List, Optional, Sequence, Tuple, Union

from fluid_build.profiler.disclosure import (
    CONCENTRATION,
    DOMINANCE_BY_ONE,
    DOMINANCE_BY_TWO,
    DisclosureRule,
    check_sum,
)

from ._keys import DistortionKey

Number = Union[int, Decimal, Fraction]
Released = Union[int, Decimal]

TABLE_ROWS = 4096
_ROW_SHIFT = 64 - 12
_MASK = 2**64 - 1
_PLACES = 12
_QUANTUM = Decimal(1).scaleb(-_PLACES)

#: The share of the largest unit a cell moves by, at most. Provisional, measured before use.
DEFAULT_BASE = Decimal("0.10")
#: How much the extra row widens the extra noise of a dominated cell.
EXTRA_SPREAD = Fraction(1, 4)
#: The smallest share of the largest unit a row moves a cell by.
DEFAULT_HOLE = Decimal("0.05")

NEGATIVE_UNIT = "a unit holds a negative amount, so the sum is withheld"
AUDIT_FAILED = "perturbation did not clear the audit"
_COUNT_CELL = "the cell is too small or holds at most two values, so the sum is withheld"


def validate_base(base: Number | str) -> Fraction:
    """A contract may raise the base share, never lower it below the default."""
    value = Fraction(str(base)) if isinstance(base, (str, Decimal)) else Fraction(base)
    if not Fraction(DEFAULT_BASE) <= value <= 1:
        raise ValueError(
            "the base noise share may be widened from the default, up to 1, not narrowed"
        )
    return value


def unit_key(key: DistortionKey, expose: str, unit_parts: Sequence[str]) -> int:
    """The 64-bit key of one unit of ``expose``, from the text of its identifying values."""
    return int.from_bytes(key.derive("cell-unit", expose, *unit_parts)[:8], "big")


def cell_key(unit_keys: Iterable[int]) -> int:
    """The cell's key: its units' keys summed modulo 2**64, in any order or sharding."""
    return sum(unit_keys) & _MASK


def _magnitudes(hole: Decimal) -> List[Fraction]:
    """Mid-quantiles of the one-sided triangle on ``[hole, 1]``, falling to 0 at 1."""
    half = TABLE_ROWS // 2
    out: List[Fraction] = []
    with localcontext() as ctx:
        ctx.prec = 40
        for i in range(half):
            u = (Decimal(i) + Decimal("0.5")) / half
            m = 1 - (1 - hole) * (1 - u).sqrt()
            m = min(max(m.quantize(_QUANTUM, rounding=ROUND_HALF_UP), hole), Decimal(1))
            out.append(Fraction(m))
    return out


class NoiseTable:
    """The keyed table of noise rows. It shows no row and no part of the secret."""

    __slots__ = ("_key", "hole", "rows")

    def __init__(self, key: DistortionKey, hole: Decimal = DEFAULT_HOLE) -> None:
        if not Decimal(0) < Decimal(hole) < Decimal(1):
            raise ValueError("the hole of a noise table lies strictly between 0 and 1")
        magnitudes = _magnitudes(Decimal(hole))
        half = TABLE_ROWS // 2
        # Index j < half is the negative side, largest magnitude first; j >= half the positive.
        values = [-m for m in reversed(magnitudes)] + magnitudes
        order = sorted(range(TABLE_ROWS), key=lambda j: key.derive("cell-table", str(j)))
        self._key = key
        self.hole = Fraction(Decimal(hole))
        self.rows: Tuple[Fraction, ...] = tuple(values[j] for j in order)

    def __repr__(self) -> str:
        return f"NoiseTable({TABLE_ROWS} rows)"

    __str__ = __repr__

    def row(self, ck: int) -> Fraction:
        return self.rows[(ck & _MASK) >> _ROW_SHIFT]

    def extra(self, ck: int) -> Fraction:
        pick = int.from_bytes(self._key.derive("cell-extra", str(ck))[:8], "big")
        return self.rows[pick >> _ROW_SHIFT]


def round_half_away(value: Fraction, scale: int) -> Released:
    """``value`` to ``scale`` decimal places, half away from zero; an int on scale 0."""
    if scale < 0:
        raise ValueError("a scale is a number of decimal places, 0 or more")
    unit = Fraction(10) ** scale
    scaled = abs(value) * unit
    whole = scaled.numerator // scaled.denominator
    if 2 * (scaled - whole) >= 1:
        whole += 1
    signed = -whole if value < 0 else whole
    if scale == 0:
        return int(signed)
    return Decimal(signed).scaleb(-scale)


@dataclass(frozen=True)
class PerturbedCell:
    """A released value, or a withheld cell with the reason; never the noise."""

    value: Optional[Released]
    withheld: bool
    reason: str = ""


def _withheld(reason: str) -> PerturbedCell:
    return PerturbedCell(None, True, reason)


def _fraction(number: Number | str) -> Fraction:
    return Fraction(str(number)) if isinstance(number, (Decimal, str)) else Fraction(number)


def perturb_cell(
    unit_totals: Sequence[Number],
    table: NoiseTable,
    ck: int,
    rule: DisclosureRule,
    base: Number | str,
    scale: int,
) -> PerturbedCell:
    """The sum of ``unit_totals`` (one per unit, summed already) with the cell's noise."""
    totals = [_fraction(t) for t in unit_totals]
    if any(t < 0 for t in totals):
        return _withheld(NEGATIVE_UNIT)
    total = sum(totals, Fraction(0))
    if total == 0:
        return PerturbedCell(round_half_away(Fraction(0), scale), False)
    verdict = check_sum(totals, rule)
    dominated = verdict.status in (DOMINANCE_BY_ONE, DOMINANCE_BY_TWO, CONCENTRATION)
    if not verdict.published and not dominated:
        return _withheld(_COUNT_CELL)
    ranked = sorted(totals, reverse=True)
    x1 = ranked[0]
    v = table.row(ck)
    if dominated:
        x2 = ranked[1] if len(ranked) > 1 else Fraction(0)
        rest = total - x1 - x2
        sign = 1 if v > 0 else -1
        noise = sign * (rest + x1 * rule.p * (1 + abs(table.extra(ck)) * EXTRA_SPREAD))
    else:
        noise = x1 * _fraction(base) * v
    return PerturbedCell(round_half_away(total + noise, scale), False)


@dataclass(frozen=True)
class AuditCell:
    """A cell as released, with the largest and second-largest unit as measured."""

    released: Fraction
    x1: Fraction
    x2: Fraction
    dominated: bool


def _clears(estimate: Fraction, cell: AuditCell, rule: DisclosureRule) -> bool:
    return abs(estimate - cell.x2 - cell.x1) >= rule.p * cell.x1


def audit(
    cells: Sequence[AuditCell],
    total: AuditCell,
    rule: DisclosureRule,
    other_totals: Sequence[Number] = (),
) -> Optional[str]:
    """``None`` when the released cells clear every check, else the reason to fall back whole.

    ``other_totals`` holds the sum of each other released grouping over the same units.
    """
    cell_sum = sum((c.released for c in cells), Fraction(0))
    if cell_sum != total.released:
        return AUDIT_FAILED
    if total.dominated and not _clears(total.released, total, rule):
        return AUDIT_FAILED
    others = [total.released, *(_fraction(o) for o in other_totals)]
    for cell in cells:
        if not cell.dominated:
            continue
        if not _clears(cell.released, cell, rule):
            return AUDIT_FAILED
        rest = cell_sum - cell.released
        if any(not _clears(m - rest, cell, rule) for m in others):
            return AUDIT_FAILED
    return None


@dataclass(frozen=True)
class GroupingRelease:
    """One grouping released as a whole, or falling back whole with the reason."""

    withheld: bool
    reason: str = ""
    cells: Tuple[AuditCell, ...] = ()
    values: Tuple[Released, ...] = ()
    total: Optional[Released] = None
    total_audit: Optional[AuditCell] = None


def _measure(totals: Sequence[Fraction], rule: DisclosureRule) -> Tuple[Fraction, Fraction, bool]:
    ranked = sorted(totals, reverse=True)
    x1 = ranked[0] if ranked else Fraction(0)
    x2 = ranked[1] if len(ranked) > 1 else Fraction(0)
    status = check_sum(list(totals), rule).status
    return x1, x2, status in (DOMINANCE_BY_ONE, DOMINANCE_BY_TWO, CONCENTRATION)


def release_grouping(
    cells: Sequence[Tuple[int, Sequence[Number]]],
    table: NoiseTable,
    rule: DisclosureRule,
    base: Number | str,
    scale: int,
    total_units: Optional[Sequence[Number]] = None,
) -> GroupingRelease:
    """Perturb every cell of one grouping; the total is the exact sum of the released cells.

    ``total_units`` are the units' totals over the whole grouping, one per unit: a unit that
    spans several cells counts once there, as the sum of its totals in them. The total's cell
    is audited on these. Left out, they are every cell's units taken together, which is right
    only when no unit is in two cells.
    """
    values: List[Released] = []
    audits: List[AuditCell] = []
    every: List[Fraction] = []
    for ck, unit_totals in cells:
        result = perturb_cell(unit_totals, table, ck, rule, base, scale)
        if result.withheld or result.value is None:
            return GroupingRelease(True, result.reason)
        totals = [_fraction(t) for t in unit_totals]
        x1, x2, dominated = _measure(totals, rule)
        values.append(result.value)
        audits.append(AuditCell(_fraction(result.value), x1, x2, dominated))
        every.extend(totals)
    total_value: Released = round_half_away(Fraction(0), scale)
    for value in values:
        total_value += value
    whole = every if total_units is None else [_fraction(t) for t in total_units]
    x1, x2, dominated = _measure(whole, rule)
    total_audit = AuditCell(_fraction(total_value), x1, x2, dominated)
    return GroupingRelease(False, "", tuple(audits), tuple(values), total_value, total_audit)


__all__ = [
    "AUDIT_FAILED",
    "DEFAULT_BASE",
    "DEFAULT_HOLE",
    "EXTRA_SPREAD",
    "NEGATIVE_UNIT",
    "TABLE_ROWS",
    "AuditCell",
    "GroupingRelease",
    "NoiseTable",
    "PerturbedCell",
    "audit",
    "cell_key",
    "perturb_cell",
    "release_grouping",
    "round_half_away",
    "unit_key",
    "validate_base",
]
