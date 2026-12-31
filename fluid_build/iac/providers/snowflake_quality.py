# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake table's quality rules as data metric functions (DMFs) the module attaches.

``contract.dq.rules`` entries that one of Snowflake's system DMFs measures the way ``fluid test``
judges the rule become associations on the table, each with an expectation, so Snowflake checks
them on its own schedule and ``SYSTEM$EVALUATE_DATA_QUALITY_EXPECTATIONS`` reports a violated
one. Every rule still runs as a dbt test and in ``fluid test``; a rule no DMF measures the same
way stays there only, and the plan says so.

What each rule becomes, measured on a Snowflake account:

* ``completeness``: ``NULL_COUNT`` = 0 with no threshold (or ``>= 1``), else ``NULL_PERCENT``
  against ``100 * (1 - threshold)`` with the operator turned around, for each listed column;
* ``uniqueness`` over one column: ``DUPLICATE_PERCENT`` = 0, which leaves NULLs out as
  ``fluid test`` does (``DUPLICATE_COUNT`` counts NULL as a value); over several columns,
  ``DUPLICATE_COUNT`` = 0 when every column of the key is required; only a rule that asks for
  every value to be unique;
* ``valid_values`` with listed values (and nothing else to check): ``ACCEPTED_VALUES`` = 0,
  with a NULL accepted as ``fluid test`` skips it (``c -> c IS NULL OR c IN (...)``);
* the three kinds above are attached on a DATE, FLOAT, NUMBER, TIMESTAMP_LTZ, TIMESTAMP_NTZ,
  TIMESTAMP_TZ or VARCHAR column only, as Snowflake refuses those functions on other types;
* ``freshness`` with a window: ``FRESHNESS`` <= the window in seconds, on a DATE,
  TIMESTAMP_LTZ or TIMESTAMP_TZ column (Snowflake refuses TIMESTAMP_NTZ), or on the table,
  which measures its last change, when the rule names no column. Both read the latest value
  that is not NULL (measured: the same age in seconds).

One difference stays: on an empty table, or a freshness column with no value, these DMFs return
0 or NULL, which violates no expectation, where ``fluid test`` fails the rule. Snowflake takes
no condition on a NULL value in an expectation (``VALUE IS NOT NULL`` is refused, measured).

