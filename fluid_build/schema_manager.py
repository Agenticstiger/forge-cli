# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Enhanced FLUID Schema Management System

Provides dynamic schema fetching, caching, version detection, and validation
against the official FLUID schema repository.
"""

from __future__ import annotations

import difflib
import functools
import importlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
    cast,
)

import yaml

from . import _schema_versions, _spec_results, _tool_parts, _written_places
from ._forge_extensions import (
    ExtensionNotRead,
    as_written,
    for_findings,
    misnamed,
    no_place,
    shown_pointer,
    unlisted,
    unread,
    unused,
    used,
    why_required,
    without_what_cannot_be_read,
)
from ._linear_patterns import linear_equivalent
from ._schema_versions import SCHEMA_FILE_PATTERN
from ._validation_issues import json_pointer, message_pointer
from .errors import ValidationError as FluidValidationError
from .severity import is_error
from .util.contract import (
    PRODUCER_MARKER_KINDS,
    build_declares_no_outputs,
    build_names_expose,
)

# Try to import jsonschema for proper validation.
#
# Import ONLY the package. This block is a capability probe whose failure mode
# is silent: JSONSCHEMA_AVAILABLE = False makes _validate_with_jsonschema skip,
# so contract validation stops happening rather than erroring. It previously
# also imported Draft7Validator and RefResolver, neither of which was used
# anywhere in this module — and RefResolver is deprecated, so the day a
# jsonschema release drops it this ImportError would have silently disabled
# schema validation across the CLI. Never name more in a probe than you use.
_JSONSCHEMA_IMPORT_ERROR: Optional[ImportError] = None
try:
    import jsonschema

    JSONSCHEMA_AVAILABLE = True
except ImportError as e:
    JSONSCHEMA_AVAILABLE = False
    _JSONSCHEMA_IMPORT_ERROR = e

# Version constraints
VERSION_PATTERN = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?(?:-(.+))?$")
SCHEMA_REPO_BASE = "https://raw.githubusercontent.com/open-data-protocol/fluid/main/schema"
LOG = logging.getLogger(__name__)

#: Contract objects whose field values a schema error must not quote. A
#: ``sink.catalogAuth`` field names an environment variable, and a value that
#: fails the name pattern may be a secret pasted in its place; jsonschema's
#: messages quote the failing instance (``'<value>' does not match ...``). The
#: same holds for a ``secretRef``, which names a secret and may hold one by mistake,
#: and for a 0.7.7 ``stream.registry``: a credential pasted as a bare ``auth``
#: string, or as ``user:password@`` in ``url``, fails its rule.
#: The masking rules' ``params.secretEnv``, ``secretKeyring``, ``saltEnv`` and ``keyEnv`` name a
#: variable or a keyring entry in the same way, and fail the same pattern.
_UNQUOTED_VALUE_PATHS = frozenset(
    {
        "catalogAuth",
        "secretRef",
        "registry",
        "secretEnv",
        "secretKeyring",
        "saltEnv",
        "keyEnv",
    }
)


def holds_alert(path: Sequence[Any]) -> bool:
    """Whether ``path`` of a contract stands under ``alerts``: at the place of 0.7.7 or in an
    extension, in an entry of ``environments`` too. No value there is shown, whatever fails:
    an alert route may have an address or a key pasted into any of its fields."""
    steps = [str(step) for step in path]
    if steps[:1] == ["environments"]:
        steps = steps[2:]
    if steps[:1] == ["extensions"]:
        steps = steps[2:]
    return steps[:1] == ["alerts"]


def _unexpected_alert_keys(error: Any) -> str:
    """jsonschema's words for keys that an object under ``alerts`` does not take, without one
    that may be an address or a secret."""
    from fluid_build.alerts.routes import KEY_NOT_SHOWN, shown_key

    keys = _unexpected_keys(error)
    said = [shown if (shown := shown_key(key)) == KEY_NOT_SHOWN else repr(shown) for key in keys]
    verb = "was" if len(said) == 1 else "were"
    return f"Additional properties are not allowed ({', '.join(said)} {verb} unexpected)"


#: Validators whose jsonschema message names only keys, never a value.
_KEY_ONLY_VALIDATORS = frozenset({"required", "additionalProperties"})

#: Ends a ``pattern`` error when the value's final line break is all that fails it.
LINE_BREAK_HINT = " (it ends in a line break, which a YAML | or > block keeps and |- or >- drops)"


def format_schema_error(error: Any) -> str:
    """:func:`_schema_error_text`, and how to write it where YAML made a boolean of a word the
    schema wants as a text."""
    text = _schema_error_text(error)
    if _boolean_for_text(error):
        return f'{text}. Write it in quotes, such as "NO"'
    return text


def _boolean_for_text(error: Any) -> bool:
    """Whether ``error`` is a boolean standing where the schema wants a text (YAML reads ``NO``,
    ``yes``, ``on`` and ``off`` written without quotes as booleans)."""
    if not isinstance(error.instance, bool):
        return False
    wanted = error.validator_value
    if error.validator == "type":
        return "string" in ([wanted] if isinstance(wanted, str) else wanted)
    if error.validator == "const":
        return isinstance(wanted, str)
    if error.validator == "enum":
        # With a ``type`` beside it, the error about the type says it already.
        return "type" not in error.schema and all(v is None or isinstance(v, str) for v in wanted)
    if error.validator in ("anyOf", "oneOf"):
        return any(not e.relative_path and _boolean_for_text(e) for e in error.context)
    return False


def _schema_error_text(error: Any) -> str:
    """``error.message``, without the failing value under :data:`_UNQUOTED_VALUE_PATHS`.

    Every path that reports a FLUID-contract schema error formats it here
    (``fluid validate`` on a contract and on a bundle), so a secret pasted in
    place of a ``sink.catalogAuth`` variable name is not printed or saved.

    A ``not: {required: [field]}`` rule, a field the object's ``type`` does not
    take, reads as ``<field> is not allowed here``, or as the rule's own
    ``description`` when it carries one: jsonschema's message would quote the
    whole object and the subschema it must not match.
    Likewise a described ``anyOf`` whose branches are each ``{required: [...]}``
    reads as its ``description``.
    """
    value = error.validator_value
    path = list(error.absolute_path)
    if (
        error.validator == "anyOf"
        and path[-1:] == ["engine"]
        and "builds" in path
        and str(error.instance).strip().lower() == "lakeflow"
    ):
        # The engine new in 0.7.7: an older schema's message would only say that
        # 'lakeflow' is not valid under any of its engines.
        return (
            "'lakeflow' (a Databricks Lakeflow Declarative Pipeline) is an engine of the "
            f"{_schema_versions.schema_label('0.7.7')} schema: set the contract's fluidVersion "
            "to 0.7.7 to use it"
        )
    form_message = _invariant_form_message(error, path)
    if form_message:
        return form_message
    preview_hint = _preview_field_hint(error, path)
    if preview_hint:
        return preview_hint
    if error.validator == "not" and isinstance(value, dict) and list(value) == ["required"]:
        why = error.schema.get("description") if isinstance(error.schema, dict) else None
        if isinstance(why, str) and why:
            return why
        return f"{', '.join(map(str, value['required']))} is not allowed here"
    if (
        error.validator == "anyOf"
        and isinstance(value, list)
        and value
        and all(isinstance(b, dict) and list(b) == ["required"] for b in value)
        and isinstance(error.schema, dict)
        and isinstance(error.schema.get("description"), str)
        and error.schema["description"]
    ):
        # A described ``anyOf: [{required: [a]}, {required: [b]}]``: one of these
        # keys is needed, and jsonschema's message quotes the object and names
        # none of them. An undescribed rule keeps jsonschema's message, which the
        # compat gate pins for the stable schemas.
        return str(error.schema["description"])
    alerts = holds_alert(path)
    if alerts and error.validator == "additionalProperties":
        return _unexpected_alert_keys(error)
    if not alerts and not any(part in _UNQUOTED_VALUE_PATHS for part in error.absolute_path):
        return str(error.message)
    if error.validator in _KEY_ONLY_VALIDATORS:
        return str(error.message)
    if error.validator == "anyOf" and list(error.absolute_path)[-1:] == ["secretRef"]:
        return (
            "is not a secret reference of the form <scheme>://<locator>[#field][?version=n] "
            "(value not shown)"
        )
    if error.validator == "pattern":
        return f"does not match {error.validator_value!r} (value not shown)"
    if error.validator == "not" and isinstance(value, dict) and list(value) == ["pattern"]:
        # ``not: {pattern: ...}``: a token-shaped variable name, or a ``${``.
        return f"must not match {value['pattern']!r} (value not shown)"
    return f"fails {error.validator}: {error.validator_value!r} (value not shown)"


#: Fields new in 0.7.7, by the object that holds them (the last named key of its
#: path: a column's path ends in its index in ``schema``) and a key its path must contain:
#: an older schema's message would only say the field was unexpected.
_PREVIEW_FIELDS = {
    ("semantics", "relationships"): ("exposes", "named relationships between exposes"),
    ("typeParams", "validityParams"): (
        "dimensions",
        "the validity window of a slowly changing dimension",
    ),
    # The AWS streaming container kinds (packaging.containers); every other field
    # 0.7.7 adds for AWS streaming sits under a 0.7.7-only object (stream, mapping) or
    # under the free-form properties.parameters, so an older schema never names it.
    **{
        ("containers", kind): ("packaging", f"the {what} container kind")
        for kind, what in (
            ("lfTagVocabulary", "Lake Formation tag vocabulary"),
            ("emrApplication", "EMR Serverless application"),
            ("schemaRegistry", "Glue schema registry"),
            ("athenaWorkgroup", "Athena workgroup"),
            ("kmsKey", "KMS key"),
            ("mwaaEnvironment", "MWAA environment"),
        )
    },
    ("entities", "lifecycle"): ("exposes", "the life cycle of a versioned entity"),
    ("contract", "invariants"): ("exposes", "rules about valid data"),
    ("rules", "check"): ("dq", "the predicate of a dq rule of type condition"),
    ("rules", "when"): ("dq", "the rows a dq rule of type condition covers"),
    ("rules", "group"): ("dq", "the groups a dq rule of type condition reads"),
    ("schema", "identifierFormat"): ("exposes", "the column's identifier formats"),
    ("schema", "placeholders"): ("exposes", "the column's placeholder values"),
    ("schema", "sharedAttribute"): ("exposes", "an attribute shared across exposes"),
    ("fields", "identifierFormat"): ("exposes", "the field's identifier formats"),
    ("fields", "placeholders"): ("exposes", "the field's placeholder values"),
    ("fields", "sharedAttribute"): ("exposes", "an attribute shared across exposes"),
    ("sink", "changes"): ("builds", "what a change-data-capture sink does with each change"),
    ("consumers", "audience"): ("consumers", "who a consumer is, relative to the data's owner"),
    ("consumers", "clearance"): ("consumers", "the classification a consumer is cleared to read"),
}

#: Top-level fields new in 0.7.7: the object that holds them is the contract itself.
_PREVIEW_ROOT_FIELDS = {
    "privacy": "the owner's privacy rules for releases",
    "version": "the contract's own version",
}


def _preview_field_hint(error: Any, path: List[Any]) -> Optional[str]:
    """What to do about a field new in 0.7.7 on a contract of an older version, or ``None``.

    Only when every key the object does not take is such a field: a typo next to one
    keeps jsonschema's message, which names every unexpected key.
    """
    keys = _unexpected_keys(error)
    named = [part for part in path if isinstance(part, str)]
    if not keys:
        return None
    hints = []
    for key in keys:
        if path:
            field = _PREVIEW_FIELDS.get((named[-1], key)) if named else None
            what = field[1] if field is not None and field[0] in path else None
        else:
            what = _PREVIEW_ROOT_FIELDS.get(key)
        if what is None:
            return None
        hints.append(f"'{key}' ({what})")
    return _preview_text(hints)


def _preview_text(hints: List[str]) -> str:
    """The one sentence that names fields new in 0.7.7 and says to declare 0.7.7."""
    return (
        f"{' and '.join(hints)} {'is a field' if len(hints) == 1 else 'are fields'} of the "
        f"{_schema_versions.schema_label('0.7.7')} schema: set the contract's fluidVersion to "
        "0.7.7 to use it"
    )


def consumer_preview_text(keys: Sequence[str]) -> str:
    """The text ``fluid validate`` prints for ``consumers[]`` fields of the 0.7.7 schema (such as
    ``audience`` and ``clearance``) on a contract that declares an older version, so a command
    that reads those fields refuses with the same words."""
    return _preview_text([f"'{key}' ({_PREVIEW_FIELDS[('consumers', key)][1]})" for key in keys])


def _invariant_form_message(error: Any, path: List[Any]) -> Optional[str]:
    """What is wrong with the form of a ``contract.invariants[]`` entry, or ``None``.

    The schema's ``oneOf`` over the four forms would print the whole entry and say it
    matches none of them. This names the problem instead; when the form keys are right
    and something inside the form is not, it gives the deepest error jsonschema found.
    """
    if error.validator != "oneOf" or len(path) < 2 or path[-2] != "invariants":
        return None
    entry = error.instance
    if not isinstance(entry, dict):
        return None
    forms = [key for key in ("check", "derive", "dependency") if key in entry]
    one_form = "an invariant has exactly one form: check, derive with expr, derive with aggregate, or dependency"
    if not forms:
        if "expr" in entry or "aggregate" in entry:
            return "expr and aggregate go with derive, which names the column they determine"
        return f"no form: {one_form}"
    if len(forms) > 1:
        return f"{' and '.join(forms)} together: {one_form}"
    if forms == ["derive"]:
        values = [key for key in ("expr", "aggregate") if key in entry]
        if not values:
            return (
                "derive needs expr (a FLUID SQL/1 value) or aggregate (a summary over child rows)"
            )
        if len(values) > 1:
            return "derive takes expr or aggregate, not both"
        branch = 1 if values == ["expr"] else 2
    else:
        extra = [key for key in ("expr", "aggregate") if key in entry]
        if extra:
            return f"{' and '.join(extra)} go with derive, not with {forms[0]}"
        if forms == ["dependency"] and "when" in entry:
            return "a dependency takes no when in v1: it covers every row whose from columns are not NULL"
        branch = 0 if forms == ["check"] else 3
    from jsonschema.exceptions import best_match

    # The form is right, so the error is inside its own branch of the oneOf.
    inside = [e for e in error.context or [] if list(e.relative_schema_path)[:1] == [branch]]
    inner = best_match(inside)
    if inner is None:
        return None
    where = ".".join(str(part) for part in inner.relative_path)
    return f"{where}: {format_schema_error(inner)}" if where else format_schema_error(inner)


def _unexpected_keys(error: Any) -> List[str]:
    """The keys an ``additionalProperties`` error is about, in the object's order."""
    if error.validator != "additionalProperties" or not isinstance(error.instance, dict):
        return []
    schema = error.schema if isinstance(error.schema, dict) else {}
    known = schema.get("properties") or {}
    patterns = list((schema.get("patternProperties") or {}).keys())
    # re.search, as jsonschema's additionalProperties reads these keys.
    return [
        key
        for key in error.instance
        if key not in known and not any(re.search(p, str(key)) for p in patterns)
    ]


