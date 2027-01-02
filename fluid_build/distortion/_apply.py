# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Apply a contract's ``scale``, ``shift`` and ``permute`` rules to DuckDB records.

A :class:`DistortionPlan` is built from the whole contract: every distortion rule of every
expose is resolved to its family (:mod:`._families`), each secret is read once (:mod:`._keys`),
and what the rules force is worked out before a record is read: the derived columns whose
expression reads a distorted column, and the summaries over a distorted child column, are
recomputed from the distorted values so the contract's rules still hold on the result.

:meth:`DistortionPlan.layer` returns the SQL of one expose's records after distortion:

1. the distorted columns, each cast back to the column's own type;
2. the recomputed derived columns and summaries, level by level (a derived column that reads
   another recomputed column comes after it).

A parameter (a factor, a number of days, a permutation) is held in a DuckDB temporary table
filled with bound parameters, and the SQL reads it with a subquery or a join; it is never a
literal of the SQL text, because DuckDB repeats a failing statement's operands in its error.
Every error raised here, by this module or by the SQL it writes, names a column, a rule id or
a variable and never a value or a parameter.

Untouched: NULL, a column's declared placeholders, and the open-end literal of a validity
window's end column.

Standard library only; DuckDB is the caller's connection, and nothing here imports it.
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    NoReturn,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from fluid_build import fluid_sql as fs
from fluid_build._forge_extensions import refuse_unread
from fluid_build.fluid_sql import _nodes as n
from fluid_build.providers._duckdb_compat import first_row, one_row
from fluid_build.providers._sql_safety import quote_identifier_for, quote_string_literal

from . import _draws
from ._families import (
    CATEGORIES,
    NUMBERS,
    PERMUTE,
    SCALE,
    SHIFT,
    TEMPORAL,
    Family,
    Member,
    Request,
    copy_ties,
    fs_nfc,
    product_id,
    related_requests,
    resolve,
    temporal_columns,
)
from ._keys import DistortionError, DistortionKey, SecretSource, read_key

#: The most digits a decimal may hold and still be scaled exactly: the product with a factor
#: of nine decimal places then fits DECIMAL(38).
MAX_SCALE_PRECISION = 28

_INTEGER_TYPES = (
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "BIGINT",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UBIGINT",
)
_FLOAT_TYPES = ("FLOAT", "DOUBLE")
_DECIMAL = re.compile(r"DECIMAL\((\d+),\s*(\d+)\)")
_TEMPORAL_TYPES = ("DATE", "TIMESTAMP")
_WIDE_DECLARED = ("hugeint", "uhugeint", "int128", "uint128")

DERIVED = "derived"
#: A derived column recomputed only for the rows its ``when`` selects: the other rows keep the
#: value they had, so it is not a uniform move of its family.
DERIVED_WHEN = "derived_when"
#: One counter for the process, so two plans on one connection never share a table name.
_TABLE_NUMBERS = itertools.count(1)


class DistortionRefused(DistortionError):
    """A distortion the records or the contract cannot take; the message says why."""

    code = "distortion_refused"


def _require_product_id(contract: Mapping[str, Any]) -> None:
    """Refuse a contract whose product ``id`` is missing, empty or not a string.

    Every parameter is drawn from the id, so a contract without one would share its parameters
    with every other contract that lacks one. The message names the field, never a value.
    """
    raw = contract.get("id")
    if not isinstance(raw, str) or not raw.strip():
        raise DistortionRefused(
            "the contract has no product `id` that is a non-empty string; distortion parameters "
            "are drawn from it, so nothing was read or written"
        )


def _q(name: str) -> str:
    """A DuckDB identifier, quoted by the repository's one quoting helper."""
    return quote_identifier_for("duckdb", name)


def _lit(text: str) -> str:
    """A DuckDB string literal for text of the contract (a placeholder, an error message)."""
    return quote_string_literal(text, backslash_escapes=False)


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _as_dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


@dataclass
class _Target:
    expose: str
    column: str
    kind: str
    family: Family
    secret: SecretSource = field(repr=False)
    levels: Tuple[str, ...] = ()
    #: The rule's band (percentages for scale, days for shift); ``None`` for permute.
    band: Optional[Tuple[Any, Any]] = None

    def scale_band(self) -> _draws.ScaleBand:
        assert self.band is not None
        low, high = self.band
        return _draws.ScaleBand(Decimal(low) / 100, Decimal(high) / 100)

    def shift_band(self) -> _draws.ShiftBand:
        assert self.band is not None
        low, high = self.band
        return _draws.ShiftBand(int(low), int(high))


@dataclass
class _Inv:
    """One recomputable invariant: a ``derive`` with an ``expr``, or with an ``aggregate``."""

    expose: str
    id: str
    target: str
    when: Optional[str]
    expr: Optional[str]
    aggregate: Optional[Mapping[str, Any]]
    reads: List[Tuple[Optional[str], Member]] = field(default_factory=list)
    when_node: Optional[n.Node] = None
    expr_node: Optional[n.Node] = None
    #: Where the invariant sits in the expose's list, and whether it is an equality ``check``
    #: (``column = expression``) read as a derive.
    index: int = 0
    from_check: bool = False


@dataclass
class _Entry:
    expose: str
    target: str
    invs: List[_Inv]
    label: str
    deps: Set[str] = field(default_factory=set)
    level: int = 0

    @property
    def partial(self) -> bool:
        """Whether some rows keep their value: every invariant of the column has a ``when``."""
        return all(inv.when_node is not None for inv in self.invs)

    @property
    def is_summary(self) -> bool:
        return self.invs[0].aggregate is not None


def _describe_types(con: Any, sql: str) -> Dict[str, Tuple[str, str]]:
    """``{lower-cased name: (actual name, DuckDB type)}`` of a select."""
    rows = con.execute(f"DESCRIBE {sql}").fetchall()
    return {str(r[0]).lower(): (str(r[0]), _upper_type(str(r[1]))) for r in rows}


def _upper_type(text: str) -> str:
    """The type name in upper case, the labels of an ``ENUM`` left as they are: a label is a
    value, and a cast to the type with its labels upper-cased would not find it."""
    if text[:5].upper() == "ENUM(":
        return "ENUM" + text[4:]
    return text.upper()


