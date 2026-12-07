# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Keyed draws: a scale factor, a shift in whole days and a permutation of levels.

**Scale.** A factor ``f`` from a symmetric two-sided density with a hole around 1: the
mirrored triangle on ``[a, b]`` and ``[2 - b, 2 - a]``, with ``a = 1 + low`` and
``b = 1 + high``. On the upper side the density falls linearly from ``a`` to zero at ``b``
(``p(f) = (b - f) / (b - a)^2``), and the lower side mirrors it, so every factor changes a
value by at least ``low`` and at most ``high``, and ``E[f] = 1``: a total over many values
stays unbiased. The draw is keyed, not random: a tail bit picks the side and an independent
uniform ``v`` the magnitude, through the inverse CDF ``f = b - (b - a) * sqrt(1 - v)``.

With a contributor (the business a record belongs to), the tail is keyed on the contributor
alone, so every record and every family of one contributor moves the same way, and the
magnitude on the family and the contributor. A contributor's factor is fixed for good, so its
own trend over time survives while its level and its share of a total are hidden. One factor
for a whole family would keep every share exactly.

The factor is quantised to nine decimal places, so it is one exact decimal everywhere it is
used.

**Shift.** Whole days, uniform over ``-high .. -low`` and ``low .. high``: never zero. With a
contributor the days are keyed on the family and the contributor, so every date column of one
contributor moves by the same number of days.

**Permute.** The declared levels in canonical order (NFC, by code point) map, position by
position, to the same levels sorted by their keyed parameter: a uniform keyed permutation.
A draw that leaves every level where it was is replaced by the next draw, so a column never
lands as it was. A permutation of two levels has one such form, the swap, known without the
secret, so the plan refuses ``permute`` on a column with fewer than three levels.

