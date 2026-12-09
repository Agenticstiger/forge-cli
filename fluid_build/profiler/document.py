# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The profile document: PROFILE-SPEC formats 1-0-0 to 1-7-0, its canonical bytes and digest.

flux-engine ``docs/spec/PROFILE-SPEC.md`` §1 fixes the shape: the OpenLineage
facet envelope (``_producer``, ``_schemaURL``), the grid (``encoding``), the
disclosure rules by name, and one table per FLUID ``exposeId``. A count is a JSON
integer from 0 to 2^53 - 1, every other number a decimal string, every string in
Unicode Normalization Form C, and no float appears anywhere.

The digest is flux-engine's ``jcs-document``: ``sha256:`` and the hex sha256 of
the RFC 8785 canonical bytes. :func:`canonical_bytes` uses ``rfc8785``, the
Trail of Bits implementation flux-engine digests with, so both sides compute one
digest from one implementation. The file holds exactly those bytes, so its sha256
is the digest a Simulation pins.

A profile names the least format that holds it (:func:`schema_url_for`): 1-0-0, unless it
holds a ``quantile/2`` statistic (1-1-0), an ``invariants`` section (1-2-0), a statistic
grouped by a link (1-3-0), a table released whole under ``references`` (1-3-0), or a rank
correlation, a statistic grouped by the bins of a column
or a relationship's statistic grouped by a parent column (1-4-0), or a column's ``nullCount/2``, a
member of a table's ``history`` that carries noise, or a query's statistic that carries noise or a
``unit`` (1-5-0), or a tracked column's ``structural`` pairs in a table's ``history`` (1-6-0).
A table's ``datePairs``, ``calendar`` and ``history`` and
a relationship's ``dates``, ``structural`` and ``exposure`` are forms of 1-3-0. A profile without one of
them keeps the bytes it had.