class DistortionPlan:
    """What a contract's distortion rules do to its records."""

    def __init__(
        self,
        contract: Mapping[str, Any],
        targets: Dict[Tuple[str, str], _Target],
        keys: Dict[SecretSource, DistortionKey],
        entries: Dict[str, List[_Entry]],
        contributors: Dict[str, Tuple[str, ...]],
        order: List[str],
    ) -> None:
        from fluid_build.data_rules import _model

        self.contract = contract
        self.targets = targets
        self._keys = keys
        self.entries = entries
        self.contributors = contributors
        self.order = order
        self._exposes = {e.expose_id: e for e in _model.build(contract) if e.expose_id}
        self._created: List[str] = []
        #: ``{(expose, column): (distorted SQL, skip condition, column SQL)}`` of the last layer
        self._probes: Dict[Tuple[str, str], Tuple[str, str, str]] = {}
        self._probe_from: Dict[str, Tuple[str, str]] = {}

    # -- building ------------------------------------------------------------------------

    @classmethod
    def build(
        cls,
        contract: Mapping[str, Any],
        *,
        landed: Optional[str] = None,
        environ: Optional[Mapping[str, str]] = None,
        keyring_get: Optional[Callable[[str], Optional[str]]] = None,
        read_keys: bool = True,
    ) -> Optional["DistortionPlan"]:
        """The plan of ``contract``, or ``None`` when no expose declares a distortion rule.

        ``landed`` names the one expose a landing writes: the plan is then built for the
        families that touch it only (another expose's secret, rule or family is not read), and
        it refuses what that expose cannot keep (a summary over a distorted column, a
        per-contributor parameter shared with another expose). Raises
        :class:`DistortionError` for a rule that cannot be applied.

        ``read_keys=False`` builds the plan from the contract's text alone: no secret is read
        (or needed), so the plan names the columns the rules move but cannot draw a parameter.
        """
        from fluid_build.build_runners._masking import MaskingPolicyError
        from fluid_build.data_rules import _model

        try:
            doc = {e.expose_id: e for e in _model.build(contract) if e.expose_id}
        except (ValueError, KeyError, TypeError):
            if landed is None or _declares_distortion(contract, landed):
                raise
            return None
        try:
            requests, rules = _requests(contract, doc, landed)
            if not requests:
                return None
            if landed is not None:
                requests = related_requests(contract, requests, landed)
                if not requests:
                    return None
        except (MaskingPolicyError, DistortionError):
            raise
        except Exception:  # noqa: BLE001 - a contract that cannot be read is not this landing's
            if landed is None or _declares_distortion(contract, landed):
                raise
            return None
        _require_product_id(contract)
        for req in requests:
            _check_declared(doc[req.expose], req)
        families = resolve(contract, requests)

        sources: Dict[str, Set[SecretSource]] = {}
        targets: Dict[Tuple[str, str], _Target] = {}
        for req in requests:
            rule = rules[(req.expose, req.column)]
            source = SecretSource(env=rule.secret_env, keyring=rule.secret_keyring)
            family = families[(req.expose, req.column)]
            sources.setdefault(family.key, set()).add(source)
            targets[(req.expose, fs_nfc(req.column))] = _Target(
                req.expose,
                fs_nfc(req.column),
                req.kind,
                family,
                source,
                _levels(doc[req.expose], req) if req.kind == PERMUTE else (),
                None if req.kind == PERMUTE else rule.band,
            )
        for family_key, found in sources.items():
            if len(found) > 1:
                label = next(t.family.label for t in targets.values() if t.family.key == family_key)
                raise DistortionRefused(
                    f"family {label} has rules that name different secrets "
                    f"({', '.join(sorted(s.describe() for s in found))}); its columns take one "
                    "parameter, so they need one secret"
                )
        bands: Dict[str, Dict[Any, List[str]]] = {}
        level_sets: Dict[str, Dict[FrozenSet[str], List[str]]] = {}
        for t in targets.values():
            if t.band is not None:
                bands.setdefault(t.family.key, {}).setdefault(t.band, []).append(
                    f"{t.expose}.{t.column}"
                )
            if t.kind == PERMUTE:
                level_sets.setdefault(t.family.key, {}).setdefault(frozenset(t.levels), []).append(
                    f"{t.expose}.{t.column}"
                )
        for family_key, found_bands in bands.items():
            if len(found_bands) > 1:
                label = next(t.family.label for t in targets.values() if t.family.key == family_key)
                columns = sorted(c for cols in found_bands.values() for c in cols)
                raise DistortionRefused(
                    f"family {label} has rules that state different bands "
                    f"({', '.join(columns)}); its columns take one parameter, so they need one band"
                )
        for family_key, found_levels in level_sets.items():
            if len(found_levels) > 1:
                label = next(t.family.label for t in targets.values() if t.family.key == family_key)
                columns = sorted(c for cols in found_levels.values() for c in cols)
                raise DistortionRefused(
                    f"permute family {label} has columns that declare different levels "
                    f"({', '.join(columns)}): one permutation relabels them all, so they must "
                    "declare the same levels"
                )
        _refuse_unparsed_rules(doc, targets)
        entries, order, converted = _recomputation(doc, targets)
        _check_permute_use(contract, doc, targets)
        _check_related(contract, doc, targets, entries, converted)
        _check_copies(contract, targets, entries)
        keys: Dict[SecretSource, DistortionKey] = {}
        for t in targets.values() if read_keys else ():
            if t.secret not in keys:
                keys[t.secret] = read_key(t.secret, environ=environ, keyring_get=keyring_get)

        involved = {t.expose for t in targets.values()} | set(entries)
        if landed is not None:
            involved.add(landed)
        contributors = _contributors(doc, involved)
        plan = cls(contract, targets, keys, entries, contributors, order)
        plan._check_contributors()
        if landed is not None:
            plan._check_landing(landed)
        return plan

    def contributor_parts(self, contributor: Sequence[Any]) -> Tuple[str, ...]:
        """What a contributor's parameters are drawn from: the product, then its key values."""
        return (product_id(self.contract), *(str(part) for part in contributor))

    # -- static facts --------------------------------------------------------------------

    def applies_to(self, expose_id: str) -> bool:
        return any(t.expose == expose_id for t in self.targets.values()) or bool(
            self.entries.get(expose_id)
        )

    def columns(self, expose_id: str) -> Dict[str, Tuple[str, str]]:
        """``{column: (kind, family label)}`` of the columns distorted or recomputed in the
        expose: the record of a run, which holds nothing else."""
        out: Dict[str, Tuple[str, str]] = {}
        for t in self.targets.values():
            if t.expose == expose_id:
                out[t.column] = (t.kind, t.family.label)
        for entry in self.entries.get(expose_id, []):
            out[entry.target] = (DERIVED_WHEN if entry.partial else DERIVED, entry.label)
        return out

    def records(self, expose_id: str) -> List[Dict[str, str]]:
        return [
            {"column": f"{expose_id}.{column}", "kind": kind, "family": label}
            for column, (kind, label) in sorted(self.columns(expose_id).items())
        ]

    def reads(self, expose_id: str) -> Set[str]:
        """The columns of ``expose_id`` the plan reads to distort it, to recompute the derived
        columns and summaries it forces, and to key a factor by contributor.

        A column a summary reads through a relationship (its keys on both sides) is included,
        so a caller that holds the records of every expose this plan reads can load them.
        """
        out: Set[str] = {t.column for t in self.targets.values() if t.expose == expose_id}
        out |= set(self.contributors.get(expose_id, ()))
        for group in self.entries.values():
            for entry in group:
                if entry.expose == expose_id:
                    out.add(entry.target)
                for inv in entry.invs:
                    out |= {m.column for _r, m in inv.reads if m.expose == expose_id}
                    if inv.aggregate is None:
                        continue
                    child = str(inv.aggregate.get("from"))
                    rel = self._exposes[child].relationships[fs_nfc(str(inv.aggregate.get("via")))]
                    if child == expose_id:
                        out |= set(rel.from_columns)
                    if entry.expose == expose_id:
                        out |= set(rel.to_columns)
        return out

    def summary_children(self, expose_id: str) -> List[str]:
        """The exposes whose distorted records the summaries of ``expose_id`` read."""
        return sorted(
            {
                str(inv.aggregate.get("from"))
                for entry in self.entries.get(expose_id, [])
                for inv in entry.invs
                if inv.aggregate is not None
            }
        )

    def companions(self, expose_id: str) -> Set[str]:
        """The exposes a run that writes ``expose_id`` must write with it: those a summary of
        it reads or feeds, and those that hold a column of a family it distorts or recomputes."""
        out: Set[str] = set(self.summary_children(expose_id))
        for other, group in self.entries.items():
            if any(
                inv.aggregate is not None and str(inv.aggregate.get("from")) == expose_id
                for entry in group
                for inv in entry.invs
            ):
                out.add(other)
        mine = {Member(expose_id, column) for column in self.columns(expose_id)}
        for t in self.targets.values():
            if t.expose == expose_id or t.family.members & mine:
                out |= {m.expose for m in t.family.members if self.applies_to(m.expose)}
        out.discard(expose_id)
        return out

    def unchanged_counts(self, con: Any, expose_id: str) -> Dict[str, int]:
        """``{column: n}``: the non-null values of each scaled column of the expose that came
        back as they were (a value whose change is below the column's rounding unit). Counts
        only; read after :meth:`layer`, before :meth:`close`."""
        mine = {c: v for (e, c), v in self._probes.items() if e == expose_id}
        if not mine or expose_id not in self._probe_from:
            return {}
        base_sql, joins = self._probe_from[expose_id]
        names = sorted(mine)
        parts = []
        for name in names:
            value, skip, col = mine[name]
            # A CASE, not an AND: the engine does not short-circuit AND, so the value would be
            # evaluated on a NULL row, which a distortion refuses.
            parts.append(
                f"count(*) FILTER (WHERE CASE WHEN {skip} THEN FALSE ELSE {value} = {col} END)"
            )
        row = one_row(con.execute(f"SELECT {', '.join(parts)} FROM ({base_sql}) AS t {joins}"))
        return {name: int(row[i] or 0) for i, name in enumerate(names)}

    def _check_contributors(self) -> None:
        for family_key in {t.family.key for t in self.targets.values() if t.kind != PERMUTE}:
            touched = self._touched_by(family_key)
            kind = self._kind(family_key)
            with_key = {e for e in touched if self.contributors.get(e)}
            if with_key and with_key != touched:
                raise DistortionRefused(
                    f"{kind} family {self._label(family_key)} spans exposes with and without "
                    f"policy.privacy.contributorKey ({', '.join(sorted(touched - with_key))} "
                    "has none), so one rule cannot serve them: declare it on each or on none"
                )
            if len({len(self.contributors[e]) for e in with_key}) > 1:
                raise DistortionRefused(
                    f"{kind} family {self._label(family_key)} spans exposes whose "
                    "contributorKey lists differ in length"
                )

    def _kind(self, family_key: str) -> str:
        return next(t.kind for t in self.targets.values() if t.family.key == family_key)

    def _label(self, family_key: str) -> str:
        return next(t.family.label for t in self.targets.values() if t.family.key == family_key)

    def _touched_by(self, family_key: str) -> Set[str]:
        """The exposes holding a column of the family that this plan distorts or recomputes."""
        members = next(
            t.family.members for t in self.targets.values() if t.family.key == family_key
        )
        exposes = {t.expose for t in self.targets.values() if t.family.key == family_key}
        for entry in (e for group in self.entries.values() for e in group):
            if Member(entry.expose, entry.target) in members:
                exposes.add(entry.expose)
        return exposes

    def _check_landing(self, landed: str) -> None:
        for group in self.entries.values():
            for entry in group:
                for inv in entry.invs:
                    if inv.aggregate is None:
                        continue
                    child = str(inv.aggregate.get("from"))
                    if landed in (entry.expose, child):
                        raise DistortionRefused(
                            f"invariant {inv.id} of {entry.expose} summarises {child} rows, "
                            "and a distorted column feeds it: landing writes one expose at a "
                            "time and cannot keep the summary equal to its rows. Distort the "
                            "records of the whole contract with fluid mask instead"
                        )
        self._check_cross_literals(landed)
        for family_key in {t.family.key for t in self.targets.values() if t.kind != PERMUTE}:
            touched = self._touched_by(family_key)
            if any(self.contributors.get(e) for e in touched) and touched != {landed}:
                if landed in touched:
                    raise DistortionRefused(
                        f"{self._kind(family_key)} family {self._label(family_key)} takes a "
                        "parameter per contributor "
                        f"and its columns live in {', '.join(sorted(touched))}; landing writes "
                        f"only {landed}, so the parameters could not be kept equal across them. "
                        "Distort the records with fluid mask instead"
                    )

    def _check_cross_literals(self, landed: str) -> None:
        """Refuse a rule that reads another expose and touches a distorted column of the landed
        expose, unless it is provably kept: every comparison sets a bare column against a bare
        column, and the two are distorted in one family (or neither is touched). One landing
        cannot measure the rest; ``a <= other.c + 10`` is not kept by scaling both sides."""
        from ._families import _Contract

        fc = _Contract(self.contract)
        family = {Member(t.expose, t.column): t.family.key for t in self.targets.values()}
        kinds = {Member(t.expose, t.column): t.kind for t in self.targets.values()}
        recomputed = {Member(e.expose, e.target) for g in self.entries.values() for e in g}
        converted = {(i.expose, i.index) for g in self.entries.values() for e in g for i in e.invs}
        for expose_id, expose in fc.exposes.items():
            for j, raw in enumerate(_as_list(expose.contract.get("invariants"))):
                decl = _as_dict(raw)
                if "derive" in decl or (expose_id, j) in converted:
                    continue
                invariant = str(decl.get("id") or f"invariants_{j}")
                for _field, tree, base in _fields(fc, expose_id, decl):
                    found = (
                        fc.resolve(base, node.relationship, node.name)
                        for node in n.walk(tree)
                        if isinstance(node, n.Column)
                    )
                    members = {m for m in found if m is not None}
                    if len({m.expose for m in members}) < 2:
                        continue
                    hit = sorted(
                        m
                        for m in members
                        if (m in family or m in recomputed) and m.expose == landed
                    )
                    if hit and not _provably_kept(tree, base, fc, family, recomputed, kinds):
                        raise DistortionRefused(
                            f"invariant {invariant} of {expose_id} reads another expose and "
                            f"touches {hit[0].label} (distorted), and a landing of one expose "
                            "can show a rule holds only when it sets a plain column against a "
                            "plain column of the same family: fluid mask measures this rule on "
                            "the records of the whole contract"
                        )

    # -- applying ------------------------------------------------------------------------

    def close(self, con: Any) -> None:
        """Drop the temporary tables this plan created on ``con``."""
        for name in self._created:
            try:
                con.execute(f"DROP TABLE IF EXISTS {_q(name)}")
            except Exception:  # noqa: BLE001 - best effort; the connection is closing
                pass
        self._created = []

    def _table(self, con: Any, ddl: str, rows: Sequence[Sequence[Any]]) -> str:
        """A temporary table made by ``ddl`` (``{name}`` marks its name), its rows bound."""
        name = f"__fluid_dist_{next(_TABLE_NUMBERS)}"
        con.execute(ddl.format(name=_q(name)))
        self._created.append(name)
        if rows:
            marks = ", ".join("?" for _ in rows[0])
            con.executemany(f"INSERT INTO {_q(name)} VALUES ({marks})", [list(r) for r in rows])
        return name

    def layer(
        self,
        con: Any,
        expose_id: str,
        base_sql: str,
        relations: Optional[Mapping[str, str]] = None,
    ) -> str:
        """The SQL of ``expose_id``'s records (``base_sql``) after distortion.

        ``relations`` maps each child expose a summary reads to the SQL of its distorted
        records. Raises :class:`DistortionRefused` for a column the records lack or hold in a
        type the strategy cannot take, before anything is written.
        """
        described = _describe_types(con, base_sql)
        expose = self._exposes[expose_id]
        mine = [t for t in self.targets.values() if t.expose == expose_id]
        sql = base_sql
        if mine:
            sql = self._distort(con, expose, mine, described, base_sql)
            described = _describe_types(con, sql)
        groups: Dict[int, List[_Entry]] = {}
        for entry in self.entries.get(expose_id, []):
            groups.setdefault(entry.level, []).append(entry)
        for level in sorted(groups):
            sql = self._recompute(con, expose, groups[level], described, sql, relations or {})
        return sql

    # -- the distorted columns -----------------------------------------------------------

    def _distort(
        self,
        con: Any,
        expose: Any,
        targets: List[_Target],
        described: Mapping[str, Tuple[str, str]],
        base_sql: str,
    ) -> str:
        replaced: List[str] = []
        joins: List[str] = []
        contributor_joins: Dict[Tuple[str, str], str] = {}
        for t in sorted(targets, key=lambda x: x.column):
            found = described.get(t.column.lower())
            if found is None:
                raise DistortionRefused(
                    f"exposes[{t.expose}] has a {t.kind} rule on column {t.column!r}, which "
                    "the records do not have"
                )
            actual, db_type = found
            col = f"t.{_q(actual)}"
            key = self._keys[t.secret]
            if t.kind == SCALE:
                value = self._scale_value(
                    con, t, col, db_type, key, described, base_sql, contributor_joins, joins
                )
            elif t.kind == SHIFT:
                value = self._shift_value(
                    con, t, col, db_type, key, described, base_sql, contributor_joins, joins
                )
            else:
                value = self._permute_value(con, t, col, db_type, key)
            skip = [f"{col} IS NULL"]
            exempt = _untouched_sql(expose, t.column, col, db_type)
            if exempt:
                skip.append(exempt)
            if t.kind == SCALE:
                self._probes[(t.expose, t.column)] = (value, " OR ".join(skip), col)
            replaced.append(
                f"CASE WHEN {' OR '.join(skip)} THEN {col} ELSE {value} END AS {_q(actual)}"
            )
        self._probe_from[expose.expose_id] = (base_sql, " ".join(joins))
        return (
            f"SELECT t.* REPLACE ({', '.join(replaced)}) FROM ({base_sql}) AS t "
            f"{' '.join(joins)}"
        )

    def _fit(self, value: str, db_type: str, where: str) -> str:
        message = _lit(f"{where}: the distorted value does not fit the column's type")
        return f"coalesce(TRY_CAST({value} AS {db_type}), error({message}))"

    def _scale_value(
        self,
        con: Any,
        t: _Target,
        col: str,
        db_type: str,
        key: DistortionKey,
        described: Mapping[str, Tuple[str, str]],
        base_sql: str,
        contributor_joins: Dict[Tuple[str, str], str],
        joins: List[str],
    ) -> str:
        where = f"{t.expose}.{t.column}"
        decimal = _DECIMAL.fullmatch(db_type)
        if db_type in _INTEGER_TYPES:
            places, kind = 0, "exact"
        elif decimal and int(decimal.group(1)) <= MAX_SCALE_PRECISION:
            places, kind = int(decimal.group(2)), "exact"
        elif db_type in _FLOAT_TYPES:
            places, kind = 0, "float"
        else:
            raise DistortionRefused(
                f"{where}: scale takes an integer, a decimal of at most {MAX_SCALE_PRECISION} "
                f"digits or a float; the records hold it as {db_type}"
            )
        factor = self._factor_sql(con, t, key, described, base_sql, contributor_joins, joins)
        if kind == "float":
            product = f"CAST({col} AS DOUBLE) * CAST({factor} AS DOUBLE)"
            message = _lit(f"{where}: the distorted value does not fit the column's type")
            return (
                f"CASE WHEN NOT isfinite(CAST({col} AS DOUBLE)) THEN {col} ELSE "
                f"coalesce(TRY_CAST(CASE WHEN isfinite({product}) THEN {product} END AS "
                f"{db_type}), error({message})) END"
            )
        product = f"ROUND(CAST({col} AS DECIMAL(38, {places})) * {factor}, {places})"
        return self._fit(product, db_type, where)

    def _factor_sql(
        self,
        con: Any,
        t: _Target,
        key: DistortionKey,
        described: Mapping[str, Tuple[str, str]],
        base_sql: str,
        contributor_joins: Dict[Tuple[str, str], str],
        joins: List[str],
    ) -> str:
        family = _draws.scale_factor(key, t.family.key, band=t.scale_band())
        table = self._table(con, "CREATE TEMP TABLE {name} (f DECIMAL(18, 9))", [[str(family)]])
        family_sql = f"(SELECT f FROM {_q(table)})"
        columns = self.contributors.get(t.expose)
        if not columns:
            return family_sql
        if (t.family.key, SCALE) not in contributor_joins:
            actual, rows = self._contributor_rows(con, t, columns, described, base_sql)
            keyed = [
                [
                    list(r),
                    str(
                        _draws.scale_factor(
                            key,
                            t.family.key,
                            contributor=self.contributor_parts(r),
                            band=t.scale_band(),
                        )
                    ),
                ]
                for r in rows
                if all(part is not None for part in r)
            ]
            table = self._table(
                con, "CREATE TEMP TABLE {name} (k VARCHAR[], f DECIMAL(18, 9))", keyed
            )
            alias = f"__fc{len(joins) + 1}"
            parts = ", ".join(f"CAST(t.{_q(a)} AS VARCHAR)" for a in actual)
            joins.append(f"LEFT JOIN {_q(table)} AS {alias} ON [{parts}] = {alias}.k")
            nulls = " OR ".join(f"t.{_q(a)} IS NULL" for a in actual)
            missing = _lit(f"{t.expose}: a contributor has no scale factor")
            contributor_joins[(t.family.key, SCALE)] = (
                f"coalesce({alias}.f, CASE WHEN {nulls} THEN {family_sql} "
                f"ELSE error({missing}) END)"
            )
        return contributor_joins[(t.family.key, SCALE)]

    def _contributor_rows(
        self,
        con: Any,
        t: _Target,
        columns: Sequence[str],
        described: Mapping[str, Tuple[str, str]],
        base_sql: str,
    ) -> Tuple[List[str], List[Tuple[Any, ...]]]:
        """The records' spellings of the contributor columns and their distinct texts."""
        actual = []
        for name in columns:
            found = described.get(name.lower())
            if found is None:
                raise DistortionRefused(
                    f"exposes[{t.expose}].policy.privacy.contributorKey names column "
                    f"{name!r}, which the records do not have"
                )
            actual.append(found[0])
        texts = ", ".join(f"CAST({_q(a)} AS VARCHAR)" for a in actual)
        rows = con.execute(f"SELECT DISTINCT {texts} FROM ({base_sql})").fetchall()
        return actual, [tuple(r) for r in rows]

    def _shift_value(
        self,
        con: Any,
        t: _Target,
        col: str,
        db_type: str,
        key: DistortionKey,
        described: Mapping[str, Tuple[str, str]],
        base_sql: str,
        contributor_joins: Dict[Tuple[str, str], str],
        joins: List[str],
    ) -> str:
        where = f"{t.expose}.{t.column}"
        if db_type == "TIMESTAMP WITH TIME ZONE":
            # An instant moved by whole days keeps its local clock in one zone and not in
            # another, and a daylight saving change then shows the offset: refused, whatever
            # type the contract declares.
            raise DistortionRefused(
                f"{where}: shift takes a DATE or a TIMESTAMP; the records hold a timestamp with "
                "a time zone, whose local clock would show the offset. Land it as a TIMESTAMP"
            )
        if db_type not in _TEMPORAL_TYPES:
            raise DistortionRefused(
                f"{where}: shift takes a DATE or a TIMESTAMP; the records hold it as {db_type}"
            )
        if (t.family.key, SHIFT) not in contributor_joins:
            band = t.shift_band()
            days = _draws.shift_days(key, t.family.key, band=band)
            table = self._table(con, "CREATE TEMP TABLE {name} (d INTEGER)", [[days]])
            # A join, not a subquery: DuckDB's TRY refuses a scalar subquery.
            family_alias = f"__sh{len(joins) + 1}"
            joins.append(f"CROSS JOIN {_q(table)} AS {family_alias}")
            offset = f"{family_alias}.d"
            columns = self.contributors.get(t.expose)
            if columns:
                actual, rows = self._contributor_rows(con, t, columns, described, base_sql)
                keyed = [
                    [
                        list(r),
                        _draws.shift_days(
                            key, t.family.key, band=band, contributor=self.contributor_parts(r)
                        ),
                    ]
                    for r in rows
                    if all(part is not None for part in r)
                ]
                per = self._table(con, "CREATE TEMP TABLE {name} (k VARCHAR[], d INTEGER)", keyed)
                alias = f"__sc{len(joins) + 1}"
                parts = ", ".join(f"CAST(t.{_q(a)} AS VARCHAR)" for a in actual)
                joins.append(f"LEFT JOIN {_q(per)} AS {alias} ON [{parts}] = {alias}.k")
                nulls = " OR ".join(f"t.{_q(a)} IS NULL" for a in actual)
                # No error() here: DuckDB's TRY refuses a volatile function. A contributor
                # the table lacks gives NULL, which the range check below turns into a refusal.
                offset = f"coalesce({alias}.d, CASE WHEN {nulls} THEN {offset} END)"
            contributor_joins[(t.family.key, SHIFT)] = offset
        offset = contributor_joins[(t.family.key, SHIFT)]
        moved = f"{col} + {offset}" if db_type == "DATE" else f"{col} + to_days({offset})"
        message = _lit(f"{where}: the shifted date is out of range")
        shifted = f"coalesce(TRY({moved}), error({message}))"
        # The engine reads past year 9999; a record of a date outside years 1 to 9999 is no
        # date to the systems that read it, so the shift refuses instead of landing one.
        return (
            f"CAST(CASE WHEN isfinite({shifted}) AND NOT (year({shifted}) BETWEEN 1 AND 9999) "
            f"THEN error({message}) ELSE {shifted} END AS {db_type})"
        )

    def _permute_value(
        self, con: Any, t: _Target, col: str, db_type: str, key: DistortionKey
    ) -> str:
        where = f"{t.expose}.{t.column}"
        mapping = _draws.permutation(key, t.family.key, t.levels)
        table = self._table(
            con,
            "CREATE TEMP TABLE {name} AS SELECT CAST(NULL AS MAP(VARCHAR, VARCHAR)) AS m LIMIT 0",
            [],
        )
        con.execute(
            f"INSERT INTO {_q(table)} SELECT MAP(?::VARCHAR[], ?::VARCHAR[])",
            [list(mapping), list(mapping.values())],
        )
        message = _lit(f"{where}: a value is not one of the declared levels")
        looked = f"(SELECT m FROM {_q(table)})[nfc_normalize(CAST({col} AS VARCHAR))]"
        return f"CAST(coalesce({looked}, error({message})) AS {db_type})"

    # -- the recomputed columns ----------------------------------------------------------

    def _recompute(
        self,
        con: Any,
        expose: Any,
        entries: List[_Entry],
        described: Mapping[str, Tuple[str, str]],
        sql: str,
        relations: Mapping[str, str],
    ) -> str:
        actual_of = {name: found[0] for name, found in described.items()}

        def reader(alias: str) -> Callable[[Optional[str], str], str]:
            def column(relationship: Optional[str], name: str) -> str:
                if relationship is not None:  # pragma: no cover - refused when planned
                    raise DistortionRefused("a recomputed expression reads through a link")
                return f"{_q(alias)}.{_q(actual_of.get(name.lower(), name))}"

            return column

        replaced: List[str] = []
        joins: List[str] = []
        for entry in entries:
            found = described.get(entry.target.lower())
            if found is None:
                raise DistortionRefused(
                    f"exposes[{entry.expose}] declares the derived column {entry.target!r}, "
                    "which the records do not have"
                )
            actual, db_type = found
            where = f"{entry.expose}.{entry.target}"
            arms: List[str] = []
            for inv in entry.invs:
                if inv.aggregate is not None:
                    value = self._summary_value(expose, entry, inv, db_type, relations, joins)
                else:
                    assert inv.expr_node is not None
                    checked = fs.check(inv.expr_node, expose.model, fs.VALUE)
                    text = fs.render_duckdb(inv.expr_node, checked, reader("t"))
                    value = (
                        f"CASE WHEN ({text}) IS NULL THEN NULL ELSE "
                        f"{self._fit(f'({text})', db_type, where)} END"
                    )
                if inv.when_node is None:
                    arms.append(f"WHEN TRUE THEN {value}")
                    break
                checked_when = fs.check(inv.when_node, expose.model, fs.PREDICATE)
                when_sql = fs.render_duckdb(inv.when_node, checked_when, reader("t"), True)
                arms.append(f"WHEN {when_sql} THEN {value}")
            replaced.append(f"CASE {' '.join(arms)} ELSE t.{_q(actual)} END AS {_q(actual)}")
        return f"SELECT t.* REPLACE ({', '.join(replaced)}) FROM ({sql}) AS t {' '.join(joins)}"

    def _summary_value(
        self,
        expose: Any,
        entry: _Entry,
        inv: _Inv,
        db_type: str,
        relations: Mapping[str, str],
        joins: List[str],
    ) -> str:
        agg = inv.aggregate or {}
        child_id = str(agg.get("from"))
        child_sql = relations.get(child_id)
        if child_sql is None:
            raise DistortionRefused(
                f"invariant {inv.id} of {entry.expose} summarises {child_id} rows, which were "
                "not distorted before it"
            )
        child = self._exposes[child_id]
        rel = child.relationships[fs_nfc(str(agg.get("via")))]
        function = str(agg.get("function"))
        filter_sql: Optional[str] = None
        if isinstance(agg.get("filter"), str):
            node = fs.parse(agg["filter"])
            checked = fs.check(node, child.model, fs.PREDICATE)
            filter_sql = fs.render_duckdb(node, checked, fs.column_reader("duckdb", "c"), True)
        if function == "count":
            inner = (
                "COUNT(*)" if filter_sql is None else f"COUNT(CASE WHEN {filter_sql} THEN 1 END)"
            )
        else:
            column = f"{_q('c')}.{_q(fs_nfc(str(agg.get('column'))))}"
            if filter_sql is not None:
                column = f"CASE WHEN {filter_sql} THEN {column} END"
            inner = f"{function.upper()}({column})"
        alias = f"__fs{len(joins) + 1}"
        keys = ", ".join(f"{_q('c')}.{_q(c)}" for c in rel.from_columns)
        on = " AND ".join(
            f"{_q('t')}.{_q(to)} = {_q(alias)}.{_q(frm)}"
            for frm, to in zip(rel.from_columns, rel.to_columns, strict=True)
        )
        joins.append(
            f"LEFT JOIN (SELECT {keys}, {inner} AS {_q('v')} FROM ({child_sql}) AS {_q('c')} "
            f"GROUP BY {keys}) AS {_q(alias)} ON {on}"
        )
        result = f"{_q(alias)}.{_q('v')}"
        if function == "count":
            result = f"coalesce({result}, 0)"
        if "ifNone" in agg:
            result = f"coalesce({result}, {_if_none(agg['ifNone'])})"
        where = f"{entry.expose}.{entry.target}"
        return f"CASE WHEN {result} IS NULL THEN NULL ELSE {self._fit(result, db_type, where)} END"


