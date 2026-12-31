# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract's data-quality rules, read as checks an engine can run.

``exposes[].contract.dq.rules[]`` (``$defs.dqRule``, closed in FLUID 0.7.x: ``id``, ``type``,
``selector``, ``threshold``, ``operator``, ``window``, ``severity``, ``description``, ``tags``,
``labels``, and ``check``, ``when`` and ``group`` of a ``condition``) says what must hold. :func:`read_rules` reads each rule once, into
:class:`DqCheck` values that say how, for whichever engine runs them (the Databricks dbt job
first: ``iac/providers/databricks_dbt_tests.py``), and into a :class:`DqRefusal` for each rule
no check can run as written. A rule is never skipped in silence.

How each rule type reads:

* ``completeness``: ``not_null`` on each selected column. ``selector`` may list several,
  comma-separated; each gets its own check.
* ``uniqueness``: ``unique`` on the one selected column. A list is one key, as ``fluid test``
  reads it: the combination of the columns must be unique, and a row with a NULL in any of them
  is not counted. It is one check with ``column`` unset and ``key`` set. A column named twice or
  one the schema does not declare is refused.
* ``valid_values``: a valid value of each selected column is what ``fluid test`` takes it
  to be (``providers/quality_engine.py::value_domain``): the values the rule itself lists
  (``"<column> valid values: A, B."`` in its description), or else every declaration the
  column makes, which must all hold: its first ``enum`` (``"A | B"`` or ``"A,B"``), ``regex``
  and ``range`` (``">= 0"``, ``">= 0 and <= 100"`` or ``"between 0 and 100"``)
  validationRule, and its ``labels.references: <product id>.<column>``, the foreign-key
  convention the Unity Catalog keys read too; ``consumes[]`` says which of that product's
  exposes holds the column. Each is a check. A column that declares none of these gives the
  values of its ``enum(...)`` type. With none, the rule is refused.
* ``accuracy``: every value of each selected column meets ``<operator> <threshold>``, the bound
  ``fluid test`` checks (``providers/quality_engine.py::_check_accuracy``). A column the schema
  declares with a text, date, time, timestamp, boolean or binary type is refused, as ``fluid test``
  reads it as not executed (``bound_rule_columns``); a numeric or undeclared type is checked.
* ``freshness``: the newest value of the one selected date or timestamp column is no older than
  ``window`` (ISO 8601). ``operator`` ``<=`` (the default) allows exactly the window's age;
  ``<`` does not.
* ``schema``: each contract column, or each selected one, exists with its declared type.
  Columns the contract does not declare are left alone (additive evolution).
* ``condition``: refused here, with the reason. It is a FLUID SQL/1 predicate over a row and its
  group, judged by ``fluid test`` with the declared rules about valid data
  (``providers/quality_invariants.py``); a Databricks dbt job writes it as a test of its own
  (``iac/providers/databricks_dbt_tests.py``), which takes this refusal as no refusal. A Lakeflow
  pipeline has no expectation for it, so its refusal stands there.
* ``anomaly_detection`` and ``drift_detection``, whatever the selector: refused. Databricks
  data quality monitoring learns an anomaly's bounds from the table's history
  (``iac/providers/databricks_quality.py``), which a check of the table as it stands cannot do.
  ``fluid test`` reads the same rule as a row count (``*``) or a bound on one column, and as not
  executed over a column list or when it names a window.

``threshold`` is the share of rows that pass, from 0 to 1: the non-null share for
completeness and the distinct share of non-null values for uniqueness, as ``fluid test``
computes them, and for valid_values the share of non-null values that are allowed (``fluid
test`` reads a share for ``>=`` and ``>`` below 1, ``util/quality_rule_readers.py::
valid_values_share``, and checks every value otherwise). ``1.0`` with ``>=``
or ``==`` (or no threshold at all) means every row, a per-row check; anything else is a
:attr:`DqCheck.share`. Accuracy's threshold is its bound, not a share; freshness and schema
rules take none.

``severity``: ``critical`` and ``error`` fail the run (``error``); ``warn`` and ``info`` are
reported and do not (``warn``), the two levels a dbt test has.

FLUID 0.8.0 gives the rules other meanings, and :func:`reading_of` is the one place that says
which: every reader of a rule asks it, and reads a 0.7 contract as described above when it
answers ``None``. In a 0.8.0 contract ``completeness``, ``uniqueness``, ``valid_values`` and
``accuracy`` are shares of rows from 0 to 1, held to ``operator`` (``>=`` when none is named),
and without a ``threshold`` the share has to be 1. ``accuracy`` is the share of rows that are
right, as the description says, which forge cannot check. ``freshness`` compares the age of the
newest value with ``window`` by ``operator`` (``<=`` when none is named). A ``valid_values``
rule of 0.8.0 asks the column alone, and everything it says
(``util/quality_rule_readers.py::allowed_by_column``). A rule forge cannot
check is **not checked**: never passed, and it stops no run. A rule whose data holds nothing to
measure (no rows, a column without any value) is a third result of the same kind,
**nothing to measure**, which only a run can tell.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from fluid_build._schema_versions import from_08_on
from fluid_build.util.column_reference import split_reference
from fluid_build.util.dq_rule_kind import is_condition
from fluid_build.util.quality_rule_readers import Allowed, allowed_by_column

