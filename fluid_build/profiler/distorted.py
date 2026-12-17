# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The distorted tier of a profile (PROFILE-SPEC §5c): read, distort, then measure.

``fluid profile --tier distorted`` releases a profile of records a contract's masking rules
(``scale``, ``shift``, ``permute``; :mod:`fluid_build.distortion`) have already moved. The
records are read exactly, as for any profile, moved in memory by the contract's distortion
plan, and measured. Nothing a rule moves is measured before it is moved, and nothing that moves
it (a factor, an offset, a permutation, the secret) is written, logged, timed or named in an
error.

The undistorted reads are kept in memory for one purpose: the statistics measured on them, with
the same plan, give each figure of a scaled column the band of how far the released one lies
from it (:func:`bands`), and an owner's review file holds the distances (:func:`review`). The
band is the document's; the distance never is. Both are taken over the quantities in the
column's units; counts and histogram cells are not among them.

This module holds what does not need the profile runner: the checks made before a record is
read (:func:`prepare`), the move itself (:class:`Distorter`), the bands and the review file.
The runner calls them in order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from fractions import Fraction
from typing import (
    Any,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from fluid_build.profiler import confidentiality, sources
from fluid_build.profiler import review as review_file
from fluid_build.profiler.review import format_distance

__all__ = [
    "BANDS",
    "DistortedRefused",
    "Distorter",
    "PARTIAL_REASON",
    "Prepared",
    "Reach",
    "bands",
    "format_distance",
    "prepare",
    "reach",
    "review",
]

#: The bands of ``distortion``, from the nearest to the farthest.
BANDS = ("under2", "2to5", "5andOver")
_UNDER_2 = Fraction(2, 100)
_UNDER_5 = Fraction(5, 100)

#: The row-number column the records are loaded with, so the moved records come back in the
#: order they were read.
_ROW = "__fluid_row"
_ROWS_PER_INSERT_PARAMS = 8000
#: The engine's own text for a shifted date that leaves the years 1 to 9999.
_SHIFT_RANGE = "the shifted date is out of range"
_DOES_NOT_FIT = "the distorted value does not fit the column's type"


class DistortedRefused(ValueError):
    """A distorted profile that cannot be written. The message names where, never a parameter."""

    def __init__(
        self,
        event: str,
        message: str,
        *,
        before_reading: bool = True,
        where: Optional[str] = None,
    ):
        super().__init__(message)
        self.event = event
        self.before_reading = before_reading
        self.where = where  # the derived column (``expose.column``) a refused derivation is of


@dataclass(frozen=True)
class Prepared:
    """What the checks before any read settled."""

    plan: Any
    #: The exposes whose records are loaded and moved, a summary's rows before the summary.
    order: Tuple[str, ...]
    #: Each of those exposes' declared columns the plan reads, by expose.
    reads: Mapping[str, FrozenSet[str]]
    #: ``{table, column, kind, family}`` of each column a rule moves in a profiled table.
    transforms: Tuple[Dict[str, str], ...]
    #: The scaled columns: ``(table, column)``.
    scaled: FrozenSet[Tuple[str, str]]
    #: The columns of a profiled table recomputed only where a condition holds: ``(table, column)``.
    #: Moved in some rows only, so the profile withholds them (:data:`PARTIAL_REASON`).
    partial: Tuple[Tuple[str, str], ...] = ()


#: Why a column recomputed only where a condition holds is not measured.
PARTIAL_REASON = (
    "it is moved in some rows only (where its condition holds), and its sums beside a moved "
    "column would reveal the factor"
)


# -- before any record is read -----------------------------------------------------------------


def _refused(event: str, message: str, *, where: Optional[str] = None) -> DistortedRefused:
    return DistortedRefused(event, message, where=where)


def _uncovered(table: str, column: str, kind: str) -> DistortedRefused:
    return _refused(
        "profile_request_transform_not_covered",
        f"the request asks column {column!r} of {table!r} to be transformed as {kind}, "
        "and the contract has no masking rule of that kind on that column "
        "(exposes[].policy.privacy.masking): the request names a kind and never a parameter",
    )


def prepare(
    contract: Mapping[str, Any],
    expose_ids: Sequence[str],
    *,
    environ: Optional[Mapping[str, str]] = None,
    asked: Sequence[Tuple[str, str, str]] = (),
) -> Prepared:
    """Check a distorted profile of *expose_ids* of *contract* before any record is read.

    *asked* are the ``(table, column, kind)`` a request asks to be transformed: each must be
    covered by a masking rule of the contract, of that kind, on that column, or the profile is
    refused naming the table and the column.

    Every check the contract alone can make runs first, from a plan built without reading a
    secret; the secrets are read last, so a refusal of the contract never tells whether a secret
    is unset, empty, short or usable.

    Refused: a contract whose profiled exposes declare no ``scale``, ``shift`` or ``permute``
    masking rule; a secret that is unset or short; a rule the distortion plan cannot apply; a
    family a column of which is not sensitive (the column is named, never a parameter); a family
    whose label is not an id; a column the plan reads whose type cannot be loaded; and an expose
    the distortion reads that the profile has no source for.
    """
    from fluid_build._optional import require

    require("duckdb", "profile", "fluid profile")
    try:
        plan = _build_plan(contract, environ, read_keys=False)
    except DistortedRefused as exc:
        if exc.event == "profile_distorted_no_rule" and asked:
            raise _uncovered(*asked[0]) from None
        raise
    profiled = set(expose_ids)
    targets = [each for each in plan.targets.values() if each.expose in profiled]
    ruled = {(each.expose, each.column, each.kind) for each in targets}
    for ask in asked:
        if ask not in ruled:
            raise _uncovered(*ask)
    if not targets:
        raise _refused(
            "profile_distorted_no_rule",
            "the contract declares no scale, shift or permute masking rule "
            "(exposes[].policy.privacy.masking) for the exposes profiled, so there is nothing "
            "to distort",
        )
    _check_keys_not_moved(contract, profiled, targets)
    _check_families(contract, targets)
    derived, partial = _derived_transforms(contract, plan, profiled)
    order = _read_order(plan, profiled)
    reads = {each: frozenset(plan.reads(each)) for each in order}
    _check_types(contract, reads)
    _check_shifted_types(contract, targets)
    moved = [
        {"table": t.expose, "column": t.column, "kind": t.kind, "family": t.family.label}
        for t in targets
    ] + derived
    moved.sort(key=lambda each: (each["table"], each["column"]))
    plan = _build_plan(contract, environ)  # the one place a secret is read
    return Prepared(
        plan=plan,
        order=order,
        reads=reads,
        transforms=tuple(moved),
        scaled=frozenset(
            (each["table"], each["column"]) for each in moved if each["kind"] == "scale"
        ),
        partial=tuple(sorted(partial)),
    )


def offers_distortion(contract: Mapping[str, Any], expose_id: str) -> bool:
    """Whether the contract declares a ``scale``, ``shift`` or ``permute`` rule on the expose."""
    from fluid_build.distortion._apply import _declares_distortion

    return _declares_distortion(contract, expose_id)


class Reach(NamedTuple):
    """What a distorted profile of some exposes moves, by expose, from the contract alone.

    ``moved`` holds the columns moved in every row. ``partial`` holds the derived columns the
    distortion recomputes only in some rows (a ``when`` the code cannot show holds in every row),
    so rows outside it keep their measured value. ``plan_failed`` is true when the distortion
    plan cannot be built from the contract's rules, so nothing is moved.
    """

    moved: Dict[str, Set[str]]
    partial: Dict[str, Set[str]]
    plan_failed: bool
    derived_from: Optional[Dict[str, Dict[str, str]]] = None
    unstated: Optional[Dict[str, Dict[str, str]]] = None

    def why_unstated(self, expose_id: str, column: str) -> Optional[str]:
        """Why a derived *column* does not count as moved though nothing here is partial: some
        derivation of the contract cannot be stated, so no derived column is taken as moved.
        ``None`` for a column that is not derived, or when every derivation can be stated."""
        return ((self.unstated or {}).get(expose_id) or {}).get(_nfc(column))

    def why_partial(self, expose_id: str, column: str) -> str:
        """Why *column* is only partly moved: it is recomputed only under a condition, or it is
        derived from a column that is only partly moved (named, with its expose when that is
        another one, and followed back through the chain to the condition)."""
        source = ((self.derived_from or {}).get(expose_id) or {}).get(_nfc(column))
        if source is None:
            return (
                f"{column} is recomputed only where a condition holds, so rows outside it keep "
                "their measured value"
            )
        return f"{column} is derived from {source}, so rows outside it keep their measured value"


def reach(contract: Mapping[str, Any], expose_ids: Sequence[str]) -> Reach:
    """What a distorted profile of *expose_ids* moves, from the contract alone.

    A column is moved when a ``scale``, ``shift`` or ``permute`` masking rule names it (every row
    of it moves), or when it is derived as a stated transform of moved columns (see
    :func:`_derived_transforms`) and the recompute covers every row: an arm with no ``when``.
    A derived column whose every arm has a ``when`` is recomputed only where one holds, so it
    is partial, and so is a column derived from a partial one, through any chain and in any
    table. Moved is a property of the contract: the answer for an expose is the same whatever
    else is asked, since the whole derivation is walked and only the asked exposes are
    reported. No secret is needed and no
    record is read, so the answer can be given before either. Names are NFC. A plan that cannot
    be built moves nothing (``plan_failed``); a derivation the distortion would refuse leaves
    the derived columns unmoved, and the answer fails closed.
    """
    from fluid_build.distortion._apply import DistortionPlan
    from fluid_build.fluid_sql import _nodes as n

    found: Dict[str, Set[str]] = {each: set() for each in expose_ids}
    partial: Dict[str, Set[str]] = {each: set() for each in expose_ids}
    try:
        plan = DistortionPlan.build(contract, read_keys=False)
    except Exception:  # noqa: BLE001 - a plan that cannot be built moves nothing
        return Reach(found, partial, True)
    if plan is None:
        return Reach(found, partial, False)
    # Moved is a property of the contract: walk the derivation of every expose the plan touches,
    # so a summary over another table's column is judged the same whatever else is asked.
    every = {
        *expose_ids,
        *plan.order,
        *plan.entries,
        *(target.expose for target in plan.targets.values()),
    }
    moved_all: Dict[str, Set[str]] = {each: set() for each in every}
    partial_all: Dict[str, Set[str]] = {each: set() for each in every}
    for target in plan.targets.values():
        moved_all[target.expose].add(_nfc(target.column))
    cannot: Optional[str] = None
    try:
        derived, _withheld = _derived_transforms(contract, plan, every, every_row=True)
    except DistortedRefused as exc:
        derived = []
        cannot = (
            f"the derivation of {exc.where} cannot be stated"
            if exc.where
            else "a derivation of the contract cannot be stated"
        )
    except confidentiality.ConfidentialityError:
        derived = []
        cannot = "a classification or sensitivity the derivation reads is not stated well"
    unmoved_in_rows: Set[Tuple[str, str]] = set()  # derived columns some row keeps as measured
    # for a partial column derived from another: that column, then what it is itself
    because: Dict[str, Dict[str, str]] = {each: {} for each in every}

    def named(table: str, column: str, of: str) -> str:
        return column if table == of else f"{table}.{column}"

    for each in derived:
        table, column = each["table"], each["column"]
        entry = next(
            (e for e in plan.entries.get(table, ()) if e.target == column),
            None,
        )
        whole = entry is not None and any(inv.when_node is None for inv in entry.invs)
        if whole and entry is not None:
            for inv in entry.invs:
                reads = (
                    [
                        (table, _nfc(node.name))
                        for node in n.walk(inv.expr_node)
                        if isinstance(node, n.Column)
                    ]
                    if inv.expr_node is not None
                    else []
                )
                if inv.aggregate is not None and isinstance(inv.aggregate.get("column"), str):
                    reads.append((str(inv.aggregate.get("from")), _nfc(inv.aggregate["column"])))
                source = next((read for read in reads if read in unmoved_in_rows), None)
                if source is not None:
                    whole = False
                    own = because[source[0]].get(source[1])
                    because[table][_nfc(column)] = (
                        f"{named(source[0], source[1], table)}, which is "
                        + (
                            f"derived from {own}"
                            if own
                            else "recomputed only where a condition holds"
                        )
                    )
        if whole:
            moved_all[table].add(_nfc(column))
        else:
            partial_all[table].add(_nfc(column))
            unmoved_in_rows.add((table, _nfc(column)))
    unstated: Dict[str, Dict[str, str]] = {each: {} for each in expose_ids}
    if cannot is not None:
        for expose_id in expose_ids:
            for entry in plan.entries.get(expose_id, ()):
                if (expose_id, entry.target) not in plan.targets:
                    unstated[expose_id][
                        _nfc(entry.target)
                    ] = f"{cannot}, so no derived column counts as moved"
    return Reach(
        {each: moved_all[each] for each in expose_ids},
        {each: partial_all[each] for each in expose_ids},
        False,
        {each: because[each] for each in expose_ids},
        unstated,
    )


def _build_plan(
    contract: Mapping[str, Any],
    environ: Optional[Mapping[str, str]],
    *,
    read_keys: bool = True,
) -> Any:
    from fluid_build.build_runners._masking import MaskingPolicyError
    from fluid_build.distortion import DistortionError, DistortionSecretMissing
    from fluid_build.distortion._apply import DistortionPlan

    try:
        plan = DistortionPlan.build(contract, environ=environ, read_keys=read_keys)
    except DistortionSecretMissing as exc:
        raise _refused("profile_distorted_secret_missing", str(exc)) from None
    except (DistortionError, MaskingPolicyError) as exc:
        raise _refused("profile_distorted_rule_refused", str(exc)) from None
    if plan is None:
        raise _refused(
            "profile_distorted_no_rule",
            "the contract declares no scale, shift or permute masking rule "
            "(exposes[].policy.privacy.masking), so there is nothing to distort",
        )
    return plan


def _check_keys_not_moved(
    contract: Mapping[str, Any], profiled: Set[str], targets: Sequence[Any]
) -> None:
    """A scale or shift rule on a declared contributor key column is refused, by name.

    Scaling or shifting a key would regroup the contributors after the distortion. A permute is a
    bijection on the declared levels, so it keeps the groups and is allowed.
    """
    from fluid_build.policy._common import iter_exposes
    from fluid_build.profiler import holding

    try:
        keys = holding.declared_keys(iter_exposes(dict(contract)), profiled)
    except holding.HoldingRefused:
        return  # the profile refuses a key it cannot read, by its own event, before any read
    for target in sorted(targets, key=lambda each: (each.expose, each.column)):
        if target.kind in ("scale", "shift") and target.column in keys.get(target.expose, ()):
            raise _refused(
                "profile_distorted_key_moved",
                f"column {target.column!r} of {target.expose!r} is the table's contributor key "
                f"and a {target.kind} rule moves it, which would regroup the contributors after "
                "the distortion: permute is the one rule a key may carry",
            )


def _check_families(contract: Mapping[str, Any], targets: Sequence[Any]) -> None:
    """Every family label is an id and every column of a family is sensitive."""
    seen: Set[str] = set()
    for target in sorted(targets, key=lambda each: (each.expose, each.column)):
        family = target.family
        if family.key in seen:
            continue
        seen.add(family.key)
        if not confidentiality.FAMILY_ID.fullmatch(family.label):
            raise _refused(
                "profile_distorted_family_label",
                f"the family {family.label!r} is not an id a profile can name: 1 to 64 ASCII "
                "characters, a letter first, then letters, digits, '.', '_' or '-' "
                "(name it with params.family)",
            )
        exposes = sorted({member.expose for member in family.members})
        sensitive = confidentiality.sensitive_columns(contract, exposes)
        for member in sorted(family.members):
            if member.column not in sensitive.get(member.expose, frozenset()):
                raise _refused(
                    "profile_distorted_member_not_sensitive",
                    f"{member.label} belongs to a family of distorted columns and is not "
                    "sensitive: mark it confidential or restricted, or its table so, so the "
                    "profile can state it",
                )


_Motion = Optional[Tuple[str, str]]


class _NotPlain(Exception):
    """An expression that is not a plain multiple (or shift) of one moved column."""


def _motion_of(node: Any, expose: str, moved: Mapping[Tuple[str, str], Tuple[str, str]]) -> _Motion:
    """How an expression moves: ``(kind, family key)``, or ``None`` when no column it reads moved.

    A plain multiple of one scaled column (``amount * months``, rounded, negated, a sum or a
    difference of columns of one factor, divided by an unmoved number) moves by that factor;
    a day added to a shifted date moves by its offset. Anything else raises :class:`_NotPlain`.
    """
    from fluid_build.distortion._families import SCALE, SHIFT, fs_nfc
    from fluid_build.fluid_sql import _nodes as n

    def motion(inner: Any) -> _Motion:
        return _motion_of(inner, expose, moved)

    def scale(found: _Motion) -> _Motion:
        if found is not None and found[0] != SCALE:
            raise _NotPlain
        return found

    if isinstance(node, n.Column):
        if node.relationship is not None:
            raise _NotPlain
        return moved.get((expose, fs_nfc(node.name)))
    if isinstance(node, (n.Number, n.String, n.Bool, n.Null, n.Date)):
        return None
    if isinstance(node, n.Neg):
        return scale(motion(node.operand))
    if isinstance(node, n.Round):
        return scale(motion(node.arg))
    if isinstance(node, n.Arith):
        left, right = scale(motion(node.left)), scale(motion(node.right))
        if left is None and right is None:
            return None
        if node.op == "*":
            if left is not None and right is not None:
                raise _NotPlain
            return left or right
        if node.op == "/" and right is None:
            return left
        if node.op in ("+", "-") and left == right:
            return left
        raise _NotPlain
    if isinstance(node, n.DateAdd):
        date, count = motion(node.date), motion(node.count)
        if count is not None or (date is not None and (date[0] != SHIFT or node.unit != "day")):
            raise _NotPlain
        return date
    if isinstance(node, n.DateOf):
        # A shift moves a timestamp by whole days and keeps its time, so its date moves alike.
        found = motion(node.arg)
        if found is not None and found[0] != SHIFT:
            raise _NotPlain
        return found
    if isinstance(node, n.DateDiff):
        first, second = motion(node.from_), motion(node.to)
        if first != second:
            raise _NotPlain
        return None
    if isinstance(node, n.Coalesce):
        moves = [motion(each) for each in node.args]
        if any(each != moves[0] for each in moves):
            raise _NotPlain
        return moves[0]
    if any(motion(child) is not None for child in node.children()):
        raise _NotPlain
    return None


def _summary_motion(inv: Any, moved: Mapping[Tuple[str, str], Tuple[str, str]]) -> _Motion:
    """How a summary (``sum``, ``min``, ``max`` or ``count`` of a child's rows) moves."""
    from fluid_build.distortion._families import SCALE, SHIFT, fs_nfc

    agg = inv.aggregate
    child = str(agg.get("from"))
    column = (child, fs_nfc(str(agg["column"]))) if isinstance(agg.get("column"), str) else None
    for _relationship, member in inv.reads:
        if (member.expose, member.column) in moved and (member.expose, member.column) != column:
            raise _NotPlain  # a filter on a moved column picks other rows once it moves
    found = moved.get(column) if column is not None else None
    function = agg.get("function")
    if function == "count" or found is None:
        return None
    if found[0] == SCALE and function in ("sum", "min", "max"):
        return found
    if found[0] == SHIFT and function in ("min", "max"):
        return found
    raise _NotPlain


def _derived_transforms(
    contract: Mapping[str, Any], plan: Any, profiled: Set[str], *, every_row: bool = False
) -> Tuple[List[Dict[str, str]], List[Tuple[str, str]]]:
    """The transforms of the derived columns the plan recomputes from a moved column.

    A derived column moves with its inputs, so a reader must be told: each is a ``scale`` (or
    ``shift``) of the family of the column it is a plain multiple (or shift) of, and is sensitive.
    A column that depends on two families, or is not a plain multiple, is refused, since the
    profile could not state how it moved. A column recomputed only where a ``when`` holds is moved
    in some rows only: it is not stated as moved, and the profile withholds it (the second value:
    its ``(table, column)`` in a profiled table), and a column derived from one is refused.

    With ``every_row`` (the contract's own question, whether a column is recomputed in every row,
    asked by the consumer check) a column recomputed only where a ``when`` holds is returned with
    the others, and a column derived from one is not refused: the caller classifies each by its
    own arms, and nothing is withheld.
    """
    from fluid_build.fluid_sql import _nodes as n

    moved: Dict[Tuple[str, str], Tuple[str, str]] = {
        key: (t.kind, t.family.key) for key, t in plan.targets.items()
    }
    labels = {t.family.key: t.family.label for t in plan.targets.values()}
    partial: Set[Tuple[str, str]] = set()
    withheld: List[Tuple[str, str]] = []
    found: List[Dict[str, str]] = []
    exposes = [*plan.order, *sorted(each for each in plan.entries if each not in plan.order)]
    for expose_id in exposes:
        for entry in sorted(plan.entries.get(expose_id, ()), key=lambda each: each.level):
            key = (expose_id, entry.target)
            if key in plan.targets:
                continue
            try:
                motions = set()
                for inv in entry.invs:
                    if not every_row and (
                        any(
                            (expose_id, _nfc(member.column)) in partial
                            for _relationship, member in inv.reads
                            if member.expose == expose_id
                        )
                        or (
                            inv.aggregate is not None
                            and inv.aggregate.get("function") != "count"
                            and (
                                str(inv.aggregate.get("from")),
                                _nfc(str(inv.aggregate.get("column"))),
                            )
                            in partial
                        )
                    ):
                        raise _NotPlain  # it reads a column only some rows of which moved
                    if inv.when_node is not None and any(
                        isinstance(node, n.Column) and (expose_id, _nfc(node.name)) in moved
                        for node in n.walk(inv.when_node)
                    ):
                        raise _NotPlain
                    motions.add(
                        _summary_motion(inv, moved)
                        if inv.aggregate is not None
                        else _motion_of(inv.expr_node, expose_id, moved)
                    )
                if len(motions) > 1:
                    raise _NotPlain
            except _NotPlain:
                raise _refused(
                    "profile_distorted_derived_not_plain",
                    f"{expose_id}.{entry.target} is derived from a column the rules move, and is "
                    "not a plain multiple (or shift) of one family of them, so the profile cannot "
                    "state how it moved: derive it from one moved column alone",
                    where=f"{expose_id}.{entry.target}",
                ) from None
            (motion,) = motions
            if motion is None:
                continue
            if entry.partial and not every_row:
                partial.add(key)
                if expose_id in profiled:
                    withheld.append(key)
                continue
            moved[key] = motion
            if expose_id in profiled:
                found.append(
                    {
                        "table": expose_id,
                        "column": entry.target,
                        "kind": motion[0],
                        "family": labels[motion[1]],
                    }
                )
    for each in found:
        sensitive = confidentiality.sensitive_columns(contract, [each["table"]])
        if each["column"] not in sensitive.get(each["table"], frozenset()):
            raise _refused(
                "profile_distorted_member_not_sensitive",
                f"{each['table']}.{each['column']} is derived from a column the rules move and is "
                "not sensitive: mark it confidential or restricted, or its table so, so the "
                "profile can state it",
                where=f"{each['table']}.{each['column']}",
            )
    return found, withheld


def _nfc(name: str) -> str:
    from fluid_build.distortion._families import fs_nfc

    return fs_nfc(name)


def _read_order(plan: Any, profiled: Set[str]) -> Tuple[str, ...]:
    """The exposes to load, the rows a summary reads before the summary, in the plan's order."""
    needed: List[str] = []
    pending = [each for each in plan.order if each in profiled and plan.applies_to(each)]
    pending += sorted(each for each in profiled if plan.applies_to(each) and each not in plan.order)
    while pending:
        expose_id = pending.pop(0)
        if expose_id in needed:
            continue
        needed.append(expose_id)
        pending += plan.summary_children(expose_id)
    missing = [each for each in needed if each not in profiled]
    if missing:
        raise _refused(
            "profile_distorted_needs_source",
            f"the distortion reads the records of exposes[{missing[0]}], which this profile "
            "has no source for: profile it too, with its --source",
        )
    ranked = [each for each in plan.order if each in needed]
    return tuple(ranked + [each for each in needed if each not in ranked])


def _declared_types(contract: Mapping[str, Any], expose_id: str) -> Dict[str, Any]:
    for item in contract.get("exposes") or ():
        if isinstance(item, Mapping) and item.get("exposeId") == expose_id:
            declared = item.get("contract")
            schema = declared.get("schema") if isinstance(declared, Mapping) else None
            return {
                entry["name"]: entry.get("type")
                for entry in (schema if isinstance(schema, list) else ())
                if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
            }
    return {}


def _check_types(contract: Mapping[str, Any], reads: Mapping[str, FrozenSet[str]]) -> None:
    for expose_id, names in reads.items():
        types = _declared_types(contract, expose_id)
        for name in sorted(names):
            if name not in types:
                raise _refused(
                    "profile_distorted_column_undeclared",
                    f"the distortion reads {expose_id}.{name}, which the contract does not "
                    "declare",
                )
            duckdb_type(types[name], f"{expose_id}.{name}")


def check_loadable(
    contract: Mapping[str, Any],
    columns: Mapping[str, Iterable[str]],
    prepared: Prepared,
) -> None:
    """Refuse, before any record is read, a column the distortion would load whose declared type
    it cannot load: every column the profile reads of an expose the distortion reads, not only the
    columns a rule moves."""
    _check_types(
        contract,
        {
            expose_id: frozenset(columns.get(expose_id, ()))
            | prepared.reads.get(expose_id, frozenset())
            for expose_id in prepared.order
        },
    )


def _check_shifted_types(contract: Mapping[str, Any], targets: Sequence[Any]) -> None:
    """Refuse, before any record is read, a shift of a timestamp with a time zone: moved by whole
    days an instant keeps its local clock in one zone and not in another, which shows the offset."""
    for target in sorted(targets, key=lambda each: (each.expose, each.column)):
        if target.kind != "shift":
            continue
        declared = _declared_types(contract, target.expose).get(target.column)
        where = f"{target.expose}.{target.column}"
        if duckdb_type(declared, where) == "TIMESTAMPTZ":
            raise _refused(
                "profile_distorted_shift_zoned",
                f"{where}: shift takes a DATE or a TIMESTAMP, and this column is a timestamp "
                "with a time zone, whose local clock would show the offset: declare it as a "
                "TIMESTAMP",
            )


# -- loading records into DuckDB, typed by the contract -----------------------------------------


def duckdb_type(declared: Any, where: str) -> str:
    """The DuckDB type of a column the contract declares as *declared*.

    A decimal keeps its precision and scale (never a binary float); a type FLUID SQL/1 has no
    name for, or a decimal DuckDB cannot hold, is refused naming the column.
    """
    from fluid_build.fluid_sql._types import (
        BOOL,
        DATE,
        NUMBER,
        STRING,
        TIMESTAMP,
        TIMESTAMPTZ,
        column_type,
    )

    found = column_type(declared)
    if found is None:
        raise _refused(
            "profile_distorted_type",
            f"{where} is declared as a type the distortion cannot load",
        )
    kind = found.type.kind
    if kind == BOOL:
        return "BOOLEAN"
    if kind == STRING:
        return "VARCHAR"
    if kind == DATE:
        return "DATE"
    if kind == TIMESTAMP:
        return "TIMESTAMP"
    if kind == TIMESTAMPTZ:
        return "TIMESTAMPTZ"
    assert kind == NUMBER
    if found.is_float:
        return "DOUBLE"
    if found.precision is None:
        if found.type.scale == 0:
            return "BIGINT"
        raise _refused(
            "profile_distorted_type",
            f"{where} is a decimal with no precision and scale, which the distortion cannot "
            "load exactly: declare decimal(p, s)",
        )
    if found.precision > 38:
        raise _refused(
            "profile_distorted_type",
            f"{where} is a decimal wider than 38 digits, which the distortion cannot load",
        )
    return f"DECIMAL({found.precision}, {found.type.scale})"


def _moment(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    text = str(value).strip()
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _loaded(db_type: str, value: Any) -> Any:
    """*value* as the DuckDB type takes it; ``None`` stays ``None``."""
    if value is None:
        return None
    if db_type == "BOOLEAN":
        if isinstance(value, str):
            return {"true": True, "false": False}[value.strip().lower()]
        return bool(value)
    if db_type == "VARCHAR":
        return str(value)
    if db_type == "BIGINT":
        return int(value)
    if db_type == "DOUBLE":
        return float(value)
    if db_type == "DATE":
        if isinstance(value, datetime):
            return value.date()
        return value if isinstance(value, date) else _moment(value).date()
    if db_type == "TIMESTAMP":
        return _utc(_moment(value)).replace(tzinfo=None)
    if db_type == "TIMESTAMPTZ":
        return _utc(_moment(value))
    return Decimal(str(value))


class Distorter:
    """Moves the records of a profile by a prepared plan, in an in-memory DuckDB.

    One connection with no file or network access; every read passes through it once. A message
    from here names an expose or a column, never a value: a DuckDB error is reported by its
    class alone.
    """

    def __init__(self, contract: Mapping[str, Any], prepared: Prepared) -> None:
        self.contract = contract
        self.prepared = prepared

    def distort(
        self,
        records: Mapping[str, sources.SourceColumns],
        asked: Mapping[str, Sequence[str]],
    ) -> Dict[str, sources.SourceColumns]:
        """The distorted records of each expose of *records* the plan moves.

        *records* hold every column the plan reads and the profile asks, by expose; *asked*
        names the columns the profile reads of each. An expose the plan does not touch is not
        here: its records are the profile's as read.
        """
        from fluid_build.distortion import DistortionError
        from fluid_build.distortion._apply import safe_message
        from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

        plan = self.prepared.plan
        con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
        found: Dict[str, sources.SourceColumns] = {}
        try:
            views: Dict[str, str] = {}
            for position, expose_id in enumerate(self.prepared.order):
                table = f"__fluid_in_{position}"
                self._load(con, table, expose_id, records[expose_id])
                base = f'SELECT * FROM "{table}"'
                sql = (
                    plan.layer(con, expose_id, base, views) if plan.applies_to(expose_id) else base
                )
                view = f"__fluid_d_{position}"
                con.execute(f'CREATE TEMP VIEW "{view}" AS {sql}')
                views[expose_id] = f'SELECT * FROM "{view}"'
                if expose_id in asked:
                    found[expose_id] = self._fetch(con, view, expose_id, asked[expose_id])
        except DistortionError as exc:
            raise DistortedRefused(
                "profile_distorted_refused", str(exc), before_reading=False
            ) from None
        except (sources.SourceError, DistortedRefused):
            raise
        except Exception as exc:  # noqa: BLE001 - the engine's own text can hold a value
            raise DistortedRefused(
                "profile_distorted_failed",
                f"distorting the records failed ({safe_message(exc)}); nothing was written",
                before_reading=False,
            ) from None
        finally:
            plan.close(con)
            con.close()
        return found

    def _load(self, con: Any, table: str, expose_id: str, read: sources.SourceColumns) -> None:
        types = _declared_types(self.contract, expose_id)
        names = list(read.values)
        db_types = [duckdb_type(types[name], f"{expose_id}.{name}") for name in names]
        columns = ", ".join(
            [f'"{_ROW}" BIGINT']
            + [
                f"{sources._quote_ident(name)} {kind}"
                for name, kind in zip(names, db_types, strict=True)
            ]
        )
        con.execute(f'CREATE TEMP TABLE "{table}" ({columns})')
        width = len(names) + 1
        step = max(1, _ROWS_PER_INSERT_PARAMS // width)
        held = [read.values[name] for name in names]  # each column once, not once per value
        for start in range(0, read.row_count, step):
            rows: List[Any] = []
            for index in range(start, min(start + step, read.row_count)):
                rows.append(index)
                for name, kind, column in zip(names, db_types, held, strict=True):
                    try:
                        rows.append(_loaded(kind, column[index]))
                    except (ValueError, KeyError, ArithmeticError):
                        raise DistortedRefused(
                            "profile_distorted_read",
                            f"a value of {expose_id}.{name} cannot be read as its declared type",
                            before_reading=False,
                        ) from None
            count = len(rows) // width
            marks = ", ".join("(" + ", ".join("?" * width) + ")" for _ in range(count))
            con.execute(f'INSERT INTO "{table}" VALUES {marks}', rows)

    @staticmethod
    def _fetch(con: Any, view: str, expose_id: str, names: Sequence[str]) -> sources.SourceColumns:
        from fluid_build.distortion._apply import safe_message

        relation = f'(SELECT * FROM "{view}" ORDER BY "{_ROW}") AS t'
        try:
            rows, values = sources._fetch(
                con, relation, list(names), subject=f"the distorted records of {expose_id}"
            )
        except sources.SourceError as exc:
            # the view fails while it is read: when the engine's own text says a shifted date left
            # the date range, the distortion refuses, naming the column, not the source
            cause = exc.__context__
            text = "" if cause is None else safe_message(cause)
            if text.endswith(_SHIFT_RANGE):
                where = text[: -len(_SHIFT_RANGE)].rstrip(": ") or expose_id
                raise DistortedRefused(
                    "profile_distorted_refused",
                    f"{where}: the shift moves a date outside the date range (years 1 to 9999) "
                    "with this secret; nothing was written",
                    before_reading=False,
                ) from None
            if text.endswith(_DOES_NOT_FIT):
                where = text[: -len(_DOES_NOT_FIT)].rstrip(": ") or expose_id
                raise DistortedRefused(
                    "profile_distorted_refused",
                    f"{where}: the distorted value does not fit the column's declared type (a "
                    "scale takes a figure past the declared precision); nothing was written",
                    before_reading=False,
                ) from None
            raise
        return sources.SourceColumns(
            description=f"the distorted records of {expose_id}", row_count=rows, values=values
        )


# -- the bands -----------------------------------------------------------------------------------

#: The statistics and metrics whose own value is a quantity in the column's units.
_VALUED = frozenset({"sum/1", "min/1", "max/1"})

#: A quantity of a released statistic, by where it sits in the statistic.
_Key = Tuple[Any, ...]


def _quantities(node: Mapping[str, Any]) -> Optional[Dict[_Key, Fraction]]:
    """The quantities *node* releases in its column's units, by where each sits, as exact numbers.

    ``{}`` for a statistic with none (a count). A quantity the statistic withholds is not here:
    only what is released is compared, so the band never shows what was measured and left
    out. ``None`` when a released quantity is not a number.

    The quantities: the ``value`` of a sum, a minimum and a maximum; the ``values`` of a
    ``quantiles`` metric, by level; the ``Sx`` of each published group of a mean; the witness of
    each published group of a quantile; the edges of a histogram and of a binned quantile.
    """
    found: Dict[_Key, Fraction] = {}
    definition = str(node.get("definition"))

    def put(key: _Key, raw: Any) -> bool:
        if raw is None:
            return True
        if isinstance(raw, bool) or not isinstance(raw, (str, int)):
            return False
        try:
            found[key] = Fraction(raw)
        except (ValueError, ZeroDivisionError):
            return False
        return True

    ok = True
    if definition in _VALUED:
        ok = put(("value",), node.get("value"))
    elif definition == "quantiles/1":
        values = node.get("values")
        for level, raw in (values.items() if isinstance(values, Mapping) else ()):
            ok = put(("values", str(level)), raw) and ok
    elif definition in ("mean/1", "quantile/1"):
        field = "Sx" if definition == "mean/1" else "quantileWitness"
        for group in node.get("groups", ()):
            if isinstance(group, Mapping) and group.get("status") == "F":
                ok = put(("group", str(group.get("group")), field), group.get(field)) and ok
    elif definition in ("marginalHistogram/1", "quantile/2"):
        edges = node.get("bins")
        for index, raw in enumerate(edges if isinstance(edges, list) else ()):
            ok = put(("bin", index), raw) and ok
    return found if ok else None


_distance = review_file.relative_distance
_resolve = review_file.resolve


def _into(at: str, scaled: Set[Tuple[str, str]]) -> Optional[Tuple[str, str]]:
    """The scaled column whose statistics or metrics *at* points into, or ``None``."""
    names = [token.replace("~1", "/").replace("~0", "~") for token in at[1:].split("/")]
    if (
        len(names) >= 6
        and names[0] == "tables"
        and names[2] == "columns"
        and names[4] in ("statistics", "metrics")
        and (names[1], names[3]) in scaled
    ):
        return names[1], names[3]
    return None


def _largest(
    released: Mapping[str, Any], measured: Optional[Mapping[str, Any]]
) -> Optional[Fraction]:
    """The largest relative distance over the quantities of a released statistic, or ``None``.

    Only a quantity both sides publish is compared: one withheld on either side adds nothing, so
    the distance cannot show what the measured side would have published. ``None`` when no
    quantity is left to compare (a count has none, and neither has a statistic whose figures are
    all withheld): the statistic says nothing about how far the column moved. A measured
    statistic that is not there, or a quantity that is no number, is a distance of 1 (the
    farthest band): the two cannot be compared.
    """
    if measured is None:
        return Fraction(1)
    here, there = _quantities(released), _quantities(measured)
    if here is None or there is None:
        return Fraction(1)
    return max(
        (_distance(here[key], there[key]) for key in here.keys() & there.keys()),
        default=None,
    )


def _band(distance: Fraction) -> str:
    if distance < _UNDER_2:
        return BANDS[0]
    if distance < _UNDER_5:
        return BANDS[1]
    return BANDS[2]


@dataclass(frozen=True)
class Distances:
    """The distance of each entry of ``sensitiveStatistics`` that points into a scaled column,
    by its ``at``, and the band of each. Held in memory: the distances never leave.

    ``basis`` lists the entries of a column that publishes no figure to compare: each is banded
    from its family's largest distance (the value here) or, when no column of the family has
    one, from the farthest band (``None``). Only the owner's review file shows it.
    """

    by_at: Mapping[str, Fraction]
    bands: Mapping[str, str]
    basis: Mapping[str, Optional[Fraction]] = field(default_factory=dict)


def _widest_by_column(
    own: Mapping[str, Optional[Fraction]], owner: Mapping[str, Tuple[str, str]]
) -> Dict[Tuple[str, str], Optional[Fraction]]:
    """The largest distance of each scaled column, or ``None`` for one with no figure."""
    widest: Dict[Tuple[str, str], Optional[Fraction]] = {}
    for at, found in own.items():
        column = owner[at]
        if found is not None:
            widest[column] = max(found, widest.get(column) or Fraction(0))
        else:
            widest.setdefault(column, None)
    return widest


def _largest_by_family(
    widest: Mapping[Tuple[str, str], Optional[Fraction]],
    family: Mapping[Tuple[str, str], str],
) -> Dict[str, Fraction]:
    """The largest distance of each family of columns scaled by one factor."""
    largest: Dict[str, Fraction] = {}
    for column, distance in widest.items():
        if distance is not None and column in family:
            largest[family[column]] = max(distance, largest.get(family[column], Fraction(0)))
    return largest


def _family_bands(
    entries: Sequence[str],
    owner: Mapping[str, Tuple[str, str]],
    widest: Mapping[Tuple[str, str], Optional[Fraction]],
    family: Mapping[Tuple[str, str], str],
    largest: Mapping[str, Fraction],
) -> Tuple[Dict[Tuple[str, str], Fraction], Dict[str, Optional[Fraction]]]:
    """The distance each scaled column is banded from, and the basis of each entry of a column
    with no figure of its own: that column takes its family's largest distance, or 1 (the
    farthest band) when no column of the family has one."""
    column_distance: Dict[Tuple[str, str], Fraction] = {}
    basis: Dict[str, Optional[Fraction]] = {}
    for at in entries:
        column = owner[at]
        distance = widest[column]
        if distance is None:
            lent = largest.get(family.get(column, ""))
            distance = Fraction(1) if lent is None else lent
            basis[at] = lent
        column_distance[column] = distance
    return column_distance, basis


def bands(
    released: Mapping[str, Any],
    measured: Mapping[str, Any],
    prepared: Prepared,
) -> Distances:
    """The band of each ``sensitiveStatistics`` entry of *released* that points into a scaled
    column, from the statistics *measured* on the undistorted records.

    The distance of an entry is the largest relative distance over the quantities in the
    column's units the statistic releases; a count has none. Every entry of a scaled column
    carries one band, the column's largest: a band of one figure that rounded back to its
    measured value would otherwise show that value. A column that publishes no figure to
    compare (its value statistics are withheld) has no distance of its own, and 0 would read
    as "measured, and equal": it takes its family's largest distance (columns scaled by one
    factor), and the farthest band when the whole family has none. The document grammar holds
    a band on every entry of a scaled column, so the band is always written; the owner's review
    file says where it came from (:attr:`Distances.basis`).
    """
    block = released.get("confidentiality", {})
    scaled = set(prepared.scaled)
    distances: Dict[str, Fraction] = {}
    released_only: Set[str] = set()
    owner: Dict[str, Tuple[str, str]] = {}
    own: Dict[str, Optional[Fraction]] = {}
    for entry in block.get("sensitiveStatistics", ()):
        at = entry["at"]
        column = _into(at, scaled)
        if column is None:
            continue
        node = _resolve(released, at)
        assert node is not None
        found = _largest(node, _resolve(measured, at))
        own[at] = found
        distances[at] = Fraction(0) if found is None else found
        owner[at] = column
        if review_file.is_released(node):
            released_only.add(at)
    widest = _widest_by_column(own, owner)
    family = {
        (each["table"], each["column"]): each["family"]
        for each in prepared.transforms
        if each.get("kind") == "scale"
    }
    largest = _largest_by_family(widest, family)
    column_distance, basis = _family_bands(list(distances), owner, widest, family, largest)
    return Distances(
        by_at={at: each for at, each in distances.items() if at in released_only},
        bands={at: _band(column_distance[owner[at]]) for at in distances},
        basis={at: each for at, each in basis.items() if at in released_only},
    )


def place(document: Dict[str, Any], found: Distances) -> None:
    """Write each band into its entry of the document's ``sensitiveStatistics``, in place."""
    for entry in document["confidentiality"].get("sensitiveStatistics", ()):
        band = found.bands.get(entry["at"])
        if band is not None and not entry.get("perturbed"):
            # a perturbed entry holds no band: the reader refuses both on one entry
            entry["distortion"] = band


# -- the owner's review file --------------------------------------------------------------------


def review(digest: str, found: Distances) -> bytes:
    """The bytes of the inside-only review file for the profile with *digest* (one layout for
    every tier: :func:`fluid_build.profiler.review.build`).

    The distances are the owner's, for deciding whether the profile may be shared; the file is
    never part of one. A distance of a value statistic is taken over the quantities it releases
    in the column's units (sums, means, extremes, quantiles, witnesses, bin edges), so a distance
    of ``0.000000`` there does not say that nothing else moved.
    """
    return review_file.build(digest, found.by_at, found.basis)
