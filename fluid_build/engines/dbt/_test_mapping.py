# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Single shared contract → dbt-test mapping.

Historically three parallel generators translated FLUID contract quality
intent into dbt tests and **disagreed**:

* ``engines/dbt/schema_yml.py`` — completeness/uniqueness/valid_values +
  an accuracy→range mapping; no relationships, no freshness.
* ``exporters/dbt_tests.py`` — the richest: + expression_is_true, recency,
  and ``fluid_*`` fail-loud sentinels for schema/anomaly/drift.
* ``copilot/tools/dbt_test_generator.py`` — the only emitter of
  ``relationships`` and the only ``dbt_expectations`` user.

That divergence meant range tests differed by surface (``dbt_utils`` vs
``dbt_expectations``), relationships never derived from the engine path,
and freshness only existed in the exporter. This module is the one place
the translation lives so the three paths *cannot* drift — the same design
`datacontract-cli` uses (a single pure ``dbt_test_mapping`` module shared by
both its export and sync paths) and `DataVow` (ODCS → dbt) follow.

Two directions are pinned symmetric:

* **Forward** — a canonical ``dqRule.type`` → dbt generic-test name table
  (:data:`FORWARD_RULE_TO_TEST`), plus richer emitters that also carry the
  test *arguments* (value lists, expressions, recency windows, range bounds,
  relationships).
* **Reverse** — dbt test name → ``dqRule.type`` (:data:`REVERSE_TEST_TO_RULE`),
  the hook the planned dbt-manifest importer consumes so it, too, reuses this
  table rather than becoming a fourth divergent mapping.

The reverse table is the hand-written inverse of the forward table over the
**mappable subset** (the round-trip is pinned in the tests). Constraint-derived
tests (``relationships``, numeric range) and the ``fluid_*`` sentinels are
intentionally *outside* that bijection — there is no faithful FLUID
``dqRule.type`` for referential integrity or a numeric range, and the sentinels
are deliberately non-standard so ``dbt test`` fails loud on an unmapped rule.

Range-test dialect decision
---------------------------
The one range/between dialect is **dbt_expectations**
(``dbt_expectations.expect_column_values_to_be_between``), *not*
``dbt_utils.accepted_range``. Rationale:

1. It is what ``datacontract-cli`` and ``DataVow`` (the surveyed prior art)
   both emit for numeric range/between — aligning the fluid artifact with the
   wider ecosystem convention.
2. The copilot generator already emitted this dialect, and its output is the
   one range path with a live downstream consumer (``copilot/enrichment.py``);
   unifying *on* it leaves that path byte-for-byte unchanged and only shifts
   the two YAML-emit-only paths (engine + exporter), neither of which is
   runtime-coupled to the dialect.
3. ``expect_column_values_to_be_between`` natively expresses min-only / max-only
   bounds and is inclusive by default (``strictly: false``), matching the
   inclusive intent the exporter previously spelled with an explicit
   ``inclusive: true`` on ``accepted_range``.

Test names emitted here are ``tests:`` entries (dbt convention): bare strings
for ``not_null`` / ``unique`` and single-key dicts for everything else, and for
those two when a rule only warns (:func:`with_severity`).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Mapping, Sequence

# Key recognition lives in ``util.contract`` so ``fluid diff`` judges a key the way this
# engine builds one without importing every engine; re-exported for ``_tm.*`` callers.
from ...util.contract import (  # noqa: F401
    column_is_key,
    column_is_primary_key,
    column_is_unique,
    is_truthy,
)
from ...util.dq_checks import Reading, reading_of
from ...util.dq_rule_kind import is_condition
from ...util.quality_rule_readers import read_enum_constraint, valid_values_share

logger = logging.getLogger(__name__)

# ── Package prefixes / canonical test names ───────────────────────────────
# The single numeric range/between dialect (see module docstring).
RANGE_TEST_NAME = "dbt_expectations.expect_column_values_to_be_between"
EXPRESSION_TEST_NAME = "dbt_utils.expression_is_true"
RECENCY_TEST_NAME = "dbt_utils.recency"
NOT_NULL_SHARE_TEST_NAME = "dbt_utils.not_null_proportion"
ROW_COUNT_TEST_NAME = "dbt_expectations.expect_table_row_count_to_be_between"

# Prefix for fail-loud sentinel test names — an unmapped rule surfaces as a
# ``dbt test`` "test not found" error rather than being silently dropped.
SENTINEL_PREFIX = "fluid_"

# Selector value that marks a table-wide (not column-scoped) dq rule.
TABLE_SELECTOR = "*"

# Rule types whose dbt test can only attach at *model* level, whatever the
# rule's selector says. dbt passes ``column_name`` to every generic test
# reached through ``columns[].data_tests``; ``dbt_utils.recency`` is declared
# ``(model, field, datepart, interval, ignore_time_component,
# group_by_columns)`` and takes no ``column_name``, so a column-attached
# freshness rule fails the whole project at parse time with
# "macro 'dbt_macro__test_recency' takes no keyword argument 'column_name'".
# The column the rule selected is preserved — it becomes the test's ``field``.
MODEL_SCOPED_RULE_TYPES = frozenset({"freshness"})

# FLUID ``dqRule.operator`` → SQL comparison operator. The enum is
# ``>= > <= < == !=``; only ``==`` needs translating for SQL.
_SQL_OPERATORS: dict[str, str] = {
    ">=": ">=",
    ">": ">",
    "<=": "<=",
    "<": "<",
    "==": "=",
    "!=": "!=",
}


# ── Canonical dbt-test emitters (pure) ────────────────────────────────────
# Every call site funnels through these so the emitted shape is identical
# everywhere. Reference them via module attribute access from the call sites
# (``import ... _test_mapping as _tm; _tm.numeric_range_test(...)``) so a
# ``patch("...engines.dbt._test_mapping.<fn>")`` flows through to all three.


def not_null_test() -> str:
    """dbt built-in ``not_null`` generic test."""
    return "not_null"


def not_null_share_test(*, at_least: Any, at_most: Any = None) -> dict[str, Any]:
    """``dbt_utils.not_null_proportion``: the share of rows with a value, both bounds
    inclusive. ``at_most`` is written only when given (the macro's default is 1).

    Not ``expression_is_true``: that one judges each row in a ``WHERE``, where a warehouse
    refuses the aggregate a share is.
    """
    body = {"at_least": at_least}
    if at_most is not None:
        body["at_most"] = at_most
    return {NOT_NULL_SHARE_TEST_NAME: body}


def unique_test() -> str:
    """dbt built-in ``unique`` generic test."""
    return "unique"


