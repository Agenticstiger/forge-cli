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
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from fluid_build import fluid_sql as fs
from fluid_build.fluid_sql import _nodes as n

from . import _draws
from ._families import (
    PERMUTE,
    SCALE,
    SHIFT,
    Family,
    Member,
    Request,
    fs_nfc,
    resolve,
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
_TEMPORAL_TYPES = ("DATE", "TIMESTAMP", "TIMESTAMP WITH TIME ZONE")
_WIDE_DECLARED = ("hugeint", "uhugeint", "int128", "uint128")

DERIVED = "derived"
#: One counter for the process, so two plans on one connection never share a table name.
_TABLE_NUMBERS = itertools.count(1)


class DistortionRefused(DistortionError):
    """A distortion the records or the contract cannot take; the message says why."""

    code = "distortion_refused"


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _lit(text: str) -> str:
    """A string literal for text of the contract (a placeholder, an error message)."""
    return "'" + text.replace("'", "''") + "'"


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


@dataclass
class _Entry:
    expose: str
    target: str
    invs: List[_Inv]
    label: str
    deps: Set[str] = field(default_factory=set)
    level: int = 0

    @property
    def is_summary(self) -> bool:
        return self.invs[0].aggregate is not None


def _describe_types(con: Any, sql: str) -> Dict[str, Tuple[str, str]]:
    """``{lower-cased name: (actual name, DuckDB type)}`` of a select."""
    rows = con.execute(f"DESCRIBE {sql}").fetchall()
    return {str(r[0]).lower(): (str(r[0]), str(r[1]).upper()) for r in rows}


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

    # -- building ------------------------------------------------------------------------

    @classmethod
    def build(
        cls,
        contract: Mapping[str, Any],
        *,
        landed: Optional[str] = None,
        environ: Optional[Mapping[str, str]] = None,
        keyring_get: Optional[Callable[[str], Optional[str]]] = None,
    ) -> Optional["DistortionPlan"]:
        """The plan of ``contract``, or ``None`` when no expose declares a distortion rule.

        ``landed`` names the one expose a landing writes: the plan then refuses what that
        cannot keep (a summary over a distorted column, a per-contributor factor shared with
        another expose). Raises :class:`DistortionError` for a rule that cannot be applied.
        """
        from fluid_build.build_runners._masking import masking_rules
        from fluid_build.data_rules import _model

        doc = {e.expose_id: e for e in _model.build(contract) if e.expose_id}
        requests: List[Request] = []
        rules: Dict[Tuple[str, str], Any] = {}
        for expose_id, expose in doc.items():
            for rule in masking_rules(expose.raw, allow_unsupported=True):
                if not rule.distorting:
                    continue
                requests.append(Request(expose_id, rule.column, rule.strategy, rule.family))
                rules[(expose_id, rule.column)] = rule
        if not requests:
            return None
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
        for t in targets.values():
            if t.band is not None:
                bands.setdefault(t.family.key, {}).setdefault(t.band, []).append(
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
        keys: Dict[SecretSource, DistortionKey] = {}
        for t in targets.values():
            if t.secret not in keys:
                keys[t.secret] = read_key(t.secret, environ=environ, keyring_get=keyring_get)

        contributors = _contributors(doc)
        entries, order = _recomputation(doc, targets)
        plan = cls(contract, targets, keys, entries, contributors, order)
        plan._check_contributors()
        if landed is not None:
            plan._check_landing(landed)
        return plan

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
            out[entry.target] = (DERIVED, entry.label)
        return out

    def records(self, expose_id: str) -> List[Dict[str, str]]:
        return [
            {"column": f"{expose_id}.{column}", "kind": kind, "family": label}
            for column, (kind, label) in sorted(self.columns(expose_id).items())
        ]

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

    def _check_contributors(self) -> None:
        for family_key in {t.family.key for t in self.targets.values() if t.kind == SCALE}:
            touched = self._touched_by(family_key)
            with_key = {e for e in touched if self.contributors.get(e)}
            if with_key and with_key != touched:
                raise DistortionRefused(
                    f"scale family {self._label(family_key)} spans exposes with and without "
                    f"policy.privacy.contributorKey ({', '.join(sorted(touched - with_key))} "
                    "has none), so one factor rule cannot serve them: declare it on each or on none"
                )
            if len({len(self.contributors[e]) for e in with_key}) > 1:
                raise DistortionRefused(
                    f"scale family {self._label(family_key)} spans exposes whose "
                    "contributorKey lists differ in length"
                )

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
        for family_key in {t.family.key for t in self.targets.values() if t.kind == SCALE}:
            touched = self._touched_by(family_key)
            if any(self.contributors.get(e) for e in touched) and touched != {landed}:
                if landed in touched:
                    raise DistortionRefused(
                        f"scale family {self._label(family_key)} takes a factor per contributor "
                        f"and its columns live in {', '.join(sorted(touched))}; landing writes "
                        f"only {landed}, so the factors could not be kept equal across them. "
                        "Distort the records with fluid mask instead"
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
        contributor_joins: Dict[str, str] = {}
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
                value = self._shift_value(con, t, col, db_type, key, joins)
            else:
                value = self._permute_value(con, t, col, db_type, key)
            skip = [f"{col} IS NULL"]
            exempt = _untouched_sql(expose, t.column, col)
            if exempt:
                skip.append(exempt)
            replaced.append(
                f"CASE WHEN {' OR '.join(skip)} THEN {col} ELSE {value} END AS {_q(actual)}"
            )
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
        contributor_joins: Dict[str, str],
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
            return f"CAST(CAST({col} AS DOUBLE) * CAST({factor} AS DOUBLE) AS {db_type})"
        product = f"ROUND(CAST({col} AS DECIMAL(38, {places})) * {factor}, {places})"
        return self._fit(product, db_type, where)

    def _factor_sql(
        self,
        con: Any,
        t: _Target,
        key: DistortionKey,
        described: Mapping[str, Tuple[str, str]],
        base_sql: str,
        contributor_joins: Dict[str, str],
        joins: List[str],
    ) -> str:
        family = _draws.scale_factor(key, t.family.key, band=t.scale_band())
        table = self._table(con, "CREATE TEMP TABLE {name} (f DECIMAL(18, 9))", [[str(family)]])
        family_sql = f"(SELECT f FROM {_q(table)})"
        columns = self.contributors.get(t.expose)
        if not columns:
            return family_sql
        if t.family.key not in contributor_joins:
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
            keyed = [
                [
                    list(r),
                    str(
                        _draws.scale_factor(
                            key, t.family.key, contributor=tuple(r), band=t.scale_band()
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
            contributor_joins[t.family.key] = (
                f"coalesce({alias}.f, CASE WHEN {nulls} THEN {family_sql} "
                f"ELSE error({missing}) END)"
            )
        return contributor_joins[t.family.key]

    def _shift_value(
        self, con: Any, t: _Target, col: str, db_type: str, key: DistortionKey, joins: List[str]
    ) -> str:
        where = f"{t.expose}.{t.column}"
        if db_type not in _TEMPORAL_TYPES:
            raise DistortionRefused(
                f"{where}: shift takes a DATE, TIMESTAMP or TIMESTAMP WITH TIME ZONE; the "
                f"records hold it as {db_type}"
            )
        days = _draws.shift_days(key, t.family.key, band=t.shift_band())
        table = self._table(con, "CREATE TEMP TABLE {name} (d INTEGER)", [[days]])
        # A join, not a subquery: DuckDB's TRY refuses a scalar subquery.
        alias = f"__sh{len(joins) + 1}"
        joins.append(f"CROSS JOIN {_q(table)} AS {alias}")
        offset = f"{alias}.d"
        moved = f"{col} + {offset}" if db_type == "DATE" else f"{col} + to_days({offset})"
        message = _lit(f"{where}: the shifted date is out of range")
        return f"CAST(coalesce(TRY({moved}), error({message})) AS {db_type})"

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


def _untouched_sql(expose: Any, column: str, col_sql: str) -> str:
    """The condition under which a column's value stays as it is, besides NULL."""
    from fluid_build.data_rules._compile import placeholder_sql

    model_col = expose.model.columns.get(column)
    values = list(model_col.placeholder_values) if model_col is not None else []
    prefixes = list(model_col.placeholder_prefixes) if model_col is not None else []
    text = f"CAST({col_sql} AS VARCHAR)"
    parts: List[str] = []
    if values or prefixes:
        parts.append(placeholder_sql("duckdb", text, values, prefixes))
    window = expose.window
    if window is not None and window.open_end is not None and fs_nfc(window.end_column) == column:
        parts.append(f"{text} = {_lit(window.open_end)}")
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
    ``validationRules`` enum; ``()`` when it declares none. ``expose`` is a
    :class:`fluid_build.data_rules._model.Expose`."""
    from fluid_build.util.column_type import read_enum_list, split_type_params

    entry = expose.columns.get(fs_nfc(column_name))
    if entry is None:
        return ()
    base, params = split_type_params(" ".join(str(entry[1].get("type") or "").strip().split()))
    if base.lower() == "enum" and params is not None:
        levels = [fs_nfc(v) for v in read_enum_list(params)]
    else:
        levels = list(expose.model.columns[fs_nfc(column_name)].enum)
    return tuple(dict.fromkeys(levels))


def _levels(expose: Any, req: Request) -> Tuple[str, ...]:
    """The declared levels of a column ``permute`` relabels. Refuses a column with fewer
    than two."""
    levels = declared_levels(expose, req.column)
    if len(levels) < 2:
        raise DistortionRefused(
            f"{expose.expose_id}.{req.column} has no declared levels to permute: declare it "
            "enum('a', 'b', ...) or give it a validationRules enum with at least two levels"
        )
    return levels


def _contributors(doc: Mapping[str, Any]) -> Dict[str, Tuple[str, ...]]:
    out: Dict[str, Tuple[str, ...]] = {}
    for expose_id, expose in doc.items():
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


def _reads(doc: Mapping[str, Any], expose_id: str, text: Any) -> List[Tuple[Optional[str], Member]]:
    if not isinstance(text, str):
        return []
    try:
        tree = fs.parse(text)
    except fs.FluidSqlError:
        return []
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


def _recomputation(
    doc: Mapping[str, Any], targets: Mapping[Tuple[str, str], _Target]
) -> Tuple[Dict[str, List[_Entry]], List[str]]:
    """The derived columns and summaries the distortion forces, by expose and in the order
    they are recomputed, and the order of exposes (children before parents)."""
    invs: List[_Inv] = []
    for expose_id, expose in doc.items():
        for j, raw in enumerate(_as_list(expose.contract.get("invariants"))):
            decl = _as_dict(raw)
            if not isinstance(decl.get("derive"), str):
                continue
            expr, agg = decl.get("expr"), decl.get("aggregate")
            if not isinstance(expr, str) and not isinstance(agg, Mapping):
                continue
            item = _Inv(
                expose=expose_id,
                id=str(decl.get("id") or f"invariants_{j}"),
                target=fs_nfc(decl["derive"]),
                when=decl.get("when") if isinstance(decl.get("when"), str) else None,
                expr=expr if isinstance(expr, str) else None,
                aggregate=agg if isinstance(agg, Mapping) else None,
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

    touched: Set[Member] = {Member(t.expose, t.column) for t in targets.values()}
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
    return entries, _expose_order(doc, entries)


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


__all__ = [
    "DERIVED",
    "MAX_SCALE_PRECISION",
    "DistortionPlan",
    "declared_levels",
    "DistortionRefused",
]