#: ``dqRule.severity`` -> the level its checks run at.
SEVERITIES: Dict[str, str] = {"critical": "error", "error": "error", "warn": "warn", "info": "warn"}

#: The comparisons a threshold or a bound may use (``$defs.dqRule.operator``).
OPERATORS = (">=", ">", "<=", "<", "==", "!=")

#: What a check asserts; an engine renders each kind or refuses the check.
KINDS = (
    "not_null",
    "unique",
    "accepted_values",
    "regex",
    "bounds",
    "reference",
    "freshness",
    "schema",
)

#: The base types a freshness check can measure.
_TEMPORAL = ("date", "datetime", "smalldatetime", "timestamp")

_NAME_RE = re.compile(r"[^0-9a-z_]+")
#: A control character, or a UTF-16 surrogate with no partner (YAML's "\ud83d" escape
#: loads one), which no UTF-8 file can hold: refused wherever a rule's text reaches a check.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


#: The rule types whose measure is a share of rows that pass.
_SHARE_TYPES = ("completeness", "uniqueness", "valid_values", "validity")


def reads_as_0_8(fluid_version: Any) -> bool:
    """Whether a contract of ``fluid_version`` has the rules of FLUID 0.8.0."""
    return from_08_on(fluid_version)


@dataclass(frozen=True)
class Reading:
    """What one rule of a 0.8.0 contract measures, and against which limit."""

    #: How the measured value stands to :attr:`limit`: the measured value on the left.
    operator: str = ">="
    #: A share from 0 to 1, the age in seconds (``freshness``), or the number as written
    #: (``anomaly_detection``).
    limit: Optional[float] = None
    #: ``(reason, fix)`` when forge cannot check the rule, whatever the data holds.
    not_checked: Optional[Tuple[str, str]] = None

    @property
    def share(self) -> Optional[Tuple[str, float]]:
        """``(operator, share)`` a share rule asks for; ``None`` when every row has to pass."""
        if self.limit is None or (self.limit == 1.0 and self.operator in (">=", "==")):
            return None
        return (self.operator, self.limit)


def unsaid(allowed: Allowed, name: str) -> Optional[Tuple[str, str]]:
    """``(reason, fix)`` why a ``valid_values`` rule cannot pass on column ``name``, whatever
    its values: it says nothing, or something forge-cli cannot read. ``None`` otherwise."""
    if allowed.unread:
        return (
            f"reads column '{name}', of which forge-cli cannot read "
            f"{' and '.join(allowed.unread)}",
            "Write it as an enum, regex or range validationRule: until then the rule cannot pass",
        )
    if not allowed.readable:
        return (
            f"has nothing to compare with: column '{name}' does not say what is allowed",
            "Write it in its type, such as enum('a','b'), or in its validationRules",
        )
    return None


def _no_column(selector: str, columns: List[Mapping[str, Any]]) -> Optional[Tuple[str, str]]:
    """``(reason, fix)`` when a part of ``selector`` is no column of ``columns``, by its name in
    any case; ``None`` otherwise, for ``*``, and without columns, when nothing is known."""
    declared = [str(column.get("name", "")) for column in columns]
    if not declared or selector == "*":
        return None
    known = {name.lower() for name in declared}
    in_names = set("_$").union(*declared)  # what a name may hold beside letters and digits
    for part in (part.strip() for part in selector.split(",")):
        if not part or part.lower() in known:
            continue
        if all(char.isalnum() or char in in_names for char in part):
            return (
                f"names the column {part!r}, which the output does not have",
                "Name a column of contract.schema",
            )
        # A call with a comma in it was split: name the selector as written.
        written = part if part.count("(") == part.count(")") else selector
        return (
            f"names {written!r}, which is no column but an expression, and forge-cli does not "
            "read expressions there",
            "Name the column alone, and write a condition over rows as an expression in "
            "contract.quality[]",
        )
    return None


def reading_of(rule: Any, columns: Any, fluid_version: Any) -> Optional[Reading]:
    """``rule`` of an expose whose ``contract.schema`` is ``columns``, read as FLUID 0.8.0
    defines it; ``None`` for a contract before 0.8.0, which every reader reads as it did.

    A ``schema`` rule comes back with nothing to say: ``fluid test`` decides it from the
    table's columns, and an engine or an export without that says so itself.
    """
    if not isinstance(rule, Mapping) or not reads_as_0_8(fluid_version):
        return None
    kind = str(rule.get("type") or "").strip().lower()
    columns = [c for c in columns or [] if isinstance(c, Mapping)]
    selector = rule.get("selector")
    selector = selector.strip() if isinstance(selector, str) else ""
    wrong = _no_column(selector, columns)
    if wrong:
        return _cannot(*wrong)
    if kind in _SHARE_TYPES:
        return _share_reading(rule, kind, selector, columns)
    if kind == "accuracy":
        return _cannot(
            "is an accuracy rule: the share of rows that are right, as its description says, "
            "which forge-cli cannot check",
            "Write what a right value is in the validationRules of the column, and check it "
            "with a valid_values rule",
        )
    if kind == "freshness":
        return _freshness_reading(rule, selector)
    if kind == "drift_detection":
        return _cannot(
            "compares the values with how they were before, and forge-cli keeps no record of "
            "earlier data",
            "Check it with a tool that keeps that history",
        )
    if kind == "anomaly_detection":
        return _anomaly_reading(rule, selector, columns)
    return Reading()