#: Longest key name a value-free message quotes.
_KEY_NAME_LIMIT = 64
#: How many errors :func:`describe_schema_errors` lists before it counts the rest.
_DESCRIBED_ERROR_LIMIT = 5


def _quoted_key(key: Any) -> str:
    """A key name from the checked document: cut, then escaped so a control character
    or a newline cannot shape the line it is printed in."""
    text = str(key)
    cut = text[:_KEY_NAME_LIMIT] + ("..." if len(text) > _KEY_NAME_LIMIT else "")
    return ascii(cut)


def _named_key(error: Any, key: Any) -> str:
    """:func:`_quoted_key` of ``key``, which the object of ``error`` does not take."""
    if holds_alert(list(error.absolute_path)):
        from fluid_build.alerts.routes import shown_key

        return _quoted_key(shown_key(key))
    return _quoted_key(key)


def _describe_one(error: Any, where: str, seen_required: set) -> List[str]:
    """The lines for one error; every word is a schema constant or a key name.

    The checked document's VALUES are never read (``error.message`` quotes them, so a
    credential pasted into the wrong field would reach a log). Only the names of its
    keys are, to say which one is missing or unknown. The shape follows how Pydantic's
    ``hide_input_in_errors`` and the Rust ``jsonschema`` crate's masking build a message:
    from the location and the rule, never from the input.
    """
    kind = error.validator
    rule = error.validator_value
    here = where or "(top level)"
    if kind == "required":
        if (
            where in seen_required
        ):  # jsonschema yields one error per missing key, each with the whole list
            return []
        seen_required.add(where)
        present = error.instance if isinstance(error.instance, dict) else {}
        missing = [k for k in rule if k not in present]
        prefix = f"{where}." if where else ""
        return [f"{prefix}{k}: required property is missing" for k in missing]
    if kind == "additionalProperties":
        schema = error.schema if isinstance(error.schema, dict) else {}
        known = sorted(map(str, (schema.get("properties") or {}).keys()))
        lines = []
        for key in _unexpected_keys(error):
            close = difflib.get_close_matches(str(key), known, n=1)
            hint = f"; did you mean {_quoted_key(close[0])}?" if close else ""
            listing = f" (known: {', '.join(known)}{hint})" if known else ""
            lines.append(f"{here}: unknown key {_named_key(error, key)}{listing}")
        return lines
    if kind == "enum":
        return [f"{here}: must be one of [{', '.join(ascii(v) for v in rule)}]"]
    if kind == "const":
        return [f"{here}: must be {ascii(rule)}"]
    if kind == "pattern":
        return [f"{here}: does not match the pattern {rule} (value not shown)"]
    if kind == "type":
        names = rule if isinstance(rule, list) else [rule]
        return [f"{here}: must be of type {' or '.join(map(str, names))}"]
    bounds = {
        "minimum": "must be at least",
        "maximum": "must be at most",
        "exclusiveMinimum": "must be greater than",
        "exclusiveMaximum": "must be less than",
        "minLength": "must be at least this many characters:",
        "maxLength": "must be at most this many characters:",
        "minItems": "must hold at least this many items:",
        "maxItems": "must hold at most this many items:",
        "minProperties": "must hold at least this many keys:",
        "maxProperties": "must hold at most this many keys:",
    }
    if kind in bounds:
        return [f"{here}: {bounds[kind]} {rule}"]
    return [f"{here}: fails {kind} (value not shown)"]


def describe_schema_errors(
    errors: Any, *, prefix: str = "", limit: int = _DESCRIBED_ERROR_LIMIT
) -> List[str]:
    """Up to ``limit`` lines that say what is wrong, with no value from the document.

    Unlike :func:`format_schema_error` this reads nothing but schema constants and
    key names, so it is safe for a field that may hold a pasted secret anywhere in
    it. A missing key is named once per object, an unknown key comes with the known
    ones and a close match, and an enum lists what it allows.
    """
    ordered = sorted(
        errors, key=lambda e: ([str(part) for part in e.absolute_path], str(e.validator))
    )
    seen_required: set = set()
    lines: List[str] = []
    for error in ordered:
        where = ".".join([p for p in [prefix] if p] + [str(part) for part in error.absolute_path])
        for line in _describe_one(error, where, seen_required):
            if line not in lines:
                lines.append(line)
    if len(lines) > limit:
        extra = len(lines) - limit
        lines = lines[:limit] + [f"... and {extra} more"]
    return lines


def describe_schema_error(error: Any, *, prefix: str = "") -> str:
    """:func:`describe_schema_errors` for one error, as one string."""
    return "; ".join(describe_schema_errors([error], prefix=prefix))


def _unexpected_key(error: Any) -> Optional[str]:
    """The first key an ``additionalProperties`` error is about, or ``None``."""
    keys = _unexpected_keys(error)
    return keys[0] if keys else None


#: The catalog event of a JSON-Schema error, by the keyword that failed: the
#: ``code`` its ``issues[]`` entry carries in ``fluid validate --format json``.
_SCHEMA_EVENTS = {
    "required": "contract_schema_required",
    "dependentRequired": "contract_schema_required",
    "dependencies": "contract_schema_required",
    "additionalProperties": "contract_schema_unknown_field",
    "unevaluatedProperties": "contract_schema_unknown_field",
    "propertyNames": "contract_schema_unknown_field",
    "type": "contract_schema_type",
    "enum": "contract_schema_enum",
    "const": "contract_schema_enum",
    "pattern": "contract_schema_pattern",
    "writeOnly": "contract_schema_not_allowed",
    "format": "contract_schema_format",
    "oneOf": "contract_schema_no_variant",
    "anyOf": "contract_schema_no_variant",
    "not": "contract_schema_not_allowed",
    **{
        keyword: "contract_schema_bounds"
        for keyword in (
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
            "multipleOf",
            "minLength",
            "maxLength",
            "minItems",
            "maxItems",
            "uniqueItems",
            "contains",
            "minContains",
            "maxContains",
            "minProperties",
            "maxProperties",
        )
    },
}


def schema_error_event(error: Any) -> str:
    """The catalog event of a jsonschema ``error`` (``contract_schema_invalid`` for the rest)."""
    return _SCHEMA_EVENTS.get(str(error.validator), "contract_schema_invalid")


