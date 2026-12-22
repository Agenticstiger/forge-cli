# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The names the Snowflake module writes, and the ones it cannot quote.

The module writes every name it creates between double quotes (the provider quotes it, and
the import ids are written as ``"db"."schema"."table"``). Snowflake takes any text between
double quotes, up to 255 characters, but a double quote, which would end the name early, and
a control, format or line-separator character, which can make a name read as another. A name
with one of them would be written into a resource body or into a
``tofu import`` id as it stands, so it is refused before anything is written or imported:
:func:`refuse_unquotable_names` is what ``emit``, ``discover_imports`` and ``fluid validate``
all call.

A name that Snowflake reads as a different object quoted and unquoted (a lower-case one) is
legal, and existing deployments hold such objects, so it is never refused: it gets a plan
notice (:func:`lower_case_name_notices`). Generating the dbt project of a product with a dbt
build on Snowflake does refuse such a name of a table the module governs
(``engines/dbt/schema_yml.py``), and the notice for it states that refusal's rule.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, Iterator, List, Mapping, Optional, Tuple

from .. import packaging
from ..base import UnsupportedBindingError
from ..provider_match import is_cloud
from .snowflake_bindings import UNQUOTED_NAME_RULE, unquoted_name_problem

#: The longest name Snowflake takes, quoted.
MAX_IDENTIFIER_LENGTH = 255

#: The characters no name holds, by Unicode category, with how a refusal names them: control (a
#: tab, a line break, the C1 controls), format (zero-width and bidirectional overrides),
#: surrogates, and the line and paragraph separators. The same set a role name is refused for
#: (``principals.py``).
_NOT_IN_A_NAME = {
    "Cc": "control character",
    "Cf": "format character",
    "Cs": "surrogate",
    "Zl": "line separator",
    "Zp": "paragraph separator",
}

#: A placeholder apply can fill in: ``{{ env.NAME }}`` with a plain variable name. Anything
#: else between double braces is ordinary text here, so it is judged character by character.
_PLACEHOLDER = re.compile(r"\{\{ *env\.[A-Za-z_][A-Za-z0-9_]* *\}\}")

#: The refusal kind: one for every name this module judges.
REFUSAL_KIND = "snowflake-identifier-invalid"

_REMEDIATION = (
    "Remove the double quote, control or format character from the name, or shorten it to "
    f"{MAX_IDENTIFIER_LENGTH} characters or fewer.",
)

#: The ops :func:`snowflake._emit_from_actions` writes, and the fields of each that name an object.
_ACTION_NAMES = {
    "sf.stream.ensure": ("name", "database", "schema", "source_table"),
    "sf.task.ensure": ("name", "database", "schema", "warehouse"),
    "sf.view.ensure": ("name", "database", "schema"),
    "sf.view.materialized.ensure": ("name", "database", "schema"),
    "sf.procedure.ensure": ("name", "database", "schema"),
    "sf.udf.ensure": ("name", "database", "schema"),
}


def identifier_problem(name: Any) -> Optional[str]:
    """``None`` when Snowflake can take ``name`` between double quotes, else a short reason.

    A name is text of 1 to 255 characters with no double quote and no control, format or
    line-separator character (:data:`_NOT_IN_A_NAME`), judged over the WHOLE name, a
    ``{{ env.NAME }}`` placeholder included: a placeholder that apply never fills in (one
    that looks like a credential) stays in the name as written, so what is between its braces
    is part of the name. Only the length leaves each placeholder out, since apply fills it
    in. A name of placeholders only passes. A name of spaces is legal: Snowflake takes any
    non-empty text quoted. A YAML number (an ``int``) is read as its text; a bool, a mapping,
    a list or a float is not text."""
    if isinstance(name, bool):
        return "it is not text"
    if isinstance(name, int):
        try:
            name = str(name)
        except ValueError:  # an int too large to print
            return "it is not text"
    if not isinstance(name, str):
        return "it is not text"
    if not name:
        return "it is empty"
    if '"' in name:
        return "it has a double quote"
    for char in name:
        kind = _NOT_IN_A_NAME.get(unicodedata.category(char))
        if kind is not None:
            return f"it has a {kind} (U+{ord(char):04X})"
    length = len(_PLACEHOLDER.sub("", name))
    if length > MAX_IDENTIFIER_LENGTH:
        return f"it is {length} characters long, more than {MAX_IDENTIFIER_LENGTH}"
    return None