#: The forge-owned generic test for a uniqueness rule over several columns: dbt's own ``unique``
#: takes one column and ``dbt_utils`` is not a dependency. Not a ``fluid_`` sentinel: those
#: name no test (``sentinel_test``), this one is defined by :data:`UNIQUE_COMBINATION_MACRO`.
UNIQUE_COMBINATION_TEST_NAME = "fluid_unique_combination"
#: Where the macro goes, below the project's first macro path.
UNIQUE_COMBINATION_MACRO_FILE = "fluid/fluid_unique_combination.sql"
#: First line of the macro file: a re-run may overwrite a file carrying it, never another.
UNIQUE_COMBINATION_MACRO_SENTINEL = "-- managed-by: fluid"
UNIQUE_COMBINATION_MACRO = UNIQUE_COMBINATION_MACRO_SENTINEL + """
-- Written by fluid from a contract's uniqueness rule over several columns: the combination of
-- the key columns must be unique. A row with a NULL in any key column is not counted, as
-- fluid test and SodaCL's duplicate_count leave it out. A row returned is a failure.
-- The names are written as they are, as dbt's own unique test and dbt_utils write them: a quoted
-- lower-case name does not find the upper-case column Snowflake folds an unquoted one to.
{% test fluid_unique_combination(model, key_columns) %}
select
  {%- for column in key_columns %} {{ column }},{% endfor %} count(*) as n
from {{ model }}
where
  {%- for column in key_columns %} {{ column }} is not null
  {%- if not loop.last %} and{% endif %}{% endfor %}
group by
  {%- for column in key_columns %} {{ column }}{% if not loop.last %},{% endif %}{% endfor %}
having count(*) > 1
{% endtest %}
"""


#: The forge-owned generic test for a ``valid_values`` rule that allows a share of other values:
#: dbt's ``accepted_values`` allows none, and ``dbt_utils`` has no test of this share.
ACCEPTED_SHARE_TEST_NAME = "fluid_accepted_share"
ACCEPTED_SHARE_MACRO_FILE = "fluid/fluid_accepted_share.sql"
ACCEPTED_SHARE_MACRO = UNIQUE_COMBINATION_MACRO_SENTINEL + """
-- Written by fluid from a contract's valid_values rule with a threshold: of the rows with a
-- value, the share whose value is allowed meets the threshold, as fluid test counts it. A
-- column without any value passes. A row returned is a failure: the two numbers counted.
-- Values are written as dbt's own accepted_values test writes them.
{% test fluid_accepted_share(model, column_name, values, at_least, strictly=false, quote=true) %}
select allowed_count, value_count
from (
  select
    sum(case when {{ column_name }} in (
      {%- for value in values %}
      {% if quote %}'{{ value }}'{% else %}{{ value }}{% endif %}{% if not loop.last %},{% endif %}
      {%- endfor %}
    ) then 1 else 0 end) as allowed_count,
    count({{ column_name }}) as value_count
  from {{ model }}
) as counted
where not (1e0 * allowed_count / nullif(value_count, 0)
  {% if strictly %}>{% else %}>={% endif %} {{ at_least }})
{% endtest %}
"""


def accepted_share_test(accepted: Mapping[str, Any], share: tuple[str, float]) -> dict[str, Any]:
    """:data:`ACCEPTED_SHARE_MACRO` with the values of ``accepted``
    (:func:`accepted_values_test`) and a rule's ``(operator, threshold)``."""
    operator, threshold = share
    body = {**accepted["accepted_values"], "at_least": threshold}
    if operator == ">":
        body["strictly"] = True
    return {ACCEPTED_SHARE_TEST_NAME: body}


def unique_combination_test(columns: Sequence[str]) -> dict[str, Any]:
    """Model-level test: no combination of ``columns`` repeats (NULL rows left out)."""
    return {UNIQUE_COMBINATION_TEST_NAME: {"key_columns": list(columns)}}


#: Keys dbt v2 allows beside a generic test's name. Everything else is a
#: test *input* and must move under ``arguments:``. From the authoritative v2
#: spec (``fs-schema-dbt-yaml-files-v2.0.5.json``), ``CustomTestInner`` is
#: ``additionalProperties: false`` over exactly this set.
_TEST_RESERVED_KEYS = frozenset({"arguments", "column_name", "config", "description", "name"})


def nest_test_arguments(entry: Any) -> Any:
    """Move a generic test's inputs under ``arguments:``.

    ``{"accepted_values": {"values": [...]}}`` becomes
    ``{"accepted_values": {"arguments": {"values": [...]}}}``.

    dbt v2 rejects the flat form outright (dbt1159 DbtYamlValidationError),
    and dbt-core 1.12 already warns on it
    (MissingArgumentsPropertyInGenericTestDeprecation) -- but the nested form
    is a COMPILE ERROR below dbt-core 1.10.8, so callers must gate on the
    resolved engine capability rather than always nesting. See
    ``_capabilities`` for the measured floors.

    Bare string tests (``not_null``) have no inputs and pass through. So do
    entries already carrying ``arguments``. Mirrors dbt-autofix's
    ``refactor_test_args`` (Apache-2.0), which moves every non-reserved key
    the same way.
    """
    if not isinstance(entry, Mapping) or len(entry) != 1:
        return entry
    ((name, body),) = entry.items()
    if not isinstance(body, Mapping) or "arguments" in body:
        return entry
    arguments = {k: v for k, v in body.items() if k not in _TEST_RESERVED_KEYS}
    if not arguments:
        return entry
    reserved = {k: v for k, v in body.items() if k in _TEST_RESERVED_KEYS}
    return {name: {**reserved, "arguments": arguments}}


def accepted_values_test(values: Sequence[Any], *, field: str = "") -> dict[str, Any]:
    """dbt built-in ``accepted_values`` with the declared value list.

    dbt's macro writes each value as ``'{{ value }}'`` and escapes nothing, so a value
    holding a quote (``O'Brien``) breaks the test's SQL, or adds to it. Such a list is
    written with ``quote: false``: a value holding a quote, a backslash, ``${`` or a control
    character as the SQL string literal of its text for the adapter that runs it
    (:func:`_adapter_literal`), every other value as ``'<text>'``, the literal it is on
    every engine. Any other list is written as before. ``field`` names the column in the
    refusal dbt-glue's compile raises.
    """
    listed = list(values)
    if not any(_needs_escaping(v) for v in listed):
        return {"accepted_values": {"values": listed}}
    return {
        "accepted_values": {
            "values": [
                _adapter_literal(str(v), field) if _needs_escaping(v) else f"'{v}'" for v in listed
            ],
            "quote": False,
        }
    }


def _needs_escaping(value: Any) -> bool:
    """Whether dbt's ``'{{ value }}'`` would end the string early or read an escape, or
    hold a ``${`` that Spark (dbt-databricks, dbt-spark) substitutes before it parses, or
    hold anything dbt-glue cannot send (:mod:`._glue_text`)."""
    from ._glue_text import glue_unsafe

    return glue_unsafe(str(value))