def _if_none(value: Any) -> str:
    if isinstance(value, bool):
        raise DistortionRefused("ifNone of a summary is not a number, a string or a date")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        number = Decimal(repr(value))
        if not number.is_finite():
            raise DistortionRefused("ifNone of a summary is not a finite number")
        return format(number, "f")
    if isinstance(value, str):
        return _lit(value)
    return f"DATE {_lit(value.isoformat())}" if hasattr(value, "isoformat") else _lit(str(value))


def _untouched_sql(expose: Any, column: str, col_sql: str, db_type: str) -> str:
    """The condition under which a column's value stays as it is, besides NULL.

    A placeholder or an open end is compared as the column's own type holds it, with the
    sentinel cast to that type: the text of a DECIMAL(10, 2) ``-1`` is ``-1.00`` and the text
    of a timestamp has a time, so a comparison of texts alone would miss both. The comparison
    of texts stays too, for a column whose type reads the sentinel differently."""
    from fluid_build.data_rules._compile import placeholder_sql

    model_col = expose.model.columns.get(column)
    values = list(model_col.placeholder_values) if model_col is not None else []
    prefixes = list(model_col.placeholder_prefixes) if model_col is not None else []
    text = f"CAST({col_sql} AS VARCHAR)"
    parts: List[str] = []
    if values or prefixes:
        parts.append(placeholder_sql("duckdb", text, values, prefixes))
    typed = [f"{col_sql} = TRY_CAST({_lit(v)} AS {db_type})" for v in dict.fromkeys(values)]
    window = expose.window
    if window is not None and window.open_end is not None and fs_nfc(window.end_column) == column:
        parts.append(f"{text} = {_lit(window.open_end)}")
        typed.append(f"{col_sql} = TRY_CAST({_lit(window.open_end)} AS {db_type})")
        if db_type.startswith("TIMESTAMP"):
            typed.append(f"TRY_CAST({col_sql} AS DATE) = TRY_CAST({_lit(window.open_end)} AS DATE)")
    if typed:
        parts.append("COALESCE(" + " OR ".join(typed) + ", FALSE)")
    return " OR ".join(parts)


