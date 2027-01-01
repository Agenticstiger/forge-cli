# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Contract text dbt-glue cannot send.

dbt-glue hands each statement to its Glue interactive session as Python source,
``SqlWrapper2.execute('''<sql>''', ...)`` (aws-samples/dbt-glue, ``gluedbapi/cursor.py``):
a non-raw triple-quoted string. There a backslash is a Python escape, and a run of quotes
can end the string before the statement does; a quote also changes the SQL, and ``${`` is
Spark's variable substitution. dbt-glue also reads two words in a statement as its own
controls: ``custom_glue_code_for_dbt_adapter`` sends the statement as Python, and
``dbt_next_query`` splits it in two. No escaping survives both layers for every dbt-glue
release, so text holding any of these is refused wherever the contract puts it into a
statement for a glue target: a column name, an accepted value, a relationship, a rule's
column or values, a stage name or the stage it depends on, and an upstream expose's
location. A profile's ``schema`` and ``location`` also go into ``"..."`` Python strings, so
there a double quote is refused too.

A build targets glue when its engine is ``dbt-glue`` or its runtime platform is ``glue``
or ``aws-glue``. Every message names the field and the rule and never the value.
"""

from __future__ import annotations

import re
from typing import Any, Iterator, List, Mapping, Optional, Tuple

from fluid_build._errors import FluidUserError, doc_url
from fluid_build._schema_versions import from_08_on
from fluid_build._written_places import place
from fluid_build.util.quality_rule_readers import allowed_by_column

#: A quote, a backslash, ``${``, a control character or one of dbt-glue's control words.
_UNSAFE = re.compile(
    r"['\\\x00-\x1f\x7f]|\$\{|custom_glue_code_for_dbt_adapter|dbt_next_query", re.IGNORECASE
)

#: The same, and a double quote: for the profile values dbt-glue writes into ``"..."``.
_PROFILE_UNSAFE = re.compile(_UNSAFE.pattern + '|"', re.IGNORECASE)

RULE = "a quote, a backslash, '${', a control character or a dbt-glue control word"

#: The platforms whose profile is dbt-glue's (``build_runners/dbt/profiles.py``).
GLUE_PLATFORMS = frozenset({"glue", "aws-glue"})

#: Why dbt-glue cannot send it.
WHY = "dbt-glue hands each statement to its Glue session inside a Python string"

#: What to do about it.
FIX = "Remove them from it, or build with another dbt adapter."


def glue_unsafe(text: Any, *, profile: bool = False) -> bool:
    """Whether dbt-glue cannot send ``text`` inside a statement (``profile``: inside the
    ``"..."`` Python strings it writes a profile's ``schema`` and ``location`` into)."""
    rule = _PROFILE_UNSAFE if profile else _UNSAFE
    return isinstance(text, str) and rule.search(text) is not None


def targets_glue(build: Any) -> bool:
    """Whether ``build`` runs on dbt-glue: a ``dbt-glue`` engine, or a glue runtime."""
    from fluid_build.util.dbt_engine import dbt_engine_adapter

    if not isinstance(build, Mapping):
        return False
    if dbt_engine_adapter(build.get("engine")) == "glue":
        return True
    execution = build.get("execution")
    runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
    platform = runtime.get("platform") if isinstance(runtime, Mapping) else None
    return isinstance(platform, str) and platform.strip().lower() in GLUE_PLATFORMS


def contract_targets_glue(contract: Any) -> bool:
    """Whether any build of ``contract`` runs on dbt-glue."""
    builds = contract.get("builds") if isinstance(contract, Mapping) else None
    return isinstance(builds, list) and any(targets_glue(build) for build in builds)


class GlueTextError(FluidUserError):
    """Contract text a glue build cannot send."""


def refuse(fields: List[str]) -> None:
    """Raise :class:`GlueTextError` naming ``fields`` (never their values), if any."""
    if fields:
        raise GlueTextError(
            what=f"{', '.join(fields)} holds {RULE}, which dbt-glue cannot send",
            why=f"{WHY}.",
            fix=FIX,
            doc=doc_url(),
            extras={"fields": list(fields)},
        )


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
            where = f"exposes[{i}].{place(expose, 'contract', 'dq', 'rules', k)}"
            yield f"{where}.selector", rule.get("selector")
            values = list(tm.valid_values(rule))
            of_0_8 = from_08_on((contract or {}).get("fluidVersion"))
            if (of_0_8 or not values) and tm.rule_type(rule) == "valid_values":
                # The values the rule takes from its columns are written too.
                selector = str(rule.get("selector") or "")
                for name in filter(None, (part.strip() for part in selector.split(","))):
                    columns = schema if isinstance(schema, list) else []
                    if of_0_8:  # any of its lists may be the one that is written
                        for listed in allowed_by_column(columns, name).lists:
                            values += listed
                    else:
                        values += tm.allowed_values(rule, columns, name) or []
            for value in values:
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


#: The runtime resources a glue profile carries (``build_runners/dbt/profiles.py``).
PROFILE_KEYS = ("schema", "glue_database", "location")


def _profile_sites(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]]
) -> Iterator[Tuple[str, Any]]:
    """``(field, text)`` for the contract text a glue profile carries, its environment
    placeholders reduced to their defaults: the build's runtime resources, which the
    runner's profile reads, and each expose's ``binding.location`` schema, which
    ``fluid generate`` writes into ``profiles.yml`` (``profiles.resolve_schema_expr``)
    for a glue target to keep."""
    from .sources import _PLACEHOLDER_RE

    def text(value: Any) -> Any:
        # A placeholder becomes ``env_var(...)``; only its default, group 6, is contract text.
        return (
            _PLACEHOLDER_RE.sub(lambda m: m.group(6) or "", value)
            if isinstance(value, str)
            else value
        )

    execution = build.get("execution") if isinstance(build, Mapping) else None
    runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
    resources = runtime.get("resources") if isinstance(runtime, Mapping) else None
    for key in PROFILE_KEYS + ("dataset",):
        if isinstance(resources, Mapping):
            yield f"builds[].execution.runtime.resources.{key}", text(resources.get(key))
    exposes = contract.get("exposes") if isinstance(contract, Mapping) else None
    for i, expose in enumerate(exposes if isinstance(exposes, list) else []):
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        location = binding.get("location") if isinstance(binding, Mapping) else None
        for key in ("schema", "dataset"):
            if isinstance(location, Mapping):
                yield f"exposes[{i}].binding.location.{key}", text(location.get(key))