def _adapter_literal(text: str, field: str = "") -> Any:
    """``text`` as a SQL string literal for the adapter dbt runs (``target.type``): each
    engine's own escaping (fluid_build/providers/_sql_safety.py), backslashes too where
    the engine reads them; dbt-glue's compile refuses it (:mod:`._glue_text`, naming
    ``field``); any other adapter forge writes no SQL for gets the quote and the backslash
    doubled, which no engine reads as a way out of the literal (at worst a stricter test).
    Jinja built from literals only (fluid_build/util/dbt_jinja.py)."""
    from fluid_build import fluid_sql as fs
    from fluid_build.data_rules._dbt import ADAPTERS
    from fluid_build.providers._sql_safety import quote_string_literal
    from fluid_build.util.dbt_jinja import GeneratedJinja, jinja_literal, jinja_text

    groups: dict[str, list[str]] = {}
    for adapter, dialect in ADAPTERS.items():
        groups.setdefault(dialect, []).append(adapter)
    out = ""
    for i, (dialect, adapters) in enumerate(groups.items()):
        listed = ", ".join(jinja_literal(a) for a in adapters)
        literal = jinja_text(fs.sql_literal(dialect, text))
        out += ("{% if" if i == 0 else "{% elif") + f" target.type in [{listed}] %}}{literal}"
    from ._glue_text import glue_refusal

    where = f"an accepted value of {field}" if field else "an accepted value"
    refuse = "{{ exceptions.raise_compiler_error(" + jinja_literal(glue_refusal(where)) + ") }}"
    out += "{% elif target.type == 'glue' %}" + refuse
    standard = jinja_text(quote_string_literal(text, backslash_escapes=True))
    return GeneratedJinja(out + "{% else %}" + standard + "{% endif %}")


def relationships_test(to: str, field: str) -> dict[str, Any]:
    """dbt built-in ``relationships`` test — referential integrity.

    ``to`` is wrapped in a dbt ``ref(...)`` so the test binds to a model in
    the same project (matches the copilot generator's long-standing shape).
    """
    return {"relationships": {"to": f"ref('{to}')", "field": field}}


def numeric_range_test(
    *, min_value: Any = None, max_value: Any = None, strictly: Any = None
) -> dict[str, Any] | None:
    """The single numeric range/between dialect (dbt_expectations).

    Inclusive by default (``expect_column_values_to_be_between`` treats
    ``strictly`` as ``false``), so the key is only emitted when the contract
    declares exclusive bounds. Returns ``None`` when neither bound is present.
    """
    body: dict[str, Any] = {}
    if min_value is not None:
        body["min_value"] = min_value
    if max_value is not None:
        body["max_value"] = max_value
    if not body:
        return None
    if strictly:
        body["strictly"] = True
    return {RANGE_TEST_NAME: body}


def expression_test(expression: str) -> dict[str, Any]:
    """``dbt_utils.expression_is_true`` — a predicate placeholder/check.

    Attached to a column, dbt_utils compiles this to
    ``where not(<column_name> <expression>)``, so ``expression`` is the
    *right-hand side* of the comparison (``">= 0"``). Attached to a model it
    compiles to ``where not(<expression>)`` and must be a complete row
    predicate. Either way the string is interpolated into executable SQL —
    never put a ``--`` comment in it.
    """
    return {EXPRESSION_TEST_NAME: {"expression": expression}}


def row_count_test(min_rows: Any) -> dict[str, Any]:
    """``dbt_expectations.expect_table_row_count_to_be_between`` — a volume floor.

    The model-level shape for ``anomaly_detection`` / ``drift_detection``
    thresholds. ``dbt_utils.expression_is_true`` cannot express this: at
    model level it compiles the expression into a ``WHERE`` clause, and a
    warehouse rejects an aggregate there ("count(*) > 100" →
    ``Invalid aggregate function in WHERE clause`` on Snowflake).
    """
    return {ROW_COUNT_TEST_NAME: {"min_value": min_rows}}


def recency_test(
    field: str,
    *,
    window: Any = None,
    datepart: str = "day",
    interval: int = 1,
) -> dict[str, Any]:
    """``dbt_utils.recency`` freshness test on a timestamp column.

    ``datepart``/``interval`` derive from the rule's ISO-8601 ``window``
    (``PT6H`` → ``hour``/6, ``P1D`` → ``day``/1) via the repo's canonical
    converter (:func:`fluid_build.util.freshness.iso_duration_to_freshness_unit`
    — its ``minute | hour | day`` vocabulary is a valid datepart subset); the
    explicit kwargs apply only when the window is absent or unparseable.

    Only kwargs the ``dbt_utils.test_recency`` macro accepts are emitted. The
    previous ``_fluid_window`` carry-through key made every freshness test
    fail at dbt compile time ("unexpected keyword argument"). Round-trip
    intent survives without it: the manifest importer reconstructs the ISO
    window from datepart/interval (``cli/import_workflow/dbt.py``).
    """
    if window is not None:
        from fluid_build.util.freshness import iso_duration_to_freshness_unit

        unit = iso_duration_to_freshness_unit(str(window))
        if unit is not None:
            datepart = unit["period"]
            interval = unit["count"]
    return {RECENCY_TEST_NAME: {"field": field, "datepart": datepart, "interval": interval}}


def sentinel_test(kind: str, column: str | None = None) -> str:
    """A fail-loud ``fluid_*`` sentinel test name for an unmapped rule.

    dbt surfaces a clean "test not found" error pointing at the gap instead of
    dropping a declared check. This is the deliberate divergence retained from
    the exporter (pinned in ``tests/test_dbt_tests_exporter.py``). A nested column's dots become
    ``_``: dbt reads what stands before a dot in a test's name as the package that holds it.
    """
    if not column:
        return f"{SENTINEL_PREFIX}{kind}"
    return f"{SENTINEL_PREFIX}{kind}_{column.replace('.', '_')}"


def with_severity(test: Any, rule: Mapping[str, Any]) -> Any:
    """``test`` at the level ``rule`` asks for: a ``warn`` or ``info`` rule reports and does not
    fail the run (``util.dq_checks.SEVERITIES``, the levels every engine runs a rule at).

    ``error`` and ``critical`` add no key, because ``error`` is the level a dbt test has
    without one. A sentinel is never softened: it stands for a rule nothing checks.
    """
    from ...util.dq_checks import SEVERITIES

    severity = str(rule.get("severity") or "").strip().lower()
    name = test_name(test)
    if SEVERITIES.get(severity) != "warn" or name is None:
        return test
    if isinstance(test, str):
        if name.startswith(SENTINEL_PREFIX):
            return test
        body: dict[str, Any] = {}
    else:
        body = dict(test[name] or {})
    body["config"] = {**(body.get("config") or {}), "severity": "warn"}
    return {name: body}


def _only_warns(test: Any) -> bool:
    """Whether ``test`` reports a violation without failing the run."""
    return _config_of(test).get("severity") == "warn"


def _config_of(test: Any) -> Mapping[str, Any]:
    body = next(iter(test.values())) if isinstance(test, Mapping) and len(test) == 1 else None
    config = body.get("config") if isinstance(body, Mapping) else None
    return config if isinstance(config, Mapping) else {}


def _whatever_severity(test: Any) -> str:
    """``test`` as text without its severity: two tests with one such text check the same."""
    config = _config_of(test)
    if "severity" not in config:
        return repr(test)
    ((name, body),) = test.items()
    left = {key: value for key, value in config.items() if key != "severity"}
    bare = {key: value for key, value in body.items() if key != "config"}
    if left:
        bare["config"] = left
    return repr({name: bare} if bare else name)


