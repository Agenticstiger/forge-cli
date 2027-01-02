# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Compile a contract's rules about valid data into SQL counts (``RFC-data-rules.md``).

:func:`compile_rules` turns each declaration into one :class:`Rule`: the declared
invariants (a ``check``, a ``derive`` with ``expr`` or ``aggregate``, a ``dependency``,
counted once per direction with ``bothWays``), each column's identifier formats and
placeholders, each relationship's ``sharedColumns`` and each member of a
``sharedAttribute`` other than its owner, each dq rule of ``type: condition`` (a ``check``
with a share of satisfying rows, read as the equal band of violating percent), and the
conventions of a validity window over the expose's versions (RFC-versioned-relationships §1:
``validity.versions`` on every window, ``validity.chain`` and ``validity.openEnd`` as declared,
and one ``lifecycle.*`` rule per member of the natural entity's ``lifecycle``). A rule is one of:

- ``executable``: ``counts(table_sql)`` is one SQL query in the rule's dialect that
  returns two columns, ``covered`` and ``violating`` (§1.3, §1.5), and
  :meth:`Rule.measure` the query that returns the figure the band compares: violating
  rows, or violating rows times 100 divided by covered rows (0 when none is covered).
  An identifier format carries its anchored ``pattern`` (§3) instead;
- ``informational``: declared and not bounded (placeholders without an operator);
- ``unsupported``: ``reason`` says why no exact SQL exists (the validator refuses the
  declaration, the platform has no FLUID SQL/1 dialect, a link crosses platforms ...).
  A consumer reports it and never approximates it.

Every query is built from the parsed tree and the contract's names, quoted for the
dialect by :mod:`fluid_build.providers._sql_safety`; nothing is substituted into a
template. ``table_sql(exposeId)`` is the caller's: the ODCS exporter answers
``${table}`` for the rule's own expose and a quoted object name for the others.

