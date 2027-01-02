# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The rules and policies a managed Flink output declares, and what the job does with them.

A managed job writes the table in the clear, so a rule is never silently dropped. A rule
declared at ``warn`` or ``info`` is reported as not enforced and never drops a row. A rule
declared at ``error`` or ``critical`` (or with no severity, as every ``validationRules``
entry) is enforced when it compiles to a check on one row and the build declares a dead
letter topic to send the failing rows to; otherwise it refuses the build. A policy is always
refused: masking, privacy, row filters, column restrictions and classification are never
"not enforced".

The checks that compile are those in :mod:`fluid_build.streaming.flink_sql`'s closed subset
of FLUID SQL/1: a library ``invalidValues``, ``missingValues`` or ``nullValues`` metric with
no threshold or one of zero, a ``validationRules`` range, regex, enum or custom predicate, a ``valid_values``
rule of ``dq``, and a simplified quality ``expression``. The rest has no meaning for one row.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from fluid_build._schema_versions import from_08_on
from fluid_build._written_places import place
from fluid_build.severity import INFO_SEVERITIES, WARNING_SEVERITIES
from fluid_build.util.quality_rule_readers import (
    allowed_by_column,
    extract_valid_values,
    parse_range_exact,
    read_enum_constraint,
)

if TYPE_CHECKING:
    from fluid_build.fluid_sql import _nodes as n
    from fluid_build.streaming.types import LogicalType

#: Declared severities that may stay unenforced. Anything else, a missing or an unknown
#: severity included, is read as ``error``.
_ADVISORY = WARNING_SEVERITIES | INFO_SEVERITIES

#: The nested keys of a column that hold a type, walked for rules and policies.
_NESTED = ("fields", "element", "key", "value")


@dataclass(frozen=True)
class DeclaredRule:
    """One rule of a managed build's output or stream, where it is declared."""

    path: str  # for example exposes[0].contract.schema[2].quality[0]
    rule_id: str
    severity: str  # as declared; "error" when none is
    #: Where it sits: ``column`` (a library rule of a column), ``validation`` (a
    #: ``validationRules`` entry), ``dq``, ``expose`` (a simplified quality entry), ``stream``
    #: (a rule on a stream column) or ``other`` (a block that cannot be read).
    where: str = "other"
    #: The rule as written, and the top-level output column it is declared on, if it is.
    item: Any = field(default=None, compare=False, hash=False, repr=False)
    column: str | None = None

    @property
    def advisory(self) -> bool:
        return self.severity.strip().lower() in _ADVISORY

    def label(self) -> str:
        return f"{self.rule_id!r} ({self.path})"


@dataclass(frozen=True)
class Declared:
    """What one managed build declares: its rules, and the policies it may not carry."""

    build_id: str
    rules: tuple[DeclaredRule, ...]
    policies: tuple[str, ...]

    @property
    def blocking(self) -> tuple[DeclaredRule, ...]:
        return tuple(r for r in self.rules if not r.advisory)

    @property
    def unenforced(self) -> tuple[DeclaredRule, ...]:
        return tuple(r for r in self.rules if r.advisory)