A document that breaks a rule is refused here, before anything is written. The
refusal names where in the document the problem is, never a value.
"""

from __future__ import annotations

import hashlib
import unicodedata
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Sequence

from fluid_build.profiler import holding
from fluid_build.profiler.disclosure import MAX_COUNT, DisclosureRule

__all__ = [
    "DEFAULT_FRACTIONAL_BITS",
    "DocumentError",
    "MAX_FRACTIONAL_BITS",
    "PRODUCER_REPOSITORY",
    "PUBLIC_RULE",
    "SCHEMA_URL",
    "SCHEMA_URL_1_1_0",
    "SCHEMA_URL_1_2_0",
    "SCHEMA_URL_1_3_0",
    "SCHEMA_URL_1_4_0",
    "SCHEMA_URL_1_5_0",
    "SCHEMA_URL_1_6_0",
    "SCHEMA_URL_1_7_0",
    "build_document",
    "canonical_bytes",
    "check_fractional_bits",
    "digest_of",
    "producer_uri",
    "schema_url_for",
]

#: The format a profile names unless it needs the next one. A later format is a new URL
#: (PROFILE-SPEC §8).
SCHEMA_URL = "https://agenticstiger.github.io/flux/engine/spec/profile/1-0-0/FluxProfile.json"

#: Format 1-1-0 adds the ``quantile/2`` statistic and changes nothing 1-0-0 says
#: (``flux_stats.profile.SCHEMA_URL_1_1_0``; a test keeps the two equal).
SCHEMA_URL_1_1_0 = "https://agenticstiger.github.io/flux/engine/spec/profile/1-1-0/FluxProfile.json"
#: Format 1-2-0, which adds the ``invariants`` section (``flux_stats.profile.SCHEMA_URL_1_2_0``;
#: a test keeps the two equal).
SCHEMA_URL_1_2_0 = "https://agenticstiger.github.io/flux/engine/spec/profile/1-2-0/FluxProfile.json"

#: Format 1-3-0, which adds ``groupByLink`` among other forms (``flux_stats.profile.SCHEMA_URL_1_3_0``;
#: a test keeps the two equal).
SCHEMA_URL_1_3_0 = "https://agenticstiger.github.io/flux/engine/spec/profile/1-3-0/FluxProfile.json"
#: Format 1-4-0, which adds the rank correlations, ``rowFloor``, ``groupByBins``, the cliques of
#: ``cliqueMarginal/2`` and a ``groupBy`` on a relationship's statistic
#: (``flux_stats.profile.SCHEMA_URL_1_4_0``; a test keeps the two equal).
SCHEMA_URL_1_4_0 = "https://agenticstiger.github.io/flux/engine/spec/profile/1-4-0/FluxProfile.json"
#: Format 1-5-0, which adds a column's ``nullCount/2``, a ``noise`` block on a member of a table's
#: ``history`` and a query's ``unit`` and noisy statistic (``flux_stats.profile.SCHEMA_URL_1_5_0``;
#: a test keeps the two equal).
SCHEMA_URL_1_5_0 = "https://agenticstiger.github.io/flux/engine/spec/profile/1-5-0/FluxProfile.json"

#: Format 1-6-0, which adds a tracked column's ``structural`` pairs in a table's ``history`` and the
#: cover of a release (``records``, ``covers``, ``leavesOut``) in the ``privacy`` block
#: (``flux_stats.profile.SCHEMA_URL_1_6_0``; a test keeps the two equal).
SCHEMA_URL_1_6_0 = "https://agenticstiger.github.io/flux/engine/spec/profile/1-6-0/FluxProfile.json"

#: Format 1-7-0, which adds the ``confidentiality`` block (``flux_stats.profile.SCHEMA_URL_1_7_0``;
#: a test keeps the two equal). A profile names it only when it holds the block.
SCHEMA_URL_1_7_0 = "https://agenticstiger.github.io/flux/engine/spec/profile/1-7-0/FluxProfile.json"

#: The statistics only format 1-1-0 holds.
_ADDED_IN_1_1_0 = frozenset({"quantile/2"})

#: ``_producer`` names this repository, at the release that wrote the profile.
PRODUCER_REPOSITORY = "https://github.com/Agenticstiger/forge-cli"

#: The disclosure rule a table released whole names: it applied no check, so its entry is empty
#: (PROFILE-SPEC section 5b, ``{}`` for "nothing was applied").
PUBLIC_RULE = "public"

#: The grid a profile declares unless told otherwise: KERNEL-SPEC §12's default,
#: which a fidelity block that declares no ``encoding`` uses too. ``mean/1`` is
#: formed on it, and the check compares the two only on one grid (PROFILE-SPEC
#: §7). Column metrics are read in their own domain, never on the grid.
DEFAULT_FRACTIONAL_BITS = 16

#: The widest grid PROFILE-SPEC §2 allows.
MAX_FRACTIONAL_BITS = 128


class DocumentError(ValueError):
    """A document that PROFILE-SPEC refuses; the message names where, never a value."""


def check_fractional_bits(fractional_bits: Any) -> None:
    """Refuse a grid PROFILE-SPEC §2 does not allow: a whole number from 0 to 128."""
    if isinstance(fractional_bits, bool) or not isinstance(fractional_bits, int):
        raise DocumentError("encoding.fractionalBits is a whole number")
    if not 0 <= fractional_bits <= MAX_FRACTIONAL_BITS:
        raise DocumentError(f"encoding.fractionalBits lies from 0 to {MAX_FRACTIONAL_BITS}")


def producer_uri(version: str) -> str:
    """The ``_producer`` URI: the profiler's source tree at this release's tag."""
    return f"{PRODUCER_REPOSITORY}/tree/v{version}/fluid_build/profiler"


#: The definitions of a ``columnPairs`` entry that only format 1-4-0 holds.
_RANK_DEFINITIONS = frozenset({"kendallTau/1", "spearmanRho/1"})


#: The definition of a column's noisy count of its known and NULL rows, a form of format 1-5-0.
_NULL_COUNT = "nullCount/2"


def _statistic_format(statistic: Mapping[str, Any]) -> int:
    """The format, as a number from 0 (1-0-0) to 5 (1-5-0), that one column statistic needs."""
    if statistic.get("definition") == _NULL_COUNT:
        return 5
    if "groupByBins" in statistic or "rowFloor" in statistic:
        return 4
    if "groupByLink" in statistic or "per" in statistic:
        return 3
    return 1 if statistic.get("definition") in _ADDED_IN_1_1_0 else 0


def _members_of(history: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The statistics a table's ``history`` holds: its members, the tracked columns', ``reasons``."""
    found: List[Mapping[str, Any]] = []
    for key, member in history.items():
        if key == "columns" and isinstance(member, Mapping):
            for tracked in member.values():
                found.extend(each for each in tracked.values() if isinstance(each, Mapping))
        elif isinstance(member, Mapping):
            found.append(member)
    return found