def glue_text_fields(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
) -> List[str]:
    """Each field whose text dbt-glue cannot send, named once: in a statement, or in the
    ``"..."`` Python strings a glue profile's values go into."""
    statement = [field for field, text in _sites(build, contract) if glue_unsafe(text)]
    profile = [
        field for field, text in _profile_sites(build, contract) if glue_unsafe(text, profile=True)
    ]
    return list(dict.fromkeys(statement + profile))


def refuse_builds_text(contract: Mapping[str, Any]) -> None:
    """Refuse the text of every build of ``contract`` that runs on dbt-glue, each field once."""
    builds = [build for build in contract.get("builds") or [] if targets_glue(build)]
    refuse(list(dict.fromkeys(f for build in builds for f in glue_text_fields(build, contract))))


def glue_text_refusals(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
) -> List[str]:
    """One refusal per field whose text dbt-glue cannot send, each named once."""
    return [glue_refusal(field) for field in glue_text_fields(build, contract)]


#: The ``binding.location`` keys ``engines/dbt/sources.py`` writes into ``sources.yml``.
UPSTREAM_LOCATION_KEYS = ("database", "schema", "dataset", "table", "object", "view", "path")


def upstream_fields(
    index: int, location: Mapping[str, Any], cursors: Tuple[Optional[str], ...], placeholder: Any
) -> List[str]:
    """The fields of consume ``index``'s upstream expose a glue build cannot send: each
    ``binding.location`` value with its environment placeholders (``placeholder``,
    ``sources._PLACEHOLDER_RE``) reduced to their defaults, and the cursor column
    ``loaded_at_field`` reads."""
    fields: List[str] = []
    for key in UPSTREAM_LOCATION_KEYS:
        value = location.get(key)
        # A placeholder becomes ``env_var(...)``; only its default, group 6, reaches SQL.
        text = placeholder.sub(lambda m: m.group(6) or "", value) if isinstance(value, str) else ""
        if glue_unsafe(text):
            fields.append(f"consumes[{index}]: the upstream expose's binding.location.{key}")
    if any(glue_unsafe(cursor) for cursor in cursors):
        fields.append(f"consumes[{index}]: the upstream expose's cursor field")
    return fields