# -- planning helpers ----------------------------------------------------------------------


def _check_declared(expose: Any, req: Request) -> None:
    """Refuse, from the contract alone, a scale the records could not take exactly."""
    from fluid_build.util.column_type import split_type_params

    entry = expose.columns.get(fs_nfc(req.column))
    if entry is None or req.kind != SCALE:
        return
    declared = " ".join(str(entry[1].get("type") or "").strip().lower().split())
    base, params = split_type_params(declared)
    where = f"{expose.expose_id}.{req.column}"
    if base in _WIDE_DECLARED:
        raise DistortionRefused(
            f"{where} is declared {base.upper()}: scale cannot multiply it exactly, since the "
            "product with a factor of nine decimal places can leave 38 digits"
        )
    if base in ("decimal", "dec", "numeric", "number", "bignumeric"):
        sized = re.match(r"(\d+)", (params or "").strip())
        if sized is None:
            raise DistortionRefused(
                f"{where} is declared without a precision: declare decimal(p, s) with "
                f"p at most {MAX_SCALE_PRECISION} for scale"
            )
        if int(sized.group(1)) > MAX_SCALE_PRECISION:
            raise DistortionRefused(
                f"{where} is declared with a precision above {MAX_SCALE_PRECISION}: scale "
                "multiplies exactly only up to that many digits"
            )