def declared_by(
    expose: Mapping[str, Any], expose_index: int, stream: Any, build_id: str
) -> Declared:
    """Every rule and policy on the managed output ``expose`` and on the build's ``stream``."""
    rules: list[DeclaredRule] = []
    policies: list[str] = []
    base = f"exposes[{expose_index}]"
    if expose.get("policy"):
        policies.append(f"{base}.policy")
    declared_contract = expose.get("contract")
    contract: Mapping[str, Any] = (
        declared_contract if isinstance(declared_contract, Mapping) else {}
    )
    for where, items in (
        (f"{base}.quality", expose.get("quality")),
        (f"{base}.contract.quality", contract.get("quality")),
    ):
        _inline_rules(items, where, rules)
    dq = contract.get("dq")
    if dq:
        if not isinstance(dq, Mapping):
            rules.append(DeclaredRule(f"{base}.contract.dq", "dq", "error"))
        else:
            found = dq.get("rules")
            if isinstance(found, list):
                for i, item in enumerate(found):
                    where = place(expose, "contract", "dq", "rules", i)
                    rules.append(_rule(item, f"{base}.{where}", i, "dq"))
            elif found is not None:
                rules.append(DeclaredRule(f"{base}.contract.dq.rules", "rules", "error"))
            for key in sorted(set(dq) - {"rules", "monitoring", "tags", "labels"}):
                rules.append(DeclaredRule(f"{base}.contract.dq.{key}", str(key), "error"))
    _walk(contract.get("schema"), f"{base}.contract.schema", rules, policies, "column", True)
    if isinstance(stream, Mapping):
        label = f"builds[{build_id}].properties.stream"
        _walk(stream.get("schema"), f"{label}.schema", rules, policies, "stream")
        key = stream.get("key")
        if isinstance(key, Mapping):
            _walk(key.get("schema"), f"{label}.key.schema", rules, policies, "stream")
    return Declared(build_id, tuple(rules), tuple(policies))


def _severity(item: Any) -> str:
    value = item.get("severity") if isinstance(item, Mapping) else None
    return value if isinstance(value, str) and value.strip() else "error"


#: The keys a rule may name itself with, in the order they are read: a dq rule's ``id``, an
#: ODCS check's ``name`` or ``metric``, a simplified SQL rule's ``rule``.
_ID_KEYS = ("id", "name", "rule", "metric")


def _rule(
    item: Any, path: str, index: int, where: str = "other", column: str | None = None
) -> DeclaredRule:
    ident = next(
        (
            item[k]
            for k in _ID_KEYS
            if isinstance(item, Mapping) and isinstance(item.get(k), str) and item[k]
        ),
        None,
    )
    return DeclaredRule(
        path,
        ident if isinstance(ident, str) and ident else f"#{index}",
        _severity(item),
        where,
        item,
        column,
    )


def _inline_rules(items: Any, path: str, rules: list[DeclaredRule]) -> None:
    if not items:
        return
    if not isinstance(items, list):
        rules.append(DeclaredRule(path, "quality", "error"))
        return
    for i, item in enumerate(items):
        rules.append(_rule(item, f"{path}[{i}]", i, "expose"))


def _walk(
    node: Any,
    path: str,
    rules: list[DeclaredRule],
    policies: list[str],
    where: str = "column",
    top: bool = False,
    column: str | None = None,
) -> None:
    """Collect rules and policies of a column list, or of a nested type, at any depth.

    ``top`` says ``node`` is the list of the output's own columns: only a rule declared
    directly on one of those is a check on one value of the row (``column``).
    """
    if isinstance(node, list):
        for i, child in enumerate(node):
            name = child.get("name") if isinstance(child, Mapping) else None
            _walk(
                child,
                f"{path}[{i}]" if not isinstance(name, str) else f"{path}.{name}",
                rules,
                policies,
                where,
                False,
                name if top and isinstance(name, str) and where == "column" else None,
            )
        return
    if not isinstance(node, Mapping):
        return
    if node.get("policy"):
        policies.append(f"{path}.policy")
    quality = node.get("quality")
    if quality:
        if isinstance(quality, list):
            for i, item in enumerate(quality):
                rules.append(_rule(item, f"{path}.quality[{i}]", i, where, column))
        else:
            rules.append(DeclaredRule(f"{path}.quality", "quality", "error"))
    validation = node.get("validationRules")
    if validation:
        if isinstance(validation, list):
            for i, item in enumerate(validation):
                kind = item.get("type") if isinstance(item, Mapping) else None
                label = f"{kind}" if isinstance(kind, str) else f"#{i}"
                rules.append(
                    DeclaredRule(
                        f"{path}.validationRules[{i}]",
                        label,
                        "error",
                        "validation" if where == "column" else where,
                        item,
                        column,
                    )
                )
        else:
            rules.append(DeclaredRule(f"{path}.validationRules", "validationRules", "error"))
    for key in _NESTED:
        child = node.get(key)
        if child is not None:
            _walk(child, f"{path}.{key}", rules, policies, where, False, None)


