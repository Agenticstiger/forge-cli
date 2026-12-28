# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""GCP IaC plugin — FLUID contract → BigQuery / GCS / Pub-Sub / IAM ``.tf.json``.

Walks ``exposes[]`` and translates each ``binding.format`` into the
matching ``hashicorp/google`` resource; the contract's **access grants**
become BigQuery dataset access entries and Cloud Storage IAM members. A
pure function of the contract; no credentials, no network.

Access grants are read through :mod:`fluid_build.iac.access`, which prefers
the schema-valid ``accessPolicy`` surface and still accepts the deprecated
``metadata.policies`` for back-compat — see that module for why.

**A grant's ``resources`` say which exposes it is for** (``$.exposes[*]``, or
``$.exposes[?(@.exposeId=='<id>')]`` for one; none means every expose). A grant is
written for the exposes it covers, and one that cannot be placed on the exposes it names
is refused (:func:`refuse_unmapped_grant_scopes`, :func:`refuse_shared_bucket_grants`). A
BigQuery dataset member reaches every table of its dataset, so a grant that names only
some of the exposes that share a dataset is written as table members on those tables
(:func:`_split_dataset_grants`).

**Packaging modes (RFC-packaging-modes.md file 4).** ``resolve_packaging``
decides per container kind whether this contract owns the container:

