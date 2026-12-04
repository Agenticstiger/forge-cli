# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The contract's ``privacy`` block (schema 0.7.7 preview), enforced on a profile.

The block is the data owner's rules for a release of the product's records, and a profile is
such a release. Each rule only tightens what forge does without it, except
``formalDpRequired: false``, the owner's opt-in to an output-checked profile:

* an output-checked profile (no differential privacy) is refused unless the block says
  ``formalDpRequired: false``; a contract without the block keeps the ``--allow-non-dp-release``
  opt-in;
* an output-checked profile withholds a cell of fewer than ``minimumCell`` records, the default
  check's threshold of 10 raised, and states the raised rule under its own name;
* an output-checked profile publishes nothing about a sensitive column: the profile is planned
  from the contract with the column taken out of its expose, so no statistic, relationship,
  fact, query, history or table released whole reads it, and the report names it as not
  profiled;
* a column the contract itself ties to a sensitive one is withheld with it, since its values are
  the sensitive column's: a relationship's ``fromColumns`` and ``toColumns`` hold the same
  values pair by pair, so does each of its ``sharedColumns`` with the target's column of that
  name, columns that carry one ``sharedAttribute`` hold one value, a validity window's end is
  the next version's start, an entity's ``lifecycle.activation`` is the start of its first
  version, a ``dependency`` invariant's ``to`` columns are a function of its ``from`` columns
  (and the reverse with ``bothWays``), and a ``derive`` invariant's target is a function of the
  columns its ``expr`` reads, through a relationship too (and the column itself when the
  ``expr`` is that one column bare). A tie of a tie is withheld too. Only equality and
  derivation the contract declares are followed; a correlation the records happen to show,
  and so one the contract does not declare, is out of scope, as is a statistic that is not a
  column's;
* a private release states at most ``maxRho`` and is made for the block's privacy unit.

The pattern is the one databases that hold the owner's policy next to the data follow:
BigQuery's analysis rules refuse a query whose epsilon is above the rule's
``max_epsilon_per_query`` and fix the ``privacy_unit_column``, Snowflake's aggregation and
projection policies set a minimum group size and keep a column from being projected, and
ACRO's ``safe_threshold`` is set by the environment's administrator, not by the analyst.

Every refusal fails closed, by name: it names the block's member and the flag, never a count
of records, and it comes before any record is read.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from fluid_build.forge_datamodel.privacy_policy import (
    SENSITIVE_REASON,
    TIED_REASON_PREFIX,
    PolicyBroken,
    PrivacyPolicy,
    read_policy,
)
from fluid_build.policy._common import iter_exposes
from fluid_build.profiler import disclosure
from fluid_build.profiler.runner import ProfileError

#: The name an output check states when the block raises its minimum cell.
RAISED_RULE_NAME = "contract-privacy"

_NOTHING_READ = "nothing: no record was read"


__all__ = [
    "RAISED_RULE_NAME",
    "SENSITIVE_REASON",
    "TIED_REASON_PREFIX",
    "PolicyRefused",
    "check_release",
    "output_rule",
    "policy_of",
    "refuse_every_column_withheld",
    "refuse_output_checked",
    "withheld_columns",
    "withheld_reasons",
    "without_columns",
]


class PolicyRefused(ProfileError):
    """A profile the contract's ``privacy`` block does not allow. ``event`` is a stable code."""

    def __init__(self, event: str, message: str, context: Optional[Dict[str, str]] = None):
        super().__init__(event, message, {"read": _NOTHING_READ, **dict(context or {})})


def policy_of(contract: Mapping[str, Any]) -> Optional[PrivacyPolicy]:
    """The block, read; a block that cannot be enforced as written refuses the profile."""
    try:
        return read_policy(contract)
    except PolicyBroken as exc:
        raise PolicyRefused(
            "profile_privacy_policy_invalid",
            f"the contract's privacy block cannot be enforced: {exc}",
            {"next": "correct the block (`fluid validate` names what is wrong), then profile"},
        ) from None


def refuse_output_checked(policy: Optional[PrivacyPolicy]) -> None:
    """Refuse an output-checked profile when the block requires a formal guarantee."""
    if policy is not None and policy.formal_dp_required:
        raise PolicyRefused(
            "profile_policy_needs_formal_privacy",
            "the contract's privacy block requires a formal guarantee (formalDpRequired is "
            "true, or left to its default of true), and an output-checked profile holds none",
            {
                "next": (
                    "release it with --request, --privacy-unit, --rho and --release-record; or "
                    "the data owner sets privacy.formalDpRequired: false in the contract to opt "
                    "in to an output-checked profile"
                ),
            },
        )