def refuse_policies(declared: Declared) -> None:
    """Refuse a policy: it is never "not enforced"."""
    if declared.policies:
        raise ValueError(
            f"Managed Flink build {declared.build_id}: {declared.policies[0]} is a policy "
            "(privacy, masking, row filters, column restrictions or classification), and the "
            "job writes the table in the clear, so it is refused rather than left unenforced. "
            "Remove it from the managed output, or serve those columns from an expose a batch "
            "build writes"
        )


@dataclass(frozen=True)
class CompiledRule:
    """A rule the job enforces: the predicate a row must satisfy, and its Flink SQL."""

    rule: DeclaredRule
    predicate: "n.Node"
    sql: str
    #: What the dead letter's ``rule_ids`` names this rule by (see :func:`dead_letter_id`).
    id: str


def _placeholder_column(rule: DeclaredRule, schema: Any) -> str | None:
    """The column a rule judges, when that column declares ``placeholders``."""
    item = rule.item
    name = rule.column
    if name is None and rule.where == "dq" and isinstance(item, Mapping):
        selector = item.get("selector")
        name = selector if isinstance(selector, str) else None
    if name is None or not isinstance(schema, list):
        return None
    for column in schema:
        if (
            isinstance(column, Mapping)
            and column.get("name") == name
            and column.get("placeholders")
        ):
            return name
    return None


def dead_letter_id(rule: DeclaredRule, *, indexed: bool = False) -> str:
    """The name a failing row carries for ``rule``: the rule's own id, told apart from another
    column's rule of the same kind (``amount.range``, ``score.range``) and an unnamed entry
    from another list's (``expose.#0``). A column that holds two ``validationRules`` of one
    type (they have no id to rename) names each by its place: ``amount.regex[1]``."""
    if rule.column:
        name = f"{rule.column}.{rule.rule_id}"
        place = re.search(r"validationRules\[(\d+)\]$", rule.path) if indexed else None
        return f"{name}[{place.group(1)}]" if place else name
    return f"{rule.where}.{rule.rule_id}" if rule.rule_id.startswith("#") else rule.rule_id


@dataclass(frozen=True)
class RulePlan:
    """What the job does with the rules at error or critical severity.

    ``compiled`` are checks the job runs on each row; ``refused`` are the rules that are not
    a check on one row, each with the reason.
    """

    compiled: tuple[CompiledRule, ...] = ()
    refused: tuple[tuple[DeclaredRule, str], ...] = ()


@dataclass(frozen=True)
class DeadLetter:
    """Where rows that fail a rule go: a topic on the cluster the job reads."""

    topic: str


#: Why the job cannot read the rows of a build that brings its own SQL.
SQL_BUILD_REASON = (
    "properties.sql is the contract's own query, which does not carry the source topic, "
    "partition and offset a dead letter needs; use properties.mapping"
)


def plan_rules(
    declared: Declared,
    fields: Sequence[tuple[str, "LogicalType"]],
    schema: Any,
    *,
    unroutable: str | None = None,
    fluid_version: Any = None,
) -> RulePlan:
    """Compile each error or critical rule to a check on one row, or say why it cannot be.

    ``fields`` are the output's columns and ``schema`` the output's declared ``schema`` list
    (read for a ``dq`` rule's values). ``unroutable`` is a reason no rule can be compiled at
    all (the build's query does not carry what a dead letter holds).
    """
    from fluid_build.streaming import flink_sql

    model = flink_sql.column_model(fields)
    compiled: list[CompiledRule] = []
    refused: list[tuple[DeclaredRule, str]] = []
    taken: set[str] = set()
    kinds = [dead_letter_id(r) for r in declared.blocking if r.where == "validation"]
    for rule in declared.blocking:
        try:
            if unroutable is not None:
                raise flink_sql.Unsupported(unroutable)
            exempt = _placeholder_column(rule, schema)
            if exempt:
                raise flink_sql.Unsupported(
                    f"the column {exempt} declares placeholders, which the contract exempts "
                    "from its value checks, and the job does not read them"
                )
            name = dead_letter_id(rule, indexed=kinds.count(dead_letter_id(rule)) > 1)
            if "," in name:
                # The dead letter lists the failed rule ids as one comma-separated text.
                raise flink_sql.Unsupported("its id holds a comma, which the rule_ids list uses")
            if name in taken:
                raise flink_sql.Unsupported(
                    f"another rule is named {name!r} too, and a failing row names its rules by id"
                )
            node = _predicate_of(rule, model, schema, fluid_version)
            compiled.append(CompiledRule(rule, node, flink_sql.print_predicate(node, model), name))
            taken.add(name)
        except (flink_sql.Unsupported, ValueError) as exc:
            refused.append((rule, str(exc)))
    return RulePlan(tuple(compiled), tuple(refused))