def _table_format(table: Mapping[str, Any]) -> int:
    needed = 3 if "datePairs" in table or "calendar" in table or "history" in table else 0
    history = table.get("history", {})
    if any("noise" in each for each in _members_of(history)):
        needed = 5
    tracked = history.get("columns") if isinstance(history, Mapping) else None
    if isinstance(tracked, Mapping) and any(
        isinstance(each, Mapping) and "structural" in each for each in tracked.values()
    ):
        needed = 6
    if "cliqueSelection" in table or any(
        each.get("definition") == "cliqueMarginal/2" for each in table.get("cliques", ())
    ):
        needed = max(needed, 4)
    for column in table.get("columns", {}).values():
        needed = max([needed, *(_statistic_format(each) for each in column.get("statistics", ()))])
    for pair in table.get("columnPairs", ()):
        if any(each.get("definition") in _RANK_DEFINITIONS for each in pair.get("statistics", ())):
            needed = max(needed, 4)
    return needed


def _relationship_format(relationship: Mapping[str, Any]) -> int:
    """A relationship's statistic grouped by a parent column is a form of format 1-4-0; its
    ``dates``, ``structural`` classes and ``exposure`` are forms of 1-3-0."""
    for statistic in relationship.get("statistics", ()):
        if "groupBy" in statistic or "groupByBins" in statistic:
            return 4
    if any(key in relationship for key in ("dates", "structural", "exposure")):
        return 3
    return 0


_FORMATS = (
    SCHEMA_URL,
    SCHEMA_URL_1_1_0,
    SCHEMA_URL_1_2_0,
    SCHEMA_URL_1_3_0,
    SCHEMA_URL_1_4_0,
    SCHEMA_URL_1_5_0,
    SCHEMA_URL_1_6_0,
    SCHEMA_URL_1_7_0,
)


def _query_format(query: Mapping[str, Any]) -> int:
    """A query's statistic with noise or a ``unit`` is a form of 1-5-0; one grouped, of 1-3-0."""
    statistics = query.get("statistics", ())
    if "unit" in query or any("noise" in each or "unit" in each for each in statistics):
        return 5
    return 3 if any("groupBy" in each for each in statistics) else 0