def output_rule(
    policy: Optional[PrivacyPolicy], rule: disclosure.DisclosureRule
) -> disclosure.DisclosureRule:
    """*rule* with its minimum cell raised to the block's ``minimumCell``, never lowered."""
    if policy is None or policy.minimum_cell <= rule.minimum_cell:
        return rule
    return replace(rule, name=RAISED_RULE_NAME, minimum_cell=policy.minimum_cell)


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


def refuse_every_column_withheld(
    contract: Mapping[str, Any],
    withheld: Mapping[str, FrozenSet[str]],
    expose_ids: Sequence[str],
) -> None:
    """Refuse a profile of an expose whose every declared column the block withholds."""
    from fluid_build.forge_datamodel.semantics_builder import declared_columns

    for expose in iter_exposes(dict(contract)):
        expose_id = expose.get("exposeId")
        if expose_id not in expose_ids or not withheld.get(expose_id):  # type: ignore[arg-type]
            continue
        declared = set(declared_columns(expose))
        if declared and declared <= withheld[expose_id]:  # type: ignore[index]
            raise PolicyRefused(
                "profile_policy_withholds_every_column",
                f"the contract's privacy block lists, or ties to a column it lists, every column of "
                f"exposes[{expose_id}] in sensitiveColumns, so an output-checked profile has "
                "nothing it may read",
                {"next": "release it under differential privacy, or leave the expose out"},
            )


def without_columns(
    contract: Mapping[str, Any], withheld: Mapping[str, FrozenSet[str]]
) -> Mapping[str, Any]:
    """*contract* with each withheld column taken out of its expose's ``contract.schema``.

    The contract's own object is left as it is: the copy is what the profile plans from, so a
    column it does not declare is read by nothing.
    """
    if not withheld:
        return contract
    seen = copy.deepcopy(dict(contract))
    for expose in iter_exposes(seen):
        expose_id = expose.get("exposeId")
        held = withheld.get(expose_id) if isinstance(expose_id, str) else None
        body = expose.get("contract")
        if not held or not isinstance(body, Mapping):
            continue
        schema = body.get("schema")
        if not isinstance(schema, list):
            continue
        # A new dict, whatever mapping the loader gave: the column must be gone from the copy.
        expose["contract"] = {
            **body,
            "schema": [
                entry
                for entry in schema
                if not (
                    isinstance(entry, Mapping)
                    and isinstance(entry.get("name"), str)
                    and entry["name"] in held
                )
            ],
        }
    return seen


def check_release(
    policy: Optional[PrivacyPolicy],
    *,
    rho: Any,
    unit: str,
    unit_key: Optional[Tuple[str, ...]],
    release_table: Optional[str],
    follows: bool,
    rederive: bool,
) -> None:
    """Refuse a private release the block does not allow: a loss above ``maxRho``, another unit.

    The unit is the block's when the release names its expose, and, when the block names a
    key, that one key column alone. Without a key, a release that takes an entity as several
    rows of the expose, or as a row with the rows that follow it, protects a larger unit than
    one row, so it is taken.
    """
    if policy is None:
        return
    source = "the release record states" if rederive else "--rho is"
    if policy.max_rho is not None and rho > policy.max_rho:
        raise PolicyRefused(
            "profile_release_rho_above_policy",
            f"{source} above the contract's privacy.maxRho {policy.max_rho_text}",
            {
                "next": (
                    f"make a new release at --rho {policy.max_rho_text} or less, with a new "
                    "release record"
                    if rederive
                    else f"give --rho {policy.max_rho_text} or less"
                ),
            },
        )
    if policy.unit_expose is None:
        return
    if unit != policy.unit_expose:
        raise PolicyRefused(
            "profile_release_unit_not_policy",
            f"the release's privacy unit {unit!r} is not the contract's privacy.unit.expose "
            f"{policy.unit_expose!r}",
            {"next": f"release with --privacy-unit {policy.unit_expose}"},
        )
    if policy.unit_key is None:
        return
    if follows or release_table not in (None, unit) or unit_key != (policy.unit_key,):
        raise PolicyRefused(
            "profile_release_unit_not_policy",
            f"the contract's privacy unit is an entity of {policy.unit_expose!r} by its key "
            f"column {policy.unit_key!r}, and the release takes another entity",
            {
                "next": (
                    f"release {policy.unit_expose} itself with --unit-key {policy.unit_key}, "
                    "with no --release-table and no --follow"
                ),
            },
        )
