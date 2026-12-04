# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The references of a contract's ``privacy`` block (schema 0.7.7 preview) that a schema cannot check.

The block holds the owner's rules for a release of the product's records: the privacy unit
(``unit``), the most total privacy loss a release may state (``maxRho``), whether a release
must hold a formal guarantee (``formalDpRequired``), the smallest cell an output-checked
release may publish (``minimumCell``) and the columns that leave only under the formal
guarantee (``sensitiveColumns``). The JSON Schema checks the shape and the ranges; this
module checks that each expose and column the block names is declared, that a sensitive
column is listed once, and that ``maxRho`` is not NaN, which the schema's range lets through
(every comparison with NaN is false, so it would cap nothing).

The unit follows the privacy unit of a database that applies the policy itself (Snowflake's
``ENTITY KEY (column)`` on a privacy policy) and of SmartNoise SQL's metadata
(``private_id``): an expose, and a column of it when one entity spans several rows. The
ranges hold the numbers to forge's own defaults or stricter: ``maxRho`` at most the ceiling
of 1, ``minimumCell`` at least the default output check's threshold of 10 (ACRO's
``safe_threshold``). ``formalDpRequired: false`` is the one rule that loosens: the owner's
explicit opt-in to an output-checked release.
"""

from __future__ import annotations

import math
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from fluid_build.forge_datamodel.semantics_builder import (
    _exposes_by_id,
    declared_columns,
    echoed,
    nfc,
)

#: The most names an error lists before "and N more", and the most errors the check reports.
_MOST_NAMED = 10
_MOST_ERRORS = 10


def _named(names: Sequence[str]) -> str:
    """``names`` as a short list of escaped names, or "none"."""
    if not names:
        return "none"
    shown = ", ".join(echoed(name) for name in names[:_MOST_NAMED])
    rest = len(names) - _MOST_NAMED
    return f"{shown} and {rest} more" if rest > 0 else shown


def _text(value: Any) -> Optional[str]:
    """``value`` when it is a non-empty string, else ``None``: the schema refuses the rest."""
    return value if isinstance(value, str) and value else None


class _Exposes:
    """The contract's exposes by id, each expose's columns read once.

    A block may name the same expose many times, so its declared names, their set and their
    casefolded spellings are built on first use and kept: each reference then costs constant
    time, however many columns the expose declares.
    """

    def __init__(self, raw: List[Any]) -> None:
        self._by_id = _exposes_by_id(raw)
        self._listed: Optional[str] = None
        self._columns: Dict[str, Tuple[FrozenSet[str], Dict[str, str]]] = {}

    def unknown(self, where: str, expose_id: str) -> List[str]:
        """An error when ``expose_id`` names no expose of the contract."""
        if expose_id in self._by_id:
            return []
        if self._listed is None:
            self._listed = _named(sorted(self._by_id))
        return [
            f"{where}: {echoed(expose_id)} is not an exposeId of this contract (exposes: "
            f"{self._listed}). Name one of its exposes."
        ]

    def missing_column(self, where: str, expose_id: str, column: str) -> List[str]:
        """An error when the known expose ``expose_id`` does not declare ``column``."""
        if expose_id not in self._columns:
            names = declared_columns(self._by_id[expose_id][0])
            self._columns[expose_id] = (
                frozenset(names),
                {name.casefold(): name for name in names},
            )
        declared, folded = self._columns[expose_id]
        path = f"exposes[{_plain(expose_id)}]"
        if not declared:
            return [
                f"{where}: {path} declares no contract.schema columns, so {echoed(column)} cannot be "
                "checked. Declare the expose's columns."
            ]
        if column in declared:
            return []
        near = folded.get(column.casefold())
        hint = f" (did you mean {echoed(near)}?)" if near else ""
        return [
            f"{where}: {echoed(column)} is not a column of {path}{hint}. "
            "Name a column its contract.schema declares."
        ]

    def reference(self, where: str, expose_id: str, column: Optional[str]) -> List[str]:
        """Errors for a named expose and, when the expose is known, its column."""
        errors = self.unknown(f"{where}.expose", expose_id)
        if errors or column is None:
            return errors
        return self.missing_column(f"{where}.column", expose_id, column)


def _unit_errors(unit: Any, exposes: _Exposes) -> List[str]:
    """The unit's expose is declared, and so is its key column."""
    if not isinstance(unit, Mapping):
        return []
    expose_id = _text(unit.get("expose"))
    if expose_id is None:
        return []
    errors = exposes.unknown("privacy.unit.expose", expose_id)
    key = _text(unit.get("key"))
    if errors or key is None:
        return errors
    return exposes.missing_column("privacy.unit.key", expose_id, key)


def _sensitive_errors(columns: Any, exposes: _Exposes) -> List[str]:
    """Each sensitive column is declared and listed once (names compared after NFC)."""
    if not isinstance(columns, list):
        return []
    errors: List[str] = []
    seen: Dict[Tuple[str, str], int] = {}
    for index, entry in enumerate(columns):
        if not isinstance(entry, Mapping):
            continue
        expose_id, column = _text(entry.get("expose")), _text(entry.get("column"))
        if expose_id is None or column is None:
            continue
        where = f"privacy.sensitiveColumns[{index}]"
        first = seen.setdefault((nfc(expose_id), nfc(column)), index)
        if first != index:
            errors.append(
                f"{where}: {_pair(expose_id, column)} is listed already "
                f"(sensitiveColumns[{first}]). List each column once."
            )
            continue
        errors.extend(exposes.reference(where, expose_id, column))
    return errors


def _pair(expose_id: str, column: str) -> str:
    """``expose.column``, each part escaped only when it holds a character an error must not."""
    return f"{_plain(expose_id)}.{_plain(column)}"


def _plain(name: str) -> str:
    """``name`` as it is when it is short and printable, else escaped and cut."""
    return name if name.isprintable() and len(name) <= 80 else echoed(name)


def validate_privacy_block(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """``(errors, warnings)`` for the references of ``contract``'s ``privacy`` block.

    A block or member the schema refuses adds nothing here: ``fluid validate`` reports the
    schema's message for it. Every message names exposes and columns only.
    """
    block = contract.get("privacy")
    if not isinstance(block, Mapping):
        return [], []
    errors = _rho_errors(block.get("maxRho"))
    raw = contract.get("exposes")
    if isinstance(raw, list) and raw:
        exposes = _Exposes(raw)
        errors.extend(_unit_errors(block.get("unit"), exposes))
        errors.extend(_sensitive_errors(block.get("sensitiveColumns"), exposes))
    if len(errors) > _MOST_ERRORS:
        rest = len(errors) - _MOST_ERRORS
        errors = errors[:_MOST_ERRORS] + [
            f"privacy: {rest} more errors of this block are not shown."
        ]
    return errors, []


def _rho_errors(value: Any) -> List[str]:
    """An error when ``maxRho`` is NaN: the schema's range cannot refuse it."""
    if isinstance(value, float) and math.isnan(value):
        return ["privacy.maxRho: NaN caps nothing. Give a number above 0 and at most 1."]
    return []
