# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The columns a contract's ``privacy`` block withholds, and why: listed, or tied to one that is.

Read from the contract alone, with no record and no profiler: ``fluid validate`` names them
before a profile, and :mod:`fluid_build.profiler.policy` withholds them in one. Kept apart from
the profiler so that reading the ties costs ``fluid validate`` no profiler import.
"""

from __future__ import annotations

from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple

from fluid_build.forge_datamodel.privacy_policy import (
    SENSITIVE_REASON,
    TIED_REASON_PREFIX,
    PrivacyPolicy,
)
from fluid_build.policy._common import iter_exposes

__all__ = ["withheld_columns", "withheld_reasons"]


def withheld_columns(
    policy: Optional[PrivacyPolicy], contract: Mapping[str, Any]
) -> Dict[str, FrozenSet[str]]:
    """The columns an output-checked profile of *contract* withholds, by ``exposeId``.

    Each is listed in ``sensitiveColumns`` or tied by the contract to one that is
    (:func:`withheld_reasons` says which).
    """
    found: Dict[str, Set[str]] = {}
    for expose_id, column in withheld_reasons(policy, contract):
        found.setdefault(expose_id, set()).add(column)
    return {expose_id: frozenset(columns) for expose_id, columns in found.items()}


def withheld_reasons(
    policy: Optional[PrivacyPolicy], contract: Mapping[str, Any]
) -> Dict[Tuple[str, str], str]:
    """Why each withheld ``(exposeId, column)`` is: listed in the block, or tied to a listed one.

    A tied column's reason names the sensitive column that reaches it and the kind of tie
    (``relationship``, ``validity chain`` or ``derive``), found to a fixpoint.
    """
    if policy is None or not policy.sensitive:
        return {}
    listed: List[Tuple[str, str]] = []
    for expose in iter_exposes(dict(contract)):
        expose_id = expose.get("exposeId")
        if isinstance(expose_id, str):
            listed.extend((expose_id, column) for column in sorted(policy.sensitive_of(expose_id)))
    reasons: Dict[Tuple[str, str], str] = {key: SENSITIVE_REASON for key in listed}
    ties = _ties(contract)
    roots = {key: key for key in listed}
    queue = list(listed)
    while queue:
        here = queue.pop(0)
        for there, kind in ties.get(here, ()):
            if there in reasons:
                continue
            root = roots[here]
            reasons[there] = (
                f"{TIED_REASON_PREFIX}{root[0]}.{root[1]} ({kind}): it leaves only under "
                "differential privacy"
            )
            roots[there] = root
            queue.append(there)
    return reasons


_Key = Tuple[str, str]
_Ties = Dict[_Key, List[Tuple[_Key, str]]]


def _ties(contract: Mapping[str, Any]) -> _Ties:
    """What the contract declares one column to hold of another, by ``(exposeId, column)``.

    Each entry lists the columns whose values follow from the key's, with the kind of tie. A
    relationship, a validity chain and an aggregate that names its column tie both ways; a
    derive ties its target to the columns its expression reads, and the other way only when
    the expression is one column bare. An aggregate ``count`` reads no column and ties none.
    """
    from fluid_build.data_rules._model import as_list, build, nfc
    from fluid_build.fluid_sql import _nodes as nodes
    from fluid_build.forge_datamodel.semantics_builder import declared_columns, version_window

    exposes = {
        str(item["exposeId"]): item
        for item in iter_exposes(dict(contract))
        if isinstance(item.get("exposeId"), str)
    }
    # The declared spelling of each column, by its NFC form: a rule's model names it in NFC.
    declared = {
        expose_id: {nfc(name): name for name in declared_columns(item)}
        for expose_id, item in exposes.items()
    }
    ties: _Ties = {}

    def tie(left: _Key, right: _Key, kind: str, *, both: bool = True) -> None:
        pair = ((left, right), (right, left)) if both else ((left, right),)
        for source, target in pair:
            spelled = declared.get(source[0], {}).get(nfc(source[1]))
            named = declared.get(target[0], {}).get(nfc(target[1]))
            if spelled is None or named is None or source == target:
                continue
            ties.setdefault((source[0], spelled), []).append(((target[0], named), kind))

    models = {each.expose_id: each.model for each in build(dict(contract)) if each.expose_id}
    attributes: Dict[str, List[_Key]] = {}
    for expose_id, expose in exposes.items():
        semantics = expose.get("semantics")
        semantics = semantics if isinstance(semantics, Mapping) else {}
        body = expose.get("contract")
        body = body if isinstance(body, Mapping) else {}
        for column in as_list(body.get("schema")):
            attribute = column.get("sharedAttribute") if isinstance(column, Mapping) else None
            if isinstance(attribute, str) and isinstance(column.get("name"), str):
                attributes.setdefault(nfc(attribute), []).append((expose_id, column["name"]))
        through: Dict[str, str] = {}
        for relationship in as_list(semantics.get("relationships")):
            if not isinstance(relationship, Mapping):
                continue
            to = relationship.get("to")
            if not isinstance(to, str):
                continue
            if isinstance(relationship.get("name"), str):
                through.setdefault(nfc(relationship["name"]), to)
            if to not in exposes:
                continue
            child, parent = relationship.get("fromColumns"), relationship.get("toColumns")
            if isinstance(child, list) and isinstance(parent, list):
                for mine, theirs in zip(child, parent, strict=False):
                    if isinstance(mine, str) and isinstance(theirs, str):
                        tie((expose_id, mine), (to, theirs), "relationship")
            # A shared column holds the target's value of the same name on every row the link
            # reaches.
            for shared in as_list(relationship.get("sharedColumns")):
                if isinstance(shared, str):
                    tie((expose_id, shared), (to, shared), "shared column")
        window = version_window(semantics) if semantics else None
        # "none" leaves the end alone; "nextStart" and "dayBefore" make it a function of the
        # next version's start.
        if window is not None and window.chain != "none":
            tie(
                (expose_id, window.end_column),
                (expose_id, window.start_column),
                "validity chain",
            )
        # The activation column holds the start of an entity's first version on every version
        # of it: a start value of the first version, so the two are one value.
        if window is not None and window.activation is not None:
            tie((expose_id, window.activation), (expose_id, window.start_column), "lifecycle")
        for rule in as_list(body.get("invariants")):
            if not isinstance(rule, Mapping):
                continue
            _tie_dependency(rule.get("dependency"), expose_id, tie)
            if not isinstance(rule.get("derive"), str):
                continue
            target = (expose_id, rule["derive"])
            aggregate = rule.get("aggregate")
            if isinstance(aggregate, Mapping):
                column, child = aggregate.get("column"), aggregate.get("from")
                if isinstance(column, str) and isinstance(child, str):
                    tie(target, (child, column), "derive")
                continue
            expr, model = rule.get("expr"), models.get(expose_id)
            if not isinstance(expr, str) or model is None:
                continue
            reads, bare = _expression_reads(expr, model, nfc(rule["derive"]), nodes)
            # A column read through a relationship is one of the expose the relationship names.
            for related, column in reads:
                source = (expose_id if related is None else through.get(nfc(related), ""), column)
                tie(source, target, "derive", both=False)
                if bare and related is None:
                    tie(target, source, "derive", both=False)
    # Columns that carry one shared attribute are one value across the exposes.
    for members in attributes.values():
        first, *rest = members
        for other in rest:
            tie(first, other, "shared attribute")
    return ties


def _tie_dependency(dependency: Any, expose_id: str, tie: Any) -> None:
    """A functional dependency: each ``to`` column is a function of the ``from`` ones, and with
    ``bothWays`` (one column a side) the reverse."""
    if not isinstance(dependency, Mapping):
        return
    left, right = dependency.get("from"), dependency.get("to")
    if not isinstance(left, list) or not isinstance(right, list):
        return
    left = [name for name in left if isinstance(name, str)]
    right = [name for name in right if isinstance(name, str)]
    both = dependency.get("bothWays") is True and len(left) == 1 and len(right) == 1
    for source in left:
        for target in right:
            tie((expose_id, source), (expose_id, target), "dependency", both=both)


def _expression_reads(
    expr: str, model: Any, target: str, nodes: Any
) -> Tuple[List[Tuple[Optional[str], str]], bool]:
    """The columns *expr* reads, each with the relationship it is read through (``None`` for
    the expose's own), and whether the expression is one column of the expose bare.

    Read the way a fact plans a ``derive`` (:func:`fluid_build.profiler.facts._prepare`). An
    expression that cannot be read so is taken to read every column of the expose and of each
    expose its relationships reach: what it derives from is unknown, so a withheld column may
    be one of them, and the target is held back with it rather than published.
    """
    from fluid_build import fluid_sql as fs

    every: List[Tuple[Optional[str], str]] = [(None, column) for column in sorted(model.columns)]
    for name, link in sorted(model.links.items()):
        if link.target is not None:
            every.extend((name, column) for column in sorted(link.target.columns))
    try:
        value = fs.parse(expr)
        if target not in model.columns:
            return every, False
        reads = fs.check(value, model, fs.VALUE, model.columns[target]).reads
    except fs.FluidSqlError:
        return every, False
    found = sorted(set(reads), key=lambda read: (read[0] or "", read[1]))
    bare = isinstance(value, nodes.Column) and value.relationship is None
    return found, bare