def _predicate_of(
    rule: DeclaredRule, model: Any, schema: Any, fluid_version: Any = None
) -> "n.Node":
    from fluid_build.streaming import flink_sql

    item = rule.item
    if rule.where == "stream":
        raise flink_sql.Unsupported(
            "it is declared on a stream column, and the job checks the columns of the output"
        )
    if not isinstance(item, Mapping):
        raise flink_sql.Unsupported("it is not an object")
    if rule.where == "expose":
        expression = item.get("expression")
        if isinstance(expression, str):
            return flink_sql.parse_predicate(expression, model)
        raise flink_sql.Unsupported(_shape(item, "an expression"))
    if rule.where == "dq":
        return _dq_predicate(item, model, schema, fluid_version)
    if rule.column is None:
        raise flink_sql.Unsupported(
            "it is declared inside a nested type, and the job checks the columns of the output"
        )
    if rule.where == "validation":
        return _validation_predicate(rule.column, item, model, fluid_version)
    return _library_predicate(rule.column, item)


def _shape(item: Mapping[str, Any], wanted: str) -> str:
    keys = sorted(str(key) for key in item)[:8]
    return f"its keys {keys} are not a shape the job reads (it reads {wanted})"


#: The threshold keys of an ODCS library rule, and the zero each may state.
_ZERO_THRESHOLDS = {"mustBe": 0, "mustBeLessThanOrEqualTo": 0, "mustBeLessThan": 1}


def _row_level(item: Mapping[str, Any]) -> None:
    """Refuse a threshold other than zero: a share or a count of rows is not one row's."""
    from fluid_build.streaming import flink_sql

    unit = item.get("unit")
    if unit is not None and str(unit).strip().lower() != "rows":
        # `mustBeLessThan: 1` is zero rows, but one percent of them when the unit says percent.
        raise flink_sql.Unsupported(
            f"its unit is {unit!r}, and a share of rows cannot be judged one row at a time"
        )
    operators = [k for k in item if isinstance(k, str) and k.startswith(("mustBe", "mustNotBe"))]
    for key in operators:
        value = item[key]
        zero = _ZERO_THRESHOLDS.get(key)
        if zero is None or isinstance(value, bool) or value != zero:
            raise flink_sql.Unsupported(
                f"its threshold {key} is not zero, and a share or a count of rows cannot be "
                "judged one row at a time"
            )