def schema_error_pointer(error: Any) -> str:
    """The RFC 6901 pointer of a jsonschema ``error``: its instance location.

    As JSON Schema's ``instanceLocation``, the object for a missing property;
    the key itself for one the object does not take (``additionalProperties``,
    ``not: {required: [...]}``), because that is the key to delete or rename.
    """
    path = list(error.absolute_path)
    key = _unexpected_key(error)
    if key is None and error.validator == "not" and isinstance(error.instance, dict):
        value = error.validator_value
        if isinstance(value, dict) and list(value) == ["required"]:
            key = next((k for k in value["required"] if k in error.instance), None)
    if key is not None and holds_alert(path):
        from fluid_build.alerts.routes import shown_key

        if shown_key(key) != str(key):  # the object, not a key that may be a secret
            key = None
    return json_pointer([*path, key] if key is not None else path)


def _locate_error(error: Any, locate: Callable[..., Optional[str]]) -> Optional[str]:
    """Where the value an error is about was written, by ``locate``.

    ``additionalProperties`` and ``required`` report the object, not the key:
    an unexpected key is located itself, and a missing one at the object's
    definition, which is where it belongs, not at a file that only merged
    other keys into it.
    """
    path = list(error.absolute_path)
    key = _unexpected_key(error)
    if key is not None:
        return locate([*path, key])
    if error.validator == "required":
        return locate(path, definition=True)
    return locate(path)


def _error_path(error: Any, locate: Optional[Callable[..., Optional[str]]] = None) -> str:
    """Where an error is: ``exposes[0].contract.schema[1].type`` (``root`` for the
    document), after the file and line it was written at when ``locate`` knows
    one: ``fragments/x.yaml:21 (exposes[0]...)``."""
    path = ""
    for part in error.path:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            path += f".{part}" if path else str(part)
    path = path or "root"
    where = _locate_error(error, locate) if locate is not None else None
    return f"{where} ({path})" if where else path


def _end_anchored(pattern: str) -> str:
    r"""``pattern`` with each ``$`` anchor written ``\Z``, the end of the value.

    JSON Schema writes ``pattern`` in ECMA-262, where ``$`` matches only at the
    end of the value. Python's ``$`` also matches before a final ``\n``, so
    jsonschema's ``re.search`` let ``"orders\n"`` through ``^[a-z_]+$``.
    fastjsonschema and js-regex make the same rewrite with a ``(?<!\\)\$``
    finder, which turns ``[$]`` into ``[\Z]`` (that does not compile) and
    misses the ``$`` after an escaped backslash (``\\$``). This scan skips
    escapes and ``[...]`` sets instead.
    """
    out: List[str] = []
    i, in_set = 0, False
    while i < len(pattern):
        token = pattern[i]
        if token == "\\":
            token = pattern[i : i + 2]
        elif in_set:
            in_set = token != "]"
        elif token == "[":
            in_set = True
            # A "]" first in a set, after an optional "^", is a literal.
            first = i + 1 + (pattern[i + 1 : i + 2] == "^")
            if pattern[first : first + 1] == "]":
                token = pattern[i : first + 1]
        i += len(token)
        out.append(r"\Z" if token == "$" and not in_set else token)
    return "".join(out)


@functools.lru_cache(maxsize=None)
def _compiled_pattern(pattern: str) -> re.Pattern[str]:
    return re.compile(_end_anchored(linear_equivalent(pattern)))


def _pattern_keyword(validator: Any, pattern: str, instance: Any, schema: Any) -> Iterator[Any]:
    """jsonschema's ``pattern`` keyword, with ``$`` read as ECMA-262 reads it.

    A pattern a bundled schema shipped that backtracks on long runs of spaces runs as
    its linear-time equivalent (:mod:`fluid_build._linear_patterns`), here and in the
    line-break check below. The message still quotes the schema's own pattern.
    """
    if not validator.is_type(instance, "string") or _compiled_pattern(pattern).search(instance):
        return
    message = f"{instance!r} does not match {pattern!r}"
    if re.search(linear_equivalent(pattern), instance):  # only the final line break fails
        message += LINE_BREAK_HINT
    yield jsonschema.ValidationError(message)


def _write_only_keyword(
    validator: Any, write_only: Any, instance: Any, schema: Any
) -> Iterator[Any]:
    """``writeOnly: true``: a contract may not hold a value there.

    The message never carries the instance: it is a secret, or meant to be.
    """
    if write_only is True:
        # Rendered after the field's path ("...password: write-only: ..."): the
        # console redactor masks the first token after a secret-named key, so
        # that token is the sacrificial "write-only:", never a word the sentence
        # needs.
        yield jsonschema.ValidationError(
            "write-only: a contract may not hold this secret-bearing field's value; "
            "name the secret with secretRef (<scheme>://<locator>) instead"
        )


@functools.lru_cache(maxsize=None)
def _end_anchored_validator(validator_class: Any) -> Any:
    return jsonschema.validators.extend(
        validator_class, {"pattern": _pattern_keyword, "writeOnly": _write_only_keyword}
    )


def schema_validator(schema: Mapping[str, Any], default: Any = None) -> Any:
    """A jsonschema validator for ``schema``, in the dialect it declares, whose
    ``pattern`` ends at the end of the value (:func:`_end_anchored`) and runs a
    known backtracking pattern as its linear-time equivalent. Validate
    against a FLUID schema, or a vendored or plugin one, through this, never
    ``validator_for`` directly. ``default`` is the dialect of a schema that
    declares none, jsonschema's newest when not given. Raises ``ImportError``
    when jsonschema could not be imported; check :data:`JSONSCHEMA_AVAILABLE`
    first to skip instead.

    The keyword is replaced the way check-jsonschema replaces it, with
    ``jsonschema.validators.extend``. Two places keep jsonschema's own
    ``re.search``: ``patternProperties`` keys, as its ``additionalProperties``
    and :func:`_locate_error` read them, and a subschema that declares its own
    ``$schema`` (or a ``$ref``, ``$recursiveRef`` or ``$dynamicRef`` to the
    root, which does), for which jsonschema picks that dialect's own class. No
    FLUID schema has either. Of the vendored ones, only OPDS keys
    ``patternProperties``, with ``^[a-z]{2}$`` language codes. A test fails if
    either changes (``_KEY_PATTERNS`` in tests/test_schema_pattern_end_anchor.py).
    """
    if not JSONSCHEMA_AVAILABLE:
        raise ImportError("jsonschema is not available") from _JSONSCHEMA_IMPORT_ERROR
    if default is None:
        validator_class = jsonschema.validators.validator_for(schema)
    else:
        validator_class = jsonschema.validators.validator_for(schema, default=default)
    return _end_anchored_validator(validator_class)(schema)


@dataclass
class SchemaVersion:
    """Represents a FLUID schema version with metadata."""

    version: str
    major: int
    minor: int
    patch: int
    prerelease: Optional[str] = None
    schema_url: Optional[str] = None
    cached_path: Optional[Path] = None
    last_fetched: Optional[datetime] = None

    def __post_init__(self):
        if not self.schema_url:
            # Construct schema URL based on actual repository structure
            self.schema_url = f"{SCHEMA_REPO_BASE}/fluid-schema-{self.version}.json"

    @classmethod
    def parse(cls, version_str: str) -> SchemaVersion:
        """Parse a version string into components."""
        match = VERSION_PATTERN.match(version_str.strip())
        if not match:
            raise FluidValidationError(
                f"Invalid FLUID version format: {version_str}",
                context={"version": version_str, "expected_format": "X.Y.Z"},
                suggestions=[
                    "Version must follow semantic versioning: major.minor.patch",
                    "Examples: 0.7.1, 0.7.3, 1.0.0",
                    "Prerelease versions: 1.0.0-alpha, 1.0.0-beta.1",
                ],
            )

        major, minor, patch_str, prerelease = match.groups()
        patch = int(patch_str) if patch_str else 0

        return cls(
            version=version_str,
            major=int(major),
            minor=int(minor),
            patch=patch,
            prerelease=prerelease,
        )

    def satisfies(self, constraint: VersionConstraint) -> bool:
        """Check if this version satisfies a constraint."""
        return constraint.matches(self)

    def __str__(self) -> str:
        return self.version

    def _key(self) -> Tuple[Any, ...]:
        """Where this version stands among all of them (``_schema_versions.order_key``): a
        preview before the finished version of its number, and not equal to it."""
        tag = f"-{self.prerelease}" if self.prerelease else ""
        return _schema_versions.order_key(f"{self.major}.{self.minor}.{self.patch}{tag}") or ()

    def __lt__(self, other: SchemaVersion) -> bool:
        return self._key() < other._key()

    def __le__(self, other: SchemaVersion) -> bool:
        return self._key() <= other._key()

    def __gt__(self, other: SchemaVersion) -> bool:
        return self._key() > other._key()

    def __ge__(self, other: SchemaVersion) -> bool:
        return self._key() >= other._key()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SchemaVersion):
            return False
        return self._key() == other._key()


@dataclass
class VersionConstraint:
    """Represents version constraints like >=0.4.0, ~0.5.0, etc."""

    operator: str
    version: SchemaVersion

    @classmethod
    def parse(cls, constraint_str: str) -> VersionConstraint:
        """Parse constraint string like '>=0.4.0' or '~0.5.0'."""
        constraint_str = constraint_str.strip()

        # Extract operator and version
        if constraint_str.startswith(">="):
            op, version_str = ">=", constraint_str[2:].strip()
        elif constraint_str.startswith(">"):
            op, version_str = ">", constraint_str[1:].strip()
        elif constraint_str.startswith("<="):
            op, version_str = "<=", constraint_str[2:].strip()
        elif constraint_str.startswith("<"):
            op, version_str = "<", constraint_str[1:].strip()
        elif constraint_str.startswith("~"):
            op, version_str = "~", constraint_str[1:].strip()
        elif constraint_str.startswith("="):
            op, version_str = "=", constraint_str[1:].strip()
        else:
            # Default to exact match
            op, version_str = "=", constraint_str

        version = SchemaVersion.parse(version_str)
        return cls(operator=op, version=version)

    def matches(self, version: SchemaVersion) -> bool:
        """Check if a version matches this constraint."""
        if self.operator == ">=":
            return version >= self.version
        elif self.operator == ">":
            return version > self.version
        elif self.operator == "<=":
            return version <= self.version
        elif self.operator == "<":
            return version < self.version
        elif self.operator == "~":
            # Compatible within minor version
            return (
                version.major == self.version.major
                and version.minor == self.version.minor
                and version >= self.version
            )
        else:  # '=' or default
            return version == self.version


