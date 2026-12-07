# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Cell perturbation: keyed noise on a sum that would otherwise be withheld for dominance.

A sum over the units of a cell (a contributor, or a record when none is declared) is released
with noise instead of being withheld when one or two units make it up. Small cells and cells
whose units hold two values stay withheld: noise does not hide a count.

**Keys.** Each unit has a 64-bit key derived from the secret and the text of its identifying
values. The same unit under one secret has the same key in every expose and every column: the
columns of a table share their draws on purpose, since independent draws per column would let
correlated columns average the noise out. A cell's key is the sum of its units' keys modulo
2**64, an integer, so neither the order of the units nor the way they are sharded moves it, and
the same set of units always lands on the same noise, in every statistic and every run with the
same secret. One unit more gives another key.

**Table.** The noise comes from a keyed table of 4096 rows. A row holds a mid-quantile of a
symmetric two-sided density on ``[-1, -h] U [h, 1]`` (the mirrored triangle with a hole of
the distortion scale draws, here as a share of the largest unit), kept as an exact fraction,
so the rows sum to exactly 0 and the multiset is symmetric. The order of the rows is keyed.

**Noise.** A cell that is not dominated moves by ``x1 * base * v`` (``x1`` the largest unit,
``v`` the row the cell key's top twelve bits name). A dominated cell moves by
``s * p * x1 * m`` instead, with ``p`` the rule's p-ratio, ``m = C_POS + K * |w|`` for
``s = +1`` and ``m = C_NEG + K * |w|`` for ``s = -1``, ``K`` the constant ``DOMINATED_SPREAD``,
``C_POS = 2`` and ``C_NEG = 1 + R / p``, where ``R`` bounds what the units below the two
largest hold as a share of ``x1`` in any dominated cell (``R = max(n * (1 - k) / k, p)`` for
the rule's dominance ``n`` and ``k``). The noise does not hold ``rest``, what is left after
the two largest units: the second-largest unit's estimate of the largest is then at least
``p * x1`` away for either sign, and the noise does not cancel ``rest`` for any sign. The sign
is drawn unbiased: ``s = -1`` with probability ``q = M_POS / (M_POS + M_NEG)``, where
``M = C + K * E|w|`` and ``E|w|`` is the exact mean magnitude of the table's rows, so the noise
has mean 0. A dominated cell's sign and ``|w|`` are keyed on its two largest units alone (their
unit keys in a fixed order, the one unit when there is one), so they hold while small units come
and go in the cell. The sum is rounded to the column's scale, half away from zero. When the rule
leaves no room (``1 - p * (C_NEG + K)`` not above 0) a dominated cell is not perturbed, and the
grouping falls back whole.

**Grouping.** The cells of one grouping are released together. If any cell is withheld the
grouping falls back whole. Otherwise its total is the exact sum of the released cells and gets
no noise of its own.

**Audit.** The cells as released are checked again before anything is written: the direct
estimate, the estimate by differencing against the total and against the sum of every other
released grouping of the same units, that the cells add up to the total exactly, and the width
of the inversion. Knowing the mechanism, the sign of a dominated cell and ``rest`` and ``x2``,
the values of ``x1`` that agree with the released figure over ``|w|`` in ``[h, 1]`` form an
interval, and it must be at least ``p * x1`` wide. Any failure sends the whole statistic back
to suppression. A draw is never repeated, since which draw was kept would leak.

**Limits.** With the sign known from outside, ``x1`` is bounded to an interval about
``p * x1`` wide or more, the known limit of noise infusion. Profiles of a column from before
the opt-in combine with the ones after it.

Borrowed: the cell key method (Thompson, Broadfoot and Elazar 2013; Giessing and Tent 2019
for magnitude tables) and noise infusion (Evans, Zayatz and Slanta 1998). The code is new.
"""

from __future__ import annotations

from dataclasses import dataclass, field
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
#: How much the magnitude row widens the noise of a dominated cell.
DOMINATED_SPREAD = Fraction(3, 2)
#: The constant of a dominated cell's noise when its sign is positive.
C_POS = Fraction(2)
#: The smallest share of the largest unit a row moves a cell by.
DEFAULT_HOLE = Decimal("0.05")

NEGATIVE_UNIT = "a unit holds a negative amount, so every sum of the column is withheld"
AUDIT_FAILED = "perturbation did not clear the audit, so every sum of the column is withheld"
_COUNT_CELL = (
    "the cell is too small or holds at most two values, so every sum of the column is withheld"
)


def validate_base(base: Number | str) -> Fraction:
    """A contract may raise the base share, never lower it below the default."""
    value = Fraction(str(base)) if isinstance(base, (str, Decimal)) else Fraction(base)
    if not Fraction(DEFAULT_BASE) <= value <= 1:
        raise ValueError(
            "the base noise share may be widened from the default, up to 1, not narrowed"
        )
    return value


def unit_key(key: DistortionKey, unit_parts: Sequence[str]) -> int:
    """The 64-bit key of one unit, from the text of its identifying values.

    The same unit under one secret has the same key in every expose and every column, on
    purpose: the draws are shared, so that independent draws could not be averaged out.
    """
    return int.from_bytes(key.derive("cell-unit", *unit_parts)[:8], "big")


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

    __slots__ = ("_key", "hole", "mean_magnitude", "rows")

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
        #: The exact mean of the rows' magnitudes.
        self.mean_magnitude: Fraction = sum(magnitudes, Fraction(0)) / half
        self.rows: Tuple[Fraction, ...] = tuple(values[j] for j in order)

    def __repr__(self) -> str:
        return f"NoiseTable({TABLE_ROWS} rows)"

    __str__ = __repr__

    def row(self, ck: int) -> Fraction:
        return self.rows[(ck & _MASK) >> _ROW_SHIFT]

    def top_draw(self, unit_keys: Sequence[int]) -> Tuple[int, Fraction]:
        """The draws of a dominated cell, from the keys of its (at most two) largest units.

        A 64-bit uniform for the sign and the magnitude of one row, from one keyed derivation.
        """
        ordered = sorted(unit_keys, reverse=True)[:2]
        block = self._key.derive("cell-top", *(str(each) for each in ordered))
        uniform = int.from_bytes(block[:8], "big")
        pick = int.from_bytes(block[8:16], "big")
        return uniform, abs(self.rows[pick >> _ROW_SHIFT])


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
    #: The sign of a dominated cell's noise, for the audit; 0 for any other cell.
    sign: int = field(default=0, repr=False)


def _withheld(reason: str) -> PerturbedCell:
    return PerturbedCell(None, True, reason)


def _fraction(number: Number | str) -> Fraction:
    return Fraction(str(number)) if isinstance(number, (Decimal, str)) else Fraction(number)


def negative_constant(rule: DisclosureRule) -> Fraction:
    """``C_NEG = 1 + R / p``: ``R`` bounds ``rest / x1`` in every cell the rule calls dominated."""
    reach = max(rule.dominance_n * (1 - rule.k) / rule.k, rule.p)
    return 1 + reach / rule.p


def has_room(rule: DisclosureRule) -> bool:
    """Whether the rule leaves room for a dominated cell's noise: ``1 - p * (C_NEG + K) > 0``."""
    return bool(1 - rule.p * (negative_constant(rule) + DOMINATED_SPREAD) > 0)


def negative_share(rule: DisclosureRule, table: NoiseTable) -> Fraction:
    """``q``, the chance of a negative sign, which makes the noise of a dominated cell mean 0."""
    spread = DOMINATED_SPREAD * table.mean_magnitude
    positive = C_POS + spread
    negative = negative_constant(rule) + spread
    return positive / (positive + negative)


def perturb_cell(
    unit_totals: Sequence[Number],
    table: NoiseTable,
    ck: int,
    rule: DisclosureRule,
    base: Number | str,
    scale: int,
    unit_keys: Optional[Sequence[int]] = None,
) -> PerturbedCell:
    """The sum of ``unit_totals`` (one per unit, summed already) with the cell's noise.

    A dominated cell needs ``unit_keys``, one per unit and in the same order: its draws are
    keyed on its two largest units.
    """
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
    x1 = max(totals)
    if not dominated:
        noise = x1 * _fraction(base) * table.row(ck)
        return PerturbedCell(round_half_away(total + noise, scale), False)
    if unit_keys is None or len(unit_keys) != len(totals):
        raise ValueError("a dominated cell needs one unit key for each of its units")
    if not has_room(rule):
        return _withheld(AUDIT_FAILED)
    ranked = sorted(zip(totals, unit_keys, strict=True), reverse=True)
    uniform, magnitude = table.top_draw([each for _, each in ranked[:2]])
    sign = -1 if Fraction(uniform, 2**64) < negative_share(rule, table) else 1
    constant = negative_constant(rule) if sign < 0 else C_POS
    noise = sign * rule.p * x1 * (constant + DOMINATED_SPREAD * magnitude)
    return PerturbedCell(round_half_away(total + noise, scale), False, "", sign)


@dataclass(frozen=True)
class AuditCell:
    """A cell as released, with the largest and second-largest unit as measured.

    ``rest`` is what the other units hold and ``sign`` the sign of a dominated cell's noise; a
    cell with sign 0 (a total, or one the noise is not known for) gets no inversion check.
    """

    released: Fraction
    x1: Fraction
    x2: Fraction
    dominated: bool
    rest: Fraction = Fraction(0)
    sign: int = field(default=0, repr=False)


def _clears(estimate: Fraction, cell: AuditCell, rule: DisclosureRule) -> bool:
    return abs(estimate - cell.x2 - cell.x1) >= rule.p * cell.x1


def _inversion_clears(cell: AuditCell, rule: DisclosureRule, hole: Fraction) -> bool:
    """Whether the values of ``x1`` that fit the released figure span ``p * x1`` or more.

    With the sign, ``rest`` and ``x2`` known, ``Y = released - x2 - rest = x1 * D(a)`` and
    ``D(a) = 1 + s * p * (C_s + K * a)`` for the magnitude ``a`` in ``[hole, 1]``.
    """
    constant = negative_constant(rule) if cell.sign < 0 else C_POS
    low = 1 + cell.sign * rule.p * (constant + DOMINATED_SPREAD * hole)
    high = 1 + cell.sign * rule.p * (constant + DOMINATED_SPREAD)
    if low <= 0 or high <= 0:
        return False
    observed = cell.released - cell.x2 - cell.rest
    width = abs(observed) * rule.p * DOMINATED_SPREAD * (1 - hole) / (low * high)
    return width >= rule.p * cell.x1


def audit(
    cells: Sequence[AuditCell],
    total: AuditCell,
    rule: DisclosureRule,
    other_totals: Sequence[Number] = (),
    hole: Fraction = Fraction(DEFAULT_HOLE),
) -> Optional[str]:
    """``None`` when the released cells clear every check, else the reason to fall back whole.

    ``other_totals`` holds the sum of each other released grouping over the same units; ``hole``
    is the noise table's.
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
        if cell.sign != 0 and not _inversion_clears(cell, rule, hole):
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


def _measure(
    totals: Sequence[Fraction], rule: DisclosureRule
) -> Tuple[Fraction, Fraction, Fraction, bool]:
    ranked = sorted(totals, reverse=True)
    x1 = ranked[0] if ranked else Fraction(0)
    x2 = ranked[1] if len(ranked) > 1 else Fraction(0)
    rest = sum(totals, Fraction(0)) - x1 - x2
    status = check_sum(list(totals), rule).status
    return x1, x2, rest, status in (DOMINANCE_BY_ONE, DOMINANCE_BY_TWO, CONCENTRATION)


def release_grouping(
    cells: Sequence[Tuple[int, Sequence[Number], Sequence[int]]],
    table: NoiseTable,
    rule: DisclosureRule,
    base: Number | str,
    scale: int,
    total_units: Optional[Sequence[Number]] = None,
) -> GroupingRelease:
    """Perturb every cell of one grouping; the total is the exact sum of the released cells.

    Each cell is ``(cell key, unit totals, unit keys)``. ``total_units`` are the units' totals
    over the whole grouping, one per unit: a unit that spans several cells counts once there, as
    the sum of its totals in them. The total's cell is audited on these. Left out, they are every
    cell's units taken together, which is right only when no unit is in two cells.
    """
    values: List[Released] = []
    audits: List[AuditCell] = []
    every: List[Fraction] = []
    for ck, unit_totals, unit_keys in cells:
        result = perturb_cell(unit_totals, table, ck, rule, base, scale, unit_keys)
        if result.withheld or result.value is None:
            return GroupingRelease(True, result.reason)
        totals = [_fraction(t) for t in unit_totals]
        x1, x2, rest, dominated = _measure(totals, rule)
        values.append(result.value)
        audits.append(AuditCell(_fraction(result.value), x1, x2, dominated, rest, result.sign))
        every.extend(totals)
    total_value: Released = round_half_away(Fraction(0), scale)
    for value in values:
        total_value += value
    whole = every if total_units is None else [_fraction(t) for t in total_units]
    x1, x2, rest, dominated = _measure(whole, rule)
    total_audit = AuditCell(_fraction(total_value), x1, x2, dominated, rest)
    return GroupingRelease(False, "", tuple(audits), tuple(values), total_value, total_audit)


__all__ = [
    "AUDIT_FAILED",
    "C_POS",
    "DEFAULT_BASE",
    "DEFAULT_HOLE",
    "DOMINATED_SPREAD",
    "NEGATIVE_UNIT",
    "TABLE_ROWS",
    "AuditCell",
    "GroupingRelease",
    "NoiseTable",
    "PerturbedCell",
    "audit",
    "cell_key",
    "has_room",
    "negative_constant",
    "negative_share",
    "perturb_cell",
    "release_grouping",
    "round_half_away",
    "unit_key",
    "validate_base",
]