def declared_levels(expose: Any, column_name: str) -> Tuple[str, ...]:
    """The declared levels of a column: an ``enum(...)`` type's, else those of a
    ``validationRules`` enum; ``()`` when it declares none, or when its type quotes levels
    that cannot be told apart (``enum('it's', 'x')``, which the schema takes as 0.7.6
    did). ``expose`` is a :class:`fluid_build.data_rules._model.Expose`."""
    from fluid_build.util.column_type import (
        read_enum_list,
        read_type_enum_levels,
        split_type_params,
    )

    entry = expose.columns.get(fs_nfc(column_name))
    if entry is None:
        return ()
    base, params = split_type_params(" ".join(str(entry[1].get("type") or "").strip().split()))
    if base.lower() == "enum" and params is not None:
        quoted = "'" in params or '"' in params
        if quoted and not read_type_enum_levels(entry[1].get("type")):
            return ()  # a level read with its quotes would be written into the data
        levels = [fs_nfc(v) for v in read_enum_list(params)]
    else:
        levels = _rule_levels(entry[1])
    return tuple(dict.fromkeys(levels))


def _rule_levels(column: Mapping[str, Any]) -> List[str]:
    """The levels a column's ``validationRules`` enums list.

    The data-rules model reads a constraint twice (at commas, and at ``|`` too) and accepts
    the values of both. A constraint that reads as one value at commas and as several at ``|``
    (``A|B|C``, ``active | ended``) is read at ``|`` alone: the whole string is no level. When
    both readings find several values and differ (``A|B, C``, ``A,B | C``) the levels are the
    union of the two, so every value the data-rules gate accepts is a level and a valid row is
    never refused or flagged."""
    from fluid_build.util.column_type import read_enum_list

    levels: List[str] = []
    rules = column.get("validationRules")
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, Mapping) or str(rule.get("type") or "").strip().lower() != "enum":
            continue
        constraint = rule.get("constraint")
        if not isinstance(constraint, str):
            continue
        by_comma = read_enum_list(constraint)
        by_pipe = read_enum_list(constraint, "|,")
        if len(by_comma) == 1 < len(by_pipe):
            read = by_pipe
        else:
            read = by_comma + by_pipe
        levels += [fs_nfc(v) for v in read]
    return levels


def _ambiguous_enum(column: Mapping[str, Any]) -> bool:
    """Whether a ``validationRules`` enum reads as several values at commas and as several,
    different values at ``|`` too (``A|B, C``, ``A,B | C``).

    :func:`_rule_levels` takes the union of the two readings, so a scale or shift column, and
    the level check of ``verify``, accept every value either reading allows. A relabelling
    cannot: the tests downstream read the constraint one way or the other, so a permuted level
    would fail one of them. A row that is the literal ``A|B|C`` of an ``A|B|C`` constraint (one
    value at commas, three at ``|``) is the rare case this does not cover: the gate accepts it
    and :func:`_rule_levels` does not list it."""
    from fluid_build.util.column_type import read_enum_list

    rules = column.get("validationRules")
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, Mapping) or str(rule.get("type") or "").strip().lower() != "enum":
            continue
        constraint = rule.get("constraint")
        if not isinstance(constraint, str):
            continue
        by_comma = read_enum_list(constraint)
        by_pipe = read_enum_list(constraint, "|,")
        if len(by_comma) > 1 and len(by_pipe) > 1 and by_comma != by_pipe:
            return True
    return False


def _levels(expose: Any, req: Request) -> Tuple[str, ...]:
    """The declared levels of a column ``permute`` relabels. Refuses a column with fewer
    than three: two levels have one permutation that moves both, so the mapping would be the
    swap, known without the key. The message must not put a colon after the word secret: the
    log redactor reads ``secret: <name>`` as an assignment and masks the name."""
    entry = expose.columns.get(fs_nfc(req.column))
    if entry is not None and _ambiguous_enum(entry[1]):
        raise DistortionRefused(
            f"{expose.expose_id}.{req.column} has ambiguous enum levels: its validationRules "
            "enum reads as different value lists at commas and at pipes, and the downstream "
            "tests read it one way or the other, so a permuted level could fail one of them. "
            "Write the levels one way (a comma list, or enum('a', 'b', ...))"
        )
    levels = declared_levels(expose, req.column)
    if len(levels) < 2:
        raise DistortionRefused(
            f"{expose.expose_id}.{req.column} has no declared levels to permute: declare it "
            "enum('a', 'b', 'c', ...) or give it a validationRules enum with at least three levels"
        )
    if len(levels) < 3:
        raise DistortionRefused(
            f"{expose.expose_id}.{req.column} declares only two levels, and a permutation of two "
            "levels has one form that moves both (the swap), which is known without the key; "
            "a permute needs three or more levels"
        )
    return levels


def _contributors(
    doc: Mapping[str, Any], only: Optional[Set[str]] = None
) -> Dict[str, Tuple[str, ...]]:
    out: Dict[str, Tuple[str, ...]] = {}
    for expose_id, expose in doc.items():
        if only is not None and expose_id not in only:
            continue
        refuse_unread(expose.raw)
        privacy = _as_dict(_as_dict(expose.raw.get("policy")).get("privacy"))
        raw = privacy.get("contributorKey")
        if raw is None:
            continue
        names = [fs_nfc(c) for c in _as_list(raw) if isinstance(c, str)]
        if not names or len(names) != len(_as_list(raw)) or len(set(names)) != len(names):
            raise DistortionRefused(
                f"exposes[{expose_id}].policy.privacy.contributorKey must list column names, "
                "each once"
            )
        missing = [c for c in names if c not in expose.columns]
        if missing:
            raise DistortionRefused(
                f"exposes[{expose_id}].policy.privacy.contributorKey names {', '.join(missing)}, "
                "which the expose does not declare"
            )
        out[expose_id] = tuple(names)
    return out


def _refuse_unparsed_rules(
    doc: Mapping[str, Any], targets: Mapping[Tuple[str, str], _Target]
) -> None:
    """Refuse a rule of a touched expose whose text the contract SQL cannot parse.

    The reads of such a rule cannot be known, so a column derived from a moved one would be
    released unmoved beside it. An expose is touched when a rule or a family member sits in
    it, or when a summary of it reads a touched expose. A derive's expression, a ``when`` and a
    summary's filter are refused whenever they do not parse; a ``check`` that does not parse is
    refused when it holds an equality and names a column that moves (it may set a column equal
    to an expression, which is recomputed like a derive), and otherwise stays a rule the data
    check reports as not measured. Only the rule's id and expose are named, never its text."""
    moved: Set[Member] = {Member(t.expose, t.column) for t in targets.values()}
    for t in targets.values():
        moved.update(t.family.members)
    touched: Set[str] = {m.expose for m in moved}
    names = {m.column.lower() for m in moved}
    words = re.compile(r"[\w$]+", re.UNICODE)
    equality = re.compile(r"(?<![<>!=])=(?!=)")
    for expose_id, expose in doc.items():
        for j, raw in enumerate(_as_list(expose.contract.get("invariants"))):
            decl = _as_dict(raw)
            aggregate = _as_dict(decl.get("aggregate"))
            child = aggregate.get("from")
            if expose_id not in touched and not (isinstance(child, str) and child in touched):
                continue
            texts = [(decl.get(k), False) for k in ("expr", "when")]
            texts.append((aggregate.get("filter"), False))
            texts.append((decl.get("check"), True))
            for text, plain in texts:
                if not isinstance(text, str):
                    continue
                try:
                    fs.parse(text)
                except fs.FluidSqlError:
                    if plain and not (
                        equality.search(text)
                        and any(w.lower() in names for w in words.findall(text))
                    ):
                        continue
                    raise DistortionRefused(
                        f"invariant {decl.get('id') or f'invariants_{j}'} of {expose_id} is not "
                        "FLUID SQL/1, so the distortion cannot tell which columns it reads; "
                        "correct the rule or remove it"
                    ) from None