def _library_predicate(column: str, item: Mapping[str, Any]) -> "n.Node":
    from fluid_build.fluid_sql import _nodes as n
    from fluid_build.streaming import flink_sql

    kind = str(item.get("type") or "library").strip().lower()
    metric = item.get("metric")
    if kind != "library" or not isinstance(metric, str):
        raise flink_sql.Unsupported(_shape(item, "a library metric"))
    arguments = item.get("arguments")
    arguments = arguments if isinstance(arguments, Mapping) else {}
    if metric == "invalidValues":
        _row_level(item)
        unknown = sorted(str(key) for key in set(arguments) - {"validValues", "pattern"})
        if unknown:
            raise flink_sql.Unsupported(f"its argument {unknown[0]!r} is not one the job reads")
        parts: list[Any] = []
        if "validValues" in arguments:
            listed = arguments["validValues"]
            if not isinstance(listed, list):
                raise flink_sql.Unsupported("validValues is not a list")
            parts.append(flink_sql.values_in(column, listed))
        if "pattern" in arguments:
            parts.append(flink_sql.regex_match(column, arguments["pattern"]))
        if not parts:
            raise flink_sql.Unsupported("it names neither validValues nor a pattern")
        return flink_sql.or_null(column, flink_sql.all_of(parts))
    if metric == "nullValues":
        _row_level(item)
        if arguments:
            raise flink_sql.Unsupported("nullValues takes no argument the job reads")
        return n.IsNull(operand=n.Column(name=column), negated=True)
    if metric == "missingValues":
        _row_level(item)
        listed = arguments.get("missingValues", [None])
        if set(arguments) - {"missingValues"} or not isinstance(listed, list):
            raise flink_sql.Unsupported(
                "missingValues takes one list of the values to read as missing"
            )
        present = [value for value in listed if value is not None]
        is_missing_null = len(present) != len(listed)
        absent = n.Not(operand=flink_sql.values_in(column, present)) if present else None
        if is_missing_null:
            not_null = n.IsNull(operand=n.Column(name=column), negated=True)
            return not_null if absent is None else n.And(left=not_null, right=absent)
        if absent is None:
            raise flink_sql.Unsupported("it lists no value to read as missing")
        return flink_sql.or_null(column, absent)
    raise flink_sql.Unsupported(
        f"the metric {metric!r} is judged over many rows, not one, and has no check on a row"
    )


def _validation_predicate(
    column: str, item: Mapping[str, Any], model: Any, fluid_version: Any = None
) -> "n.Node":
    from fluid_build.fluid_sql import _nodes as n
    from fluid_build.streaming import flink_sql

    kind = str(item.get("type") or "").strip().lower()
    constraint = item.get("constraint")
    if not isinstance(constraint, str) or not constraint.strip():
        raise flink_sql.Unsupported(_shape(item, "a constraint"))
    text = constraint.strip()
    name = n.Column(name=column)
    if kind == "range":
        bounds = parse_range_exact(text)
        if not bounds:
            raise flink_sql.Unsupported(
                "its range is not '>= n', 'between a and b' or bounds joined by 'and'"
            )
        if [op for op, _ in bounds] == [">=", "<="]:
            low, high = (
                flink_sql.number_node(flink_sql.decimal_text(value)) for _, value in bounds
            )
            inner: Any = n.Between(left=name, low=low, high=high)
        else:
            inner = flink_sql.all_of(
                [
                    n.Compare(
                        op=op, left=name, right=flink_sql.number_node(flink_sql.decimal_text(value))
                    )
                    for op, value in bounds
                ]
            )
        return flink_sql.or_null(column, inner)
    if kind == "regex":
        return flink_sql.or_null(column, flink_sql.regex_match(column, text))
    if kind == "enum":
        values = read_enum_constraint(text, fluid_version)
        return flink_sql.or_null(column, flink_sql.values_in(column, values))
    if kind == "custom":
        return flink_sql.parse_predicate(text, model)
    raise flink_sql.Unsupported(_shape(item, "range, regex, enum or custom"))


def _dq_predicate(
    item: Mapping[str, Any], model: Any, schema: Any, fluid_version: Any = None
) -> "n.Node":
    """The row check of a ``valid_values`` rule. A stream judges each record by itself and a
    share is about a table, so a rule's ``threshold`` is not read here."""
    from fluid_build.streaming import flink_sql

    kind = str(item.get("type") or "").strip().lower()
    if kind != "valid_values":
        raise flink_sql.Unsupported(
            f"a {kind or 'typeless'} rule is judged over many rows, not one, and has no "
            "check on a row"
        )
    selector = item.get("selector")
    if not isinstance(selector, str) or selector not in model.columns:
        raise flink_sql.Unsupported("its selector is not one column of the output")
    if from_08_on(fluid_version):
        return _all_allowed(selector, model, schema)
    values = extract_valid_values(dict(item), schema if isinstance(schema, list) else None)
    return flink_sql.or_null(selector, flink_sql.values_in(selector, values))