**Links.** A path ``rel.col``, a shared column and each hop of a shared attribute's
route are a ``LEFT JOIN`` to the target's rows whose key occurs once (a window count
over the target's key), so a missing row and a key two target rows hold both read as
NULL, and a source row is never counted twice. Into a target that declares a validity
window (RFC-versioned-relationships §2), a link that reaches the entity joins one row
per entity: the distinct key and stable columns, an entity whose versions disagree on
them reading as NULL. A link with ``asOf`` joins the version valid on the row's date,
as MetricFlow joins a type II dimension (``start <= date AND (end IS NULL OR date <
end)``, ``<=`` under ``chain: dayBefore`` or ``none``, ``end = <openEnd>`` for an open-end
literal), and at most one: the version that starts last on or before the date, as an
as-of join (DuckDB's ``ASOF JOIN``) reads it, two versions starting together reaching
none. On versions that never overlap, as §1.1 requires, that is the version valid on it.
"""

from __future__ import annotations

import datetime
import functools
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from fluid_build import fluid_sql as fs
from fluid_build.fluid_sql import _nodes as n
from fluid_build.fluid_sql._types import (
    BOOL,
    DATE,
    NUMBER,
    ORDERABLE,
    STRING,
    TIMESTAMP,
    TIMESTAMPTZ,
)
from fluid_build.forge_datamodel.semantics_builder import nfc
from fluid_build.providers._sql_safety import validate_ident
from fluid_build.util.dq_rule_kind import is_condition

from . import _condition as cond
from . import _masks
from ._lint import OPERATORS, AttributeRoutes, Finding, _is_date_text, analyze
from ._model import Expose, as_dict, as_list, build

EXECUTABLE = "executable"
INFORMATIONAL = "informational"
UNSUPPORTED = "unsupported"

#: Why a rule has no SQL (``Rule.code``): the validator refuses the declaration, its binding has
#: no FLUID SQL/1 dialect, it is declared with no operator to bound it, or it is unsupported
#: for another reason (a link across platforms, an entry with no form, a malformed entry).
CODE_REFUSED = "refused-by-validator"
CODE_NO_DIALECT = "no-dialect"
CODE_INFORMATIONAL = "informational"
CODE_UNSUPPORTED = "unsupported"

TableSql = Callable[[str], str]

#: ODCS quality dimensions (Consumer impact matrix).
CONSISTENCY, CONFORMITY, COMPLETENESS = "consistency", "conformity", "completeness"


@dataclass(frozen=True)
class Band:
    """The expected number of violating rows (§1.4): one ODCS operator and its unit."""

    operator: str
    value: Any
    unit: str = "rows"
    #: A band that holds when no row is covered, whatever its bound (a dq condition's: nothing
    #: covered is nothing violated). Without it, the bound is compared with a share of 0.
    vacuous: bool = False

    def empty_measure(self) -> Decimal:
        """The percent a query reports when no row is covered: 0, or, for a vacuous band whose
        bound 0 does not meet, a number that does (a reader that only compares the measure with
        the bound then reaches the verdict the judge reaches)."""
        if not self.vacuous:
            return Decimal(0)
        try:
            bound = Decimal(repr(self.value))
        except (ArithmeticError, ValueError):
            return Decimal(0)
        meets = {
            "mustBeLessOrEqualTo": Decimal(0),
            "mustBeLessThan": Decimal(0) if bound > 0 else Decimal(-1),
            "mustBeGreaterOrEqualTo": bound,
            "mustBeGreaterThan": bound + 1,
            "mustBe": bound,
        }
        return meets.get(self.operator, Decimal(0))


NO_VIOLATION = Band("mustBe", 0, "rows")


@dataclass(frozen=True)
class Rule:
    """One compiled declaration. ``id`` is the invariant's own id, or one derived from
    the column or relationship it sits on; ``column`` is set for a column's own rule."""

    id: str
    kind: str
    expose: str
    path: Tuple[Any, ...]
    dimension: str
    description: str
    status: str
    reason: str = ""
    #: A stable short code for ``reason`` (the ``CODE_*`` constants); empty for a rule with SQL.
    code: str = ""
    severity: str = "error"
    band: Optional[Band] = NO_VIOLATION
    column: Optional[str] = None
    dialect: Optional[str] = None
    #: The other exposes the SQL reads (ODCS ``transformSourceObjects``, dbt ``ref()``s).
    reads: Tuple[str, ...] = ()
    #: An identifier format's anchored regex (placeholders accepted).
    pattern: Optional[str] = None
    counts: Optional[Callable[[TableSql], str]] = field(default=None, compare=False, repr=False)

    def measure(self, table_sql: TableSql) -> str:
        """The query whose one value the band compares (``covered``/``violating`` → a
        count of rows, or a percent of the covered rows)."""
        if self.counts is None or self.dialect is None:
            raise ValueError(f"rule {self.id} has no SQL: {self.reason or self.status}")
        q = lambda name: fs.sql_name(self.dialect, name)  # noqa: E731
        inner = f"({self.counts(table_sql)}) AS {q('fluid_counts')}"
        if self.band is not None and self.band.unit == "percent":
            # In the engine's double (PostgreSQL: unbounded NUMERIC): Trino divides two
            # decimals at the larger operand scale, so 100.0 * 1 / 3 would be 33.3 there.
            share = fs.exact_number_type(self.dialect, None)
            empty = fs.number_literal(self.dialect, format(self.band.empty_measure(), "f"))
            return (
                f"SELECT CASE WHEN {q('covered')} = 0 THEN {empty} "
                f"ELSE CAST({q('violating')} AS {share}) * 100 / {q('covered')} END FROM {inner}"
            )
        return f"SELECT {q('violating')} FROM {inner}"


# -- platforms ---------------------------------------------------------------------------

_AWS_QUERYABLE = frozenset({"athena_table", "glue_table", "iceberg"})


def platform_dialect(expose: Mapping[str, Any]) -> Tuple[Optional[str], str]:
    """The FLUID SQL/1 dialect an expose's ``binding`` is queried in, or ``(None, why)``."""
    binding = as_dict(expose.get("binding"))
    platform = str(binding.get("platform") or "").strip().lower()
    fmt = str(binding.get("format") or "").strip().lower()
    if platform == "local":
        return "duckdb", ""
    if platform in ("snowflake", "databricks"):
        return platform, ""
    if platform in ("postgres", "pgvector"):
        return "postgres", ""
    if platform == "gcp" and fmt in ("", "bigquery_table"):
        return "bigquery", ""
    if platform == "aws" and fmt in _AWS_QUERYABLE:
        return "athena", ""
    shown = f"{platform or 'no platform'}" + (f" ({fmt})" if fmt else "")
    return None, (
        f"its binding is {shown}, which forge writes no FLUID SQL/1 dialect for "
        f"(it writes {', '.join(fs.DIALECTS)})"
    )


# -- compile -----------------------------------------------------------------------------


def compile_rules(contract: Mapping[str, Any], dialect: Optional[str] = None) -> List[Rule]:
    """Every rule about valid data in ``contract``, in contract order.

    ``dialect`` renders every rule for one engine (a dbt adapter's); without it, each
    rule is rendered in its expose's platform dialect (:func:`platform_dialect`).
    Nothing below ``fluidVersion`` 0.7.7, where the fields do not exist. From 0.8 on the rules
    are read from Forge's extension, and the ``path`` of a rule is its place in ``contract``.

    Raises:
        ExtensionNotRead: the extension holds something that cannot be read, so the list of
            rules would not be whole.
    """
    from .._forge_extensions import for_engines, written_path
    from . import rules_apply

    if not rules_apply(contract):
        return []
    if dialect is not None and dialect not in fs.DIALECTS:
        raise ValueError(f"FLUID SQL/1 renders no SQL for dialect {dialect!r}")
    read = for_engines(contract)
    findings, routes = analyze(read)
    rules = _Compiler(read, findings, routes, dialect).run()
    if read is contract:  # a command has read the extensions already
        return rules
    from .. import _written_places

    return [
        replace(
            rule,
            path=written_path(read, rule.path),
            reason=_written_places.text(rule.reason, read),
        )
        for rule in rules
    ]


#: The SQL of each summary function (§1.2). A closed map: the contract's text never reaches SQL,
#: so a ``function`` the schema would refuse cannot carry SQL into an export that skipped
#: ``fluid validate``.
_SUMMARIES = {"count": "COUNT", "sum": "SUM", "min": "MIN", "max": "MAX"}


def _literal(value: Any) -> str:
    """A number from the contract as exact SQL text (never ``1e-07``, never ``NaN``)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Refused(f"{value!r} is not a number")
    if isinstance(value, int):
        return str(value)
    number = Decimal(repr(value))
    if not number.is_finite():
        raise _Refused(f"{value!r} is not a finite number")
    return format(number, "f")


#: An earlier derive's ``when`` that does not parse: the rows it covers are unknown.
_UNREADABLE = object()


class _Refused(Exception):
    """A declaration with no exact SQL: the message is the reason, ``code`` the stable kind."""

    def __init__(self, message: str = "", code: str = CODE_UNSUPPORTED) -> None:
        super().__init__(message)
        self.code = code


class _Compiler:
    def __init__(
        self,
        contract: Mapping[str, Any],
        findings: List[Finding],
        routes: Dict[str, AttributeRoutes],
        dialect: Optional[str],
    ) -> None:
        self.contract = contract
        self.errors = [f for f in findings if f.severity == "error"]
        self.routes = routes
        self.dialect = dialect
        self.exposes = build(contract)
        self.by_id = {e.expose_id: e for e in self.exposes if e.expose_id}
        self.rules: List[Rule] = []

    # -- shared helpers ------------------------------------------------------------------

    def refusal(self, path: Tuple[Any, ...]) -> Optional[str]:
        for finding in self.errors:
            if finding.path[: len(path)] == path:
                return f"the validator refuses it ({finding.display})"
        return None

    def dialect_of(self, expose: Expose) -> str:
        if self.dialect is not None:
            return self.dialect
        dialect, why = platform_dialect(expose.raw)
        if dialect is None:
            raise _Refused(why, CODE_NO_DIALECT)
        return dialect

    def same_dialect(self, dialect: str, other: Expose, how: str) -> None:
        if self.dialect is not None:
            return
        theirs, _ = platform_dialect(other.raw)
        if theirs != dialect:
            raise _Refused(
                f"it reads {other.label} {how}, which is queried in "
                f"{theirs or 'no dialect'}, not {dialect}: one query cannot read both"
            )

    def add(self, build: Callable[[], Rule], fallback: Dict[str, Any]) -> None:
        """Add the rule ``build`` makes, or an unsupported rule with the reason it fails."""
        refused = self.refusal(fallback["path"])
        code = CODE_REFUSED
        if refused is None:
            code = CODE_UNSUPPORTED
            try:
                self.rules.append(build())
                return
            except _Refused as why:
                refused, code = str(why), why.code
            except (fs.FluidSqlError, _masks.MaskError, ValueError) as why:
                refused = str(why) or type(why).__name__
            except (KeyError, TypeError, AttributeError, IndexError) as why:
                # A contract no one validated can hold any shape; the export must still finish.
                refused = (
                    f"the declaration is malformed ({type(why).__name__}: {why}); "
                    "run fluid validate on the contract"
                )
        self.rules.append(Rule(status=UNSUPPORTED, reason=refused, code=code, **fallback))

    def run(self) -> List[Rule]:
        for expose in self.exposes:
            self.invariants(expose)
            self.conditions(expose)
            self.columns(expose)
            self.shared_columns(expose)
            self.window_conventions(expose)
        self.shared_attributes()
        return self.rules

    # -- invariants ----------------------------------------------------------------------

    def invariants(self, expose: Expose) -> None:
        derives: Dict[str, List[Optional[n.Node]]] = {}  # earlier whens of each derived column
        for j, inv in enumerate(as_list(expose.contract.get("invariants"))):
            if not isinstance(inv, Mapping):
                continue
            inv_id = inv.get("id") if isinstance(inv.get("id"), str) else f"invariants_{j}"
            forms = [key for key in ("check", "derive", "dependency") if key in inv]
            kind = forms[0] if len(forms) == 1 else "invariant"
            if kind == "derive" and "aggregate" in inv:
                kind = "aggregate"
            path = ("exposes", expose.index, "contract", "invariants", j)
            severity = inv.get("severity") if isinstance(inv.get("severity"), str) else "error"
            band = _band(inv)
            fallback = dict(
                id=inv_id,
                kind=kind,
                expose=expose.expose_id,
                path=path,
                dimension=CONSISTENCY,
                description=_describe(inv),
                severity=severity,
                band=band,
            )
            earlier: List[Optional[n.Node]] = []
            if forms == ["derive"] and isinstance(inv.get("derive"), str):
                target = nfc(inv["derive"])
                earlier = list(derives.get(target, []))
                when: Any = None
                if "when" in inv:
                    parsed = _parse(inv["when"]) if isinstance(inv["when"], str) else None
                    when = _UNREADABLE if parsed is None else parsed
                derives.setdefault(target, []).append(when)
            if len(forms) != 1:
                self.rules.append(
                    Rule(
                        status=UNSUPPORTED,
                        reason="the entry has no form, or two (check, derive or dependency)",
                        code=CODE_UNSUPPORTED,
                        **fallback,
                    )
                )
                continue
            if kind == "dependency":
                dep = as_dict(inv.get("dependency"))
                self.add(lambda: self.dependency(expose, dep, fallback, False), fallback)
                if dep.get("bothWays") is True:
                    reverse = dict(
                        fallback,
                        id=f"{inv_id}-reverse",
                        description=fallback["description"] + " (the reverse direction)",
                    )
                    self.add(lambda: self.dependency(expose, dep, reverse, True), reverse)
                continue
            self.add(lambda: self.row_rule(expose, inv, kind, earlier, fallback), fallback)

    # -- dq rules of type condition -------------------------------------------------------

    def conditions(self, expose: Expose) -> None:
        """Each ``contract.dq.rules[]`` entry of type condition: a ``check`` every covered row
        satisfies, with a share of satisfying rows that must hold, compiled like an invariant
        check (RFC-data-rules.md 1.7). The typed dq engine does not read these entries."""
        rules = as_list(as_dict(expose.contract.get("dq")).get("rules"))
        for j, rule in enumerate(rules):
            if not is_condition(rule):
                continue
            rule_id = rule.get("id") if isinstance(rule.get("id"), str) else f"dq_rules_{j}"
            severity = rule.get("severity") if isinstance(rule.get("severity"), str) else "error"
            fallback = dict(
                id=rule_id,
                kind="condition",
                expose=expose.expose_id,
                path=("exposes", expose.index, "contract", "dq", "rules", j),
                dimension=CONSISTENCY,
                description=_describe_condition(rule),
                severity=severity,
                band=_condition_band(rule) or NO_VIOLATION,
            )
            self.add(lambda: self.condition(expose, rule, fallback), fallback)

    def condition(self, expose: Expose, rule: Mapping[str, Any], fallback: Dict[str, Any]) -> Rule:
        dialect = self.dialect_of(expose)
        if _condition_band(rule) is None:
            raise _Refused(
                f"its share ({cond.operator_of(rule)!r} {cond.threshold_of(rule)!r}) has no band: "
                "a threshold from 0 to 1 with at most 15 significant digits in the percentage of "
                f"violating rows it allows, and one of {', '.join(cond.OPERATORS)}"
            )
        if "check" not in rule:
            raise _Refused("a condition takes a check")
        if "group" in rule:
            return self.group_condition(expose, rule, dialect, fallback)
        query = _RowQuery(self, expose, dialect)
        own = query.checked(rule["when"], fs.PREDICATE) if "when" in rule else None
        covered = query.coverage(own, [])
        node, checked = query.checked(rule["check"], fs.PREDICATE)
        violated = f"(NOT {query.render(node, checked, predicate=True)})"
        return Rule(
            status=EXECUTABLE,
            dialect=dialect,
            reads=query.reads(),
            counts=query.counts(covered, violated),
            **fallback,
        )

    def group_condition(
        self, expose: Expose, rule: Mapping[str, Any], dialect: str, fallback: Dict[str, Any]
    ) -> Rule:
        """A condition over groups: the rows of the expose that belong to a group, each with its
        summaries as columns (one derived table), read by the usual counts query."""
        group = rule.get("group")
        if not isinstance(group, Mapping):
            raise _Refused("a group is an object with by and summaries")
        select, model = _group_select(dialect, expose, group)
        query = _RowQuery(self, expose, dialect)
        own = query.checked(rule["when"], fs.PREDICATE) if "when" in rule else None
        if own is not None:
            query.no_links(own[1], "when")
        covered = query.coverage(own, [])
        node, checked = query.checked(rule["check"], fs.PREDICATE, model)
        query.no_links(checked, "check")
        violated = f"(NOT {query.render(node, checked, predicate=True)})"
        q = _quoter(dialect)
        read = {name for found in (own and own[1], checked) if found for _, name in found.reads}
        columns = [c for c in expose.model.columns if c in read]

        def source(table_sql: TableSql) -> str:
            return f"({select(table_sql(expose.expose_id), columns)}) AS {q('t')}"

        return Rule(
            status=EXECUTABLE,
            dialect=dialect,
            reads=query.reads(),
            counts=query.counts(covered, violated, source),
            **fallback,
        )

    def row_rule(
        self,
        expose: Expose,
        inv: Mapping[str, Any],
        kind: str,
        earlier: List[Optional[n.Node]],
        fallback: Dict[str, Any],
    ) -> Rule:
        dialect = self.dialect_of(expose)
        query = _RowQuery(self, expose, dialect)
        own = query.checked(inv["when"], fs.PREDICATE) if "when" in inv else None
        covered = query.coverage(own, earlier)
        if kind == "check":
            node, checked = query.checked(inv["check"], fs.PREDICATE)
            violated = f"(NOT {query.render(node, checked, predicate=True)})"
        elif kind == "derive":
            target = nfc(inv.get("derive"))
            if not isinstance(inv.get("expr"), str):
                raise _Refused("a derive takes an expr or an aggregate")
            value = fs.parse(inv["expr"])
            node = n.DistinctFrom(n.Column(target), value, negated=True)
            checked = fs.check(node, expose.model, fs.PREDICATE)
            query.uses(checked)
            violated = f"(NOT {query.render(node, checked, predicate=True)})"
        else:
            violated = query.aggregate(nfc(inv.get("derive")), as_dict(inv.get("aggregate")))
        return Rule(
            status=EXECUTABLE,
            dialect=dialect,
            reads=query.reads(),
            counts=query.counts(covered, violated),
            **fallback,
        )

    def dependency(
        self, expose: Expose, dep: Mapping[str, Any], fallback: Dict[str, Any], reverse: bool
    ) -> Rule:
        """The g3 count (§1.5): per key, its rows minus the rows of its most common ``to``."""
        dialect = self.dialect_of(expose)
        q = lambda name: fs.sql_name(dialect, name)  # noqa: E731
        sides = [
            [nfc(c) for c in as_list(dep.get(s)) if isinstance(c, str)] for s in ("from", "to")
        ]
        key, value = (sides[1], sides[0]) if reverse else (sides[0], sides[1])
        if not key or not value:
            raise _Refused("the dependency names no columns")
        names = _Names(expose.model.columns)
        rows, top = names.fresh("fluid_rows"), names.fresh("fluid_top")
        alias = q("t")
        grouped = ", ".join(f"{alias}.{q(c)}" for c in key + value)
        not_null = " AND ".join(
            f"{alias}.{q(c)} IS NOT NULL" for c in (key + value if reverse else key)
        )
        g = q("fluid_groups")

        def counts(table_sql: TableSql) -> str:
            return (
                f"SELECT COALESCE(SUM({q(rows)}), 0) AS {q('covered')}, "
                f"COALESCE(SUM({q(rows)} - {q(top)}), 0) AS {q('violating')} "
                f"FROM (SELECT SUM({q(rows)}) AS {q(rows)}, MAX({q(rows)}) AS {q(top)} "
                f"FROM (SELECT {grouped}, COUNT(*) AS {q(rows)} "
                f"FROM {table_sql(expose.expose_id)} AS {alias} WHERE {not_null} "
                f"GROUP BY {grouped}) AS {g} "
                f"GROUP BY {', '.join(f'{g}.{q(c)}' for c in key)}) AS {q('fluid_keys')}"
            )

        return Rule(status=EXECUTABLE, dialect=dialect, counts=counts, **fallback)

    # -- columns -------------------------------------------------------------------------

    def columns(self, expose: Expose) -> None:
        for name, (position, column) in expose.columns.items():
            base = ("exposes", expose.index, "contract", "schema", position)
            source = self.format_source(expose, name)
            if source is not None:
                owner, owner_column = source
                inherited = owner is not expose
                fallback = dict(
                    id=f"{name}.identifierFormat",
                    kind="identifierFormat",
                    expose=expose.expose_id,
                    column=name,
                    path=base + ("identifierFormat",),
                    dimension=CONFORMITY,
                    description=(
                        f"Values of {name} have the identifier format of "
                        f"{owner.expose_id}.{owner_column}, which it copies"
                        if inherited
                        else f"Values of {name} have the column's identifier format"
                    ),
                )
                formats = owner.columns[owner_column][1]["identifierFormat"]
                self.add(
                    lambda c=formats, f=fallback: self.identifier_format(expose, c, f), fallback
                )
            if isinstance(column.get("placeholders"), Mapping):
                block = column["placeholders"]
                fallback = dict(
                    id=f"{name}.placeholders",
                    kind="placeholders",
                    expose=expose.expose_id,
                    column=name,
                    path=base + ("placeholders",),
                    dimension=COMPLETENESS,
                    description=_describe_placeholders(name, block),
                    band=_band(block, default=None),
                )
                self.add(lambda f=fallback, b=block: self.placeholders(expose, f, b), fallback)

    def chain(self, expose: Expose, name: str) -> List[Tuple[Expose, str]]:
        """The column, then the column each foreign key in turn copies (§3, Foreign keys):
        the first relationship whose ``fromColumns`` hold it, until none does or a column
        repeats."""
        out: List[Tuple[Expose, str]] = []
        here: Optional[Tuple[Expose, str]] = (expose, name)
        while here is not None and here not in out:
            out.append(here)
            current, column = here
            here = None
            for rel in current.relationships.values():
                target = self.by_id.get(rel.to)
                pairs = zip(rel.from_columns, rel.to_columns, strict=False)
                to = next((t for f, t in pairs if f == column), None)
                if target is not None and to in target.columns:
                    here = (target, to)
                    break
        return out

    def format_source(self, expose: Expose, name: str) -> Optional[Tuple[Expose, str]]:
        """The column whose ``identifierFormat`` this one has: its own, else the nearest one a
        foreign key chain copies."""
        for owner, column in self.chain(expose, name):
            if isinstance(owner.columns[column][1].get("identifierFormat"), list):
                return owner, column
        return None

    def identifier_format(self, expose: Expose, formats: Any, fallback: Dict[str, Any]) -> Rule:
        if not isinstance(formats, list):
            raise _Refused("identifierFormat is not a list")
        alternatives = [_masks.alternative(entry) for entry in formats]
        values, prefixes = self.exemptions(expose, fallback["column"])
        exempt = [_masks.literal_regex(v) for v in values]
        # [\s\S]*, not .*: a placeholder is any text after its prefix, a line break too.
        exempt += [_masks.literal_regex(p) + "[\\s\\S]*" for p in prefixes]
        body = _masks.column_body(alternatives)
        pattern = "^" + ("(" + "|".join([body, *exempt]) + ")" if exempt else body) + "$"
        try:
            dialect = self.dialect_of(expose)
        except _Refused:
            # No SQL for the platform: the pattern alone still serves a regex consumer (ODCS).
            return Rule(status=EXECUTABLE, pattern=pattern, code=CODE_NO_DIALECT, **fallback)
        query = _RowQuery(self, expose, dialect)
        column = query.column(None, fallback["column"])
        return Rule(
            status=EXECUTABLE,
            pattern=pattern,
            dialect=dialect,
            counts=query.counts(
                f"({column} IS NOT NULL)", f"(NOT {regex_sql(dialect, column, pattern)})"
            ),
            **fallback,
        )

    def exemptions(self, expose: Expose, name: str) -> Tuple[List[str], List[str]]:
        """The placeholders a column's own checks exempt: its own, and those of every column its
        foreign key chain copies (§3, Foreign keys)."""
        values: List[str] = []
        prefixes: List[str] = []
        for owner, column in self.chain(expose, name):
            theirs = owner.model.columns[column]
            values += [v for v in theirs.placeholder_values if v not in values]
            prefixes += [p for p in theirs.placeholder_prefixes if p not in prefixes]
        return values, prefixes

    def placeholders(
        self, expose: Expose, fallback: Dict[str, Any], block: Mapping[str, Any]
    ) -> Rule:
        if fallback["band"] is None:
            return Rule(status=INFORMATIONAL, code=CODE_INFORMATIONAL, **fallback)
        dialect = self.dialect_of(expose)
        query = _RowQuery(self, expose, dialect)
        name = fallback["column"]
        values, prefixes = self.exemptions(expose, name)
        violated = placeholder_sql(dialect, query.column(None, name), values, prefixes)
        return Rule(
            status=EXECUTABLE, dialect=dialect, counts=query.counts("TRUE", violated), **fallback
        )

    # -- validity windows ------------------------------------------------------------------

    def window_conventions(self, expose: Expose) -> None:
        """The conventions of the expose's validity window, as rules over its versions
        (:func:`_window_specs`)."""
        if expose.window is None:
            return
        for fallback in _window_specs(expose, expose.window):
            self.add(lambda f=fallback: _window_rule(self.dialect_of(expose), expose, f), fallback)

    # -- shared attributes -----------------------------------------------------------------

    def shared_columns(self, expose: Expose) -> None:
        for rel in expose.relationships.values():
            path = ("exposes", expose.index, "semantics", "relationships", rel.index)
            for name in rel.shared_columns:
                if not isinstance(name, str):
                    continue
                fallback = dict(
                    id=f"{rel.name}.{name}",
                    kind="sharedColumns",
                    expose=expose.expose_id,
                    path=path + ("sharedColumns",),
                    dimension=CONSISTENCY,
                    description=(
                        f"{name} is copied through {rel.name} from {rel.to} on every row whose "
                        "link reaches a row"
                    ),
                )
                self.add(
                    lambda r=rel, c=name, f=fallback: self.shared_column(expose, r, c, f), fallback
                )

    def shared_column(self, expose: Expose, rel: Any, name: str, fallback: Dict[str, Any]) -> Rule:
        dialect = self.dialect_of(expose)
        query = _RowQuery(self, expose, dialect)
        target_key = rel.to_columns[0] if rel.to_columns else None
        if target_key is None:
            raise _Refused(f"{rel.name} names no toColumns")
        covered = n.IsNull(n.Column(target_key, rel.name), negated=True)
        same = n.DistinctFrom(n.Column(name), n.Column(name, rel.name), negated=True)
        node = n.And(covered, n.Not(same))
        checked = fs.check(node, expose.model, fs.PREDICATE)
        query.uses(checked)
        return Rule(
            status=EXECUTABLE,
            dialect=dialect,
            reads=query.reads(),
            counts=query.counts(
                query.render(covered, checked, predicate=True),
                f"(NOT {query.render(same, checked, predicate=True)})",
            ),
            **fallback,
        )

    def shared_attributes(self) -> None:
        self.refused_attributes()
        for attribute, route in self.routes.items():
            owner_id, owner_column = route.owner
            for member_id, column, hops in route.members:
                member = self.by_id[member_id]
                position = member.columns[column][0]
                fallback = dict(
                    id=f"{attribute}.{member_id}.{column}",
                    kind="sharedAttribute",
                    expose=member_id,
                    path=(
                        "exposes",
                        member.index,
                        "contract",
                        "schema",
                        position,
                        "sharedAttribute",
                    ),
                    dimension=CONSISTENCY,
                    description=(
                        f"{column} carries the attribute {attribute}, owned by "
                        f"{owner_id}.{owner_column}, through {'.'.join(hops)}"
                    ),
                )
                self.add(
                    lambda m=member, c=column, h=hops, o=route.owner, f=fallback: self.attribute(
                        m, c, h, o, f
                    ),
                    fallback,
                )

    def refused_attributes(self) -> None:
        """A rule per member of each shared attribute the lint refuses (no owner, two paths,
        mixed types ...), so a refused group is reported like any other declaration."""
        groups: Dict[str, List[Tuple[Expose, str, Tuple[Any, ...]]]] = {}
        for expose in self.exposes:
            for name, (position, column) in expose.columns.items():
                attribute = column.get("sharedAttribute")
                if isinstance(attribute, str) and expose.expose_id:
                    path = ("exposes", expose.index, "contract", "schema", position)
                    groups.setdefault(attribute, []).append(
                        (expose, name, path + ("sharedAttribute",))
                    )
        for attribute, members in groups.items():
            if attribute in self.routes:
                continue
            reasons = [self.refusal(path) for _, _, path in members]
            reason = next((r for r in reasons if r), None)
            if reason is None:
                continue  # one member alone: nothing to compare it with
            for expose, name, path in members:
                self.rules.append(
                    Rule(
                        id=f"{attribute}.{expose.expose_id}.{name}",
                        kind="sharedAttribute",
                        expose=expose.expose_id,
                        path=path,
                        dimension=CONSISTENCY,
                        description=f"{name} carries the attribute {attribute}",
                        status=UNSUPPORTED,
                        reason=reason,
                        code=CODE_REFUSED,
                    )
                )

    def attribute(
        self,
        member: Expose,
        column: str,
        hops: Tuple[str, ...],
        owner: Tuple[str, str],
        fallback: Dict[str, Any],
    ) -> Rule:
        dialect = self.dialect_of(member)
        q = lambda name: fs.sql_name(dialect, name)  # noqa: E731
        joins: List[Callable[[TableSql], str]] = []
        here, previous, reads = member, "t", []
        for step, name in enumerate(hops):
            rel = here.relationships[name]
            target = self.by_id[rel.to]
            self.same_dialect(dialect, target, f"through {name}")
            last = step == len(hops) - 1
            following: List[str] = []
            if not last:
                after = target.relationships[hops[step + 1]]
                following = list(after.from_columns) + ([after.as_of] if after.as_of else [])
            needed = list(rel.to_columns) + [c for c in following if c not in rel.to_columns]
            if last and owner[1] not in needed:
                needed.append(owner[1])
            joins.append(_join(dialect, previous, f"l{step + 1}", rel, here, target, needed))
            reads.append(target.expose_id)
            here, previous = target, f"l{step + 1}"
        mine, theirs = f"{q('t')}.{q(column)}", f"{q(previous)}.{q(owner[1])}"
        last_rel = _last_relationship(member, hops, self.by_id)
        covered = f"({q(previous)}.{q(last_rel.to_columns[0])} IS NOT NULL)"
        violated = f"(NOT ({mine} IS NOT DISTINCT FROM {theirs}))"
        return Rule(
            status=EXECUTABLE,
            dialect=dialect,
            reads=tuple(dict.fromkeys(reads)),
            counts=_counts(dialect, member.expose_id, joins, covered, violated),
            **fallback,
        )


def _last_relationship(member: Expose, hops: Sequence[str], by_id: Mapping[str, Expose]) -> Any:
    here, rel = member, None
    for name in hops:
        rel = here.relationships[name]
        here = by_id[rel.to]
    if rel is None or not rel.to_columns:
        raise _Refused("the route to the owner names no toColumns")
    return rel


# -- SQL builders --------------------------------------------------------------------------


class _Names:
    """Fresh output names that differ, case folded, from every column of a model (BigQuery
    and Snowflake fold unquoted names, so ``n`` and ``N`` would collide there)."""

    def __init__(self, *columns: Iterable[str]) -> None:
        self.taken: Set[str] = {c.casefold() for group in columns for c in group}

    def fresh(self, base: str) -> str:
        return fs.fresh_name(base, self.taken)


def _key_on(q: Callable[[str], str], source_alias: str, alias: str, rel: Any) -> str:
    """The key equality of a join through ``rel``, refusing a relationship whose columns do
    not pair."""
    if not rel.from_columns or len(rel.from_columns) != len(rel.to_columns):
        raise _Refused(f"{rel.name} pairs no fromColumns with its toColumns")
    return " AND ".join(
        f"{q(source_alias)}.{q(f)} = {q(alias)}.{q(t)}"
        for f, t in zip(rel.from_columns, rel.to_columns, strict=True)
    )


def _join_parts(
    q: Callable[[str], str],
    rel: Any,
    target: Expose,
    columns: Sequence[str],
    extra: Sequence[str] = (),
) -> Tuple[str, str, _Names]:
    """What every join to ``target`` shares: the quoted output ``columns`` and ``extra``, the
    quoted key (a window's ``PARTITION BY``) and the names taken in the target."""
    selected = ", ".join(q(c) for c in dict.fromkeys([*columns, *extra]))
    partition = ", ".join(q(c) for c in rel.to_columns)
    return selected, partition, _Names(target.model.columns)


def _link_join(
    dialect: str,
    source_alias: str,
    alias: str,
    rel: Any,
    target: Expose,
    columns: Sequence[str],
) -> Callable[[TableSql], str]:
    """A ``LEFT JOIN`` to ``target``'s rows whose key occurs once, as ``alias``."""
    q = _quoter(dialect)
    on = _key_on(q, source_alias, alias, rel)
    selected, partition, names = _join_parts(q, rel, target, columns)
    matches = names.fresh("fluid_matches")

    def join(table_sql: TableSql) -> str:
        return (
            f"LEFT JOIN (SELECT {selected}, COUNT(*) OVER (PARTITION BY {partition}) "
            f"AS {q(matches)} FROM {table_sql(target.expose_id)}) AS {q(alias)} "
            f"ON {on} AND {q(alias)}.{q(matches)} = 1"
        )

    return join


def _quoter(dialect: str) -> Callable[[str], str]:
    """``name`` as a quoted identifier of ``dialect``, typed (a lambda is not)."""
    return functools.partial(fs.sql_name, dialect)


def _join(
    dialect: str,
    source_alias: str,
    alias: str,
    rel: Any,
    source: Expose,
    target: Expose,
    columns: Sequence[str],
) -> Callable[[TableSql], str]:
    """The ``LEFT JOIN`` that reads ``target`` through ``rel`` as ``alias``: by key, or, into a
    target with a validity window, by entity or as of the source row's date."""
    if not target.model.validity_window:
        return _link_join(dialect, source_alias, alias, rel, target, columns)
    link = source.model.links.get(rel.name)
    reach = link.reach() if link is not None else None
    if reach == fs.BY_ENTITY:
        return _entity_join(dialect, source_alias, alias, rel, target, columns)
    if reach == fs.AS_OF:
        return _as_of_join(dialect, source_alias, alias, rel, source, target, columns)
    raise _Refused(
        f"{rel.name} goes to {target.label}, which declares a validity window, and reads it "
        "neither by entity nor as of a date"
    )


def _entity_join(
    dialect: str,
    source_alias: str,
    alias: str,
    rel: Any,
    target: Expose,
    columns: Sequence[str],
) -> Callable[[TableSql], str]:
    """A ``LEFT JOIN`` to one row per entity of a versioned ``target``: its distinct key and
    stable columns, kept where the key occurs once, so an entity whose versions disagree on a
    column reads as NULL (RFC-versioned-relationships §2.1)."""
    unstable = [c for c in columns if not target.model.reads_by_entity(c)]
    if unstable:
        raise _Refused(
            f"{', '.join(unstable)} is not stable per entity of {target.label}, so {rel.name} "
            "cannot read it by entity"
        )
    q = _quoter(dialect)
    on = _key_on(q, source_alias, alias, rel)
    selected, partition, names = _join_parts(q, rel, target, columns)
    matches, entities = names.fresh("fluid_matches"), names.fresh("fluid_entities")

    def join(table_sql: TableSql) -> str:
        return (
            f"LEFT JOIN (SELECT {selected}, COUNT(*) OVER (PARTITION BY {partition}) "
            f"AS {q(matches)} FROM (SELECT DISTINCT {selected} "
            f"FROM {table_sql(target.expose_id)}) AS {q(entities)}) AS {q(alias)} "
            f"ON {on} AND {q(alias)}.{q(matches)} = 1"
        )

    return join


#: The FLUID SQL/1 kinds an ``asOf`` column and a validity window's bounds take.
_WINDOW_KINDS = frozenset({DATE, TIMESTAMP, TIMESTAMPTZ})


def _kind(expose: Expose, column: Optional[str]) -> Optional[str]:
    found = expose.model.columns.get(column) if isinstance(column, str) else None
    return found.type.type.kind if found is not None and found.type is not None else None


def _as_of_join(
    dialect: str,
    source_alias: str,
    alias: str,
    rel: Any,
    source: Expose,
    target: Expose,
    columns: Sequence[str],
) -> Callable[[TableSql], str]:
    """A ``LEFT JOIN`` to the version of the entity valid on the source row's ``asOf`` date
    (RFC-versioned-relationships §2.2), at most one per row: the version that starts last on
    or before the date, where no other version of the entity starts on its start."""
    q = _quoter(dialect)
    window = target.window
    if window is None:
        raise _Refused(f"{target.label} declares no well-formed validity window")
    start, end, date = nfc(window.start_column), nfc(window.end_column), rel.as_of
    kind = _kind(source, date)
    if kind not in _WINDOW_KINDS or {_kind(target, start), _kind(target, end)} != {kind}:
        raise _Refused(
            f"{rel.name}'s asOf column {date!r} and the window of {target.label} "
            f"({start}, {end}) are not date or timestamp columns of one type"
        )
    if window.chain == "dayBefore" and kind != DATE:
        raise _Refused("chain: dayBefore takes date columns only")
    a, s = q(alias), q(source_alias)
    open_end: Optional[str] = None
    if window.open_end is None:
        pass
    elif kind == DATE and _is_date_text(window.open_end):
        open_end = f"DATE {fs.sql_literal(dialect, window.open_end, single_token=True)}"
    else:
        raise _Refused(
            f"the open end {window.open_end!r} of {target.label} is not a date literal, and "
            "FLUID SQL/1 writes no other literal of the window's type"
        )
    on = _key_on(q, source_alias, alias, rel)
    selected, partition, names = _join_parts(q, rel, target, columns, (start, end))
    matches, following = names.fresh("fluid_matches"), names.fresh("fluid_next_start")
    next_start, starts = fs.as_of_columns(q(start), partition)
    versions = fs.as_of_nonempty(q(start), q(end), open_end, window.closed)
    valid = fs.as_of_condition(
        date=f"{s}.{q(date)}",
        start=f"{a}.{q(start)}",
        end=f"{a}.{q(end)}",
        following=f"{a}.{q(following)}",
        matches=f"{a}.{q(matches)}",
        open_end=open_end,
        closed=window.closed,
    )

    def join(table_sql: TableSql) -> str:
        return (
            f"LEFT JOIN (SELECT {selected}, {next_start} AS {q(following)}, "
            f"{starts} AS {q(matches)} FROM {table_sql(target.expose_id)} "
            f"WHERE {versions}) AS {a} ON {on} AND {valid}"
        )

    return join


def _window_specs(expose: Expose, window: Any) -> List[Dict[str, Any]]:
    """The conventions of the expose's validity window, as rules over its versions
    (RFC-versioned-relationships §1): every window's versions are non-empty and never
    overlap, a declared chain, an open-end literal, and the natural entity's lifecycle."""
    semantics = as_dict(expose.raw.get("semantics"))
    base = ("exposes", expose.index, "semantics")
    end_path = base + (
        "dimensions",
        _position(semantics.get("dimensions"), window.end),
        "typeParams",
        "validityParams",
    )
    lifecycle_path = base + (
        "entities",
        _position(semantics.get("entities"), window.entity),
        "lifecycle",
    )
    versions = f"versions of {window.entity}"
    specs: List[Tuple[str, Tuple[Any, ...], Optional[str], str]] = [
        (
            "validity.versions",
            end_path,
            None,
            f"no two {versions} overlap, every closed version is valid on some date, and "
            "only the last version may be open",
        )
    ]
    if window.chain in ("nextStart", "dayBefore"):
        meets = "the next start" if window.chain == "nextStart" else "the day before it"
        specs.append(
            (
                "validity.chain",
                end_path + ("chain",),
                None,
                f"a closed version of {window.entity} that has a next version ends on {meets}",
            )
        )
    if window.open_end is not None:
        specs.append(
            (
                "validity.openEnd",
                end_path + ("openEnd",),
                None,
                f"an open version of {window.entity} ends on {window.open_end}, never NULL",
            )
        )
    if window.activation is not None:
        specs.append(
            (
                "lifecycle.activation",
                lifecycle_path + ("activation",),
                nfc(window.activation),
                f"every version of {window.entity} holds the start of its first version",
            )
        )
    if window.end_marker is not None:
        specs.append(
            (
                "lifecycle.endMarker",
                lifecycle_path + ("endMarker",),
                nfc(window.end_marker[0]),
                f"only the last version of {window.entity} holds {window.end_marker[1]!r}, "
                "and a last version is open",
            )
        )
    if window.current_flag is not None:
        specs.append(
            (
                "lifecycle.currentFlag",
                lifecycle_path + ("currentFlag",),
                nfc(window.current_flag[0]),
                f"exactly the last version of {window.entity} holds " f"{window.current_flag[1]!r}",
            )
        )
    return [
        dict(
            id=rule_id,
            kind="lifecycle" if rule_id.startswith("lifecycle.") else "validityWindow",
            expose=expose.expose_id,
            path=path,
            dimension=CONSISTENCY,
            description=description,
            column=column,
        )
        for rule_id, path, column, description in specs
    ]


def _window_rule(dialect: str, expose: Expose, fallback: Dict[str, Any]) -> Rule:
    """One rule of :func:`_window_specs`, written for ``dialect``."""
    window, rule_id = expose.window, fallback["id"]
    assert window is not None
    v = _Versions(dialect, expose, window)
    if rule_id == "validity.versions":
        covered, violated = "TRUE", v.overlaps()
    elif rule_id == "validity.chain":
        covered, violated = v.chain()
    elif rule_id == "validity.openEnd":
        covered, violated = "TRUE", f"{v.end} IS NULL"
    elif rule_id == "lifecycle.activation":
        column = v.activation(fallback["column"])
        covered, violated = "TRUE", f"{column} IS DISTINCT FROM {v.first}"
    elif rule_id == "lifecycle.endMarker":
        assert window.end_marker is not None
        holds = v.holds(*window.end_marker)
        covered = "TRUE"
        violated = f"(({holds} AND {v.next} IS NOT NULL) OR ({v.next} IS NULL AND {v.closed}))"
    else:
        assert window.current_flag is not None
        holds = v.holds(*window.current_flag)
        covered = "TRUE"
        violated = f"(({v.next} IS NULL AND NOT {holds}) OR ({v.next} IS NOT NULL AND {holds}))"
    return Rule(
        status=EXECUTABLE,
        dialect=dialect,
        counts=_counts(dialect, expose.expose_id, [], covered, violated, v.source),
        **fallback,
    )


def _position(members: Any, name: str) -> int:
    """The position of the semantics member named ``name`` (a dimension or an entity)."""
    for i, member in enumerate(as_list(members)):
        if isinstance(member, Mapping) and member.get("name") == name:
            return i
    return 0


#: The day after a DATE, per dialect, before the last date every engine holds.
_DAY_AFTER = {
    "duckdb": "({d} + 1)",
    "postgres": "({d} + 1)",
    "snowflake": "DATEADD(day, 1, {d})",
    "bigquery": "DATE_ADD({d}, INTERVAL 1 DAY)",
    "databricks": "date_add({d}, 1)",
    "athena": "date_add('day', 1, {d})",
}


class _Versions:
    """The versions of a versioned expose as ``t``, each with the start of the entity's next
    version and of its first, and the number of versions that share its start, for the rules
    of the window's conventions (RFC-versioned-relationships §1). A row is a version when its
    natural key and its start are known. The versions of an entity are ordered by start, an
    open version after a closed one that starts with it, then by end, as dbt_utils'
    ``mutually_exclusive_ranges`` orders its ranges."""

    def __init__(self, dialect: str, expose: Expose, window: Any) -> None:
        self.dialect = dialect
        self.expose = expose
        self.window = window
        self.q = _quoter(dialect)
        start, end, key = nfc(window.start_column), nfc(window.end_column), nfc(window.key)
        for name in (start, end, key):
            if name not in expose.columns:
                raise _Refused(f"{name!r} is not a column of {expose.label}")
        if key in (start, end):
            raise _Refused(
                f"the natural key {key!r} of {expose.label} is a bound of its validity window"
            )
        #: The columns the rule reads, in the order it first reads them: only these are
        #: selected, so a column of the table the contract does not declare cannot stand in
        #: for a helper column.
        self.reads: List[str] = [start, end, key]
        kind = _kind(expose, start)
        if kind not in _WINDOW_KINDS or _kind(expose, end) != kind:
            raise _Refused(
                f"the window of {expose.label} ({start}, {end}) is not two date or timestamp "
                "columns of one type"
            )
        if window.chain == "dayBefore" and kind != DATE:
            raise _Refused("chain: dayBefore takes date columns only")
        self.kind = kind
        self.open_end: Optional[str] = None
        #: Why no rule that reads which version is open can be written, or ``None``.
        self.open_refused: Optional[str] = None
        if window.open_end is None:
            pass
        elif kind == DATE and _is_date_text(window.open_end):
            self.open_end = f"DATE {fs.sql_literal(dialect, window.open_end, single_token=True)}"
        else:
            self.open_refused = (
                f"the open end {window.open_end!r} of {expose.label} is not a date literal, "
                "and FLUID SQL/1 writes no other literal of the window's type"
            )
        taken = {c.casefold() for c in expose.columns}
        self._next = fs.fresh_name("fluid_next_start", taken)
        self._first = fs.fresh_name("fluid_first_start", taken)
        self._ties = fs.fresh_name("fluid_starts", taken)
        self._start, self._end, self._key = start, end, key
        self.start, self.end = self.column(start), self.column(end)
        self.next, self.first = self.column(self._next), self.column(self._first)
        self.ties = self.column(self._ties)

    @property
    def open(self) -> str:
        """Whether the version is open: its end is NULL, or the ``openEnd`` literal."""
        if self.open_refused is not None:
            raise _Refused(self.open_refused)
        return f"{self.end} IS NULL" if self.open_end is None else f"{self.end} = {self.open_end}"

    @property
    def closed(self) -> str:
        return f"(NOT ({self.open}))"

    def column(self, name: str) -> str:
        return f"{self.q('t')}.{self.q(name)}"

    def source(self, table_sql: TableSql) -> str:
        q, v = self.q, self.q("fluid_versions")
        start, end, key = (f"{v}.{q(c)}" for c in (self._start, self._end, self._key))
        own = ", ".join(f"{v}.{q(c)}" for c in dict.fromkeys(self.reads))
        if self.open_refused is None:
            is_open = f"{end} IS NULL" if self.open_end is None else f"{end} = {self.open_end}"
            order = f"{start}, CASE WHEN {is_open} THEN 1 ELSE 0 END, {end}"
        else:  # only versions that share a start, which the versions rule refuses, reorder
            order = f"{start}, {end}"
        return (
            f"(SELECT {own}, "
            f"LEAD({start}) OVER (PARTITION BY {key} ORDER BY {order}) AS {q(self._next)}, "
            f"MIN({start}) OVER (PARTITION BY {key}) AS {q(self._first)}, "
            f"COUNT(*) OVER (PARTITION BY {key}, {start}) AS {q(self._ties)} "
            f"FROM {table_sql(self.expose.expose_id)} AS {v} "
            f"WHERE {key} IS NOT NULL AND {start} IS NOT NULL) AS {q('t')}"
        )

    def overlaps(self) -> str:
        """A version that two versions of its entity start with, that is open with a next
        version, that ends after the next version starts (on or after it when an end is
        inclusive), or that is closed and valid on no date."""
        inclusive = self.window.closed
        before = "<=" if inclusive else "<"
        empty = ">" if inclusive else ">="
        return (
            f"({self.ties} > 1 "
            f"OR ({self.next} IS NOT NULL AND ({self.open} OR {self.next} {before} {self.end})) "
            f"OR ({self.closed} AND {self.start} {empty} {self.end}))"
        )

    def chain(self) -> Tuple[str, str]:
        """The closed versions with a next version, and those that do not end where the chain
        says: on the next start, or on the day before it."""
        covered = f"({self.next} IS NOT NULL AND {self.closed})"
        if self.window.chain == "nextStart":
            return covered, f"(NOT COALESCE({self.end} = {self.next}, FALSE))"
        after = _DAY_AFTER[self.dialect].format(d=self.end)
        last = f"DATE {fs.sql_literal(self.dialect, '9999-12-31', single_token=True)}"
        return (
            covered,
            f"(NOT COALESCE(CASE WHEN {self.end} < {last} THEN {after} END = {self.next}, FALSE))",
        )

    def own(self, column: str, kinds: frozenset) -> str:
        """The version's ``column``, a column the expose declares, of one of ``kinds``."""
        name = nfc(column)
        if name not in self.expose.columns:
            raise _Refused(f"{name!r} is not a column of {self.expose.label}")
        kind = _kind(self.expose, name)
        if kind not in kinds:
            raise _Refused(
                f"{name!r} of {self.expose.label} is {kind or 'untyped'}, not "
                f"{' or '.join(sorted(kinds))}"
            )
        self.reads.append(name)
        return self.column(name)

    def activation(self, column: str) -> str:
        """The version's activation column, of the window's type."""
        return self.own(column, frozenset({self.kind}))

    def holds(self, column: str, value: Any) -> str:
        """Whether the version holds ``value`` in ``column``, never NULL. The value's type is
        the column's: a boolean column takes ``true`` or ``false``, a number column a finite
        number, a string column a string."""
        if isinstance(value, bool):
            own, literal = self.own(column, frozenset({BOOL})), "TRUE" if value else "FALSE"
        elif isinstance(value, (int, float)):
            own = self.own(column, frozenset({NUMBER}))
            literal = fs.number_literal(self.dialect, _literal(value))
        elif isinstance(value, str):
            own = self.own(column, frozenset({STRING}))
            literal = fs.sql_literal(self.dialect, nfc(value))
        else:
            raise _Refused(f"the value {value!r} is not a string, a number or a boolean")
        return f"COALESCE({own} = {literal}, FALSE)"


def _counts(
    dialect: str,
    expose_id: str,
    joins: Sequence[Callable[[TableSql], str]],
    covered: str,
    violated: str,
    source: Optional[Callable[[TableSql], str]] = None,
) -> Callable[[TableSql], str]:
    """The counts query of a rule over ``t``: the expose's table, or ``source``'s derived table
    (already aliased ``t``) when the rule reads rows with columns of their own."""
    q = lambda name: fs.sql_name(dialect, name)  # noqa: E731

    def counts(table_sql: TableSql) -> str:
        cover = "COUNT(*)" if covered == "TRUE" else f"COUNT(CASE WHEN {covered} THEN 1 END)"
        both = violated if covered == "TRUE" else f"{covered} AND {violated}"
        rows = source(table_sql) if source is not None else f"{table_sql(expose_id)} AS {q('t')}"
        parts = [
            f"SELECT {cover} AS {q('covered')}, "
            f"COUNT(CASE WHEN {both} THEN 1 END) AS {q('violating')} "
            f"FROM {rows}"
        ]
        parts += [join(table_sql) for join in joins]
        return " ".join(parts)

    return counts


def regex_sql(dialect: str, column: str, pattern: str) -> str:
    """Whether ``column`` matches ``pattern``, an anchored ``^...$`` regex built only from
    groups, alternation, classes and counts (§3), in ``dialect``. Trino (joni) and Spark
    (Java) read ``^`` and ``$`` at line breaks or before a final newline, so they get ``\\A``
    and ``\\z``; DuckDB and BigQuery (RE2), PostgreSQL and Snowflake match the whole text."""
    if dialect in ("athena", "databricks") and pattern.startswith("^") and pattern.endswith("$"):
        pattern = "\\A" + pattern[1:-1] + "\\z"
    literal = fs.sql_literal(dialect, pattern)
    return {
        "duckdb": f"regexp_matches({column}, {literal})",
        "snowflake": f"REGEXP_LIKE({column}, {literal})",
        "bigquery": f"REGEXP_CONTAINS({column}, {literal})",
        "databricks": f"({column} RLIKE {literal})",
        "postgres": f"({column} ~ {literal})",
        "athena": f"regexp_like({column}, {literal})",
    }[dialect]


def placeholder_sql(
    dialect: str, column: str, values: Sequence[str], prefixes: Sequence[str]
) -> str:
    """Whether ``column`` holds a placeholder (§4): one of ``values``, or a text starting with
    one of ``prefixes``, matched exactly as stored text; NULL is never one. Prefixes are
    compared with ``SUBSTR`` rather than ``LIKE``, so ``%`` and ``_`` stay literal."""
    tests = []
    if values:
        items = ", ".join(fs.sql_literal(dialect, v) for v in values)
        tests.append(f"{column} IN ({items})")
    for prefix in prefixes:
        tests.append(f"SUBSTR({column}, 1, {len(prefix)}) = {fs.sql_literal(dialect, prefix)}")
    if not tests:
        return "FALSE"
    return "COALESCE(" + " OR ".join(tests) + ", FALSE)"


class _RowQuery:
    """One expose's rows, as ``t``, and the links a rule reads, as ``l1``, ``l2`` ..."""

    def __init__(self, compiler: _Compiler, expose: Expose, dialect: str) -> None:
        self.compiler = compiler
        self.expose = expose
        self.dialect = dialect
        self.links: Dict[str, List[str]] = {}  # relationship -> columns read through it
        self.extra: List[Callable[[TableSql], str]] = []

    def q(self, name: str) -> str:
        return fs.sql_name(self.dialect, name)

    def alias(self, relationship: str) -> str:
        names = list(self.links)
        return f"l{names.index(relationship) + 1}"

    def column(self, relationship: Optional[str], name: str) -> str:
        table = "t" if relationship is None else self.alias(relationship)
        return f"{self.q(table)}.{self.q(name)}"

    def uses(self, checked: fs.Checked) -> None:
        for relationship, column in sorted(checked.reads, key=lambda r: (r[0] or "", r[1])):
            if relationship is None:
                continue
            columns = self.links.setdefault(relationship, [])
            if column not in columns:
                columns.append(column)

    def checked(
        self, text: Any, site: str, model: Optional[fs.Model] = None
    ) -> Tuple[n.Node, fs.Checked]:
        if not isinstance(text, str):
            raise _Refused("the text is not a string")
        node = fs.parse(text)
        checked = fs.check(node, model or self.expose.model, site)
        self.uses(checked)
        return node, checked

    def no_links(self, checked: fs.Checked, key: str) -> None:
        """A rule over groups reads its own expose's columns, and its summaries, only."""
        if any(relationship for relationship, _ in checked.reads):
            raise _Refused(
                f"its {key} reads a column through a relationship, which a group forbids"
            )

    def render(self, node: n.Node, checked: fs.Checked, predicate: bool = False) -> str:
        return fs.render_sql(node, checked, self.column, self.dialect, predicate)

    def coverage(
        self, own: Optional[Tuple[n.Node, fs.Checked]], earlier: List[Optional[n.Node]]
    ) -> str:
        """The rows the rule covers: its own ``when``, and none an earlier ``derive`` of the
        column covers (first match, §1.3)."""
        parts = [] if own is None else [self.render(own[0], own[1], predicate=True)]
        for when in earlier:
            if when is _UNREADABLE:
                raise _Refused(
                    "an earlier derive of the column has a when that is not FLUID SQL/1, so "
                    "the rows this one covers are unknown"
                )
            if when is None:
                return "FALSE"  # an earlier derive covers every row
            checked = fs.check(when, self.expose.model, fs.PREDICATE)
            self.uses(checked)
            parts.append(f"(NOT {self.render(when, checked, predicate=True)})")
        return " AND ".join(parts) if parts else "TRUE"

    def aggregate(self, target: str, agg: Mapping[str, Any]) -> str:
        """The violation of a summary over child rows (§1.2), joined as ``s``."""
        compiler, dialect, q = self.compiler, self.dialect, self.q
        source = agg.get("from")
        child = compiler.by_id.get(source) if isinstance(source, str) else None
        rel = child.relationships.get(nfc(agg.get("via"))) if child else None
        if child is None or rel is None:
            raise _Refused("the summary names no child relationship")
        compiler.same_dialect(dialect, child, f"in a summary over {child.expose_id}")
        function = agg.get("function")
        if not isinstance(function, str) or function not in _SUMMARIES:
            raise _Refused(f"{function!r} is not a summary function ({', '.join(_SUMMARIES)})")
        filter_sql = None
        if isinstance(agg.get("filter"), str):
            node = fs.parse(agg["filter"])
            checked = fs.check(node, child.model, fs.PREDICATE)
            if any(relationship for relationship, _ in checked.reads):
                raise _Refused("its filter reads through a relationship of the child")
            filter_sql = fs.render_sql(
                node, checked, fs.column_reader(dialect, "c"), dialect, predicate=True
            )
        column = nfc(agg.get("column")) if isinstance(agg.get("column"), str) else None
        names = _Names(child.model.columns)
        summary = names.fresh("fluid_summary")
        if function == "count":
            inner = (
                "COUNT(*)" if filter_sql is None else f"COUNT(CASE WHEN {filter_sql} THEN 1 END)"
            )
            summary_type = fs.SqlType(NUMBER, 0)
        else:
            value = f"{q('c')}.{q(column)}"
            child_column = child.model.columns[column]
            summary_type = child_column.type.type
            if dialect == "postgres" and summary_type.kind == STRING:
                value = f'({value} COLLATE "C")'
            if filter_sql is not None:
                value = f"CASE WHEN {filter_sql} THEN {value} END"
            inner = f"{_SUMMARIES[function]}({value})"
        keys = ", ".join(f"{q('c')}.{q(c)}" for c in rel.from_columns)
        on = " AND ".join(
            f"{q('t')}.{q(t)} = {q('s')}.{q(f)}"
            for f, t in zip(rel.from_columns, rel.to_columns, strict=True)
        )

        def join(table_sql: TableSql) -> str:
            return (
                f"LEFT JOIN (SELECT {keys}, {inner} AS {q(summary)} "
                f"FROM {table_sql(child.expose_id)} AS {q('c')} GROUP BY {keys}) AS {q('s')} "
                f"ON {on}"
            )

        self.extra.append(join)
        self.child = child.expose_id
        result = f"{q('s')}.{q(summary)}"
        if function == "count":
            result = f"COALESCE({result}, 0)"
        if "ifNone" in agg:
            result = f"COALESCE({result}, {self.literal(agg['ifNone'], summary_type)})"
        own = self.expose.model.columns[target]
        mine = self.column(None, target)
        if summary_type.kind == NUMBER:
            scale = max(summary_type.scale or 0, own.type.type.scale or 0)
            mine = fs.exact_number_cast(dialect, mine, scale)
            result = fs.exact_number_cast(dialect, result, scale)
        return f"(NOT ({mine} IS NOT DISTINCT FROM {result}))"

    def literal(self, value: Any, sql_type: fs.SqlType) -> str:
        if sql_type.kind == NUMBER:
            return fs.number_literal(self.dialect, _literal(value))
        if sql_type.kind == STRING:
            return fs.sql_literal(self.dialect, value)
        if sql_type.kind == "date":
            text = value.isoformat() if isinstance(value, datetime.date) else str(value)
            return f"DATE {fs.sql_literal(self.dialect, text, single_token=True)}"
        raise _Refused(f"ifNone of a {sql_type.kind} has no literal")

    def reads(self) -> Tuple[str, ...]:
        reads = [
            self.expose.relationships[r].to for r in self.links if r in self.expose.relationships
        ]
        if getattr(self, "child", None):
            reads.append(self.child)
        return tuple(dict.fromkeys(reads))

    def counts(
        self, covered: str, violated: str, source: Optional[Callable[[TableSql], str]] = None
    ) -> Callable[[TableSql], str]:
        joins = list(self.extra)
        for relationship, columns in self.links.items():
            rel = self.expose.relationships[relationship]
            target = self.compiler.by_id.get(rel.to)
            if target is None:
                raise _Refused(f"{relationship} goes to no expose of the contract")
            self.compiler.same_dialect(self.dialect, target, f"through {relationship}")
            needed = list(rel.to_columns) + [c for c in columns if c not in rel.to_columns]
            joins.append(
                _join(self.dialect, "t", self.alias(relationship), rel, self.expose, target, needed)
            )
        return _counts(self.dialect, self.expose.expose_id, joins, covered, violated, source)


# -- groups of a dq condition ----------------------------------------------------------------


def _plain_column(expose: Expose, raw: Any, what: str) -> fs.Column:
    """The typed column of ``expose`` that ``raw`` names, a plain SQL identifier: what a group
    reads by name. Anything else is refused, whatever the validator said."""
    if not isinstance(raw, str):
        raise _Refused(f"{what} is not a column name")
    name = nfc(raw)
    try:
        validate_ident(name)
    except ValueError:
        raise _Refused(f"{what} {name!r} is not a plain identifier") from None
    column = expose.model.columns.get(name)
    if column is None or column.type is None:
        raise _Refused(f"{what} {name!r} is not a plain scalar column of {expose.label}")
    return column


def _group_columns(
    expose: Expose, group: Mapping[str, Any], key: str, cap: int, ordered: bool
) -> List[str]:
    names = group.get(key)
    if names is None and ordered:
        return []
    if not isinstance(names, list) or (not names and not ordered) or len(names) > cap:
        raise _Refused(f"a group's {key} is a list of {0 if ordered else 1} to {cap} columns")
    out: List[str] = []
    for raw in names:
        column = _plain_column(expose, raw, f"the {key} column")
        assert column.type is not None
        if column.name in out:
            raise _Refused(f"{column.name!r} is named twice in {key}")
        if ordered and column.type.type.kind not in cond.ORDER_KINDS:
            raise _Refused(f"orderBy {column.name!r} is not a number, date or timestamp column")
        if ordered and column.type.is_float:
            raise _Refused(
                f"orderBy {column.name!r} is a floating-point column (NaN orders alike nowhere)"
            )
        if not ordered and column.type.is_float:
            raise _Refused(f"by {column.name!r} is a floating-point column, which no group reads")
        out.append(column.name)
    return out


def _group_select(
    dialect: str, expose: Expose, group: Mapping[str, Any]
) -> Tuple[Callable[[str], str], fs.Model]:
    """The derived table of a group rule, as a function of the expose's table text, and the
    model ``check`` is read against: the expose's rows that belong to a group (``by`` and
    ``orderBy`` columns all non-NULL), each with the declared columns the rule reads and its
    summaries as window values.

    Every name is a declared column that passed ``validate_ident`` and is quoted by the
    dialect's own rules; every filter is parsed, checked and printed from its tree. No text of
    the contract reaches the SQL otherwise."""
    q = _quoter(dialect)
    alias = q("t")
    by = _group_columns(expose, group, "by", cond.MAX_BY, ordered=False)
    order = _group_columns(expose, group, "orderBy", cond.MAX_ORDER_BY, ordered=True)
    summaries = group.get("summaries")
    if not isinstance(summaries, Mapping) or not 1 <= len(summaries) <= cond.MAX_SUMMARIES:
        raise _Refused(f"a group has 1 to {cond.MAX_SUMMARIES} summaries")
    taken = {cond.folded(c) for c in expose.model.columns}
    partition = ", ".join(f"{alias}.{q(c)}" for c in by)
    ordering = ", ".join(f"{alias}.{q(c)} ASC" for c in order)
    items: List[str] = []
    for raw_name, spec in summaries.items():
        if not isinstance(raw_name, str) or not isinstance(spec, Mapping):
            raise _Refused("a summary is a named object")
        name = nfc(raw_name)
        if not cond.SUMMARY_NAME.match(name) or cond.folded(name) in taken:
            raise _Refused(f"{name!r} is not a summary name of its own")
        taken.add(cond.folded(name))
        function = spec.get("function")
        if not isinstance(function, str) or function not in _SUMMARIES:
            raise _Refused(f"{function!r} is not a summary function ({', '.join(_SUMMARIES)})")
        rows = spec.get("rows", "all")
        if rows not in cond.ROWS or (rows == "before" and not order):
            raise _Refused(f"rows {rows!r} is all, or before with an orderBy")
        filter_sql = None
        if "filter" in spec:
            text = spec["filter"]
            if not isinstance(text, str):
                raise _Refused("a filter is a FLUID SQL/1 text")
            node = fs.parse(text)
            checked = fs.check(node, expose.model, fs.PREDICATE)
            if any(relationship for relationship, _ in checked.reads):
                raise _Refused("a filter reads through a relationship, which a group forbids")
            filter_sql = fs.render_sql(
                node, checked, fs.column_reader(dialect, "t"), dialect, predicate=True
            )
        if function == "count":
            if spec.get("column") is not None:
                raise _Refused("count takes no column")
            inner = (
                "COUNT(*)" if filter_sql is None else f"COUNT(CASE WHEN {filter_sql} THEN 1 END)"
            )
        else:
            source = _plain_column(expose, spec.get("column"), f"the {name} column")
            assert source.type is not None
            kind = source.type.type.kind
            if function == "sum" and (kind != NUMBER or source.type.type.scale is None):
                raise _Refused(f"sum takes a number of bounded scale, not {source.name!r}")
            if function != "sum" and kind not in ORDERABLE:
                raise _Refused(f"{function} takes an orderable column, not {source.name!r}")
            if function != "sum" and source.type.is_float:
                raise _Refused(f"{function} takes no floating-point column, not {source.name!r}")
            value = f"{alias}.{q(source.name)}"
            if dialect == "postgres" and kind == STRING:
                value = f'({value} COLLATE "C")'
            if filter_sql is not None:
                value = f"CASE WHEN {filter_sql} THEN {value} END"
            inner = f"{_SUMMARIES[function]}({value})"
        over = f"PARTITION BY {partition}"
        if rows == "before":
            over += f" ORDER BY {ordering} ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING"
        items.append(f"{inner} OVER ({over}) AS {q(name)}")
    member = " AND ".join(f"{alias}.{q(c)} IS NOT NULL" for c in dict.fromkeys([*by, *order]))
    model, typed = cond.with_summaries(expose.model, group)
    if len(typed) != len(summaries):
        raise _Refused("a summary has no FLUID SQL/1 type")

    def select(table: str, columns: Sequence[str] = ()) -> str:
        # Only the declared columns the rule reads, never ``*``: a physical column the contract
        # does not declare (and a summary may share its name) must not reach the rule.
        named = [f"{alias}.{q(c)}" for c in columns if c in expose.model.columns]
        return f"SELECT {', '.join(named + items)} FROM {table} AS {alias} WHERE {member}"

    return select, model


# -- descriptions ----------------------------------------------------------------------------


def _parse(text: str) -> Optional[n.Node]:
    try:
        return fs.parse(text)
    except fs.FluidSqlError:
        return None


def _canonical(text: Any) -> str:
    node = _parse(text) if isinstance(text, str) else None
    return fs.canonical(node) if node is not None else repr(text)


def _describe(inv: Mapping[str, Any], *, strip_stop: bool = False) -> str:
    if isinstance(inv.get("description"), str) and inv["description"].strip():
        text = inv["description"].strip()
    elif "check" in inv:
        text = f"{_canonical(inv['check'])} holds"
    elif "derive" in inv and "expr" in inv:
        text = f"{inv['derive']} is {_canonical(inv['expr'])}"
    elif "derive" in inv and isinstance(inv.get("aggregate"), Mapping):
        agg = inv["aggregate"]
        what = agg.get("function")
        if agg.get("column"):
            what = f"{what}({agg['column']})"
        text = f"{inv['derive']} is the {what} of its {agg.get('from')} rows via {agg.get('via')}"
        if agg.get("filter"):
            text += f" where {_canonical(agg['filter'])}"
    elif isinstance(inv.get("dependency"), Mapping):
        dep = inv["dependency"]
        text = (
            f"{', '.join(map(str, as_list(dep.get('from'))))} determines "
            f"{', '.join(map(str, as_list(dep.get('to'))))}"
        )
    else:
        text = "a declared invariant"
    if isinstance(inv.get("when"), str):
        if strip_stop:
            # a condition's written description often ends in a stop: join without doubling it
            # (an invariant's text stays as it always was)
            text = text.rstrip(".,;:!? \t\r\n") or text
        text += f", on rows where {_canonical(inv['when'])}"
    return text


def _describe_condition(rule: Mapping[str, Any]) -> str:
    """A condition's text for a report: its own description, else what its check says."""
    text = _describe(rule, strip_stop=True)
    group = rule.get("group")
    by = [c for c in as_list(as_dict(group).get("by")) if isinstance(c, str)]
    if by and not (isinstance(rule.get("description"), str) and rule["description"].strip()):
        text += f", within each group of {', '.join(by)}"
    return text


def _condition_band(rule: Mapping[str, Any]) -> Optional[Band]:
    """The band of violating percent a condition's share is, or ``None`` when it has none: a
    threshold outside 0 to 1 or with more than 15 significant digits in the percentage it
    allows, or an operator that is not one of the five (``!=`` has no band)."""
    operator = cond.BAND_OPERATORS.get(cond.operator_of(rule))
    percent = cond.violating_percent(cond.threshold_of(rule))
    if operator is None or percent is None or cond.band_digits(percent) > 15:
        return None
    return Band(operator, cond.band_value(percent), "percent", vacuous=True)


def _describe_placeholders(name: str, block: Mapping[str, Any]) -> str:
    listed = [repr(v) for v in as_list(block.get("values"))]
    listed += [f"{p!r}…" for p in as_list(block.get("prefixes"))]
    return f"Rows of {name} holding a placeholder value ({', '.join(listed) or 'none listed'})"


def _band(entry: Mapping[str, Any], default: Optional[Band] = NO_VIOLATION) -> Optional[Band]:
    for op in OPERATORS:
        if op in entry:
            unit = entry.get("unit") if entry.get("unit") in ("rows", "percent") else "rows"
            return Band(op, entry[op], unit)
    return default