def _cannot(reason: str, fix: str) -> Reading:
    return Reading(not_checked=(reason, fix))


def _window(rule: Mapping[str, Any]) -> Any:
    """The rule's ``window``, read as ``fluid test`` reads it; ``None`` for a blank one."""
    window = rule.get("window", rule.get("freshness"))
    return None if isinstance(window, str) and not window.strip() else window


def _share_reading(
    rule: Mapping[str, Any], kind: str, selector: str, columns: List[Mapping[str, Any]]
) -> Reading:
    from fluid_build.providers.quality_engine import (
        UniquenessKeyError,
        is_column_list,
        rule_columns,
        uniqueness_key,
    )

    window = _window(rule)
    if window is not None:
        return _cannot(
            f"names a window ({window!r}), and forge-cli cannot tell which rows fall in it",
            "Remove window to check every row",
        )
    names = rule_columns(selector)
    if not names or selector == "*":
        return _cannot("names no column", "Set selector to the column it is about")
    if kind == "uniqueness" and is_column_list(selector):
        try:
            uniqueness_key(selector, [dict(c) for c in columns])
        except UniquenessKeyError as exc:
            return _cannot(exc.problem, exc.fix)
    if kind in ("valid_values", "validity"):
        found = [allowed_by_column(columns, name) for name in names]
        left = unsaid(found[0], names[0])
        if left and not any(allowed.readable for allowed in found):
            return _cannot(*left)
    threshold = rule.get("threshold")
    if threshold is None:
        return Reading(operator="==", limit=1.0)
    share = _finite(threshold)
    if share is None or not 0.0 <= share <= 1.0:
        return _cannot(
            f"has threshold {threshold!r}, and a threshold is a share of rows from 0 to 1",
            "Write 0.99 for 99 percent",
        )
    return Reading(operator=str(rule.get("operator") or ">=").strip(), limit=share)


def _freshness_reading(rule: Mapping[str, Any], selector: str) -> Reading:
    from fluid_build.providers.quality_engine import parse_duration_seconds, rule_columns

    names = rule_columns(selector)
    if not names or selector == "*":
        return _cannot(
            "names no column that holds the time", "Set selector to the column that holds it"
        )
    if len(names) > 1:
        return _cannot(
            f"names {len(names)} columns, and the age is measured on one",
            "Set selector to the one column that holds the time",
        )
    window = _window(rule)
    if window is None:
        return _cannot(
            "names no window, which leaves the age of the data without a limit",
            "State a window, such as PT24H",
        )
    try:
        seconds = parse_duration_seconds(str(window))
    except (OverflowError, ValueError):
        seconds = None  # more digits than a duration holds
    if seconds is None:
        return _cannot(
            f"names a window ({window!r}) that has no fixed length",
            "Write it in weeks, days, hours, minutes or seconds, such as P30D",
        )
    return Reading(operator=str(rule.get("operator") or "<=").strip(), limit=seconds)


def _anomaly_reading(
    rule: Mapping[str, Any], selector: str, columns: List[Mapping[str, Any]]
) -> Reading:
    from fluid_build.providers.quality_engine import (
        BoundRuleError,
        bound_rule_columns,
        window_not_applied,
    )

    unapplied = window_not_applied(
        "anomaly_detection", selector, rule.get("window", rule.get("freshness"))
    )
    if unapplied is not None:
        return _cannot(*unapplied)
    if not selector:
        return _cannot(
            "names neither a column nor the rows",
            "Set selector to * for the number of rows, or to a column",
        )
    threshold = rule.get("threshold")
    if selector != "*":
        try:
            bound_rule_columns("anomaly_detection", selector, [dict(c) for c in columns])
        except BoundRuleError as exc:
            return _cannot(exc.problem, exc.fix)
        if threshold is None:
            return _cannot(
                "states no limit, and forge-cli has no method of its own to tell what is "
                "unusual in a column",
                "State a threshold and an operator",
            )
    return Reading(operator=str(rule.get("operator") or ">=").strip(), limit=threshold)


@dataclass(frozen=True)
class Reference:
    """Where a value must exist: ``column`` of a table of ``product_id``. ``expose_id`` is the
    expose ``consumes[]`` lists that product by, or ``None`` when it does not list it."""

    product_id: str
    expose_id: Optional[str]
    column: str