def _all_allowed(column: str, model: Any, schema: Any) -> "n.Node":
    """A row's value against all its column says in a 0.8.0 contract."""
    from fluid_build.streaming import flink_sql

    allowed = allowed_by_column(schema, column)
    if allowed.unread:
        raise flink_sql.Unsupported(f"the job cannot read {' and '.join(allowed.unread)}")
    if allowed.reference is not None:
        raise flink_sql.Unsupported(
            f"its column references {'.'.join(allowed.reference)}, which a check on one row "
            "cannot look up"
        )
    if not allowed.readable:
        raise flink_sql.Unsupported(f"its column {column!r} does not say what is allowed")
    parts = [
        flink_sql.or_null(column, flink_sql.values_in(column, list(values)))
        for values in allowed.lists
    ]
    checks = [("regex", text) for text in allowed.patterns]
    checks += [("range", text) for text in allowed.ranges]
    for kind, text in checks:
        parts.append(_validation_predicate(column, {"type": kind, "constraint": text}, model))
    return flink_sql.all_of(parts)


def parse_dead_letter(spec: Any, where: str) -> DeadLetter | None:
    """``properties.stream.deadLetter`` as the managed Flink lane reads it.

    Only ``sink: topic`` with a ``topic`` is honoured, and it sends the rows that fail a
    column rule. The keys of the Spark runner's dead letter that mean something else there
    are refused with the reason, never ignored. ``enabled: false`` is no dead letter.
    """
    if spec is None:
        return None
    if not isinstance(spec, Mapping):
        raise ValueError(f"{where}: expected an object")
    allowed = {"enabled", "sink", "topic", "table", "maxRecordsBeforeAbort", "alertOn"}
    unknown = sorted(str(key) for key in set(spec) - allowed)
    if unknown:
        raise ValueError(f"{where}: unsupported field(s) {unknown}")
    refusals = (
        ("maxRecordsBeforeAbort", "the job does not count its dead letters or stop after some"),
        ("alertOn", "the job raises no dead-letter alert"),
        ("table", "only sink: topic is written on managed Flink"),
    )
    for key, why in refusals:
        if key in spec:
            raise ValueError(f"{where}.{key}: managed Flink does not honour it: {why}")
    if spec.get("enabled", True) is False:
        return None
    if spec.get("enabled", True) is not True:
        raise ValueError(f"{where}.enabled: expected true or false")
    if spec.get("sink", "table") != "topic":
        raise ValueError(
            f"{where}.sink: managed Flink writes dead letters to a topic only (sink: topic, "
            "with topic); sink: table, the default, would need a second Iceberg writer"
        )
    topic = spec.get("topic")
    if not isinstance(topic, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,249}", topic):
        raise ValueError(f"{where}.topic: sink: topic requires the dead-letter topic's name")
    if topic in {".", ".."}:
        raise ValueError(f"{where}.topic: expected one Kafka topic name")
    return DeadLetter(topic)


#: Tags that mark a column as holding personal or restricted data.
_SENSITIVE_TAGS = frozenset({"pii", "phi", "sensitive", "personal-data", "confidential"})
_SENSITIVE_LEVELS = frozenset({"none"})


def sensitive_columns(columns: Any, where: str) -> list[str]:
    """The columns of a schema, at any depth, that carry a sensitivity mark, with the mark.

    A dead letter holds the whole failing row, so a column that is classified or tagged
    personal or restricted would be copied into the topic unmasked.
    """
    found: list[str] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, list):
            for i, child in enumerate(node):
                name = child.get("name") if isinstance(child, Mapping) else None
                walk(child, f"{path}.{name}" if isinstance(name, str) else f"{path}[{i}]")
            return
        if not isinstance(node, Mapping):
            return
        level = node.get("sensitivity")
        if isinstance(level, str) and level.strip().lower() not in _SENSITIVE_LEVELS:
            found.append(f"{path} (sensitivity: {level})")
        tags = node.get("tags")
        for tag in tags if isinstance(tags, list) else []:
            kind = tag.strip().lower() if isinstance(tag, str) else ""
            if kind in _SENSITIVE_TAGS or kind.startswith("pii-"):
                found.append(f"{path} (tag {tag})")
        for key in _NESTED:
            if node.get(key) is not None:
                walk(node[key], f"{path}.{key}")

    walk(columns, where)
    return found