* ``LEGACY`` (no ``packaging`` block) — today's exact emit, byte-for-byte.
* ``OWNED`` — the container is a managed resource, same as LEGACY.
* ``REFERENCED`` — the container becomes a ``data`` source and the grants
  move **down one level**, because a tenant must not widen a platform-owned
  pool: a shared dataset drops its dataset-level ``access[]`` block (which
  is authoritative — it would rewrite the pool's whole ACL) in favour of
  per-table ``google_bigquery_table_iam_member``, and a shared bucket's IAM
  members gain an object-prefix condition so the grant covers only this
  product's ``location.path``. A shared bucket also carries no
  ``force_destroy`` — it is not ours to destroy.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..._gcp_project import TOFU_PROJECT_ENV
from ...attribution.keys import tags_for
from ...util.column_type import param_number
from .. import column_types
from ..access import (
    GROUP,
    AccessGrant,
    expose_id_of,
    grants_covering,
    grants_from_legacy_policies,
    normalize_access_grants,
    role_grants,
    uncovered_exposes,
)
from ..base import UnsupportedBindingError
from ..column_access import restrictions_for
from ..credentials import GCP_ENV_PREFIXES
from ..governance_notes import refuse_row_level_policy
from ..importer import ImportBlock
from ..module import _escape_tofu_literals
from ..naming import TofuExpr, safe_ident, tofu_ref
from ..packaging import (
    ContainerDecision,
    PackagingError,
    PackagingResolution,
    resolve_packaging,
)
from ..principals import gcp_grants, grant_key, maps_to_nobody, principal_map
from ..provider_match import is_cloud, names_another_platform
from ..published_texts import published_texts, refuse_labels
from ..row_access import row_filters_for
from ..same_objects import SameObjects
from ..shared_addresses import refuse_shared_addresses
from ..table_layout import KnownLayout, ReplacedLayout
from ..versions import required_providers
from . import gcp_addresses, gcp_columns, gcp_layout_trigger
from . import gcp_governance as _gov
from .gcp_addresses import BigQueryNames

# FLUID column type → BigQuery type, keyed on the lower-cased base name
# (``varchar(255)`` is ``varchar``). Every entry is a type a BigQuery table schema
# takes; ``_bq_outcome`` classifies the rest. A ``decimal(p,s)`` is a NUMERIC(P,S), or a
# BIGNUMERIC(P,S) when a NUMERIC cannot hold its range (:func:`_bq_decimal`); a bare
# ``number`` or ``decimal`` is a bare NUMERIC. This table is also the dbt engine's for
# BigQuery (``util/type_table.py`` reads :func:`_bq_sql_type`), so a dbt model and
# the table it builds into agree.
_BQ_TYPES = column_types.expand(
    {
        "STRING": "string, str, text, varchar, varchar2, nvarchar, char, nchar, character, clob, "
        "uuid, uniqueidentifier, guid, enum",
        "INT64": "integer, int, int2, int4, int8, int16, int32, int64, tinyint, smallint, "
        "mediumint, bigint, long, longint, serial, bigserial, year",
        "FLOAT64": "float, float4, float8, float32, float64, double, real",
        "NUMERIC": "numeric, decimal, dec, number, money",
        "BIGNUMERIC": "bignumeric",
        "BOOL": "boolean, bool, bit",
        "TIMESTAMP": "timestamp, timestamptz, timestamp_tz, timestamp_ltz",
        "DATETIME": "datetime, datetime2, smalldatetime, timestamp_ntz, timestampntz",
        "DATE": "date",
        "TIME": "time",
        "INTERVAL": "interval",
        "BYTES": "bytes, binary, varbinary, blob, bytea, raw, hll",
        "JSON": "json, jsonb, variant, super",
        "GEOGRAPHY": "geography, geometry, geom, point",
    }
)

#: What BigQuery's parameterised decimals hold (its "Parameterized data types"):
#: NUMERIC(P,S) takes 0 <= S <= 9 and max(1, S) <= P <= S + 29, BIGNUMERIC(P,S) takes
#: 0 <= S <= 38 and max(1, S) <= P <= S + 38. A bare NUMERIC is NUMERIC(38,9).
_BQ_NUMERIC_INTEGER_DIGITS = 29
_BQ_NUMERIC_SCALE = 9
_BQ_BIGNUMERIC_INTEGER_DIGITS = 38
_BQ_BIGNUMERIC_SCALE = 38
_BQ_DECIMAL_FAMILY = frozenset({"decimal", "numeric", "dec", "number"})
_BQ_DECIMAL_ARGS_RE = re.compile(r"\((\d+)(?:,(\d+))?\)", re.ASCII)

#: Types whose BigQuery type holds a different thing. ``GEOMETRY`` is planar and
#: ``GEOGRAPHY`` is a sphere, so the same coordinates mean other shapes and distances.
_BQ_LOSSY = {
    "geometry": "which is planar, and BigQuery has only the spherical GEOGRAPHY",
    "geom": "which is planar, and BigQuery has only the spherical GEOGRAPHY",
}

# FLUID permission → BigQuery dataset access role. BigQuery dataset
# ``access`` entries take the legacy ACL roles (READER/WRITER/OWNER).
_BQ_PERMISSION_ROLES = {
    "read": "READER",
    "select": "READER",
    "query": "READER",
    "write": "WRITER",
    "insert": "WRITER",
    "update": "WRITER",
    "delete": "WRITER",
    "admin": "OWNER",
    "owner": "OWNER",
}
_GCS_PERMISSION_ROLES = {
    "read": "roles/storage.objectViewer",
    "view": "roles/storage.objectViewer",
    "list": "roles/storage.objectViewer",
    "write": "roles/storage.objectCreator",
    "create": "roles/storage.objectCreator",
    "delete": "roles/storage.objectAdmin",
    "admin": "roles/storage.admin",
    "owner": "roles/storage.admin",
}
# FLUID permission → BigQuery *table-level* IAM role. Unlike the dataset
# ``access`` block (legacy ACL roles), table IAM takes standard IAM roles.
_BQ_TABLE_IAM_ROLES = {
    "read": "roles/bigquery.dataViewer",
    "select": "roles/bigquery.dataViewer",
    "query": "roles/bigquery.dataViewer",
    "write": "roles/bigquery.dataEditor",
    "insert": "roles/bigquery.dataEditor",
    "update": "roles/bigquery.dataEditor",
    "delete": "roles/bigquery.dataEditor",
    "admin": "roles/bigquery.dataOwner",
    "owner": "roles/bigquery.dataOwner",
}


# Multi-word SQL spellings the contract schema's type pattern accepts. Neither
# table below keys them, so they were upper-cased into "DOUBLE PRECISION".
_BQ_MULTIWORD_TYPES = {
    "double precision": "FLOAT64",
    "timestamp with time zone": "TIMESTAMP",
    "timestamp without time zone": "TIMESTAMP",
}


def _bq_outcome(raw: Any) -> column_types.TypeOutcome:
    """What ``raw`` becomes in a BigQuery table schema: exact, lossy or refused.

    A structured type is judged here only when the column declares nothing more; one
    that declares its fields, element, or key and value is :func:`_bq_nested_column`'s.
    """
    base, rest = column_types.split_type(raw)
    if base in column_types.STRUCTURED:
        return column_types.refused(
            "which BigQuery holds only with its element or field types, and none is declared "
            "(fields, element, or key and value need contract 0.7.7 or later)",
            column_types.NESTED_FIX_DECLARE,
        )
    # An enum's parameters are its levels, which may hold any character;
    # BigQuery stores the column as STRING and never reads them.
    if base != "enum" and not rest.isascii():
        return column_types.refused(
            f"whose parameters ({rest}) are not ASCII", "Declare the type with ASCII digits."
        )
    if base == "bit" and rest not in ("", "(1)"):
        return column_types.refused(
            "which is a bit string, and BigQuery has none",
            "Declare bytes or an integer type.",
        )
    hit = _BQ_TYPES.get(base) or _BQ_MULTIWORD_TYPES.get(base)
    if hit is None:
        return column_types.refused(
            "which the BigQuery emitter does not map",
            "Declare a FLUID column type such as string, integer, bigint, numeric, double, "
            "boolean, date, timestamp or json.",
        )
    if (base in _BQ_DECIMAL_FAMILY or base == "bignumeric") and rest not in ("", "()"):
        # A precision and an optional scale in digits, and nothing else: the dbt engine
        # writes a decimal's arguments into SQL (util/type_table.py reads this rule).
        match = _BQ_DECIMAL_ARGS_RE.fullmatch(rest)
        if match is None:
            return column_types.refused(
                "whose arguments are not a precision and an optional scale in digits",
                "Declare decimal(p) or decimal(p,s) in digits, for example decimal(18,4).",
            )
        decimal = _bq_decimal(raw)
        if decimal is not None:
            return column_types.exact(decimal[0])
        precision = param_number(match.group(1))
        scale = param_number(match.group(2) or "0")
        if precision < max(1, scale):
            return column_types.refused(
                "whose precision and scale are not a decimal's",
                "Declare decimal(p,s) with p of at least 1 and s no larger than p.",
            )
        return column_types.lossy(
            "BIGNUMERIC",
            f"whose range a BigQuery BIGNUMERIC ({_BQ_BIGNUMERIC_INTEGER_DIGITS} integer and "
            f"{_BQ_BIGNUMERIC_SCALE} fractional digits) cannot hold",
            "Declare a decimal within that range, or string if the values need more.",
        )
    if base in _BQ_LOSSY:
        return column_types.lossy(
            hit, _BQ_LOSSY[base], "Declare geography if the coordinates are on the sphere."
        )
    return column_types.exact(hit)


def _bq_decimal(raw: Any) -> Optional[Tuple[str, int, Optional[int]]]:
    """``(type, precision, scale)`` of a decimal BigQuery holds as declared: a NUMERIC(P,S)
    when its range fits one, else a BIGNUMERIC(P,S). ``None`` for a bare decimal, for a
    range no BigQuery decimal holds, and for any other type. ``scale`` is ``None`` when
    the declaration names none, and BigQuery's scale is then 0."""
    base, rest = column_types.split_type(raw)
    if not (base in _BQ_DECIMAL_FAMILY or base == "bignumeric") or not rest:
        return None
    match = _BQ_DECIMAL_ARGS_RE.fullmatch(rest)
    if match is None:
        return None
    precision = param_number(match.group(1))
    scale = None if match.group(2) is None else param_number(match.group(2))
    digits = scale or 0
    if precision < max(1, digits):
        return None
    if (
        base != "bignumeric"
        and digits <= _BQ_NUMERIC_SCALE
        and precision <= digits + _BQ_NUMERIC_INTEGER_DIGITS
    ):
        return "NUMERIC", precision, scale
    if digits <= _BQ_BIGNUMERIC_SCALE and precision <= digits + _BQ_BIGNUMERIC_INTEGER_DIGITS:
        return "BIGNUMERIC", precision, scale
    return None


def _bq_parameters(raw: Any) -> Dict[str, str]:
    """The schema field's ``precision`` and ``scale`` for a decimal BigQuery holds as
    declared, as the strings the API returns (int64 in Google's JSON). A scale of 0 is
    left out, as the API leaves it out when it reads the table back."""
    decimal = _bq_decimal(raw)
    if decimal is None:
        return {}
    _kind, precision, scale = decimal
    return {"precision": str(precision), **({"scale": str(scale)} if scale else {})}


def _bq_sql_type(raw: Any) -> Optional[str]:
    """The GoogleSQL spelling of the type ``raw`` is written as (``int64``,
    ``numeric(18,4)``), for the dbt engine's model contracts and casts; ``None`` for a
    type this emitter refuses, which the dbt engine types itself."""
    outcome = _bq_outcome(raw)
    if outcome.target is None:
        return None
    decimal = _bq_decimal(raw)
    if decimal is None:
        return outcome.target.lower()
    kind, precision, scale = decimal
    return f"{kind.lower()}({precision}{'' if scale is None else f',{scale}'})"


def _bq_type(raw: Any) -> str:
    """The BigQuery type ``raw`` is written as. Total, for ``fluid verify``, ``fluid diff``
    and the Dataform engine: a refused type reads as its upper-cased name here, and is
    refused where the module is emitted (:func:`_refuse_bq_column_types`)."""
    outcome = _bq_outcome(raw)
    if outcome.target is not None:
        return outcome.target
    return str(raw).upper() if raw else "STRING"


#: BigQuery nests RECORD columns at most this deep ("A schema cannot contain more than
#: 15 levels of nested RECORD types": BigQuery's "Specify nested and repeated columns").
_BQ_MAX_RECORD_DEPTH = 15


class _Unholdable(ValueError):
    """A declared nested type BigQuery has no form for; the message names where."""

    def __init__(self, why: str, fix: str) -> None:
        super().__init__(why)
        self.fix = fix


def _bq_mode(required: Any) -> str:
    return "REQUIRED" if required else "NULLABLE"


def _bq_text(value: Any) -> Any:
    """A column's ``name`` or ``description`` as schema text: a string (or ``None``).

    The schema can be a raw expression (:func:`_bq_schema_with_policy_tags`), in
    which every contract string and mapping key is escaped. A contract that skipped
    validation could write a mapping here; as a string it is escaped like any other text.
    """
    return value if value is None or isinstance(value, str) else str(value)


def _bq_nested_column(
    column: Mapping[str, Any],
) -> Optional[Tuple[Optional[Dict[str, Any]], column_types.TypeOutcome]]:
    """``(field, outcome)`` for a column that declares its nested types, else ``None``.

    The shape is read by the parser the Glue emitter reads it with
    (``streaming.types.parse_type``), so a nested declaration is accepted or refused
    alike on both clouds. Each leaf is typed by :func:`_bq_outcome`, the table the
    top-level columns use, so a nested ``datetime`` is a DATETIME as a top-level one
    is. An array is a REPEATED field of its element's type, a struct a RECORD with its
    ``fields``, and a map a REPEATED RECORD of a ``key`` and a ``value``: how BigQuery's
    Avro load holds an Avro map, and how Apache Beam's ``BigQueryUtils`` and
    kafka-connect-bigquery hold one. ``field`` is ``None`` when the outcome is refused.

    What BigQuery holds differently is lossy, so ``fluid validate`` warns and
    ``--strict`` fails until the contract declares what BigQuery holds: a NULL array
    is stored as an empty one, an array holds no NULL element (BigQuery's "Data types"
    page, ARRAY), and a map held as records does not keep its keys unique.
    """
    if column_types.split_type(column.get("type"))[0] not in column_types.STRUCTURED:
        return None
    if not {"fields", "element", "key", "value"} & column.keys():
        return None
    from fluid_build.streaming.types import parse_type

    path = str(column.get("name"))
    walk = _NestedFields()
    try:
        field = walk.field(
            _bq_text(column.get("name")), column, parse_type(column, path=path), path, 0
        )
    except _Unholdable as exc:
        return None, column_types.refused(
            f"whose nested types BigQuery cannot hold ({exc})", exc.fix
        )
    except ValueError as exc:
        return None, column_types.refused(
            f"whose nested types BigQuery cannot hold ({exc})", column_types.NESTED_FIX
        )
    target = f"REPEATED {field['type']}" if field["mode"] == "REPEATED" else field["type"]
    if not walk.losses:
        return field, column_types.exact(target)
    return field, column_types.lossy(
        target,
        "where " + "; and ".join(why for why, _fix in walk.losses),
        " ".join(dict.fromkeys(fix for _why, fix in walk.losses)),
    )


class _NestedFields:
    """The BigQuery fields of one nested column, part by part.

    ``losses`` collects a ``(why, fix)`` for each part BigQuery holds differently, and
    a part it cannot hold raises :class:`_Unholdable`. ``path`` names a part as the
    shared parser does (``items.element.sku``); ``depth`` counts the RECORDs around it.
    """

    def __init__(self) -> None:
        self.losses: List[Tuple[str, str]] = []

    def field(
        self, name: Any, spec: Mapping[str, Any], shape: Any, path: str, depth: int
    ) -> Dict[str, Any]:
        """The field ``name`` for ``spec``, whose parsed shape is ``shape``."""
        if shape.kind == "array":
            return self._array(name, spec, shape, path, depth)
        if shape.kind in ("struct", "map"):
            return self._record(name, spec, shape, path, depth)
        return self._leaf(name, spec, shape, path)

    def _array(
        self, name: Any, spec: Mapping[str, Any], shape: Any, path: str, depth: int
    ) -> Dict[str, Any]:
        """A REPEATED field of the element's type. BigQuery has no array of arrays."""
        element = shape.element
        if element.kind in ("array", "map"):
            held = "an array" if element.kind == "array" else "a map, held as an array of records"
            raise _Unholdable(
                f"{path}.element is {held}, and a BigQuery array cannot hold an array",
                "Declare the element as a struct with one array field, or declare json.",
            )
        self._may_be_null(shape, path)
        if not element.required:
            self.losses.append(
                (
                    f"an element of {path} may be NULL, which BigQuery cannot hold in an array",
                    f"Set required: true on {path}.element if no element is NULL.",
                )
            )
        field = self.field(name, spec["element"], element, f"{path}.element", depth)
        return {**field, "mode": "REPEATED", "description": _bq_text(spec.get("description", ""))}

    def _record(
        self, name: Any, spec: Mapping[str, Any], shape: Any, path: str, depth: int
    ) -> Dict[str, Any]:
        """A RECORD of a struct's fields, or a REPEATED one of a map's key and value."""
        if depth + 1 > _BQ_MAX_RECORD_DEPTH:
            raise _Unholdable(
                f"{path} is a RECORD {depth + 1} levels deep, and BigQuery nests at most "
                f"{_BQ_MAX_RECORD_DEPTH}",
                f"Nest at most {_BQ_MAX_RECORD_DEPTH} levels of struct, or declare json.",
            )
        if shape.kind == "struct":
            parts = [
                (part, sub, sub_shape)
                for sub, (part, sub_shape) in zip(spec["fields"], shape.fields, strict=True)
            ]
            mode = _bq_mode(shape.required)
        else:
            self.losses.append(
                (
                    f"{path} is a map, held as an array of key and value records whose keys "
                    "BigQuery does not keep unique",
                    f"Declare {path} as an array of structs with key and value fields to hold "
                    "it so on purpose.",
                )
            )
            self._may_be_null(shape, path)
            parts = [("key", spec["key"], shape.key), ("value", spec["value"], shape.value)]
            mode = "REPEATED"
        return {
            "name": name,
            "type": "RECORD",
            "mode": mode,
            "description": _bq_text(spec.get("description", "")),
            "fields": [
                self.field(part, sub, sub_shape, f"{path}.{part}", depth + 1)
                for part, sub, sub_shape in parts
            ],
        }

    def _leaf(self, name: Any, spec: Mapping[str, Any], shape: Any, path: str) -> Dict[str, Any]:
        """A scalar field, typed as a top-level column of its type is."""
        declared = spec.get("type")
        outcome = _bq_outcome(declared)
        if outcome.status == column_types.REFUSED:
            raise _Unholdable(f"{path} is declared {declared!r}, {outcome.why}", outcome.fix)
        if outcome.status == column_types.LOSSY:
            self.losses.append((f"{path} is declared {declared!r}, {outcome.why}", outcome.fix))
        return {
            "name": name,
            "type": outcome.target,
            "mode": _bq_mode(shape.required),
            "description": _bq_text(spec.get("description", "")),
            **_bq_parameters(declared),
        }

    def _may_be_null(self, shape: Any, path: str) -> None:
        """A REPEATED field that may be NULL: BigQuery stores a NULL array as an empty one."""
        if not shape.required:
            self.losses.append(
                (
                    f"{path} may be NULL, which BigQuery stores as an empty array",
                    f"Set required: true on {path} if it is never NULL.",
                )
            )


def _bq_column_outcome(column: Mapping[str, Any]) -> Optional[column_types.TypeOutcome]:
    """The outcome of a column that declares its nested types; ``None`` for any other,
    which :func:`_bq_outcome` judges by its type name."""
    nested = _bq_nested_column(column)
    return None if nested is None else nested[1]


def _bq_field(column: Mapping[str, Any]) -> Dict[str, Any]:
    """One column's BigQuery schema field, nested when it declares its nested types.

    Total, for ``fluid verify`` and the governance checks: a column the emitter refuses
    reads as its flat type here, and is refused where the module is emitted.
    """
    nested = _bq_nested_column(column)
    if nested is not None and nested[0] is not None:
        return nested[0]
    return {
        "name": _bq_text(column.get("name")),
        "type": _bq_type(column.get("type")),
        "mode": _bq_mode(column.get("required")),
        "description": _bq_text(column.get("description", "")),
        **_bq_parameters(column.get("type")),
    }


def _bq_column_type_findings(
    expose: str, schema: Iterable[Any]
) -> Tuple[Optional[UnsupportedBindingError], List[str]]:
    return column_types.column_type_findings(
        expose, schema, _bq_outcome, "BigQuery", column_outcome=_bq_column_outcome
    )


def _refuse_bq_column_types(expose: str, schema: Iterable[Any]) -> None:
    """Raise for a column BigQuery cannot hold, which it would reject at apply, after
    the dataset was created, or (an array) take without its element type."""
    refusal, _lossy = _bq_column_type_findings(expose, schema)
    if refusal is not None:
        raise refusal


def bigquery_tables(contract: Mapping[str, Any]) -> Iterator[Tuple[str, List[Any]]]:
    """``(expose id, columns)`` for each BigQuery table :func:`_emit_bigquery` writes (a
    view carries no schema): the tables :func:`validate_bigquery_column_types` and
    ``fluid doctor --contract`` judge."""
    for exposure in column_types.exposes_of(contract):
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if not isinstance(binding, Mapping) or not _gov.gcp_owned(binding):
            continue
        if resolve_gcp_target(binding) == BIGQUERY_TABLE:
            yield _expose_id(exposure) or "?", column_types.schema_of(exposure)


def bigquery_column_outcome(column: Mapping[str, Any]) -> column_types.TypeOutcome:
    """What one column becomes in a BigQuery table schema: exact, lossy or refused."""
    return column_types.outcome_of(column, _bq_outcome, _bq_column_outcome)


def validate_bigquery_column_types(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """``(errors, warnings)`` for the column types of the contract's BigQuery tables:
    the refusal :func:`_emit_bigquery` raises, and a warning for each type it writes as
    a different one. A view carries no schema. ``fluid validate`` runs this, so
    ``generate iac`` finds nothing new."""
    errors: List[str] = []
    warnings: List[str] = []
    for expose, schema in bigquery_tables(contract):
        refusal, lossy = _bq_column_type_findings(expose, schema)
        if refusal is not None:
            errors.append(f"{refusal} {' '.join(refusal.remediation)}".strip())
        warnings.extend(lossy)
    return errors, warnings


def _bq_fields(schema: List[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """FLUID contract schema → BigQuery schema fields."""
    return [_bq_field(col) for col in schema or []]


def _bq_schema(schema: List[Mapping[str, Any]]) -> str:
    """FLUID contract schema → BigQuery schema JSON string."""
    return json.dumps(_bq_fields(schema), sort_keys=True)


def _literal(value: Any) -> Any:
    """``value`` with OpenTofu interpolation neutralised, as the renderer does it."""
    if isinstance(value, str):
        return value.replace("${", "$${").replace("%{", "%%{")
    return value


def _bq_schema_with_policy_tags(
    schema: List[Mapping[str, Any]], tags: Mapping[str, Any]
) -> TofuExpr:
    """The schema JSON with each restricted column's ``policyTags`` (dbt's ``policy_tags``).

    The tag's name is only known at apply, so it is an interpolation inside the
    JSON string, and the string must reach OpenTofu unescaped. Every string that
    came from the contract is escaped here instead, by the renderer's own escape, so
    a column description still cannot inject one, nor can a nested field's.
    """
    fields = []
    for field in _bq_fields(schema):
        escaped = _escape_tofu_literals(field)
        tag = tags.get(field.get("name") or "")
        if tag is not None:
            escaped["policyTags"] = {"names": [str(tag)]}
        fields.append(escaped)
    return TofuExpr(json.dumps(fields, sort_keys=True))


def _bq_access_entries(grants: Sequence[AccessGrant]) -> List[Dict[str, str]]:
    """Normalized grants → a ``google_bigquery_dataset`` ``access`` block.

    No longer emitted: that block is AUTHORITATIVE for the dataset's whole ACL, so
    the grants are ``google_bigquery_dataset_iam_member`` resources now
    (:func:`_emit_dataset_iam`). Kept, with its field choice, for callers outside
    the emitter.

    The BigQuery field is chosen from the grant's **declared** principal
    type rather than guessed from the string. The previous heuristic
    (``"@" in principal`` → user, else group) mis-filed every group as
    ``user_by_email``, since group addresses contain ``@`` too.

    Service accounts use ``user_by_email`` — BigQuery's own convention for
    SA identities, and what makes a cross-project grant to
    ``consumer@other-project.iam.gserviceaccount.com`` work.
    """
    entries = []
    for role, grant in role_grants(grants, _BQ_PERMISSION_ROLES):
        field = "group_by_email" if grant.principal_type == GROUP else "user_by_email"
        entries.append({"role": role, field: grant.principal})
    return sorted(entries, key=lambda e: json.dumps(e, sort_keys=True))


def _gcs_member(grant: AccessGrant) -> str:
    """Format a normalized grant as a Cloud Storage IAM member string.

    The type is declared by ``accessPolicy`` (or inferred once, centrally,
    for the deprecated surface) — see :mod:`fluid_build.iac.access`.
    """
    return f"{grant.principal_type}:{grant.principal}"


@dataclass(frozen=True)
class _Placement:
    """One exposure's resolved container ownership (see the module docstring)."""

    dataset_referenced: bool
    bucket_referenced: bool
    pool: Optional[str]


#: Every container LEGACY — today's emit path.
_LEGACY_PLACEMENT = _Placement(dataset_referenced=False, bucket_referenced=False, pool=None)


def _expose_id(exposure: Mapping[str, Any]) -> Optional[str]:
    """The exposure's id, for the resolver's per-exposure override lookup."""
    candidate = exposure.get("exposeId") or exposure.get("id")
    return candidate if isinstance(candidate, str) and candidate else None


def _placement(resolution: PackagingResolution, exposure: Mapping[str, Any]) -> _Placement:
    """Resolve one exposure's placement from the packaging chokepoint."""
    if resolution.is_legacy:
        return _LEGACY_PLACEMENT
    expose_id = _expose_id(exposure)
    pool_exposure = resolution.exposure_for(expose_id) if expose_id else None
    return _Placement(
        dataset_referenced=(
            resolution.decision_for("dataset", expose_id) is ContainerDecision.REFERENCED
        ),
        bucket_referenced=(
            resolution.decision_for("bucket", expose_id) is ContainerDecision.REFERENCED
        ),
        pool=(pool_exposure.pool if pool_exposure is not None else resolution.pool),
    )


def _label_value(value: Any) -> str:
    """Coerce a string into a valid GCP label value.

    GCP label values allow lowercase letters, digits, ``-`` and ``_``, max 63
    characters. Only ever applied to the emitter-controlled pool id.
    """
    cleaned = "".join(c if (c.isalnum() or c in "-_") else "-" for c in str(value).lower())
    return cleaned[:63]


def _labels_for(base: Mapping[str, str], placement: _Placement) -> Dict[str, str]:
    """Contract labels plus ``fluid_pool`` when a packaging pool is in scope.

    Absent a ``packaging`` block there is no pool, so every existing
    contract's labels are unchanged.
    """
    labels = dict(base)
    if placement.pool:
        labels["fluid_pool"] = _label_value(placement.pool)
    return labels


def _cel_string(value: Any) -> str:
    """Escape ``value`` for embedding inside a double-quoted CEL string literal.

    SECURITY: the IAM condition below is a CEL *expression*, so contract
    content interpolated into it must not be able to close the string literal
    and append its own terms. An unescaped ``"`` in a ``path`` would turn
    ``startsWith("…/x")`` into ``startsWith("…/x") || true || ("")`` —
    widening a deliberately-narrow grant to every object in the pool, which
    is the exact opposite of what the condition exists to do. Backslash first
    (so an escaped quote is not double-escaped), then the quote; control
    characters are dropped rather than escaped since no legitimate GCS object
    prefix contains them.
    """
    return _without_controls(str(value).replace("\\", "\\\\").replace('"', '\\"'))


def _without_controls(text: str) -> str:
    """``text`` without its control characters, which no object prefix holds."""
    return "".join(ch for ch in text if ch >= " " and ch != "\x7f")


def _has_control_characters(path: Any) -> bool:
    """Whether ``path`` holds a character :func:`_without_controls` drops, so the condition
    would be written for a path other than the one the contract names."""
    text = str(path or "")
    return _without_controls(text) != text


def _path_prefix(path: Any) -> str:
    """The object prefix a binding's ``path`` is: the text :func:`_object_prefix_condition`
    limits a shared pool's bucket member to (empty when there is no usable path). The
    condition holds the path without its control characters, so a path of nothing else is
    empty here, as it is a path with no prefix to scope to."""
    return _without_controls(str(path or "")).strip().lstrip("/")


def _path_region(path: str) -> Tuple[Tuple[str, str], ...]:
    """The objects a :func:`_path_prefix` value stands for, which are also the ones
    :func:`_object_prefix_condition` holds for: ``("prefix", p)`` is every object whose name
    starts with ``p`` and ``("exact", p)`` is the one object ``p``. A path that ends with ``/``
    is a folder, any other path is the object of that name and the folder ``<path>/``."""
    if path.endswith("/"):
        return (("prefix", path),)
    return (("exact", path), ("prefix", path + "/"))


def _paths_overlap(first: str, second: str) -> bool:
    """Whether some object is in the :func:`_path_region` of both paths. The condition of one
    path then holds for objects of the other, whichever of the two a grant names."""
    for kind_a, a in _path_region(first):
        for kind_b, b in _path_region(second):
            if kind_a == "exact" and kind_b == "exact":
                hit = a == b
            elif kind_a == "exact":
                hit = a.startswith(b)
            elif kind_b == "exact":
                hit = b.startswith(a)
            else:
                hit = a.startswith(b) or b.startswith(a)
            if hit:
                return True
    return False


def _object_prefix_condition(bucket: str, path: Any) -> Optional[Dict[str, str]]:
    """An IAM condition narrowing a bucket-wide grant to one object prefix.

    A shared bucket's IAM is bucket-scoped, so a tenant grant would otherwise
    reach every other tenant's objects. GCP's documented narrowing idiom is a
    condition on ``resource.name.startsWith`` against the object's full
    resource path. The condition stops at a path boundary: a path that ends
    with ``/`` is a folder and keeps the plain ``startsWith``; any other path
    holds for the object of that name and for what is below ``path/``, so
    ``t1`` matches ``t1`` and ``t1/x`` and not ``t10/x`` or ``t1.csv``.
    Returns ``None`` when the binding declares no ``path``: there is then
    no prefix to scope to and the grant stays bucket-wide
    (surfaced by the validator, RFC file 9).

    Requires uniform bucket-level access on the pool bucket (IAM conditions
    are not evaluated for legacy ACLs) — a documented precondition of shared
    GCS pools.
    """
    prefix = _path_prefix(path)
    if not prefix:
        return None
    resource = f"projects/_/buckets/{_cel_string(bucket)}/objects/{_cel_string(prefix)}"
    if prefix.endswith("/"):
        expression = f'resource.name.startsWith("{resource}")'
    else:
        expression = f'resource.name == "{resource}" || resource.name.startsWith("{resource}/")'
    # The title is part of a condition's identity, so a member with this condition is never
    # the binding an earlier member of the same role and principal wrote: replacing one
    # member by the other cannot remove the binding the new one stands for.
    return {
        "title": "fluid-pool-path",
        "description": f"Limit access to objects under {prefix}",
        "expression": expression,
    }


#: Where an exposure's grants are written: ``("dataset", name)`` for a BigQuery table or
#: view, ``("bucket", name)`` for a bucket or an Iceberg warehouse.
_Container = Tuple[str, str]


def _fold(container: _Container, cid: str) -> _Container:
    """``container`` as the emitter keys its resource (``safe_ident``), so two names that fold
    to one resource (``sales`` and ``sales_``, ``data.x`` and ``data-x``) are one container."""
    kind, name = container
    return (kind, safe_ident(f"{cid}_{name}"))


def _target_of(binding: Mapping[str, Any], *, on_any_platform: bool = False) -> Optional[str]:
    """:func:`resolve_gcp_target` for the walks below, which look at every expose of a
    contract, or with ``on_any_platform`` what the binding names wherever it is
    (:func:`_named_target`). A ``location`` that is not a mapping names no target
    there: the schema reports it, and a walk over an expose it does not write must not
    raise on it."""
    if not isinstance(binding.get("location") or {}, Mapping):
        return None
    return _named_target(binding) if on_any_platform else resolve_gcp_target(binding)


def _expose_label(expose_id: str) -> str:
    """An ``exposeId`` as a message names it (an expose without one has no name to quote)."""
    return repr(expose_id) if expose_id else "an expose with no exposeId"


def _container_of(
    binding: Mapping[str, Any], target: Optional[str], cid: str
) -> Optional[_Container]:
    """The dataset or bucket ``binding`` is written into, named as :meth:`GcpIacPlugin.emit`
    names it (``default`` for a binding with no location), or ``None`` for a target that
    takes no grant."""
    loc = binding.get("location") or {}
    if not isinstance(loc, Mapping):
        return None
    if target in (BIGQUERY_TABLE, BIGQUERY_VIEW):
        return ("dataset", str(loc.get("dataset") or "default"))
    if target == GCS_BUCKET:
        return ("bucket", str(loc.get("bucket") or f"{cid}-bucket"))
    if target == ICEBERG_STORAGE:
        from ...providers._iceberg_catalog import iceberg_bucket_name

        bucket = iceberg_bucket_name(binding)
        return ("bucket", bucket) if bucket else None
    return None


def _exposes_by_container(
    contract: Mapping[str, Any], cid: str
) -> Dict[_Container, Tuple[str, ...]]:
    """The ``exposeId`` of every expose written into each dataset and bucket of ``contract``
    (``""`` for an expose without one: no resource names it).

    An Iceberg expose is listed in every dataset as well: its table is built into a BigQuery
    dataset of the contract, so a dataset member would reach it. An expose on another platform
    counts too: a Snowflake Iceberg table under ``gs://lake/`` is read by a member on ``lake``.
    """
    found: Dict[_Container, List[str]] = {}
    iceberg: List[str] = []
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if not isinstance(binding, Mapping):
            continue
        target = _target_of(binding, on_any_platform=True)
        container = _container_of(binding, target, cid)
        if container is not None:
            found.setdefault(_fold(container, cid), []).append(expose_id_of(exposure))
        if target == ICEBERG_STORAGE:
            iceberg.append(expose_id_of(exposure))
    for (kind, _), ids in found.items():
        if kind == "dataset":
            ids.extend(iceberg)
    return {container: tuple(ids) for container, ids in found.items()}


def _split_dataset_grants(
    grants: Sequence[AccessGrant], expose_ids: Sequence[str]
) -> Tuple[Tuple[AccessGrant, ...], Tuple[AccessGrant, ...]]:
    """``(dataset_wide, table_only)`` for the grants of one BigQuery expose.

    A dataset member reaches every table of its dataset. A grant that covers every expose
    written into the dataset (``expose_ids``) is a dataset member, as an unscoped grant is;
    one that names only some of them would reach the others through the dataset, so it is
    written on the tables it names (the narrowest scope that still grants it, as in a
    shared pool).
    """
    wide: List[AccessGrant] = []
    narrow: List[AccessGrant] = []
    for grant in grants:
        (narrow if uncovered_exposes(grant.scope, expose_ids) else wide).append(grant)
    return tuple(wide), tuple(narrow)


@dataclass(frozen=True)
class _Placed:
    """Where the grants of one BigQuery expose are written: on its dataset, on its table."""

    dataset: Tuple[AccessGrant, ...] = ()
    table: Tuple[AccessGrant, ...] = ()


def _place_grants(
    grants: Sequence[AccessGrant], placement: _Placement, siblings: Sequence[str]
) -> _Placed:
    """A shared pool's dataset is not ours to grant on, so its grants are table members; an
    owned dataset takes :func:`_split_dataset_grants`."""
    if placement.dataset_referenced:
        return _Placed(table=tuple(grants))
    wide, narrow = _split_dataset_grants(grants, siblings)
    return _Placed(dataset=wide, table=narrow)


def _siblings_of(
    sharing: Mapping[_Container, Tuple[str, ...]], container: Optional[_Container], cid: str
) -> Tuple[str, ...]:
    """The ``exposeId`` of every expose written into ``container``."""
    return sharing.get(_fold(container, cid), ()) if container else ()


def _granted_exposes(
    contract: Mapping[str, Any],
) -> List[Tuple[Mapping[str, Any], Mapping[str, Any], str]]:
    """``(expose, binding, target)`` for each expose of ``contract`` whose grants this emitter
    writes: a BigQuery table or view, a bucket, an Iceberg warehouse."""
    found = []
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if not isinstance(binding, Mapping):
            continue
        target = _target_of(binding)
        if target in _GRANTED_TARGETS:
            found.append((exposure, binding, target))
    return found


def _exposes_elsewhere(
    contract: Mapping[str, Any],
) -> List[Tuple[Mapping[str, Any], Mapping[str, Any], str]]:
    """``(expose, binding, target)`` for each expose on another platform whose binding names a
    bucket or a BigQuery table all the same: this emitter writes nothing for it, and a member it
    writes for an expose of its own can reach the data."""
    found = []
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if not isinstance(binding, Mapping) or not names_another_platform(binding, "gcp"):
            continue
        target = _target_of(binding, on_any_platform=True)
        if target in _GRANTED_TARGETS:
            found.append((exposure, binding, target))
    return found


def _below_bucket(location: Any) -> str:
    """The object prefix of a path in a bucket, or of a whole ``gs://<bucket>/<path>`` URI."""
    text = str(location or "").strip()
    if text.lower().startswith("gs://"):
        text = text[len("gs://") :].partition("/")[2]
    return _path_prefix(text)


def _paths_elsewhere(binding: Mapping[str, Any], target: str) -> Tuple[str, ...]:
    """The object prefixes the files of an expose on another platform can lie under in its
    bucket: ``location.path``, and what its Iceberg ``warehouse`` names below the bucket."""
    paths = [_below_bucket((binding.get("location") or {}).get("path"))]
    if target == ICEBERG_STORAGE:
        from ...providers._iceberg_catalog import iceberg_storage_uri

        below = _below_bucket(_below_bucket(iceberg_storage_uri(binding)))
        if below.rstrip("/") != paths[0].rstrip("/"):
            paths.append(below)
    return tuple(path for path in paths if path)


def _emits_here(contract: Mapping[str, Any]) -> bool:
    """Whether the contract is one this emitter runs for: it has an expose of its own
    (``gcp_owned``) that resolves to a GCP resource. ``fluid validate`` applies the refusals
    below to such a contract only, and to every expose the emitter then writes."""
    exposes = contract.get("exposes") or []
    bindings = (e.get("binding") for e in exposes if isinstance(e, Mapping))
    return any(
        isinstance(b, Mapping) and _gov.gcp_owned(b) and _target_of(b) is not None for b in bindings
    )


def refuse_unmapped_grant_scopes(contract: Mapping[str, Any], *, validating: bool = False) -> None:
    """Refuse an ``accessPolicy`` grant whose ``resources`` this emitter cannot place.

    ``resources`` is ``$.exposes[*]`` or ``$.exposes`` (every expose) or one
    ``$.exposes[?(@.exposeId=='<id>')]`` per expose. A grant scoped by anything else could
    be for any expose, and one scoped to an ``exposeId`` that no expose has names none, so
    neither can be placed on the exposes it names. Both are refused, as the Databricks
    emitter refuses them, before anything is emitted: leaving a grant out would remove IAM
    members an apply has written, and the data-loss gate does not count a member's
    removal. Applies when an expose of the contract takes a grant here
    (:func:`_granted_exposes`); ``fluid validate`` reports it too, for a contract this
    emitter runs for (``validating``, :func:`_emits_here`).
    """
    if (validating and not _emits_here(contract)) or not _granted_exposes(contract):
        return
    ids = {expose_id_of(e) for e in contract.get("exposes") or [] if isinstance(e, Mapping)}
    problems: List[str] = []
    named_unknown = False
    for grant in normalize_access_grants(contract):
        scope = grant.scope
        who = repr(grant_key(grant))
        if scope.unevaluable:
            problems.append(
                f"accessPolicy grant to {who} is scoped by "
                f"{', '.join(repr(r) for r in scope.unevaluable)}, which the GCP emitter cannot "
                "evaluate, so it cannot tell which datasets and buckets the grant is for."
            )
        unknown = sorted(scope.expose_ids - ids)
        if unknown:
            named_unknown = True
            problems.append(
                f"accessPolicy grant to {who} is scoped to exposeId "
                f"{', '.join(repr(i) for i in unknown)}, which no expose of this contract has."
            )
    if not problems:
        return
    fix = (
        "Scope the grant with $.exposes[?(@.exposeId=='<id>')] for one expose (repeat it for "
        "several) or $.exposes[*] for every expose, or drop resources (every expose of the "
        "product).",
    )
    raise UnsupportedBindingError(
        "gcp-grant-scope-unmapped",
        " ".join(problems) + " forge-cli refuses a grant it cannot place on the exposes it "
        "names.",
        (("Correct the exposeId in resources, or remove that resource.",) if named_unknown else ())
        + fix,
    )


def refuse_conditional_grants(contract: Mapping[str, Any], *, validating: bool = False) -> None:
    """Refuse an ``accessPolicy`` grant with ``conditions`` that covers an expose whose grants
    this emitter writes: the IAM member would give the access without them. The Snowflake and
    Databricks emitters refuse it too. A principal the expose's binding maps to ``[]`` is given
    nothing there. ``validating`` is :func:`refuse_unmapped_grant_scopes`'s.
    """
    conditional = [grant for grant in normalize_access_grants(contract) if grant.conditional]
    if not conditional or (validating and not _emits_here(contract)):
        return
    exposes = [
        (expose_id_of(exposure), principal_map(binding))
        for exposure, binding, _target in _granted_exposes(contract)
    ]
    problems: List[str] = []
    for grant in conditional:
        who = grant_key(grant)
        covered = [
            _expose_label(expose_id)
            for expose_id, mapping in exposes
            if grant.scope.covers(expose_id)
            and not maps_to_nobody(who, mapping, fallback=grant.principal)
        ]
        if covered:
            problems.append(
                f"accessPolicy grant to {who!r} has conditions, which the GCP emitter does not "
                f"write: on {', '.join(covered)} the access would hold without them."
            )
    if problems:
        raise UnsupportedBindingError(
            "gcp-grant-conditions-unmapped",
            " ".join(problems),
            (
                "Remove conditions from the grant if the access may hold without them.",
                "If it may not, remove the grant and give the access outside the contract, in a "
                "way that holds the condition.",
            ),
        )


def _shared_bucket_problem(
    grant: AccessGrant, container: _Container, siblings: Sequence[str]
) -> Optional[str]:
    """What a grant that names only some of the exposes sharing a bucket would reach, if so.

    Only a grant with a permission that has a Cloud Storage role writes a member there."""
    missed = uncovered_exposes(grant.scope, siblings)
    if not missed or not role_grants([grant], _GCS_PERMISSION_ROLES):
        return None
    named = [i for i in siblings if i not in missed]
    return (
        f"accessPolicy grant to {grant_key(grant)!r} names "
        f"{', '.join(_expose_label(i) for i in named)} but bucket {container[1]!r} also holds "
        f"{', '.join(_expose_label(i) for i in missed)}, which it does not name."
    )


def _bucket_exposes(
    contract: Mapping[str, Any], validating: bool
) -> List[Tuple[Mapping[str, Any], Mapping[str, Any], str]]:
    """The exposes whose grants are made on a bucket. ``fluid validate`` (``validating``)
    looks at a contract only when this emitter runs for it (:func:`_emits_here`)."""
    if validating and not _emits_here(contract):
        return []
    return [item for item in _granted_exposes(contract) if item[2] in _BUCKET_TARGETS]


def _shared_bucket_problems(contract: Mapping[str, Any], validating: bool) -> List[str]:
    """One sentence per grant that names some of the exposes sharing a non-pool bucket."""
    try:
        packaging = resolve_packaging(contract)
    except PackagingError:
        return []  # ``emit`` raises it before this runs, and ``fluid validate`` reports it
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    sharing = _exposes_by_container(contract, cid)
    grants = normalize_access_grants(contract)
    problems: List[str] = []
    checked: set[Tuple[AccessGrant, _Container]] = set()
    for exposure, binding, target in _bucket_exposes(contract, validating):
        container = _container_of(binding, target, cid)
        if container is None or _placement(packaging, exposure).bucket_referenced:
            continue
        folded = _fold(container, cid)
        for grant in grants_covering(grants, exposure):
            if (grant, folded) in checked:
                continue
            checked.add((grant, folded))
            problem = _shared_bucket_problem(grant, container, sharing.get(folded, ()))
            if problem:
                problems.append(problem)
    return problems


def _pool_prefix_problem(
    grant: AccessGrant,
    bucket: str,
    named: Sequence[Tuple[str, str]],
    reached: Sequence[Tuple[str, str]],
) -> str:
    """Why a scoped grant cannot name some exposes of a shared pool bucket and not others: the
    condition of its member there also holds for the objects of an expose it does not name.
    ``named`` and ``reached`` are the ``(exposeId, path)`` of each."""

    def label(expose: Tuple[str, str]) -> str:
        return f"{_expose_label(expose[0])} (path {expose[1]!r})"

    return (
        f"accessPolicy grant to {grant_key(grant)!r} names {', '.join(map(label, named))}, and "
        f"in the shared bucket {bucket!r} its path condition also matches "
        f"{', '.join(map(label, reached))}, which it does not name."
    )


def _pool_prefix_problems(contract: Mapping[str, Any], validating: bool) -> List[str]:
    """One sentence per scoped grant that names an expose of a shared pool bucket whose path
    condition also holds for objects of an expose it does not name (:func:`_paths_overlap`): ``t1``
    overlaps another ``t1``, ``t1/`` and ``t1/sub``, and does not overlap ``t10`` or ``t1.csv``."""
    try:
        packaging = resolve_packaging(contract)
    except PackagingError:
        return []  # ``emit`` raises it before this runs, and ``fluid validate`` reports it
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    pools: Dict[_Container, List[Tuple[str, str]]] = {}
    for exposure, binding, target in _bucket_exposes(contract, validating):
        container = _container_of(binding, target, cid)
        if container is not None and _placement(packaging, exposure).bucket_referenced:
            path = _path_prefix((binding.get("location") or {}).get("path"))
            pools.setdefault(container, []).append((expose_id_of(exposure), path))
    # No member is written for an expose on another platform, so a grant that names one names
    # nothing here. A member written for a path of ours can still reach its files.
    elsewhere: Dict[_Container, List[Tuple[str, str]]] = {}
    for exposure, binding, target in _exposes_elsewhere(contract):
        container = _container_of(binding, target, cid)
        if container in pools and not _is_in_s3(binding, target):
            elsewhere.setdefault(container, []).extend(
                (expose_id_of(exposure), path) for path in _paths_elsewhere(binding, target)
            )
    problems: List[str] = []
    for grant in normalize_access_grants(contract):
        if grant.scope.all_exposes or not role_grants([grant], _GCS_PERMISSION_ROLES):
            continue
        for container, ours in pools.items():
            bucket = container[1]
            exposes = ours + elsewhere.get(container, [])
            missed = uncovered_exposes(grant.scope, [i for i, _ in exposes])
            named = [(i, p) for i, p in ours if i not in missed and p]
            reached = [
                (i, p)
                for i, p in exposes
                if i in missed and any(_paths_overlap(n, p) for _, n in named)
            ]
            if reached:
                problems.append(_pool_prefix_problem(grant, bucket, named, reached))
    return problems


def _pool_control_problems(contract: Mapping[str, Any], validating: bool) -> List[str]:
    """One sentence per shared pool expose that a storage grant covers and whose path holds a
    control character. A path left empty by them is :func:`_emit_gcs`'s own refusal."""
    try:
        packaging = resolve_packaging(contract)
    except PackagingError:
        return []  # ``emit`` raises it before this runs, and ``fluid validate`` reports it
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    grants = normalize_access_grants(contract)
    problems: List[str] = []
    for exposure, binding, target in _bucket_exposes(contract, validating):
        container = _container_of(binding, target, cid)
        if container is None or not _placement(packaging, exposure).bucket_referenced:
            continue
        path = (binding.get("location") or {}).get("path")
        if (
            _has_control_characters(path)
            and _path_prefix(path)
            and role_grants(grants_covering(grants, exposure), _GCS_PERMISSION_ROLES)
        ):
            problems.append(
                f"{_expose_label(expose_id_of(exposure))} has the path {str(path)!r} in the "
                f"shared bucket {container[1]!r}, and it holds a control character."
            )
    return problems


def _refuse_grants(kind: str, problems: Sequence[str], why: str, fix: Sequence[str]) -> None:
    """Refuse with one sentence per problem, then why a grant cannot be placed as it is
    and how to fix it."""
    if problems:
        raise UnsupportedBindingError(kind, " ".join(problems) + " " + why, tuple(fix))


def refuse_shared_bucket_grants(contract: Mapping[str, Any], *, validating: bool = False) -> None:
    """Refuse a grant that names some of the exposes that share a bucket, and not all.

    A Cloud Storage member is made on the bucket, so one for a single expose reads the
    objects of every other expose in it. (BigQuery has a narrower resource, the table
    member, :func:`_split_dataset_grants`.) In a shared pool the member carries an object
    prefix condition, the path of an expose the grant names (``_object_prefix_condition``),
    which stops at a path boundary. A scoped grant is refused there when that condition also
    holds for objects of an expose it does not name (``_paths_overlap``), whichever of two
    overlapping paths the grant names: ``t1`` overlaps ``t1/``, ``t1/sub`` and another ``t1``,
    and does not overlap ``t10`` or ``t1.csv``.
    """
    _refuse_grants(
        "gcp-grant-scope-shared-bucket",
        _shared_bucket_problems(contract, validating),
        "A Cloud Storage grant is made on the bucket, so it would reach the objects of the "
        "exposes it does not name too.",
        (
            "Name every expose that shares the bucket in the grant's resources, or drop "
            "resources to grant it on every expose.",
            "Or give each expose its own bucket.",
        ),
    )
    _refuse_grants(
        "gcp-pool-path-control-character",
        _pool_control_problems(contract, validating),
        "A path in a shared pool names objects by their exact name, and a control character "
        "cannot be written into the condition of its grant.",
        ("Remove the control character from the path.",),
    )
    _refuse_grants(
        "gcp-grant-scope-shared-bucket",
        _pool_prefix_problems(contract, validating),
        "A shared pool's grant is limited to the paths it names and the objects below them, so it "
        "applies to every expose whose path is one of them, lies below one, or has one below it.",
        (
            "Name every expose whose path is, lies below, or has below it a path the grant names, "
            "in the grant's resources, or drop resources to grant it on every expose.",
            "Or give the exposes paths that do not overlap (a folder path can end with '/').",
        ),
    )


def _table_resource(
    exposure: Mapping[str, Any], binding: Mapping[str, Any], cid: str
) -> Tuple[str, str]:
    """``(name, table id)`` of the BigQuery table or view an expose is written as: the name
    its address has while no other table of the contract folds to it (``gcp_addresses``) and
    the id BigQuery knows it by."""
    table = str(_bq_table_name(exposure, binding.get("location") or {}))
    return safe_ident(f"{cid}_{table}"), table


def _shared_table_problem(grant: AccessGrant, resource_tables: Sequence[Tuple[str, str]]) -> str:
    """Why a scoped grant cannot be written as a member of a table resource that several
    exposes share. ``resource_tables`` is the ``(exposeId, table id)`` of each of them."""
    exposes = ", ".join(_expose_label(expose_id) for expose_id, _ in resource_tables)
    tables = ", ".join(repr(t) for t in sorted({table for _, table in resource_tables}))
    return (
        f"accessPolicy grant to {grant_key(grant)!r} would be written as a member of a table "
        f"that {exposes} share: their table names {tables} fold to one name."
    )


def _same_table_problem(grant: AccessGrant, table: str, exposes: Sequence[str]) -> Optional[str]:
    """What a scoped grant that names only some of the exposes written as one table would
    reach, if so. ``exposes`` is the ``exposeId`` of each of them."""
    missed = uncovered_exposes(grant.scope, exposes)
    if not missed:
        return None
    named = [i for i in exposes if i not in missed]
    return (
        f"accessPolicy grant to {grant_key(grant)!r} names "
        f"{', '.join(_expose_label(i) for i in named)} but table {table!r} is also the table "
        f"of {', '.join(_expose_label(i) for i in missed)}, which it does not name."
    )


def _bq_exposes(
    contract: Mapping[str, Any], validating: bool
) -> List[Tuple[Mapping[str, Any], Mapping[str, Any], str]]:
    """The exposes whose grants are made on a BigQuery table or view. ``fluid validate``
    (``validating``) looks at a contract only when this emitter runs for it
    (:func:`_emits_here`)."""
    if validating and not _emits_here(contract):
        return []
    return [item for item in _granted_exposes(contract) if item[2] not in _BUCKET_TARGETS]


def _folded_tables(
    exposes: Sequence[Tuple[Mapping[str, Any], Mapping[str, Any], str]], cid: str
) -> Dict[str, List[Tuple[str, str]]]:
    """``{table resource key: [(exposeId, table id)]}`` for each BigQuery table resource
    that exposes with different table ids are written as (their names fold to one key)."""
    tables: Dict[str, List[Tuple[str, str]]] = {}
    for exposure, binding, _ in exposes:
        key, table = _table_resource(exposure, binding, cid)
        tables.setdefault(key, []).append((expose_id_of(exposure), table))
    return {k: v for k, v in tables.items() if len({table for _, table in v}) > 1}


def _table_site(
    binding: Mapping[str, Any], target: str, cid: str, key: str
) -> Tuple[_Container, str]:
    """``(dataset, table resource key)``: the one table a member on ``key`` addresses in the
    dataset the expose is written into."""
    container = _container_of(binding, target, cid) or ("dataset", "default")
    return _fold(container, cid), key


def _tablemates(
    exposes: Sequence[Tuple[Mapping[str, Any], Mapping[str, Any], str]],
    cid: str,
    *,
    folded: bool = False,
) -> Dict[Tuple[_Container, str], List[str]]:
    """``{(dataset, table resource key): [exposeId]}`` for each BigQuery table that several
    exposes are written as: they sit in one dataset and name the same table. A member on
    it reaches every one of them. ``folded``: only those whose table ids differ."""
    tables: Dict[Tuple[_Container, str], List[str]] = {}
    ids_there: Dict[Tuple[_Container, str], set] = {}
    for exposure, binding, target in exposes:
        key, table = _table_resource(exposure, binding, cid)
        site = _table_site(binding, target, cid, key)
        tables.setdefault(site, []).append(expose_id_of(exposure))
        ids_there.setdefault(site, set()).add(table)
    return {
        site: ids
        for site, ids in tables.items()
        if len(ids) > 1 and not (folded and len(ids_there[site]) < 2)
    }


def _is_same_table(
    first: Tuple[Mapping[str, Any], Mapping[str, Any], str],
    second: Tuple[Mapping[str, Any], Mapping[str, Any], str],
    cid: str,
) -> bool:
    """Whether two exposes whose datasets have one name have one table, by the id BigQuery
    knows: ``loans-x`` and ``loans_x`` are two (``gcp_addresses``), and so is one name in two
    projects."""
    ids = [_table_resource(exposure, binding, cid)[1] for exposure, binding, _ in (first, second)]
    return ids[0] == ids[1] and not _in_other_projects(first[1], second[1])


def _same_tables_elsewhere(
    contract: Mapping[str, Any],
    exposes: Sequence[Tuple[Mapping[str, Any], Mapping[str, Any], str]],
    cid: str,
) -> List[Tuple[Mapping[str, Any], Mapping[str, Any], str]]:
    """The exposes on another platform that name the table of one of ``exposes``."""
    found = []
    for other in _exposes_elsewhere(contract):
        place = None if other[2] in _BUCKET_TARGETS else _container_of(other[1], other[2], cid)
        if place is not None and any(
            _fold(_container_of(ours[1], ours[2], cid) or place, cid) == _fold(place, cid)
            and _is_same_table(ours, other, cid)
            for ours in exposes
        ):
            found.append(other)
    return found


def _takes_table_member(grant: AccessGrant, placement: _Placement, siblings: Sequence[str]) -> bool:
    """Whether a scoped grant is written as a member of a table: it names some exposes (an
    unscoped grant is meant for every expose), it has a BigQuery role, and its dataset takes
    table members (a shared pool's always does, an owned dataset's when the grant does not
    cover every expose written into it)."""
    return (
        not grant.scope.all_exposes
        and bool(role_grants([grant], _BQ_TABLE_IAM_ROLES))
        and bool(_place_grants([grant], placement, siblings).table)
    )


def _shared_table_problems(contract: Mapping[str, Any], validating: bool) -> List[str]:
    """One sentence per scoped grant that is written as a table member on a BigQuery table
    resource that several exposes share: table ids that fold to one resource, or one table
    of one dataset that the grant does not name every expose of."""
    try:
        packaging = resolve_packaging(contract)
    except PackagingError:
        return []  # ``emit`` raises it before this runs, and ``fluid validate`` reports it
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    exposes = _bq_exposes(contract, validating)
    folded = _folded_tables(exposes, cid)
    # A table that an expose on another platform names is reached by a member on it too.
    mates = _tablemates([*exposes, *_same_tables_elsewhere(contract, exposes, cid)], cid)
    twins = _tablemates(exposes, cid, folded=True)
    if not folded and not mates:
        return []
    sharing = _exposes_by_container(contract, cid)
    grants = normalize_access_grants(contract)
    problems: List[str] = []
    for exposure, binding, target in exposes:
        key, table = _table_resource(exposure, binding, cid)
        site = _table_site(binding, target, cid, key)
        if key not in folded and site not in mates:
            continue
        siblings = _siblings_of(sharing, _container_of(binding, target, cid), cid)
        placement = _placement(packaging, exposure)
        # In a shared pool's dataset every grant is a table member, keyed by the folded names.
        meets = placement.dataset_referenced and site in twins
        for grant in grants_covering(grants, exposure):
            if not (
                _takes_table_member(grant, placement, siblings)
                or (meets and role_grants([grant], _BQ_TABLE_IAM_ROLES))
            ):
                continue
            problem = (
                _shared_table_problem(grant, folded[key])
                if key in folded
                else _same_table_problem(grant, table, mates[site])
            )
            if problem and problem not in problems:
                problems.append(problem)
    return problems


def refuse_shared_table_grants(contract: Mapping[str, Any], *, validating: bool = False) -> None:
    """Refuse a grant whose table members would meet, or reach the table of another expose.

    ``loans-x``, ``loans.x`` and ``loans_x`` fold to one name (``safe_ident``), and a grant
    that names some of such exposes is refused. In a shared pool's dataset every grant is a
    table member with a key of folded names, so there a grant for every expose is refused too:
    one of the tables would silently get none. So is a grant that names some of the exposes
    written as one table (the same table id in one dataset): a member on it reaches the table
    of each. In an owned dataset a grant for every expose is a dataset member, which addresses
    no table.
    """
    _refuse_grants(
        "gcp-grant-scope-shared-table",
        _shared_table_problems(contract, validating),
        "A member there cannot be limited to the exposes the grant names, or not every one of "
        "the tables would get its own.",
        (
            "Give each expose its own table, with names that differ by more than '-', '.' "
            "and '_'.",
            "Or, for exposes written as one table, name every one of them in the grant's "
            "resources.",
            "Or drop resources to grant it on every expose.",
        ),
    )


def _access_limits(exposure: Mapping[str, Any]) -> List[str]:
    """The column and row limits ``exposure`` declares, by field. Whether there are any, and not
    what they say: a filter for another platform is not written in BigQuery's SQL."""
    policy = exposure.get("policy")
    authz = policy.get("authz") if isinstance(policy, Mapping) else None
    if not isinstance(authz, Mapping):
        return []
    return [f"policy.authz.{key}" for key in ("columnRestrictions", "rowFilters") if authz.get(key)]


def _is_in_s3(binding: Mapping[str, Any], target: str) -> bool:
    """Whether the files of an Iceberg expose on ``aws`` are in S3: they are, unless a URI says
    otherwise. Any other binding with a target here has a format that names Google's service."""
    if target != ICEBERG_STORAGE:
        return False
    loc = binding.get("location") or {}
    named = [str(loc.get(key) or "").strip().lower() for key in ("warehouse", "path")]
    return is_cloud(binding, "aws") and not any(n.startswith("gs://") for n in named)


def _containers_elsewhere(
    binding: Mapping[str, Any], target: str, cid: str
) -> Tuple[_Container, ...]:
    """The bucket and the datasets in which a member of ours reads an expose on another platform.

    An Iceberg table that names a BigQuery catalog or a dataset is a table of that dataset too. One
    that names neither is in its bucket alone, as a Snowflake table is."""
    found = []
    container = _container_of(binding, target, cid)
    if container is not None and not _is_in_s3(binding, target):
        found.append(container)
    loc = binding.get("location") or {}
    catalog = str(loc.get("catalog") or "").strip().lower()
    dataset = loc.get("dataset") or (loc.get("database") if catalog == "bigquery" else None)
    if target == ICEBERG_STORAGE and dataset:
        found.append(("dataset", str(dataset)))
    return tuple(found)


def _in_other_projects(first: Mapping[str, Any], second: Mapping[str, Any]) -> bool:
    """Whether two bindings name two projects, so that one dataset name is two datasets. A
    project that is left out or still a template could be the same one."""
    named = [
        str((binding.get("location") or {}).get("project") or "").strip().lower()
        for binding in (first, second)
    ]
    return all(named) and not any("{{" in project for project in named) and named[0] != named[1]


def _member_reaches(
    ours: Tuple[Mapping[str, Any], Mapping[str, Any], str],
    other: Tuple[Mapping[str, Any], Mapping[str, Any], str],
    grants: Sequence[AccessGrant],
    placement: _Placement,
    siblings: Sequence[str],
    cid: str,
) -> bool:
    """Whether a member written for ``ours`` from ``grants`` reads the data of ``other``, an
    expose in the same bucket or dataset."""
    exposure, binding, target = ours
    if target in _BUCKET_TARGETS:
        if not role_grants(grants, _GCS_PERMISSION_ROLES):
            return False
        if not placement.bucket_referenced:
            return True
        path = _path_prefix((binding.get("location") or {}).get("path"))
        theirs = _paths_elsewhere(other[1], other[2])
        return not path or not theirs or any(_paths_overlap(path, p) for p in theirs)
    placed = _place_grants(grants, placement, siblings)
    if role_grants(placed.dataset, _BQ_PERMISSION_ROLES):
        return True
    return _is_same_table(ours, other, cid) and bool(role_grants(placed.table, _BQ_TABLE_IAM_ROLES))


def _bypassed_limit_problems(contract: Mapping[str, Any], validating: bool) -> List[str]:
    """One sentence per expose on another platform that limits columns or rows and whose data a
    member written for an expose of this module reads."""
    limited = [e for e in _exposes_elsewhere(contract) if _access_limits(e[0])]
    if not limited or (validating and not _emits_here(contract)):
        return []
    try:
        packaging = resolve_packaging(contract)
    except PackagingError:
        return []  # ``emit`` raises it before this runs, and ``fluid validate`` reports it
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    sharing = _exposes_by_container(contract, cid)
    grants = normalize_access_grants(contract)
    problems: List[str] = []
    for other in limited:
        places = {_fold(place, cid) for place in _containers_elsewhere(other[1], other[2], cid)}
        for ours in _granted_exposes(contract):
            exposure, binding, target = ours
            own = _container_of(binding, target, cid)
            if own is None or _fold(own, cid) not in places:
                continue
            if own[0] == "dataset" and _in_other_projects(binding, other[1]):
                continue
            mapping = principal_map(binding)
            written = [
                grant
                for grant in grants_covering(grants, exposure)
                if not maps_to_nobody(grant_key(grant), mapping, fallback=grant.principal)
            ]
            siblings = _siblings_of(sharing, own, cid)
            if _member_reaches(
                ours, other, written, _placement(packaging, exposure), siblings, cid
            ):
                problems.append(
                    f"{_expose_label(expose_id_of(other[0]))} declares "
                    f"{', '.join(_access_limits(other[0]))}, and the grants on "
                    f"{_expose_label(expose_id_of(exposure))} are written on the {own[0]} "
                    f"{own[1]!r}, which holds it too."
                )
                break
    return problems


def refuse_bypassed_limits(contract: Mapping[str, Any], *, validating: bool = False) -> None:
    """Refuse a member that reads past the column or row limits of an expose on another platform.

    This emitter writes nothing for such an expose, so nothing here holds its limits, while a
    member on the bucket or the dataset it lies in reads all of it. For an expose of this
    emitter's own, :func:`gcp_governance.refuse_unsupported_target` refuses the limits where no
    policy tag or row policy can hold them.
    """
    _refuse_grants(
        "gcp-grant-bypasses-limits",
        _bypassed_limit_problems(contract, validating),
        "The member would read every column and row, and the module writes no limit for an expose "
        "on another platform.",
        (
            "Give the expose with the limits its own bucket or dataset.",
            "Or, in a dataset, name the other exposes one by one in the grant's resources: the grant "
            "is then written on their tables.",
            "If its bucket is not in Google Cloud, name it with its scheme "
            "(location.warehouse: s3://<bucket>/<path>).",
        ),
    )


def view_grant_warnings(contract: Mapping[str, Any]) -> List[str]:
    """A grant written on a BigQuery view alone, in an owned dataset.

    A grant that names some of the exposes sharing a dataset is written as table members,
    so one for a view reaches the view and no table. BigQuery also checks the grantee's
    access to the tables a plain view reads, and this emitter authorizes no view, so the
    grantee may be unable to query it. ``fluid validate`` warns.
    """
    try:
        packaging = resolve_packaging(contract)
    except PackagingError:
        return []
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    sharing = _exposes_by_container(contract, cid)
    grants = normalize_access_grants(contract)
    out: List[str] = []
    for exposure, binding, target in _granted_exposes(contract):
        if target != BIGQUERY_VIEW or _placement(packaging, exposure).dataset_referenced:
            continue
        siblings = _siblings_of(sharing, _container_of(binding, target, cid), cid)
        for grant in grants_covering(grants, exposure):
            if uncovered_exposes(grant.scope, siblings):
                out.append(
                    f"accessPolicy grant to {grant_key(grant)!r} is written on the BigQuery view "
                    f"{expose_id_of(exposure)!r} alone, since it does not name every expose of "
                    "its dataset. BigQuery also checks the grantee's access to the tables the "
                    "view reads, and forge-cli authorizes no view: name those tables in the "
                    "grant's resources, or authorize the view in BigQuery."
                )
    return out


def _placeable_containers(
    contract: Mapping[str, Any], cid: str
) -> Dict[_Container, Tuple[str, ...]]:
    """Refuse a grant that cannot be placed on the exposes it names (never write it on more),
    then the exposes that share each dataset and bucket."""
    refuse_unmapped_grant_scopes(contract)
    refuse_conditional_grants(contract)
    refuse_shared_bucket_grants(contract)
    refuse_shared_table_grants(contract)
    refuse_bypassed_limits(contract)
    return _exposes_by_container(contract, cid)


class GcpIacPlugin:
    """``IacProviderPlugin`` for Google Cloud."""

    name = "gcp"
    required_providers = required_providers("google")
    # `tofu` reads whichever GOOGLE_* var is set; the emitted `.tf.json`
    # stays credential-free regardless of the auth method.
    credential_env_vars = (
        # Service account key / Application Default Credentials /
        # Workload Identity Federation config file (keyless CI auth).
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CREDENTIALS",
        # Short-lived OAuth 2.0 access token.
        "GOOGLE_OAUTH_ACCESS_TOKEN",
        # Service account impersonation.
        "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT",
        # Project / region.
        "GOOGLE_PROJECT",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_REGION",
    )
    # The provider and the Google auth library read GOOGLE_*, GCLOUD_*, CLOUDSDK_*
    # (the gcloud config holding application default credentials) and the
    # metadata server overrides; all of them reach tofu (iac/credentials.py).
    credential_env_prefixes = GCP_ENV_PREFIXES

    def emit(
        self,
        contract: Mapping[str, Any],
        actions: Iterable[Mapping[str, Any]] = (),
        *,
        enforce_sovereignty: bool = True,
    ) -> Dict[str, Any]:
        """The contract's GCP resources, refused when they land outside its sovereignty.

        ``enforce_sovereignty=False`` returns them unchecked, for a caller that
        runs the same check itself and reports it (``GcpProvider.validate_sovereignty``,
        what ``fluid plan --check-sovereignty`` reads).
        """
        return self._emit_with_names(contract, actions, enforce_sovereignty)[0]

    def _emit_with_names(
        self,
        contract: Mapping[str, Any],
        actions: Iterable[Mapping[str, Any]] = (),
        enforce_sovereignty: bool = True,
    ) -> Tuple[Dict[str, Any], BigQueryNames]:
        """:meth:`emit`, and the names it gave the BigQuery tables and their row policies."""
        refuse_labels(contract, "gcp")
        contract = published_texts(contract)
        resources: Dict[str, Dict[str, Any]] = {}
        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        names = _bigquery_names(contract, cid)
        # The cost-attribution key set (and the deprecated spellings GCP carried) comes from
        # the registry; fluid's own ``managed_by`` rides beside it.
        base_labels = {"managed_by": "fluid", **tags_for("gcp", contract)}
        # Read from the schema-valid `accessPolicy` surface, with the deprecated
        # (schema-invalid) `metadata.policies` appended for back-compat (see
        # `iac/access.py` for why that split exists). A grant is written for the
        # exposures its `resources` cover, and for every exposure when it names none.
        contract_grants = normalize_access_grants(contract)
        packaging = resolve_packaging(contract)
        # One key per dataset: an unkeyed table in a keyed dataset would be
        # replaced on every apply (``gcp_governance.refuse_mixed_dataset_encryption``).
        _gov.refuse_mixed_dataset_encryption(contract)
        _gov.refuse_shared_policy_tags(contract)
        sharing = _placeable_containers(contract, cid)
        refuse_shared_addresses(contract, "gcp")

        for index, exposure in enumerate(contract.get("exposes") or []):
            binding = exposure.get("binding") or {}
            target = resolve_gcp_target(binding)
            loc = binding.get("location") or {}
            schema = (exposure.get("contract") or {}).get("schema") or []
            # No emitter reads policy.privacy.rowLevelPolicy: refused, as Databricks does.
            refuse_row_level_policy(exposure, index, "gcp")
            placement = _placement(packaging, exposure)
            # The contract's governance labels (its classification, jurisdiction,
            # regulation and own labels) under fluid's own two, which win.
            labels = _labels_for(
                {**_gov.governance_labels(contract, exposure), **base_labels}, placement
            )
            # The contract's principals are logical: each GCP expose's binding maps them
            # to real IAM members (``binding.principals``), and an unmapped or placeholder
            # principal is refused rather than written into IAM; only the grants covering
            # this expose are mapped.
            covering = grants_covering(contract_grants, exposure)
            grants = (
                gcp_grants(
                    covering,
                    binding,
                    where=f"exposes[{_expose_id(exposure) or index}] accessPolicy",
                )
                if target in _GRANTED_TARGETS
                else covering
            )
            if target in (BIGQUERY_TABLE, BIGQUERY_VIEW):
                _emit_bigquery(
                    resources,
                    exposure,
                    loc,
                    schema,
                    cid,
                    labels,
                    names,
                    is_view=(target == BIGQUERY_VIEW),
                    grants=_place_grants(
                        grants,
                        placement,
                        _siblings_of(sharing, _container_of(binding, target, cid), cid),
                    ),
                    placement=placement,
                    governance=_bigquery_governance(
                        contract, exposure, index, cid, is_view=(target == BIGQUERY_VIEW)
                    ),
                )
                continue
            if target is not None:
                # This emitter is about to write the resource, so a policy it would
                # drop is refused here.
                _gov.refuse_unsupported_target(exposure, index, target)
            if target == GCS_BUCKET:
                # An expose that NAMES the bucket as its port (``format:
                # gcs_bucket``) owns it. One resolved from the location shape
                # merely cites the container its files live in, so a declared
                # ``path`` makes it a prefix tenant — same reasoning, and the
                # same flag, as the Iceberg warehouse route.
                _emit_gcs(
                    resources,
                    loc,
                    cid,
                    labels,
                    grants=grants,
                    placement=placement,
                    prefix_only=(
                        _FORMAT_TARGETS.get(_normalized_format(binding)) is not GCS_BUCKET
                        and bool(str(loc.get("path") or "").strip("/"))
                    ),
                )
            elif target == ICEBERG_STORAGE:
                _emit_iceberg_storage(
                    resources, binding, loc, cid, labels, grants=grants, placement=placement
                )
            elif target == PUBSUB_TOPIC:
                _emit_pubsub(resources, loc, cid, labels)
        names.write_policies(resources)
        # Cloud Run / Cloud Scheduler / Pub-Sub event resources — the
        # planner already interpreted the loose `execution.trigger`
        # surface into structured `run.*` / `scheduler.*` / `ps.*` ops.
        _emit_from_actions(resources, actions, cid, base_labels)
        # The GCP sovereignty hook, where the data lands: every location an
        # emitted resource carries (a region the binding left to a default
        # included) and each gcp expose that names no region. A refusal is
        # raised before any module exists, for `fluid apply` and `fluid
        # generate iac` alike (providers/gcp/util/sovereignty.py).
        from ...providers.gcp.util.sovereignty import (
            enforce_gcp_sovereignty,
            resource_placements,
        )

        if enforce_sovereignty:
            enforce_gcp_sovereignty(contract, resource_placements(resources))
        return resources, names

    def same_objects(self, plan: Mapping[str, Any]) -> SameObjects:
        """What must become of the tables and row access policies the state holds at an address
        the module does not declare (``gcp_addresses.same_objects``)."""
        return gcp_addresses.same_objects(plan)

    #: The resource types :meth:`same_objects` compares.
    same_object_types = gcp_addresses.TYPES

    def held_elsewhere(self, block: ImportBlock, resources: Iterable[Mapping[str, Any]]) -> bool:
        """Does the state hold the table of ``block`` at an address it had before?"""
        return gcp_addresses.held_elsewhere(block.to, block.id, resources)

    def standalone_module_notices(self, contract: Mapping[str, Any]) -> List[str]:
        """The addresses that stood for several tables or row access policies: ``fluid apply``
        learns from its plan which one the state holds, a plain ``tofu apply`` does not."""
        names, resources = self._met(contract)
        return names.by_hand(resources.get(gcp_addresses.TRIGGER) or {}) if names else []

    def standalone_forgotten(self, contract: Mapping[str, Any]) -> List[str]:
        """The same addresses, and those of access members, for the module to forget
        (``BigQueryNames.met``)."""
        names, resources = self._met(contract)
        declared = {f"{kind}.{name}" for kind, named in resources.items() for name in named}
        return [address for address in names.met() if address not in declared] if names else []

    def _met(
        self, contract: Mapping[str, Any]
    ) -> Tuple[Optional[BigQueryNames], Mapping[str, Any]]:
        """The module's names and resources, without a second emit for a contract with fewer
        than two tables."""
        targets = [
            resolve_gcp_target(e.get("binding") or {}) for e in contract.get("exposes") or []
        ]
        if sum(target in (BIGQUERY_TABLE, BIGQUERY_VIEW) for target in targets) < 2:
            return None, {}
        resources, names = self._emit_with_names(contract, enforce_sovereignty=False)
        return names, resources

    def emit_data(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> Dict[str, Any]:
        """``data`` sources for REFERENCED (platform-owned pool) containers.

        Empty for every LEGACY contract — GCP emitted only ``resource``
        blocks before packaging modes, and still does absent a ``packaging``
        block. Under ``shared`` the pool dataset / bucket is looked up rather
        than created, so ``tofu`` never plans to manage or destroy it, and
        :func:`_emit_bigquery` / :func:`_emit_gcs` point their leaf resources
        at these addresses.
        """
        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        packaging = resolve_packaging(contract)
        # The BigQuery service agent a product key is granted to, whatever the
        # packaging: looked up by the same derivation ``_emit_bigquery_key`` uses.
        data: Dict[str, Dict[str, Any]] = _service_agent_lookups(contract, cid)
        if packaging.is_legacy:
            return data
        for exposure in contract.get("exposes") or []:
            binding = exposure.get("binding") or {}
            # Resolve through the same chokepoint :meth:`emit` uses — the two
            # must agree, or a container is either looked up but unused
            # (orphan data source) or referenced but never declared.
            target = resolve_gcp_target(binding)
            loc = binding.get("location") or {}
            placement = _placement(packaging, exposure)
            if target in (BIGQUERY_TABLE, BIGQUERY_VIEW) and placement.dataset_referenced:
                dataset = loc.get("dataset") or "default"
                lookup: Dict[str, Any] = {"dataset_id": dataset}
                # The same project the table resource names, or the lookup
                # reads the provider's default project while the table is
                # created in the binding's.
                if loc.get("project"):
                    lookup["project"] = loc["project"]
                data.setdefault("google_bigquery_dataset", {}).setdefault(
                    safe_ident(f"{cid}_{dataset}"), lookup
                )
            elif target == GCS_BUCKET and placement.bucket_referenced:
                bucket = loc.get("bucket") or f"{cid}-bucket"
                data.setdefault("google_storage_bucket", {}).setdefault(
                    safe_ident(f"{cid}_{bucket}"), {"name": bucket}
                )
            elif target == ICEBERG_STORAGE and placement.bucket_referenced:
                # Must mirror the ``emit`` branch. Under shared packaging
                # ``_emit_gcs`` references ``${data.google_storage_bucket…}``
                # for each grant, so omitting the lookup here makes every
                # apply fail `tofu validate` with "Reference to undeclared
                # resource". Derived through the shared helper so the key
                # matches the one ``emit`` produces.
                from ...providers._iceberg_catalog import iceberg_bucket_name

                bucket = iceberg_bucket_name(binding)
                if bucket:
                    data.setdefault("google_storage_bucket", {}).setdefault(
                        safe_ident(f"{cid}_{bucket}"), {"name": bucket}
                    )
        return data

    def credential_env(self, env: Mapping[str, str]) -> Dict[str, str]:
        """The ``hashicorp/google`` provider reads the standard ``GOOGLE_*``
        environment (and Application Default Credentials) directly — no
        translation."""
        return {}

    def contract_data_changes(
        self, plan: Mapping[str, Any], contract: Mapping[str, Any], *, after_build: bool = False
    ) -> List[str]:
        """The columns that the saved plan's updates drop from live BigQuery tables
        (``gcp_columns.dropped_columns``), for the data-loss gate."""
        tables = self._module_tables(contract)
        return gcp_columns.dropped_columns(plan, tables, after_build=after_build)

    def _module_tables(self, contract: Mapping[str, Any]) -> Mapping[str, Mapping[str, Any]]:
        """The BigQuery tables the module writes for ``contract``, by name."""
        return self.emit(contract, enforce_sovereignty=False).get(gcp_columns.TABLE) or {}

    def replaced_layouts(
        self, plan: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
    ) -> List[ReplacedLayout]:
        """The live tables a plan replaces for a trigger, for the data-loss gate's message
        (``gcp_layout_trigger.replaced_layouts``)."""
        return gcp_layout_trigger.replaced_layouts(plan, self._module_tables(contract or {}))

    def known_layouts(
        self, plan: Mapping[str, Any], contract: Mapping[str, Any]
    ) -> Dict[str, KnownLayout]:
        """This product's tables a plan replaces only because the state holds no record of their
        partitioning or decimals (``gcp_layout_trigger.known_layouts``)."""
        return gcp_layout_trigger.known_layouts(plan, self._module_tables(contract))

    def unkept_layouts(
        self, plan: Mapping[str, Any], known: Mapping[str, KnownLayout]
    ) -> List[str]:
        """Which of those tables a plan does not keep (``gcp_layout_trigger.unkept_layouts``)."""
        return gcp_layout_trigger.unkept_layouts(plan, known)

    def discover_imports(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> List[ImportBlock]:
        """Brownfield ``tofu import`` candidates for each contract-declared GCP resource.

        Mirrors what :meth:`emit` produces; the apply engine calls
        ``tofu import`` for each block before ``tofu apply``. Imports
        that miss (the resource doesn't exist yet) are tolerated by
        ``_adopt_existing`` and left for ``tofu apply`` to create.

        Import IDs follow the ``hashicorp/google`` provider's documented
        identifiers:
          * ``google_bigquery_dataset`` — ``projects/{project}/datasets/{dataset}``
          * ``google_bigquery_table``   — ``projects/{project}/datasets/{dataset}/tables/{table}``
          * ``google_storage_bucket``   — ``{bucket}`` (provider defaults project)
          * ``google_pubsub_topic``     — ``projects/{project}/topics/{topic}``

        The project segment is read from what the provider itself reads
        (``TOFU_PROJECT_ENV``) at import time; when none is set, the id
        names no project.
        Returned blocks always use the ``{project}`` literal so a
        future caller-side project resolver can substitute the real
        project id; until then the placeholder is interpolated
        upstream by the apply engine's env (the placeholder ``_``
        is rejected by the provider, so we use the env-var lookup).

        REFERENCED containers are excluded: a shared dataset / bucket is a
        platform-owned pool, and ``tofu import``-ing it would adopt it into
        this product's state — re-owning infrastructure the contract
        explicitly declared it does not own (RFC file 4).
        """
        import os

        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        packaging = resolve_packaging(contract)
        project = next((os.environ[k] for k in TOFU_PROJECT_ENV if os.environ.get(k)), "")
        names = _bigquery_names(contract, cid)
        blocks: List[ImportBlock] = []
        seen: set[str] = set()

        def _add(address: str, resource_id: str) -> None:
            if address not in seen:
                seen.add(address)
                blocks.append(ImportBlock(to=address, id=resource_id))

        for exposure in contract.get("exposes") or []:
            binding = exposure.get("binding") or {}
            # Normalised through the shared cloud table, not a literal
            # ``== "gcp"``: ``platform: bigquery`` auto-detects as GCP and
            # emits, so it must be importable too or a brownfield apply tries
            # to create objects that already exist.
            if not is_cloud(binding, "gcp"):
                continue
            loc = binding.get("location") or {}
            placement = _placement(packaging, exposure)
            # Dispatch on the resolved target, exactly as ``emit`` does. This
            # block used to read the ``location`` keys directly, which is not
            # the same question: an Iceberg expose's bucket comes from
            # ``iceberg_bucket_name`` (where ``warehouse`` beats
            # ``location.bucket``), so a warehouse-only binding produced no
            # import at all and a binding carrying both produced an import for
            # the WRONG bucket — leaving `tofu apply` to 409 on a bucket that
            # already exists, the very failure ``_bq_table_name`` fixed for
            # tables.
            target = resolve_gcp_target(binding)
            dataset = loc.get("dataset") if target in (BIGQUERY_TABLE, BIGQUERY_VIEW) else None
            # The same fallback ``_emit_bigquery`` uses — an exposure with no
            # ``location.table`` still declares a table, named for its id.
            table = _bq_table_name(exposure, loc) if dataset else None
            if target is ICEBERG_STORAGE:
                from ...providers._iceberg_catalog import iceberg_bucket_name

                bucket = iceberg_bucket_name(binding)
            else:
                bucket = loc.get("bucket") if target is GCS_BUCKET else None
            topic = loc.get("topic") if target is PUBSUB_TOPIC else None

            if dataset:
                # ``_emit_bigquery`` puts the binding's project on the dataset
                # and table, so the import id must name the same project.
                bq_project = loc.get("project") or project
                ds_key = safe_ident(f"{cid}_{dataset}")
                ds_id = f"projects/{bq_project}/datasets/{dataset}" if bq_project else dataset
                if not placement.dataset_referenced:
                    _add(f"google_bigquery_dataset.{ds_key}", ds_id)
                if table:
                    tbl_key = names.table(loc.get("project"), dataset, table)
                    tbl_id = (
                        f"projects/{bq_project}/datasets/{dataset}/tables/{table}"
                        if bq_project
                        else f"{dataset}/{table}"
                    )
                    _add(f"google_bigquery_table.{tbl_key}", tbl_id)

            if bucket and not placement.bucket_referenced:
                bkt_key = safe_ident(f"{cid}_{bucket}")
                _add(f"google_storage_bucket.{bkt_key}", bucket)

            if topic:
                topic_key = safe_ident(f"{cid}_{topic}")
                topic_id = f"projects/{project}/topics/{topic}" if project else topic
                _add(f"google_pubsub_topic.{topic_key}", topic_id)

            if dataset and target in (BIGQUERY_TABLE, BIGQUERY_VIEW):
                # A Cloud KMS key ring and key cannot be deleted: after a destroy
                # they still exist, so a re-apply must adopt them, not 409.
                encryption = _gov.encryption_for(binding, _gov.dataset_location(loc))
                if encryption is not None and encryption.product_key:
                    kms_project = loc.get("project") or project
                    ident = _kms_ident(cid, dataset)
                    ring = _gov.product_key_ring(cid, dataset)
                    # The provider's documented import ids; without a project it
                    # takes the provider's own.
                    if kms_project:
                        ring_id = (
                            f"projects/{kms_project}/locations/{encryption.location}"
                            f"/keyRings/{ring}"
                        )
                        key_id = f"{ring_id}/cryptoKeys/{_gov.PRODUCT_KEY_NAME}"
                    else:
                        ring_id = f"{encryption.location}/{ring}"
                        key_id = f"{ring_id}/{_gov.PRODUCT_KEY_NAME}"
                    _add(f"google_kms_key_ring.{ident}", ring_id)
                    _add(f"google_kms_crypto_key.{ident}", key_id)

        return blocks

    def provider_block(self) -> Dict[str, Any]:
        """No static provider configuration — the ``hashicorp/google``
        provider self-configures from the environment."""
        return {}

    def reconcile_state(
        self, module: Dict[str, Any], state: Sequence[Mapping[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Patch ``module`` for datasets an older forge-cli applied; see
        :func:`reconcile_legacy_dataset_access`."""
        return reconcile_legacy_dataset_access(module, state)


#: BigQuery's basic dataset roles by the legacy name its access list reports.
_LEGACY_DATASET_ROLES = {
    "roles/bigquery.dataOwner": "OWNER",
    "roles/bigquery.dataEditor": "WRITER",
    "roles/bigquery.dataViewer": "READER",
}

#: IAM member prefix → the ``access`` entry field BigQuery files it under.
_ACCESS_FIELDS = {
    "user": "user_by_email",
    "serviceAccount": "user_by_email",
    "group": "group_by_email",
    "domain": "domain",
}

#: ``access`` entry fields that name something other than one principal.
_NON_PRINCIPAL_ACCESS_FIELDS = ("special_group", "iam_member", "view", "dataset", "routine")


def _access_principal(entry: Mapping[str, Any]) -> Optional[Tuple[str, str, str]]:
    """``(role, field, identity)`` for an entry the old emitter could have written."""
    if any(entry.get(field) for field in _NON_PRINCIPAL_ACCESS_FIELDS):
        return None
    named = [(f, entry.get(f)) for f in ("user_by_email", "group_by_email", "domain")]
    named = [(f, v) for f, v in named if v]
    if len(named) != 1 or not entry.get("role"):
        return None
    role = str(entry["role"])
    field, identity = named[0]
    return _LEGACY_DATASET_ROLES.get(role, role), field, str(identity).lower()


def _module_access_entry(entry: Mapping[str, Any]) -> Dict[str, Any]:
    """A state ``access`` entry as module JSON: its non-empty fields and blocks.

    Read from state, so every string is escaped as the renderer escapes contract
    text: nothing read back from the cloud can become an interpolation.
    """

    def escaped(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {k: escaped(v) for k, v in value.items()}
        if isinstance(value, list):
            return [escaped(v) for v in value]
        return _literal(value)

    return {k: escaped(v) for k, v in entry.items() if v not in (None, "", [], {})}


def _is_owner_entry(entry: Mapping[str, Any]) -> bool:
    """Whether an ``access`` entry gives the dataset's OWNER role (BigQuery's own name for it
    or the IAM role)."""
    role = str(entry.get("role") or "")
    return _LEGACY_DATASET_ROLES.get(role, role) == "OWNER"


def _access_label(entry: Mapping[str, Any]) -> str:
    """``READER group:readers@example.com``: the role and the principal of a state ``access`` entry."""
    principal = _access_principal(entry)
    if principal is None:
        return str(entry.get("role") or "")
    role, field, identity = principal
    prefix = {"user_by_email": "user", "group_by_email": "group", "domain": "domain"}
    return f"{role} {prefix[field]}:{identity}"


def reconcile_legacy_dataset_access(
    module: Dict[str, Any], state: Sequence[Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    """Revoke, once, the grants a dataset's old authoritative access list held.

    forge-cli 0.16.6 and earlier wrote a dataset's grants as its ``access`` list, which is
    authoritative: the provider replaced the dataset's whole ACL with it. Grants are
    ``google_bigquery_dataset_iam_member`` resources now (or, for a grant that names some
    of the exposes sharing a dataset, ``google_bigquery_table_iam_member`` ones), and the
    module no longer sets ``access``, which the provider keeps as Computed: an entry the
    old list held and no dataset member covers (a principal removed in the same change, a
    logical principal ``binding.principals`` now maps to another identity, or a grant that
    now names only some of the exposes) would stay on the dataset, unmanaged, and no later
    plan would show it (measured with provider 6.50.0; terraform-provider-google issue
    8165: removing every ``access`` block plans nothing).

    A dataset is one the old emitter applied when its state holds a non-empty ``access``
    that is that list and nothing else, and no dataset member yet names it:
    - A dataset this emitter creates reports BigQuery's default list, which holds the
      project special groups. The old emitter never wrote one, so an entry list with any
      special group is not the old list: that is a new dataset, or an adopted one whose
      other entries were granted by hand. Its list is left alone, the applying identity's
      OWNER entry included. This also covers a dataset that holds table members only (a
      grant scoped to some exposes of a shared dataset).
    - A dataset member means this emitter already applied the dataset. A table member does
      not: 0.16.6 wrote table members too, beside the old list.

    For such a dataset this sets the module's ``access`` for this one apply to the state's
    entries less those stale ones, so the provider revokes them; the member resources,
    which depend on the dataset, are created after it. The next run finds the member
    resources in state and leaves ``access`` unset again. Only entries of the old emitter's
    shape (a role and one user, group or domain) can be stale; special groups, views and
    routines are kept as they are. For that one apply the list is authoritative, as it was
    on every apply before: it is what state recorded at the last apply, so an entry added by
    hand since then is removed, as the old module removed it.

    An OWNER entry is never revoked, whatever the contract grants: state does not say which
    entry is the identity that applies, BigQuery refuses a dataset access list with no owner,
    and the old emitter's list always had one. Only the entries below owner (readers, writers)
    that no dataset member covers are revoked, and the report names the stale OWNER entries
    it left under ``kept`` so that the owner can remove them by hand. Nothing is ever added to
    the list. A list that would have no OWNER entry, which BigQuery cannot hold, is returned
    with ``"blocked": True`` for the caller to refuse.

    The revocation is once only for a dataset that gets a dataset member. A dataset with
    none (a contract with no grants, or only grants scoped to some exposes) keeps the list
    the old emitter wrote, so an entry someone adds by hand to it is revoked by the next
    apply too, as the old module revoked it on every apply. A dataset adopted from outside
    forge-cli whose list holds no special group cannot be told from an old list by its
    state and is read as one.

    Returns one record per dataset patched, with the entries revoked.
    """
    resources = module.get("resource") or {}
    datasets = resources.get("google_bigquery_dataset") or {}
    members = resources.get("google_bigquery_dataset_iam_member") or {}
    in_state = {
        str(r.get("name")): r
        for r in state
        if r.get("type") == "google_bigquery_dataset" and r.get("mode", "managed") == "managed"
    }
    # A dataset any dataset member already names has been applied by this emitter.
    migrated = {
        (r.get("values") or {}).get("dataset_id")
        for r in state
        if r.get("type") == "google_bigquery_dataset_iam_member"
    }
    reports: List[Dict[str, Any]] = []
    for name, body in datasets.items():
        if not isinstance(body, dict) or "access" in body or name not in in_state:
            continue
        values = in_state[name].get("values") or {}
        access = [e for e in values.get("access") or [] if isinstance(e, Mapping)]
        dataset_id = values.get("dataset_id")
        if not access or dataset_id in migrated:
            continue
        if any(entry.get("special_group") for entry in access):
            continue
        ref = tofu_ref(f"google_bigquery_dataset.{name}.dataset_id")
        desired: set[Tuple[str, str, str]] = set()
        for member in members.values():
            if not isinstance(member, Mapping) or member.get("dataset_id") != ref:
                continue
            head, _, identity = str(member.get("member") or "").partition(":")
            field = _ACCESS_FIELDS.get(head)
            role = _LEGACY_DATASET_ROLES.get(str(member.get("role")), str(member.get("role")))
            if field:
                desired.add((role, field, identity.lower()))
        stale = []
        for entry in access:
            principal = _access_principal(entry)
            if principal is not None and principal not in desired:
                stale.append(entry)
        if not stale:
            continue
        # An OWNER entry is never revoked here: state does not say which one is the identity that
        # applies, and BigQuery refuses a list with no owner. The notice names the ones kept.
        spared = [e for e in stale if _is_owner_entry(e)]
        doomed = [e for e in stale if e not in spared]
        if not doomed:
            continue
        remaining = [e for e in access if e not in doomed]
        report: Dict[str, Any] = {
            "dataset": dataset_id or name,
            "revoked": [_access_label(e) for e in doomed],
            "blocked": not any(_is_owner_entry(e) for e in remaining),
        }
        if spared:
            report["kept"] = [_access_label(e) for e in spared]
        if not report["blocked"]:
            body["access"] = [_module_access_entry(e) for e in remaining]
        reports.append(report)
    return reports


@dataclass(frozen=True)
class _BqGovernance:
    """What one BigQuery expose asks of retention, encryption and column access.

    Derived by ``gcp_governance`` (shared with ``fluid verify``); empty for every
    contract that declares none of them, whose emit is then what it was before.
    """

    retention: Optional[_gov.BqRetention] = None
    encryption: Optional[_gov.BqEncryption] = None
    tags: Tuple[_gov.TagGroup, ...] = ()
    row_policies: Tuple[_gov.RowPolicy, ...] = ()
    layout: _gov.BqLayout = _gov.BqLayout()


_NO_GOVERNANCE = _BqGovernance()

#: Targets whose emitters write the contract's access grants.
_GRANTED_TARGETS = frozenset({"bigquery_table", "bigquery_view", "gcs_bucket", "iceberg"})


def roles_by_permission(binding: Mapping[str, Any]) -> Optional[Mapping[str, str]]:
    """``{permission: role}`` of a grant on what ``binding`` names, ``None`` where the contract's
    access grants are not written."""
    target = resolve_gcp_target(binding)
    if target not in _GRANTED_TARGETS:
        return None
    return _GCS_PERMISSION_ROLES if target in _BUCKET_TARGETS else _BQ_TABLE_IAM_ROLES


#: The ones whose grants are made on a bucket.
_BUCKET_TARGETS = frozenset({"gcs_bucket", "iceberg"})


def _bigquery_governance(
    contract: Mapping[str, Any],
    exposure: Mapping[str, Any],
    index: int,
    cid: str,
    *,
    is_view: bool,
) -> _BqGovernance:
    """The governance one BigQuery expose declares; refuses what cannot be applied."""
    _gov.validate_bigquery_governance(contract, exposure, index, is_view=is_view)
    binding = exposure.get("binding") or {}
    loc = binding.get("location") or {}
    where = f"exposes[{_expose_id(exposure) or index}].binding"
    return _BqGovernance(
        retention=_gov.retention_for(exposure, index, is_view=is_view),
        encryption=_gov.encryption_for(binding, _gov.dataset_location(loc), where=where),
        tags=(
            ()
            if is_view
            else tuple(
                _gov.tag_groups(
                    contract,
                    exposure,
                    cid,
                    str(loc.get("dataset") or "default"),
                    _bq_table_name(exposure, loc),
                    index,
                )
            )
        ),
        row_policies=(
            ()
            if is_view
            else tuple(
                _gov.row_policies(contract, exposure, cid, _bq_table_name(exposure, loc), index)
            )
        ),
        layout=_gov.layout_for(exposure, index, is_view=is_view),
    )


def _service_agent_lookups(contract: Mapping[str, Any], cid: str) -> Dict[str, Dict[str, Any]]:
    """``data.google_bigquery_default_service_account`` for each product key.

    Mirrors :func:`_emit_bigquery_key` (same targets, same derivation), so every
    ``${data...email}`` the key's IAM member names is declared, and nothing else is.
    """
    lookups: Dict[str, Any] = {}
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") or {}
        if resolve_gcp_target(binding) not in (BIGQUERY_TABLE, BIGQUERY_VIEW):
            continue
        loc = binding.get("location") or {}
        try:
            encryption = _gov.encryption_for(binding, _gov.dataset_location(loc))
        except Exception:  # noqa: BLE001 — ``emit`` refuses it with the reason
            continue
        if encryption is None or not encryption.product_key:
            continue
        body: Dict[str, Any] = {}
        if loc.get("project"):
            body["project"] = loc["project"]
        lookups.setdefault(_kms_ident(cid, str(loc.get("dataset") or "default")), body)
    return {"google_bigquery_default_service_account": lookups} if lookups else {}


def _kms_ident(cid: str, dataset: str) -> str:
    """The resource-name stem of the product key for ``dataset`` (ring, key, IAM, lookup)."""
    return safe_ident(f"{cid}_{dataset}_kms")


def _emit_bigquery_key(
    resources: Dict[str, Any],
    encryption: Optional[_gov.BqEncryption],
    cid: str,
    dataset: str,
    loc: Mapping[str, Any],
    labels: Dict[str, str],
) -> Tuple[Optional[Any], List[str]]:
    """``(kms_key_name, depends_on)`` for the dataset and table; ``(None, [])`` for none.

    ``product``: a key ring and a crypto key in the dataset's location, with 90-day
    rotation, and ``roles/cloudkms.cryptoKeyEncrypterDecrypter`` on the key for the
    project's BigQuery service agent (``data.google_bigquery_default_service_account``,
    the provider's documented way to name it), which BigQuery encrypts and decrypts
    as. The dataset and table wait for that grant: BigQuery checks it can use the key
    when the table is created. An existing key is named as given; its owner grants
    the service agent.
    """
    if encryption is None:
        return None, []
    if not encryption.product_key:
        return encryption.kms, []
    ident = _kms_ident(cid, dataset)
    ring: Dict[str, Any] = {
        "name": _gov.product_key_ring(cid, dataset),
        "location": encryption.location,
    }
    if loc.get("project"):
        ring["project"] = loc["project"]
    resources.setdefault("google_kms_key_ring", {}).setdefault(ident, ring)
    resources.setdefault("google_kms_crypto_key", {}).setdefault(
        ident,
        {
            "name": _gov.PRODUCT_KEY_NAME,
            "key_ring": tofu_ref(f"google_kms_key_ring.{ident}.id"),
            "purpose": "ENCRYPT_DECRYPT",
            "rotation_period": _gov.KEY_ROTATION_PERIOD,
            "labels": labels,
        },
    )
    resources.setdefault("google_kms_crypto_key_iam_member", {}).setdefault(
        ident,
        {
            "crypto_key_id": tofu_ref(f"google_kms_crypto_key.{ident}.id"),
            "role": _gov.KMS_ENCRYPTER_ROLE,
            "member": TofuExpr(
                "serviceAccount:"
                + tofu_ref(f"data.google_bigquery_default_service_account.{ident}.email")
            ),
        },
    )
    return tofu_ref(f"google_kms_crypto_key.{ident}.id"), [
        f"google_kms_crypto_key_iam_member.{ident}"
    ]


def _emit_policy_tags(
    resources: Dict[str, Any],
    tags: Sequence[_gov.TagGroup],
    cid: str,
    dataset: str,
    table: str,
    loc: Mapping[str, Any],
) -> Dict[str, Any]:
    """The taxonomy, one policy tag per group and its readers; ``{column: tag name}``.

    The taxonomy (one per product and dataset, in the dataset's location, since a
    tag applies only to tables in its own location) has fine-grained access control
    on, so a column carrying one of its tags is readable only by a principal with
    ``roles/datacatalog.categoryFineGrainedReader`` on the tag. That role is granted,
    one ``google_data_catalog_policy_tag_iam_member`` each, to exactly the readers
    ``column_access`` derives; a denied principal gets an access error on the column
    (``SELECT * EXCEPT (...)`` still works for it).

    A masked group's tag also gets a data policy (``DATA_MASKING_POLICY`` with the rule's
    predefined expression), in the taxonomy's location, and the masked reader role on
    it for exactly the group's masked principals: they read the column masked.
    """
    if not tags:
        return {}
    taxonomy = safe_ident(f"{cid}_{dataset}_taxonomy")
    body: Dict[str, Any] = {
        "display_name": _gov.taxonomy_display_name(cid, dataset),
        "description": (
            f"Column-level access for the data product {cid} in dataset {dataset}, "
            "written by fluid apply from its column restrictions."
        ),
        "activated_policy_types": ["FINE_GRAINED_ACCESS_CONTROL"],
        "region": _gov.taxonomy_region(_gov.dataset_location(loc)),
    }
    if loc.get("project"):
        body["project"] = loc["project"]
    resources.setdefault("google_data_catalog_taxonomy", {}).setdefault(taxonomy, body)
    refs: Dict[str, Any] = {}
    for group in tags:
        resources.setdefault("google_data_catalog_policy_tag", {})[group.key] = {
            "taxonomy": tofu_ref(f"google_data_catalog_taxonomy.{taxonomy}.id"),
            "display_name": group.display_name,
            # The restrictions' own tags and labels ride here: a policy tag has no
            # labels of its own, and they must not be dropped.
            "description": f"{table}: {group.description}",
        }
        name = tofu_ref(f"google_data_catalog_policy_tag.{group.key}.name")
        for member in group.readers:
            resources.setdefault("google_data_catalog_policy_tag_iam_member", {})[
                _iam_key(group.key, member, role=_gov.FINE_GRAINED_READER_ROLE)
            ] = {
                "policy_tag": name,
                "role": _gov.FINE_GRAINED_READER_ROLE,
                "member": member,
            }
        if group.mask:
            _emit_data_policy(resources, group, name, body["region"], loc)
        for column in group.columns:
            refs[column] = name
    return refs


def _replaced_with_table(tbl_name: str) -> Dict[str, Any]:
    """The ``lifecycle`` of a resource BigQuery deletes with the table ``tbl_name``.

    Deleting a table deletes its row access policies and its IAM policy (BigQuery's
    row-level security introduction says so for the policies), and the table that
    replaces it starts with neither. ``tofu`` cannot see that in the same apply: the
    policy's ``table_id`` is the same string before and after, so it planned the
    policy as unchanged and the new table stood ungoverned until the next apply.
    ``replace_triggered_by`` recreates it with the table.

    It names the table's ``id``, not the table: a reference to the resource also
    fires on every in-place update, so a new label replaced every row access policy
    of the table, removals the data-loss gate refuses without ``--allow-data-loss``.
    The ``id`` keeps its value through an update and is unknown in the plan only
    when a new table is created, which is exactly a replacement. (``creation_time``
    would say the same, but ``tofu validate`` checks a ``replace_triggered_by``
    attribute against the schema of the resource that carries it, and a table IAM
    member has no ``creation_time``.) Measured with ``tofu`` 1.12 and
    terraform-provider-google 6.50 against ``tests/iac/_fake_bigquery.py``.
    """
    return {"replace_triggered_by": [f"google_bigquery_table.{tbl_name}.id"]}


def _emit_row_policies(
    names: BigQueryNames,
    policies: Sequence[_gov.RowPolicy],
    ref: _TableRef,
) -> None:
    """A ``google_bigquery_row_access_policy`` per row policy of the table, in ``names`` until
    every table's are known (``BigQueryNames.write_policies``).

    Each is recreated when the table is (:func:`_replaced_with_table`).
    """
    for policy in policies:
        row: Dict[str, Any] = {
            "dataset_id": ref.ds_ref,
            "table_id": tofu_ref(f"google_bigquery_table.{ref.tbl_name}.table_id"),
            "policy_id": policy.policy_id,
            "filter_predicate": policy.predicate,
            "grantees": list(policy.grantees),
            "lifecycle": _replaced_with_table(ref.tbl_name),
        }
        if ref.project:
            row["project"] = ref.project
        names.add_policy(policy.key, ref.project, ref.dataset, ref.table, row)


def _emit_data_policy(
    resources: Dict[str, Any],
    group: _gov.TagGroup,
    tag_name: Any,
    region: str,
    loc: Mapping[str, Any],
) -> None:
    """A masked group's data policy on its tag, and its masked readers."""
    dp_id = group.data_policy_id
    body: Dict[str, Any] = {
        "location": region,
        "data_policy_id": dp_id,
        "policy_tag": tag_name,
        "data_policy_type": "DATA_MASKING_POLICY",
        "data_masking_policy": {"predefined_expression": _gov.MASK_EXPRESSIONS[group.mask]},
    }
    if loc.get("project"):
        body["project"] = loc["project"]
    resources.setdefault("google_bigquery_datapolicy_data_policy", {})[dp_id] = body
    for member in group.masked_readers:
        iam: Dict[str, Any] = {
            "location": region,
            "data_policy_id": tofu_ref(
                f"google_bigquery_datapolicy_data_policy.{dp_id}.data_policy_id"
            ),
            "role": _gov.MASKED_READER_ROLE,
            "member": member,
        }
        if loc.get("project"):
            iam["project"] = loc["project"]
        resources.setdefault("google_bigquery_datapolicy_data_policy_iam_member", {})[
            _iam_key(dp_id, member, role=_gov.MASKED_READER_ROLE)
        ] = iam


def _iam_key(stem: str, member: str, *, role: str, scope: str = "") -> str:
    """A resource name for one role and member that no other member can share.

    ``safe_ident`` folds every character it cannot keep into ``_``, so
    ``group:data.eng@x``, ``group:data-eng@x`` and ``group:data_eng@x`` shared one
    name and the last written silently replaced the other two grants. The readable
    stem is kept and a hash of the exact role and member made unique, the pattern
    Terraform modules use for ``for_each`` keys over IAM lists (an md5 of
    member/resource/role; sha256 here). A ``scope`` (an IAM condition's expression) is part of
    the hash, so two members of one role that differ only in their condition are two resources.
    """
    payload = f"{role}\n{member}" + (f"\n{scope}" if scope else "")
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:10]
    return f"{safe_ident(f'{stem}_{member}')}_{digest}"


def _emit_dataset_iam(
    resources: Dict[str, Any],
    grants: Sequence[AccessGrant],
    ds_ref: Any,
    cid: str,
    dataset: str,
    loc: Mapping[str, Any],
    names: BigQueryNames,
) -> None:
    """One non-authoritative ``google_bigquery_dataset_iam_member`` per role and member.

    This was an authoritative ``access`` list on the dataset: it replaced every
    entry the dataset had (its default owners, the pipeline's own, any grant made
    elsewhere) with exactly the contract's, and it carried the contract's
    principals as written. A member resource adds its binding and leaves the rest,
    and its principal is the binding's mapped identity (``iac/principals.py``). The
    provider names the caveat: dataset IAM resources rewrite the access list without
    authorized-view entries, which forge-cli does not emit.

    The key holds the project only where the contract has a dataset of this name in two.
    """
    project = loc.get("project") or ""
    for role, grant in role_grants(grants, _BQ_TABLE_IAM_ROLES):
        member = _gcs_member(grant)
        body: Dict[str, Any] = {"dataset_id": ds_ref, "role": role, "member": member}
        if project:
            body["project"] = project
        key = _iam_key(f"{cid}_{dataset}_{role}", member, role=role)
        if names.in_two_projects(dataset):
            names.member_left(f"{gcp_addresses.DATASET_MEMBER}.{key}")
            stem = f"{cid}_{project}_{dataset}_{role}"
            key = _iam_key(stem, member, role=f"{project}\n{role}")
        resources.setdefault(gcp_addresses.DATASET_MEMBER, {})[key] = body


@dataclass(frozen=True)
class _TableRef:
    """How the IAM members written on one table address it."""

    ds_ref: Any
    tbl_name: str
    cid: str
    dataset: str
    table: str
    project: Optional[str] = None


def _emit_table_iam(
    resources: Dict[str, Any],
    grants: Sequence[AccessGrant],
    ref: _TableRef,
    names: BigQueryNames,
    *,
    owned: bool,
) -> None:
    """One non-authoritative ``google_bigquery_table_iam_member`` per role and member.

    A table (or view) member reaches that table alone, where a dataset member reaches
    every table of the dataset. BigQuery deletes a table's IAM policy with the table, so
    each member is recreated with it (:func:`_replaced_with_table`).

    The members of an owned dataset (``owned``) are keyed like its dataset members
    (:func:`_iam_key`: a hash, so principals that differ only in ``.``, ``-`` or ``_``
    keep one grant each), the hash covering the dataset and the table too, since dataset
    ``a_b`` with table ``c`` and dataset ``a`` with table ``b_c`` fold to one name. They
    name the binding's ``project``. The shared pool's members keep the key and the lack of
    a project they were applied with. Where the contract has a table of this name in two
    projects, the key and the member hold the project, in a pool too.
    """
    apart = names.in_two_projects(ref.dataset, ref.table)
    for role, grant in role_grants(grants, _BQ_TABLE_IAM_ROLES):
        member = _gcs_member(grant)
        body: Dict[str, Any] = {
            "dataset_id": ref.ds_ref,
            "table_id": tofu_ref(f"google_bigquery_table.{ref.tbl_name}.table_id"),
            "role": role,
            "member": member,
            "lifecycle": _replaced_with_table(ref.tbl_name),
        }
        stem = f"{ref.cid}_{ref.dataset}_{ref.table}_{role}"
        scope = f"{ref.dataset}\n{ref.table}\n{role}"
        key = _iam_key(stem, member, role=scope) if owned else safe_ident(f"{stem}_{member}")
        if ref.project and (owned or apart):
            body["project"] = ref.project
        if apart:
            names.member_left(f"{gcp_addresses.TABLE_MEMBER}.{key}")
            project = ref.project or ""
            stem = f"{ref.cid}_{project}_{ref.dataset}_{ref.table}_{role}"
            key = _iam_key(stem, member, role=f"{project}\n{scope}")
        resources.setdefault(gcp_addresses.TABLE_MEMBER, {})[key] = body


def _emit_bigquery(
    resources: Dict[str, Any],
    exposure: Mapping[str, Any],
    loc: Mapping[str, Any],
    schema: List[Mapping[str, Any]],
    cid: str,
    labels: Dict[str, str],
    names: BigQueryNames,
    *,
    is_view: bool,
    grants: _Placed,
    placement: _Placement = _LEGACY_PLACEMENT,
    governance: Optional[_BqGovernance] = None,
) -> None:
    """One BigQuery table or view, its dataset, and the grants written on them (``grants``)."""
    if not is_view:
        # Refused before anything is written: the same findings ``fluid validate``
        # reports (:func:`validate_bigquery_column_types`).
        _refuse_bq_column_types(_expose_id(exposure) or "?", schema)
    gov = governance or _NO_GOVERNANCE
    dataset = loc.get("dataset") or "default"
    table = _bq_table_name(exposure, loc)
    ds_name = safe_ident(f"{cid}_{dataset}")
    tbl_name = names.table(loc.get("project"), dataset, table)
    kms_key, kms_deps = _emit_bigquery_key(resources, gov.encryption, cid, dataset, loc, labels)

    if placement.dataset_referenced:
        # Shared pool dataset: looked up (see ``emit_data``), never created.
        # The grants move down to table level, and its default key stays its
        # owner's: only the table this product creates carries the key.
        ds_ref: Any = tofu_ref(f"data.google_bigquery_dataset.{ds_name}.dataset_id")
    else:
        dataset_body: Dict[str, Any] = {
            "dataset_id": dataset,
            "location": _gov.dataset_location(loc),
            "labels": labels,
        }
        # The binding's project, when it names one, goes on the resource. It was
        # ignored, so the project came only from the ambient environment and a
        # binding for one project could provision into another.
        if loc.get("project"):
            dataset_body["project"] = loc["project"]
        if kms_key is not None:
            dataset_body["default_encryption_configuration"] = {"kms_key_name": kms_key}
            dataset_body["depends_on"] = list(kms_deps)
        existing = resources.setdefault("google_bigquery_dataset", {}).setdefault(
            ds_name, dataset_body
        )
        if existing is not dataset_body and kms_key is not None:
            # A dataset another expose created first (an unkeyed view, say) still
            # takes the key: the default key must not depend on expose order.
            # ``refuse_mixed_dataset_encryption`` has made every key here agree.
            existing.setdefault("default_encryption_configuration", {"kms_key_name": kms_key})
            existing.setdefault("depends_on", list(kms_deps))
        ds_ref = tofu_ref(f"google_bigquery_dataset.{ds_name}.dataset_id")
        _emit_dataset_iam(resources, grants.dataset, ds_ref, cid, dataset, loc, names)

    body: Dict[str, Any] = {
        "dataset_id": ds_ref,
        "table_id": table,
        "labels": labels,
        # Let `tofu destroy` clean the table — the spike applies and destroys.
        "deletion_protection": False,
    }
    if loc.get("project"):
        body["project"] = loc["project"]
    if is_view:
        body["view"] = {"query": loc.get("query", ""), "use_legacy_sql": False}
    elif gov.tags:
        body["schema"] = _bq_schema_with_policy_tags(
            schema, _emit_policy_tags(resources, gov.tags, cid, dataset, table, loc)
        )
    elif schema:
        body["schema"] = _bq_schema(schema)
    if kms_key is not None and not is_view:
        # ForceNew in the provider: adding a key to a live table replaces it, which
        # the data-loss gate refuses without --allow-data-loss.
        body["encryption_configuration"] = {"kms_key_name": kms_key}
        body["depends_on"] = list(kms_deps)
    _lay_out_table(resources, body, tbl_name, gov)
    if not is_view:
        _decimal_parameters_marker(resources, body, cid, schema)
    resources.setdefault("google_bigquery_table", {})[tbl_name] = body
    table_ref = _TableRef(ds_ref, tbl_name, cid, dataset, table, loc.get("project"))
    _emit_row_policies(names, gov.row_policies, table_ref)

    # Table-level IAM replaces the dataset grants under shared mode: the same principals,
    # the same intent, the narrowest scope that still grants it (RFC §Security, "GCP
    # grants move to table level"). An owned dataset has them too, for a grant that names
    # only some of its exposes. The shared pool's members keep the key they were applied
    # with and name no project: changing either would replace every member already applied.
    owned = not placement.dataset_referenced
    _emit_table_iam(resources, grants.table, table_ref, names, owned=owned)

    # Cross-project access needs no new schema fields: declare the consumer
    # in ``accessPolicy.grants[]`` as
    # ``serviceAccount:consumer@other-project.iam.gserviceaccount.com`` (or map
    # a logical principal to it in ``binding.principals``) and it becomes a
    # ``google_bigquery_dataset_iam_member`` on the dataset, or a table member on each
    # table its ``resources`` name when they name only some of the dataset's exposes.
    # (``accessPolicy`` is
    # the schema-valid surface; ``metadata.policies`` also emits but fails
    # ``fluid validate`` — see ``iac/access.py``.)


def _lay_out_table(
    resources: Dict[str, Any], body: Dict[str, Any], tbl_name: str, gov: _BqGovernance
) -> None:
    """The table's partitioning and clustering (``gcp_governance.layout_for``).

    Clustering needs no replacement trigger: the provider updates it in place, and
    BigQuery reclusters only the data written after the change.
    """
    if gov.retention is not None or gov.layout.partition_field:
        _partition_table(resources, body, tbl_name, gov.layout.partition_field, gov.retention)
    if gov.layout.clustering:
        body["clustering"] = list(gov.layout.clustering)


def _partition_table(
    resources: Dict[str, Any],
    body: Dict[str, Any],
    tbl_name: str,
    field: Optional[str],
    retention: Optional[_gov.BqRetention],
) -> None:
    """Daily partitions on ``field`` (ingestion time without one), and the replace trigger.

    With ``retention`` each partition expires that long after its day: partition
    expiration, not ``expiration_time``, since a table TTL would delete the product.
    Without it ``expiration_ms`` is left out and the partitions never expire. See
    ``gcp_governance.partition_trigger_input`` for why the table's replacement is
    triggered by a ``terraform_data`` (the OpenTofu documentation's
    ``replace_triggered_by`` pattern for a plain value).
    """
    partitioning: Dict[str, Any] = {"type": _gov.PARTITION_TYPE}
    if retention is not None:
        partitioning["expiration_ms"] = retention.expiration_ms
    if field:
        partitioning["field"] = field
    body["time_partitioning"] = partitioning
    trigger = gcp_addresses.partition_trigger(tbl_name)
    resources.setdefault("terraform_data", {})[trigger] = {
        "input": _gov.partition_trigger_input(field)
    }
    _replace_triggered_by(body, trigger)


#: The value of the contract's decimal-parameters marker (:func:`_decimal_parameters_marker`).
#: It never changes: what the marker records is that it exists.
_DECIMAL_PARAMETERS_MARKER_INPUT = gcp_layout_trigger.DECIMAL_PARAMETERS_MARKER_INPUT


def _decimal_parameters_marker(
    resources: Dict[str, Any], body: Dict[str, Any], cid: str, schema: List[Any]
) -> None:
    """The contract's marker that its tables are written with decimal parameters.

    Until decimals carried a precision and scale, each one was written as a bare
    NUMERIC, which is NUMERIC(38,9). BigQuery cannot give an existing NUMERIC column a
    narrower one, and the provider plans that change in place, so the plan would pass
    the data-loss gate and the apply would fail. The marker is one ``terraform_data``
    per contract with a table; a table that declares a parameterised decimal names it
    in ``replace_triggered_by``. Created in a state written before it, the marker plans
    the replacement of those tables, once, which the gate refuses without
    ``--allow-data-loss``. Its value never changes, and a contract without decimals
    has it too, so the first decimal column of a live table does not create it: once
    applied, a new decimal column, a changed precision and a decimal made bare are
    in-place updates, and BigQuery refuses at apply what it cannot change in place.
    """
    marker = safe_ident(f"{cid}_decimal_parameters")
    resources.setdefault("terraform_data", {})[marker] = {
        "input": dict(_DECIMAL_PARAMETERS_MARKER_INPUT)
    }
    if any(_has_decimal_parameters(field) for field in _bq_fields(schema)):
        _replace_triggered_by(body, marker)


def _has_decimal_parameters(field: Mapping[str, Any]) -> bool:
    return "precision" in field or any(
        _has_decimal_parameters(sub) for sub in field.get("fields") or []
    )


def _replace_triggered_by(body: Dict[str, Any], trigger: str) -> None:
    """Replace the table when ``terraform_data.<trigger>`` is created or changes: the
    OpenTofu documentation's ``replace_triggered_by`` pattern for a plain value."""
    body.setdefault("lifecycle", {}).setdefault("replace_triggered_by", []).append(
        f"terraform_data.{trigger}"
    )


#: ``binding.format`` values marking an Iceberg-table expose. Matches the
#: Snowflake IaC emitter's set so the two providers agree on what Iceberg is.
_ICEBERG_FORMATS = ("iceberg", "iceberg_table")

# ── Target resolution — the ONE dispatch table ────────────────────────
#
# Every consumer that has to answer "which GCP resource does this exposure
# become?" — :meth:`GcpIacPlugin.emit`, :meth:`~GcpIacPlugin.emit_data`,
# :meth:`~GcpIacPlugin.discover_imports` and the validate-time gate
# :func:`validate_gcp_binding` — goes through :func:`resolve_gcp_target`.
# They MUST agree: emit and emit_data disagreeing leaves a ``${data.…}``
# reference with no declaration (``tofu validate``: "Reference to undeclared
# resource"); emit and discover_imports disagreeing makes a brownfield apply
# try to create a table that already exists; emit and the validator
# disagreeing either blocks a contract that would have worked or waves
# through one that emits nothing.

#: The GCP resource kinds an exposure can resolve to.
BIGQUERY_TABLE = "bigquery_table"
BIGQUERY_VIEW = "bigquery_view"
GCS_BUCKET = "gcs_bucket"
ICEBERG_STORAGE = "iceberg"
PUBSUB_TOPIC = "pubsub_topic"

#: ``binding.format`` spellings that name a GCP target outright, on GCP or where
#: no platform is named (:func:`resolve_gcp_target`). These are the five this
#: emitter has always dispatched on.
_FORMAT_TARGETS: Dict[str, str] = {
    "bigquery_table": BIGQUERY_TABLE,
    "bigquery_view": BIGQUERY_VIEW,
    "gcs_bucket": GCS_BUCKET,
    "pubsub_topic": PUBSUB_TOPIC,
    **{fmt: ICEBERG_STORAGE for fmt in _ICEBERG_FORMATS},
}

#: ``binding.format`` values that describe an *access surface* or a store this
#: emitter does not own, rather than a GCP container. Emitting no
#: ``hashicorp/google`` resource for one of these is correct, so
#: :func:`validate_gcp_binding` stays quiet about them instead of reporting a
#: no-op. Everything else that resolves to nothing IS a no-op and is reported.
_NO_GCP_CONTAINER_FORMATS = frozenset(
    {
        # Consumer-served API ports — no infrastructure to declare.
        "http_api",
        "grpc_api",
        # Kafka: self-managed or Confluent, not Pub/Sub (which has its own
        # ``pubsub_topic`` format).
        "kafka_topic",
        # Stores on another platform, or a GCP one this emitter does not
        # provision yet (Cloud SQL / AlloyDB). Named explicitly so adding
        # support later is a deletion from this set, not a hunt.
        "snowflake_table",
        "snowflake_view",
        "s3_file",
        "athena_table",
        "glue_table",
        "redshift_table",
        "redshift_serverless",
        "redshift_external_schema",
        "postgres_table",
        "pgvector_table",
    }
)


#: ``binding.location`` key → (target, service label), in the precedence
#: :func:`resolve_gcp_target` applies. The resolver ITERATES this, and
#: :func:`validate_gcp_binding` renders the labels into its remediation text,
#: so what the message tells the user to add cannot drift from what the
#: resolver actually reads. A key naming no container the emitter can build
#: does not belong here: ``subscription``, for instance, supplies no topic
#: name, and inferring Pub/Sub from it made ``_emit_pubsub`` fall back to a
#: fabricated ``<contract>-topic`` that appears nowhere in the contract.
_GCP_LOCATION_TARGETS = (
    ("dataset", BIGQUERY_TABLE, "BigQuery"),
    ("bucket", GCS_BUCKET, "Cloud Storage"),
    ("topic", PUBSUB_TOPIC, "Pub/Sub"),
)


def _normalized_format(binding: Mapping[str, Any]) -> str:
    """``binding.format``, lower-cased and stripped — the one spelling rule.

    Every comparison against a format literal goes through this. A raw
    ``binding.get("format") == "gcs_bucket"`` next to a table lookup that
    normalises is the drift this module exists to remove.
    """
    return str(binding.get("format") or "").strip().lower()


def resolve_gcp_target(binding: Mapping[str, Any]) -> Optional[str]:
    """The GCP resource kind ``binding`` resolves to, or ``None``.

    The platform decides first, as in the AWS and Snowflake emitters: a binding on
    another one is nothing here, whatever its ``format``. A local Iceberg table with
    a ``location.bucket`` got a Cloud Storage bucket of that name. Then
    :func:`_named_target` reads the format and the location.
    """
    if not isinstance(binding, Mapping) or names_another_platform(binding, "gcp"):
        return None
    return _named_target(binding)


def _named_target(binding: Mapping[str, Any]) -> Optional[str]:
    """What the format and the location of ``binding`` name on GCP, on any platform.

    For the question who shares a bucket (:func:`_exposes_by_container`): another engine's
    table can lie in a bucket this module grants on. What this module writes is
    :func:`resolve_gcp_target`'s.

    1. An explicit GCP ``binding.format`` (:data:`_FORMAT_TARGETS`) wins —
       except an Iceberg expose with no derivable bucket, which resolves to
       nothing because :func:`_emit_iceberg_storage` would emit nothing for
       it. Resolving it to a target anyway would make this function disagree
       with the emitter, which is the one thing it exists to prevent.
    2. Otherwise, for a GCP-platform binding, the ``location`` shape decides
       (:data:`_GCP_LOCATION_TARGETS`).
    3. Nothing → ``None``, and :func:`validate_gcp_binding` explains why.

    Step 2 is what stops a ``platform: gcp`` exposure whose ``format`` is
    absent, or is the schema-valid ``gcs_file`` (which is *not* one of the
    five spellings this emitter grew), from silently emitting nothing.
    """
    target = _FORMAT_TARGETS.get(_normalized_format(binding))
    if target is ICEBERG_STORAGE:
        from ...providers._iceberg_catalog import iceberg_bucket_name

        return ICEBERG_STORAGE if iceberg_bucket_name(binding) else None
    if target:
        return target
    if not is_cloud(binding, "gcp"):
        return None
    loc = binding.get("location") or {}
    if not isinstance(loc, Mapping):
        return None
    for key, shape_target, _service in _GCP_LOCATION_TARGETS:
        if loc.get(key):
            return shape_target
    return None


def bigquery_table_name(exposure: Mapping[str, Any]) -> Optional[str]:
    """The table this module declares for ``exposure``, or ``None`` when its binding is not a
    BigQuery table: ``binding.location.table``, else the expose id (:func:`_bq_table_name`)."""
    binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
    if not isinstance(binding, Mapping) or resolve_gcp_target(binding) != BIGQUERY_TABLE:
        return None
    location = binding.get("location")
    return _bq_table_name(exposure, location if isinstance(location, Mapping) else {})


def governs_bigquery_table(exposure: Mapping[str, Any], index: int = 0) -> bool:
    """Whether ``exposure`` is a BigQuery table this module declares row access policies or
    column policy tags on: its row filters, its column restrictions. A rebuild of the table
    with CREATE OR REPLACE TABLE drops both. ``index`` is the expose's place in
    ``exposes[]``, which the policy readers name in their errors. A policy they refuse counts:
    the apply refuses it too, and a caller that has to decide keeps the table governed."""
    binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
    if not isinstance(binding, Mapping) or resolve_gcp_target(binding) != BIGQUERY_TABLE:
        return False
    try:
        return bool(
            restrictions_for(exposure, index)
            or row_filters_for(exposure, index, dialect="bigquery")
        )
    except Exception:  # noqa: BLE001 - malformed, so refused at apply; keep it governed
        return True


#: ``binding.format`` → the ``binding.location`` key that format's container
#: needs. A format here names a GCP container outright, so a location that
#: omits the key is a contract error, not a matter of taste. ``gcs_file`` is
#: the schema-valid GCS spelling; the emitter's own ``gcs_bucket`` /
#: ``bigquery_table`` / ``pubsub_topic`` spellings resolve through
#: :data:`_FORMAT_TARGETS` and never reach the gate.
_FORMAT_REQUIRES_LOCATION_KEY = {"gcs_file": "bucket"}


def validate_gcp_binding(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """Validate-time gate for GCP exposures — the loud half of the emitter.

    :meth:`GcpIacPlugin.emit` is pure and emit-when-derivable: an exposure it
    cannot resolve to a GCP resource produces nothing rather than something
    broken. Right for an emitter, silent on its own — the user gets an empty
    module and learns nothing until ``fluid apply`` has no table to write to.
    Same shape as ``confluent.validate_confluent_binding`` and
    ``iac.iceberg_validation``: the emitter stays quiet, the validator
    explains.

    Both halves resolve through :func:`resolve_gcp_target`, so this can neither
    block a contract that would have emitted nor wave through one that emits
    nothing — the failure mode a second, hand-mirrored dispatch table here
    would reintroduce.

    **Error vs warning.** ``fluid validate`` runs for EVERY contract, including
    ones that never reach ``fluid generate iac``, so a hard error here stops a
    pipeline that a mere reporting gap would not. Only a format that *names* a
    GCP container while omitting the location key that container needs
    (:data:`_FORMAT_REQUIRES_LOCATION_KEY`) is unambiguously broken and errors.
    Everything else — a generic file format, or no format at all — warns: since
    #546 the empty module is itself a hard ``generate_iac_empty_module``
    failure at the stage that actually needs the resource, so the loud stop is
    already in the right place and this only has to explain it early.

    Scoped to exposures whose ``binding.platform`` is GCP: a format-only
    binding (no platform) is a different contract error, and the JSON-schema
    check already names it. Iceberg exposes are left to
    ``iac.iceberg_validation``, which owns a more specific message for the
    same input. It also reports the column types of each BigQuery table
    (:func:`validate_bigquery_column_types`). Returns ``(errors, warnings)``.
    """
    errors: List[str] = []
    warnings: List[str] = []
    for exposure in contract.get("exposes") or []:
        if not isinstance(exposure, Mapping):
            continue
        binding = exposure.get("binding") or {}
        if not is_cloud(binding, "gcp") or resolve_gcp_target(binding) is not None:
            continue
        eid = exposure.get("exposeId") or exposure.get("id") or "?"
        fmt = str(binding.get("format") or "").strip().lower()
        if fmt in _NO_GCP_CONTAINER_FORMATS:
            # No ``hashicorp/google`` resource exists for this port by design.
            continue
        if fmt in _ICEBERG_FORMATS:
            # An Iceberg expose with no derivable bucket — ``iceberg_validation``
            # reports it, naming the specific prerequisite that is missing.
            # Two errors for one cause would read as two problems.
            continue
        got = (
            f"binding.format is '{binding.get('format')}'"
            if fmt
            else "it declares no binding.format"
        )
        keys = ", ".join(f"{key} ({service})" for key, _target, service in _GCP_LOCATION_TARGETS)
        required = _FORMAT_REQUIRES_LOCATION_KEY.get(fmt)
        missing = (
            f"binding.location has no '{required}' key"
            if required
            else f"binding.location names none of {keys}"
        )
        message = (
            f"expose '{eid}': platform=gcp resolves to no GCP resource — {got} and "
            f"{missing}. `fluid generate iac` and `fluid apply` would emit nothing for "
            f"this port. Add the binding.location key for the container it lives in."
        )
        if _FORMAT_REQUIRES_LOCATION_KEY.get(fmt):
            errors.append(message)
        else:
            warnings.append(message)
    # The column types of each BigQuery table: what the emitter refuses, or writes
    # as another type.
    type_errors, type_warnings = validate_bigquery_column_types(contract)
    return errors + type_errors, warnings + type_warnings


def _bigquery_names(contract: Mapping[str, Any], cid: str) -> BigQueryNames:
    """The names of the module's tables, from every expose that is written as one."""
    names = BigQueryNames(cid)
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") or {}
        if resolve_gcp_target(binding) in (BIGQUERY_TABLE, BIGQUERY_VIEW):
            loc = binding.get("location") or {}
            dataset = loc.get("dataset") or "default"
            names.add_table(loc.get("project"), dataset, _bq_table_name(exposure, loc))
    return names


def _bq_table_name(exposure: Mapping[str, Any], loc: Mapping[str, Any]) -> str:
    """The BigQuery table id an exposure emits under.

    Shared by :func:`_emit_bigquery` and :meth:`GcpIacPlugin.discover_imports`
    so the import block addresses the table the emitter actually declares —
    they disagreed while only the emitter fell back to the exposeId, which
    left a contract with no ``location.table`` un-importable and so
    un-adoptable on brownfield apply.
    """
    return loc.get("table") or loc.get("view") or exposure.get("exposeId") or "table"


def _emit_iceberg_storage(
    resources: Dict[str, Any],
    binding: Mapping[str, Any],
    loc: Mapping[str, Any],
    cid: str,
    labels: Dict[str, str],
    *,
    grants: Sequence[AccessGrant],
    placement: _Placement = _LEGACY_PLACEMENT,
) -> None:
    """Emit the GCS bucket backing a BigQuery Iceberg table.

    dbt materializes BigQuery Iceberg through ``catalogs.yml`` with
    ``catalog_type: biglake_metastore``. Its documentation is explicit that
    the metastore itself needs no setup because it is built into BigQuery, so
    the one prerequisite dbt names and does not create is the storage bucket.

    The bucket name comes from the shared
    :func:`~fluid_build.providers._iceberg_catalog.iceberg_bucket_name`, whose
    sibling :func:`~fluid_build.providers._iceberg_catalog.iceberg_storage_uri`
    produces the exact ``gs://`` URI the dbt emitter writes into
    ``external_volume``. Both derive from the same binding, so dbt cannot end
    up pointed at a bucket ``fluid apply`` never created.

    Before this, an ``iceberg`` expose on a GCP binding emitted nothing at all:
    the dispatch only handled bigquery_table/view, gcs_bucket and pubsub_topic.
    """
    from ...providers._iceberg_catalog import iceberg_bucket_name

    bucket = iceberg_bucket_name(binding)
    if not bucket:
        # Nothing derivable, so there is no bucket to create. The dbt side
        # skips the integration for the same reason.
        return
    # Reuse the GCS emitter so bucket settings, labels and access-grant IAM
    # stay identical to a plain gcs_bucket expose. It reads ``bucket`` from
    # the location, so pass a view with the derived name resolved.
    # A declared ``path`` means this product owns a PREFIX of the warehouse,
    # not the bucket. Sharing one warehouse root across products namespaced
    # by prefix is the normal Iceberg convention, so whole-bucket
    # force_destroy would let one product's destroy take another's data with
    # it. The owned-bucket case (no path) keeps the default.
    _emit_gcs(
        resources,
        {**loc, "bucket": bucket},
        cid,
        labels,
        grants=grants,
        placement=placement,
        prefix_only=bool(str(loc.get("path") or "").strip("/")),
    )


def _emit_gcs(
    resources: Dict[str, Any],
    loc: Mapping[str, Any],
    cid: str,
    labels: Dict[str, str],
    *,
    grants: Sequence[AccessGrant],
    placement: _Placement = _LEGACY_PLACEMENT,
    prefix_only: bool = False,
) -> None:
    """Emit the exposure's Cloud Storage bucket and its access-grant IAM.

    ``prefix_only`` says this product owns a PREFIX of the bucket rather than
    the bucket — see the ``force_destroy`` comment below. It defaults to False
    so an explicit ``format: gcs_bucket`` expose, which names the bucket
    itself as the port, keeps declaring ownership.
    """
    bucket = loc.get("bucket") or f"{cid}-bucket"
    bkt_res = safe_ident(f"{cid}_{bucket}")
    if placement.bucket_referenced:
        # Shared pool bucket: looked up (see ``emit_data``), never created —
        # and notably carrying no ``force_destroy``, which on a pool would
        # let one tenant's `tofu destroy` empty every tenant's objects.
        bkt_ref: Any = tofu_ref(f"data.google_storage_bucket.{bkt_res}.name")
    else:
        bucket_body: Dict[str, Any] = {
            "name": bucket,
            "location": loc.get("region") or loc.get("location") or "US",
            "uniform_bucket_level_access": True,
            "labels": labels,
        }
        # ``force_destroy`` overrides GCS's refusal to delete a non-empty
        # bucket, so it is only safe on a bucket this product OWNS. The caller
        # decides that, because ownership is a property of the exposure's
        # kind, not of the location: ``format: gcs_bucket`` names the bucket
        # itself as the port, while an Iceberg warehouse or a file-ish expose
        # that merely cites a ``bucket`` owns a PREFIX of a root that is
        # conventionally shared between products. Setting the flag here, in
        # one place, is what keeps the two from drifting apart.
        if not prefix_only:
            bucket_body["force_destroy"] = True
        resources.setdefault("google_storage_bucket", {})[bkt_res] = bucket_body
        bkt_ref = tofu_ref(f"google_storage_bucket.{bkt_res}.name")
    # Access grants → additive bucket IAM members (mirrors the retired
    # native `iam.bind_gcs_bucket`).
    condition = (
        _object_prefix_condition(bucket, loc.get("path")) if placement.bucket_referenced else None
    )
    bucket_grants = role_grants(grants, _GCS_PERMISSION_ROLES)
    if bucket_grants and placement.bucket_referenced and condition is None:
        # SECURITY: bucket IAM on GCS is bucket-scoped. Without a prefix
        # condition the member reads every tenant's objects in the pool —
        # the grant silently degrades to exactly what shared mode exists to
        # prevent. Fail closed rather than emit an unconditioned member;
        # same discipline as the resolver's ``pool-required``. Note this
        # also catches a path of ``"/"`` or whitespace, which normalises
        # away to an empty prefix and would look scoped to a reviewer.
        raise PackagingError(
            "shared-bucket-requires-path",
            f"bucket {bucket!r} is shared (pool) and the contract grants "
            "access to it, but the binding declares no usable `location.path` — a "
            "bucket-level IAM grant on a pool would reach every other tenant's "
            "objects. Add a `location.path` prefix, or declare the bucket "
            "`isolated` if this product really owns it.",
        )
    for role, grant in bucket_grants:
        member = _gcs_member(grant)
        member_body: Dict[str, Any] = {
            "bucket": bkt_ref,
            "role": role,
            "member": member,
        }
        if condition:
            # A pool holds one member per path, so the key carries the condition: two exposes
            # of one principal and role would otherwise write one resource, the last prefix.
            name = _iam_key(
                f"{cid}_{bucket}_{role}", member, role=role, scope=condition["expression"]
            )
            member_body["condition"] = condition
        else:
            name = safe_ident(f"{cid}_{bucket}_{role}_{member}")
        resources.setdefault("google_storage_bucket_iam_member", {})[name] = member_body


def _emit_pubsub(
    resources: Dict[str, Any], loc: Mapping[str, Any], cid: str, labels: Dict[str, str]
) -> None:
    topic = loc.get("topic") or f"{cid}-topic"
    topic_res = safe_ident(f"{cid}_{topic}")
    body: Dict[str, Any] = {"name": topic, "labels": labels}
    # The binding's region is where the topic's messages may be stored:
    # hashicorp/google ``google_pubsub_topic.message_storage_policy``
    # (``allowed_persistence_regions``). It was dropped, so a topic bound to
    # europe-west1 under an EU-only sovereignty block passed validate and
    # stored messages wherever Pub/Sub chose. The GCP sovereignty hook reads
    # the same field back (``resource_placements``).
    region = loc.get("region") or loc.get("location")
    if region:
        body["message_storage_policy"] = {"allowed_persistence_regions": [str(region)]}
    resources.setdefault("google_pubsub_topic", {})[topic_res] = body
    subscription = loc.get("subscription")
    if subscription:
        resources.setdefault("google_pubsub_subscription", {})[
            safe_ident(f"{cid}_{subscription}")
        ] = {
            "name": subscription,
            "topic": tofu_ref(f"google_pubsub_topic.{topic_res}.name"),
            "labels": labels,
        }


def _action_labels(action: Mapping[str, Any], base_labels: Mapping[str, str]) -> Dict[str, str]:
    """The action's own labels with the contract's attribution labels over them."""
    own = action.get("labels")
    return {**(own if isinstance(own, Mapping) else {}), **base_labels}


def _emit_from_actions(
    resources: Dict[str, Any],
    actions: Iterable[Mapping[str, Any]],
    cid: str,
    base_labels: Mapping[str, str],
) -> None:
    """Translate the planner's schedule / event ops into ``hashicorp/google`` resources.

    The planner interprets the loose ``execution.trigger`` surface into
    structured ``run.*`` / ``scheduler.*`` / ``ps.*`` / ``composer.*`` ops;
    this maps each to its declarative resource. ``composer.trigger_dag``
    (kicking off a one-off run) has no declarative form and is skipped.
    """
    for action in actions or []:
        if not isinstance(action, Mapping):
            continue
        op = action.get("op")
        if op == "run.ensure_service":
            _emit_cloud_run(resources, action, cid, base_labels)
        elif op == "scheduler.ensure_job":
            _emit_cloud_scheduler(resources, action, cid)
        elif op == "ps.ensure_topic":
            _emit_planned_topic(resources, action, cid, base_labels)
        elif op == "ps.ensure_subscription":
            _emit_planned_subscription(resources, action, cid, base_labels)
        elif op == "iam.bind_bq_table":
            _emit_bq_table_iam(resources, action, cid)
        elif op == "composer.deploy_dag":
            _emit_composer_dag(resources, action, cid)


def _emit_cloud_run(
    resources: Dict[str, Any],
    action: Mapping[str, Any],
    cid: str,
    base_labels: Mapping[str, str],
) -> None:
    """``run.ensure_service`` → ``google_cloud_run_v2_service``."""
    name = action.get("service_name")
    region = action.get("region")
    image = action.get("image")
    if not (name and region and image):
        return
    container: Dict[str, Any] = {
        "image": image,
        "resources": {
            "limits": {
                "cpu": str(action.get("cpu", "1")),
                "memory": str(action.get("memory", "512Mi")),
            }
        },
    }
    env = [
        {"name": str(k), "value": str(v)} for k, v in sorted((action.get("env_vars") or {}).items())
    ]
    if env:
        container["env"] = env
    template: Dict[str, Any] = {
        "containers": [container],
        "scaling": {
            "min_instance_count": int(action.get("min_instances", 0)),
            "max_instance_count": int(action.get("max_instances", 1)),
        },
        "max_instance_request_concurrency": int(action.get("concurrency", 1)),
    }
    if action.get("timeout"):
        template["timeout"] = f"{action['timeout']}s"
    if action.get("service_account"):
        template["service_account"] = action["service_account"]
    if action.get("vpc_connector"):
        template["vpc_access"] = {"connector": action["vpc_connector"]}
    body: Dict[str, Any] = {
        "name": name,
        "location": region,
        # The spike applies and destroys — let `tofu destroy` clean up.
        "deletion_protection": False,
        "template": template,
    }
    body["labels"] = _action_labels(action, base_labels)
    resources.setdefault("google_cloud_run_v2_service", {})[safe_ident(f"{cid}_{name}")] = body


def _emit_cloud_scheduler(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``scheduler.ensure_job`` → ``google_cloud_scheduler_job``."""
    name = action.get("job_name")
    schedule = action.get("schedule")
    http = (action.get("target") or {}).get("http_target") or {}
    uri = http.get("uri")
    if not (name and schedule and uri):
        return
    http_target: Dict[str, Any] = {"uri": uri, "http_method": http.get("http_method", "POST")}
    if http.get("headers"):
        http_target["headers"] = http["headers"]
    if http.get("body"):
        http_target["body"] = http["body"]
    oidc = http.get("oidc_token") or {}
    if oidc.get("service_account_email"):
        token = {"service_account_email": oidc["service_account_email"]}
        if oidc.get("audience"):
            token["audience"] = oidc["audience"]
        http_target["oidc_token"] = token
    body: Dict[str, Any] = {"name": name, "schedule": schedule, "http_target": http_target}
    if action.get("location"):
        body["region"] = action["location"]
    if action.get("timezone"):
        body["time_zone"] = action["timezone"]
    if action.get("description"):
        body["description"] = action["description"]
    if action.get("attempt_deadline"):
        body["attempt_deadline"] = action["attempt_deadline"]
    retry = action.get("retry_config")
    if isinstance(retry, Mapping):
        kept = {k: v for k, v in retry.items() if v is not None}
        if kept:
            body["retry_config"] = kept
    resources.setdefault("google_cloud_scheduler_job", {})[safe_ident(f"{cid}_{name}")] = body


def _emit_planned_topic(
    resources: Dict[str, Any],
    action: Mapping[str, Any],
    cid: str,
    base_labels: Mapping[str, str],
) -> None:
    """``ps.ensure_topic`` → ``google_pubsub_topic`` (the event-trigger topic)."""
    topic = action.get("topic")
    if not topic:
        return
    body: Dict[str, Any] = {"name": topic}
    body["labels"] = _action_labels(action, base_labels)
    if action.get("message_retention_duration"):
        body["message_retention_duration"] = action["message_retention_duration"]
    resources.setdefault("google_pubsub_topic", {}).setdefault(safe_ident(f"{cid}_{topic}"), body)


def _emit_planned_subscription(
    resources: Dict[str, Any],
    action: Mapping[str, Any],
    cid: str,
    base_labels: Mapping[str, str],
) -> None:
    """``ps.ensure_subscription`` → ``google_pubsub_subscription`` (push to Cloud Run)."""
    subscription = action.get("subscription")
    topic = action.get("topic")
    if not (subscription and topic):
        return
    topic_res = safe_ident(f"{cid}_{topic}")
    body: Dict[str, Any] = {
        "name": subscription,
        "topic": tofu_ref(f"google_pubsub_topic.{topic_res}.id"),
    }
    if action.get("ack_deadline_seconds"):
        body["ack_deadline_seconds"] = int(action["ack_deadline_seconds"])
    if action.get("message_retention_duration"):
        body["message_retention_duration"] = action["message_retention_duration"]
    if action.get("retain_acked_messages") is not None:
        body["retain_acked_messages"] = bool(action["retain_acked_messages"])
    if action.get("filter"):
        body["filter"] = action["filter"]
    body["labels"] = _action_labels(action, base_labels)
    push = action.get("push_config") or {}
    if push.get("push_endpoint"):
        push_config: Dict[str, Any] = {"push_endpoint": push["push_endpoint"]}
        if push.get("attributes"):
            push_config["attributes"] = push["attributes"]
        oidc = push.get("oidc_token") or {}
        if oidc.get("service_account_email"):
            token = {"service_account_email": oidc["service_account_email"]}
            if oidc.get("audience"):
                token["audience"] = oidc["audience"]
            push_config["oidc_token"] = token
        body["push_config"] = push_config
    dlp = action.get("dead_letter_policy")
    if isinstance(dlp, Mapping) and dlp.get("dead_letter_topic"):
        body["dead_letter_policy"] = {
            "dead_letter_topic": dlp["dead_letter_topic"],
            "max_delivery_attempts": int(dlp.get("max_delivery_attempts", 5)),
        }
    resources.setdefault("google_pubsub_subscription", {})[
        safe_ident(f"{cid}_{subscription}")
    ] = body


def _module_table(
    resources: Mapping[str, Any], cid: str, dataset: Any, table: Any
) -> Optional[str]:
    """The name of this module's ``google_bigquery_table`` for ``dataset.table``, if any.

    Looked for in what :func:`_emit_bigquery` wrote, by the dataset it named and the
    table, so a planned grant on another product's table is never tied to this one.
    """
    ds_name = safe_ident(f"{cid}_{dataset}")
    refs = [tofu_ref(f"data.google_bigquery_dataset.{ds_name}.dataset_id")]
    owned = (resources.get("google_bigquery_dataset") or {}).get(ds_name) or {}
    if owned.get("dataset_id") == dataset:
        refs.append(tofu_ref(f"google_bigquery_dataset.{ds_name}.dataset_id"))
    for name, body in (resources.get("google_bigquery_table") or {}).items():
        if body.get("table_id") == table and body.get("dataset_id") in refs:
            return name
    return None


def _emit_bq_table_iam(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``iam.bind_bq_table`` → ``google_bigquery_table_iam_member`` (table-scoped IAM).

    Dataset-level IAM is folded into the dataset ``access`` block by the
    ``exposes[]`` walk; this adds the finer table-level grants. A grant on a
    table this module declares is recreated with it (:func:`_replaced_with_table`).
    """
    dataset = action.get("dataset")
    table = action.get("table")
    if not (dataset and table):
        return
    tbl_name = _module_table(resources, cid, dataset, table)
    action_grants = grants_from_legacy_policies(action.get("policies"))
    for role, grant in role_grants(action_grants, _BQ_TABLE_IAM_ROLES):
        member = _gcs_member(grant)
        name = safe_ident(f"{cid}_{dataset}_{table}_{role}_{member}")
        body: Dict[str, Any] = {
            "dataset_id": dataset,
            "table_id": table,
            "role": role,
            "member": member,
        }
        if tbl_name is not None:
            body["lifecycle"] = _replaced_with_table(tbl_name)
        resources.setdefault("google_bigquery_table_iam_member", {})[name] = body


def _emit_composer_dag(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``composer.deploy_dag`` → ``google_storage_bucket_object`` (the DAG file).

    A Composer environment's DAG bucket is auto-named and not derivable
    from the contract — the operator supplies it via the trigger's
    ``dag_gcs_bucket`` property. Without it (or a rendered DAG) the deploy
    cannot be declarative and the op is skipped.
    """
    bucket = action.get("dag_bucket")
    dag_id = action.get("dag_id")
    content = action.get("dag_content")
    if not (bucket and dag_id and content):
        return
    resources.setdefault("google_storage_bucket_object", {})[safe_ident(f"{cid}_dag_{dag_id}")] = {
        "name": f"dags/{dag_id}.py",
        "bucket": bucket,
        "content": content,
    }