Borrowed: the mirrored triangular fuzz factor, fixed per employer and shared by all its
establishments, is the noise infusion of the US Census Bureau's Quarterly Workforce
Indicators (Abowd, Stinson and Benedetto; Vilhuber, FCSM 2012), after Evans, Zayatz and
Slanta (Journal of Official Statistics 14(4), 1998). Bounded whole-day shifts keyed per
context follow Google Cloud Sensitive Data Protection's ``DateShiftConfig``; sorting levels on
a keyed hash is the keyed shuffle TIDE 2.0 (``susom/tide2-core``, MIT) uses.
"""

from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Dict, Optional, Sequence

from ._keys import DistortionKey

FACTOR_PLACES = 9
_QUANTUM = Decimal(1).scaleb(-FACTOR_PLACES)


@dataclass(frozen=True)
class ScaleBand:
    """The relative change a factor makes: at least ``low``, at most ``high`` (fractions)."""

    low: Decimal
    high: Decimal

    def __post_init__(self) -> None:
        low, high = Decimal(self.low), Decimal(self.high)
        if not (Decimal(0) < low < high < Decimal(1)):
            raise ValueError("a scale band needs 0 < low < high < 1, so it keeps a hole around 1")
        if any(bound != bound.quantize(_QUANTUM) for bound in (low, high)):
            raise ValueError(
                f"a scale band bound has at most {FACTOR_PLACES} decimal places as a fraction, "
                "the places a factor is held to"
            )
        object.__setattr__(self, "low", low)
        object.__setattr__(self, "high", high)


@dataclass(frozen=True)
class ShiftBand:
    """The whole days a shift moves a date: at least ``low``, at most ``high``, either way."""

    low: int
    high: int

    def __post_init__(self) -> None:
        if isinstance(self.low, bool) or isinstance(self.high, bool):
            raise ValueError("a shift band is whole days")
        if not (1 <= int(self.low) < int(self.high)):
            raise ValueError("a shift band needs 1 <= low < high, so no date stays where it was")


#: Every value moves by 5 % to 15 %, and a sum over many contributors stays within a few
#: percent. A contract may widen this band, never narrow it.
DEFAULT_SCALE_BAND = ScaleBand(Decimal("0.05"), Decimal("0.15"))
#: Every date moves by 3 to 60 days, one way or the other; a contract may widen this band.
DEFAULT_SHIFT_BAND = ShiftBand(3, 60)


def factor_from_draws(tail_up: bool, v: float, band: ScaleBand = DEFAULT_SCALE_BAND) -> Decimal:
    """The factor a tail and a uniform ``v`` in [0, 1) give (the inverse CDF)."""
    a = 1.0 + float(band.low)
    b = 1.0 + float(band.high)
    magnitude = b - (b - a) * math.sqrt(1.0 - v)
    up = Decimal(magnitude).quantize(_QUANTUM, rounding=ROUND_HALF_EVEN)
    # The quantised value never leaves [a, b]: clamp the last ulp of the float arithmetic.
    up = min(max(up, 1 + band.low), 1 + band.high)
    return up if tail_up else 2 - up


def scale_factor(
    key: DistortionKey,
    family: str,
    contributor: Optional[Sequence[str]] = None,
    band: ScaleBand = DEFAULT_SCALE_BAND,
) -> Decimal:
    """The factor of ``family``, or of one contributor within it (fixed across time)."""
    if contributor is None:
        tail = key.derive("scale/tail/family", family)[0] & 1
        v = key.uniform("scale/magnitude/family", family)
    else:
        parts = tuple(str(p) for p in contributor)
        tail = key.derive("scale/tail/contributor", str(len(parts)), *parts)[0] & 1
        v = key.uniform("scale/magnitude/contributor", family, str(len(parts)), *parts)
    return factor_from_draws(bool(tail), v, band)


def shift_days(
    key: DistortionKey,
    family: str,
    band: ShiftBand = DEFAULT_SHIFT_BAND,
    contributor: Optional[Sequence[str]] = None,
) -> int:
    """The whole days ``family`` moves, or one contributor within it: never zero."""
    span = band.high - band.low + 1
    if contributor is None:
        pick = key.below(2 * span, "shift/days", family)
    else:
        parts = tuple(str(p) for p in contributor)
        pick = key.below(2 * span, "shift/days/contributor", family, str(len(parts)), *parts)
    days = band.low + pick % span
    return days if pick >= span else -days


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


#: Draws tried before a permutation is given up on; a uniform draw is the identity with
#: probability 1/k! (one half for two levels), so a few suffice and the bound is never reached.
_PERMUTATION_DRAWS = 256


def permutation(key: DistortionKey, family: str, levels: Sequence[str]) -> Dict[str, str]:
    """``{level: the level it becomes}`` over the declared levels of ``family``.

    Never the identity: a draw that leaves every level where it was is replaced by the next
    deterministic draw, so a permuted column never lands as it was. One level has no other
    permutation and is refused. Two levels have only the swap, so a plan never permutes them
    (``DistortionPlan.build`` refuses a column with fewer than three levels).
    """
    canonical = sorted({_nfc(str(level)) for level in levels})
    if len(canonical) != len(levels):
        raise ValueError("a permutation's levels must be distinct (after NFC)")
    if len(canonical) < 2:
        raise ValueError("a permutation needs at least two levels")
    for attempt in range(_PERMUTATION_DRAWS):
        # The first draw keeps the parts it always had; a retry adds its number.
        extra = () if attempt == 0 else (str(attempt),)
        keyed = sorted(
            canonical,
            key=lambda level: (key.derive("permute/level", family, level, *extra), level),
        )
        mapping = dict(zip(canonical, keyed, strict=True))
        if any(src != dst for src, dst in mapping.items()):
            return mapping
    raise ValueError("no permutation other than the identity was drawn")


__all__ = [
    "DEFAULT_SCALE_BAND",
    "DEFAULT_SHIFT_BAND",
    "FACTOR_PLACES",
    "ScaleBand",
    "ShiftBand",
    "factor_from_draws",
    "permutation",
    "scale_factor",
    "shift_days",
]