def quoted_path(*names: str) -> str:
    """The import id the provider takes for a named object: each name between double quotes,
    joined by dots (``"DB"."SCHEMA"."NAME"``). Each name must be one :func:`identifier_problem`
    accepts, so none holds a double quote; a dot, a space or ``$`` is part of the name."""
    return ".".join(f'"{name}"' for name in names)


def _refusal(where: str, problem: str) -> UnsupportedBindingError:
    return UnsupportedBindingError(
        REFUSAL_KIND,
        f"{where} cannot be written as a quoted Snowflake name: {problem}.",
        _REMEDIATION,
    )


def _snowflake_exposes(contract: Mapping[str, Any]) -> Iterator[Tuple[int, Mapping[str, Any]]]:
    exposes = contract.get("exposes") if isinstance(contract, Mapping) else None
    for index, exposure in enumerate(exposes if isinstance(exposes, (list, tuple)) else []):
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if isinstance(binding, Mapping) and is_cloud(binding, "snowflake"):
            yield index, exposure


def _location(exposure: Mapping[str, Any]) -> Mapping[str, Any]:
    location = (exposure.get("binding") or {}).get("location")
    return location if isinstance(location, Mapping) else {}


def _expose_id(exposure: Mapping[str, Any]) -> Optional[str]:
    candidate = exposure.get("exposeId") or exposure.get("id")
    return candidate if isinstance(candidate, str) and candidate else None


def _owned_warehouse(contract: Mapping[str, Any], exposure: Mapping[str, Any]) -> bool:
    """Whether the module creates the expose's warehouse (``containers.warehouse: isolated``)."""
    try:
        resolution = packaging.resolve_packaging(contract)
    except (packaging.PackagingError, AttributeError, TypeError, ValueError):
        return False  # apply refuses it with its own reason
    if resolution.is_legacy:
        return False
    # As the emitter's placement does: an expose with no id gets the contract's default.
    return (
        resolution.decision_for("warehouse", _expose_id(exposure))
        is packaging.ContainerDecision.OWNED
    )


def _volume_override(binding: Mapping[str, Any]) -> Tuple[str, Any]:
    """``(key, name)`` of the external volume the binding names, as the emitter reads it
    (``binding.icebergConfig.properties``), else ``("", None)``."""
    config = binding.get("icebergConfig")
    properties = config.get("properties") if isinstance(config, Mapping) else None
    if isinstance(properties, Mapping):
        for key in ("external_volume", "externalVolume"):
            value = properties.get(key)
            if value:
                return key, value.strip() if isinstance(value, str) else value
    return "", None


def _expose_names(
    contract: Mapping[str, Any], index: int, exposure: Mapping[str, Any]
) -> Iterator[Tuple[str, Any]]:
    """``(where, name)`` of each name the module writes for one expose."""
    base = f"exposes[{index}].binding"
    loc = _location(exposure)
    yield f"{base}.location.database", loc.get("database")
    yield f"{base}.location.schema", loc.get("schema")
    key = "table" if loc.get("table") else "view"
    yield f"{base}.location.{key}", loc.get(key)
    if _owned_warehouse(contract, exposure):
        yield f"{base}.location.warehouse", loc.get("warehouse")
    volume_key, volume = _volume_override(exposure.get("binding") or {})
    if volume_key:
        yield f"{base}.icebergConfig.properties.{volume_key}", volume


def _policy_names(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Any]]:
    """``(where, name)`` of each masking and row access policy the contract names
    (``security.policies``): the name is the contract author's text, written into a resource body
    and, for a row access policy, into an import id. A policy the access declarations derive gets
    a name of the module's making."""
    security = contract.get("security") if isinstance(contract, Mapping) else None
    policies = security.get("policies") if isinstance(security, Mapping) else None
    if not isinstance(policies, Mapping):
        return
    for kind in ("masking", "row_access"):
        entries = policies.get(kind)
        for index, policy in enumerate(entries if isinstance(entries, (list, tuple)) else []):
            if isinstance(policy, Mapping):
                yield f"security.policies.{kind}[{index}].name", policy.get("name")