@dataclass(frozen=True)
class DqCheck:
    """One check of one rule, on one column or on the table."""

    #: Unique among the checks :func:`read_rules` returned together: the rule id (lower case,
    #: ``[0-9a-z_]``), then ``__<column>`` for one of several columns, then ``__<kind>`` for
    #: one of several declarations on a column.
    name: str
    rule_id: str
    rule_type: str
    expose_id: str
    #: One of :data:`KINDS`.
    kind: str
    #: ``error`` or ``warn`` (:data:`SEVERITIES`).
    severity: str
    column: Optional[str] = None
    #: ``unique`` over a list of columns: the columns whose combination is the key (``column``
    #: is then ``None``). Empty for a check of one column.
    key: Tuple[str, ...] = ()
    #: ``(operator, threshold)``: the share of rows that must pass. ``None``: every row.
    share: Optional[Tuple[str, float]] = None
    #: ``accepted_values``: the allowed values, as text.
    values: Tuple[str, ...] = ()
    #: ``regex``: the pattern every value matches.
    pattern: Optional[str] = None
    #: ``bounds``: ``(operator, number)`` pairs every value meets.
    bounds: Tuple[Tuple[str, float], ...] = ()
    #: ``reference``: where every value must exist.
    reference: Optional[Reference] = None
    #: ``freshness``: the oldest the newest value may be, in seconds.
    max_age_seconds: Optional[int] = None
    #: ``freshness``: the newest value must be younger than the window, not at it.
    strict: bool = False
    #: ``schema``: ``(column, FLUID type)`` for each column that must exist.
    columns: Tuple[Tuple[str, str], ...] = ()
    #: ``freshness`` of a 0.8.0 contract: how the age stands to :attr:`max_age_seconds`. A
    #: column without any value then holds nothing to measure, and no row is returned.
    age_operator: Optional[str] = None
    #: The rule as written, for an engine with more levels than two (Lakeflow fails an
    #: update on ``critical`` and drops the row on ``error``) or a report with one row per
    #: rule: its ``severity`` (lower case), ``threshold`` and ``operator``.
    rule_severity: str = ""
    rule_threshold: Optional[float] = None
    rule_operator: Optional[str] = None


@dataclass(frozen=True)
class DqRefusal:
    """A rule that cannot run as written: what is wrong, and what to change."""

    rule_id: str
    expose_id: str
    message: str
    fix: str
    #: The rule's ``type``: an engine that runs some types another way (Databricks data quality
    #: monitoring learns ``anomaly_detection`` bounds itself) can tell which refusals are its own.
    rule_type: str = ""
    #: The one refusal such an engine takes over: the rule is judged against the table's
    #: history. A rule it cannot read either (a bad severity, an id holding a control
    #: character) is refused with ``needs_history`` false, as any other.
    needs_history: bool = False


@dataclass
class DqRules:
    """The checks for some exposes' rules, and every refusal."""

    checks: List[DqCheck] = field(default_factory=list)
    refusals: List[DqRefusal] = field(default_factory=list)
    #: The rules of a 0.8.0 contract that are not checked (:func:`reading_of`), each with the
    #: reason: no test, and no refusal, because they stop no run.
    not_checked: List[DqRefusal] = field(default_factory=list)


def read_rules(contract: Mapping[str, Any], exposes: Sequence[Mapping[str, Any]]) -> DqRules:
    """The checks for every ``contract.dq.rules[]`` entry of ``exposes``, named uniquely
    across them, and a refusal for each rule none can run."""
    out = DqRules()
    consumes = [c for c in contract.get("consumes") or [] if isinstance(c, Mapping)]
    product = str(contract.get("id") or "")
    version = contract.get("fluidVersion")
    taken: Set[str] = set()
    for exposure in exposes:
        expose_id, columns, rules = _parts(exposure)
        for rule in rules:
            reader = _Rule(rule, expose_id, columns, consumes, product, version)
            checks = reader.read()
            out.not_checked.extend(reader.not_checked)
            out.refusals.extend(reader.refusals)
            out.checks.extend(_unique(check, taken) for check in checks)
    return out


def has_rules(exposes: Sequence[Mapping[str, Any]]) -> bool:
    """Whether any of ``exposes`` declares a ``contract.dq.rules[]`` entry."""
    return any(_parts(exposure)[2] for exposure in exposes if isinstance(exposure, Mapping))


def _parts(
    exposure: Mapping[str, Any],
) -> Tuple[str, List[Mapping[str, Any]], List[Mapping[str, Any]]]:
    """An expose's id, its named schema columns and its DQ rules."""
    spec = exposure.get("contract")
    spec = spec if isinstance(spec, Mapping) else {}
    dq = spec.get("dq")
    dq = dq if isinstance(dq, Mapping) else {}
    columns = [
        c
        for c in spec.get("schema") or []
        if isinstance(c, Mapping) and isinstance(c.get("name"), str) and c["name"]
    ]
    rules = dq.get("rules")
    rules = [r for r in rules if isinstance(r, Mapping)] if isinstance(rules, list) else []
    return str(exposure.get("exposeId") or ""), columns, rules


def _base_name(rule_id: str) -> str:
    return _NAME_RE.sub("_", rule_id.lower()).strip("_") or "rule"


def _unique(check: DqCheck, taken: Set[str]) -> DqCheck:
    """``check``, renamed when another check already has its name: ``__<expose>``, then a
    count. Rule ids are unique per expose at most, and nothing promises even that."""
    name = check.name
    if name in taken:
        name = f"{check.name}__{_base_name(check.expose_id)}"
    count = 2
    while name in taken:
        name = f"{check.name}_{count}"
        count += 1
    taken.add(name)
    if name == check.name:
        return check
    return replace(check, name=name)


