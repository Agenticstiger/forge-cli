# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Contract text dbt-glue cannot send.

dbt-glue hands each statement to its Glue interactive session as Python source,
``SqlWrapper2.execute('''<sql>''', ...)`` (aws-samples/dbt-glue, ``gluedbapi/cursor.py``):
a non-raw triple-quoted string. There a backslash is a Python escape, and a run of quotes
can end the string before the statement does; a quote also changes the SQL, and ``${`` is Spark's variable substitution. No escaping survives
both layers for every dbt-glue release, so text holding any of these is refused wherever
the contract puts it into a statement for a glue target: a column name, an accepted value,
a relationship, a rule's column or values, a stage name or the stage it depends on.

Every message names the field and the rule and never the value.
"""

from __future__ import annotations

import re
from typing import Any, Iterator, List, Mapping, Optional, Tuple

#: A quote, a backslash, ``${`` or a control character.
_UNSAFE = re.compile(r"['\\\x00-\x1f\x7f]|\$\{")

RULE = "a quote, a backslash, '${' or a control character"

#: Why dbt-glue cannot send it.
WHY = "dbt-glue hands each statement to its Glue session inside a Python string"

#: What to do about it.
FIX = "Remove them from it, or build with another dbt adapter."


def glue_unsafe(text: Any) -> bool:
    """Whether dbt-glue cannot send ``text`` inside a statement."""
    return isinstance(text, str) and _UNSAFE.search(text) is not None


def glue_refusal(field: str) -> str:
    """The refusal for ``field``: what it holds, why dbt-glue cannot send it, the fix."""
    return f"{field} holds {RULE}, which dbt-glue cannot send: {WHY}. {FIX}"


def _sites(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]]
) -> Iterator[Tuple[str, Any]]:
    """``(field, text)`` for every contract text the dbt engine writes into a statement."""
    from . import _test_mapping as tm

    exposes = contract.get("exposes") if isinstance(contract, Mapping) else None
    for i, expose in enumerate(exposes if isinstance(exposes, list) else []):
        section = expose.get("contract") if isinstance(expose, Mapping) else None
        if not isinstance(section, Mapping):
            continue
        schema = section.get("schema")
        for j, col in enumerate(schema if isinstance(schema, list) else []):
            if not isinstance(col, Mapping):
                continue
            where = f"exposes[{i}].contract.schema[{j}]"
            yield f"{where}.name", col.get("name")
            for value in tm.column_enum_values(col):
                yield f"{where} accepted values", str(value)
            relationship = tm.column_relationship(col)
            for part in relationship or ():
                yield f"{where} relationship", part
        dq = section.get("dq")
        rules = dq.get("rules") if isinstance(dq, Mapping) else None
        for k, rule in enumerate(rules if isinstance(rules, list) else []):
            if not isinstance(rule, Mapping):
                continue
            where = f"exposes[{i}].contract.dq.rules[{k}]"
            yield f"{where}.selector", rule.get("selector")
            for value in tm.valid_values(rule):
                yield f"{where} valid values", str(value)
    properties = build.get("properties") if isinstance(build, Mapping) else None
    stages = properties.get("stages") if isinstance(properties, Mapping) else None
    for i, stage in enumerate(stages if isinstance(stages, list) else []):
        if not isinstance(stage, Mapping):
            continue
        yield f"builds[].properties.stages[{i}].name", stage.get("name")
        depends_on = stage.get("dependsOn")
        for j, dependency in enumerate(depends_on if isinstance(depends_on, list) else []):
            yield f"builds[].properties.stages[{i}].dependsOn[{j}]", dependency


def glue_text_refusals(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
) -> List[str]:
    """One refusal per field whose text dbt-glue cannot send, each named once."""
    fields: List[str] = []
    for field, text in _sites(build, contract):
        if glue_unsafe(text) and field not in fields:
            fields.append(field)
    return [glue_refusal(field) for field in fields]