def schema_url_for(
    tables: Mapping[str, Mapping[str, Any]],
    *,
    invariants: bool = False,
    relationships: Sequence[Mapping[str, Any]] = (),
    queries: Sequence[Mapping[str, Any]] = (),
    references: bool = False,
    confidential: bool = False,
) -> str:
    """The least format that holds *tables*, *relationships*, any ``invariants`` and ``queries``.

    1-6-0 with a tracked column's ``structural`` pairs in a ``history``; 1-5-0 with a
    ``nullCount/2``, a noisy member of a ``history``, and a query's ``unit`` or noisy
    statistic; 1-4-0 with a rank correlation, a ``groupByBins``, a ``rowFloor`` or a
    relationship's statistic grouped by a parent column (and with cliques of ``cliqueMarginal/2``
    or a ``cliqueSelection``); 1-3-0 with ``references``, a ``groupByLink`` or a ``groupBy`` on a
    query's statistic (a query's rate per group); 1-2-0 with ``invariants``; 1-1-0 when any
    statistic is ``quantile/2``; else 1-0-0. 1-7-0 when the document holds a ``confidentiality``
    block, and only then. Each format holds everything the ones before it do.
    """
    needed = 2 if invariants else 0
    if confidential:
        needed = 7
    if references:
        needed = max(needed, 3)
    for query in queries:
        needed = max(needed, _query_format(query))
    for table in tables.values():
        needed = max(needed, _table_format(table))
    for relationship in relationships:
        needed = max(needed, _relationship_format(relationship))
    return _FORMATS[needed]


def format_name(schema_url: str) -> str:
    """The format a ``_schemaURL`` names, as ``1-5-0``: its second last path step."""
    steps = schema_url.rstrip("/").split("/")
    return steps[-2] if len(steps) >= 2 else schema_url