def refuse_unenforced(
    declared: Declared, plan: RulePlan | None = None, dead_letter: DeadLetter | None = None
) -> None:
    """Refuse a policy, and a rule the job would have to enforce and cannot, naming the fix.

    An error or critical rule is enforced when it compiled and the build declares a dead
    letter topic; it is refused otherwise. The fixes that work: declare the rule at ``warn``
    severity, so it is reported as not enforced; declare ``properties.stream.deadLetter``
    with ``sink: topic`` so a rule that compiles sends its failing rows there; or declare the
    rule on an expose a batch build writes.
    """
    refuse_policies(declared)
    if not declared.blocking:
        return
    plan = plan or RulePlan()
    if plan.refused:
        first, why = plan.refused[0]
        more = f" (and {len(declared.blocking) - 1} more)" if len(declared.blocking) > 1 else ""
        detail = f"It is not a check the job can run on one row: {why}. "
        fixes = (
            "Declare it at warn severity, so it is reported as not enforced, or move the rule "
            "to an expose a batch build writes"
        )
    elif dead_letter is None:
        first = declared.blocking[0]
        more = f" (and {len(declared.blocking) - 1} more)" if len(declared.blocking) > 1 else ""
        detail = (
            "The job can run it as a check on each row, but it has nowhere to send the rows "
            "that fail it. "
        )
        fixes = (
            "Declare properties.stream.deadLetter with sink: topic and a topic, so those rows "
            "go there. Or declare the rule at warn severity, so it is reported as not "
            "enforced, or move the rule to an expose a batch build writes"
        )
    else:
        return
    raise ValueError(
        f"Managed Flink build {declared.build_id} does not enforce the rule {first.label()}"
        f"{more}, and it is declared at {first.severity} severity, which must block. "
        f"{detail}{fixes}"
    )


def unenforced_rules(contract: Mapping[str, Any]) -> dict[str, tuple[DeclaredRule, ...]]:
    """The rules each managed build leaves unenforced, by build id; builds with none are absent.

    Only the rules that compile (``refuse_unenforced`` passed) can be asked for here, so every
    rule returned is advisory.
    """
    from fluid_build.streaming.compiler import managed_builds

    found: dict[str, tuple[DeclaredRule, ...]] = {}
    for build in managed_builds(contract):
        outputs = build.get("outputs")
        if not isinstance(outputs, list) or len(outputs) != 1:
            continue
        for index, expose in enumerate(contract.get("exposes") or []):
            if isinstance(expose, Mapping) and expose.get("exposeId") == outputs[0]:
                props = build.get("properties")
                stream = props.get("stream") if isinstance(props, Mapping) else None
                declared = declared_by(expose, index, stream, str(build.get("id")))
                if declared.unenforced:
                    found[str(build.get("id"))] = declared.unenforced
    return found