def _reads(doc: Mapping[str, Any], expose_id: str, text: Any) -> List[Tuple[Optional[str], Member]]:
    if not isinstance(text, str):
        return []
    try:
        tree = fs.parse(text)
    except fs.FluidSqlError:
        return []
    return _node_reads(doc, expose_id, tree)


def _node_reads(
    doc: Mapping[str, Any], expose_id: str, tree: n.Node
) -> List[Tuple[Optional[str], Member]]:
    expose = doc[expose_id]
    found: List[Tuple[Optional[str], Member]] = []
    for node in n.walk(tree):
        if not isinstance(node, n.Column):
            continue
        if node.relationship is None:
            found.append((None, Member(expose_id, fs_nfc(node.name))))
        else:
            rel = expose.relationships.get(fs_nfc(node.relationship))
            if rel is not None:
                found.append((node.relationship, Member(rel.to, fs_nfc(node.name))))
    return found


def _equality_target(
    doc: Mapping[str, Any],
    expose_id: str,
    decl: Mapping[str, Any],
    targets: Mapping[Tuple[str, str], _Target],
) -> Optional[Tuple[str, n.Node]]:
    """``(column, expression)`` of a ``check`` of the form ``column = expression``, or ``None``.

    The column is one the expose declares, carries no rule of its own and is not read by the
    expression; when both sides are columns the left one is the target."""
    text = decl.get("check")
    if not isinstance(text, str):
        return None
    try:
        tree = fs.parse(text)
    except fs.FluidSqlError:
        return None
    if not isinstance(tree, n.Compare) or tree.op != "=":
        return None
    for side, other in ((tree.left, tree.right), (tree.right, tree.left)):
        if not isinstance(side, n.Column) or side.relationship is not None:
            continue
        name = fs_nfc(side.name)
        if name not in doc[expose_id].columns or (expose_id, name) in targets:
            continue
        if any(
            isinstance(x, n.Column) and x.relationship is None and fs_nfc(x.name) == name
            for x in n.walk(other)
        ):
            continue
        return name, other
    return None


def _invariants(doc: Mapping[str, Any], targets: Mapping[Tuple[str, str], _Target]) -> List[_Inv]:
    """The recomputable invariants of *doc*: each ``derive`` with an ``expr`` or an ``aggregate``,
    and each ``check`` that is an equality on a target."""
    invs: List[_Inv] = []
    for expose_id, expose in doc.items():
        for j, raw in enumerate(_as_list(expose.contract.get("invariants"))):
            decl = _as_dict(raw)
            when = decl.get("when") if isinstance(decl.get("when"), str) else None
            if not isinstance(decl.get("derive"), str):
                found = _equality_target(doc, expose_id, decl, targets)
                if found is None:
                    continue
                name, tree = found
                item = _Inv(
                    expose=expose_id,
                    id=str(decl.get("id") or f"invariants_{j}"),
                    target=name,
                    when=when,
                    expr=None,
                    aggregate=None,
                    expr_node=tree,
                    index=j,
                    from_check=True,
                )
                item.reads = _reads(doc, expose_id, item.when) + _node_reads(doc, expose_id, tree)
                invs.append(item)
                continue
            expr, agg = decl.get("expr"), decl.get("aggregate")
            if not isinstance(expr, str) and not isinstance(agg, Mapping):
                continue
            item = _Inv(
                expose=expose_id,
                id=str(decl.get("id") or f"invariants_{j}"),
                target=fs_nfc(decl["derive"]),
                when=when,
                expr=expr if isinstance(expr, str) else None,
                aggregate=agg if isinstance(agg, Mapping) else None,
                index=j,
            )
            item.reads = _reads(doc, expose_id, item.when)
            if item.expr is not None:
                item.reads += _reads(doc, expose_id, item.expr)
            elif item.aggregate is not None:
                child = item.aggregate.get("from")
                if isinstance(child, str) and child in doc:
                    if isinstance(item.aggregate.get("column"), str):
                        item.reads.append(
                            ("<child>", Member(child, fs_nfc(item.aggregate["column"])))
                        )
                    item.reads += [
                        ("<child>", m) for _r, m in _reads(doc, child, item.aggregate.get("filter"))
                    ]
            invs.append(item)
    return invs


def _recomputed(
    invs: Sequence[_Inv], touched: Set[Member]
) -> Tuple[Dict[Tuple[str, str], List[_Inv]], Set[Tuple[str, str]]]:
    """The invariants by ``(expose, target)``, and the targets that follow from *touched*.

    A target follows when it is touched itself or an invariant of it reads one that is, to a
    fixpoint. *touched* grows by what follows.
    """
    picked: Dict[Tuple[str, str], List[_Inv]] = {}
    for inv in invs:
        picked.setdefault((inv.expose, inv.target), []).append(inv)
    recomputed: Set[Tuple[str, str]] = set()
    changed = True
    while changed:
        changed = False
        for key, group in picked.items():
            if key in recomputed:
                continue
            if Member(*key) in touched or any(m in touched for inv in group for _r, m in inv.reads):
                recomputed.add(key)
                touched.add(Member(*key))
                changed = True
    return picked, recomputed


def derived_from(
    contract: Mapping[str, Any], columns: Iterable[Tuple[str, str]]
) -> Set[Tuple[str, str]]:
    """The ``(expose, column)`` the contract derives, to a fixpoint, from any of *columns*.

    The reading the distortion plan recomputes derived columns by, applied to the columns given
    in place of the masking rules' targets: a ``derive`` whose expression, condition or summarised
    column reads one of them, and each column derived from those. A ``check`` is not read.
    Raises :class:`DistortionRefused` when the contract's model cannot be built, so a caller that
    holds a release to the answer never takes an empty set for "nothing is derived".
    """
    from fluid_build.data_rules import _model

    try:
        doc = {e.expose_id: e for e in _model.build(contract) if e.expose_id}
    except (ValueError, KeyError, TypeError):
        raise DistortionRefused(
            "the contract's model cannot be built, so the columns it derives cannot be read"
        ) from None
    start = {Member(table, fs_nfc(name)) for table, name in columns}
    _picked, recomputed = _recomputed(_invariants(doc, {}), set(start))
    return {key for key in recomputed if Member(*key) not in start}


def _recomputation(
    doc: Mapping[str, Any], targets: Mapping[Tuple[str, str], _Target]
) -> Tuple[Dict[str, List[_Entry]], List[str], Set[Tuple[str, int]]]:
    """The derived columns and summaries the distortion forces, by expose and in the order
    they are recomputed, the order of exposes (children before parents), and the equality
    checks (by expose and position) that are recomputed like a derive."""
    invs = _invariants(doc, targets)
    touched: Set[Member] = {Member(t.expose, t.column) for t in targets.values()}
    picked, recomputed = _recomputed(invs, touched)
    for inv in invs:
        if (inv.expose, inv.target) not in recomputed:
            continue
        if any(rel is not None and rel != "<child>" for rel, _ in inv.reads):
            raise DistortionRefused(
                f"invariant {inv.id} of {inv.expose} derives {inv.target} from a column read "
                "through a link, and a distorted column feeds it: recomputing it would need "
                "the linked rows, which this version does not read"
            )
        expose = doc[inv.expose]
        try:
            if inv.when is not None:
                inv.when_node = fs.parse(inv.when)
                fs.check(inv.when_node, expose.model, fs.PREDICATE)
            if inv.expr is not None:
                inv.expr_node = fs.parse(inv.expr)
            if inv.expr_node is not None:
                fs.check(inv.expr_node, expose.model, fs.VALUE)
        except fs.FluidSqlError:
            raise DistortionRefused(
                f"invariant {inv.id} of {inv.expose} is not FLUID SQL/1, so its derived "
                "column cannot be recomputed"
            ) from None
        if inv.aggregate is not None:
            _check_summary(doc, inv)

    labels = _labels(targets, doc)
    entries: Dict[str, List[_Entry]] = {}
    for key in recomputed:
        group = picked[key]
        if len({inv.aggregate is None for inv in group}) > 1:
            raise DistortionRefused(
                f"{key[0]}.{key[1]} is derived by an expression and by a summary: one form only"
            )
        label = _label_for(key, group, labels)
        entry = _Entry(key[0], key[1], group, label)
        entries.setdefault(key[0], []).append(entry)
    _levels_of(entries)
    converted = {
        (i.expose, i.index) for i in invs if i.from_check and (i.expose, i.target) in recomputed
    }
    return entries, _expose_order(doc, entries), converted


def _check_summary(doc: Mapping[str, Any], inv: _Inv) -> None:
    agg = inv.aggregate or {}
    child = agg.get("from")
    where = f"invariant {inv.id} of {inv.expose}"
    if not isinstance(child, str) or child not in doc or child == inv.expose:
        raise DistortionRefused(
            f"{where} summarises rows of no other expose, so it is not recomputed"
        )
    rel = doc[child].relationships.get(fs_nfc(str(agg.get("via"))))
    if rel is None or rel.to != inv.expose or not rel.from_columns:
        raise DistortionRefused(f"{where} names no relationship from {child} to {inv.expose}")
    if agg.get("function") not in ("count", "sum", "min", "max"):
        raise DistortionRefused(f"{where} uses a summary function this version does not recompute")
    if isinstance(agg.get("filter"), str):
        try:
            node = fs.parse(agg["filter"])
            checked = fs.check(node, doc[child].model, fs.PREDICATE)
        except fs.FluidSqlError:
            raise DistortionRefused(f"{where} has a filter that is not FLUID SQL/1") from None
        if any(r is not None for r, _ in checked.reads):
            raise DistortionRefused(f"{where} has a filter that reads through a link")