def build_document(
    *,
    producer: str,
    rule: DisclosureRule,
    tables: Mapping[str, Mapping[str, Any]],
    fractional_bits: int = DEFAULT_FRACTIONAL_BITS,
    relationships: Sequence[Mapping[str, Any]] = (),
    invariants: Sequence[Mapping[str, Any]] = (),
    queries: Sequence[Mapping[str, Any]] = (),
    references: Mapping[str, Mapping[str, Any]] = MappingProxyType({}),
    confidentiality: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Assemble a document from tables already checked by *rule*, in the format they need.

    *references* are the tables released whole (PROFILE-SPEC section 5b), by expose: each
    names the rule :data:`PUBLIC_RULE`, which the document then declares as an empty rule. A
    document that holds any names format 1-3-0.

    *invariants* are PROFILE-SPEC §5's facts' shares, checked by *rule*; a document that
    holds any names format 1-2-0. *queries* are §5's consumer queries' rates, checked by
    *rule* too; one grouped by a column (a ``groupBy``) names format 1-3-0.

    *relationships* are PROFILE-SPEC §5's children per parent, also checked by *rule*;
    a document without any has no ``relationships`` key, as before there were any.
    """
    check_fractional_bits(fractional_bits)
    if not tables:
        raise DocumentError("tables holds at least one table")
    built: Dict[str, Any] = {
        "_producer": producer,
        "_schemaURL": schema_url_for(
            tables,
            invariants=bool(invariants),
            relationships=relationships,
            queries=queries,
            references=bool(references),
            confidential=confidentiality is not None,
        ),
        "encoding": {"fractionalBits": fractional_bits, "rounding": "floor"},
        "disclosureRules": {rule.name: rule.to_document()},
        "tables": {expose_id: dict(table) for expose_id, table in tables.items()},
    }
    held = holding.rule_name(rule.name)
    if _names_rule([built["tables"], relationships], held):
        # a statistic checked by contributor: the same fields, applied to each contributor
        built["disclosureRules"][held] = rule.to_document()
    if references:
        built["references"] = {expose_id: dict(each) for expose_id, each in references.items()}
        for each in references.values():
            built["disclosureRules"][each["disclosure"]] = {}
    if relationships:
        built["relationships"] = [dict(each) for each in relationships]
    if invariants:
        built["invariants"] = [dict(each) for each in invariants]
    if queries:
        built["queries"] = [dict(each) for each in queries]
    if confidentiality is not None:
        built["confidentiality"] = dict(confidentiality)
    return built


def _names_rule(node: Any, name: str) -> bool:
    """Whether any ``disclosure`` field under *node* names the rule *name*."""
    if isinstance(node, Mapping):
        if node.get("disclosure") == name:
            return True
        return any(_names_rule(each, name) for each in node.values())
    if isinstance(node, (list, tuple)):
        return any(_names_rule(each, name) for each in node)
    return False


def _check(value: Any, where: List[str]) -> None:
    """Refuse what the format cannot carry: a float, an unsafe integer, a non-NFC string."""
    here = ".".join(where) or "the document"
    if isinstance(value, Mapping):
        for key, item in value.items():
            _check_key(key, here)
            _check(item, where + [key])
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check(item, where + [f"[{index}]"])
    else:
        _check_scalar(value, here)


def _check_key(key: Any, here: str) -> None:
    if not isinstance(key, str) or not key:
        raise DocumentError(f"{here}: every key is a non-empty string")
    if unicodedata.normalize("NFC", key) != key:
        raise DocumentError(f"{here}: a key is not in Unicode Normalization Form C")


def _check_scalar(value: Any, here: str) -> None:
    if isinstance(value, str):
        if unicodedata.normalize("NFC", value) != value:
            raise DocumentError(f"{here}: a string is not in Unicode Normalization Form C")
    elif isinstance(value, int) and not isinstance(value, bool):
        if not -MAX_COUNT <= value <= MAX_COUNT:
            raise DocumentError(f"{here}: an integer lies outside -(2^53 - 1) to 2^53 - 1")
    elif not (isinstance(value, bool) or value is None):
        # A float has no one exact meaning; a Decimal or a Fraction must already
        # be spelled as a decimal string by the registry.
        raise DocumentError(f"{here}: a {type(value).__name__} is not a profile value")


#: What a ``leavesOut`` text may hold (PROFILE-SPEC section 3a): 1 to 64 distinct texts of 1 to 256
#: characters, none a control character.
MOST_LEAVES_OUT = 64
MOST_LEAVES_OUT_CHARACTERS = 256


def _check_cover(document: Mapping[str, Any]) -> None:
    """Refuse a format 1-6-0 document whose ``privacy`` block does not state its cover.

    The block names ``covers`` as ``full`` or ``partial``, and holds ``leavesOut`` exactly when it
    is ``partial``. The reader refuses anything else; the profiler refuses it first.
    """
    privacy = document.get("privacy")
    if document.get("_schemaURL") not in (SCHEMA_URL_1_6_0, SCHEMA_URL_1_7_0) or not isinstance(
        privacy, Mapping
    ):
        return
    covers = privacy.get("covers")
    if covers not in ("full", "partial"):
        raise DocumentError("privacy.covers is full or partial in a document of format 1-6-0")
    if (covers == "partial") != ("leavesOut" in privacy):
        raise DocumentError("privacy.leavesOut is present exactly when privacy.covers is partial")
    if covers == "full":
        return
    left = privacy["leavesOut"]
    if (
        not isinstance(left, (list, tuple))
        or not 1 <= len(left) <= MOST_LEAVES_OUT
        or not all(
            isinstance(each, str)
            and 1 <= len(each) <= MOST_LEAVES_OUT_CHARACTERS
            and not any(unicodedata.category(char) == "Cc" for char in each)
            for each in left
        )
        or len(set(left)) != len(left)
    ):
        raise DocumentError(
            f"privacy.leavesOut holds 1 to {MOST_LEAVES_OUT} distinct texts of 1 to "
            f"{MOST_LEAVES_OUT_CHARACTERS} characters, none a control character"
        )


def canonical_bytes(document: Mapping[str, Any]) -> bytes:
    """The RFC 8785 canonical UTF-8 bytes of *document*, after the format's checks."""
    _check(document, [])
    _check_cover(document)
    import rfc8785  # a base dependency, imported here to keep it off the --help path

    # Annotated, not returned bare: where rfc8785 is not installed (the strict
    # mypy job) its dumps is Any.
    canonical: bytes = rfc8785.dumps(document)
    return canonical


def digest_of(canonical: bytes) -> str:
    """flux-engine's ``jcs-document`` digest of canonical bytes: ``sha256:<64 hex>``."""
    return "sha256:" + hashlib.sha256(canonical).hexdigest()