The provider (snowflakedb/snowflake 2.25.0) has no DMF resource or table attribute, so each
association is a ``snowflake_execute``. Snowflake drops every association, and the table's
schedule, when a table is created again (a dbt build's CREATE OR REPLACE). An execute is not
read back, so a ``terraform_data`` holds the table's ``created_on`` and replaces the executes
when it changes: the apply after such a build attaches them again, and the plan after that is
empty (the OpenTofu documentation's ``replace_triggered_by`` pattern, as the AWS and BigQuery
emitters use it). Removing an association that a recreated table no longer has, or whose table
is gone, is not an error (SQLCODE 510110, 002003). Adding one where something else attached the
same DMF to the same columns first is (510151): the module does not take over an association it
finds before its own. A drop names the DMF and its columns only, so one attached to the same
columns after a rebuild and before the next apply is replaced by the module's.

The schedule: ``TRIGGER_ON_CHANGES`` is set on a table that has no ``DATA_METRIC_SCHEDULE`` of
its own, so a table that had one keeps it, and the module never unsets one. The contract has no
field for it: ``contract.dq.monitoring.window`` is not described as when checks run, so it is not
read as a schedule. ``contract.dq.monitoring.enabled: false`` attaches nothing (as for Databricks
quality monitoring, ``databricks_quality.py``). Snowflake runs the DMFs as serverless compute,
billed to the account; they need Enterprise Edition, and ``EXECUTE DATA METRIC FUNCTION`` on the
account for the table's owner role. Attaching one needs OWNERSHIP of the table for the role that
runs ``fluid apply``; a build that creates the table again leaves it owned by the role the build
ran as (``execution.runtime.resources.role``, else ``SNOWFLAKE_ROLE``), which may be another.
Snowflake attaches a DMF without the EXECUTE grant (measured), and
documents the association as suspended (``SCHEDULE_STATUS``
``SUSPENDED_INSUFFICIENT_PRIVILEGE_TO_EXECUTE_DATA_METRIC_FUNCTION``), which ``fluid verify``
reports.

Only a plain table the module creates gets DMFs: Snowflake refuses ``TRIGGER_ON_CHANGES`` on a
view, and the plan names the views and Iceberg tables whose rules stay in dbt and ``fluid test``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

from ...util.dq_checks import reading_of
from ..naming import safe_ident, tofu_ref
from ..provider_match import is_cloud
from .snowflake_bindings import snowflake_column_name
from .snowflake_identifiers import identifier_problem
from .snowflake_platform import is_snowflake_iceberg

#: The schedule set on a table that has none of its own.
DEFAULT_SCHEDULE = "TRIGGER_ON_CHANGES"

#: Snowflake's errors a drop of an association can meet when there is none to drop: the table
#: does not have it (a table created again), or the table is gone (002003, dropped outside the
#: module). Any other error is raised, so a drop that did not happen fails the apply.
_NOTHING_TO_DROP = (510110, 2003)

#: The column types Snowflake's FRESHNESS takes.
_FRESHNESS_TYPES = frozenset({"DATE", "TIMESTAMP_LTZ", "TIMESTAMP_TZ"})

#: The column types NULL_COUNT, NULL_PERCENT, DUPLICATE_COUNT, DUPLICATE_PERCENT and
#: ACCEPTED_VALUES take. Snowflake refuses each of them on every other type the module writes
#: (measured: BOOLEAN, VARIANT, TIME, BINARY, which VARBINARY names too, ARRAY, OBJECT,
#: GEOGRAPHY and GEOMETRY).
_VALUE_TYPES = frozenset(
    {"DATE", "FLOAT", "NUMBER", "TIMESTAMP_LTZ", "TIMESTAMP_NTZ", "TIMESTAMP_TZ", "VARCHAR"}
)

#: ``fluid test``'s operator, read the other way round for the share of NULLs.
_NULL_SHARE_OPERATOR = {">=": "<=", ">": "<", "<=": ">=", "<": ">", "==": "=", "!=": "!="}

#: The resource the trigger and the executes are written as.
_EXECUTE = "snowflake_execute"
_TRIGGER = "terraform_data"

#: Every address of this module's resources carries it, for the apply failure hint and the
#: data-loss gate.
ADDRESS_MARK = "_dmf_"

#: The longest expectation name written: a rule id is cut there, before it is made unique.
_NAME_LENGTH = 200


@dataclass(frozen=True)
class Expectation:
    """One expectation of an association: its name and its condition on ``VALUE``."""

    name: str
    condition: str
    #: The rule that asks for it, its id as shown; for messages alone.
    rule: str = field(default="", compare=False)


@dataclass
class Association:
    """One system DMF on some columns of a table, with the expectations the rules ask of it."""

    function: str
    columns: Tuple[str, ...]
    #: ``ACCEPTED_VALUES`` only: the values, as SQL literals.
    values: Tuple[str, ...] = ()
    expectations: List[Expectation] = field(default_factory=list)

    def arguments(self) -> str:
        quoted = [_quoted(c) for c in self.columns]
        if self.function == "ACCEPTED_VALUES":
            # The lambda's parameter must be the column's own name (Snowflake, measured). A
            # NULL is accepted: fluid test leaves it out (Snowflake does too, measured, and the
            # condition says so rather than rely on it).
            column = quoted[0]
            listed = ", ".join(self.values)
            return f"{column}, {column} -> {column} IS NULL OR {column} IN ({listed})"
        return ", ".join(quoted)

    def clause(self) -> str:
        return f"SNOWFLAKE.CORE.{self.function} ON ({self.arguments()})"

    @property
    def values_text(self) -> str:
        """The lambda's body, as Snowflake lists it in ``REF_ARGUMENTS`` (measured: as written);
        empty for a DMF that takes no values."""
        arguments = self.arguments()
        return arguments.split(" -> ", 1)[1] if self.function == "ACCEPTED_VALUES" else ""


@dataclass
class TableQuality:
    """What the module attaches to one table, and the rules it leaves to dbt and fluid test."""

    where: str
    database: str
    schema: str
    table: str
    associations: List[Association] = field(default_factory=list)
    #: ``(rule id as shown, why no DMF measures it)``.
    unmapped: List[Tuple[str, str]] = field(default_factory=list)
    #: An expose of the table declares column masks or row filters.
    restricted: bool = False
    #: ``(rule id as shown, the variables it names that are not filled in)``: not mapped.
    unfilled: List[Tuple[str, Tuple[str, ...]]] = field(default_factory=list)
    #: A rule not filled in may have been the one ``ACCEPTED_VALUES`` list that won.
    values_uncertain: bool = False
    _names: Set[str] = field(default_factory=set)
    _rule_name: str = "RULE"
    _rule_count: int = 0

    @property
    def relation(self) -> str:
        return ".".join(_quoted(part) for part in (self.database, self.schema, self.table))

    def _unique(self, base: str) -> str:
        name, number = base, 1
        while name in self._names:  # a-b and a_b, or a_b and a second a_b
            number += 1
            name = f"{base}_{number}"
        self._names.add(name)
        return name

    def begin(self, rule: Mapping[str, Any]) -> None:
        """Reserve the rule's name, of letters, digits and ``_``, unique on the table, whether
        it maps or not: a rule left out (not filled in where verify runs) moves no other
        rule's name. Names are written quoted, so a reserved word is a name too."""
        rule_id = rule.get("id")
        base = re.sub(r"[^0-9A-Za-z_]+", "_", str(rule_id or "")).strip("_").upper() or "RULE"
        if not base[0].isalpha():
            base = f"R_{base}"
        self._rule_name, self._rule_count = self._unique(base[:_NAME_LENGTH]), 0

    def expectation_name(self) -> str:
        """The name of the current rule's next expectation: its own name, then ``__2``, ...
        for one rule over several columns."""
        self._rule_count += 1
        if self._rule_count == 1:
            return self._rule_name
        return self._unique(f"{self._rule_name}__{self._rule_count}")

    def attach(
        self,
        function: str,
        columns: Tuple[str, ...],
        condition: str,
        rule: Mapping[str, Any],
        values: Tuple[str, ...] = (),
    ) -> Optional[str]:
        """Add the expectation, to the association on those columns if there is one. ``None``,
        or why it cannot be attached: Snowflake holds one association of a DMF on a column."""
        asked_by = _shown(rule.get("id") or self._rule_name)
        for association in self.associations:
            if association.function == function and association.columns == columns:
                if association.values != values:
                    return (
                        "another valid_values rule on this column lists other values, and "
                        "Snowflake holds one ACCEPTED_VALUES per column"
                    )
                association.expectations.append(
                    Expectation(self.expectation_name(), condition, asked_by)
                )
                return None
        self.associations.append(
            Association(
                function,
                columns,
                values,
                [Expectation(self.expectation_name(), condition, asked_by)],
            )
        )
        return None


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def literal(value: str) -> str:
    """``value`` as a Snowflake string literal that reads back as ``value``: a quote doubled, a
    backslash doubled, and every character that is not printable ASCII written as ``\\uXXXX``,
    so no line break or direction mark reaches the SQL, the module or the plan as it is."""
    out = []
    for char in value.replace("\\", "\\\\").replace("'", "''"):
        point = ord(char)
        if 0x20 <= point < 0x7F:
            out.append(char)
        elif point <= 0xFFFF:
            out.append(f"\\u{point:04X}")
        else:  # Snowflake reads four hex digits: a character past them as its surrogate pair
            point -= 0x10000
            out.append(f"\\u{0xD800 + (point >> 10):04X}\\u{0xDC00 + (point & 0x3FF):04X}")
    return "'" + "".join(out) + "'"


def _shown(value: Any) -> str:
    """Contract text for a message: what a terminal cannot show as one line replaced."""
    from fluid_build.util.excerpt import printable

    return printable(value)


def _dq(exposure: Mapping[str, Any]) -> Mapping[str, Any]:
    contract = exposure.get("contract")
    dq = contract.get("dq") if isinstance(contract, Mapping) else None
    return dq if isinstance(dq, Mapping) else {}


def _monitoring(exposure: Mapping[str, Any]) -> Mapping[str, Any]:
    monitoring = _dq(exposure).get("monitoring")
    return monitoring if isinstance(monitoring, Mapping) else {}


def _rules(exposure: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    rules = _dq(exposure).get("rules")
    return [r for r in rules if isinstance(r, Mapping)] if isinstance(rules, list) else []


def _columns(exposure: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    contract = exposure.get("contract")
    schema = contract.get("schema") if isinstance(contract, Mapping) else None
    return [c for c in schema if isinstance(c, Mapping)] if isinstance(schema, list) else []


def _label(index: int, exposure: Mapping[str, Any]) -> str:
    expose_id = exposure.get("exposeId") or exposure.get("id")
    return f"exposes[{index}]" + (f" ({_shown(expose_id)})" if expose_id else "")


def _plain_table(binding: Mapping[str, Any]) -> Optional[Tuple[str, str, str]]:
    """``(database, schema, table)`` when the module writes the binding as a plain table."""
    location = binding.get("location")
    if not isinstance(location, Mapping) or binding.get("format") == "snowflake_view":
        return None
    if is_snowflake_iceberg(binding):
        return None
    parts = [location.get("database"), location.get("schema")]
    parts.append(location.get("table") or location.get("view"))
    # Text, or a YAML number read as its text, as the emitter writes it.
    if not all(isinstance(p, (str, int)) and not isinstance(p, bool) and p != "" for p in parts):
        return None
    database, schema, name = (str(p) for p in parts)
    return database, schema, name


def _declared(columns: Sequence[Mapping[str, Any]], name: Any) -> Optional[Mapping[str, Any]]:
    """The declared column a selector names: as written, else without regard to case."""
    if not isinstance(name, str):
        return None
    for column in columns:
        if column.get("name") == name:
            return column
    for column in columns:
        if isinstance(column.get("name"), str) and column["name"].lower() == name.lower():
            return column
    return None


def _number(value: Any) -> Optional[Decimal]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _plain(number: Decimal) -> str:
    text = format(number, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


@dataclass(frozen=True)
class _Column:
    """A declared column a rule names: as the module writes it, and its declaration."""

    written: str
    declared: Mapping[str, Any]


def _column(columns: Sequence[Mapping[str, Any]], name: str) -> "_Column | str":
    """The column, or why a DMF cannot name it."""
    declared = _declared(columns, name)
    if declared is None:
        # The part, not the name: the plan reads the contract with {{ env.NAME }} filled in.
        return "its selector names a column contract.schema does not declare"
    written = snowflake_column_name(declared["name"])
    problem = identifier_problem(written)
    if problem is not None:
        return f"its column cannot be named in SQL ({problem})"
    return _Column(written, declared)


def _named(selector: Any) -> List[str]:
    """The columns a selector names; none for ``*``."""
    from fluid_build.providers.quality_engine import rule_columns

    names = rule_columns(selector)
    return [] if names == ["*"] else names


def _column_type(column: _Column) -> str:
    """The Snowflake type of the column as the module writes it, without its arguments."""
    from .snowflake import _sf_type

    return _sf_type(column.declared.get("type")).split("(")[0]


def _not_taken(function: str, column: _Column) -> Optional[str]:
    """Why ``function`` cannot measure ``column``, or ``None`` when its type is one it takes."""
    sf_type = _column_type(column)
    if sf_type in _VALUE_TYPES:
        return None
    return (
        f"its column is a {sf_type}, and Snowflake's {function} takes a DATE, FLOAT, NUMBER, "
        "TIMESTAMP_LTZ, TIMESTAMP_NTZ, TIMESTAMP_TZ or VARCHAR"
    )


def _completeness(
    table: TableQuality, rule: Mapping[str, Any], columns: Sequence[Mapping[str, Any]]
) -> List[str]:
    names = _named(rule.get("selector"))
    if not names:
        return ["it names no column"]
    threshold, operator = rule.get("threshold"), rule.get("operator", ">=")
    number = _number(threshold)
    if threshold is not None and number is None:
        return ["its threshold is not a number"]
    if not isinstance(operator, str) or operator not in _NULL_SHARE_OPERATOR:
        return ["its operator is not one fluid test reads"]
    reasons: List[str] = []
    for name in names:
        column = _column(columns, name)
        if isinstance(column, str):
            reasons.append(column)
            continue
        if number is None or (number == 1 and operator in (">=", "==")):
            function, condition = "NULL_COUNT", "VALUE = 0"
        else:
            # fluid test's share of non-NULL values, as Snowflake's share of NULLs in percent.
            function = "NULL_PERCENT"
            condition = f"VALUE {_NULL_SHARE_OPERATOR[operator]} {_plain((1 - number) * 100)}"
        refused = _not_taken(function, column)
        reasons += _some(refused or table.attach(function, (column.written,), condition, rule))
    return reasons


def _uniqueness(
    table: TableQuality, rule: Mapping[str, Any], columns: Sequence[Mapping[str, Any]]
) -> List[str]:
    from fluid_build.providers.quality_engine import uniqueness_key

    try:
        key = uniqueness_key(rule.get("selector"), [dict(c) for c in columns])
    except ValueError:  # fluid test and fluid validate say what is wrong with it
        return ["its selector is not a key fluid test reads"]
    if not key or key == ("*",):
        return ["it names no column"]
    threshold, operator = rule.get("threshold"), rule.get("operator", ">=")
    if threshold is not None and not (_number(threshold) == 1 and operator in (">=", "==")):
        return ["it allows repeated values, which no data metric function measures"]
    found = [_column(columns, name) for name in key]
    problems = [c for c in found if isinstance(c, str)]
    if problems:
        return problems
    resolved = [c for c in found if isinstance(c, _Column)]
    # A key's order does not change what repeats: one order, so two rules on one key share it.
    written = tuple(sorted(c.written for c in resolved))
    function = "DUPLICATE_PERCENT" if len(written) == 1 else "DUPLICATE_COUNT"
    refused = [reason for reason in (_not_taken(function, c) for c in resolved) if reason]
    if refused:
        return refused
    if len(written) > 1 and not all(bool(c.declared.get("required", False)) for c in resolved):
        return [
            "its key has a column that is not required, and Snowflake's DUPLICATE_COUNT "
            "counts NULL as a value where fluid test leaves the row out"
        ]
    return _some(table.attach(function, written, "VALUE = 0", rule))


def _valid_values(
    table: TableQuality,
    rule: Mapping[str, Any],
    columns: Sequence[Mapping[str, Any]],
    *,
    typed: bool = False,
) -> List[str]:
    from fluid_build.providers.quality_engine import (
        valid_values_share,
        value_domain,
        whole_domain,
    )

    names = _named(rule.get("selector"))
    if not names:
        return ["it names no column"]
    if valid_values_share(rule) is not None:
        return ["its threshold allows a share of other values, and ACCEPTED_VALUES = 0 does not"]
    reasons: List[str] = []
    for name in names:
        column = _column(columns, name)
        refused = column if isinstance(column, str) else _not_taken("ACCEPTED_VALUES", column)
        if refused:
            reasons.append(refused)
            continue
        # Without the types: a list read from an ``enum(...)`` type would attach a metric that
        # ``fluid verify`` misses on a table applied before, and could take the column's one
        # place from a rule that lists its values.
        # A 0.8.0 contract reads the type: no table of one was applied without it.
        untyped = [{k: v for k, v in c.items() if typed or k != "type"} for c in columns]
        domain = whole_domain(untyped, name) if typed else value_domain(dict(rule), untyped, name)
        if domain is None:
            reasons.append("ACCEPTED_VALUES cannot say all that its column allows")
        elif not domain.values:
            reasons.append("it lists no values")
        elif domain.pattern or domain.bounds or domain.reference is not None:
            reasons.append(
                "its column also declares a pattern, a range or a reference, which "
                "ACCEPTED_VALUES does not check"
            )
        else:
            values = tuple(literal(str(v)) for v in domain.values)
            reasons += _some(
                table.attach("ACCEPTED_VALUES", (column.written,), "VALUE = 0", rule, values)
            )
    return reasons


def _freshness(
    table: TableQuality,
    rule: Mapping[str, Any],
    columns: Sequence[Mapping[str, Any]],
    *,
    operator: str = "<=",
) -> List[str]:
    from fluid_build.providers.quality_engine import parse_duration_seconds

    window = rule.get("window", rule.get("freshness"))
    if window is None:
        return ["it has no window, so fluid test only reports the age"]
    seconds = parse_duration_seconds(str(window))
    if seconds is None:
        return ["its window has no fixed length"]
    condition = f"VALUE {'=' if operator == '==' else operator} {seconds}"
    names = _named(rule.get("selector"))
    if not names:  # the table's last change
        return _some(table.attach("FRESHNESS", (), condition, rule))
    if len(names) > 1:
        return ["it names several columns, and freshness measures one"]
    column = _column(columns, names[0])
    if isinstance(column, str):
        return [column]
    sf_type = _column_type(column)
    if sf_type not in _FRESHNESS_TYPES:
        return [
            f"its column is a {sf_type}, and Snowflake's FRESHNESS takes a DATE, "
            "TIMESTAMP_LTZ or TIMESTAMP_TZ"
        ]
    return _some(table.attach("FRESHNESS", (column.written,), condition, rule))


_MAPPERS = {
    "completeness": _completeness,
    "uniqueness": _uniqueness,
    "valid_values": _valid_values,
    "validity": _valid_values,
    "freshness": _freshness,
}


def _map_rule(
    table: TableQuality,
    rule: Mapping[str, Any],
    columns: Sequence[Mapping[str, Any]],
    fluid_version: Any = None,
) -> List[str]:
    """Attach what the rule becomes; the reasons a part of it is not attached."""
    kind = str(rule.get("type") or "").strip().lower()
    mapper = _MAPPERS.get(kind)
    if mapper is None:
        unchecked = reading_of(rule, columns, fluid_version)
        if unchecked is not None and unchecked.not_checked is not None:
            return [f"it {unchecked.not_checked[0]}"]
        return ["no data metric function measures a rule of its type"]
    reading = reading_of(rule, columns, fluid_version)
    if reading is None:
        return mapper(table, rule, columns)
    if reading.not_checked is not None:
        return [f"it {reading.not_checked[0]}"]
    if mapper is _freshness:
        return _freshness(table, rule, columns, operator=reading.operator)
    if mapper is _valid_values:
        if reading.share is not None:
            return ["it asks for a share of allowed values, and ACCEPTED_VALUES = 0 does not"]
        every_value = {k: v for k, v in rule.items() if k not in ("threshold", "operator")}
        return _valid_values(table, every_value, columns, typed=True)
    return mapper(table, {**rule, "operator": reading.operator}, columns)


#: A placeholder ``{{ env.NAME }}`` left in contract text, and the variable's name.
_UNFILLED = re.compile(r"\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def _unfilled(value: Any) -> Tuple[str, ...]:
    """The variables a placeholder left in ``value`` names (a rule as the plan or verify read
    it: one not set there, or one named like a credential, which is never filled in)."""
    found: Set[str] = set()
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            found.update(_UNFILLED.findall(item))
        elif isinstance(item, Mapping):
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return tuple(sorted(found))


def _map_rules(
    table: TableQuality,
    rules: Sequence[Mapping[str, Any]],
    columns: Sequence[Mapping[str, Any]],
    fluid_version: Any = None,
) -> None:
    """Map each rule in order, each reserving its name first; a rule that still names a
    placeholder is left out and named, never read as its text."""
    for rule in rules:
        table.begin(rule)
        shown = _shown(rule.get("id") or "?")
        names = _unfilled(rule)
        if names:
            table.unfilled.append((shown, names))
            kind = rule.get("type")
            if (
                not isinstance(kind, str)
                or kind.strip().lower() not in _MAPPERS
                or (_MAPPERS[kind.strip().lower()] is _valid_values)
            ):
                table.values_uncertain = True
            listed = ", ".join("{{ env.%s }}" % name for name in names)
            table.unmapped.append((shown, f"it names {listed}, which is not filled in here"))
            continue
        for reason in _map_rule(table, rule, columns, fluid_version):
            table.unmapped.append((shown, reason))


def _some(reason: Optional[str]) -> List[str]:
    return [reason] if reason else []


def _snowflake_exposes(
    contract: Mapping[str, Any],
) -> Iterator[Tuple[int, Mapping[str, Any], Mapping[str, Any]]]:
    exposes = contract.get("exposes")
    for index, exposure in enumerate(exposes if isinstance(exposes, list) else []):
        if not isinstance(exposure, Mapping):
            continue
        binding = exposure.get("binding")
        if isinstance(binding, Mapping) and is_cloud(binding, "snowflake"):
            yield index, exposure, binding


@dataclass
class QualityPlan:
    tables: List[TableQuality] = field(default_factory=list)
    #: Exposes with rules whose relation gets no DMFs: ``(label, what it is)``.
    skipped: List[Tuple[str, str]] = field(default_factory=list)


def _restricted(exposure: Mapping[str, Any]) -> bool:
    """Whether the expose declares column masks or row filters (``policy.authz``)."""
    policy = exposure.get("policy")
    authz = policy.get("authz") if isinstance(policy, Mapping) else None
    if not isinstance(authz, Mapping):
        return False
    return bool(authz.get("columnRestrictions") or authz.get("rowFilters"))


def plan_quality(contract: Mapping[str, Any]) -> QualityPlan:
    """What the module attaches to each Snowflake table of ``contract``, one entry per table
    (two exposes of one table share it), and the exposes whose relation gets none."""
    plan = QualityPlan()
    by_relation: Dict[Tuple[str, str, str], TableQuality] = {}
    for index, exposure, binding in _snowflake_exposes(contract):
        rules = _rules(exposure)
        if not rules or _monitoring(exposure).get("enabled") is False:
            continue
        label = _label(index, exposure)
        relation = _plain_table(binding)
        if relation is None:
            plan.skipped.append((label, _not_a_plain_table(binding)))
            continue
        table = by_relation.get(relation)
        if table is None:
            table = TableQuality(label, *relation)
            by_relation[relation] = table
            plan.tables.append(table)
        table.restricted = table.restricted or _restricted(exposure)
        if any(identifier_problem(name) for name in relation):
            # Refused by the identifier checks, with the place named.
            table.unmapped.append(("*", "its table cannot be named in SQL"))
        else:
            _map_rules(table, rules, _columns(exposure), contract.get("fluidVersion"))
    return plan


def _not_a_plain_table(binding: Mapping[str, Any]) -> str:
    """What a Snowflake relation that gets no data metric functions is, for the plan."""
    if is_snowflake_iceberg(binding):
        return "an Iceberg table"
    return "a view" if binding.get("format") == "snowflake_view" else "no table"


def expected_quality(
    exposure: Mapping[str, Any],
    database: str,
    schema: str,
    table: str,
    contract: Optional[Mapping[str, Any]] = None,
) -> Optional[TableQuality]:
    """What the module attaches to ``exposure``'s table, named as ``fluid verify`` resolved it,
    or ``None`` when ``exposure`` asks for nothing there. With ``contract``, the rules of every
    expose of the same table count, in contract order, as :func:`plan_quality` reads them, so
    a rule another expose's rule took the place of is expected as it is attached."""
    binding = exposure.get("binding")
    relation = _plain_table(binding) if isinstance(binding, Mapping) else None
    if relation is None or not _rules(exposure):
        return None
    if _monitoring(exposure).get("enabled") is False:
        return None
    sharing = [
        other
        for _index, other, other_binding in _snowflake_exposes(contract or {})
        if _plain_table(other_binding) == relation
        and _monitoring(other).get("enabled") is not False
    ] or [exposure]
    expected = TableQuality("expose", database, schema, table)
    version = (contract or {}).get("fluidVersion")
    for other in sharing:
        _map_rules(expected, _rules(other), _columns(other), version)
    return expected if expected.associations or expected.unfilled else None


def _schedule_statement(table: TableQuality) -> str:
    """Set the schedule only when the table has none of its own: a table someone scheduled, or
    one adopted with a schedule, keeps it."""
    relation = table.relation
    return (
        f"BEGIN SHOW PARAMETERS LIKE 'DATA_METRIC_SCHEDULE' IN TABLE {relation}; "
        'LET level VARCHAR := (SELECT "level" FROM TABLE(RESULT_SCAN(LAST_QUERY_ID()))); '
        "IF (level IS NULL OR level <> 'TABLE') THEN "
        f"ALTER TABLE {relation} SET DATA_METRIC_SCHEDULE = '{DEFAULT_SCHEDULE}'; "
        "RETURN 'set'; END IF; RETURN 'kept'; END;"
    )


def _add_statement(table: TableQuality, association: Association) -> str:
    # Quoted: an unquoted name that is a reserved word (a rule id "select") fails (measured).
    expectations = ", ".join(f"{_quoted(e.name)} ({e.condition})" for e in association.expectations)
    return (
        f"ALTER TABLE {table.relation} ADD DATA METRIC FUNCTION {association.clause()} "
        f"EXPECTATION {expectations}"
    )


def _drop_statement(table: TableQuality, association: Association) -> str:
    """Drop the association. A table that no longer has it (created again) or that is gone is
    not an error, so a step whose table went cannot stop every later apply. A role that does not
    own the table still gets 510110 for an association the table does not have (measured)."""
    codes = ", ".join(str(code) for code in _NOTHING_TO_DROP)
    return (
        f"BEGIN ALTER TABLE {table.relation} DROP DATA METRIC FUNCTION {association.clause()}; "
        "RETURN 'dropped'; EXCEPTION WHEN STATEMENT_ERROR THEN "
        f"IF (SQLCODE IN ({codes})) THEN RETURN 'nothing to drop'; END IF; RAISE; END;"
    )


def _container_name(resources: Dict[str, Any], kind: str, ref: Any) -> Optional[str]:
    """The name a table body's ``database`` or ``schema`` gives: its literal text, or the name
    of the ``snowflake_database`` or ``snowflake_schema`` resource it refers to."""
    text = str(ref or "")
    match = re.fullmatch(r"\$\{" + kind + r"\.(\w+)\.name\}", text)
    if match is None:
        return text or None
    body = (resources.get(kind) or {}).get(match.group(1))
    return str(body.get("name")) if isinstance(body, Mapping) else None


def _writes_relation(resources: Dict[str, Any], body: Any, table: Any) -> bool:
    """Whether ``body``, the ``snowflake_table`` under the table's key, is this table: two
    names that fold to one key (``LO-ANS``, ``LO_ANS``) leave one resource, and the module
    attaches nothing to a table it does not write. ``table`` names its ``database``, ``schema``
    and ``table``: a :class:`TableQuality`, or an expiry (``snowflake_lifecycle``)."""
    # The body keeps a YAML number as written; the plan reads it as its text.
    if not isinstance(body, Mapping) or str(body.get("name")) != table.table:
        return False
    return (
        _container_name(resources, "snowflake_database", body.get("database")) == (table.database)
        and _container_name(resources, "snowflake_schema", body.get("schema")) == table.schema
    )


def table_key(cid: str, table: TableQuality) -> str:
    """The name of the ``snowflake_table`` the module writes for the table."""
    return safe_ident(f"{cid}_{table.database}_{table.schema}_{table.table}")


def association_key(key: str, association: Association) -> str:
    """The name of the step that attaches ``association`` to the table ``key``. Keyed by the DMF
    and its columns, never its values: a changed list replaces the one resource (drop, then add),
    where two would race on the same columns."""
    name = hashlib.sha256(
        "\x1f".join((association.function, *association.columns)).encode()
    ).hexdigest()[:12]
    return f"{key}{ADDRESS_MARK}{association.function.lower()}_{name}"


def emit_quality(resources: Dict[str, Any], contract: Mapping[str, Any], cid: str) -> None:
    """Write each table's trigger, schedule and associations, beside the table the module
    writes for it (``snowflake_table.<cid>_<database>_<schema>_<table>``)."""
    plan = plan_quality(contract)
    tables = resources.get("snowflake_table") or {}
    for table in plan.tables:
        if not table.associations:
            continue
        key = table_key(cid, table)
        if not _writes_relation(resources, tables.get(key), table):
            continue
        trigger = f"{key}{ADDRESS_MARK}table"
        resources.setdefault(_TRIGGER, {})[trigger] = {
            # Snowflake gives a table created again a new created_on, and no associations.
            "input": tofu_ref(f"snowflake_table.{key}.show_output[0].created_on"),
        }
        replaced_with = {"replace_triggered_by": [f"{_TRIGGER}.{trigger}"]}
        executes = resources.setdefault(_EXECUTE, {})
        schedule = f"{key}{ADDRESS_MARK}schedule"
        executes[schedule] = {
            "execute": _schedule_statement(table),
            # Never unset: a schedule with no association runs nothing.
            "revert": "SELECT 'the data metric schedule is kept'",
            "depends_on": [f"snowflake_table.{key}"],
            "lifecycle": dict(replaced_with),
        }
        for association in table.associations:
            executes[association_key(key, association)] = {
                "execute": _add_statement(table, association),
                "revert": _drop_statement(table, association),
                "depends_on": [f"{_EXECUTE}.{schedule}"],
                "lifecycle": dict(replaced_with),
            }


def notices(contract: Mapping[str, Any]) -> List[str]:
    """What the plan says: the tables that get data metric functions and when they run, the
    rules no data metric function measures, and the relations that get none."""
    try:
        plan = plan_quality(contract)
    except (AttributeError, TypeError, ValueError, RecursionError):
        return []
    out: List[str] = []
    for table in plan.tables:
        out.extend(_attached_notices(table))
        for rule_id, reason in table.unmapped:
            out.append(
                f"{table.where}: rule {rule_id} is not attached as a data metric function "
                f"({reason}); it runs as a dbt test and in fluid test"
            )
    for label, what in plan.skipped:
        out.append(
            f"{label}: {what}, so its quality rules are not attached as data metric functions; "
            "they run as dbt tests and in fluid test"
        )
    return out


def _attached_notices(table: TableQuality) -> List[str]:
    """What the plan says of a table that gets data metric functions: how many, when they
    run and what that costs, and what they measure that ``fluid test`` does not."""
    if not table.associations:
        return []
    out: List[str] = []
    count = sum(len(a.expectations) for a in table.associations)
    out.append(
        f"{table.where}: {count} quality rule expectation(s) attached as Snowflake data "
        "metric functions, run on every change to the table (unless it has a schedule "
        "of its own) as serverless compute billed to the account. An empty table "
        "violates none of them"
    )
    functions = {(a.function, a.columns) for a in table.associations}
    if any(f == "FRESHNESS" for f, _c in functions):
        out.append(
            f"{table.where}: Snowflake measures freshness when the table changes, so a "
            "table that stops changing is caught by fluid verify, which evaluates it "
            "then, or by a timed DATA_METRIC_SCHEDULE set on the table (fluid apply "
            "keeps it)"
        )
    if table.restricted:
        out.append(
            f"{table.where}: Snowflake runs data metric functions as the table's owner "
            "role, so a column mask or row filter that does not exempt that role makes "
            "them measure masked values and filtered rows"
        )
    if ("FRESHNESS", ()) in functions:
        out.append(
            f"{table.where}: a freshness rule that names no column is checked against "
            "the table's last change (FRESHNESS ON ()), which fluid test does not run"
        )
    return out


#: The data metric functions this module attaches, as their step names spell them.
_FUNCTIONS = (
    "NULL_COUNT",
    "NULL_PERCENT",
    "DUPLICATE_COUNT",
    "DUPLICATE_PERCENT",
    "ACCEPTED_VALUES",
    "FRESHNESS",
)

#: The whole name of each resource this module writes, by type: the trigger, the schedule step
#: and an association step (a table's key, ``_dmf_``, then what it is). Anchored, so no other
#: name of these types matches, and no other type is looked at.
_OWN_NAMES = {
    _TRIGGER: re.compile(r"\w+" + re.escape(ADDRESS_MARK) + "table"),
    _EXECUTE: re.compile(
        r"\w+"
        + re.escape(ADDRESS_MARK)
        + r"(?:schedule|(?:"
        + "|".join(f.lower() for f in _FUNCTIONS)
        + r")_[0-9a-f]{12})"
    ),
}


def _own(address: str, kind: Optional[str] = None) -> bool:
    """``address`` (``<type>.<name>`` in the module's root) is a resource this module writes."""
    written, _, name = (address or "").partition(".")
    if kind is not None and written != kind:
        return False
    pattern = _OWN_NAMES.get(written)
    return pattern is not None and pattern.fullmatch(name) is not None


def quality_definitions(removals: Sequence[Tuple[str, str]]) -> List[str]:
    """The removals that are this module's: an association, the schedule step or the trigger.
    They hold no data: an association is configuration on the table (the table keeps its rows,
    and Snowflake keeps the results of its earlier runs apart from it), the schedule is never
    unset, and the trigger holds a timestamp. So the data-loss gate does not count them. A table
    created again replaces them all on the next apply, which must not stop on that."""
    return [address for address, kind in removals if _own(address, kind)]


def apply_failure_hint(diagnostic: Mapping[str, str]) -> Optional[str]:
    """The way on for one failed apply diagnostic (its ``address``, ``summary`` and ``detail``),
    or ``None``: only for a resource this module writes, and only for a text measured on
    Snowflake, read from the summary and the detail both. Each hint names its step."""
    address = str(diagnostic.get("address") or "")
    if not _own(address):
        return None
    text = f"{diagnostic.get('summary') or ''} {diagnostic.get('detail') or ''}"
    if "510151" in text or "already has the data metric function" in text:
        return (
            f"{address}: something else attached this data metric function to the same columns "
            "of the table. Drop that one (ALTER TABLE ... DROP DATA METRIC FUNCTION) or remove "
            "the rule, then apply again"
        )
    if "FRESHNESS$" in text:  # FRESHNESS on a column type it does not take
        return (
            f"{address}: the column's type in the table is not one Snowflake's FRESHNESS takes "
            "(DATE, TIMESTAMP_LTZ or TIMESTAMP_TZ). Make the build create the type the contract "
            "declares, or remove the freshness rule"
        )
    if "003001" in text or "Insufficient privileges to operate on" in text:
        return (
            f"{address}: the role running fluid apply does not own the table, and attaching data "
            "metric functions needs OWNERSHIP of it. A build that creates the table again "
            "leaves it owned by the role the build ran as (execution.runtime.resources.role, "
            "else SNOWFLAKE_ROLE): run the build and fluid apply as one role, or set "
            "contract.dq.monitoring.enabled: false"
        )
    return None