def _action_names(actions: List[Any]) -> Iterator[Tuple[str, Any]]:
    for index, action in enumerate(actions):
        fields = _ACTION_NAMES.get(action.get("op")) if isinstance(action, Mapping) else None
        if not fields:
            continue
        for field in fields:
            yield f"actions[{index}] ({action['op']}).{field}", action.get(field)
        if action["op"] == "sf.task.ensure":
            after = action.get("after")
            for position, task in enumerate(after if isinstance(after, (list, tuple)) else []):
                yield f"actions[{index}] ({action['op']}).after[{position}]", task


def _refusals(names: Iterable[Tuple[str, Any]]) -> List[UnsupportedBindingError]:
    """A refusal for each ``(where, name)`` whose name cannot be quoted; a name that is not set
    is skipped."""
    found: List[UnsupportedBindingError] = []
    for where, name in names:
        problem = identifier_problem(name) if name else None
        if problem is not None:
            found.append(_refusal(where, problem))
    return found


def identifier_findings(
    contract: Mapping[str, Any], actions: Any = ()
) -> List[UnsupportedBindingError]:
    """A refusal for each name the module writes that cannot be quoted: the database, schema,
    table or view of every Snowflake expose, the warehouse the module creates, an external
    volume the binding names, the masking and row access policies the contract names, and the
    names a planned stream, task, view, procedure or function carries. A name that is not set
    is left to the binding-shape checks."""
    found: List[UnsupportedBindingError] = []
    for index, exposure in _snowflake_exposes(contract):
        found.extend(_refusals(_expose_names(contract, index, exposure)))
    found.extend(_refusals(_policy_names(contract)))
    found.extend(_refusals(_action_names(list(actions or ()))))
    return found


def refuse_unquotable_names(contract: Mapping[str, Any], actions: Any = ()) -> None:
    """Raise the first refusal :func:`identifier_findings` finds."""
    findings = identifier_findings(contract, actions)
    if findings:
        raise findings[0]


def _creates_view(location: Mapping[str, Any]) -> bool:
    """Whether the module creates the view the location names: only one with a statement."""
    from .snowflake import _expose_view_statement  # snowflake.py imports this module

    return _expose_view_statement(location) is not None


def lower_case_name_notices(contract: Mapping[str, Any]) -> List[str]:
    """One line for each database, schema, table or view name of a Snowflake expose that
    Snowflake reads as a different object quoted and unquoted (``unquoted_name_problem``).

    A notice only: such objects exist in deployed accounts, and folding the name would
    replace them. A database or schema the product only references gets none, nor does a view
    the module does not create (one with no statement), a name made only of a placeholder, or
    one that cannot be quoted at all (refused). A line names the part and the reason, never the
    name: the plan reads the contract with each ``{{ env.NAME }}`` filled in, and a value from
    the environment is not the contract's text.

    A table the module puts grants or policies on, in a product with a dbt build on Snowflake
    (:func:`_dbt_builds_on_snowflake`) that writes it, is the exception: generating the dbt project refuses
    each such name of it, referenced or not, so its lines state that refusal and its rule
    (:func:`_dbt_refusal_notices`). They show for a dbt project generated before too, which
    builds another table."""
    try:
        resolution: Optional[Any] = packaging.resolve_packaging(contract)
    except (packaging.PackagingError, AttributeError, TypeError, ValueError):
        resolution = None  # apply refuses it with its own reason
    dbt_builds = _dbt_builds_on_snowflake(contract)
    notices: List[str] = []
    for index, exposure in _snowflake_exposes(contract):
        expose_id = _expose_id(exposure)
        refused = (
            _dbt_refusal_notices(contract, exposure, index)
            if _written_by_any(contract, dbt_builds, expose_id)
            else None
        )
        if refused is not None:
            notices.extend(refused)
            continue
        loc = _location(exposure)
        parts = [
            ("database", loc.get("database"), "database"),
            ("schema", loc.get("schema"), "schema"),
            ("table" if loc.get("table") else "view", loc.get("table") or loc.get("view"), ""),
        ]
        for kind, name, container in parts:
            if not isinstance(name, str) or not name or identifier_problem(name) is not None:
                continue
            if (
                container
                and resolution is not None
                and resolution.decision_for(container, expose_id)
                is packaging.ContainerDecision.REFERENCED
            ):
                continue
            if kind == "view" and not _creates_view(loc):
                continue
            problem = unquoted_name_problem(name)
            if problem is not None:
                notices.append(
                    f"expose {expose_id or '?'}: the {kind} name is a different object quoted "
                    f"and unquoted ({problem}). The module creates it quoted, as written, so a "
                    f"dbt build or an unquoted client reaches the upper-case name, another "
                    f"object, or none when the name cannot be written unquoted."
                )
    return notices