@dataclass
class ValidationResult:
    """Result of schema validation."""

    is_valid: bool
    schema_version: Optional[SchemaVersion] = None
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    validation_time: Optional[float] = None
    #: What was validated, as the summary names it.
    subject: str = "FLUID contract"
    #: What is worth saying but asks nothing of the author: shown with the result, never an
    #: error or a warning, so ``--strict`` does not fail on one (SARIF's ``note`` level).
    notes: List[str] = field(default_factory=list)
    #: Per message: the catalog event of the check that found it, the RFC 6901 pointer to
    #: where it is, and the fix when the check knows one better than the catalog's (``""``
    #: otherwise). What its ``issues[]`` entry in ``fluid validate --format json`` carries
    #: (``fluid_build._validation_issues``). The messages stay plain strings.
    issue_meta: Dict[str, Tuple[str, str, str]] = field(default_factory=dict)
    #: Per note about parts of the contract: the parts, the ``parts`` of its ``issues[]``
    #: entry, each with its ``name``, ``place``, ``pointer`` and ``further_places``.
    note_parts: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    #: Per message of FLUID 0.8 (``fluid_build._spec_results``): the rule of consistency an
    #: error breaks, or the id of a note that is advice.
    spec_ids: Dict[str, str] = field(default_factory=dict)
    #: FLUID 0.8 accepts the contract, so what fails it is a check of this package's own.
    valid_fluid: bool = False

    def _tag(
        self, message: str, event: Optional[str], pointer: Optional[str], fix: Optional[str]
    ) -> None:
        if event is not None:
            self.issue_meta[message] = (event, pointer or "", fix or "")

    def add_error(
        self,
        error: str,
        *,
        event: Optional[str] = None,
        pointer: Optional[str] = None,
        fix: Optional[str] = None,
    ) -> None:
        """Add a validation error, found by the check ``event``, at ``pointer``."""
        self.errors.append(error)
        self.is_valid = False
        self._tag(error, event, pointer, fix)

    def add_warning(
        self,
        warning: str,
        *,
        event: Optional[str] = None,
        pointer: Optional[str] = None,
        fix: Optional[str] = None,
    ) -> None:
        """Add a validation warning, found by the check ``event``, at ``pointer``."""
        self.warnings.append(warning)
        self._tag(warning, event, pointer, fix)

    def add_note(
        self,
        note: str,
        *,
        event: Optional[str] = None,
        pointer: Optional[str] = None,
        fix: Optional[str] = None,
        parts: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """Add a note: shown with the result, never counted by ``--strict``."""
        self.notes.append(note)
        self._tag(note, event, pointer, fix)
        if parts is not None:
            self.note_parts[note] = parts

    def get_summary(self) -> str:
        """Get a human-readable summary."""
        if self.is_valid:
            summary = f"✅ Valid {self.subject} (schema v{self.schema_version})"
            if self.warnings:
                summary += f"\n⚠️  {len(self.warnings)} warning(s)"
        elif self.valid_fluid:
            # Never "Valid FLUID contract": that is what a passed run prints.
            summary = (
                f"❌ This data-product-forge cannot run the contract ({len(self.errors)} "
                f"error(s)). It is valid FLUID {self.schema_version}."
            )
        else:
            only_rules = self.errors and all(error in self.spec_ids for error in self.errors)
            what = "Not consistent" if only_rules else "Invalid"
            summary = f"❌ {what} {self.subject} ({len(self.errors)} error(s))"
            if self.schema_version:
                summary += f" (schema v{self.schema_version})"

        if self.validation_time:
            summary += f"\nValidation completed in {self.validation_time:.3f}s"

        return summary


def default_cache_dir() -> Path:
    """The folder cached schema downloads live in when no folder is given.

    Shared by every install and tool on the machine, which is why the lookup never lets it
    stand in for a version forge bundles (:meth:`FluidSchemaManager.get_schema`). The one place
    the default is named: the test suite points it at a per-test folder.
    """
    return Path.home() / ".fluid" / "schema_cache"


class SchemaCache:
    """Manages local caching of FLUID schemas."""

    def __init__(self, cache_dir: Optional[Path] = None):
        # The ``schema_cache`` folder is made when the first schema is written, not here: a
        # command that only validates against the bundled schemas (``fluid import --dry-run``)
        # creates no cache folder. ``~/.fluid`` itself is still made by the CLI on every run
        # (``cli/__init__.py::_ensure_fluid_home``).
        self.cache_dir = cache_dir or default_cache_dir()
        self.cache_index_file = self.cache_dir / "index.json"
        self._cache_index: Dict[str, Dict[str, Any]] = {}
        self._load_cache_index()

    def _load_cache_index(self) -> None:
        """Load cache index from disk."""
        if self.cache_index_file.exists():
            try:
                with open(self.cache_index_file, encoding="utf-8") as f:
                    self._cache_index = json.load(f)
            except (json.JSONDecodeError, OSError):
                self._cache_index = {}

    def _save_cache_index(self) -> None:
        """Save cache index to disk."""
        try:
            with open(self.cache_index_file, "w", encoding="utf-8") as f:
                json.dump(self._cache_index, f, indent=2, default=str)
        except OSError as exc:
            LOG.debug(
                "schema_cache_index_write_failed: path=%s error=%s",
                self.cache_index_file,
                exc,
            )

    def get_cached_schema(
        self, version: SchemaVersion, max_age_hours: int = 24
    ) -> Optional[Dict[str, Any]]:
        """Get a cached schema if it exists and is fresh enough."""
        version_key = str(version)
        if _schema_versions.from_08_on(version_key):
            return None
        if version_key not in self._cache_index:
            return None

        entry = self._cache_index[version_key]
        cached_file = self.cache_dir / entry["filename"]

        if not cached_file.exists():
            # Cache entry exists but file is missing
            del self._cache_index[version_key]
            self._save_cache_index()
            return None

        # Check age
        last_fetched = datetime.fromisoformat(entry["last_fetched"])
        if datetime.now() - last_fetched > timedelta(hours=max_age_hours):
            return None

        try:
            with open(cached_file, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return None

    def cache_schema(self, version: SchemaVersion, schema: Dict[str, Any]) -> None:
        """Cache a schema to disk."""
        version_key = str(version)
        if _schema_versions.from_08_on(version_key):
            return
        filename = f"contract_v{version.major}_{version.minor}_{version.patch}.schema.json"
        cached_file = self.cache_dir / filename

        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            with open(cached_file, "w", encoding="utf-8") as f:
                json.dump(schema, f, indent=2)

            self._cache_index[version_key] = {
                "filename": filename,
                "last_fetched": datetime.now().isoformat(),
                "schema_url": version.schema_url,
            }
            self._save_cache_index()
        except OSError as exc:
            LOG.debug(
                "schema_cache_write_failed: version=%s path=%s error=%s",
                version_key,
                cached_file,
                exc,
            )

    def clear_cache(self) -> int:
        """Clear all cached schemas. Returns number of files removed."""
        removed = 0
        for file in self.cache_dir.glob("*.schema.json"):
            try:
                file.unlink()
                removed += 1
            except OSError as exc:
                LOG.debug("schema_cache_remove_failed: path=%s error=%s", file, exc)

        self._cache_index.clear()
        self._save_cache_index()
        return removed

    def list_cached_versions(self) -> List[str]:
        """List all cached schema versions."""
        return [v for v in self._cache_index if not _schema_versions.from_08_on(v)]


def _not_executed_reason(
    engine: Any, expose: Any, rule: Any, columns: Any
) -> Optional[Tuple[str, str]]:
    """``engine.rule_not_executed`` for ``rule`` of ``expose``, except that a window is no reason
    on an expose Databricks data quality monitoring watches (:func:`_monitored_window`): the
    monitor judges the table against its own history. Any other reason still stands."""
    found = engine.rule_not_executed(rule, columns)
    if found is not None and _monitored_window(engine, expose, rule):
        without = {k: v for k, v in rule.items() if k not in ("window", "freshness")}
        found = engine.rule_not_executed(without, columns)
    return found


def _monitored_window(engine: Any, expose: Any, rule: Any) -> bool:
    """``rule`` is an ``anomaly_detection`` rule that names a window, on an expose Databricks data
    quality monitoring watches (``iac/providers/databricks_quality.py``, the reading the Databricks
    dbt job uses): the monitor judges the table against its own history, so the rule is not
    unchecked there. Any error reads as not watched, so the finding stays."""
    if not isinstance(rule, dict) or not isinstance(expose, dict):
        return False
    window = rule.get("window", rule.get("freshness"))
    if engine.window_not_applied(rule.get("type"), rule.get("selector"), window) is None:
        return False
    try:
        match = importlib.import_module("fluid_build.iac.provider_match")
        quality = importlib.import_module("fluid_build.iac.providers.databricks_quality")
        binding = expose.get("binding") or {}
        return bool(match.is_cloud(binding, "databricks") and quality.monitoring_request(expose))
    except Exception:  # noqa: BLE001 - not known to be watched: the finding stays
        return False


def _written_form(contract: Dict[str, Any]) -> Dict[str, Any]:
    """``contract``, in either form, as it is written."""
    if not _schema_versions.from_08_on(contract.get("fluidVersion")):
        return contract
    return cast(Dict[str, Any], as_written(contract))


def extension_errors(contract: Mapping[str, Any]) -> List[Tuple[Any, Optional[str]]]:
    """What the schemas of Forge's extensions refuse in ``contract``, a written one of 0.8.0:
    each error, with the words for it where the extension does not belong there, else ``None``."""
    found = []
    for name in sorted(used(contract)):
        path = Path(__file__).parent / "schemas" / f"fluid-extension-{name}.json"
        schema = json.loads(path.read_text(encoding="utf-8"))
        errors = schema_validator(schema).iter_errors(contract)
        found.extend(sorted(errors, key=lambda e: [str(step) for step in e.absolute_path]))
    return [(error, _why_not_there(error)) for error in found]


def _why_not_there(error: Any) -> Optional[str]:
    """What to say of ``error`` where a schema of an extension refuses anything at all
    (``not: {}``): that the extension does not belong there, or why its member does not."""
    if error.validator_value != {}:
        return None
    why = error.schema.get("description")
    if why and why != "Not a place of this extension.":
        return str(why)
    return no_place(tuple(error.absolute_path))


def required_extension_errors(contract: Any) -> List[Tuple[str, str]]:
    """``(what to say, its JSON Pointer)`` of each extension of Forge that ``requiredExtensions``
    of ``contract`` has to list and does not."""
    return [
        (f"{shown_pointer(path)}: {why_required(name)}", json_pointer(list(path)))
        for name, path in unlisted(contract)
    ]


def _add_required_extension_errors(contract: Any, result: ValidationResult) -> bool:
    """Add what :func:`required_extension_errors` finds, once. Whether it found something."""
    found = required_extension_errors(contract)
    for said, at in found:
        if said not in result.errors:
            result.add_error(said, event="contract_extension_not_read", pointer=at)
    return bool(found)


def _asks_for_required_extensions(error: Any, contract: Any) -> bool:
    """Whether ``error`` is the core's bare request for ``requiredExtensions``, of a contract
    for which Forge can say which name it lacks and why."""
    return (
        error.validator == "required"
        and not error.absolute_path
        and "requiredExtensions" in error.validator_value
        and "requiredExtensions" not in contract
        and bool(unlisted(contract))
    )


def _flink_sql_said(error: Any, contract: Any) -> Optional[str]:
    """What to say of ``error`` when it is the bare request for the ``sql`` of a Flink job that
    lacks ``flinkManagement`` (``streaming/compiler.why_sql_is_missing``), else ``None``."""
    path = list(error.absolute_path)
    if (
        error.validator != "required"
        or "sql" not in error.validator_value
        or "sql" in error.instance
    ):
        return None
    if path[:1] == ["build"] and path[1:] == ["properties"]:
        build = contract.get("build")
    elif path[:1] == ["builds"] and path[2:] == ["properties"]:
        build = contract["builds"][path[1]]
    else:
        return None
    from fluid_build.streaming.compiler import why_sql_is_missing

    return why_sql_is_missing(contract, build)


def _check_forge_extensions(
    contract: Dict[str, Any],
    result: ValidationResult,
    locate: Optional[Callable[..., Optional[str]]] = None,
) -> Tuple[Dict[str, Any], bool]:
    """Forge's extensions of ``contract``, a written one: an error for each thing their
    schemas refuse, at its JSON Pointer, and else for what cannot be read. Gives the form
    for the engines (``contract`` without these extensions when one cannot be read, for the
    checks of the rest) and whether there was no error."""
    if not _schema_versions.from_08_on(contract.get("fluidVersion")):
        return contract, True
    for path, said in unread(contract):
        result.add_warning(
            f"{shown_pointer(path)}: {said}",
            event="contract_extension_unread",
            pointer=json_pointer(list(path)),
        )
    wrong = misnamed(contract)
    for path, said in wrong:
        result.add_error(
            f"{shown_pointer(path)}: {said}",
            event="contract_extension_not_read",
            pointer=json_pointer(list(path)),
        )
    # The root ``then`` of a schema asks for requiredExtensions; that is said in plain words.
    found = [
        (error, misplaced)
        for error, misplaced in extension_errors(contract)
        if list(error.absolute_schema_path)[:1] != ["then"]
    ]
    for error, misplaced in found:
        at = schema_error_pointer(error)
        where = _locate_error(error, locate) if locate is not None else None
        said = misplaced or _flink_sql_said(error, contract) or format_schema_error(error)
        result.add_error(
            f"{where} ({at}): {said}" if where else f"{at}: {said}",
            event=schema_error_event(error),
            pointer=at,
        )
    missing = _add_required_extension_errors(contract, result)
    try:
        return for_findings(contract), not (found or missing or wrong)
    except ExtensionNotRead as exc:
        if not found:  # else the schema has said it
            result.add_error(str(exc), event="contract_extension_not_read", pointer=exc.pointer)
        return without_what_cannot_be_read(contract), False


class FluidSchemaManager:
    """
    Enhanced FLUID Schema Manager with dynamic fetching, caching, and validation.
    """

    # Bundled schema versions (embedded in package)
    BUNDLED_VERSIONS = _schema_versions.BUNDLED_VERSIONS

    # The opt-in versions; ``_schema_versions`` says what one is and how it graduates.
    PREVIEW_VERSIONS: FrozenSet[str] = _schema_versions.PREVIEW_VERSIONS

    @classmethod
    def latest_bundled_version(cls) -> str:
        """The newest STABLE bundled schema version — the default for untagged
        contracts. Preview versions (``PREVIEW_VERSIONS``) are opt-in only and
        excluded here so they never become the silent default."""
        return _schema_versions.newest_stable(cls.BUNDLED_VERSIONS, cls.PREVIEW_VERSIONS)

    @classmethod
    def latest_schema_path(cls) -> "Path":
        """Return the absolute Path to the newest bundled schema JSON file."""
        version = cls.latest_bundled_version()
        return Path(__file__).parent / "schemas" / f"fluid-schema-{version}.json"

    def __init__(
        self,
        cache_dir: Optional[Path] = None,
        logger: Optional[logging.Logger] = None,
        timeout: int = 30,
    ):
        self.cache = SchemaCache(cache_dir)
        self.logger = logger or logging.getLogger(__name__)
        self.timeout = timeout
        self._bundled_schemas: Dict[str, Dict[str, Any]] = {}
        self._load_bundled_schemas()

    def _load_bundled_schemas(self) -> None:
        """Load bundled schemas from package resources."""
        # Get the directory containing this module
        module_dir = Path(__file__).parent
        schemas_dir = module_dir / "schemas"

        if not schemas_dir.exists():
            self.logger.warning(f"Bundled schemas directory not found: {schemas_dir}")
            return

        # Load available schema files
        for schema_file in schemas_dir.glob("fluid-schema-*.json"):
            try:
                # Extract version from canonical filenames like fluid-schema-0.7.2.json
                version_match = SCHEMA_FILE_PATTERN.match(schema_file.name)
                if not version_match:
                    continue

                version = version_match.group(1)

                with open(schema_file, encoding="utf-8") as f:
                    schema = json.load(f)

                self._bundled_schemas[version] = schema
                self.logger.debug(f"Loaded bundled schema for v{version}")

            except (json.JSONDecodeError, OSError) as e:
                self.logger.warning(f"Failed to load bundled schema {schema_file}: {e}")

        # Fallback: ensure we have at least one 0.7.x schema with a
        # minimal definition if none were loaded from disk.
        if not self._bundled_schemas:
            self._bundled_schemas["0.7.4"] = {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "description": "FLUID v0.7.4 Contract Schema (minimal fallback)",
            }

    def detect_version(self, contract: Dict[str, Any]) -> Optional[SchemaVersion]:
        """Detect FLUID version from contract."""
        fluid_version = contract.get("fluidVersion")
        if not fluid_version:
            return None

        try:
            return SchemaVersion.parse(str(fluid_version))
        except ValueError:
            self.logger.warning(f"Invalid fluidVersion format: {fluid_version}")
            return None

    def get_schema(
        self,
        version: Union[str, SchemaVersion],
        force_refresh: bool = False,
        offline_only: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Get schema for a specific version, trying various sources.

        The order is bundled, then cache, then fetch. A version this forge bundles
        always returns the bundled copy: the cache (``~/.fluid/schema_cache``) is
        shared by every install and tool on the machine, so a download of the same
        version, made by one whose bundled set lacked it, must not stand in for the
        schema this forge ships. The cache and the network serve only versions that
        are not bundled.

        Args:
            version: Version string or SchemaVersion object
            force_refresh: Skip the cache and fetch a fresh copy of a version that
                is not bundled. It changes nothing for a bundled version, which is
                the bundled copy either way and is never fetched or cached.
            offline_only: Never fetch. A version that is not bundled is served from
                a fresh cached copy, or is not found.

        Returns:
            Schema dict or None if not found
        """
        if isinstance(version, str):
            try:
                version = SchemaVersion.parse(version)
            except ValueError:
                self.logger.error(f"Invalid version format: {version}")
                return None

        # Bundled schemas first: the schema this forge ships is the one it validates against.
        bundled = self._bundled_schemas.get(str(version))
        if bundled:
            self.logger.debug(f"Using bundled schema for v{version}")
            return bundled

        # Nothing from 0.8 on is read from the cache or downloaded: a version this package does
        # not bundle is one it does not know.
        if _schema_versions.from_08_on(str(version)):
            return None

        # Not bundled: a fresh cached download (unless force refresh)
        if not force_refresh:
            cached = self.cache.get_cached_schema(version)
            if cached:
                self.logger.debug(f"Using cached schema for v{version}")
                return cached

        # Try to fetch from remote (unless offline only)
        if not offline_only:
            fetched = self._fetch_schema(version)
            if fetched:
                self.cache.cache_schema(version, fetched)
                return fetched

        self.logger.error(f"Schema not found for version {version}")
        return None

    def _fetch_schema(self, version: SchemaVersion) -> Optional[Dict[str, Any]]:
        """Fetch schema from remote repository.

        SSRF-guarded — schema_url is normally a hardcoded
        raw.githubusercontent.com URL (gated by the strict version
        regex in SchemaVersion.parse), but SchemaVersion accepts an
        explicit override too. Routing through ``safe_http.fetch_bytes``
        closes the gap if a future code path lets a contract supply
        ``schema_url`` directly, and bounds the request by
        ``self.timeout`` so an unreachable host fails fast instead of
        blocking the CLI for minutes.
        """
        if not version.schema_url:
            return None

        from fluid_build.util.safe_http import UnsafeURLError, fetch_bytes

        try:
            self.logger.info(f"Fetching schema from {version.schema_url}")
            status, _headers, body = fetch_bytes(
                version.schema_url,
                timeout=self.timeout,
                headers={"User-Agent": "FLUID-Build-Tool/1.0"},
            )
            if status != 200:
                self.logger.warning(f"HTTP {status} fetching schema for v{version}")
                return None
            content = body.decode("utf-8")
            schema = json.loads(content)
            self.logger.debug(f"Successfully fetched schema for v{version}")
            return schema
        except UnsafeURLError as e:
            self.logger.warning(f"Refusing schema URL for v{version}: {e}")
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            self.logger.warning(f"Invalid schema content for v{version}: {e}")
        except Exception as e:
            self.logger.warning(f"Unexpected error fetching schema for v{version}: {e}")

        return None

    def find_compatible_version(
        self,
        constraint: Union[str, VersionConstraint],
        available_versions: Optional[List[str]] = None,
    ) -> Optional[SchemaVersion]:
        """
        Find the best compatible version for a constraint.

        Args:
            constraint: Version constraint like '>=0.4.0'
            available_versions: List of available versions to check

        Returns:
            Best matching SchemaVersion or None
        """
        if isinstance(constraint, str):
            constraint = VersionConstraint.parse(constraint)

        if available_versions is None:
            # Use bundled versions + any cached versions
            available_versions = list(self.BUNDLED_VERSIONS) + self.cache.list_cached_versions()

        # Parse and filter compatible versions
        compatible = []
        for version_str in available_versions:
            try:
                version = SchemaVersion.parse(version_str)
                if constraint.matches(version):
                    compatible.append(version)
            except ValueError:
                continue

        # Return the highest compatible version
        return max(compatible) if compatible else None

    def validate_contract(
        self,
        contract: Dict[str, Any],
        schema_version: Optional[Union[str, SchemaVersion]] = None,
        offline_only: bool = False,
        locate: Optional[Callable[..., Optional[str]]] = None,
        served_only: bool = False,
    ) -> ValidationResult:
        """
        Validate a FLUID contract against appropriate schema.

        Warnings never make the result invalid. Failing on them is the caller's
        policy: ``fluid validate --strict`` does it with its exit code.

        Args:
            contract: Contract dictionary to validate
            schema_version: Specific version to validate against (auto-detect if None)
            offline_only: Only use local schemas
            locate: For a path in ``contract``, the fragment it was written in
                (``fragments/x.yaml:21``), or ``None`` for the root contract;
                an error in a fragment is prefixed with it
            served_only: For a command that only reads the exposes, an MCP output port
                (:meth:`check_whole_contract`)

        Returns:
            ValidationResult with details
        """
        import time

        start_time = time.time()

        result = ValidationResult(is_valid=True)

        # Determine schema version
        if schema_version is None:
            detected = self.detect_version(contract)
            if detected is None:
                result.add_error(
                    "No fluidVersion specified in contract",
                    event="contract_schema_required",
                    pointer="",
                )
                return result
            schema_version = detected
        elif isinstance(schema_version, str):
            try:
                schema_version = SchemaVersion.parse(schema_version)
            except ValueError as e:
                result.add_error(
                    f"Invalid schema version: {e}",
                    event="invalid_schema_version",
                    pointer="/fluidVersion",
                )
                return result

        result.schema_version = schema_version

        # An earlier preview has no schema here: the shared checks say which one is read.
        if _schema_versions.newer_preview(contract.get("fluidVersion")):
            self.check_whole_contract(contract, result, schema_valid=False)
            result.is_valid = False
            return result

        # Get appropriate schema
        schema = self.get_schema(schema_version, offline_only=offline_only)
        if schema is None:
            result.add_error(
                _schema_versions.why_no_schema(schema_version),
                event="schema_not_available",
                pointer="/fluidVersion",
            )
            return result

        # Perform validation
        try:
            if JSONSCHEMA_AVAILABLE and "$schema" in schema:
                # Use JSON Schema validation, of the contract as written
                schema_valid = self._validate_with_jsonschema(
                    _written_form(contract), schema, result, locate
                )
                is_valid = self.check_whole_contract(
                    contract,
                    result,
                    schema_valid=schema_valid,
                    served_only=served_only,
                    locate=locate,
                )
                is_valid = is_valid and schema_valid
            else:
                # Fallback to a minimal required-field check only when the
                # jsonschema library is unavailable (jsonschema is a hard
                # dependency, so this branch is defensive).
                is_valid = self._validate_basic(contract, schema_version, result)

            if not is_valid:
                result.is_valid = False

        except Exception as e:
            result.add_error(
                f"Validation failed with error: {str(e)}", event="validation_error", pointer=""
            )

        # Version compatibility warnings — only 0.7.x is supported.
        if schema_version.major == 0 and schema_version.minor < 7:
            result.add_warning(
                f"Schema version {schema_version} is deprecated",
                event="contract_version_unsupported",
                pointer="/fluidVersion",
            )

        result.validation_time = time.time() - start_time
        return result

    def check_whole_contract(
        self,
        contract: Dict[str, Any],
        result: ValidationResult,
        *,
        schema_valid: bool,
        served_only: bool = False,
        locate: Optional[Callable[..., Optional[str]]] = None,
    ) -> bool:
        """The checks of a whole contract that JSON Schema cannot express, added to ``result``:
        the extensions of Forge (:func:`_check_forge_extensions`), managed streaming (only when
        ``schema_valid``: it reads shapes the schema has checked), repeated build and expose ids,
        builds that share a Kafka Connect connector, an expose's ``producer`` marker, and quality
        rules that cannot run. ``False`` when one of them found an error.

        The one list of these checks for both reports of ``fluid validate``: a contract file's
        (:meth:`validate_contract`) and a bundle's (``cli/validate.py``, which pipeline stage 2
        and ``fluid ship`` run). A check written anywhere else does not reach a bundle.

        ``served_only`` is for a command that builds and deploys nothing, an MCP output port. It
        finds its expose by the id, so an id used twice is an error there too, and so is an
        extension of Forge that cannot be read, as its parts were to the schema of 0.7.7. The
        other checks are about what a build or a provider does, and do not run.
        """
        try:
            if served_only:
                contract = _written_form(contract)
                _engines, read = _check_forge_extensions(contract, result, locate)
                # A rule of consistency too, and the one of them that is about who is served.
                for _name, path, said in unused(contract):
                    at = json_pointer(list(path))
                    event = "contract_extension_not_read"
                    result.add_error(f"{at}: {said}", event=event, pointer=at)
                    read = False
                return self._validate_unique_expose_ids(contract, result) and read
            contract = _written_form(contract)
            # The contract stops here: nothing below may act on what it asks for.
            if self._refuse_earlier_preview_or_tool_parts(contract, result):
                return False
            # What is left of them has no meaning in 0.8.0: the checks below judge the rest.
            contract = _tool_parts.without_tool_parts(contract)
            # From here on the checks read the form for the engines; their findings name the
            # places of the written one.
            contract, read = _check_forge_extensions(contract, result, locate)
            since = _written_places.so_far(result)
            valid = self._validate_managed_streaming(contract, result) if schema_valid else True
            # From 0.8 on, FLUID has five rules of consistency, the two id rules among them.
            if schema_valid and _spec_results.has_rules(contract):
                result.valid_fluid = _spec_results.add_consistency(result, contract)
                valid = result.valid_fluid and valid
            else:
                # Read apart from the schema's verdict: it looks at the ids only and skips
                # every other shape, so a contract with this and another problem reports both.
                valid = self._validate_unique_build_ids(contract, result) and valid
                valid = self._validate_unique_expose_ids(contract, result) and valid
            valid = self._validate_connector_names(contract, result) and valid
            # Read apart from the schema's verdict, like the repeated ids above: it looks at
            # the markers it can read and skips every other shape.
            valid = self._validate_producer(contract, result) and valid
            valid = self._validate_kafka_topics(contract, result) and valid
            valid = self._validate_task_runner_placement(contract, result) and valid
            valid = self._validate_pre_land_hooks(contract, result) and valid
            valid = self._validate_image_signatures(contract, result) and valid
            self._warn_unexecuted_dq_rules(contract, result)
            self._warn_unenforced_topic_grants(contract, result)
            _written_places.as_the_author_wrote(result, contract, since)
            valid = valid and read
        except Exception as e:
            result.add_error(
                f"Validation failed with error: {str(e)}", event="validation_error", pointer=""
            )
            return False
        return valid

    def _refuse_earlier_preview_or_tool_parts(
        self, contract: Dict[str, Any], result: ValidationResult
    ) -> bool:
        """An error for an earlier preview, or one for each tool part a contract of 0.8.0 writes
        at its old place (:mod:`fluid_build._tool_parts`). ``True`` when there was one."""
        replaced = _schema_versions.why_preview_replaced(contract.get("fluidVersion"))
        if replaced is not None:
            result.add_error(replaced, event="contract_preview_replaced", pointer="/fluidVersion")
            return True
        # A part the schema of 0.8.0 lets through has no meaning there: the check of a contract
        # accepts it; ``fluid validate`` and every command that acts refuse it.
        parts = [
            (path, name)
            for path, name in _tool_parts.tool_parts(contract)
            if not _tool_parts.advised(path)
        ]
        for path, name in parts:
            result.add_error(
                _tool_parts.message(contract, path, name),
                event="contract_tool_part_not_read",
                pointer=_tool_parts.pointer(path),
            )
        return bool(parts)

    def _validate_pre_land_hooks(self, contract: Dict[str, Any], result: ValidationResult) -> bool:
        """A build whose runner runs no pre-land hook names none in ``properties.preLand``.

        Only the DuckDB runner starts them: on any other engine the names were ignored, and the
        build landed its rows without the scan the contract asks for. Read apart from the
        schema's verdict, like the checks around it.
        """
        from fluid_build.util.pre_land_hooks import pre_land_problem

        builds = contract.get("builds")
        if not isinstance(builds, list):
            return True
        before = len(result.errors)
        for i, build in enumerate(builds):
            message = pre_land_problem(build, i)
            if message is not None:
                result.add_error(
                    message,
                    event="contract_pre_land_hooks_unsupported",
                    pointer=json_pointer(["builds", i, "properties", "preLand"]),
                )
        return len(result.errors) == before

    def _validate_image_signatures(
        self, contract: Dict[str, Any], result: ValidationResult
    ) -> bool:
        """No build declares an ``image_signature``: forge checks none, so the contract would name
        a protection that nobody applies. Read apart from the schema's verdict, like the checks
        around it.
        """
        from fluid_build.util.image_signatures import declared_in, image_signature_problem

        builds = contract.get("builds")
        if not isinstance(builds, list):
            return True
        before = len(result.errors)
        for i, build in enumerate(builds):
            message = image_signature_problem(build, i)
            if message is not None:
                block = declared_in(build)
                result.add_error(
                    message,
                    event="contract_image_signature_not_checked",
                    pointer=json_pointer(["builds", i, "properties", block, "image_signature"]),
                )
        return len(result.errors) == before

    def _validate_task_runner_placement(
        self, contract: Dict[str, Any], result: ValidationResult
    ) -> bool:
        """A ``taskRunner`` in the top-level ``orchestration.airflow``: an error, since only a
        build's block is read (the schema def is shared, so it lets this one through)."""
        from fluid_build.util.airflow_task_flags import MISPLACED_TASK_RUNNER

        top = contract.get("orchestration")
        airflow = top.get("airflow") if isinstance(top, dict) else None
        if not isinstance(airflow, dict) or "taskRunner" not in airflow:
            return True
        result.add_error(
            MISPLACED_TASK_RUNNER,
            event="contract_task_runner_misplaced",
            pointer="/orchestration/airflow/taskRunner",
        )
        return False

    def _validate_managed_streaming(
        self, contract: Dict[str, Any], result: ValidationResult
    ) -> bool:
        """Typed nested columns and the managed Flink lane: checks of a whole contract.

        Not part of :meth:`_validate_with_jsonschema`, which ``fluid validate
        --fragment`` also runs on a fragment, and a fragment can be a list or a
        string.
        """
        from fluid_build.streaming.compiler import (
            validation_errors,
            validation_notes,
            validation_warnings,
        )
        from fluid_build.streaming.types import (
            UnknownTypeName,
            parse_type,
            with_required_map_keys,
        )

        open_names = _schema_versions.at_least(contract.get("fluidVersion"), _tool_parts.SINCE)
        before = len(result.errors)
        for position, expose in enumerate(contract.get("exposes") or []):
            columns = (expose.get("contract") or {}).get("schema") or []
            for index, column in enumerate(columns):
                if {"fields", "element", "key", "value"} & column.keys():
                    try:
                        # The path the compiler labels the same column with, so the
                        # one error is reported once, below.
                        parse_type(
                            with_required_map_keys(column) if open_names else column,
                            path=f"exposes[{position}].contract.schema.{column['name']}",
                        )
                    except ValueError as exc:
                        # 0.8.0 takes any type name: the platform that lacks it says so.
                        if open_names and isinstance(exc, UnknownTypeName):
                            continue
                        result.add_error(
                            str(exc),
                            event="contract_streaming_types",
                            pointer=json_pointer(
                                ["exposes", position, "contract", "schema", index]
                            ),
                        )
        for message in validation_errors(contract):
            # A column the loop above reported is the compiler's first error too.
            if message.removeprefix("Managed Flink: ") not in result.errors:
                result.add_error(
                    message,
                    event="contract_managed_flink",
                    pointer=message_pointer(message.removeprefix("Managed Flink: "), contract),
                )
        for message in validation_warnings(contract):
            result.add_warning(
                message,
                event="contract_managed_flink",
                pointer=message_pointer(message.removeprefix("Managed Flink: "), contract),
            )
        for message in validation_notes(contract):
            result.add_note(message, event="contract_managed_flink_rule_not_enforced")
        return len(result.errors) == before

    def _validate_unique_build_ids(
        self, contract: Dict[str, Any], result: ValidationResult
    ) -> bool:
        """A ``builds[].id`` used twice: an error at each later use, naming the first.

        The id names a build's run state, its result table and its schedule task, so the second
        build would replace the first's output, or stop a later stage on a message that never
        names the id. JSON Schema cannot say "unique on one key" (``uniqueItems`` compares whole
        items), so the rule is here, in the whole-contract checks that validate, plan and apply
        all run. The pointer is the later entry's, as Kubernetes' validation reports a
        duplicate list item (``spec.ports[1].name: Duplicate value``), and the message names
        the earlier one, as actionlint does ("previously defined at"). Only a non-empty string
        id is compared: the schema reports every other shape.
        """
        builds = contract.get("builds")
        if not isinstance(builds, list):
            return True
        before = len(result.errors)
        first: Dict[str, int] = {}
        for position, build in enumerate(builds):
            build_id = build.get("id") if isinstance(build, dict) else None
            if not isinstance(build_id, str) or not build_id:
                continue
            if build_id not in first:
                first[build_id] = position
                continue
            result.add_error(
                f"builds[{position}].id: the build id {build_id!r} is already used by "
                f"builds[{first[build_id]}]. The id names a build's run state, its result table "
                "and its schedule task, so the second build would replace the first one's "
                "output. Give each build its own id.",
                event="contract_duplicate_build_id",
                pointer=json_pointer(["builds", position, "id"]),
            )
        return len(result.errors) == before

    def _validate_connector_names(self, contract: Dict[str, Any], result: ValidationResult) -> bool:
        """Two builds that lead to one Kafka Connect connector, or to one Debezium server name:
        an error at the later one (``util/connector_names.py``)."""
        builds = contract.get("builds")
        if not isinstance(builds, list) or len(builds) < 2:
            return True
        from fluid_build.util.connector_names import name_clashes

        clashes = name_clashes(contract)
        for position, message in clashes:
            result.add_error(
                message,
                event="contract_connector_name_clash",
                pointer=json_pointer(["builds", position, "properties"]),
            )
        return not clashes

    def _validate_unique_expose_ids(
        self, contract: Dict[str, Any], result: ValidationResult
    ) -> bool:
        """An ``exposes[]`` id used twice: an error at each later use, naming the first.

        Plan and apply key an expose's action and its output by the id, so the second expose
        collapsed into the first (or stopped a later stage on a message that never names the
        id). Both spellings the schema admits (``exposeId`` and its ``id`` alias) count as the
        one id. The pointer is the later entry's, and the message names the earlier one, as for
        :meth:`_validate_unique_build_ids`.
        """
        exposes = contract.get("exposes")
        if not isinstance(exposes, list):
            return True
        before = len(result.errors)
        first: Dict[str, int] = {}
        for position, expose in enumerate(exposes):
            if not isinstance(expose, dict):
                continue
            key = "exposeId" if expose.get("exposeId") else "id"
            expose_id = expose.get(key)
            if not isinstance(expose_id, str) or not expose_id:
                continue
            if expose_id not in first:
                first[expose_id] = position
                continue
            result.add_error(
                f"exposes[{position}].{key}: the expose id {expose_id!r} is already used by "
                f"exposes[{first[expose_id]}]. The id names an expose's plan action and its "
                "output, so the second expose would replace the first one's. Give each expose "
                "its own id.",
                event="contract_duplicate_expose_id",
                pointer=json_pointer(["exposes", position, key]),
            )
        return len(result.errors) == before

    def _validate_producer(self, contract: Dict[str, Any], result: ValidationResult) -> bool:
        """An expose's ``producer: {kind: external}``: where it may stand, and what it excludes.

        The marker says that something outside forge-cli writes the records, so ``fluid apply``
        lands nothing under the expose's name. Two things would make that a lie or a hiding
        place, and each is an error: a ``kind`` other than ``topic`` or ``stream`` (a table
        forge-cli could land would be skipped without a word), and a build that names the
        expose in ``outputs`` (two writers for one expose). A build that declares no ``outputs``
        may write any expose, so it does not block the marker; it gets a note, as it says
        nothing about what it writes. The marker does not say who creates the topic.
        """
        exposes = contract.get("exposes")
        if not isinstance(exposes, list):
            return True
        raw_builds = contract.get("builds")
        builds = [
            (j, b)
            for j, b in enumerate(raw_builds if isinstance(raw_builds, list) else [])
            if isinstance(b, dict)
        ]
        before = len(result.errors)
        for i, expose in enumerate(exposes):
            producer = expose.get("producer") if isinstance(expose, dict) else None
            if not isinstance(producer, dict) or producer.get("kind") != "external":
                continue  # a malformed marker is the schema's to report
            expose_id = expose.get("exposeId")
            pointer = json_pointer(["exposes", i, "producer"])
            kind = expose.get("kind")
            if kind not in PRODUCER_MARKER_KINDS:
                result.add_error(
                    f"exposes[{i}].producer: a producer marker is accepted on kind topic and "
                    f"stream only, and this expose is kind {kind!r}. forge-cli lands "
                    f"{kind!r} data itself, so the marker would make apply skip it without a "
                    "word. Remove producer, or change the kind to topic or stream.",
                    event="contract_producer_invalid",
                    pointer=pointer,
                )
                continue
            writers = [j for j, b in builds if build_names_expose(b, expose_id)]
            if writers:
                names = ", ".join(f"builds[{j}]" for j in writers)
                result.add_error(
                    f"exposes[{i}].producer: {names} names {expose_id!r} in outputs, so "
                    "forge-cli runs a writer for it, and one expose has one writer. Remove "
                    f"producer, or remove {expose_id!r} from the build's outputs.",
                    event="contract_producer_invalid",
                    pointer=pointer,
                )
                continue
            silent = [j for j, b in builds if build_declares_no_outputs(b)]
            if silent:
                names = ", ".join(f"builds[{j}]" for j in silent)
                result.add_note(
                    f"exposes[{i}].producer: {names} declares no outputs, so it may write "
                    f"{expose_id!r}. The marker says something else writes it: forge-cli lands "
                    "nothing under that name and plans the build for the other exposes only. "
                    "Declare outputs on the build to say which exposes it writes.",
                    event="contract_producer_unclear_writer",
                    pointer=pointer,
                )
        return len(result.errors) == before

    def _validate_kafka_topics(self, contract: Dict[str, Any], result: ValidationResult) -> bool:
        """The Kafka topics a contract declares (``binding.properties.topic``): offline findings.

        A topic with no block still validates (an existing product keeps passing); labels that
        look like topic settings get a note, since nothing reads labels. The rules are
        :func:`fluid_build.iac.kafka_topics.topic_findings`, shared with the ``kafka`` plugin.
        """
        if not isinstance(contract.get("exposes"), list):
            return True
        # By name, not ``from ... import``: this module is a tier-0 leaf of the import graph.
        topics = importlib.import_module("fluid_build.iac.kafka_topics")
        errors, warnings, notes = topics.topic_findings(contract)
        for message in errors:
            result.add_error(
                message,
                event="contract_kafka_topic",
                pointer=message_pointer(message, contract),
            )
        for message in warnings:
            result.add_warning(
                message,
                event="contract_kafka_topic",
                pointer=message_pointer(message, contract),
            )
        for message in notes:
            result.add_note(
                message,
                event="contract_kafka_topic",
                pointer=message_pointer(message, contract),
            )
        return not errors

    @staticmethod
    def _read_grants(contract: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The ``accessPolicy.grants[]`` entries that name a principal and may read (a grant
        naming no permissions grants them all)."""
        policy = contract.get("accessPolicy")
        grants = policy.get("grants") if isinstance(policy, dict) else None
        if not isinstance(grants, list):
            return []
        return [
            g
            for g in grants
            if isinstance(g, dict)
            and isinstance(g.get("principal"), str)
            and (
                not isinstance(g.get("permissions"), list)
                or {"read", "select", "query"} & set(map(str, g["permissions"]))
            )
        ]

    @staticmethod
    def _is_kafka_topic_expose(expose: Any) -> bool:
        """The shape the policy compiler reports as unsupported: it routes on the platform first,
        so an aws binding that names the topic format, or a kafka binding with a file format, is
        granted (or not) by another branch."""
        binding = expose.get("binding") if isinstance(expose, dict) else None
        if not isinstance(binding, dict):
            return False
        platform = str(binding.get("platform") or "").strip().lower()
        return platform == "kafka" and binding.get("format") == "kafka_topic"

    def _warn_unenforced_topic_grants(
        self, contract: Dict[str, Any], result: ValidationResult
    ) -> None:
        """A read grant over a Kafka topic: nothing enforces it.

        A grant covers the exposes its ``resources`` name (every expose when it names none,
        read by :func:`~fluid_build.providers._access_grants.read_grant_scope`, as the IaC
        emitters read it), and no provider grants anything on a Kafka topic (``fluid
        policy-compile`` reports ``Unsupported platform/format: kafka/kafka_topic`` and writes
        no binding), so a grant covering a topic reads as declared while the broker decides who
        may read. A warning, so ``--strict`` fails: a grant that protects nothing must not pass
        as one. A grant scoped to other exposes does not touch the topic and gets none. A grant
        whose scope cannot be read may cover the topic, so it is warned about too, by name. The
        topic's access stays with the broker's own ACLs.

        A grant whose scope cannot be read at all (an empty list included) is bound to no
        expose by ``fluid policy compile``, on every platform, read grant or not, so it gets
        a warning of its own that names it, unless the topic's warning already does or every
        expose is a Kafka topic. On GCP and Databricks it stands beside the emitters' refusal,
        which covers only the exposes they place a grant on.
        """
        exposes = contract.get("exposes")
        policy = contract.get("accessPolicy")
        every = policy.get("grants") if isinstance(policy, dict) else None
        if not every or not isinstance(every, list) or not isinstance(exposes, list):
            return
        grants = self._read_grants(contract)
        # Imported where used, as ``streaming.rules`` does, so a validate that meets no grant
        # does not import ``fluid_build.providers``.
        from fluid_build.providers._access_grants import read_grant_scope

        scopes = [read_grant_scope(g.get("resources")) for g in grants]
        scoped = [(g["principal"], scope) for g, scope in zip(grants, scopes, strict=True)]
        named = set()  # the grants a topic warning names, by identity
        for i, expose in enumerate(exposes):
            if not self._is_kafka_topic_expose(expose):
                continue
            expose_id = expose.get("exposeId")
            readers = [who for who, scope in scoped if scope.covers(expose_id)]
            unclear = [(who, scope) for who, scope in scoped if scope.unevaluable]
            if readers:
                result.add_warning(
                    f"exposes[{i}]: accessPolicy grants read access ({readers[0]!r}"
                    f"{' and others' if len(readers) > 1 else ''}) over a Kafka topic, and "
                    "nothing applies it: fluid policy-compile has no Kafka binding, so the grant "
                    "reads as declared while the broker's own ACLs decide who may read. Manage "
                    "the topic's access in the broker, and scope the grant's resources to the "
                    "exposes forge-cli can apply it to (for example "
                    "$.exposes[?(@.exposeId=='<id>')]), or remove it.",
                    event="contract_topic_grant_not_enforced",
                    pointer=json_pointer(["accessPolicy", "grants"]),
                )
            elif unclear:
                who, scope = unclear[0]
                named.add(id(next(g for g, s in zip(grants, scopes, strict=True) if s.unevaluable)))
                result.add_warning(
                    f"exposes[{i}]: accessPolicy grants read access ({who!r}) scoped with "
                    f"{scope.unevaluable[0]!r}, which does not name an expose, so it may cover "
                    "this Kafka topic, where nothing applies it: fluid policy-compile has no "
                    "Kafka binding. Name each expose the grant is for by id in resources (for "
                    "example $.exposes[?(@.exposeId=='<id>')]), and manage the topic's access "
                    "in the broker.",
                    event="contract_topic_grant_not_enforced",
                    pointer=json_pointer(["accessPolicy", "grants"]),
                )

        if all(self._is_kafka_topic_expose(e) for e in exposes):
            return  # nothing grants on a Kafka topic; the topic warning names the grant
        for n, grant in enumerate(every):
            who = grant.get("principal") if isinstance(grant, dict) else None
            scope = read_grant_scope(grant.get("resources")) if isinstance(who, str) else None
            if scope is None or not scope.unevaluable or id(grant) in named:
                continue
            shown = (
                "an empty resources list"
                if grant.get("resources") == []
                else repr(scope.unevaluable[0])
            )
            result.add_warning(
                f"accessPolicy.grants[{n}] ({who!r}) is scoped with {shown}, which does not name "
                "an expose by id or $.exposes[*], so fluid policy compile binds it to no expose "
                "and nothing grants what it declares. Name each expose it is for in resources "
                "(for example $.exposes[?(@.exposeId=='<id>')]), use $.exposes[*] for every "
                "expose, or drop resources to grant it on every expose.",
                event="contract_grant_scope_unreadable",
                pointer=json_pointer(["accessPolicy", "grants", n]),
            )

    def _warn_unexecuted_dq_rules(self, contract: Dict[str, Any], result: ValidationResult) -> None:
        """A finding for each ``exposes[].contract.dq.rules[]`` entry the native quality engine
        reports as not executed whatever the data holds (``quality_engine.rule_not_executed``:
        a uniqueness key with a repeated, undeclared or non-identifier column, a column list on a
        one-column rule, a bound that is a column list on ``anomaly_detection`` or reads a column
        declared with a non-numeric type). By the rule's severity: a warning for ``error`` and
        ``critical`` (a rule that must block is never silently unenforced, and ``--strict`` fails
        on it), a note for ``warn`` and ``info`` (the author marked it non-blocking, so it does
        not stop ``fluid ship``, which validates with ``--strict``; the Databricks checks still
        refuse a rule they cannot lower, whatever its severity). A rule that runs and fails is a
        result of ``fluid test``, not of validate."""
        exposes = contract.get("exposes")
        if not isinstance(exposes, list):
            return
        # By name, not ``from ... import``: ``_error_catalog`` (a tier-0 leaf) reaches this module,
        # and the engine's own deferred build_runners edge would put one behind that leaf.
        engine = importlib.import_module("fluid_build.providers.quality_engine")
        expose_columns = engine.expose_columns
        version = contract.get("fluidVersion")
        # From 0.8.0 a rule that cannot be checked stops no run: a note, never a warning.
        of_0_8 = engine.reads_as_0_8(version)

        for i, expose in enumerate(exposes):
            spec = expose.get("contract") if isinstance(expose, dict) else None
            dq = spec.get("dq") if isinstance(spec, dict) else None
            rules = dq.get("rules") if isinstance(dq, dict) else None
            if not isinstance(rules, list):
                continue
            columns = expose_columns(expose)
            for j, rule in enumerate(rules):
                found = None
                judged = rule
                if not of_0_8:
                    found = _not_executed_reason(engine, expose, rule, columns)
                elif _monitored_window(engine, expose, rule):
                    judged = {k: v for k, v in rule.items() if k not in ("window", "freshness")}
                if found is None:
                    skipped = engine.rule_not_checked(judged, columns, version)
                    if skipped is not None:
                        # A note whatever the severity: the rule stops no run.
                        result.add_note(
                            f"exposes[{i}].contract.dq.rules[{j}]: rule {rule.get('id')!r} "
                            f"{skipped[0]}, so fluid test reports it as not checked. {skipped[1]}.",
                            event="contract_dq_rule_not_checked",
                            pointer=json_pointer(["exposes", i, "contract", "dq", "rules", j]),
                        )
                    continue
                reason, fix = found
                severity = rule.get("severity")
                # A severity that is not text is a schema error, reported by the schema check.
                blocks = isinstance(severity, str) and is_error(severity)
                finding = result.add_warning if blocks else result.add_note
                finding(
                    f"exposes[{i}].contract.dq.rules[{j}]: rule {rule.get('id')!r} {reason}, "
                    f"so fluid test reports it as not executed and nothing is checked. {fix}.",
                    event="contract_dq_rule_not_executed",
                    pointer=json_pointer(["exposes", i, "contract", "dq", "rules", j]),
                )

    def _validate_with_jsonschema(
        self,
        contract: Dict[str, Any],
        schema: Dict[str, Any],
        result: ValidationResult,
        locate: Optional[Callable[..., Optional[str]]] = None,
        *,
        as_written: bool = False,
    ) -> bool:
        """Validate using JSON Schema library.

        The errors of a tool part at its old place are left to
        :meth:`check_whole_contract`, unless ``as_written``: the schema's own verdict."""
        try:
            # Create validator
            # Honour the schema's declared $schema. The FLUID schemas say
            # 2020-12; validating them with Draft 7 worked only because none
            # has yet used a 2020-12-only keyword. The first one to do so
            # would have been accepted without error.
            validator = schema_validator(schema)

            # Validate and collect errors
            found = (
                validator.iter_errors(contract)
                if as_written
                else _tool_parts.schema_errors(validator, contract)
            )
            errors = sorted(found, key=lambda e: e.path)

            for error in errors:
                if not as_written and _asks_for_required_extensions(error, contract):
                    _add_required_extension_errors(contract, result)
                    continue
                said = None if as_written else _flink_sql_said(error, contract)
                result.add_error(
                    f"{_error_path(error, locate)}: {said or format_schema_error(error)}",
                    event=schema_error_event(error),
                    pointer=schema_error_pointer(error),
                )

            return len(errors) == 0

        except Exception as e:
            result.add_error(
                f"JSON Schema validation error: {str(e)}", event="validation_error", pointer=""
            )
            return False

    def _validate_basic(
        self, contract: Dict[str, Any], schema_version: SchemaVersion, result: ValidationResult
    ) -> bool:
        """Minimal required-field check.

        Only reached when the ``jsonschema`` library is unavailable;
        ``jsonschema`` is a hard dependency, so this is a defensive
        fallback rather than a supported code path.
        """
        result.add_warning(
            f"Using basic validation for v{schema_version}",
            event="optional_dependency_missing",
            pointer="",
        )

        required_fields = [
            "fluidVersion",
            "kind",
            "id",
            "name",
            "domain",
            "metadata",
            "exposes",
        ]
        for field in required_fields:
            if field not in contract:
                result.add_error(
                    f"Missing required field: {field}", event="contract_schema_required", pointer=""
                )

        return len(result.errors) == 0

    def list_available_versions(self, include_remote: bool = False) -> List[str]:
        """List all available schema versions."""
        versions = set(self.BUNDLED_VERSIONS)
        versions.update(self.cache.list_cached_versions())

        if include_remote:
            # In a real implementation, this would query the GitHub API
            # for available schema versions
            pass

        return sorted(versions, key=lambda v: SchemaVersion.parse(v))

    def clear_cache(self) -> int:
        """Clear schema cache."""
        return self.cache.clear_cache()


# Convenience functions for CLI usage
def create_schema_manager(
    cache_dir: Optional[Path] = None, logger: Optional[logging.Logger] = None
) -> FluidSchemaManager:
    """Create a schema manager instance."""
    return FluidSchemaManager(cache_dir=cache_dir, logger=logger)


# Backward-compatible alias for older call sites.
SchemaManager = FluidSchemaManager


def validate_contract_file(
    file_path: str,
    schema_version: Optional[str] = None,
    offline_only: bool = False,
    logger: Optional[logging.Logger] = None,
) -> ValidationResult:
    """
    Validate a FLUID contract file. Warnings never make the result invalid.

    Args:
        file_path: Path to contract file
        schema_version: Specific version to validate against
        offline_only: Only use local schemas
        logger: Logger instance

    Returns:
        ValidationResult
    """
    try:
        # Load contract
        with open(file_path, encoding="utf-8") as f:
            if file_path.endswith(".yaml") or file_path.endswith(".yml"):
                contract = yaml.safe_load(f)
            else:
                contract = json.load(f)

        # Validate
        manager = create_schema_manager(logger=logger)
        return manager.validate_contract(
            contract, schema_version=schema_version, offline_only=offline_only
        )

    except FileNotFoundError:
        result = ValidationResult(is_valid=False)
        result.add_error(
            f"Contract file not found: {file_path}", event="contract_file_not_found", pointer=""
        )
        return result
    except (yaml.YAMLError, json.JSONDecodeError) as e:
        result = ValidationResult(is_valid=False)
        result.add_error(
            f"Invalid contract file format: {e}", event="contract_load_failed", pointer=""
        )
        return result
    except Exception as e:
        result = ValidationResult(is_valid=False)
        result.add_error(
            f"Error reading contract file: {e}", event="contract_load_failed", pointer=""
        )
        return result