def _finite(value: Any) -> Optional[float]:
    """``value`` as a finite float; ``None`` for a bool, a non-number, an infinity, NaN, or
    an integer too large for a float (YAML loads any number of digits)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _empty(bounds: Sequence[Tuple[str, float]]) -> bool:
    """Whether no number meets every bound (``between 100 and 0``, ``> 5 and < 1``)."""
    lows = [(v, op == ">") for op, v in bounds if op in (">", ">=")]
    highs = [(v, op == "<") for op, v in bounds if op in ("<", "<=")]
    if not lows or not highs:
        return False
    low = max(lows, key=lambda b: (b[0], b[1]))
    high = min(highs, key=lambda b: (b[0], not b[1]))
    return low[0] > high[0] or (low[0] == high[0] and (low[1] or high[1]))


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def _declared(column: Mapping[str, Any], kind: str) -> Optional[str]:
    """The constraint of the column's first ``kind`` validationRule, as ``fluid test`` picks
    it (``providers/quality_engine.py::column_constraint``)."""
    rules = column.get("validationRules")
    for entry in rules if isinstance(rules, list) else []:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("type") or "").strip().lower() != kind:
            continue
        constraint = entry.get("constraint")
        if isinstance(constraint, str) and constraint.strip():
            return constraint.strip()
    return None


def describe(check: DqCheck) -> str:
    """What ``check`` asserts, in a few words, for a report."""
    column = f" {check.column}" if check.column else ""
    if check.key:
        column = f" ({', '.join(check.key)})"
    if check.share is not None:
        return f"{check.rule_type}{column} (share {check.share[0]} {_number(check.share[1])})"
    return f"{check.rule_type}{column}"


class _Rule:
    """One rule being read; its refusals collect in :attr:`refusals`."""

    def __init__(
        self,
        rule: Mapping[str, Any],
        expose_id: str,
        columns: Sequence[Mapping[str, Any]],
        consumes: Sequence[Mapping[str, Any]],
        product: str,
        version: Any = None,
    ) -> None:
        self.rule = rule
        self.rule_id = str(rule.get("id") or "")
        self.type = str(rule.get("type") or "").strip().lower()
        self.expose_id = expose_id
        self.columns = {str(c["name"]): c for c in columns}
        self.consumes = consumes
        self.product = product
        self.refusals: List[DqRefusal] = []
        self.not_checked: List[DqRefusal] = []
        self.of_0_8 = reads_as_0_8(version)
        self.reading = reading_of(rule, columns, version)

    # ── reading ───────────────────────────────────────────────────────────────

    def read(self) -> List[DqCheck]:
        if _CONTROL_RE.search(self.rule_id) or _CONTROL_RE.search(self.expose_id):
            self.refuse(
                "has an id (or its expose's) holding a control character or an unpaired "
                "surrogate",
                "Write the id in plain text.",
            )
            return []
        severity = SEVERITIES.get(str(self.rule.get("severity") or "").strip().lower())
        if severity is None:
            self.refuse(
                f"has severity {self.rule.get('severity')!r}",
                "Set severity to critical, error, warn or info.",
            )
            return []
        if self.reading is not None and self.reading.not_checked is not None:
            self._leave_unchecked(*self.reading.not_checked)
            return []
        reader = {
            "completeness": self._completeness,
            "uniqueness": self._uniqueness,
            "valid_values": self._valid_values,
            "accuracy": self._accuracy,
            "freshness": self._freshness,
            "schema": self._schema,
        }.get(self.type)
        if reader is None:
            if is_condition(self.rule):
                self.refuse(
                    "is a condition: a predicate over the row and its group, which no check "
                    "here can run",
                    "Check it with fluid test, or run the build as a dbt job (fluid apply writes "
                    "it as a dbt test there).",
                )
            elif self.type in ("anomaly_detection", "drift_detection"):
                self.refuse(
                    "has no check of the table as it stands here: an anomaly or a drift is "
                    "judged against the table's history",
                    "Check it with fluid test against the deployed table (it reads an "
                    "anomaly_detection threshold as a row count, and runs no rule that names a "
                    "window), or remove it from this expose.",
                    needs_history=True,
                )
            else:
                self.refuse(
                    "is not a type a check can run",
                    "Use completeness, uniqueness, valid_values, accuracy, freshness or schema.",
                )
            return []
        found = reader()
        if self.refusals:
            if self.of_0_8:  # a rule that cannot run as written is not checked
                self.not_checked, self.refusals = self.refusals, []
            return []
        return self._named(found, severity)

    def _leave_unchecked(self, reason: str, fix: str) -> None:
        self.refuse(reason, f"{fix}.")
        self.not_checked, self.refusals = self.refusals, []

    def _named(self, found: List[Dict[str, Any]], severity: str) -> List[DqCheck]:
        base = _base_name(self.rule_id)
        columns = {item.get("column") for item in found}
        per_column: Dict[Any, int] = {}
        of_kind: Dict[Any, int] = {}
        for item in found:
            per_column[item.get("column")] = per_column.get(item.get("column"), 0) + 1
        checks = []
        for item in found:
            parts = [base]
            if len(columns) > 1 and item.get("column"):
                parts.append(_base_name(item["column"]))
            if per_column[item.get("column")] > 1:
                parts.append(item["kind"])
                key = (item.get("column"), item["kind"])
                of_kind[key] = of_kind.get(key, 0) + 1
                if of_kind[key] > 1:  # a 0.8.0 column with two lists, or two patterns
                    parts.append(str(of_kind[key]))
            checks.append(
                DqCheck(
                    name="__".join(parts),
                    rule_id=self.rule_id,
                    rule_type=self.type,
                    expose_id=self.expose_id,
                    severity=severity,
                    rule_severity=str(self.rule.get("severity") or "").strip().lower(),
                    rule_threshold=self._number_or_none(self.rule.get("threshold")),
                    rule_operator=self._operator_or_none(),
                    **item,
                )
            )
        return checks

    def _completeness(self) -> List[Dict[str, Any]]:
        columns = self._selected(required=True)
        share = self._share()
        return [{"kind": "not_null", "column": c, "share": share} for c in columns]

    def _uniqueness(self) -> List[Dict[str, Any]]:
        from fluid_build.providers.quality_engine import (
            UniquenessKeyError,
            is_column_list,
            uniqueness_key,
        )

        raw = self.rule.get("selector")
        if isinstance(raw, str) and is_column_list(raw):
            share = self._share()
            try:
                listed = uniqueness_key(raw, list(self.columns.values()))
            except UniquenessKeyError as exc:
                self.refuse(exc.problem, f"{exc.fix}.")
                return []
            key = [self._column(name) for name in listed]
            if None in key:
                self.refuse(
                    f"selects {listed[key.index(None)]!r}, which exposes[].contract.schema "
                    "does not declare",
                    "Name columns of the expose's schema, or declare the column there.",
                )
                return []
            return [{"kind": "unique", "key": tuple(str(c) for c in key), "share": share}]
        columns = self._selected(required=True)
        share = self._share()
        return [{"kind": "unique", "column": c, "share": share} for c in columns]

    def _valid_values(self) -> List[Dict[str, Any]]:
        columns = self._selected(required=True)
        share = self._share()
        found: List[Dict[str, Any]] = []
        for name in columns:
            allowed = self._all_it_says(name) if self.of_0_8 else self._allowed(name)
            for item in allowed or []:
                found.append({**item, "column": name, "share": share})
        return found

    def _accuracy(self) -> List[Dict[str, Any]]:
        columns = self._selected(required=True)
        if columns and not self.refusals:
            from fluid_build.providers.quality_engine import BoundRuleError, bound_rule_columns

            try:
                # As fluid test reads it: a column declared with a non-numeric type is refused.
                # Names stay as declared: every emitter here quotes them, as it did before.
                bound_rule_columns(
                    "accuracy",
                    self.rule.get("selector"),
                    list(self.columns.values()),
                    plain_names=False,
                )
            except BoundRuleError as exc:
                self.refuse(exc.problem, f"{exc.fix}.")
                return []
        threshold = _finite(self.rule.get("threshold"))
        operator = self._operator()
        if threshold is None:
            self.refuse(
                "has no finite numeric threshold, the bound each value of an accuracy rule "
                "meets",
                "Set threshold to the bound and operator to the comparison (>= 0, say).",
            )
            return []
        if operator is None:
            return []
        return [
            {"kind": "bounds", "column": c, "bounds": ((operator, threshold),)} for c in columns
        ]

    def _freshness(self) -> List[Dict[str, Any]]:
        columns = self._selected(required=True)
        if self.rule.get("threshold") is not None and not self.of_0_8:
            self.refuse(
                "has a threshold, which a freshness rule does not take: its window is the limit",
                "Remove threshold and put the age limit in window (PT2H, say).",
            )
        operator = str(self.rule.get("operator") or "<=").strip()
        if operator not in (OPERATORS if self.of_0_8 else ("<=", "<")):
            self.refuse(
                f"has operator {operator!r}; a freshness rule bounds the newest value's age from "
                "above",
                "Use <= (no older than the window) or < (younger than it).",
            )
        if len(columns) > 1:
            self.refuse(
                f"selects {len(columns)} columns; a freshness rule measures one date or "
                "timestamp column",
                "Select the one column the age is measured on.",
            )
        window = self.rule.get("window")
        from fluid_build.providers.quality_engine import parse_duration_seconds

        try:
            seconds = parse_duration_seconds(str(window)) if window else None
        except (OverflowError, ValueError):
            seconds = None  # more digits than a duration holds
        if seconds is None:
            self.refuse(
                f"has window {window!r}, which is not a fixed ISO 8601 duration",
                "Set window to a duration such as PT15M, PT2H or P1D (months and years have "
                "no fixed length).",
            )
        for name in columns:
            declared = str(self.columns[name].get("type") or "").strip().lower()
            if not declared.startswith(_TEMPORAL):
                self.refuse(
                    f"measures column {name!r}, of type {declared or 'unknown'}, and the age of "
                    "a value needs a date or timestamp column",
                    "Select a DATE or TIMESTAMP column.",
                )
        if self.refusals:
            return []
        return [
            {
                "kind": "freshness",
                "column": columns[0],
                "max_age_seconds": seconds,
                "strict": operator == "<",
                **({"age_operator": operator} if self.of_0_8 else {}),
            }
        ]

    def _schema(self) -> List[Dict[str, Any]]:
        if self.rule.get("threshold") is not None and not self.of_0_8:
            self.refuse(
                "has a threshold, which a schema rule does not take",
                "Remove threshold from the rule.",
            )
            return []
        columns = self._selected(required=False)
        if self.refusals:
            return []
        names = columns if columns else list(self.columns)
        if not names:
            self.refuse(
                "checks the expose's schema, and exposes[].contract.schema declares no column",
                "Declare the expose's columns.",
            )
            return []
        return [
            {
                "kind": "schema",
                "columns": tuple((n, str(self.columns[n].get("type") or "")) for n in names),
            }
        ]

    # ── parts ─────────────────────────────────────────────────────────────────

    def _selected(self, *, required: bool) -> List[str]:
        """The contract columns ``selector`` names, in its order; ``[]`` for ``*`` or none
        (a refusal when ``required``)."""
        raw = self.rule.get("selector")
        text = raw.strip() if isinstance(raw, str) else ""
        if not text or text == "*":
            if required:
                self.refuse(
                    "selects no column, and it checks columns",
                    "Set selector to the column, or to several, comma-separated.",
                )
            return []
        names: List[str] = []
        for part in text.split(","):
            name = self._column(part.strip())
            if name is None:
                self.refuse(
                    f"selects {part.strip()!r}, which exposes[].contract.schema does not "
                    "declare",
                    "Name a column of the expose's schema, or declare the column there.",
                )
            elif name not in names:
                names.append(name)
        return names

    def _column(self, name: str) -> Optional[str]:
        """The schema's spelling of column ``name``: exact, else the one that differs only
        in case (Databricks and most warehouses fold column names)."""
        if name in self.columns:
            return name
        folded = [c for c in self.columns if c.lower() == name.lower()]
        return folded[0] if len(folded) == 1 else None

    @staticmethod
    def _number_or_none(value: Any) -> Optional[float]:
        return _finite(value)

    def _operator_or_none(self) -> Optional[str]:
        raw = self.rule.get("operator")
        return str(raw).strip() if raw is not None else None

    def _operator(self) -> Optional[str]:
        operator = str(self.rule.get("operator") or ">=").strip()
        if operator not in OPERATORS:
            self.refuse(
                f"has operator {operator!r}",
                f"Use one of {', '.join(OPERATORS)}.",
            )
            return None
        return operator

    def _share(self) -> Optional[Tuple[str, float]]:
        threshold = self.rule.get("threshold")
        if threshold is None:
            return None
        value = _finite(threshold)
        if value is None:
            self.refuse(
                f"has threshold {threshold!r}, which is not a finite number",
                "Set threshold to the share of rows that must pass, from 0 to 1.",
            )
            return None
        operator = self._operator()
        if not 0.0 <= value <= 1.0:
            self.refuse(
                f"has threshold {threshold}, and a threshold is the share of rows that pass, "
                "from 0 to 1 (1.0: every row)",
                "Write the share as a fraction: 0.99, not 99.",
            )
            return None
        if operator is None or (value == 1.0 and operator in (">=", "==")):
            return None
        return (operator, value)

    def _allowed(self, name: str) -> Optional[List[Dict[str, Any]]]:
        """What a valid value of column ``name`` is, read as ``fluid test`` reads it
        (``providers/quality_engine.py::value_domain``), each part a check; ``None`` after a
        refusal, which there is when neither the rule nor the column declares one. A
        ``custom`` validationRule declares no allowed values."""
        from fluid_build.providers.quality_engine import extract_valid_values, value_domain

        rule = {**self.rule, "selector": name}
        column = self.columns[name]
        refused = len(self.refusals)
        listed = extract_valid_values(rule)
        if listed:  # the values the rule lists win, as value_domain has it
            found = [self._values(name, listed)]
        else:
            domain = value_domain(rule, [column])
            found = [
                self._values(name, domain.values) if domain.values else None,
                self._regex(name, domain.pattern) if domain.pattern else None,
                self._range(name, _declared(column, "range"), domain.bounds),
                self._labelled_reference(name, column),
            ]
        if len(self.refusals) > refused:
            return None
        declared = [item for item in found if item is not None]
        if not declared:
            self.refuse(
                f"reads column {name!r}, which declares no allowed values, and the rule lists "
                "none",
                f"Declare them on column {name!r}: validationRules [{{type: enum, constraint: "
                "'A | B'}] (or regex, or range), or labels.references: <product id>.<column> for "
                "a value that must exist in another product's column.",
            )
            return None
        return declared

    def _all_it_says(self, name: str) -> Optional[List[Dict[str, Any]]]:
        """:meth:`_allowed` for a 0.8.0 contract: a check for each thing the column says
        (``allowed_by_column``), or a refusal when the checks would say only a part."""
        column = self.columns[name]
        allowed = allowed_by_column([column], name)
        left = unsaid(allowed, name)
        if left:
            self.refuse(left[0], f"{left[1]}.")
            return None
        refused = len(self.refusals)
        lists = [allowed.one_list] if allowed.one_list else allowed.lists
        found = [self._values(name, values) for values in lists]
        found += [self._regex(name, pattern) for pattern in allowed.patterns]
        if allowed.bounds:
            found.append(self._range(name, " and ".join(allowed.ranges), allowed.bounds))
        if allowed.reference is not None:
            found.append(self._labelled_reference(name, column))
        if len(found) > 1 and self.reading is not None and self.reading.share is not None:
            self.refuse(
                f"asks for a share of the rows, and column {name!r} says several things, "
                "which a check of each does not measure together",
                "Check it with fluid test.",
            )
        if len(self.refusals) > refused:
            return None
        return [item for item in found if item is not None]

    def _values(self, name: str, values: Sequence[Any]) -> Optional[Dict[str, Any]]:
        texts = tuple(str(value) for value in values)
        if any(_CONTROL_RE.search(value) for value in texts):
            self.refuse(
                f"reads column {name!r}, whose allowed values hold a control character or an "
                "unpaired surrogate",
                "Remove it from the value.",
            )
            return None
        return {"kind": "accepted_values", "values": texts}

    def _regex(self, name: str, pattern: str) -> Optional[Dict[str, Any]]:
        if _CONTROL_RE.search(pattern):
            self.refuse(
                f"reads column {name!r}, whose regex holds a control character or an unpaired "
                "surrogate",
                "Write it with an escape (\\t, \\n) instead.",
            )
            return None
        return {"kind": "regex", "pattern": pattern}

    def _range(
        self, name: str, constraint: Optional[str], bounds: Sequence[Tuple[str, float]]
    ) -> Optional[Dict[str, Any]]:
        """``bounds`` (``quality_engine.parse_range`` of ``constraint``), or the refusal of a
        range ``fluid test`` cannot read, which it passes over, or that no value can meet."""
        if constraint is None:
            return None
        if not bounds:
            self.refuse(
                f"reads column {name!r}, whose range {constraint!r} is not '>= 0', "
                "'>= 0 and <= 100' or 'between 0 and 100'",
                "Write the range in one of those forms.",
            )
            return None
        if _empty(bounds):
            self.refuse(
                f"reads column {name!r}, whose range {constraint!r} no value can meet",
                "Write the lower bound first: 'between 0 and 100', '>= 0 and <= 100'.",
            )
            return None
        return {"kind": "bounds", "bounds": tuple(bounds)}

    def _labelled_reference(self, name: str, column: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        labels = column.get("labels")
        target = labels.get("references") if isinstance(labels, Mapping) else None
        reference = self._reference(name, target) if target is not None else None
        return None if reference is None else {"kind": "reference", "reference": reference}

    def _reference(self, name: str, target: Any) -> Optional[Reference]:
        text = target.strip() if isinstance(target, str) else ""
        parsed = split_reference(text)
        if parsed is None:
            self.refuse(
                f"reads column {name!r}, whose labels.references {target!r} is not "
                "<product id>[.<expose id>].<column>",
                "Write it as the referenced product's id, a dot, and its column; add the "
                "expose's id between them to name the expose.",
            )
            return None
        head, column = parsed
        if head == self.product:
            self.refuse(
                f"reads column {name!r}, which references {text!r} in this same product",
                "Reference another product's column; a key within the product is not checked "
                "here.",
            )
            return None
        product_id, named = self._product_and_expose(head)
        exposes = sorted(
            {
                str(c.get("exposeId"))
                for c in self.consumes
                if c.get("productId") == product_id and c.get("exposeId")
            }
        )
        if named is not None:
            # The label names the expose, so consumes[] need not: but if it lists the product
            # by other exposes only, the label and the listing disagree.
            if exposes and named not in exposes:
                self.refuse(
                    f"reads column {name!r}, which references {text!r}, and consumes[] lists "
                    f"{product_id} by {', '.join(exposes)}, not {named}",
                    f"List {product_id} in consumes[] with the exposeId {named}, or name "
                    f"one of {', '.join(exposes)} in the reference.",
                )
                return None
            return Reference(product_id, named, column)
        if len(exposes) > 1:
            self.refuse(
                f"reads column {name!r}, which references {text!r}, and consumes[] lists "
                f"{product_id} by {len(exposes)} exposes ({', '.join(exposes)}), so which table "
                "holds the column is ambiguous",
                f"Name the expose in the reference ({product_id}.<exposeId>.{column}), or list "
                f"{product_id} in consumes[] once, with the exposeId of the table that "
                f"holds {column}.",
            )
            return None
        # Not consumed (a source-aligned product consumes nothing): an engine that finds the
        # product's table another way checks it only when the operator names the product in
        # FLUID_QUALITY_REFERENCE_ALLOWLIST (``util/column_reference.ReferenceScope``: `fluid
        # test` and the Lakeflow check views); the dbt tests refuse it.
        return Reference(product_id, exposes[0] if exposes else None, column)

    def _product_and_expose(self, head: str) -> "tuple[str, Optional[str]]":
        """The product a reference's head names, and the expose when it names one.

        Only a product ``consumes[]`` lists can be told apart from an expose id here: a head
        that is such a product's id and a dot and more is that product's expose. Any other head
        is the product id as written (an engine that finds the table by the product's id, with no
        workspace to read, takes it whole)."""
        listed = sorted(
            {str(c.get("productId")) for c in self.consumes if c.get("productId")},
            key=len,
            reverse=True,
        )
        if head in listed:
            return head, None
        for product in listed:
            if head.startswith(product + "."):
                return product, head[len(product) + 1 :]
        return head, None

    def refuse(self, problem: str, fix: str, *, needs_history: bool = False) -> None:
        self.refusals.append(
            DqRefusal(
                rule_id=self.rule_id,
                expose_id=self.expose_id,
                message=f"rule {self.rule_id!r} ({self.type or 'no type'}) {problem}",
                fix=fix,
                rule_type=self.type,
                needs_history=needs_history,
            )
        )


__all__ = [
    "DqCheck",
    "DqRefusal",
    "DqRules",
    "KINDS",
    "OPERATORS",
    "Reference",
    "SEVERITIES",
    "describe",
    "has_rules",
    "read_rules",
]