#: A column name as SQL reads it without quotes: letters, digits, ``_`` and ``$``, with a dot
#: between the parts of a nested field. dbt writes a test's column into its SQL as it stands.
_PLAIN_COLUMN_RE = re.compile(r"[^\W\d][\w$]*(?:\.[^\W\d][\w$]*)*")


def is_plain_column(name: str) -> bool:
    """Whether ``name`` is one column to a test's SQL, whatever the adapter."""
    return _PLAIN_COLUMN_RE.fullmatch(name) is not None


def _named_after(rule: Mapping[str, Any], sentinel: str, taken: set[str]) -> str:
    """``sentinel`` ending in its rule's id, for a model's own tests. Two rules with one sentinel
    there give dbt the same test name twice, and dbt then refuses the whole project, so no test
    of it runs. A name already ``taken`` (compared without case) is numbered."""
    own = re.sub(r"[^0-9A-Za-z_]+", "_", str(rule.get("id") or "")).strip("_") or "rule"
    base = name = f"{sentinel}_{own}"
    number = 1
    while name.lower() in taken:
        number += 1
        name = f"{base}_{number}"
    taken.add(name.lower())
    return name


# ── Field-level constraint recognition (best-effort, in-the-wild keys) ─────
# Mirrors the canonical FLUID column-constraint recognition already used across
# the codebase (the exporter + ``copilot.enrichment``) so every surface agrees
# on which keys mean what. FLUID columns formally carry ``required`` /
# ``semanticType`` / ``labels``; the ``unique`` / ``enum`` / ``minimum`` /
# ``maximum`` / FK spellings below are accepted best-effort because contracts
# express quality intent inline in practice.

_ENUM_KEYS = ("enum", "acceptedValues", "accepted_values")
_FK_KEYS = ("foreign_key", "foreignKey", "references", "relationship_to")

# ``column.validationRules[]`` is the *schema-sanctioned* way to declare a
# range / enum / FK on a column: the ``column`` definition has
# ``additionalProperties: false`` in every version 0.7.1-0.7.7 and its eleven
# keys include ``validationRules`` but none of the inline ``minimum`` /
# ``maximum`` / ``enum`` / ``foreign_key`` spellings recognised above. Those
# inline forms are accepted best-effort (contracts express intent that way in
# practice) but a contract using them fails ``fluid validate``, so before this
# the richest mapping was unreachable from a valid contract. The rule shapes
# read here are exactly the ones ``cli/import_workflow/dbt.py`` writes
# (``{"type": "range", "constraint": ">= 0 and <= 100"}``,
# ``{"type": "custom", "constraint": "references model.field"}``), which also
# closes the dbt → contract → dbt round trip for those tests.
_RANGE_BOUND_RE = re.compile(r"(>=|<=|>|<)\s*(-?\d+(?:\.\d+)?)")
_BETWEEN_RE = re.compile(
    r"^\s*between\s+(-?\d+(?:\.\d+)?)\s+and\s+(-?\d+(?:\.\d+)?)\s*$", re.IGNORECASE
)
_REFERENCES_RE = re.compile(r"^\s*references\s+(\S+?)\.(\w+)\s*$", re.IGNORECASE)