def _labels(
    targets: Mapping[Tuple[str, str], _Target], doc: Mapping[str, Any]
) -> Dict[Member, str]:
    out: Dict[Member, str] = {}
    for t in targets.values():
        for member in t.family.members:
            out.setdefault(member, t.family.label)
        out[Member(t.expose, t.column)] = t.family.label
    return out


def _label_for(key: Tuple[str, str], group: List[_Inv], labels: Mapping[Member, str]) -> str:
    own = labels.get(Member(*key))
    if own:
        return own
    for inv in group:
        for _r, member in inv.reads:
            if member in labels:
                return labels[member]
    return f"{key[0]}.{key[1]}"


def _levels_of(entries: Dict[str, List[_Entry]]) -> None:
    """Order each expose's entries so one that reads another's target comes after it."""
    for expose_id, group in entries.items():
        by_target = {e.target: e for e in group}
        for entry in group:
            reads = [m for inv in entry.invs for r, m in inv.reads if r is None]
            entry.deps = {
                m.column for m in reads if m.expose == expose_id and m.column in by_target
            } - {entry.target}
        done: Set[str] = set()
        level = 0
        pending = list(group)
        while pending:
            ready = [e for e in pending if e.deps <= done]
            if not ready:
                raise DistortionRefused(
                    f"the derived columns of {expose_id} "
                    f"({', '.join(sorted(e.target for e in pending))}) read each other in a cycle"
                )
            for e in ready:
                e.level = level
            done |= {e.target for e in ready}
            pending = [e for e in pending if e not in ready]
            level += 1


def _expose_order(doc: Mapping[str, Any], entries: Mapping[str, List[_Entry]]) -> List[str]:
    """Exposes with a child's before its parent's (a summary reads the child's distorted rows)."""
    after: Dict[str, Set[str]] = {e: set() for e in doc}
    for expose_id, group in entries.items():
        for entry in group:
            for inv in entry.invs:
                if inv.aggregate is not None:
                    after[expose_id].add(str(inv.aggregate.get("from")))
    order: List[str] = []
    placed: Set[str] = set()
    pending = list(doc)
    while pending:
        ready = [e for e in pending if after[e] <= placed]
        if not ready:
            raise DistortionRefused(
                f"the summaries of {', '.join(sorted(pending))} read each other's rows in a cycle"
            )
        order += ready
        placed |= set(ready)
        pending = [e for e in pending if e not in ready]
    return order


def _declares_distortion(contract: Mapping[str, Any], expose_id: str) -> bool:
    for expose in _as_list(contract.get("exposes")):
        if isinstance(expose, Mapping) and str(expose.get("exposeId")) == expose_id:
            refuse_unread(expose)
            masking = _as_dict(_as_dict(expose.get("policy")).get("privacy")).get("masking")
            return any(
                isinstance(r, Mapping) and r.get("strategy") in _DISTORTION_NAMES
                for r in _as_list(masking)
            )
    return False


_DISTORTION_NAMES = (SCALE, SHIFT, PERMUTE)


def _requests(
    contract: Mapping[str, Any], doc: Mapping[str, Any], landed: Optional[str]
) -> Tuple[List[Request], Dict[Tuple[str, str], Any]]:
    """Every column a distortion rule names, and the dates the shifts carry with them.

    When any date or timestamp column of an expose is shifted, every one of the expose is,
    by the same keyed offset, so no date order inside it can break. Landing reads the rules of
    other exposes leniently: a rule that does not parse there is that expose's to refuse."""
    from fluid_build.build_runners._masking import MaskingPolicyError, masking_rules

    requests: List[Request] = []
    rules: Dict[Tuple[str, str], Any] = {}
    for expose_id, expose in doc.items():
        try:
            found = masking_rules(expose.raw, allow_unsupported=True)
        except MaskingPolicyError:
            if landed is None or expose_id == landed:
                raise
            continue
        for rule in found:
            if rule.distorting:
                requests.append(Request(expose_id, rule.column, rule.strategy, rule.family))
                rules[(expose_id, rule.column)] = rule
    shifted: Dict[str, List[Request]] = {}
    for req in requests:
        if req.kind == SHIFT:
            shifted.setdefault(req.expose, []).append(req)
    for expose_id, own in shifted.items():
        have = {fs_nfc(r.column) for r in own}
        first = rules[(own[0].expose, own[0].column)]
        for column in temporal_columns(contract, expose_id):
            if column not in have:
                requests.append(Request(expose_id, column, SHIFT, None, implied=True))
                rules[(expose_id, column)] = first
    return requests, rules


#: A float type by the width it stores: FLOAT is 32 bits and DOUBLE 64, so a copy declared with
#: one and a copy declared with the other round the same factor to different values.
_FLOAT_WIDTH = {
    "float": "float32",
    "float4": "float32",
    "float32": "float32",
    "real": "float32",
    "double": "float64",
    "double precision": "float64",
    "float8": "float64",
    "float64": "float64",
}


#: The most mantissa bits of ``FLOAT(p)`` that the engine stores as a 32-bit float.
_FLOAT_SINGLE_PRECISION = 24


def _declared_type(fc: Any, member: Member) -> Optional[Tuple[str, Optional[int], Optional[str]]]:
    """The declared type of a column as ``(type class, scale, float width)``: what decides how
    a scaled value rounds, so DECIMAL(10, 2) and DECIMAL(12,2) are one type, DECIMAL(12,4) is
    another, and FLOAT and DOUBLE are two. ``FLOAT(p)`` is 32 bits up to p = 24 and 64 above, so
    FLOAT(53) and DOUBLE are one type (the width is ``None`` for a type that is no float)."""
    from fluid_build.util.column_type import param_number, split_type_params

    expose = fc.exposes.get(member.expose)
    entry = expose.columns.get(member.column) if expose is not None else None
    declared = entry[1].get("type") if entry is not None else None
    parsed = fs.column_type(declared)
    if parsed is None or not isinstance(declared, str):
        return None
    width = None
    if parsed.is_float:
        base, params = split_type_params(" ".join(declared.strip().lower().split()))
        width = _FLOAT_WIDTH.get(base, base)
        if base == "float" and params is not None and params.strip().isdecimal():
            # FLOAT(p) is 32 bits up to p = 24 and 64 above, as the SQL standard and DuckDB read it.
            width = (
                "float64" if param_number(params.strip()) > _FLOAT_SINGLE_PRECISION else "float32"
            )
    return parsed.type.kind, parsed.type.scale, width


_KIND_OF_CLASS = {NUMBERS: SCALE, TEMPORAL: SHIFT, CATEGORIES: PERMUTE}
_SCALE_SAFE_OPS = ("<=", ">=", "=")


def _provably_kept(
    tree: n.Node,
    base: str,
    fc: Any,
    family: Mapping[Member, str],
    recomputed: Set[Member],
    kinds: Mapping[Member, str],
    negated: bool = False,
) -> bool:
    """Whether a rule that reads several exposes holds on distorted values whenever it held
    on the originals: a combination (and, or, not) of comparisons that each set a bare column
    against a bare column, the two distorted in one family or neither touched at all.

    A scaled pair is rounded to the column's scale, so only ``<=``, ``>=`` and ``=`` hold, not
    under a NOT, and only between columns declared with one type. Shifted dates move by whole
    days, so every comparison and a NOT hold."""
    if isinstance(tree, (n.And, n.Or)):
        return all(
            _provably_kept(side, base, fc, family, recomputed, kinds, negated)
            for side in (tree.left, tree.right)
        )
    if isinstance(tree, n.Not):
        return _provably_kept(tree.operand, base, fc, family, recomputed, kinds, True)
    if not isinstance(tree, n.Compare):
        return False
    sides = (tree.left, tree.right)
    if not all(isinstance(side, n.Column) for side in sides):
        return False
    members = [fc.resolve(base, side.relationship, side.name) for side in sides]
    if any(m is None for m in members):
        return False
    keys = [family.get(m) for m in members]
    if keys[0] is None and keys[1] is None:
        return not any(m in recomputed for m in members)
    if keys[0] is None or keys[0] != keys[1]:
        return False
    if kinds.get(members[0]) != SCALE:
        return True
    if negated or tree.op not in _SCALE_SAFE_OPS:
        return False
    types = [_declared_type(fc, m) for m in members]
    return types[0] is not None and types[0] == types[1]


_ORDER_OPS = ("<", "<=", ">", ">=")


def _fields(doc: Any, expose_id: str, decl: Mapping[str, Any]) -> List[Tuple[str, n.Node, str]]:
    """``(field, tree, exposeId its columns belong to)`` of what an invariant reads: its
    ``check``, ``expr``, ``when`` and a summary's ``filter``.

    An ``expr``, ``when`` or ``filter`` that does not parse is refused: its reads cannot be
    known, so it might read a moved column (also through a relationship) and skipping it would
    fail open. A ``check`` that does not parse is left out: it sets no value, the data check
    reports it as not measured, and one that may set a moved column equal to an expression is
    refused earlier by :func:`_refuse_unparsed_rules`."""
    out: List[Tuple[str, n.Node, str]] = []
    for name in ("check", "expr", "when"):
        text = decl.get(name)
        if isinstance(text, str):
            try:
                out.append((name, fs.parse(text), expose_id))
            except fs.FluidSqlError:
                if name == "check":
                    continue
                _refuse_unparsed(decl, expose_id)
    aggregate = _as_dict(decl.get("aggregate"))
    child = aggregate.get("from")
    if isinstance(aggregate.get("filter"), str) and isinstance(child, str) and child in doc.exposes:
        try:
            out.append(("filter", fs.parse(aggregate["filter"]), child))
        except fs.FluidSqlError:
            _refuse_unparsed(decl, expose_id)
    return out


