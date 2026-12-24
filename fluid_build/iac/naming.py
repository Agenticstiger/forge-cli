# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Shared naming helpers for the IaC emitter plugins."""

from __future__ import annotations

import hashlib
from typing import Any


def safe_ident(value: Any) -> str:
    """Coerce an arbitrary string into a valid OpenTofu identifier.

    OpenTofu resource names allow letters, digits and underscores and may
    not start with a digit. Non-conforming characters become ``_``.
    """
    cleaned = "".join(c if (c.isalnum() or c == "_") else "_" for c in str(value))
    cleaned = cleaned.strip("_") or "x"
    if cleaned[0].isdigit():
        cleaned = f"r_{cleaned}"
    return cleaned


def unique_ident(value: str) -> str:
    """:func:`safe_ident`, plus a digest of ``value`` whenever folding changed it.

    ``safe_ident`` turns every character but letters, digits and ``_`` into
    ``_``, so ``data-eng`` and ``data_eng`` would meet at one address, a
    collision the contract cannot rename away.
    """
    folded = safe_ident(value)
    if folded == value:
        return folded
    return f"{folded}_{_digest(value, 8)}"


def digest_ident(value: str) -> str:
    """:func:`safe_ident` plus a 128-bit digest of ``value``, always: a name in a
    namespace other contracts share, such as a workspace folder.

    :func:`unique_ident` keeps a value that is already folded as it is, so a
    contract could name itself ``data_eng_<digest>`` and meet ``data-eng``'s
    folded form. Its 8 hex digits would not hold here either: ids that fold
    alike are endless (``_.-`` runs), so an author could search for one whose
    32-bit digest matches another product's. 128 bits leaves no such search.
    """
    return f"{safe_ident(value)}_{_digest(value, 32)}"


def bounded_ident(text: str, limit: int, sep: str = "_") -> str:
    """``text``, or, when it is longer than ``limit``, its first characters, ``sep`` and an
    8-digit digest of the whole: a name a service caps, whose cut forms stay distinct."""
    if len(text) <= limit:
        return text
    return f"{text[: limit - 9]}{sep}{_digest(text, 8)}"


def short_digest(value: str) -> str:
    """The first 12 hex digits of ``value``'s SHA-256: what keeps apart the names of one module
    whose folded parts could meet."""
    return _digest(value, 12)


def _digest(value: str, length: int) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


class TofuExpr(str):
    """A string the emitter built as a deliberate OpenTofu expression — a
    resource cross-reference like ``${google_bigquery_dataset.x.dataset_id}``.

    ``render_tofu_json`` escapes ``${`` / ``%{`` in every *contract-derived*
    string so a contract cannot inject OpenTofu interpolation, but leaves
    ``TofuExpr`` values untouched. Only ever construct one from emitter-
    controlled text (literal resource types/attributes + ``safe_ident``
    output) — never from raw contract content.
    """

    __slots__ = ()


def tofu_ref(expression: str) -> TofuExpr:
    """Wrap an emitter-built interpolation ``expression`` as ``${expression}``.

    For resource cross-references only. The renderer leaves the result
    un-escaped; every non-``TofuExpr`` string is treated as a literal.
    """
    return TofuExpr("${" + expression + "}")