def validation_rules(col: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The column's ``validationRules[]`` entries (schema-canonical)."""
    raw = col.get("validationRules")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [r for r in raw if isinstance(r, Mapping)]


def _rules_of_type(col: Mapping[str, Any], kind: str) -> list[Mapping[str, Any]]:
    return [
        rule
        for rule in validation_rules(col)
        if str(rule.get("type") or "").strip().lower() == kind
    ]


def column_enum_values(col: Mapping[str, Any], fluid_version: Any = None) -> list[Any]:
    """Return the accepted-value list declared on a column, if any.

    Reads the inline ``enum`` / ``acceptedValues`` keys and the
    schema-canonical ``validationRules[] {type: enum, constraint: "a,b,c"}``
    (the spelling the shipped examples and the dbt importer use; before FLUID 0.8.0
    ``|`` separates values too, as ``fluid test`` reads the list).
    """
    for key in _ENUM_KEYS:
        raw = col.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            vals = [v for v in raw if v is not None]
            if vals:
                return vals
    for rule in _rules_of_type(col, "enum"):
        constraint = rule.get("constraint")
        if isinstance(constraint, str):
            vals = read_enum_constraint(constraint, fluid_version)
            if vals:
                return vals
    return []


def column_range(col: Mapping[str, Any]) -> dict[str, Any]:
    """Return the ``{min_value, max_value[, strictly]}`` declared on a column.

    Accepts ``minimum``/``maximum`` (JSON-Schema spelling), the ``min``/``max``
    aliases the copilot mapper recognises, and the schema-canonical
    ``validationRules[] {type: range, constraint: ">= 0 and <= 100"}`` —
    including ``between X and Y``.

    ``strictly`` is set only when *every* declared bound is exclusive, because
    ``expect_column_values_to_be_between`` has a single flag for both bounds.
    A mix of inclusive and exclusive bounds cannot be expressed faithfully, so
    :func:`constraint_tests` emits a fail-loud sentinel for it rather than
    quietly moving a boundary.
    """
    out: dict[str, Any] = {}
    minimum = col.get("minimum", col.get("min"))
    maximum = col.get("maximum", col.get("max"))
    if isinstance(minimum, (int, float)) and not isinstance(minimum, bool):
        out["min_value"] = minimum
    if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
        out["max_value"] = maximum
    if out:
        return out

    for rule in _rules_of_type(col, "range"):
        constraint = rule.get("constraint")
        if not isinstance(constraint, str):
            continue
        between = _BETWEEN_RE.match(constraint)
        if between is not None:
            return {
                "min_value": _as_number(between.group(1)),
                "max_value": _as_number(between.group(2)),
            }
        bounds = _RANGE_BOUND_RE.findall(constraint)
        if not bounds:
            continue
        parsed: dict[str, Any] = {}
        strict_flags: list[bool] = []
        for operator, literal in bounds:
            key = "min_value" if operator.startswith(">") else "max_value"
            if key in parsed:
                continue
            parsed[key] = _as_number(literal)
            strict_flags.append(operator in (">", "<"))
        if not parsed:
            continue
        if all(strict_flags):
            parsed["strictly"] = True
        elif any(strict_flags):
            parsed["strictly"] = None  # mixed — caller fails loud
        return parsed
    return {}


def _as_number(literal: str) -> Any:
    """``"12"`` → ``12``; ``"1.5"`` → ``1.5``."""
    return float(literal) if "." in literal else int(literal)


def column_relationship(col: Mapping[str, Any]) -> tuple[str, str] | None:
    """Return the ``(to, field)`` foreign-key reference declared on a column.

    Surfaces ``relationships`` in the engine path (previously only the copilot
    generator emitted it). Recognises the copilot ``{to, field}`` dict shape,
    the ODCS-style ``"table.field"`` string (also used by ``datacontract-cli``
    → dbt relationships), and the schema-canonical
    ``validationRules[] {type: custom, constraint: "references model.field"}``
    — the exact shape ``fluid import dbt`` writes when it recovers a dbt
    ``relationships`` test, so that test survives a full round trip.
    Returns ``None`` when no complete FK is declared.
    """
    for key in _FK_KEYS:
        raw = col.get(key)
        if isinstance(raw, Mapping):
            to = raw.get("to") or raw.get("table") or raw.get("model")
            field = raw.get("field") or raw.get("column")
            if to and field:
                return str(to), str(field)
        elif isinstance(raw, str) and "." in raw:
            to, _, field = raw.rpartition(".")
            if to and field:
                return to, field
    for rule in _rules_of_type(col, "custom"):
        constraint = rule.get("constraint")
        if not isinstance(constraint, str):
            continue
        match = _REFERENCES_RE.match(constraint)
        if match is not None:
            return match.group(1), match.group(2)
    return None


def primary_key_columns(schema_cols: Any) -> list[str]:
    """The names of the columns flagged as primary key, in the schema's order."""
    columns = schema_cols if isinstance(schema_cols, Sequence) else ()
    return [
        str(col["name"])
        for col in columns
        if isinstance(col, Mapping) and col.get("name") and column_is_primary_key(col)
    ]


def primary_key_tests(key: Sequence[str], model_tests: Sequence[Any]) -> list[Any]:
    """The model-level test of a primary key ``key`` of several columns: none may repeat as a
    combination. None when a rule of ``model_tests`` fails the run for it already; a rule that
    only warns replaces no constraint, as in :func:`merge_tests`."""
    if len(key) < 2:
        return []
    for test in model_tests:
        body = test.get(UNIQUE_COMBINATION_TEST_NAME) if isinstance(test, Mapping) else None
        if body and set(body.get("key_columns") or ()) == set(key) and not _only_warns(test):
            return []
    if not all(is_plain_column(name) for name in key):
        logger.warning(
            "dbt_primary_key_not_tested: no dbt test for the primary key (%s): it has a name "
            "that is not a plain column name.",
            ", ".join(key),
        )
        return []
    return [unique_combination_test(key)]


def constraint_tests(
    col: Mapping[str, Any], *, key_part: bool = False, fluid_version: Any = None
) -> list[Any]:
    """Translate one schema column's field-level constraints to dbt tests.

    ``required`` → ``not_null``; a declared key → ``unique``; ``enum`` /
    ``acceptedValues`` → ``accepted_values``; ``minimum`` / ``maximum`` →
    the numeric range dialect; a foreign-key reference → ``relationships``.

    Each of those is read from the inline spelling *and* from the
    schema-canonical ``validationRules[]`` (see the note on
    :data:`_RANGE_BOUND_RE`), so the mapping is reachable from a contract that
    passes ``fluid validate``.

    ``key_part`` says that the primary key has other columns too: this one's values may
    repeat then, and :func:`primary_key_tests` tests the combination.
    """
    tests: list[Any] = []

    if is_truthy(col.get("required")):
        tests.append(not_null_test())

    if column_is_unique(col) if key_part else column_is_key(col):
        tests.append(unique_test())

    rel = column_relationship(col)
    if rel is not None:
        tests.append(relationships_test(*rel))

    values = column_enum_values(col, fluid_version)
    if values:
        tests.append(accepted_values_test(values, field=str(col.get("name") or "")))

    bounds = dict(column_range(col))
    if bounds:
        if "strictly" in bounds and bounds["strictly"] is None:
            # Mixed inclusive/exclusive bounds — a single ``strictly`` flag
            # cannot express them, and picking one would silently move a
            # boundary. Fail loud instead.
            bounds.pop("strictly")
            tests.append(sentinel_test("range_mixed_strictness", str(col.get("name") or "")))
        else:
            range_test = numeric_range_test(**bounds)
            if range_test is not None:
                tests.append(range_test)

    return tests


# ── dq.rules[] → dbt test (forward) ───────────────────────────────────────


def rule_type(rule: Mapping[str, Any]) -> str:
    """Normalised lowercase ``dqRule.type``."""
    kind = rule.get("type") or ""
    return kind.strip().lower() if isinstance(kind, str) else ""


def valid_values(rule: Mapping[str, Any]) -> list[Any]:
    """Extract the value list for a ``valid_values`` rule.

    The v0.7.x ``dqRule`` schema has no dedicated value-list field, so the value
    set is carried on an explicit ``validValues`` / ``values`` key (quality
    engine), a nested ``parameters.values`` (engine path), or parsed from a
    ``description`` of the form ``"<col> valid values: a, b, c."`` — mirrors
    ``providers/quality_engine.py`` so the artifact and the live checker agree.
    """
    for key in ("validValues", "values"):
        raw = rule.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            vals = [v for v in raw if v is not None]
            if vals:
                return vals

    params = rule.get("parameters")
    if isinstance(params, Mapping):
        raw = params.get("values")
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            vals = [v for v in raw if v is not None]
            if vals:
                return vals

    description = rule.get("description")
    if isinstance(description, str) and " valid values:" in description.lower():
        import re

        m = re.search(r"valid values:\s*([^.]+)", description, re.IGNORECASE)
        if m:
            return [v.strip() for v in m.group(1).split(",") if v.strip()]

    return []


def allowed_values(
    rule: Mapping[str, Any], schema_cols: Sequence[Any], column: str
) -> list[Any] | None:
    """For a contract before 0.8.0, the values the test of a ``valid_values`` rule takes for
    ``column``: the rule's own
    (:func:`valid_values`), else the column's list, read as ``fluid test`` reads it
    (``quality_engine.value_domain``). ``[]`` when neither declares anything, ``None`` when the
    column declares a pattern, a range or a reference, which a list of values does not say."""
    listed = valid_values(rule)
    if listed:
        return listed
    from ...providers.quality_engine import value_domain

    columns = [dict(c) for c in schema_cols or () if isinstance(c, Mapping)]
    domain = value_domain(dict(rule), columns, column)
    if domain.pattern or domain.bounds or domain.reference is not None:
        return None
    return list(domain.values)


def _completeness_test(rule: Mapping[str, Any], column: str) -> Any:
    """The test of a completeness rule: ``threshold`` is the share of rows with a value, from 0
    to 1, held to ``operator`` (``>=`` when the rule names none), as ``fluid test`` reads it.

    No threshold, or every row (``>=`` or ``==`` 1), is dbt's own ``not_null``. A share no row
    can have, and a comparison ``not_null_proportion`` has no bound for (``>``, ``<``, ``!=``),
    give a fail-loud sentinel rather than a test of something close.
    """
    threshold = rule.get("threshold")
    if threshold is None:
        return not_null_test()
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not 0 <= threshold <= 1
    ):
        return sentinel_test("completeness_threshold", column)
    operator = str(rule.get("operator") or ">=").strip()
    if operator in (">=", "==") and threshold == 1:
        return not_null_test()
    if operator == ">=":
        return not_null_share_test(at_least=threshold)
    if operator == "<=":
        return not_null_share_test(at_least=0, at_most=threshold)
    if operator == "==":
        return not_null_share_test(at_least=threshold, at_most=threshold)
    return sentinel_test("completeness_operator", column)