def _dbt_builds_on_snowflake(contract: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The builds of ``contract`` that are dbt projects on Snowflake, as ``fluid generate
    transformation`` reads them: a ``dbt`` or ``dbt-<adapter>`` engine, or none (the schema's
    default is ``dbt``), whose generated project targets Snowflake
    (:func:`~fluid_build.util.dbt_engine.adapter_for_build`)."""
    from fluid_build.util.dbt_engine import adapter_for_build, is_dbt_engine

    builds = contract.get("builds") if isinstance(contract, Mapping) else None
    return [
        build
        for build in (builds if isinstance(builds, list) else [])
        if isinstance(build, Mapping)
        and is_dbt_engine(build.get("engine") or "dbt")
        and adapter_for_build(build, contract) == "snowflake"
    ]


def _written_by_any(
    contract: Mapping[str, Any], builds: List[Mapping[str, Any]], expose_id: Optional[str]
) -> bool:
    """Whether one of ``builds`` writes the expose: generating a project refuses only the
    tables its build writes (``snowflake_platform.build_writes``)."""
    from .snowflake_platform import build_writes

    return any(build_writes(contract, build, expose_id) for build in builds)


def _dbt_refusal_notices(
    contract: Mapping[str, Any], exposure: Mapping[str, Any], index: int
) -> Optional[List[str]]:
    """The lines for a table the module governs (grants, masking policies, row filters) in a
    product with a dbt build on Snowflake: one for each name that generating the dbt project
    refuses (``engines/dbt/schema_yml.py``), with the rule that refusal states, the parts read
    as it reads them. ``None`` when the expose is no table the module governs.

    The plan reads the contract with each ``{{ env.NAME }}`` filled in, so a line names the
    part and the reason, never the name: one written as a placeholder is not the contract's
    text, and generating the project cannot see its value. The dbt build of a project generated
    now stops on such a value instead (the run-time check ``schema_yml`` writes)."""
    from .snowflake_platform import declared_snowflake_table, governs_snowflake_table

    try:
        declared = declared_snowflake_table(exposure)
    except (AttributeError, KeyError, TypeError):
        return None  # not the shape: the generic notice, and apply refuses it
    if declared is None or not governs_snowflake_table(contract, exposure, index):
        return None
    loc = _location(exposure)
    relation = "table" if loc.get("table") else "view"
    names = (loc.get("database"), loc.get("schema"), loc.get("table") or loc.get("view"))
    lines: List[str] = []
    for part, name in zip(("database", "schema", relation), names, strict=True):
        if not isinstance(name, str) or not name or identifier_problem(name) is not None:
            continue
        problem = unquoted_name_problem(name)
        if problem is not None:
            lines.append(
                f"expose {_expose_id(exposure) or '?'}: generating this product's dbt project "
                f"is refused until the {part} name is written with {UNQUOTED_NAME_RULE} "
                f"({problem}); a value an {{{{ env.NAME }}}} placeholder fills in stops the dbt "
                "build instead. The module creates the name quoted, and dbt writes it unquoted, "
                "which Snowflake reads in upper case, so a dbt project generated before builds "
                "another table, without this table's grants and policies."
            )
    return lines