def refuse_ungranted_access(contract: Mapping[str, Any], expose_id: str, build_id: str) -> None:
    """Refuse a root ``accessPolicy`` grant that covers the managed output, or one unreadable.

    The job cannot grant on the table it writes: every catalog this lane reaches is an
    Iceberg REST one and none has a grant API forge calls, so a grant covering the table
    would go unapplied. A grant scoped to other exposes does not touch it. Root
    ``governance`` may carry Lake Formation settings (they act on Glue, not on a REST
    table); any other key of it is refused by name.
    """
    from fluid_build.providers._access_grants import read_grant_scope

    governance = contract.get("governance")
    if governance:
        if not isinstance(governance, Mapping):
            raise ValueError(f"Managed Flink build {build_id}: governance is not readable")
        extra = sorted(str(key) for key in set(governance) - {"lakeFormation"})
        if extra:
            raise ValueError(
                f"Managed Flink build {build_id} cannot enforce governance.{extra[0]}; only "
                "governance.lakeFormation, which does not touch an Iceberg REST table, may stay"
            )
    policy = contract.get("accessPolicy")
    if not policy:
        return
    grants = policy.get("grants") if isinstance(policy, Mapping) else None
    unknown = (
        sorted(str(key) for key in set(policy) - {"grants"}) if isinstance(policy, Mapping) else []
    )
    if not isinstance(policy, Mapping) or unknown or not isinstance(grants, list):
        raise ValueError(
            f"Managed Flink build {build_id}: accessPolicy is not readable as a list of grants"
            + (f" (unknown key {unknown[0]!r})" if unknown else "")
            + ", so it cannot be checked against the managed output"
        )
    for position, grant in enumerate(grants):
        resources = grant.get("resources") if isinstance(grant, Mapping) else None
        if not isinstance(grant, Mapping) or not (
            resources is None
            or (isinstance(resources, list) and all(isinstance(r, str) for r in resources))
        ):
            raise ValueError(
                f"Managed Flink build {build_id}: accessPolicy.grants[{position}] is not "
                "readable, so it cannot be checked against the managed output"
            )
        scope = read_grant_scope(resources)
        who = grant.get("principal") if isinstance(grant.get("principal"), str) else "a principal"
        if scope.unevaluable:
            raise ValueError(
                f"Managed Flink build {build_id}: accessPolicy.grants[{position}] for {who} "
                f"scopes itself with {scope.unevaluable[0]!r}, which cannot be placed on an "
                "expose. Name each expose by id with resources, for example "
                "$.exposes[?(@.exposeId=='<id>')]"
            )
        if scope.covers(expose_id):
            raise ValueError(
                f"Managed Flink build {build_id}: accessPolicy.grants[{position}] gives {who} "
                f"access to {expose_id}, the table this job writes, and its Iceberg REST "
                "catalog has no grant API forge calls, so the grant would not be applied. "
                f"Scope the grant to the batch exposes with resources, or grant on {expose_id} "
                "through a catalog that has a grant API, with fluid policy apply"
            )


def rule_findings(contract: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """What ``fluid verify`` reports for each rule a managed build leaves unenforced.

    One entry per rule, at the severity it was declared with: it did not pass, and it was
    not executed. A rule nothing enforces never reads as satisfied.
    """
    return {
        build_id: [
            {
                "rule": rule.rule_id,
                "path": rule.path,
                "severity": rule.severity,
                "passed": False,
                "actual": "not executed",
            }
            for rule in found
        ]
        for build_id, found in unenforced_rules(contract).items()
    }


def not_enforced_notes(contract: Mapping[str, Any]) -> list[str]:
    """The notes ``fluid validate`` shows for those rules: they never fail ``--strict``."""
    return [
        f"Managed Flink build {build_id}: the rule {rule.label()} is declared at "
        f"{rule.severity} severity and the job does not enforce it; fluid verify reports it "
        "as not executed"
        for build_id, found in unenforced_rules(contract).items()
        for rule in found
    ]


def without_rules(schema: Any) -> Any:
    """The column list with its rules taken out, as the digest of a job should read it.

    A rule the job does not enforce changes nothing the job does, so adding, editing or
    removing one must not roll the deployment. Everything else is kept as written: an empty
    ``quality`` or ``validationRules`` is no rule, and a build that wrote one before rules
    could compile keeps the bytes it had (so going between an empty list and none rolls it). Only
    a column and the types nested in it (:data:`_NESTED`) are read, the places rules are declared:
    a ``quality`` key anywhere else, a label for one, is part of the column as written.
    """
    if isinstance(schema, list):
        return [without_rules(item) for item in schema]
    if isinstance(schema, Mapping):
        return {
            key: without_rules(value) if key in _NESTED else value
            for key, value in schema.items()
            if not (key in ("quality", "validationRules") and value)
        }
    return schema
