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
The runner calls :func:`prepare` before it reads anything.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any, Dict, FrozenSet, Mapping, Optional, Sequence, Tuple

from fluid_build.distortion import _cells
from fluid_build.distortion._keys import (
    DistortionError,
    DistortionKey,
    DistortionSecretMissing,
    SecretSource,
    read_key,
)
from fluid_build.policy._common import iter_exposes

__all__ = [
    "ExposeOptIn",
    "PerturbationRefused",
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