def completeness_bounds(at_least: Any, at_most: Any) -> list[tuple[str, Any]] | None:
    """Reverse of :func:`_completeness_test`: the ``(operator, threshold)`` of each completeness
    rule a ``not_null_proportion`` test stands for, two when it has two bounds; ``None`` for a
    bound that is no number from 0 to 1 (a Jinja expression, say)."""
    high = 1 if at_most is None else at_most
    for bound in (at_least, high):
        if isinstance(bound, bool) or not isinstance(bound, (int, float)) or not 0 <= bound <= 1:
            return None
    if at_least == high:
        return [("==", at_least)]
    bounds = [(">=", at_least)] if at_least > 0 or high == 1 else []
    return bounds + ([("<=", high)] if high < 1 else [])


def forward_column_rule(
    rule: Mapping[str, Any], column: str, schema_cols: Sequence[Any] = ()
) -> Any | None:
    """Map one column-scoped ``dqRule`` to a dbt test entry (string or dict). ``None`` for a
    ``valid_values`` rule no list of values says, which is named in a warning."""
    kind = rule_type(rule)

    if kind == "completeness":
        return _completeness_test(rule, column)

    if kind == "uniqueness":
        return unique_test()

    if kind == "valid_values":
        values = allowed_values(rule, schema_cols, column)
        if values is None:
            _leave_out(
                rule,
                f"column {column} declares a pattern, a range or a reference, which no list "
                "of values says. A range the column declares keeps its own test, and fluid test "
                "checks the rule",
            )
            return None
        if not values:
            return sentinel_test("valid_values", column)
        accepted = accepted_values_test(values, field=column)
        share = valid_values_share(rule)
        return accepted if share is None else accepted_share_test(accepted, share)

    if kind == "accuracy":
        threshold = rule.get("threshold")
        operator = _SQL_OPERATORS.get(str(rule.get("operator") or ">=").strip())
        if (
            operator is not None
            and isinstance(threshold, (int, float))
            and not isinstance(threshold, bool)
        ):
            # ``dbt_utils.expression_is_true`` attached to a column compiles to
            # ``where not(<column_name> <expression>)`` — the expression is the
            # right-hand side only. Emit exactly the comparison the live
            # quality engine runs for an accuracy rule
            # (``providers/quality_engine.py::_check_accuracy`` →
            # ``MIN(col) <operator> <threshold>``), so the artifact and the
            # checker agree. A SQL *comment* here (the previous placeholder)
            # swallowed the closing paren and made every `dbt test` fail with
            # an opaque Snowflake parser error.
            return expression_test(f"{operator} {threshold}")
        return sentinel_test("accuracy", column)

    if kind == "freshness":
        # Never reached through a column: freshness is model-scoped (see
        # MODEL_SCOPED_RULE_TYPES). Kept explicit so a caller that ignores
        # the partition still emits a fail-loud sentinel rather than the
        # unparseable column-attached recency test.
        return sentinel_test("freshness", column)

    if kind in ("schema", "anomaly_detection", "drift_detection"):
        return sentinel_test(kind, column)

    return sentinel_test(f"unmapped_{kind}", column)


def forward_model_rule(rule: Mapping[str, Any], *, field: str | None = None) -> Any | None:
    """Map one ``dqRule`` to a model-level dbt test.

    ``field`` is the timestamp column a freshness test should measure. It
    comes from the rule's own ``selector`` when the rule names a column, and
    otherwise from :func:`default_recency_field` (the contract's first
    temporal column). The previous hardcoded ``updated_at`` named a column
    that appears nowhere in the contract, so the emitted test failed with
    ``invalid identifier``.
    """
    kind = rule_type(rule)

    if kind == "freshness":
        from ...providers.quality_engine import is_column_list

        if field and is_column_list(field):
            # One clock per rule: the quality engine runs no check for a list ("write one rule per
            # column"), so the dbt test is a named failure too, never a ``field: a,b``.
            return sentinel_test("freshness_columns")
        if field and not is_plain_column(field):
            return sentinel_test("freshness_column_name")
        if field:
            # A missing window keeps ``recency_test``'s documented day/1
            # default; only the *column* is non-negotiable.
            return recency_test(field, window=rule.get("window") or rule.get("threshold"))
        # No column to measure — fail loud rather than inventing an identifier.
        return f"{SENTINEL_PREFIX}freshness_check"

    if kind in ("anomaly_detection", "drift_detection"):
        threshold = rule.get("threshold")
        if isinstance(threshold, (int, float)) and not isinstance(threshold, bool):
            return row_count_test(threshold)
        return sentinel_test(kind)

    if kind in ("completeness", "uniqueness", "valid_values", "accuracy", "schema"):
        # These need a column to be meaningful; a "*" selector is a smell.
        return sentinel_test(f"{kind}_table_level")

    return sentinel_test(f"unmapped_{kind}")


def _leave_out(rule: Mapping[str, Any], why: str) -> None:
    """Say that no dbt test is written for ``rule``."""
    logger.warning(
        "dbt_rule_left_out: no dbt test for the dq rule %r (%s): %s.",
        str(rule.get("id") or "?"),
        rule_type(rule) or "?",
        why,
    )


#: The unit ``dbt_utils.recency`` counts a window in, the largest first.
_DATEPARTS = (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1))


