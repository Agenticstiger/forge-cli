# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Keyed distortion: scale, shift and permute a column while keeping its type and the
contract's rules.

A masking rule with strategy ``scale``, ``shift`` or ``permute``
(``exposes[].policy.privacy.masking[]``) distorts a value instead of hiding it: a number is
multiplied by a keyed factor and rounded to the column's scale, a date or timestamp moves by
a keyed number of whole days, and a category's levels are relabelled by a keyed permutation.
Every parameter is derived from one secret the operator holds (:mod:`._keys`), drawn as
:mod:`._draws` describes, and shared by the columns the contract's rules relate
(:mod:`._families`), so the rules still hold on the result. Nothing records a parameter: a
run records which strategy moved which column, in which family.

Standard library only; never imported by ``fluid --help``.
"""

from __future__ import annotations

from ._draws import (
    DEFAULT_SCALE_BAND,
    DEFAULT_SHIFT_BAND,
    FACTOR_PLACES,
    ScaleBand,
    ShiftBand,
    factor_from_draws,
    permutation,
    scale_factor,
    shift_days,
)
from ._families import (
    CLASS_OF_KIND,
    KINDS,
    PERMUTE,
    SCALE,
    SHIFT,
    Family,
    FamilyConflict,
    Member,
    Request,
    resolve,
    type_class,
)
from ._keys import (
    DEFAULT_SECRET_ENV,
    DOMAIN_TAG,
    KEYRING_SERVICE,
    MIN_SECRET_BYTES,
    DistortionError,
    DistortionKey,
    DistortionSecretMissing,
    SecretSource,
    read_key,
)

__all__ = [
    "CLASS_OF_KIND",
    "DEFAULT_SCALE_BAND",
    "DEFAULT_SECRET_ENV",
    "DEFAULT_SHIFT_BAND",
    "DOMAIN_TAG",
    "FACTOR_PLACES",
    "KEYRING_SERVICE",
    "KINDS",
    "MIN_SECRET_BYTES",
    "PERMUTE",
    "SCALE",
    "SHIFT",
    "DistortionError",
    "DistortionKey",
    "DistortionSecretMissing",
    "Family",
    "FamilyConflict",
    "Member",
    "Request",
    "ScaleBand",
    "SecretSource",
    "ShiftBand",
    "factor_from_draws",
    "permutation",
    "read_key",
    "resolve",
    "scale_factor",
    "shift_days",
    "type_class",
]