def _refuse_unparsed(decl: Mapping[str, Any], expose_id: str) -> NoReturn:
    """Refuse a rule whose reads cannot be known; name its id and expose, never its text."""
    raise DistortionRefused(
        f"invariant {decl.get('id') or 'without an id'} of {expose_id} is not FLUID SQL/1, so "
        "the distortion cannot tell which columns it reads; correct the rule or remove it"
    ) from None


def _check_permute_use(
    contract: Mapping[str, Any], doc: Mapping[str, Any], targets: Mapping[Tuple[str, str], _Target]
) -> None:
    """Refuse a permuted column a rule compares by order or with a text literal: the
    relabelling does not keep either."""
    from ._families import _Contract

    permuted = {Member(t.expose, t.column) for t in targets.values() if t.kind == PERMUTE}
    if not permuted:
        return
    fc = _Contract(contract)

    def touches(base: str, tree: n.Node) -> List[str]:
        found = []
        for node in n.walk(tree):
            if isinstance(node, n.Column):
                member = fc.resolve(base, node.relationship, node.name)
                if member in permuted:
                    found.append(member.label)
        return found

    for expose_id, expose in fc.exposes.items():
        for j, raw in enumerate(_as_list(expose.contract.get("invariants"))):
            decl = _as_dict(raw)
            invariant = str(decl.get("id") or f"invariants_{j}")
            for _field, tree, base in _fields(fc, expose_id, decl):
                for node in n.walk(tree):
                    why = None
                    if isinstance(node, n.Compare):
                        hit = touches(base, node)
                        has_text = any(isinstance(x, n.String) for x in n.walk(node))
                        if hit and node.op in _ORDER_OPS:
                            why = f"compares {hit[0]} by order"
                        elif hit and has_text:
                            why = f"compares {hit[0]} with a text literal"
                    elif isinstance(node, n.In):
                        hit = touches(base, node.left)
                        if hit and any(isinstance(x, n.String) for x in node.items):
                            why = f"compares {hit[0]} with text literals"
                    elif isinstance(node, n.Between):
                        hit = touches(base, node)
                        if hit:
                            why = f"compares {hit[0]} by order"
                    if why:
                        raise DistortionRefused(
                            f"invariant {invariant} of {expose_id} {why}, and permute relabels "
                            "the levels, so it does not keep that rule: leave the column out of "
                            "the masking rules, or write the rule without an order or a literal"
                        )


def _check_related(
    contract: Mapping[str, Any],
    doc: Mapping[str, Any],
    targets: Mapping[Tuple[str, str], _Target],
    entries: Mapping[str, List[_Entry]],
    converted: Set[Tuple[str, int]],
) -> None:
    """Refuse, before any write, a ``check`` (or a ``when`` or a summary ``filter``) that
    relates a distorted column to a column of its class that is neither distorted nor
    recomputed: the rule would break, or hold exactly and show the parameter as a ratio. A
    column recomputed from a distorted input has moved, so it counts as distorted here.

    A ``derive`` and an equality ``check`` are recomputed from the distorted inputs, so they
    are not covered."""
    from ._families import _Contract

    fc = _Contract(contract)
    distorted = {Member(t.expose, t.column): t for t in targets.values()}
    recomputed = {Member(e.expose, e.target) for group in entries.values() for e in group}
    for expose_id, expose in fc.exposes.items():
        for j, raw in enumerate(_as_list(expose.contract.get("invariants"))):
            decl = _as_dict(raw)
            invariant = str(decl.get("id") or f"invariants_{j}")
            for field_name, tree, base in _fields(fc, expose_id, decl):
                if field_name == "expr" or (field_name == "check" and (expose_id, j) in converted):
                    continue
                groups: Dict[str, Set[Member]] = {}
                for node in n.walk(tree):
                    if isinstance(node, n.Column):
                        member = fc.resolve(base, node.relationship, node.name)
                        if member is not None and member in fc.classes:
                            groups.setdefault(fc.classes[member], set()).add(member)
                for members in groups.values():
                    bad = sorted(m for m in members if m in distorted or m in recomputed)
                    loose = sorted(m for m in members if m not in distorted and m not in recomputed)
                    if bad and loose:
                        kind = next(
                            (distorted[m].kind for m in bad if m in distorted),
                            _KIND_OF_CLASS.get(fc.classes[bad[0]], SCALE),
                        )
                        raise DistortionRefused(
                            f"invariant {invariant} of {expose_id} relates "
                            f"{', '.join(m.label for m in bad)} (distorted) to "
                            f"{', '.join(m.label for m in loose)}, which is neither distorted "
                            "nor recomputed: the rule would break, or hold exactly and show the "
                            f"parameter. Give {', '.join(m.label for m in loose)} a {kind} rule "
                            "(or the same params.family), or write the rule as "
                            "column = expression so it is recomputed"
                        )


def _check_copies(
    contract: Mapping[str, Any],
    targets: Mapping[Tuple[str, str], _Target],
    entries: Mapping[str, List[_Entry]],
) -> None:
    """Refuse, before any write, a copy of one fact whose two sides do not move together: a
    relationship's key pair, shared column, ``asOf`` column or window end, or a shared attribute,
    where one side is distorted and the other is neither distorted nor recomputed, or holds
    another kind of value. The copy would then differ from its original by the parameter."""
    from ._families import _Contract

    fc = _Contract(contract)
    classes = fc.classes
    distorted = {Member(t.expose, t.column): t for t in targets.values()}
    recomputed = {Member(e.expose, e.target) for group in entries.values() for e in group}
    for members, why in copy_ties(contract):
        bad = sorted(m for m in members if m in distorted)
        if bad and len({classes.get(m) for m in members}) > 1:
            other = sorted(m for m in members if classes.get(m) != classes.get(bad[0]))
            raise DistortionRefused(
                f"{why} ties {', '.join(m.label for m in bad)} (distorted) to "
                f"{', '.join(m.label for m in other)}, which holds another kind of value: a "
                "distortion keeps the kind of a value, so the copy could not match its original. "
                "Declare the columns with one kind, or leave them out of the masking rules"
            )
        loose = sorted(m for m in members if m not in distorted and m not in recomputed)
        if bad and loose:
            kind = distorted[bad[0]].kind
            names = ", ".join(m.label for m in loose)
            raise DistortionRefused(
                f"{why} ties {', '.join(m.label for m in bad)} (distorted) to {names}, which is "
                "neither distorted nor recomputed: the copy would no longer match its original, "
                f"and their difference would show the parameter. Give {names} a {kind} rule "
                "(or the same params.family)"
            )
        scaled = sorted(m for m in members if m in distorted and distorted[m].kind == SCALE)
        if len({_declared_type(fc, m) for m in scaled}) > 1:
            raise DistortionRefused(
                f"{why} ties {', '.join(m.label for m in scaled)}, scaled copies of one fact "
                "declared with different types: each rounds at its own scale, so the copies "
                "would no longer match. Declare them with one declared type"
            )


_ENGINE_PHRASES = (
    "the distorted value does not fit the column's type",
    "the shifted date is out of range",
    "a value is not one of the declared levels",
    "a contributor has no scale factor",
)


def safe_message(exc: BaseException) -> str:
    """A message for a failure while a distortion plan was active, with no value in it.

    The engine repeats the operands of a failing statement, and those are distorted values.
    A refusal of this package or of the masking module is already value-free and is kept;
    an engine error keeps only the column and the reason when it is one of this module's own
    ``error()`` texts, and else its class name."""
    if type(exc).__module__.split(".")[0] == "fluid_build":
        return str(exc)
    text = str(exc)
    for phrase in _ENGINE_PHRASES:
        at = text.find(f": {phrase}")
        if at >= 0:
            head = text[:at].splitlines()[-1] if text[:at].strip() else ""
            where = head.rsplit("Error: ", 1)[-1].strip()
            return f"{where}: {phrase}"
    return f"{type(exc).__name__}: the engine refused a distorted value (no value is shown)"


def _finite(value: Any) -> Decimal:
    """``value`` as a decimal; ``ValueError`` for NaN or infinity, which no band compares."""
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("a figure or a band bound that is not a finite number")
    return number


def band_holds(band: Any, value: Any) -> bool:
    """Whether a measured figure is within a rule's band (``Rule.band``)."""
    figure = _finite(value if value is not None else 0)
    op, bound = band.operator, band.value
    if op == "mustBeBetween":
        low, high = (_finite(b) for b in bound)
        return low <= figure <= high
    limit = _finite(bound)
    return {
        "mustBe": figure == limit,
        "mustBeLessThan": figure < limit,
        "mustBeLessOrEqualTo": figure <= limit,
        "mustBeGreaterThan": figure > limit,
        "mustBeGreaterOrEqualTo": figure >= limit,
    }[op]


def measure_rule(con: Any, rule: Any, table: Callable[[str], str]) -> Optional[bool]:
    """Whether the compiled rule's band holds on the relations ``table`` names, or ``None``
    when it could not be measured. The engine's message is dropped: it can hold a value."""
    try:
        row = first_row(con.execute(rule.measure(table)))
    except Exception:  # noqa: BLE001 - named by the rule's id only
        return None
    if rule.band is None:
        return None
    try:
        return band_holds(rule.band, row[0] if row else 0)
    except (ArithmeticError, ValueError, TypeError):
        # NaN and infinity are no measure and no bound: the comparison has no answer.
        return None


__all__ = [
    "DERIVED",
    "DERIVED_WHEN",
    "MAX_SCALE_PRECISION",
    "DistortionPlan",
    "declared_levels",
    "DistortionRefused",
    "band_holds",
    "measure_rule",
    "safe_message",
]