def _tests_of_reading(
    rule: Mapping[str, Any], reading: Reading, schema_cols: Sequence[Any], share_tests: bool
) -> list[tuple[str | None, Any]] | str:
    """The tests that say a 0.8.0 rule as ``fluid test`` measures it, each with its column
    (``None``: a test of the model); a ``str`` says why no dbt test says it."""
    if reading.not_checked is not None:
        return f"it {reading.not_checked[0]}"
    from ...providers.quality_engine import (
        is_column_list,
        rule_columns,
        uniqueness_key,
        whole_domain,
    )

    kind = rule_type(rule)
    selector = rule.get("selector")
    selector = selector.strip() if isinstance(selector, str) else ""
    names = [] if selector == TABLE_SELECTOR else rule_columns(selector)
    if not all(is_plain_column(name) for name in names):
        return "it names a column that SQL does not read as written"
    share = reading.share

    if kind == "completeness":
        if share is None:
            return [(name, not_null_test()) for name in names]
        operator, limit = share
        bounds = {
            ">=": {"at_least": limit},
            "<=": {"at_least": 0, "at_most": limit},
            "==": {"at_least": limit, "at_most": limit},
        }.get(operator)
        if bounds is None:
            return f"dbt_utils.not_null_proportion has no bound for {operator}"
        return [(name, not_null_share_test(**bounds)) for name in names]

    if kind == "uniqueness":
        if share is not None:
            return "dbt's unique test allows no repeated value, and the rule asks for a share"
        if is_column_list(selector):
            key = uniqueness_key(selector, [c for c in schema_cols if isinstance(c, Mapping)])
            return [(None, unique_combination_test(key))]
        return [(name, unique_test()) for name in names]

    if kind == "valid_values":
        found: list[tuple[str | None, Any]] = []
        for name in names:
            domain = whole_domain(schema_cols, name)
            if domain is None or domain.pattern or domain.bounds or domain.reference is not None:
                return f"no list of values says what column {name} allows"
            values = list(domain.values)
            test = accepted_values_test(values, field=name)
            if share is not None:
                if share[0] not in (">=", ">"):
                    return f"dbt has no test of a share that is {share[0]} a number"
                if not share_tests:
                    return (
                        "a share of allowed values needs the fluid_accepted_share macro in the "
                        "dbt project"
                    )
                test = accepted_share_test(test, share)
            found.append((name, test))
        return found

    if kind == "freshness":
        if reading.operator not in ("<=", "<"):
            return f"dbt_utils.recency cannot ask for an age {reading.operator} the window"
        seconds = int(reading.limit or 0)
        datepart, size = next(unit for unit in _DATEPARTS if seconds % unit[1] == 0)
        test = recency_test(names[0], datepart=datepart, interval=seconds // size)
        return [(None, test)]

    if kind == "anomaly_detection":
        number = reading.limit
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            return "it states no threshold"
        operator = reading.operator
        if names:
            sql = _SQL_OPERATORS.get(operator)
            if sql is None:
                return f"its operator {operator} is not one the contract has"
            return [(name, expression_test(f"{sql} {number}")) for name in names]
        rows = {
            ">=": {"min_value": number},
            ">": {"min_value": number, "strictly": True},
            "<=": {"max_value": number},
            "<": {"max_value": number, "strictly": True},
            "==": {"min_value": number, "max_value": number},
        }.get(operator)
        if rows is None:
            return f"dbt has no test of a number of rows that is {operator} a number"
        return [(None, {ROW_COUNT_TEST_NAME: rows})]

    return "no dbt test compares it"


def composite_key(
    rule: Mapping[str, Any], schema_cols: Sequence[Any] = ()
) -> tuple[str, ...] | None:
    """The key of a ``uniqueness`` rule over two or more columns; ``None`` for any other rule,
    ``()`` for a list that cannot be a key (an empty element, a repeated or undeclared
    column), which gets a fail-loud sentinel."""
    if rule_type(rule) != "uniqueness":
        return None
    from ...providers.quality_engine import UniquenessKeyError, is_column_list, uniqueness_key

    selector = rule.get("selector")
    if not is_column_list(selector):
        return None
    try:
        return uniqueness_key(selector, [c for c in schema_cols if isinstance(c, Mapping)])
    except UniquenessKeyError:
        return ()


def bound_columns(
    rule: Mapping[str, Any], schema_cols: Sequence[Any] = ()
) -> tuple[str, ...] | None:
    """The columns an ``accuracy`` or column ``anomaly_detection`` rule's tests go on, one test
    per column (a list is never one column named ``a,b``); ``()`` for a rule that cannot be one
    (an anomaly rule over a column list, a part that is not a plain name, a column declared with a
    non-numeric type: ``quality_engine.bound_rule_columns``), which gets a fail-loud sentinel;
    ``None`` for any other rule and for a table-wide selector (:func:`is_model_scoped` routes
    those). Every part of a list passed the engine's identifier rule before it reached a
    ``column_name``; :func:`partition_rules` checks the one column of a single-column rule."""
    kind = rule_type(rule)
    if kind not in ("accuracy", "anomaly_detection"):
        return None
    from ...providers.quality_engine import BoundRuleError, bound_rule_columns

    try:
        return (
            bound_rule_columns(
                kind, rule.get("selector"), [c for c in schema_cols if isinstance(c, Mapping)]
            )
            or None
        )
    except BoundRuleError:
        return ()


#: The rule types that hold for each column of a list on its own, as ``fluid test`` runs them.
_PER_COLUMN_RULE_TYPES = frozenset({"completeness", "valid_values"})


def _each_listed_column(rule: Mapping[str, Any], column: str) -> tuple[str, ...]:
    """The column names ``rule`` puts into its tests: the one it selects, or each of a
    completeness or valid_values list. ``()`` for a table-wide rule and for a list any other
    type reads its own way (:func:`composite_key`, :func:`bound_columns`)."""
    from ...providers.quality_engine import is_column_list, rule_columns

    if not column:
        return ()
    if not is_column_list(column):
        return (column,)
    if rule_type(rule) not in _PER_COLUMN_RULE_TYPES:
        return ()
    return tuple(rule_columns(column)) or (column,)


def is_model_scoped(rule: Mapping[str, Any]) -> bool:
    """True when this rule's dbt test must attach at model level.

    Either the rule is table-wide (``selector: "*"`` or absent) or its type
    is one dbt can only express as a model-level test
    (:data:`MODEL_SCOPED_RULE_TYPES`).
    """
    selector = rule.get("selector")
    selector = selector.strip() if isinstance(selector, str) else ""
    if not selector or selector == TABLE_SELECTOR:
        return True
    return rule_type(rule) in MODEL_SCOPED_RULE_TYPES


def default_recency_field(schema_cols: Sequence[Any]) -> str | None:
    """The column a table-wide freshness rule should measure.

    The first column in ``contract.schema[]`` whose declared type is
    temporal. Returns ``None`` when the contract declares no temporal
    column, in which case the caller emits a fail-loud sentinel instead of
    a test bound to a column that does not exist.
    """
    for col in schema_cols or ():
        if not isinstance(col, Mapping):
            continue
        name = col.get("name")
        if not isinstance(name, str) or not name:
            continue
        declared = str(col.get("type", "")).strip().lower()
        base = declared.split("(", 1)[0].strip()
        if base.startswith(("timestamp", "datetime", "date")):
            return name
    return None


def partition_rules(
    rules: Sequence[Mapping[str, Any]],
    *,
    schema_cols: Sequence[Any] = (),
    fluid_version: Any = None,
    share_tests: bool = True,
) -> tuple[dict[str, list[Any]], list[Any]]:
    """Split ``dq.rules[]`` into per-column tests and model-level tests.

    The **one** router every dbt-emitting surface uses, so the engine path
    (``engines/dbt/schema_yml.py``) and the exporter
    (``exporters/dbt_tests.py``) cannot disagree about where a rule lands —
    the divergence that made ``selector: "*"`` become a dbt column literally
    named ``*`` on the engine path while the exporter routed it correctly.

    ``fluid_version`` is the contract's. From 0.8.0 a rule gets the tests that say it as
    ``fluid test`` measures it, or none and a warning: a rule that is not checked stops no run,
    so it gets no failing ``fluid_`` name either. ``share_tests`` is whether the project can
    carry ``fluid_accepted_share``.

    Returns ``({column_name: [tests]}, [model_tests])``.
    """
    by_column: dict[str, list[Any]] = {}
    model_tests: list[Any] = []
    fallback_field = default_recency_field(schema_cols)
    taken: set[str] = set()

    def on_model(rule: Mapping[str, Any], test: Any) -> None:
        # A bare name at this level is a sentinel: every real model-level test is a mapping.
        model_tests.append(
            _named_after(rule, test, taken) if isinstance(test, str) else with_severity(test, rule)
        )

    def on_column(rule: Mapping[str, Any], name: str) -> None:
        dbt_test = forward_column_rule(rule, name, schema_cols)
        if dbt_test is not None:
            by_column.setdefault(name, []).append(with_severity(dbt_test, rule))

    for rule in rules:
        if not isinstance(rule, Mapping):
            continue
        if is_condition(rule):
            # A condition is a declared rule about valid data: ``data_rules/_dbt.py`` writes its
            # one ``fluid_rule`` test, so a sentinel here would be a second, failing one.
            continue
        reading = reading_of(rule, schema_cols, fluid_version)
        if reading is not None:
            found = _tests_of_reading(rule, reading, schema_cols, share_tests)
            if isinstance(found, str):
                _leave_out(rule, found)
                continue
            for name, test in found:
                if name is None:
                    on_model(rule, test)
                else:
                    by_column.setdefault(name, []).append(with_severity(test, rule))
            continue
        selector = rule.get("selector")
        selector = selector.strip() if isinstance(selector, str) else ""
        from ...providers.quality_engine import window_not_applied

        if window_not_applied(rule_type(rule), selector, rule.get("window", rule.get("freshness"))):
            # A window judges a load against earlier loads, which no dbt test here does: a
            # sentinel that fails, never the row-count or bound test that passed on any table.
            on_model(rule, sentinel_test("anomaly_detection_window"))
            continue
        column = "" if selector == TABLE_SELECTOR else selector
        listed = _each_listed_column(rule, column)
        if not all(is_plain_column(name) for name in listed):
            # The name would be read as SQL, or as several columns: a model-level sentinel.
            on_model(rule, sentinel_test(f"{rule_type(rule)}_column_name"))
            continue

        key = composite_key(rule, schema_cols)
        if key is not None:
            # A list of columns is one key: a model-level test, never a column named "a,b".
            on_model(rule, unique_combination_test(key) if key else sentinel_test("uniqueness_key"))
            continue

        bound = bound_columns(rule, schema_cols)
        if bound is not None:
            if not bound:
                # A rule dbt cannot test as written: a model-level sentinel, never a column "a,b".
                on_model(rule, sentinel_test(f"{rule_type(rule)}_columns"))
            for name in bound:
                on_column(rule, name)
            continue

        if is_model_scoped(rule):
            dbt_test = forward_model_rule(rule, field=column or fallback_field)
            if dbt_test is not None:
                on_model(rule, dbt_test)
            continue

        for name in listed or (selector,):
            on_column(rule, name)

    return _each_once(by_column, model_tests)


# ── De-duplication (merge dq-rule tests with constraint-derived tests) ─────


def test_identity(test: Any) -> Any:
    """A hashable identity for a dbt test entry, for de-duplication.

    String tests (``not_null``) identify by name; single-key dict tests
    (``{accepted_values: ...}``) identify by their test-name key so two sources
    can't emit the same generic test twice for one column.
    """
    if isinstance(test, str):
        return test
    if isinstance(test, Mapping) and len(test) == 1:
        name = next(iter(test))
        # A rule's share test stands where its accepted_values would: the column's own list
        # must not come back beside it, stricter than the rule.
        return "accepted_values" if name == ACCEPTED_SHARE_TEST_NAME else name
    return repr(test)


def without_repeats(tests: list[Any]) -> list[Any]:
    """``tests`` with each entry once, at the place of its first occurrence.

    Two rules that ask for the same test give dbt the same test twice, and dbt then refuses the
    whole project. Entries that differ in any argument (a second bound, another window) stay.
    Of two entries that differ in their severity alone, the one that fails the run stays.
    """
    kept: dict[str, Any] = {}
    for test in tests:
        key = _whatever_severity(test)
        if key not in kept or (_only_warns(kept[key]) and not _only_warns(test)):
            kept[key] = test
    return list(kept.values())


def _each_once(
    by_column: dict[str, list[Any]], model_tests: list[Any]
) -> tuple[dict[str, list[Any]], list[Any]]:
    """The routed tests of :func:`partition_rules` with each entry once per list."""
    return (
        {name: without_repeats(tests) for name, tests in by_column.items()},
        without_repeats(model_tests),
    )


def merge_tests(primary: list[Any], extra: list[Any]) -> list[Any]:
    """The rule-derived tests ``primary``, then those of ``extra`` that ``primary`` does not
    already name.

    Within ``primary`` an entry is identified by the whole entry: a second bound on one column
    stays, and two equal entries become one. A test of ``extra`` is dropped when ``primary``
    holds a test of the same name (:func:`test_identity`), so an explicitly tuned dq rule is not
    clobbered by the generic constraint-derived form. A rule that only warns replaces no
    constraint: the constraint still fails the run.
    """
    merged = without_repeats(primary)
    taken = {test_identity(test) for test in merged if not _only_warns(test)}
    for test in without_repeats(extra):
        identity = test_identity(test)
        if identity not in taken:
            taken.add(identity)
            merged.append(test)
    return without_repeats(merged)


# ── Forward / reverse tables (bijective mappable subset) ──────────────────
# The dbt-manifest importer (planned) consumes REVERSE_TEST_TO_RULE so the
# reverse translation reuses this module instead of becoming a 4th mapping.
#
# The two tables are hand-written inverses over the mappable subset; the
# round-trip (``reverse(forward(t)) == t`` and vice-versa) is pinned in
# ``tests/test_dbt_tests_exporter.py``. Anything outside this subset —
# ``relationships`` (no FLUID dqRule.type for referential integrity), the
# numeric range test (no ``range`` dqRule.type), and the ``fluid_*`` sentinels
# (deliberately non-standard) — is intentionally not reversible.

FORWARD_RULE_TO_TEST: dict[str, str] = {
    "completeness": "not_null",
    "uniqueness": "unique",
    "valid_values": "accepted_values",
    "accuracy": EXPRESSION_TEST_NAME,
    "freshness": RECENCY_TEST_NAME,
}

REVERSE_TEST_TO_RULE: dict[str, str] = {
    "not_null": "completeness",
    "unique": "uniqueness",
    "accepted_values": "valid_values",
    EXPRESSION_TEST_NAME: "accuracy",
    RECENCY_TEST_NAME: "freshness",
}

#: A second dbt test of a rule type the table above already pairs: only the way back needs it.
_ALSO_REVERSES_TO: dict[str, str] = {
    NOT_NULL_SHARE_TEST_NAME: "completeness",
    ACCEPTED_SHARE_TEST_NAME: "valid_values",
}


def test_name(test: Any) -> str | None:
    """Return the dbt generic-test name for a test entry (string or 1-key dict)."""
    if isinstance(test, str):
        return test
    if isinstance(test, Mapping) and len(test) == 1:
        return next(iter(test))
    return None


def rule_type_to_test_name(dq_rule_type: str) -> str | None:
    """Forward: a canonical ``dqRule.type`` → its dbt generic-test name."""
    return FORWARD_RULE_TO_TEST.get((dq_rule_type or "").strip().lower())


def test_to_rule_type(test: Any) -> str | None:
    """Reverse: a dbt test entry → the FLUID ``dqRule.type`` it derives from.

    The hook the manifest importer consumes. Returns ``None`` for tests outside
    the mappable subset (relationships, range, ``fluid_*`` sentinels).
    """
    name = test_name(test)
    if name is None:
        return None
    return REVERSE_TEST_TO_RULE.get(name) or _ALSO_REVERSES_TO.get(name)
