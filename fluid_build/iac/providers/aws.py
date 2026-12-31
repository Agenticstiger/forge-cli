# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""AWS IaC plugin — FLUID contract → Glue + S3 + Kinesis + Redshift ``.tf.json``.

Translates AWS-bound exposures into a Glue catalog database + table (the
Iceberg-on-S3 mesh interface Athena reads natively), the backing S3 bucket,
Kinesis data streams, and Redshift Serverless namespaces + workgroups + a
``CREATE EXTERNAL SCHEMA`` bridge so Redshift queries the same Glue catalog
via Spectrum. A pure function of the contract; no credentials, no network.

An Iceberg expose whose ``location.catalog`` names another catalog
(Lakekeeper, a REST catalog, Polaris, Nessie...) gets its S3 bucket but no Glue
database or table: the table lives in that catalog, which the streaming sink and
dbt write to as well (see :func:`_glue_cataloged`).

**Packaging modes (RFC-packaging-modes.md file 3).** ``resolve_packaging``
decides per container kind whether this contract owns the container:

* ``LEGACY`` (no ``packaging`` block) — today's exact emit, byte-for-byte,
  including ``force_destroy: true`` and the ``{account}-fluid-data`` fallback
  bucket.
* ``OWNED`` — the container is a managed resource, same as LEGACY.
* ``REFERENCED`` — the S3 bucket / Glue database becomes a ``data`` source
  and every consumer switches to the ``data.`` address in the same branch
  (a half-applied switch leaves a dangling reference and fails ``tofu
  validate``). A referenced bucket carries **no** ``force_destroy``, and the
  grants it does emit narrow to the binding's ``location.path`` prefix so a
  tenant cannot reach another tenant's objects in the pool.

**Retention and encryption at rest** (fluid-schema 0.7.6). An expose's
``lifecycle {retention, expire: true}`` becomes a prefix-scoped rule in the
bucket's ``aws_s3_bucket_lifecycle_configuration``; ``binding.encryption.kms``
becomes the bucket's default SSE-KMS, with a KMS key and alias per product and
bucket for ``kms: product``. Both are written only for a bucket this product
owns. See the section at the end of this module and ``aws_storage.py``.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
from dataclasses import dataclass, field, replace
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from ..._schema_versions import is_newer_than_default
from ...attribution.carriers import FIELD_PARAMETERS, LEGACY_EXEMPT, carrier_field
from ...attribution.keys import KEY_DOMAIN, KEY_PRODUCT_ID, LEGACY_SPELLINGS, tags_for
from ...providers._iceberg_catalog import (
    FAMILY_UNKNOWN,
    binding_catalog_kind,
    catalog_kind_info,
    is_glue_cataloged,
    is_iceberg_format,
    known_catalog_kinds,
)
from ...providers._sql_safety import quote_string_literal, validate_ident
from ...providers.aws.util import warehouse as _warehouse
from .. import column_access, column_types, default_bucket
from ..base import UnsupportedBindingError
from ..contract_record import contract_record_yaml
from ..credentials import AWS_ENV_PREFIXES
from ..governance_labels import governance_labels
from ..governance_notes import refuse_row_level_policy
from ..importer import ImportBlock
from ..naming import TofuExpr, safe_ident, tofu_ref
from ..packaging import (
    ContainerDecision,
    PackagingError,
    PackagingResolution,
    resolve_packaging,
)
from ..principals import (
    AWS,
    HOLDS,
    MAY_SHARE,
    MEMBER,
    aws_principal_is_saml,
    aws_principal_key,
    aws_principal_relation,
    principal_map,
    resolve_principal,
)
from ..provider_match import is_cloud
from ..published_texts import published_texts, refuse_labels
from ..row_access import RowFilter, row_filters_for
from ..same_objects import SameObjects
from ..shared_addresses import refuse_shared_addresses
from ..table_hold import TableHold
from ..table_layout import KnownLayout, ReplacedLayout
from ..versions import required_providers
from . import (
    aws_glue_jars,
    aws_ingest,
    aws_layout,
    aws_layout_trigger,
    aws_lf_addresses,
    aws_lf_files,
    aws_maintained,
    aws_redshift,
    aws_storage,
    aws_table_parameters,
)
from .aws_lf_addresses import LakeFormationNames, refuse_shared_places
from .aws_schema_registry import emit_schema_registry, emit_schema_registry_data
from .aws_storage import Retention

LOG = logging.getLogger(__name__)

# An AWS region code: eu-west-1, us-gov-west-1, ap-southeast-2. Anything else a
# binding carries (a jurisdiction such as "EU", a Google region, an unresolved
# "{{ env.AWS_REGION }}") must not become the provider's region; it used to be
# ignored, and still is.
_AWS_REGION_RE = re.compile(r"^(?:[a-z]{2}|eusc)(-[a-z]+)+-\d+\Z")


def named_region_codes(contract: Mapping[str, Any]) -> List[str]:
    """The AWS region codes the contract's AWS bindings name, sorted. One is pinned on the
    provider block; with none or several the region comes from the environment."""
    return sorted(region for region in _named_regions(contract) if _AWS_REGION_RE.match(region))


def _named_regions(contract: Mapping[str, Any]) -> Set[str]:
    """Each ``binding.location.region`` of an AWS expose, as written; any shape is read."""
    exposes = contract.get("exposes")
    named = set()
    for expose in exposes if isinstance(exposes, list) else []:
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        if is_cloud(binding, "aws"):
            location = binding.get("location")
            region = location.get("region") if isinstance(location, Mapping) else None
            named.update([str(region)] if region else [])
    return named


def recorded_regions(resources: Iterable[Mapping[str, Any]]) -> set:
    """The AWS regions existing state places its resources in.

    From each resource's ``region`` attribute, else the region field of its
    ARN (``arn:aws:glue:us-east-1:...``). S3 bucket ARNs carry no region, and
    are skipped rather than guessed.
    """
    found = set()
    for res in resources:
        values = res.get("values") or {}
        region = values.get("region")
        if not region:
            parts = str(values.get("arn") or "").split(":")
            region = parts[3] if len(parts) > 3 else ""
        if region and _AWS_REGION_RE.match(str(region)):
            found.add(str(region))
    return found


# Apply-time AWS account placeholder for the credential-free warehouse fallback.
# Resolves at ``tofu apply`` so ``main.tf.json`` stays account-agnostic while
# matching the native planner's ``{account_id}-fluid-data`` bucket. The backing
# ``data.aws_caller_identity.fluid_lf_caller`` source is emitted by ``emit_data``
# whenever a bucket-less Glue binding is present.
_CALLER_ACCOUNT_TOKEN = str(tofu_ref("data.aws_caller_identity.fluid_lf_caller.account_id"))


def _has_glue_maintenance(contract: Mapping[str, Any]) -> bool:
    """Whether an expose's ``iceberg.maintenance`` is ``backend: glue`` (no validation)."""
    for expose in contract.get("exposes") or []:
        iceberg = expose.get("iceberg") if isinstance(expose, Mapping) else None
        block = iceberg.get("maintenance") if isinstance(iceberg, Mapping) else None
        if isinstance(block, Mapping) and block.get("backend") == "glue":
            return True
    return False


def _has_custom_aws_endpoint() -> bool:
    """True when an ``AWS_ENDPOINT_URL`` override targets a non-AWS endpoint.

    The ``hashicorp/aws`` provider reads ``AWS_ENDPOINT_URL`` (global) and
    ``AWS_ENDPOINT_URL_<SERVICE>`` (per-service, e.g. ``AWS_ENDPOINT_URL_S3``)
    natively. Their presence is the signal that a contract is being applied
    against an emulator (LocalStack / moto) rather than real AWS — see
    :meth:`AWSProvider.provider_block`.
    """
    return any(
        key == "AWS_ENDPOINT_URL" or key.startswith("AWS_ENDPOINT_URL_") for key in os.environ
    )


def _emulator_catalog_id() -> Dict[str, Any]:
    """``{"catalog_id": <the caller's account>}`` for a Glue database or table on an emulator.

    terraform-provider-aws 6 makes a Glue database's id ``<catalog id>:<name>``
    (a table's ``<catalog id>:<database>:<name>``), the catalog id being the
    resource's ``catalog_id`` or else the provider's account id, and refuses
    to read back an id with an empty catalog ("unexpected format for ID
    (:sales), expected catalog-id:database-name";
    hashicorp/terraform-provider-aws#31626). On an emulator the provider
    skips requesting the account id (:meth:`AwsIacPlugin.provider_block`),
    which it must, because given one, provider 6.23 and later read a bucket's
    tags through S3 Control at ``<account>.<endpoint>``, which neither moto
    nor LocalStack routes (hashicorp/terraform-provider-aws#45292). So the
    catalog id comes from ``data.aws_caller_identity``, which the emulator
    answers. On real AWS this is ``{}``: the module is unchanged.
    """
    if not _has_custom_aws_endpoint():
        return {}
    return {"catalog_id": tofu_ref("data.aws_caller_identity.fluid_lf_caller.account_id")}


def _resolve_catalog_id() -> str:
    """Resolve the AWS account id for Glue catalog import ids.

    Priority: ``AWS_ACCOUNT_ID`` env var → ``sts:GetCallerIdentity``.
    Returns ``""`` on failure (no boto3, no creds, network error) —
    callers gate on a truthy return so the missing-catalog-id case
    suppresses the import block instead of emitting a malformed one.
    Cached on the process via a module-level dict on the first call.
    """
    if "AWS_ACCOUNT_ID" in os.environ and os.environ["AWS_ACCOUNT_ID"].strip():
        return os.environ["AWS_ACCOUNT_ID"].strip()
    cached = _CATALOG_ID_CACHE.get("value")
    if cached is not None:
        return cached
    try:
        import boto3

        identity = boto3.client("sts").get_caller_identity()
        value = str(identity.get("Account") or "")
    except ImportError:
        # Loud, not silent: dropping the import block means a Glue database or
        # table that already exists is planned as a create and then conflicts.
        LOG.warning(
            "boto3 is not installed, so the AWS account id could not be looked up and the "
            "Glue catalog import blocks are omitted. Install it, or set AWS_ACCOUNT_ID:\n\n"
            "    pip install 'data-product-forge[aws]'"
        )
        value = ""
    except Exception as exc:  # noqa: BLE001 — best-effort; emit no import on failure
        LOG.warning(
            "Could not resolve the AWS account id (%s), so the Glue catalog import blocks "
            "are omitted. Set AWS_ACCOUNT_ID or configure AWS credentials.",
            type(exc).__name__,
        )
        value = ""
    _CATALOG_ID_CACHE["value"] = value
    return value


_CATALOG_ID_CACHE: Dict[str, str] = {}

#: The Glue table parameter naming the product a table was made for. :func:`_emit_glue`
#: sets it on every table it creates, whatever the contract's size, and
#: :meth:`AwsIacPlugin.table_made_by_forge` reads it.
PRODUCT_ID_PARAMETER = KEY_PRODUCT_ID

#: The Glue table parameter holding the contract's YAML. It shares its name with the
#: deprecated ``fluid_contract`` tag, which a table cannot carry beside it, so the record wins.
CONTRACT_RECORD_PARAMETER = "fluid_contract"

#: A top-level ``id:`` line of the contract YAML :func:`_emit_glue` records in a table's
#: ``fluid_contract`` parameter (``yaml.safe_dump``: a top-level key starts its line).
_RECORDED_ID_RE = re.compile(r"^id:[ \t]*(.*?)[ \t]*$", re.MULTILINE)


def _recorded_product_id(recorded: Any) -> Optional[str]:
    """The product id in a table's recorded contract, or ``None`` when there is none."""
    if not isinstance(recorded, str):
        return None
    found = _RECORDED_ID_RE.search(recorded)
    if found is None:
        return None
    value = found.group(1)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return value


def _forge_parameters(values: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """A Glue table's parameters (its values in state) when they carry forge's marker,
    ``managed_by: fluid``; ``None`` otherwise."""
    parameters = values.get("parameters")
    if not isinstance(parameters, Mapping):
        return None
    if str(parameters.get("managed_by") or "").strip().lower() != "fluid":
        return None
    return parameters


def _named_product(parameters: Mapping[str, Any]) -> Optional[str]:
    """The product a forge-made table names: its ``fluid_product_id`` or, only for a table
    without that parameter, the id of the contract it records. ``None`` when it names none
    (no record, a record with no readable top-level id, or an empty value)."""
    if PRODUCT_ID_PARAMETER in parameters:
        named = parameters.get(PRODUCT_ID_PARAMETER)
    else:
        named = _recorded_product_id(parameters.get(CONTRACT_RECORD_PARAMETER))
    return named if isinstance(named, str) and named else None


# FLUID column type → Hive/Glue column type, keyed on the lower-cased base name
# (``varchar(255)`` is ``varchar``). Only a type Hive holds without loss is here;
# ``_hive_outcome`` classifies every other one.
#
# Where the choice is not obvious: Hive has no zone-aware timestamp, so the
# ``timestamptz`` family is ``timestamp``, which stores the UTC instant (the
# offset is not kept); ``money`` is SQL Server's ``decimal(19,4)``; ``year`` is
# MySQL's, a four-digit number, so ``smallint``; ``bit`` is the SQL Server
# 0/1 flag. Text, UUIDs and enums are ``string``: Hive has no better form, and
# every engine reading the table treats them as text.
_HIVE_TYPES = column_types.expand(
    {
        "string": "string, str, text, varchar, varchar2, nvarchar, char, nchar, character, clob, "
        "uuid, uniqueidentifier, guid, enum",
        "tinyint": "tinyint",
        "smallint": "smallint, int2, int16, year",
        "int": "int, integer, int4, int32, mediumint, serial",
        "bigint": "bigint, int8, int64, long, longint, bigserial",
        "float": "float, float4, float32, real",
        "double": "double, double precision, float8, float64",
        "boolean": "boolean, bool, bit",
        "date": "date",
        "timestamp": "timestamp, datetime, datetime2, smalldatetime, timestamptz, timestamp_tz, "
        "timestamp_ltz, timestamp_ntz, timestampntz, timestamp with time zone, "
        "timestamp without time zone",
        "binary": "binary, bytes, varbinary, blob, bytea, raw",
        "decimal(19,4)": "money",
    }
)

#: Types Hive has no form for but that keep their value as text. Written as
#: ``string``, and ``fluid validate`` warns.
_HIVE_AS_STRING = column_types.KEPT_AS_TEXT

#: Types with no Hive form and no fallback worth writing: which encoding a spatial
#: value or a sketch takes is the writer's, and a guess would be wrong half the time.
_HIVE_REFUSED = {
    **{
        t: (
            "which has no Hive column type (a spatial value is stored as WKT text or WKB bytes, "
            "and only the writer knows which)",
            "Declare string (WKT) or binary (WKB), whichever the data holds.",
        )
        for t in ("geography", "geometry", "geom", "point")
    },
    "hll": (
        "which is an engine-specific sketch with no Hive column type",
        "Declare binary to store the sketch's bytes.",
    ),
}

_DECIMAL_FAMILY = frozenset({"decimal", "numeric", "dec", "number"})
# ASCII digits only: ``\d`` alone also matches Arabic-Indic and other Unicode digits.
_DECIMAL_ARGS_RE = re.compile(r"^\((\d+)(?:,(\d+))?\)$", re.ASCII)
_HIVE_DECIMAL_DEFAULT = "decimal(38,9)"
_HIVE_TYPE_FIX = (
    "Declare a FLUID column type such as string, integer, bigint, decimal(12,2), double, "
    "boolean, date or timestamp."
)


def _hive_decimal(rest: str) -> column_types.TypeOutcome:
    """``decimal(p,s)`` passes through as written; a bare one widens to a safe default."""
    if not rest:
        return column_types.exact(_HIVE_DECIMAL_DEFAULT)
    match = _DECIMAL_ARGS_RE.match(rest)
    if match is not None:
        precision, scale = int(match.group(1)), int(match.group(2) or 0)
        if 1 <= precision <= 38 and scale <= precision:
            return column_types.exact(f"decimal{rest}")
    return column_types.refused(
        f"whose precision and scale are not a Hive decimal's ({rest})",
        "Declare decimal(p,s) with p from 1 to 38 and s no larger than p, or string.",
    )


def _hive_outcome(raw: Any) -> column_types.TypeOutcome:
    """What ``raw`` becomes in a Glue table: its Hive type, exact, lossy or refused."""
    base, rest = column_types.split_type(raw)
    if base in column_types.STRUCTURED:
        return column_types.refused(
            "which Glue holds only with its element or field types, and none is declared "
            "(fields, element, or key and value need contract 0.7.7 or later)",
            column_types.NESTED_FIX_DECLARE,
        )
    # An enum's parameters are its levels, which may hold any character; Glue
    # stores the column as a string and never reads them.
    if base != "enum" and not rest.isascii():
        return column_types.refused(
            f"whose parameters ({rest}) are not ASCII", "Declare the type with ASCII digits."
        )
    if base in _DECIMAL_FAMILY:
        return _hive_decimal(rest)
    if base == "bit" and rest not in ("", "(1)"):
        return column_types.refused(
            "which is a bit string, and Hive has none", "Declare binary or an integer type."
        )
    if base in _HIVE_REFUSED:
        return column_types.refused(*_HIVE_REFUSED[base])
    if base in _HIVE_AS_STRING:
        return column_types.lossy(
            "string",
            _HIVE_AS_STRING[base],
            column_types.KEPT_AS_TEXT_FIX,
        )
    hit = _HIVE_TYPES.get(base)
    if hit is None:
        return column_types.refused("which the Glue emitter does not map", _HIVE_TYPE_FIX)
    if base == "float" and rest:
        # ``float(53)`` is double precision, as in PostgreSQL and SQL Server.
        digits = rest.strip("()")
        if digits.isascii() and digits.isdigit() and int(digits) > 24:
            return column_types.exact("double")
    return column_types.exact(hit)


def _hive_type(raw: Any) -> str:
    """The Hive type ``raw`` is written as. Total, for ``fluid verify`` and ``fluid diff``
    to compare a live table with: a refused type reads as ``string`` here, and is
    refused where the module is emitted (:func:`_refuse_glue_column_types`)."""
    return _hive_outcome(raw).target or "string"


def _nested_hive_type(column: Mapping[str, Any]) -> Optional[str]:
    """The Hive type of a column that declares its nested types, else ``None``.

    A struct, array or map declares ``fields``, ``element`` or ``key`` and
    ``value`` from contract 0.7.7. A bare one (0.7.5 and 0.7.6 could declare
    nothing more) is not handled here: :func:`_hive_outcome` refuses it.

    Raises:
        ValueError: the declared nested type is one Glue cannot hold.
    """
    if column_types.split_type(column.get("type"))[0] not in column_types.STRUCTURED:
        return None
    if not {"fields", "element", "key", "value"} & column.keys():
        return None
    from fluid_build.streaming.types import parse_type

    return parse_type(column, path=str(column.get("name"))).sql("hive")


def _hive_column_outcome(column: Mapping[str, Any]) -> Optional[column_types.TypeOutcome]:
    try:
        nested = _nested_hive_type(column)
    except ValueError as exc:
        return column_types.refused(
            f"whose nested types Glue cannot hold ({exc})", column_types.NESTED_FIX
        )
    return None if nested is None else column_types.exact(nested)


def _hive_column_type(column: Mapping[str, Any]) -> str:
    """The Hive type a column is written as: its declared nested type, else :func:`_hive_type`."""
    try:
        nested = _nested_hive_type(column)
    except ValueError:
        nested = None  # refused where the module is emitted
    return nested if nested is not None else _hive_type(column.get("type"))


def _glue_column_type_findings(
    expose: str, schema: Iterable[Any]
) -> Tuple[Optional[UnsupportedBindingError], List[str]]:
    return column_types.column_type_findings(
        expose, schema, _hive_outcome, "AWS Glue", column_outcome=_hive_column_outcome
    )


def _glue_table_declared(binding: Mapping[str, Any]) -> bool:
    """Does :func:`_emit_glue` write a table for ``binding``? Its three gates, for the
    validate-time check to apply the column types where the emitter does."""
    loc = binding.get("location")
    if not isinstance(loc, Mapping):
        return False
    fmt = binding.get("format") or "parquet"
    return bool(loc.get("database") and loc.get("table") and _glue_cataloged(binding, fmt))


def glue_tables(contract: Mapping[str, Any]) -> Iterator[Tuple[str, List[Any]]]:
    """``(expose id, columns)`` for each Glue table :func:`_emit_glue` writes: the tables
    :func:`validate_aws_column_types` and ``fluid doctor --contract`` judge."""
    for index, exposure in enumerate(column_types.exposes_of(contract)):
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if not isinstance(binding, Mapping) or not is_cloud(binding, "aws"):
            continue
        if _glue_table_declared(binding) and not aws_redshift.keeps_table(contract, exposure):
            yield _expose_id(exposure) or str(index), column_types.schema_of(exposure)


def glue_column_outcome(column: Mapping[str, Any]) -> column_types.TypeOutcome:
    """What one column becomes in a Glue table: exact, lossy or refused."""
    return column_types.outcome_of(column, _hive_outcome, _hive_column_outcome)


def validate_aws_column_types(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """``(errors, warnings)`` for the column types of the contract's Glue tables: the
    refusal :func:`_emit_glue` raises, and a warning for each type it writes as a
    fallback. ``fluid validate`` runs this so ``generate iac`` finds nothing new."""
    errors: List[str] = []
    warnings: List[str] = []
    for expose, schema in glue_tables(contract):
        refusal, lossy = _glue_column_type_findings(expose, schema)
        if refusal is not None:
            errors.append(f"{refusal} {' '.join(refusal.remediation)}".strip())
        warnings.extend(lossy)
    return errors, warnings


def _plan_glue_columns(state: Any) -> Dict[str, str]:
    """``{column: type}`` of a planned ``aws_glue_catalog_table`` (``tofu show -json``
    renders its one ``storage_descriptor`` block as a one-item list)."""
    if not isinstance(state, Mapping):
        return {}
    descriptor = state.get("storage_descriptor")
    if isinstance(descriptor, list):
        descriptor = descriptor[0] if descriptor else None
    if not isinstance(descriptor, Mapping):
        return {}
    return {
        str(c.get("name")): str(c.get("type"))
        for c in descriptor.get("columns") or []
        if isinstance(c, Mapping)
    }


def glue_column_type_changes(plan: Mapping[str, Any]) -> List[str]:
    """One line per Glue table the plan updates in place with other column types.

    A column type change plans as a plain ``~`` and leaves the data files alone, but
    Parquet written under the old type (Athena INSERT or CTAS, dbt: ``string``) holds
    values the new type cannot read, and Athena then fails every read of those files.
    So each line is data the apply puts at risk, and the engine's data-loss gate
    (``plan_data_changes``) holds the apply until ``--allow-data-loss``. A difference
    in spacing alone (``decimal(10, 2)`` against ``decimal(10,2)``) is no change.
    Created and removed tables, and updates that keep every column's type, give none.
    """
    lines: List[str] = []
    for _address, table, before, after in aws_layout.glue_table_updates(plan):
        old, new = _plan_glue_columns(before), _plan_glue_columns(after)
        changed = [
            f"{name}: {old[name]} -> {new[name]}"
            for name in old
            if name in new and _unspaced(old[name]) != _unspaced(new[name])
        ]
        if not changed:
            continue
        lines.append(
            f"Glue table {table}: column types change in place ({'; '.join(changed)}); files "
            "written under the old type may stop reading until they are rewritten, and "
            "reverting the column type restores reads"
        )
    return lines


def _unspaced(glue_type: str) -> str:
    return "".join(glue_type.split())


def _columns(
    schema: List[Mapping[str, Any]], leave_out: Sequence[str] = ()
) -> List[Dict[str, str]]:
    """The Glue ``columns`` of ``schema``, without the partition keys ``leave_out``."""
    columns: List[Dict[str, str]] = []
    for col in schema or []:
        if col.get("name") in leave_out:
            continue
        physical_type = _hive_column_type(col)
        entry: Dict[str, str] = {"name": col.get("name"), "type": physical_type}
        if col.get("description"):
            entry["comment"] = col["description"]
        columns.append(entry)
    return columns


@dataclass(frozen=True)
class _Placement:
    """One exposure's resolved container ownership (see the module docstring)."""

    bucket_referenced: bool
    database_referenced: bool
    pool: Optional[str]


#: Every container LEGACY — today's emit path.
_LEGACY_PLACEMENT = _Placement(bucket_referenced=False, database_referenced=False, pool=None)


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
        bucket_referenced=(
            resolution.decision_for("bucket", expose_id) is ContainerDecision.REFERENCED
        ),
        # ``database`` covers the AWS Glue catalog database as well as the
        # Snowflake database — one kind, per the RFC's normative mapping.
        database_referenced=(
            resolution.decision_for("database", expose_id) is ContainerDecision.REFERENCED
        ),
        pool=(pool_exposure.pool if pool_exposure is not None else resolution.pool),
    )


#: The deprecated spellings AWS tags carry (``fluid_build.attribution.keys``).
_LEGACY_AWS_KEYS = frozenset(s.key for s in LEGACY_SPELLINGS if s.cloud == "aws")


def _stamp_attribution(resources: Dict[str, Any], attribution: Mapping[str, str]) -> None:
    """Make every resource that can carry the cost-attribution keys carry all of them.

    The emitters write the keys where they build a resource's tags; this pass covers the ones
    that take their tags from a planned action or build them apart from the product's tags. A
    Glue table carries them in its ``parameters``, where ``fluid_contract`` already holds the
    recorded contract (or nothing, for a contract too large to record) and is never the tag.
    """
    for resource_type, bodies in resources.items():
        field_name = carrier_field("aws", resource_type)
        if field_name is None or not isinstance(bodies, Mapping):
            continue
        for body in bodies.values():
            if not isinstance(body, dict):
                continue
            held = body.get(field_name)
            if held is None:
                held = body[field_name] = {}
            if not isinstance(held, dict):
                continue
            for key, value in attribution.items():
                if field_name == FIELD_PARAMETERS:
                    # A Glue table never carried the deprecated spellings, and its
                    # ``fluid_product_id`` stays the id as written (``table_made_by_forge``
                    # matches on it), so the table's own value is never replaced.
                    if key in _LEGACY_AWS_KEYS:
                        continue
                    held.setdefault(key, value)
                else:
                    held[key] = value
            if resource_type in LEGACY_EXEMPT["aws"]:
                for key in _LEGACY_AWS_KEYS:
                    held.pop(key, None)


def _tags_for(base: Mapping[str, str], placement: _Placement) -> Dict[str, str]:
    """Contract tags plus ``fluid_pool`` when a packaging pool is in scope.

    Absent a ``packaging`` block there is no pool, so every existing
    contract's tags are unchanged.
    """
    tags = dict(base)
    if placement.pool:
        tags["fluid_pool"] = str(placement.pool)
    return tags


def _require_pool_prefix(placement: _Placement, path: str, *, what: str) -> None:
    """Fail closed when a bucket-level grant on a POOL bucket cannot be scoped.

    SECURITY: every bucket-level control this module emits — the Lake
    Formation location registration and the ``aws_s3_bucket_policy`` — is
    scoped by the binding's ``location.path``. With no path there is no
    prefix to scope to, and the control silently degrades to the whole
    bucket: a cross-account principal named in ``governance.lakeFormation.
    grants[]`` would get ``s3:GetObject`` on ``arn:aws:s3:::<pool>/*``,
    reaching every other tenant's objects, and (for the bucket policy,
    which is authoritative for the entire bucket) replacing whatever
    isolation the platform team had configured.

    Widening a shared pool is the precise failure this feature exists to
    prevent, so an unscopeable grant is an error rather than a quiet
    degradation — the same discipline as the resolver's ``pool-required``
    (a shared container must be addressable). Never fires for an owned or
    LEGACY bucket, where owning the whole bucket is the point.
    """
    if placement.bucket_referenced and not path:
        raise PackagingError(
            "shared-bucket-requires-path",
            f"{what} targets a shared (pool) bucket but the binding declares no "
            "`location.path` — a bucket-level grant on a pool would reach every "
            "other tenant's objects. Add a `location.path` prefix, or declare the "
            "bucket `isolated` if this product really owns it.",
        )


def _referenced_bucket_name(loc: Mapping[str, Any]) -> str:
    """The canonical name of a **shared (pool)** S3 bucket.

    THE one derivation for a REFERENCED bucket — used by
    :func:`_emit_referenced_containers` for the ``data.aws_s3_bucket`` key
    and by :func:`_emit_lakeformation` for every reference to it. PR2
    shipped these two sides on different resolvers (``normalize_location``
    vs the raw contract value), so a ``{{ env.* }}`` bucket declared the
    lookup under one key and referenced it under another — a dangling
    ``${data.aws_s3_bucket.…}`` that fails ``tofu validate``. One function,
    one answer.

    **Fails closed on an unresolvable name.** ``normalize_location`` falls
    back to ``{account}-fluid-data`` when the template does not resolve,
    which is right for a bucket this product *owns* and wrong for a pool:
    it would silently point the product at a different bucket than the one
    it declared, and register LF / bucket-policy grants there. A pool must
    be addressable — the same discipline as the resolver's ``pool-required``
    and :func:`_require_pool_prefix`.
    """
    bucket, _ = _warehouse.normalize_location(
        loc, account_ref=_CALLER_ACCOUNT_TOKEN, default_path=False
    )
    if "{{" in bucket or _CALLER_ACCOUNT_TOKEN in bucket:
        raise PackagingError(
            "shared-bucket-unresolved",
            f"the shared (pool) bucket {loc.get('bucket')!r} could not be resolved to a "
            "concrete name — a pool bucket must be addressable, and falling back to the "
            "`{account}-fluid-data` bucket would point this product at storage it never "
            "declared. Set the environment variable the template names, write the bucket "
            "name literally, or declare the bucket `isolated` if this product owns it.",
        )
    return bucket


def _glue_db_ref(db_name: str, database: Any, *, referenced: bool) -> Any:
    """How a consumer addresses the Glue catalog database.

    Owned → a resource cross-reference. REFERENCED → the **literal** database
    name, exactly as the Snowflake plugin inlines a pooled database, because
    ``hashicorp/aws`` ships ``aws_glue_catalog_database`` as a *resource only*
    — there is no matching data source (verified against the real provider:
    ``tofu validate`` rejects it with "The provider hashicorp/aws does not
    support data source"). A Glue database is addressed by name anyway, so a
    lookup would buy nothing beyond an existence check.

    The literal is contract-derived and deliberately NOT wrapped in
    ``TofuExpr``, so ``render_tofu_json`` escapes any ``${`` in it.
    """
    if referenced:
        return str(database)
    return tofu_ref(f"aws_glue_catalog_database.{db_name}.name")


def _s3_bucket_ref(bucket_key: str, *, referenced: bool, attr: str = "id") -> TofuExpr:
    """The address of an S3 bucket — resource or data source."""
    return tofu_ref(f"{'data.' if referenced else ''}aws_s3_bucket.{bucket_key}.{attr}")


class AwsIacPlugin:
    """``IacProviderPlugin`` for Amazon Web Services (Glue catalog + S3)."""

    name = "aws"
    #: The engine names what a plan forgets for this plugin's ``removed`` blocks.
    says_forgotten = True
    #: Refusals that depend on the environment alone: ``fluid plan`` warns about these.
    environment_refusals = {
        "spark-glue-jars-unset": f"{aws_glue_jars.JARS_URL_ENV} names the jar prefix",
    }
    # `archive` zips inline Lambda source via `data.archive_file`; `null`
    # backs the ``redshift-data`` ``CREATE EXTERNAL SCHEMA`` bridge (no
    # first-party ``aws_redshiftserverless_external_schema`` resource in
    # ``hashicorp/aws`` today — see :func:`_emit_redshift_external_schema`).
    required_providers = required_providers("aws", "archive", "null")
    # `tofu` reads whichever AWS_* var is set; the emitted `.tf.json`
    # stays credential-free regardless of the auth method.
    credential_env_vars = (
        # Static / temporary credentials.
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        # Named profile + shared config / credentials files.
        "AWS_PROFILE",
        "AWS_CONFIG_FILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        # AssumeRoleWithWebIdentity — OIDC federation (CI runners, EKS IRSA).
        "AWS_ROLE_ARN",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_ROLE_SESSION_NAME",
        # Region.
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
    )
    # Every AWS_* variable reaches tofu (iac/credentials.py): the SDK reads many more
    # (container and web identity credentials, endpoints, the CA bundle, retries).
    credential_env_prefixes = AWS_ENV_PREFIXES

    def emit(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> Dict[str, Any]:
        return self._emit_with_names(contract, actions)[0]

    def emit_moved(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> List[Tuple[str, str]]:
        """The Lake Formation resources whose address in 0.54.0 or earlier did not name
        their database (``aws_lf_addresses``), where that address stood for one of them."""
        names, declared = self._lake_formation_names(contract, actions)
        return names.moved(declared) if names else []

    def standalone_module_notices(self, contract: Mapping[str, Any]) -> List[str]:
        """The earlier Lake Formation addresses a ``moved`` block cannot follow: ``fluid
        apply`` learns from its plan what the state holds there, a plain ``tofu apply`` of
        the module does not (``aws_lf_addresses.LakeFormationNames.by_hand``)."""
        names, declared = self._lake_formation_names(contract)
        return names.by_hand(declared) if names else []

    def _lake_formation_names(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> Tuple[Optional[LakeFormationNames], FrozenSet[str]]:
        """The names a module of ``contract`` gives and the addresses it declares, ``None``
        without a second emit for a contract that can have no Lake Formation resource on a
        table."""
        governed = any(
            ((exposure.get("binding") or {}).get("governance") or {}).get("lakeFormation")
            for exposure in contract.get("exposes") or []
            if isinstance(exposure, Mapping)
        )
        if not governed and not contract.get("builds"):
            return None, frozenset()
        resources, names = self._emit_with_names(contract, actions)
        kinds = aws_lf_addresses.TYPES
        return names, frozenset(f"{k}.{n}" for k in kinds for n in resources.get(k) or {})

    def same_objects(self, plan: Mapping[str, Any]) -> SameObjects:
        """What must become of the Lake Formation resources the state holds at an address the
        module does not declare (``aws_lf_addresses.same_objects``)."""
        return aws_lf_addresses.same_objects(plan)

    #: The resource types :meth:`same_objects` compares.
    same_object_types = aws_lf_addresses.TYPES

    def _emit_with_names(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]]
    ) -> Tuple[Dict[str, Any], LakeFormationNames]:
        """:meth:`emit`, and the names it gave the Lake Formation resources."""
        refuse_labels(contract, "aws")
        contract = published_texts(contract)
        resources: Dict[str, Dict[str, Any]] = {}
        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        lf_names = LakeFormationNames(cid)
        refuse_shared_lake_formation_places(contract)
        refuse_shared_addresses(contract, "aws")
        attribution = tags_for("aws", contract)
        base_tags = {"managed_by": "fluid", **attribution}
        packaging = resolve_packaging(contract)
        # forge Spark builds (``aws_ingest``): their artifacts, log groups, roles and
        # runtime, and which exposes they write. Empty without one.
        spark = aws_ingest.spark_blocks(contract, cid)

        # Account-level Lake Formation settings: admins (refused) + LF-tag
        # definitions. Emitted once per contract, before per-exposure
        # resources, so a resource_lf_tags association can tell the tags
        # this module creates (and references) from those it does not.
        _emit_lf_account_settings(resources, contract, cid, base_tags)

        for index, exposure in enumerate(contract.get("exposes") or []):
            binding = exposure.get("binding") or {}
            if not is_cloud(binding, "aws"):
                continue
            loc = binding.get("location") or {}
            fmt = binding.get("format") or "parquet"
            schema = (exposure.get("contract") or {}).get("schema") or []
            # Lake Formation on an Iceberg table another catalog owns is
            # refused before any of it is derived: every LF resource names the
            # Glue table, and there is none (see :func:`_glue_cataloged`).
            refuse_lake_formation_on_external_catalog(exposure, binding, index)
            refuse_unknown_iceberg_catalog(exposure, binding, index)
            # No emitter reads policy.privacy.rowLevelPolicy: refused, as Databricks does.
            refuse_row_level_policy(exposure, index, "aws")
            # The contract's column restrictions, as each Lake Formation grant's
            # excluded columns (``iac/column_access.py``), its row filters, each on
            # the read grant of its principal, and the protected views its masked
            # principals read (Lake Formation cannot mask); each refused when
            # nothing on this binding could enforce it. ``fluid validate`` runs the
            # same :func:`lf_governance`, so it refuses what this would.
            exclusions, row_filters, masked_views = lf_governance(exposure, binding, index)
            # The binding's LF-tag associations, each value checked against the
            # contract's definition of its tag when it has one: ``lf_tag_associations``.
            lf_tags = lf_tag_associations(contract, exposure, binding, index)
            placement = _placement(packaging, exposure)
            # The contract's governance labels (classification, jurisdiction,
            # regulation, its own labels) under fluid's own two, which win.
            gov_labels = governance_labels(contract, exposure)
            tags = _tags_for({**gov_labels, **base_tags}, placement)
            if not aws_redshift.keeps_table(contract, exposure):
                _emit_glue(
                    resources,
                    schema,
                    cid,
                    tags,
                    binding=binding,
                    contract=contract,
                    placement=placement,
                    labels=gov_labels,
                    expose=_expose_id(exposure) or str(index),
                    layout=functools.partial(
                        aws_layout.glue_layout,
                        exposure,
                        index,
                        binding,
                        contract.get("fluidVersion"),
                    ),
                )
            _emit_s3(resources, loc, cid, tags, placement=placement)
            _emit_kinesis(resources, loc, cid, tags)
            _emit_redshift_serverless(resources, loc, cid, tags)
            _emit_redshift_external_schema(resources, loc, cid, tags)
            _check_lf_grant_columns(binding, loc, fmt, schema, exclusions or {})
            # Per-exposure Lake Formation: location registration,
            # principal grants, LF-tag associations, row/column filters.
            # Fires when the binding carries a governance.lakeFormation block,
            # and for a forge Spark job's own grants where Lake Formation
            # governs new tables (decided at plan).
            _emit_lakeformation(
                resources,
                binding,
                loc,
                fmt,
                cid,
                lf_names,
                placement=placement,
                exclusions=exclusions or {},
                row_filters=row_filters,
                masked_views=masked_views,
                lf_tags=lf_tags,
                spark_writers=spark.writers.get(str(_expose_id(exposure))) or (),
                spark_registration_role=spark.registration_roles.get(str(_expose_id(exposure))),
                spark_lf_settings=spark.lf_settings,
            )
        # Produced Kafka subjects on the Glue Schema Registry (aws_schema_registry.py).
        emit_schema_registry(resources, contract, cid, base_tags)
        # Retention (exposes[].lifecycle) and encryption at rest
        # (binding.encryption), per bucket this product owns. Nothing is
        # added for a contract that declares neither.
        _emit_storage_policies(resources, contract, cid)
        # The S3 bucket policy of the Lake Formation grants: one per bucket,
        # with the statements of every exposure on it (a second policy on the
        # bucket would replace the first).
        for bucket_policy in _lf_bucket_policies(contract, cid).values():
            _emit_lf_bucket_policy(resources, bucket_policy)
        # Glue ETL jobs / Step Functions / the Lambda schedule path —
        # the planner's build & orchestration ops.
        _emit_from_actions(resources, actions, cid, contract)
        aws_ingest.merge(resources, spark.resources)
        # A table forge only maintains, its database and its bucket: looked up, not managed.
        aws_maintained.reference(resources, aws_maintained.unmanaged(contract))
        # Lake Formation grants on a table its layout trigger replaces go with it.
        _replace_grants_with_partitioned_tables(resources)
        # Second pass — wire ordering edges that the literal-string fields
        # on Redshift external schemas / planned-action resources don't
        # carry by value. See :func:`_wire_aws_deps`.
        _wire_aws_deps(resources, cid)
        _stamp_attribution(resources, attribution)
        # An unset operator setting is refused last, after every refusal the contract decides.
        spark.raise_deferred()
        return resources, lf_names

    def emit_removed(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> List[str]:
        """The addresses which earlier modules managed and this one does not: forgotten, so that
        nothing is destroyed. The bucket, database and table of a table forge only maintains, and
        the Glue database and table beside a table that Redshift Serverless keeps."""
        former = {
            *aws_maintained.former_addresses(aws_maintained.unmanaged(contract)),
            *aws_redshift.former_addresses(contract),
        }
        if not former:
            return []
        declared = {f"{k}.{n}" for k, v in self.emit(contract, actions).items() for n in v}
        return sorted(former - declared)

    def explain_plan_failure(
        self, output: str, contract: Mapping[str, Any], state: Sequence[Mapping[str, Any]]
    ) -> Optional[UnsupportedBindingError]:
        """forge's words for a table or bucket it only maintains and did not find."""
        return aws_maintained.explain(output or "", aws_maintained.unmanaged(contract))

    def emit_data(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> Dict[str, Any]:
        """``archive_file`` data sources — inline Lambda source, zipped by ``tofu``.

        Also emits ``aws_caller_identity`` when any Lake Formation
        resource references the caller's account ID (data-cells filters
        and certain LF grants need ``catalog_id``). The data source is
        a no-op when not referenced. A Lake Formation bucket policy in the
        default ``cross-account`` mode also gets one ``aws_arn`` per grantee
        and an ``aws_iam_policy_document`` (see :func:`_lf_bucket_policy`).

        Under a ``shared`` packaging mode this additionally looks up the pool
        S3 bucket rather than declaring it, so ``tofu`` never plans to create,
        modify or destroy a platform-owned bucket. (A pooled Glue database
        gets no data source — ``hashicorp/aws`` has none; consumers inline
        its literal name, see :func:`_glue_db_ref`.) Nothing is added for a
        LEGACY contract.
        """
        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        data: Dict[str, Any] = {}
        archives: Dict[str, Any] = {}
        for action in actions or []:
            if isinstance(action, Mapping) and action.get("op") == "lambda.ensure_function":
                _emit_lambda_archive(archives, action, cid)
        if archives:
            data["archive_file"] = archives
        _emit_referenced_containers(data, contract, cid)
        aws_maintained.lookups(data, aws_maintained.unmanaged(contract), _emulator_catalog_id())
        # Lake Formation data-cells filters (and other LF resources) need
        # the calling AWS account ID as ``catalog_id``. Emit the
        # ``aws_caller_identity`` data source when any LF feature is used
        # so downstream resources can ``tofu_ref`` ``account_id`` off it.
        # ...and whenever a binding's warehouse falls back to the
        # ``{account}-fluid-data`` bucket, whose token references this source.
        # ...and whenever a product KMS key's policy names the account.
        storage = _storage_by_bucket(contract, cid)
        # ...and on an emulator, where it is every Glue resource's catalog id
        # (see :func:`_emulator_catalog_id`).
        # ...and when a table's maintenance is Glue's optimizers, whose catalog id it is.
        if (
            _contract_uses_lakeformation(contract)
            or _references_caller_account(contract)
            or any(s.product_key for s in storage.values())
            or _has_custom_aws_endpoint()
            or _has_glue_maintenance(contract)
        ):
            data.setdefault("aws_caller_identity", {})["fluid_lf_caller"] = {}
        # A ``cross-account`` LF bucket policy filters its grantees at plan
        # time against that same caller identity.
        _emit_lf_bucket_policy_data(data, contract, cid)
        # The key policy of each product KMS key, and the lookup of each
        # existing key a binding names.
        _emit_product_key_policy_data(data, storage)
        _emit_existing_key_data(data, storage)
        emit_schema_registry_data(data, contract, cid)
        # The data half of the same Spark blocks: policy documents, MSK and EKS lookups.
        spark = aws_ingest.spark_blocks(contract, cid)
        aws_ingest.merge(data, spark.data)
        spark.raise_deferred()
        return data

    def standalone_module_checks(
        self,
        contract: Mapping[str, Any],
        resources: Dict[str, Any],
        data: Dict[str, Any],
        providers: Dict[str, Dict[str, str]],
    ) -> None:
        """The module of ``fluid generate iac`` stops at plan time unless the account owns the
        default table bucket (``iac/default_bucket.py``). ``fluid apply`` asks S3 itself, with a
        smaller right, so the module it runs has no such check and no newer provider."""
        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        if default_bucket.add_module_check(contract, cid, resources, data):
            providers["aws"] = {**providers["aws"], "version": default_bucket.PROVIDER_VERSION}

    def credential_env(self, env: Mapping[str, str]) -> Dict[str, str]:
        """The ``hashicorp/aws`` provider reads the standard ``AWS_*``
        environment (and ``~/.aws`` files) directly — no translation."""
        return {}

    def discover_imports(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> List[ImportBlock]:
        """Brownfield ``tofu import`` candidates for each contract-declared AWS resource.

        Mirrors what :meth:`emit` produces; the apply engine calls
        ``tofu import`` for each block before ``tofu apply``. Imports
        that miss (the resource doesn't exist yet) are tolerated by
        ``_adopt_existing`` and left for ``tofu apply`` to create.

        Import IDs follow the ``hashicorp/aws`` provider's documented
        identifiers:

          * ``aws_glue_catalog_database`` — ``{catalog_id}:{name}``
            (catalog_id = AWS account id; required by the provider)
          * ``aws_glue_catalog_table`` — ``{catalog_id}:{database}:{name}``
          * ``aws_s3_bucket`` — bucket name
          * ``aws_s3_bucket_lifecycle_configuration`` and
            ``aws_s3_bucket_server_side_encryption_configuration`` — bucket
            name, when the emit writes them (retention, encryption at rest)
          * ``aws_kinesis_stream`` — stream name
          * ``aws_redshiftserverless_namespace`` — namespace name

        The catalog_id is read from ``AWS_ACCOUNT_ID`` if set; otherwise
        a call to ``sts:GetCallerIdentity`` resolves it (one call per
        invocation, cached). Without it, ``tofu import`` on the Glue
        resources fails ``Invalid import id`` and the apply then fails
        ``AlreadyExistsException`` — verified by the live brownfield
        test pinning this behaviour.

        REFERENCED containers are excluded (RFC file 3): ``_adopt_existing``
        runs on every apply, so an ungated shared pool bucket / Glue database
        would be ``tofu import``-ed into this product's state — re-owning the
        platform's pool, which is precisely the hazard shared mode exists to
        prevent. Leaf resources inside the pool (the Glue table) stay
        importable; only the containers are withheld.
        """
        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        packaging = resolve_packaging(contract)
        blocks: List[ImportBlock] = []
        seen: set[str] = set()

        def _add(address: str, resource_id: str, table: Optional[str] = None) -> None:
            if address not in seen:
                seen.add(address)
                blocks.append(ImportBlock(to=address, id=resource_id, table=table))

        # Resolve catalog_id once — only when needed (Glue catalog refs), under the
        # emitter's own parquet default: a binding without a format still declares its
        # Glue table (``_emit_glue``), so its import is looked for too (and
        # ``adoptable_tables`` names it the same way).
        contract_needs_catalog_id = any(
            is_cloud(b.get("binding") or {}, "aws")
            and ((b.get("binding") or {}).get("location") or {}).get("database")
            and _glue_cataloged(
                b.get("binding") or {}, (b.get("binding") or {}).get("format") or "parquet"
            )
            and not aws_redshift.keeps_table(contract, b)
            for b in contract.get("exposes") or []
        )
        catalog_id = _resolve_catalog_id() if contract_needs_catalog_id else ""

        for exposure in contract.get("exposes") or []:
            binding = exposure.get("binding") or {}
            if not is_cloud(binding, "aws"):
                continue
            loc = binding.get("location") or {}
            fmt = binding.get("format") or "parquet"
            placement = _placement(packaging, exposure)
            database = loc.get("database")
            table = loc.get("table")
            bucket = loc.get("bucket")
            stream = loc.get("stream")
            namespace = loc.get("namespace") or loc.get("workgroup")

            # Glue catalog resources — only file/lakehouse formats use
            # the Glue catalog (mirrors ``_emit_glue``'s gate). An Iceberg
            # table in another catalog is not imported: a Glue table of its
            # name would be adopted into state as if the contract owned it.
            in_glue = _glue_cataloged(binding, fmt) and not aws_redshift.keeps_table(
                contract, exposure
            )
            if database and catalog_id and in_glue:
                db_key = safe_ident(f"{cid}_{database}")
                if not placement.database_referenced:
                    # provider id: ``{catalog_id}:{name}``
                    _add(
                        f"aws_glue_catalog_database.{db_key}",
                        f"{catalog_id}:{database}",
                    )
                if table:
                    table_key = safe_ident(f"{cid}_{database}_{table}")
                    # provider id: ``{catalog_id}:{database}:{name}``. A table holds a
                    # team's data: it is taken over only on --adopt-tables, and only
                    # when it matches the contract (``iac/adoption.py``).
                    _add(
                        f"aws_glue_catalog_table.{table_key}",
                        f"{catalog_id}:{database}:{table}",
                        table=f"{database}.{table}",
                    )

            # S3 bucket — provider id is the bucket name.
            if bucket and not placement.bucket_referenced:
                bucket_key = safe_ident(f"{cid}_{bucket}")
                _add(f"aws_s3_bucket.{bucket_key}", bucket)

            # Kinesis stream — provider id is the stream name.
            if stream:
                stream_key = safe_ident(f"{cid}_{stream}")
                _add(f"aws_kinesis_stream.{stream_key}", stream)

            # Redshift Serverless namespace — provider id is the
            # namespace name.
            if namespace:
                ns_key = safe_ident(f"{cid}_{namespace}")
                _add(f"aws_redshiftserverless_namespace.{ns_key}", namespace)

        # The bucket's lifecycle and default-encryption configurations, for
        # exactly the owned buckets the emit writes them on. Each is one
        # authoritative object per bucket: without the import an adopted
        # bucket's plan shows ``+ create`` while S3 silently replaces the
        # operator's lifecycle rules and default key; imported, the plan shows
        # the in-place change. Provider id is the bucket name for both. A
        # bucket with no lifecycle configuration fails its import, which
        # ``_adopt_existing`` tolerates; every bucket has a default encryption.
        for state in _storage_by_bucket(contract, cid).values():
            if state.rules:
                _add(f"aws_s3_bucket_lifecycle_configuration.{state.bucket_key}", state.bucket)
            if state.kms is not None:
                _add(
                    f"aws_s3_bucket_server_side_encryption_configuration.{state.bucket_key}",
                    state.bucket,
                )

        skipped = aws_maintained.unmanaged(contract).addresses()
        return [block for block in blocks if block.to not in skipped]

    #: Why a Glue table could not be looked for, when ``discover_imports`` offers none for
    #: a table the contract names: its import id needs the account.
    table_adoption_hint = (
        "A Glue table's import id names the AWS account: set AWS_ACCOUNT_ID, or run with "
        "credentials sts:GetCallerIdentity accepts."
    )

    def adoptable_tables(self, contract: Mapping[str, Any]) -> Dict[str, str]:
        """``{address: "<database>.<table>"}`` of every Glue table the contract names.

        The tables :meth:`discover_imports` looks for, under the same gate
        (``_glue_cataloged``), whether or not the account id is known: ``--adopt-tables``
        refuses a run that could not look for one of them.
        """
        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        tables: Dict[str, str] = {}
        for exposure in contract.get("exposes") or []:
            binding = exposure.get("binding") or {}
            if not is_cloud(binding, "aws") or aws_redshift.keeps_table(contract, exposure):
                continue
            loc = binding.get("location") or {}
            database, table = loc.get("database"), loc.get("table")
            if database and table and _glue_cataloged(binding, binding.get("format") or "parquet"):
                key = safe_ident(f"{cid}_{database}_{table}")
                tables[f"aws_glue_catalog_table.{key}"] = f"{database}.{table}"
        skipped = aws_maintained.unmanaged(contract).addresses()
        return {address: name for address, name in tables.items() if address not in skipped}

    def table_made_by_forge(self, values: Mapping[str, Any], contract: Mapping[str, Any]) -> bool:
        """Did forge make this Glue table, for this product? Its module sets ``managed_by:
        fluid`` among the table's parameters on create (:func:`_emit_glue`), with the
        product id in ``fluid_product_id`` and, up to 50 KB, the contract in
        ``fluid_contract``; ``ignore_changes`` keeps them, and Iceberg's commits do too.
        ``values`` is the table in state, as the brownfield look-up imported it.

        Only the marker and the exact product id together make the table this product's.
        The id is read from ``fluid_product_id``; only a table without that parameter
        (made before forge set it) falls back to the recorded contract's top-level ``id:``
        line, with no YAML parse of catalog text. A table with neither, or with a record
        that names no id or another one, is not this product's: ``--adopt-tables``
        compares it like any table forge did not make.
        """
        parameters = _forge_parameters(values)
        product = str(contract.get("id") or "")
        return parameters is not None and bool(product) and _named_product(parameters) == product

    def table_names_no_product(self, values: Mapping[str, Any]) -> bool:
        """Does this Glue table carry forge's marker but name no product? Forge made it
        before it set ``fluid_product_id``, from a contract over 50 KB, whose record it
        dropped: it may be any product's. ``values`` is the table in state."""
        parameters = _forge_parameters(values)
        return parameters is not None and _named_product(parameters) is None

    def update_hold(
        self, change: Mapping[str, Any], declared: Mapping[str, Any]
    ) -> Optional[TableHold]:
        """The hold on a resource the saved plan updates in place: a live Iceberg Glue
        table is never updated in place, whatever brought it into the plan
        (``aws_adoption.iceberg_update_hold``). ``change`` is the resource's change as
        ``tofu show -json`` prints it, ``declared`` its body in the module."""
        if change.get("type") != "aws_glue_catalog_table":
            return None
        from .aws_adoption import iceberg_update_hold

        detail = change.get("change")
        return iceberg_update_hold(detail if isinstance(detail, Mapping) else {}, declared)

    def review_table_adoption(
        self, change: Mapping[str, Any], declared: Mapping[str, Any]
    ) -> Tuple[List[str], List[str]]:
        """``(differences, updates)`` of adopting the Glue table one saved-plan change
        imports (``aws_adoption.review_glue_table``)."""
        from .aws_adoption import review_glue_table

        return review_glue_table(change, declared)

    def provider_block(self) -> Dict[str, Any]:
        """Static provider configuration for the ``hashicorp/aws`` provider.

        On real AWS this is empty — the provider self-configures from the
        environment (credentials, region, and ``AWS_ENDPOINT_URL*`` service
        overrides are all read natively). When a custom endpoint IS set (i.e.
        the contract is being applied against LocalStack / moto / another
        emulator), emit the emulator-compatibility settings the provider can't
        infer from the environment:

        * ``s3_use_path_style`` — virtual-host addressing (``<bucket>.<host>``)
          can't resolve against a single-host emulator, so S3 bucket creates
          fail without path-style.
        * ``skip_credentials_validation`` / ``skip_requesting_account_id`` /
          ``skip_metadata_api_check`` / ``skip_region_validation`` — the
          STS / IAM / EC2-metadata validations the AWS provider runs on
          startup that an emulator doesn't fully implement.

        Gated on :func:`_has_custom_aws_endpoint`, so real-AWS applies are
        byte-for-byte unchanged (no provider block emitted). Mirrors
        LocalStack's documented Terraform provider setup. Without the account
        id, provider 6 builds Glue ids with an empty catalog, so each Glue
        database and table names its catalog (:func:`_emulator_catalog_id`).
        """
        if not _has_custom_aws_endpoint():
            return {}
        return {
            "s3_use_path_style": True,
            "skip_credentials_validation": True,
            "skip_requesting_account_id": True,
            "skip_metadata_api_check": True,
            "skip_region_validation": True,
        }

    def recorded_regions(self, resources: Iterable[Mapping[str, Any]]) -> set:
        """The regions existing state places resources in; see :func:`recorded_regions`."""
        return recorded_regions(resources)

    def plan_data_changes(self, plan: Mapping[str, Any]) -> List[str]:
        """The Glue tables the saved plan gives other column types or partition keys in
        place, or an Athena projection that can hide rows, and the bucket policies it rewrites
        without a ``Deny``; each needs ``--allow-data-loss``. See
        :func:`glue_column_type_changes`, ``aws_layout.glue_partition_key_changes``,
        ``aws_table_parameters.projection_changes`` and ``aws_lf_files.lost_denies``."""
        return [
            *glue_column_type_changes(plan),
            *aws_layout.glue_partition_key_changes(plan),
            *aws_table_parameters.projection_changes(plan),
            *aws_lf_files.lost_denies(plan),
        ]

    def replaced_layouts(
        self, plan: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
    ) -> List[ReplacedLayout]:
        """The live Glue tables the saved plan replaces for their partition keys
        (``aws_layout_trigger.replaced_layouts``)."""
        return aws_layout_trigger.replaced_layouts(plan)

    def known_layouts(
        self, plan: Mapping[str, Any], contract: Mapping[str, Any]
    ) -> Dict[str, KnownLayout]:
        """The Glue tables of this product that the saved plan replaces only because the state
        holds no record of their partition keys (``aws_layout_trigger.known_layouts``), by the
        marker :meth:`table_made_by_forge` reads."""
        return aws_layout_trigger.known_layouts(
            plan, lambda values: self.table_made_by_forge(values, contract)
        )

    def unkept_layouts(
        self, plan: Mapping[str, Any], known: Mapping[str, KnownLayout]
    ) -> List[str]:
        """Which of those tables a plan does not keep (``aws_layout_trigger.unkept_layouts``)."""
        return aws_layout_trigger.unkept_layouts(plan, known)

    #: The kinds :meth:`removed_access` judges, so the engine reads the plan back for them.
    removed_access_types = ("aws_s3_bucket_policy",)

    def removed_access(self, plan: Mapping[str, Any]) -> List[str]:
        """The bucket policies the saved plan destroys that only let readers in
        (``aws_lf_files.removed_reader_policies``): access, and no data, is what goes."""
        return aws_lf_files.removed_reader_policies(plan)

    def unwritten_parameters(self, plan: Mapping[str, Any]) -> Dict[str, TableHold]:
        """The live parameters of a partitioned Glue table that the saved plan would remove
        and the contract does not write (``aws_table_parameters.unwritten_parameters``)."""
        return aws_table_parameters.unwritten_parameters(plan)

    def dropped_projections(
        self, plan: Mapping[str, Any], declared: Mapping[str, Mapping[str, Any]]
    ) -> Dict[str, TableHold]:
        """The Glue tables whose partition keys the saved plan drops while a live projection
        stays (``aws_table_parameters.dropped_projections``)."""
        return aws_table_parameters.dropped_projections(plan, declared)

    def unowned_table_writes(
        self, contract: Mapping[str, Any], read_plan: Callable[[], Any]
    ) -> List["aws_maintained.UnownedWrite"]:
        """The maintained tables of another owner that the saved plan would govern
        (``aws_maintained.unowned_writes``), by the marker :meth:`table_made_by_forge` reads."""

        def owner(values: Mapping[str, Any]) -> Optional[str]:
            parameters = _forge_parameters(values)
            return None if parameters is None else _named_product(parameters)

        return aws_maintained.unowned_writes(
            contract,
            read_plan,
            lambda values: self.table_made_by_forge(values, contract),
            owner,
        )

    def without_lookups(
        self, contract: Mapping[str, Any], state: Sequence[str], candidates: Sequence[str]
    ) -> Tuple[List[str], Tuple[str, ...]]:
        """``state`` without what is only looked up for a maintained table, and the container
        types that says nothing of (``aws_maintained.without_lookups``)."""
        return aws_maintained.without_lookups(contract, state, candidates)

    def plan_notices(self, contract: Mapping[str, Any]) -> List[str]:
        """The partitioned Glue tables Athena does not project, whose partitions need
        registering (``aws_layout.partition_registration_notes``), and the maintained tables
        a build without outputs keeps managed (``aws_maintained.silent_build_notes``)."""
        return [
            *aws_layout.partition_registration_notes(contract),
            *aws_maintained.silent_build_notes(contract),
        ]

    def retired_definitions(self, removals: Iterable[Tuple[str, str]]) -> List[str]:
        """The removals that hold no data, which the data-loss gate does not count: what a
        forge Spark build ran with (``aws_ingest.spark_definition``), destroyed when the build
        leaves the contract or the product goes."""
        return [addr for addr, kind in removals if aws_ingest.spark_definition(addr, kind)]

    def prepare_destroys(
        self,
        contract: Mapping[str, Any],
        destroyed: Iterable[Mapping[str, Any]],
        say: Optional[Callable[[str], None]] = None,
        dry_run: bool = False,
        client_factory: Optional[Callable[[str, str], Any]] = None,
    ) -> None:
        """Before ``tofu apply``: refuse an IAM policy the plan destroys that is still
        attached, then stop the forge Spark runs going on with what it destroys
        (``aws_spark_destroys``). ``dry_run`` reads and changes nothing."""
        from .aws_spark_destroys import prepare

        prepare(destroyed, say or print, dry_run=dry_run, clients=client_factory)

    def provider_block_for(self, contract: Mapping[str, Any]) -> Dict[str, Any]:
        """``provider_block``, plus the region the contract's AWS bindings name.

        The provider took its region from the environment alone. A contract
        bound to eu-west-1, applied from a shell whose default region was
        us-east-1, created its bucket and Glue database in us-east-1 while the
        sovereignty check passed for eu-west-1, and a teardown that looked in
        eu-west-1 then reported them gone. The binding's region now goes on the
        provider, so it wins over the environment. Only when every AWS binding
        agrees: one provider block has one region, so a contract spanning two
        keeps the environment's and is logged (per-resource ``region`` needs
        provider v6).
        """
        cfg = dict(self.provider_block())
        for index, expose in enumerate(contract.get("exposes") or []):
            binding = expose.get("binding") or {}
            raw = (binding.get("location") or {}).get("region")
            # A region code with whitespace around it (a YAML ``|`` block ends in a
            # newline) is refused. Dropping it leaves the provider on the
            # environment's region; pinning it stripped applies a region the
            # sovereignty policy, which reads the value as written, never checked.
            if (
                is_cloud(binding, "aws")
                and isinstance(raw, str)
                and raw != raw.strip()
                and _AWS_REGION_RE.match(raw.strip())
            ):
                raise UnsupportedBindingError(
                    "aws-region-whitespace",
                    f"exposes[{expose.get('exposeId') or index}] binding.location.region is "
                    f"{raw!r}: a region code with whitespace around it. The sovereignty policy "
                    "checks the region as written, so it is refused rather than pinned stripped.",
                    (
                        f"Write the region alone: region: {raw.strip()} (a YAML '|' block ends "
                        "the value in a newline).",
                    ),
                )
        named = _named_regions(contract)
        regions = named_region_codes(contract)
        if named - set(regions):
            # Not the values: a region may be filled in from the environment.
            LOG.debug("aws_binding_region_not_a_region_code count=%d", len(named - set(regions)))
        if len(regions) == 1:
            cfg["region"] = regions[0]
        elif len(regions) > 1:
            from ...policy.sovereignty import may_show_region

            LOG.warning(
                "aws_bindings_span_regions regions=%s: the provider region comes from the "
                "environment",
                ",".join(
                    r if may_show_region(r) else "(one the tables do not know)" for r in regions
                ),
            )
        return cfg


#: Bindings whose ``location.database`` field names a Glue catalog
#: database (the mesh-interface case). For Redshift-flavoured formats
#: the ``database`` field names a *Redshift* database internal to the
#: workgroup and must NOT trigger a Glue catalog emit — doing so used
#: to create a phantom Glue DB called ``"fluid"`` per Redshift test
#: that collided across runs and broke applies with
#: ``AlreadyExistsException``.
_GLUE_CATALOG_FORMATS: frozenset = frozenset(
    {"iceberg", "parquet", "csv", "json", "avro", "orc", "delta"}
)


def _glue_cataloged(binding: Mapping[str, Any], fmt: Any) -> bool:
    """THE gate of every resource that is, or names, the binding's Glue table.

    Two halves. ``fmt`` (as the caller resolved it) must be a format Glue
    catalogs (:data:`_GLUE_CATALOG_FORMATS`), and an Iceberg table must also
    live in the Glue catalog (``_iceberg_catalog.is_glue_cataloged``: no
    ``location.catalog`` on AWS means Glue). A ``catalog: lakekeeper`` (REST,
    Polaris, Unity, Nessie...) table lives in THAT catalog: the sink streams to
    it over REST and dbt writes it there, while this emitter used to create a
    second, metadata-less Glue table of the same name beside it.

    Every gate reads this one predicate: the Glue database and table
    (:func:`_emit_glue`), their imports (:meth:`AwsIacPlugin.discover_imports`),
    the Lake Formation grants, tags and filters (:func:`_emit_lakeformation`),
    the LF bucket policy, the column checks and ``fluid diff``'s Glue
    inspector. A Lake Formation resource that passes a gate the Glue table did
    not references an undeclared ``aws_glue_catalog_table`` and ``tofu
    validate`` fails. The S3 bucket is not gated: a REST catalog's storage
    profile still needs it.
    """
    return str(fmt or "").lower() in _GLUE_CATALOG_FORMATS and is_glue_cataloged(binding)


def refuse_lake_formation_on_external_catalog(
    exposure: Mapping[str, Any], binding: Mapping[str, Any], index: int = 0
) -> None:
    """Refuse ``governance.lakeFormation`` on an Iceberg table another catalog owns.

    Lake Formation governs tables of the Glue Data Catalog. Every per-expose LF
    resource names the Glue table (grants, LF-tags, data-cells filters) and
    :func:`_glue_cataloged` emits none for a Lakekeeper or other REST-catalog
    table, so the block would be dropped without a word: the grants a reviewer
    read in the contract would control nothing. Called by
    :meth:`AwsIacPlugin.emit` and by ``governance_validation.validate_governance``,
    so it is refused at ``fluid validate`` with the message ``fluid apply`` gives.
    """
    governance = binding.get("governance")
    if not isinstance(governance, Mapping) or not governance.get("lakeFormation"):
        return
    if is_glue_cataloged(binding):
        return
    kind = binding_catalog_kind(binding)
    if catalog_kind_info(kind).family == FAMILY_UNKNOWN:
        # A typo is not a catalog: refuse_unknown_iceberg_catalog names it,
        # and "govern access in the <typo> catalog" would send the author astray.
        return
    raise UnsupportedBindingError(
        "lake-formation-needs-glue-catalog",
        f"exposes[{_expose_id(exposure) or index}] declares governance.lakeFormation, but "
        f"its Iceberg table lives in the {kind!r} catalog (location.catalog), not in AWS "
        "Glue. Lake Formation governs only Glue Data Catalog tables, so its grants, LF-tags "
        "and filters would have no table to name and would not be applied.",
        (
            f"Govern access in the {kind} catalog itself and remove governance.lakeFormation "
            "from this binding.",
            "Remove location.catalog (or set it to 'glue') to keep the table in the Glue "
            "catalog under Lake Formation.",
        ),
    )


def refuse_unknown_iceberg_catalog(
    exposure: Mapping[str, Any], binding: Mapping[str, Any], index: int = 0
) -> None:
    """Refuse an Iceberg ``location.catalog`` value no row of the table knows.

    ``fluid validate`` already reports it, but ``fluid apply`` does not run
    that gate, and on AWS the answer decides whether a Glue table exists: a
    typo (``catalog: glu``) would otherwise apply with no Glue table and no
    word. Fail closed with the accepted spellings instead.
    """
    if not is_iceberg_format(binding.get("format")):
        return
    loc = binding.get("location")
    raw = loc.get("catalog") if isinstance(loc, Mapping) else None
    if not raw or catalog_kind_info(raw).family != FAMILY_UNKNOWN:
        return
    raise UnsupportedBindingError(
        "unknown-iceberg-catalog",
        f"exposes[{_expose_id(exposure) or index}] names Iceberg catalog {raw!r} "
        "(location.catalog), which FLUID does not know, so it cannot tell whether the "
        "table belongs in AWS Glue.",
        (
            "Use one of: " + ", ".join(known_catalog_kinds()) + ".",
            "Remove location.catalog to keep the table in the Glue catalog.",
        ),
    )


#: Hive storage classes per file format, for query engines (Athena, Spark)
#: that read a Glue table through them. Iceberg is read through its metadata,
#: not these, and is deliberately absent.
_GLUE_HIVE_STORAGE: Dict[str, Dict[str, Any]] = {
    "parquet": {
        "input_format": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat",
        "output_format": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat",
        "ser_de_info": {
            "serialization_library": "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe",
            "parameters": {"serialization.format": "1"},
        },
    },
}


def _emit_referenced_containers(
    data: Dict[str, Any], contract: Mapping[str, Any], cid: str
) -> None:
    """Add ``data`` lookups for every REFERENCED container that has one.

    The gates mirror :func:`_emit_s3` exactly — same truthiness check — so
    the emitted ``data`` block and the ``resource`` block can never disagree
    about which containers exist. A mismatch shows up as either an orphan
    data source or a dangling ``${data.…}`` reference that fails ``tofu
    validate``.
    """
    packaging = resolve_packaging(contract)
    if packaging.is_legacy:
        return
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") or {}
        if not is_cloud(binding, "aws"):
            continue
        loc = binding.get("location") or {}
        placement = _placement(packaging, exposure)

        # NB: a REFERENCED Glue database emits NO data source —
        # ``hashicorp/aws`` has no ``aws_glue_catalog_database`` data source,
        # so consumers inline the literal name instead (see
        # :func:`_glue_db_ref`). Only the S3 bucket is looked up.
        if loc.get("bucket") and placement.bucket_referenced:
            # Resolved through the single canonical derivation so the key
            # here and the ``${data.aws_s3_bucket.<key>.id}`` references
            # ``_emit_lakeformation`` writes can never disagree.
            bucket = _referenced_bucket_name(loc)
            data.setdefault("aws_s3_bucket", {}).setdefault(
                safe_ident(f"{cid}_{bucket}"), {"bucket": bucket}
            )


def _emit_glue(
    resources: Dict[str, Any],
    schema: List[Mapping[str, Any]],
    cid: str,
    tags: Dict[str, str],
    *,
    binding: Mapping[str, Any],
    contract: Optional[Mapping[str, Any]] = None,
    placement: _Placement = _LEGACY_PLACEMENT,
    labels: Optional[Mapping[str, str]] = None,
    expose: str = "?",
    layout: Callable[[], "aws_layout.GlueLayout"] = aws_layout.GlueLayout,
) -> None:
    """The binding's Glue database and table. ``layout`` derives the table's
    partitioning (``aws_layout.glue_layout``), called once the table is known to be
    written and its column types pass."""
    loc = binding.get("location") or {}
    fmt = binding.get("format") or "parquet"
    database = loc.get("database")
    if not database:
        return
    # Only file/lakehouse formats use the Glue catalog as their
    # storage-and-schema registry. The Redshift formats (whose
    # ``database`` is internal to the workgroup) skip this emit, and so does
    # an Iceberg table another catalog owns (see :func:`_glue_cataloged`). A
    # file format that Redshift Serverless keeps does not get here
    # (``aws_redshift.keeps_table``).
    if not _glue_cataloged(binding, fmt):
        return
    db_name = safe_ident(f"{cid}_{database}")
    if not placement.database_referenced:
        # ``parameters`` and other Lake-Formation-managed fields drift
        # post-create (AWS sets things like ``CreatedBy``,
        # ``last_commit_time``, LF auto-flags). See the table emit below
        # for the same rationale.
        resources.setdefault("aws_glue_catalog_database", {}).setdefault(
            db_name,
            {
                "name": database,
                **_emulator_catalog_id(),
                "lifecycle": {"ignore_changes": ["parameters"]},
            },
        )

    table = loc.get("table")
    if not table:
        return
    # The IaC plugin now owns the catalog-metadata enrichments the
    # old ``catalog_registrars.glue`` registrar used to push via
    # ``glue:UpdateTable`` (retired in this branch). Folding it here
    # gives a single source of truth + drift detection — the registrar
    # had write-once-on-create semantics and never reconciled the
    # parameters again. Mirrors how the Glue Terraform Registry
    # examples model catalog metadata + descriptions in one resource.
    # A column Glue cannot hold is refused, not written as ``string``: the same
    # findings ``fluid validate`` reports (:func:`validate_aws_column_types`).
    refusal, _lossy = _glue_column_type_findings(expose, schema)
    if refusal is not None:
        raise refusal
    # Partition keys leave ``columns``: Hive and Glue refuse a column in both.
    table_layout = layout()
    storage: Dict[str, Any] = {"columns": _columns(schema, leave_out=table_layout.names)}
    # Athena reads a Glue table through the Hive input format and SerDe the
    # table declares. Without them every query failed with HIVE_UNSUPPORTED_FORMAT
    # "Unable to create input format", measured against real Athena, while the
    # data sat correctly under the table's location. Parquet only: it is what the
    # builds write, and the one checked live. The classes are the ones the
    # aws_glue_catalog_table documentation uses for Parquet.
    storage.update(_GLUE_HIVE_STORAGE.get(str(fmt or "").lower(), {}))
    # Single canonical warehouse writer (RFC §7): identical derivation to the
    # native planner.
    #
    # SECURITY: contract-derived bucket/path must NEVER reach a raw ``TofuExpr``.
    # ``TofuExpr`` tells the renderer to leave ``${...}`` un-escaped, so wrapping
    # contract content would let a malicious binding inject OpenTofu
    # interpolation (e.g. ``${file("/etc/passwd")}``) into the emitted module —
    # bypassing ``_escape_tofu_literals``. The ONLY deliberate interpolation here
    # is the emitter's own account-id fallback token. So: when the bucket is the
    # emitter fallback, the contract-derived path is explicitly escaped before it
    # goes inside the TofuExpr; otherwise the whole value is a plain literal that
    # the renderer escapes at render time. Fallback is decided on the raw input
    # (``bucket_uses_fallback``), which a contract cannot spoof.
    bucket, path = _warehouse.normalize_location(loc, account_ref=_CALLER_ACCOUNT_TOKEN)
    if is_iceberg_format(fmt):
        # Iceberg keeps a table's location without the trailing slash
        # (``LocationUtil.stripTrailingSlash``), and every commit writes it back into Glue
        # (``GlueTableOperations``). With the slash here, each plan after a commit updated
        # the table to put it back: an ``UpdateTable`` beside a running stream's commits.
        path = path.rstrip("/")
    # ``s3://bucket`` for an Iceberg table at a bucket's root, as Iceberg keeps that too.
    sep = "/" if path or not is_iceberg_format(fmt) else ""
    if _warehouse.bucket_uses_fallback(loc):
        storage["location"] = TofuExpr(f"s3://{bucket}{sep}{_literal(path)}")
    else:
        storage["location"] = f"s3://{bucket}{sep}{path}"
    parameters: Dict[str, str] = {"classification": fmt, "managed_by": "fluid"}
    if "iceberg" in str(fmt).lower():
        # AWS Glue / Athena identify an Iceberg table via this parameter. For a Glue-
        # cataloged Iceberg table Glue sets it itself (_add_iceberg_metadata drops it).
        parameters["table_type"] = "ICEBERG"

    # Contract-driven enrichments (absorbed from the retired registrar).
    description = ""
    if contract is not None:
        # The product this table is made for, whatever the contract's size (the
        # ``fluid_contract`` record below is dropped over 50 KB): a later run of the same
        # product re-attaches the table by it (``table_made_by_forge``). Set before the
        # governance labels, which never overwrite a parameter set here.
        product_id = contract.get("id")
        if product_id:
            parameters[PRODUCT_ID_PARAMETER] = str(product_id)
        meta = contract.get("metadata") or {}
        layer = meta.get("layer")
        product_type = meta.get("productType")
        domain = contract.get("domain")
        version = contract.get("fluidVersion")
        if layer:
            parameters["fluid_layer"] = str(layer)
        if product_type:
            parameters["fluid_product_type"] = str(product_type)
        if domain:
            parameters[KEY_DOMAIN] = str(domain)
        # The cost-attribution keys (``attribution/keys.py``). ``fluid_contract`` stays the
        # recorded contract below, and the product id stays as written, which
        # ``table_made_by_forge`` matches.
        for key, value in tags_for("aws", contract).items():
            if key not in (KEY_PRODUCT_ID, CONTRACT_RECORD_PARAMETER, *_LEGACY_AWS_KEYS):
                parameters[key] = value
        if version:
            parameters["fluid_version"] = str(version)
        # The packaging pool id, alongside the other ``fluid_*`` catalog
        # parameters, so a Glue/Athena consumer can attribute the table to
        # its platform pool. Absent for every contract with no packaging
        # block, which is what keeps the byte-parity pin green.
        if placement.pool:
            parameters["fluid_pool"] = str(placement.pool)
        # The contract's governance labels (classification, jurisdiction, regulation
        # and its own labels; ``iac/governance_labels.py``), beside fluid's own
        # parameters, which they never overwrite: ``classification`` is the format.
        for key, value in (labels or {}).items():
            parameters.setdefault(key, value)
        # Column-level tags from the contract's ``schema[].tags`` field
        # (already in v0.7.3 — ``$defs.column.properties.tags``). Emitted
        # as the legacy ``forge.pii.<col>`` Glue parameter the retired
        # registrar used to push, so existing analyst dashboards built
        # on those parameter keys keep working. No new schema fields
        # needed — we read what the contract already carries.
        for col in schema or []:
            col_tags = col.get("tags") or []
            if col_tags:
                parameters[f"forge.pii.{col.get('name')}"] = ",".join(str(t) for t in col_tags)
        # ``fluid_contract`` carries the canonical FLUID YAML so the
        # AWS console + boto3 GetTable callers see the full contract
        # without leaving the catalog: as its author wrote it, and
        # masked (``iac/contract_record.py``). Left out over 50KB, which is
        # well under Glue's ``Parameters`` value limit (512KB per
        # value, 8 MB per map).
        try:
            fluid_yaml = contract_record_yaml(contract, sort_keys=False)
            if len(fluid_yaml) <= 50_000:
                parameters[CONTRACT_RECORD_PARAMETER] = fluid_yaml
        except Exception:  # noqa: BLE001 — best-effort, drop on yaml error
            pass

        # Table-level description — first non-empty of
        # ``metadata.description`` / contract-level ``description``.
        # We deliberately do NOT fall back to ``contract.name`` because
        # name is an identifier, not a free-text description; the
        # Glue console renders it as the header which would duplicate
        # the table name with no analyst value.
        description = meta.get("description") or contract.get("description") or ""

    table_body: Dict[str, Any] = {
        "name": table,
        "database_name": _glue_db_ref(db_name, database, referenced=placement.database_referenced),
        "table_type": "EXTERNAL_TABLE",
        "parameters": parameters,
        "storage_descriptor": storage,
        # AWS Glue silently augments tables post-create with operational
        # parameters (``CrawlerSchemaDeserializerVersion``,
        # ``UPDATED_BY_CRAWLER``, Lake Formation auto-flags, last-updated
        # timestamps, ...). Re-applying our credentials-free .tf.json
        # would then plan an "update" to reset those — non-idempotent
        # churn that has no semantic effect. ``ignore_changes`` on the
        # whole ``parameters`` map keeps post-apply state aligned;
        # forge-cli's own parameters (``classification`` / ``managed_by``
        # / ``table_type`` / ``fluid_*``) ARE set on Create so they
        # always start correctly. To force a contract-driven re-set
        # use ``--mode replace`` or ``tofu taint``.
        "lifecycle": {"ignore_changes": ["parameters"]},
    }
    if description:
        table_body["description"] = description
    if is_iceberg_format(fmt):
        _add_iceberg_metadata(table_body, loc, cid, placement)
    table_body.update(_emulator_catalog_id())

    table_key = safe_ident(f"{cid}_{database}_{table}")
    if table_layout.keys:
        _partition_table(resources, table_body, table_key, table_layout)
    resources.setdefault("aws_glue_catalog_table", {})[table_key] = table_body
    if contract is not None:
        _emit_table_optimizers(resources, contract, expose, table_key)


#: Glue's own defaults, which an optimizer is emitted without: an argument a newer
#: ``hashicorp/aws`` added (``compaction_configuration`` 6.58.0, ``run_rate_in_hours``
#: 6.13.0) is written only when the contract asks for something else.
_GLUE_COMPACTION_DEFAULT = "binpack"
_GLUE_RUN_RATE_DEFAULT = 24


def _emit_table_optimizers(
    resources: Dict[str, Any], contract: Mapping[str, Any], expose: str, table_key: str
) -> None:
    """The Glue Data Catalog's table optimizers of an expose whose
    ``iceberg.maintenance`` is ``backend: glue`` (``fluid_build/maintenance``): one
    ``aws_glue_catalog_table_optimizer`` per declared step, compaction, retention (the
    snapshots' expiry) and orphan file deletion, each run by AWS as ``roleArn``."""
    from fluid_build.maintenance.spec import declares_maintenance, read_maintenance

    if not declares_maintenance(contract):
        return
    tables, errors = read_maintenance(contract)
    tm = next((t for t in tables if t.expose_id == expose and t.backend == "glue"), None)
    if errors and tm is None:
        mine = [e for e in errors if e.startswith(f"exposes[{expose}].")]
        if mine:
            raise UnsupportedBindingError(
                "iceberg-maintenance",
                f"{mine[0]}.",
                ("Fix the field the message names; fluid validate reports the same.",),
            )
    if tm is None:
        return
    table = f"aws_glue_catalog_table.{table_key}"
    base = {
        "catalog_id": tofu_ref("data.aws_caller_identity.fluid_lf_caller.account_id"),
        "database_name": tofu_ref(f"{table}.database_name"),
        "table_name": tofu_ref(f"{table}.name"),
    }
    optimizers = resources.setdefault("aws_glue_catalog_table_optimizer", {})
    if tm.compaction is not None:
        configuration: Dict[str, Any] = {"role_arn": tm.role_arn, "enabled": True}
        iceberg: Dict[str, Any] = {}
        if tm.compaction.strategy != _GLUE_COMPACTION_DEFAULT:
            iceberg["strategy"] = tm.compaction.strategy
        if tm.compaction.min_input_files is not None:
            iceberg["min_input_files"] = tm.compaction.min_input_files
        if tm.compaction.delete_file_threshold is not None:
            iceberg["delete_file_threshold"] = tm.compaction.delete_file_threshold
        if iceberg:
            configuration["compaction_configuration"] = {"iceberg_configuration": iceberg}
        optimizers[f"{table_key}_compaction"] = {
            **base,
            "type": "compaction",
            "configuration": configuration,
        }
    rate = (
        {"run_rate_in_hours": tm.run_every_hours}
        if tm.run_every_hours != _GLUE_RUN_RATE_DEFAULT
        else {}
    )
    if tm.expire is not None:
        optimizers[f"{table_key}_retention"] = {
            **base,
            "type": "retention",
            "configuration": {
                "role_arn": tm.role_arn,
                "enabled": True,
                "retention_configuration": {
                    "iceberg_configuration": {
                        "snapshot_retention_period_in_days": tm.expire.older_than_seconds // 86400,
                        "number_of_snapshots_to_retain": tm.expire.retain_last,
                        "clean_expired_files": tm.expire.clean_expired_files,
                        **rate,
                    }
                },
            },
        }
    if tm.orphans is not None:
        optimizers[f"{table_key}_orphan_file_deletion"] = {
            **base,
            "type": "orphan_file_deletion",
            "configuration": {
                "role_arn": tm.role_arn,
                "enabled": True,
                "orphan_file_deletion_configuration": {
                    "iceberg_configuration": {
                        "orphan_file_retention_period_in_days": (
                            tm.orphans.older_than_seconds // 86400
                        ),
                        **rate,
                    }
                },
            },
        }


def _partition_table(
    resources: Dict[str, Any], table_body: Dict[str, Any], table_key: str, layout: Any
) -> None:
    """The table's partition keys, Athena's projection parameters, and the replace trigger.

    ``partition_keys`` is not ForceNew in ``hashicorp/aws``, so a ``terraform_data``
    holding the keys (the OpenTofu documentation's ``replace_triggered_by`` pattern for a
    plain value, as the BigQuery emitter's ``_partition_table``) replaces the table when
    they change; the data-loss gate counts the removal. The projection changes in place:
    the trigger ignores it, and the table ignores its other parameters by key, not
    ``parameters`` as a whole. An unpartitioned table emits none of this, so its module
    is unchanged.
    """
    table_body["partition_keys"] = [key.as_glue() for key in layout.keys]
    ignored = aws_table_parameters.ignored_parameters(table_body["parameters"])
    table_body["parameters"].update(layout.projection)
    trigger = aws_layout.partition_trigger(table_key)
    resources.setdefault("terraform_data", {})[trigger] = {
        "input": layout.trigger_input(),
        "lifecycle": {"ignore_changes": list(aws_layout.TRIGGER_IGNORES)},
    }
    table_body["lifecycle"] = {
        "ignore_changes": ignored,
        "replace_triggered_by": [f"terraform_data.{trigger}"],
    }


def _replace_grants_with_partitioned_tables(resources: Dict[str, Any]) -> None:
    """Recreate the Lake Formation resources on a table its layout trigger replaces.

    Deleting a Glue table revokes the Lake Formation permissions, LF-tag
    associations and data cells filters on it, and the table that replaces it starts
    with none. ``tofu`` cannot see that: each names the table by ``name`` and
    ``database_name``, the same strings before and after, so it planned them as
    unchanged and the new table stood ungoverned until the next apply. The same
    trigger replaces them with the table.
    """
    tables = resources.get("aws_glue_catalog_table") or {}
    triggers = {
        key: aws_layout.partition_trigger(key)
        for key, body in tables.items()
        if isinstance(body, Mapping) and body.get("partition_keys")
    }
    if not triggers:
        return
    for kind, blocks in resources.items():
        if not kind.startswith("aws_lakeformation_") or not isinstance(blocks, dict):
            continue
        for body in blocks.values():
            text = json.dumps(body, default=str)
            fired = [
                f"terraform_data.{trigger}"
                for key, trigger in triggers.items()
                if f"aws_glue_catalog_table.{key}." in text
            ]
            if fired:
                lifecycle = body.setdefault("lifecycle", {})
                lifecycle["replace_triggered_by"] = sorted(
                    set(lifecycle.get("replace_triggered_by") or []) | set(fired)
                )


def _add_iceberg_metadata(
    table_body: Dict[str, Any], loc: Mapping[str, Any], cid: str, placement: _Placement
) -> None:
    """Have Glue write a new Iceberg table's first metadata file, so Athena reads it at once.

    Without ``open_table_format_input`` the table is registered with no
    ``metadata_location``, and Athena and every Iceberg engine refuse it until something
    writes one. Its ``iceberg_input`` arguments are ForceNew in ``hashicorp/aws`` and
    the block is never read back (``internal/service/glue/catalog_table.go``), so it is
    also in ``ignore_changes``:

    * a new table is created with it, as ``ignore_changes`` never applies to a create;
    * a table created before this, whose state has no block, keeps its prior value: no
      replace, so the data-loss gate stays quiet and the table keeps its data. Give it
      metadata with ``tofu taint`` or ``--mode replace`` once it is known to be empty;
    * an engine's commits change ``metadata_location`` and ``previous_metadata_location``,
      which ``parameters`` (already ignored) holds, and an update keeps both: the
      provider copies them from the live table into its ``UpdateTable`` call.

    Glue writes the file under the table's location with the applier's credentials, so
    the table waits for the bucket when this module creates it. Glue also sets
    ``table_type`` itself, and refuses a create that passes it.
    """
    table_body["open_table_format_input"] = {
        "iceberg_input": {"metadata_operation": "CREATE", "version": "2"}
    }
    # Glue sets these itself and refuses the call that passes them ("Cannot use reserved
    # parameters table_type or metadata_location while creating an iceberg table",
    # measured on real Glue). A table created before keeps its own: parameters are ignored.
    table_body["parameters"].pop("table_type", None)
    table_body["lifecycle"] = {"ignore_changes": ["parameters", "open_table_format_input"]}
    bucket = loc.get("bucket")
    if bucket and not placement.bucket_referenced:
        table_body["depends_on"] = [f"aws_s3_bucket.{safe_ident(f'{cid}_{bucket}')}"]


def _emit_s3(
    resources: Dict[str, Any],
    loc: Mapping[str, Any],
    cid: str,
    tags: Dict[str, str],
    *,
    placement: _Placement = _LEGACY_PLACEMENT,
) -> None:
    bucket = loc.get("bucket")
    if not bucket:
        return
    if placement.bucket_referenced:
        # A shared pool bucket is looked up in ``emit_data``, never created.
        # Critically it carries no ``force_destroy``: on a pool that flag
        # would let one tenant's ``tofu destroy`` delete every other
        # tenant's objects — the blast radius this feature exists to close.
        return
    resources.setdefault("aws_s3_bucket", {}).setdefault(
        safe_ident(f"{cid}_{bucket}"),
        {"bucket": bucket, "force_destroy": True, "tags": tags},
    )


def _emit_kinesis(
    resources: Dict[str, Any], loc: Mapping[str, Any], cid: str, tags: Dict[str, str]
) -> None:
    stream = loc.get("stream")
    if not stream:
        return
    resources.setdefault("aws_kinesis_stream", {}).setdefault(
        safe_ident(f"{cid}_{stream}"),
        {
            "name": stream,
            # On-demand capacity — auto-scales, no shard-count math.
            "stream_mode_details": [{"stream_mode": "ON_DEMAND"}],
            "tags": tags,
        },
    )


#: Planned ops ``_emit_from_actions`` leaves alone because something else owns
#: them: the data plane :meth:`AwsIacPlugin.emit` derives from ``exposes[]``
#: (see :class:`~fluid_build.iac.base.IacProviderPlugin`), the build steps the
#: build runners execute rather than provision, and the pre-replace backup copy
#: (``aws.s3.copy_prefix``, planned only for a destructive apply mode) whose
#: ``rollback_snapshot`` marker the apply's rollback writer records.
_OPS_OWNED_ELSEWHERE = frozenset(
    {
        "s3.ensure_bucket",
        "glue.ensure_database",
        "glue.ensure_table",
        "glue.ensure_iceberg_table",
        "dbt.prepare_profile",
        "athena.execute_query",
        "aws.s3.copy_prefix",
    }
)

#: Ops the AWS planner emits that nothing in the OpenTofu engine provisions
#: yet, each with what in the contract plans it and what to do instead. A
#: contract that plans one is refused by ``fluid validate``, ``fluid plan``,
#: ``fluid generate iac`` and ``fluid apply`` (:func:`refuse_unemitted_ops`):
#: an apply that exits 0 without the access policy, view or schedule the
#: contract declares reports a promise the tool does not keep (card usteZAAb).
#: An op leaves this table when its emitter lands.
#:
#: Every op the AWS planner can produce is in :data:`_ACTION_EMITTERS`, in
#: :data:`_OPS_OWNED_ELSEWHERE`, here, or is ``mwaa.ensure_environment``;
#: ``tests/iac/test_iac_aws_unemitted_ops.py`` fails when one is not.
_UNEMITTED_OPS: Dict[str, Tuple[str, str]] = {
    "iam.bind_glue_database": (
        "metadata.policies on an expose whose aws binding names binding.database",
        "Declare who reads the table as governance.lakeFormation.grants on the aws "
        "binding, which fluid apply writes, and drop metadata.policies from the aws overlay.",
    ),
    "iam.bind_s3_bucket": (
        "metadata.policies on an expose bound to platform s3",
        "Grant bucket access outside the contract (an IAM policy your platform team "
        "owns), and drop metadata.policies from the s3 overlay.",
    ),
    "athena.create_view": (
        "a view expose (kind: view) with binding.query",
        "Create the view in a build step (an Athena CREATE VIEW in your dbt project), "
        "and remove binding.query from the expose.",
    ),
    "redshift.ensure_schema": (
        "an expose bound to platform redshift with binding.schema",
        "Create the schema and table in a build step (dbt on Redshift). fluid apply "
        "provisions Redshift Serverless compute only (format redshift_serverless: a "
        "namespace and a workgroup), never a schema or table.",
    ),
    "redshift.ensure_table": (
        "a table expose bound to platform redshift with binding.table",
        "Create the schema and table in a build step (dbt on Redshift). fluid apply "
        "provisions Redshift Serverless compute only (format redshift_serverless: a "
        "namespace and a workgroup), never a schema or table.",
    ),
    "events.ensure_schedule": (
        "execution.trigger of type schedule",
        "Remove execution.trigger. To run the product on a schedule, use a scheduler that "
        "runs it (`fluid generate schedule` for airflow), or run "
        "`fluid apply --mode amend-and-build` on that cadence from Dagster, Prefect or CI.",
    ),
}
_OPS_NOT_YET_EMITTED = frozenset(_UNEMITTED_OPS)


def refuse_unemitted_ops(actions: Iterable[Any]) -> None:
    """Refuse a plan that lists an op the OpenTofu engine does not create yet.

    Every such op is named at once, with what in the contract planned it. An
    ``orchestration.tasks[]`` step is not refused: it runs in the scheduler, and
    its op is in the contract's own vocabulary (:func:`_account_for_unemitted_op`).
    """
    planned = sorted(
        {
            str(action.get("op"))
            for action in actions or ()
            if isinstance(action, Mapping)
            and isinstance(action.get("op"), str)
            and action["op"] in _UNEMITTED_OPS
            and not isinstance(action.get("orchestration"), Mapping)
        }
    )
    if not planned:
        return
    named = "; ".join(f"{op} (from {_UNEMITTED_OPS[op][0]})" for op in planned)
    raise UnsupportedBindingError(
        "aws-op-not-emitted",
        f"The AWS plan for this contract lists {named}. The OpenTofu engine does not "
        "create these yet, so fluid apply would report success without them.",
        tuple(dict.fromkeys(_UNEMITTED_OPS[op][1] for op in planned)),
    )


#: The op the AWS schedule planner (``providers/aws/plan/schedule.py``) plans
#: for ``orchestration.engine`` airflow or mwaa with an ``orchestration.schedule``.
_MWAA_OP = "mwaa.ensure_environment"


# The directory-name rule ``fluid schedule-sync`` applies to product scopes
# (cli/schedule_sync.py ``_SCOPE_NAME_RE``).
_PRODUCT_DIR_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]{0,127}")


class _MwaaRequest(NamedTuple):
    """What a contract that asks for MWAA says about the environment."""

    #: ``orchestration.mwaa.environmentName``, else ``mwaa-<contract id>``.
    name: str
    #: True when the contract names it: the user most likely runs it already.
    named: bool
    #: ``orchestration.mwaa.dagS3Path``: where the environment reads DAGs.
    dags: Optional[str]
    #: The contract id when it is a valid ``schedule-sync`` product directory
    #: name, else ``None``. ``schedule-sync`` (product delete scope, its
    #: default) refuses DAGs that are not inside a ``<product-id>/`` directory.
    product: Optional[str] = None


def _mwaa_requested(contract: Mapping[str, Any]) -> Optional[_MwaaRequest]:
    """The MWAA environment the contract asks for, or ``None``.

    The same test the AWS schedule planner applies before it plans
    :data:`_MWAA_OP` (``SchedulePlanner.plan_schedule_actions``: a schedule, and
    the engine is ``airflow`` or ``mwaa``), and the same name it gives the
    environment.
    """
    orchestration = contract.get("orchestration")
    if not isinstance(orchestration, Mapping) or not orchestration.get("schedule"):
        return None
    engine = orchestration.get("engine", "")
    if not isinstance(engine, str) or engine.lower() not in ("airflow", "mwaa"):
        return None
    mwaa = orchestration.get("mwaa")
    mwaa = mwaa if isinstance(mwaa, Mapping) else {}
    named = mwaa.get("environmentName")
    dags = mwaa.get("dagS3Path")
    contract_id = str(contract.get("id") or "")
    return _MwaaRequest(
        name=str(named) if named else f"mwaa-{contract.get('id', 'unknown')}",
        named=bool(named),
        dags=str(dags) if dags else None,
        product=contract_id if _PRODUCT_DIR_RE.fullmatch(contract_id) else None,
    )


def _refuse_mwaa_environment(name: Any, request: Optional[_MwaaRequest]) -> UnsupportedBindingError:
    """The contract asks for an MWAA environment, and OpenTofu cannot create it.

    ``aws_mwaa_environment`` requires ``network_configuration`` (two private
    ``subnet_ids`` and ``security_group_ids``), and the contract carries no
    network. Skipping the op let ``fluid apply`` report success with no
    Airflow environment, so it is refused instead.

    The way to keep Airflow is the Path-A push: ``fluid schedule-sync
    --scheduler mwaa`` copies the DAGs to the S3 folder the environment reads
    (``--destination``; its MWAA dispatch reads no ``--environment-name``),
    filled in from ``orchestration.mwaa.dagS3Path`` when the contract gives it.
    """
    shown = name if name else "?"
    named = bool(request and request.named and request.name == name)
    dags = request.dags if request else None
    # Printed as-is in a command line, so a control character in the
    # contract's path falls back to the placeholder rather than reach the terminal.
    dest = dags if dags and dags.isprintable() else "s3://<the environment's DAG bucket>/dags/"
    # schedule-sync mirrors each top-level directory of --dags-dir into the
    # same-named folder of the destination, and refuses loose files, so the DAG
    # is generated into dags/<product-id>/ for the pair to run as printed.
    product = request.product if request and request.product else "<product-id>"
    push = (
        f"`fluid generate schedule --scheduler airflow --output dags/{product}` and "
        f"`fluid schedule-sync --scheduler mwaa --dags-dir dags --destination {dest}`"
    )
    without = (
        "fluid apply still plans the environment while the contract has "
        "orchestration.schedule, so apply a copy of the contract without it."
    )
    if named:
        keep_airflow = (
            f"Your contract names the existing MWAA environment {shown!r}: push this "
            f"contract's DAG to it with {push}. {without}"
        )
    else:
        keep_airflow = (
            f"To keep Airflow, create the MWAA environment {shown!r} yourself (it needs your "
            f"VPC), then push this contract's DAG to it with {push}. {without}"
        )
    return UnsupportedBindingError(
        "mwaa-environment-not-emitted",
        f"The contract asks for the MWAA environment {shown!r} (orchestration.engine airflow "
        "or mwaa with orchestration.schedule), but the OpenTofu engine cannot create an "
        "aws_mwaa_environment: it needs a VPC network_configuration (subnets and security "
        "groups) that the contract does not carry. Applying would report success with no "
        "Airflow environment, so nothing was applied.",
        (
            "To schedule without an MWAA environment from forge, run the product from a "
            "scheduler you run (`fluid generate schedule` writes it for Airflow; Dagster, "
            "Prefect or CI can run `fluid apply --mode amend-and-build` on that cadence), and "
            "remove orchestration.schedule from what AWS is asked to do.",
            keep_airflow,
        ),
    )


def _emit_from_actions(
    resources: Dict[str, Any],
    actions: Iterable[Mapping[str, Any]],
    cid: str,
    contract: Mapping[str, Any],
) -> None:
    """Translate the planner's build / orchestration ops into ``hashicorp/aws`` resources.

    Covers Glue ETL jobs, Step Functions, and the Lambda schedule / event
    path (:data:`_ACTION_EMITTERS`) — inline Lambda source is zipped by
    ``data.archive_file`` (see :meth:`AwsIacPlugin.emit_data`). An op with no
    emitter goes to :func:`_account_for_unemitted_op`, so no planned op is
    dropped without a word.

    A contract that asks for MWAA is refused whatever ``actions`` holds, so
    the refusal follows the contract, not the planner that happened to run.
    ``actions`` may lack the environment op because no AWS planner produced
    it: ``native_actions`` in ``cli/generate_iac.py`` passes ``[]`` when the
    planner could not run or failed on an unrelated field (it logs that at
    DEBUG), and passes another cloud's ops when a multi-cloud contract's first
    expose is not on AWS and the user chose ``--provider aws`` (or
    ``FLUID_PROVIDER`` names another planner). Either way the module would
    lack the environment as silently as before. When the op is present, its
    ``environment_name`` is the one the refusal names.
    """
    planned = [action for action in actions or [] if isinstance(action, Mapping)]
    requested = _mwaa_requested(contract)
    if requested is not None and not any(action.get("op") == _MWAA_OP for action in planned):
        raise _refuse_mwaa_environment(requested.name, requested)
    refuse_unemitted_ops(planned)
    for action in planned:
        op = action.get("op")
        emitter = _ACTION_EMITTERS.get(op) if isinstance(op, str) else None
        if emitter is not None:
            emitter(resources, action, cid)
        else:
            _account_for_unemitted_op(action, requested)


def _account_for_unemitted_op(action: Mapping[str, Any], requested: Optional[_MwaaRequest]) -> None:
    """Pass, refuse, or name in a warning a planned op the emitter has no translation for.

    A data-plane or build op owned elsewhere (``_OPS_OWNED_ELSEWHERE``) passes.
    :data:`_MWAA_OP` is refused (:func:`_refuse_mwaa_environment`; a contract
    that asks for it is refused before the loop, in :func:`_emit_from_actions`,
    so this guards an op handed in without that request), and so is an op in
    :data:`_OPS_NOT_YET_EMITTED` (:func:`refuse_unemitted_ops`, also run before
    the loop). Anything else is named in a warning: an orchestration task, and an
    op this module does not know. The last is not
    refused: an AWS planner op cannot reach it unclassified (the planner-
    vocabulary test sees to that), so what does is another cloud's op, which
    ``native_actions`` passes when a multi-cloud contract's first expose is not
    on AWS and the user chose ``--provider aws``, as the ambiguous-provider
    error tells them to. Refusing it failed the AWS half of every such contract.
    """
    op = action.get("op")
    known = op if isinstance(op, str) else ""
    # An orchestration.tasks[] step (providers/aws/plan/orchestration.py) is a
    # task the scheduler runs, in whatever vocabulary the contract wrote: its
    # ``s3.ensure_bucket`` is not the bucket exposes[] declares.
    task = isinstance(action.get("orchestration"), Mapping)
    if known in _OPS_OWNED_ELSEWHERE and not task:
        return
    if known == _MWAA_OP:
        raise _refuse_mwaa_environment(action.get("environment_name"), requested)
    # Op and id are %r: a task's op and every id come from the contract, and
    # repr keeps a control character in either out of the terminal.
    if known in _OPS_NOT_YET_EMITTED and not task:
        refuse_unemitted_ops([action])
    if task:
        LOG.warning(
            "aws_orchestration_task_not_emitted op=%r id=%r: orchestration tasks run in "
            "the scheduler, and fluid apply provisions nothing for them",
            op,
            action.get("id"),
        )
        return
    LOG.warning(
        "planned_op_not_emitted op=%r id=%r: the plan lists it, and the AWS OpenTofu "
        "module has no translation for it, so fluid apply on AWS will not create it",
        op,
        action.get("id"),
    )


def _emit_glue_job(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``glue.ensure_job`` → ``aws_glue_job`` (a Glue ETL job).

    The op comes from an ``orchestration.tasks`` entry with ``action:
    aws.glue.ensure_job``; its ``params`` hold the IAM ``role`` and the S3
    ``script_location``.
    """
    name = action.get("name")
    role = action.get("role")
    script = action.get("script_location")
    if not (name and role and script):
        return
    body: Dict[str, Any] = {
        "name": name,
        "role_arn": role,
        "command": {"name": action.get("command_name", "glueetl"), "script_location": script},
    }
    for key in ("glue_version", "worker_type", "timeout", "max_retries", "description"):
        if action.get(key) is not None:
            body[key] = action[key]
    if action.get("number_of_workers") is not None:
        body["number_of_workers"] = int(action["number_of_workers"])
    if action.get("default_arguments"):
        body["default_arguments"] = action["default_arguments"]
    if action.get("connections"):
        body["connections"] = list(action["connections"])
    if action.get("tags"):
        body["tags"] = action["tags"]
    resources.setdefault("aws_glue_job", {})[safe_ident(f"{cid}_{name}")] = body


def _emit_state_machine(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``stepfunctions.ensure_state_machine`` → ``aws_sfn_state_machine``."""
    name = action.get("state_machine_name")
    role = action.get("role_arn")
    definition = action.get("definition")
    if not (name and role and definition):
        return
    body: Dict[str, Any] = {"name": name, "role_arn": role, "definition": definition}
    if action.get("type"):
        body["type"] = action["type"]
    if action.get("tags"):
        body["tags"] = action["tags"]
    resources.setdefault("aws_sfn_state_machine", {})[safe_ident(f"{cid}_{name}")] = body


# ── Lambda schedule / event path ────────────────────────────────────


def _lambda_source(action: Mapping[str, Any]) -> str:
    """Extract the Python source from a ``lambda.ensure_function`` action.

    The planner returns the code as ``{"ZipFile": <source>}`` (the boto3
    inline-code shape) or, defensively, a bare string.
    """
    code = action.get("code")
    if isinstance(code, Mapping):
        return str(code.get("ZipFile") or "")
    return str(code or "")


def _lambda_res(cid: str, function_name: Any) -> str:
    """Resource name for a Lambda function — shared by ``emit`` and ``emit_data``."""
    return safe_ident(f"{cid}_lambda_{function_name}")


def _lambda_res_from_arn(arn: Any, cid: str) -> str:
    """Reconstruct a Lambda function's resource name from its ARN."""
    return _lambda_res(cid, str(arn or "").rsplit(":function:", 1)[-1])


def _lambda_ref(resources: Dict[str, Any], res: str, literal: Any, attr: str) -> Any:
    """Interpolate a co-emitted Lambda's attribute, else fall back to a literal.

    The planner co-emits a function with its permission / schedule / rule,
    so the interpolation is normally live; a contract that targets a
    pre-existing function keeps the literal ARN rather than dangling.
    """
    if res in resources.get("aws_lambda_function", {}):
        return tofu_ref(f"aws_lambda_function.{res}.{attr}")
    return literal


def _emit_lambda_archive(archives: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``lambda.ensure_function`` → a ``data.archive_file`` (inline source, zipped by tofu)."""
    function_name = action.get("function_name")
    source = _lambda_source(action)
    if not (function_name and source):
        return
    res = _lambda_res(cid, function_name)
    archives.setdefault(
        res,
        {
            "type": "zip",
            "output_path": TofuExpr(f"${{path.module}}/{res}.zip"),
            "source": [{"content": source, "filename": "index.py"}],
        },
    )


def _require_fields(op: str, action: Mapping[str, Any], *fields: str) -> None:
    """Refuse a planned ``op`` that lacks a field its resource needs.

    A resource dropped for a missing field would leave an apply that reports success
    without it, so the gap is named instead: the op and every missing field.
    """
    _refuse_missing(op, [name for name in fields if not action.get(name)])


def _refuse_missing(op: str, missing: List[str]) -> None:
    """Raise the typed refusal for ``op`` when ``missing`` names any field."""
    if missing:
        raise UnsupportedBindingError(
            "aws-op-missing-fields",
            f"The AWS plan lists {op} without {', '.join(missing)}, so the OpenTofu engine "
            "cannot create it. Applying would report success without that resource, so "
            "nothing was applied.",
            (f"Give {op} a value for: {', '.join(missing)}.",),
        )


def _emit_lambda_function(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``lambda.ensure_function`` → ``aws_lambda_function`` (code via ``data.archive_file``)."""
    function_name = action.get("function_name")
    role = action.get("role")
    _refuse_missing(
        "lambda.ensure_function",
        [name for name in ("function_name", "role") if not action.get(name)]
        + ([] if _lambda_source(action) else ["code.ZipFile"]),
    )
    res = _lambda_res(cid, function_name)
    body: Dict[str, Any] = {
        "function_name": function_name,
        "role": role,
        "runtime": action.get("runtime", "python3.11"),
        "handler": action.get("handler", "index.handler"),
        "filename": tofu_ref(f"data.archive_file.{res}.output_path"),
        "source_code_hash": tofu_ref(f"data.archive_file.{res}.output_base64sha256"),
    }
    if action.get("timeout") is not None:
        body["timeout"] = int(action["timeout"])
    if action.get("memory_size") is not None:
        body["memory_size"] = int(action["memory_size"])
    env = action.get("environment")
    if isinstance(env, Mapping) and env:
        body["environment"] = {"variables": dict(env)}
    if action.get("tags"):
        body["tags"] = action["tags"]
    resources.setdefault("aws_lambda_function", {})[res] = body


def _emit_lambda_permission(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``lambda.add_permission`` → ``aws_lambda_permission``."""
    function_name = action.get("function_name")
    statement_id = action.get("statement_id")
    principal = action.get("principal")
    _require_fields("lambda.add_permission", action, "function_name", "statement_id", "principal")
    res = _lambda_res(cid, function_name)
    body: Dict[str, Any] = {
        "statement_id": statement_id,
        "action": action.get("action", "lambda:InvokeFunction"),
        "function_name": _lambda_ref(resources, res, function_name, "function_name"),
        "principal": principal,
    }
    if action.get("source_arn"):
        body["source_arn"] = action["source_arn"]
    resources.setdefault("aws_lambda_permission", {})[safe_ident(f"{cid}_{statement_id}")] = body


def _emit_event_source_mapping(
    resources: Dict[str, Any], action: Mapping[str, Any], cid: str
) -> None:
    """``lambda.create_event_source_mapping`` → ``aws_lambda_event_source_mapping``."""
    function_name = action.get("function_name")
    source_arn = action.get("event_source_arn")
    _require_fields(
        "lambda.create_event_source_mapping", action, "function_name", "event_source_arn"
    )
    res = _lambda_res(cid, function_name)
    body: Dict[str, Any] = {
        "event_source_arn": source_arn,
        "function_name": _lambda_ref(resources, res, function_name, "arn"),
    }
    # `starting_position` applies to stream sources (Kinesis / DynamoDB),
    # not SQS — emit it only when the planner supplied one.
    if action.get("starting_position"):
        body["starting_position"] = action["starting_position"]
    if action.get("batch_size") is not None:
        body["batch_size"] = int(action["batch_size"])
    if action.get("maximum_batching_window_in_seconds") is not None:
        body["maximum_batching_window_in_seconds"] = int(
            action["maximum_batching_window_in_seconds"]
        )
    if action.get("parallelization_factor") is not None:
        body["parallelization_factor"] = int(action["parallelization_factor"])
    resources.setdefault("aws_lambda_event_source_mapping", {})[
        safe_ident(f"{cid}_esm_{function_name}")
    ] = body


def _emit_scheduler_schedule(
    resources: Dict[str, Any], action: Mapping[str, Any], cid: str
) -> None:
    """``eventbridge.ensure_schedule`` → ``aws_scheduler_schedule``."""
    name = action.get("schedule_name")
    expression = action.get("schedule_expression")
    target = action.get("target") or {}
    target_arn = target.get("arn")
    role_arn = target.get("role_arn")
    missing = [
        label
        for label, value in (
            ("schedule_name", name),
            ("schedule_expression", expression),
            ("target.arn", target_arn),
            ("target.role_arn", role_arn),
        )
        if not value
    ]
    _refuse_missing("eventbridge.ensure_schedule", missing)
    res = _lambda_res_from_arn(target_arn, cid)
    target_body: Dict[str, Any] = {
        "arn": _lambda_ref(resources, res, target_arn, "arn"),
        "role_arn": role_arn,
    }
    if target.get("input"):
        target_body["input"] = target["input"]
    ftw = action.get("flexible_time_window") or {}
    body: Dict[str, Any] = {
        "name": name,
        "schedule_expression": expression,
        "flexible_time_window": {"mode": ftw.get("mode", "OFF")},
        "target": target_body,
    }
    if action.get("timezone"):
        body["schedule_expression_timezone"] = action["timezone"]
    if action.get("state"):
        body["state"] = action["state"]
    if action.get("description"):
        body["description"] = action["description"]
    resources.setdefault("aws_scheduler_schedule", {})[safe_ident(f"{cid}_{name}")] = body


def _emit_event_rule(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``eventbridge.ensure_rule`` → ``aws_cloudwatch_event_rule`` + ``_event_target``."""
    _require_fields("eventbridge.ensure_rule", action, "rule_name")
    name = action["rule_name"]
    rule_res = safe_ident(f"{cid}_{name}")
    rule_body: Dict[str, Any] = {"name": name}
    if action.get("event_pattern"):
        rule_body["event_pattern"] = action["event_pattern"]
    if action.get("state"):
        rule_body["state"] = action["state"]
    if action.get("description"):
        rule_body["description"] = action["description"]
    resources.setdefault("aws_cloudwatch_event_rule", {})[rule_res] = rule_body
    for target in action.get("targets") or []:
        if not isinstance(target, Mapping):
            _refuse_missing("eventbridge.ensure_rule", ["targets[].arn", "targets[].id"])
        arn = target.get("arn")
        target_id = target.get("id")
        if not (arn and target_id):
            _refuse_missing(
                "eventbridge.ensure_rule",
                [
                    label
                    for label, value in (("targets[].arn", arn), ("targets[].id", target_id))
                    if not value
                ],
            )
        lambda_res = _lambda_res_from_arn(arn, cid)
        resources.setdefault("aws_cloudwatch_event_target", {})[
            safe_ident(f"{cid}_{name}_{target_id}")
        ] = {
            "rule": tofu_ref(f"aws_cloudwatch_event_rule.{rule_res}.name"),
            "target_id": str(target_id),
            "arn": _lambda_ref(resources, lambda_res, arn, "arn"),
        }


def _emit_s3_notification(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``s3.ensure_notification`` → ``aws_s3_bucket_notification`` (Lambda target)."""
    bucket = action.get("bucket")
    lambda_arn = action.get("lambda_function_arn")
    _require_fields("s3.ensure_notification", action, "bucket", "lambda_function_arn")
    res = _lambda_res_from_arn(lambda_arn, cid)
    lambda_block: Dict[str, Any] = {
        "lambda_function_arn": _lambda_ref(resources, res, lambda_arn, "arn"),
        "events": list(action.get("events") or ["s3:ObjectCreated:*"]),
    }
    filt = action.get("filter") or {}
    if filt.get("prefix"):
        lambda_block["filter_prefix"] = filt["prefix"]
    if filt.get("suffix"):
        lambda_block["filter_suffix"] = filt["suffix"]
    resources.setdefault("aws_s3_bucket_notification", {}).setdefault(
        safe_ident(f"{cid}_{bucket}_notification"),
        {"bucket": bucket, "lambda_function": [lambda_block]},
    )


#: The planned ops this module translates, op -> emitter.
_ACTION_EMITTERS: Mapping[str, Callable[[Dict[str, Any], Mapping[str, Any], str], None]] = {
    "glue.ensure_job": _emit_glue_job,
    "stepfunctions.ensure_state_machine": _emit_state_machine,
    "lambda.ensure_function": _emit_lambda_function,
    "lambda.add_permission": _emit_lambda_permission,
    "lambda.create_event_source_mapping": _emit_event_source_mapping,
    "eventbridge.ensure_schedule": _emit_scheduler_schedule,
    "eventbridge.ensure_rule": _emit_event_rule,
    "s3.ensure_notification": _emit_s3_notification,
}


# ---------------------------------------------------------------------------
# Redshift Serverless — namespace + workgroup + external schema bridge
#
# The `hashicorp/aws` provider models Redshift Serverless as two paired
# resources: a namespace (data/identity layer, holds the IAM roles) and a
# workgroup (compute layer, holds base capacity / network). The workgroup
# references the namespace by name so OpenTofu orders namespace → workgroup
# automatically.
#
# There is NO first-party resource in `hashicorp/aws` for
# `CREATE EXTERNAL SCHEMA ... FROM DATA CATALOG`. The community pattern
# (and the only one that works with the `hashicorp/aws ~> 6.0` pin) is a
# `null_resource` + `provisioner.local-exec` calling the `redshift-data`
# API. The plugin emits this bridge and orders it after the workgroup +
# the upstream Glue catalog database via an explicit `depends_on` (see
# :func:`_wire_aws_deps`). Re-apply is idempotent at the SQL layer
# (`IF NOT EXISTS`) and at the OpenTofu layer (`triggers` hash). The
# `aws` CLI must be on the apply host, which is already required for
# AWS auth.
# ---------------------------------------------------------------------------


def _emit_redshift_serverless(
    resources: Dict[str, Any], loc: Mapping[str, Any], cid: str, tags: Dict[str, str]
) -> None:
    """``redshift_serverless`` binding → namespace + workgroup.

    A FLUID exposure with both ``namespace`` and ``workgroup`` set in the
    binding location provisions a Redshift Serverless compute pair. Self-
    guarded: missing inputs leave the workgroup external (the contract
    then only emits the external schema bridge against a pre-existing
    workgroup).
    """
    namespace = loc.get("namespace")
    workgroup = loc.get("workgroup")
    if not (namespace and workgroup):
        return

    ns_key = safe_ident(f"{cid}_rs_ns_{namespace}")
    ns_body: Dict[str, Any] = {"namespace_name": namespace, "tags": tags}
    if loc.get("database"):
        ns_body["db_name"] = loc["database"]
    iam_role = loc.get("iam_role_arn")
    if iam_role:
        ns_body["iam_roles"] = [iam_role]
        ns_body["default_iam_role_arn"] = iam_role
    resources.setdefault("aws_redshiftserverless_namespace", {}).setdefault(ns_key, ns_body)

    wg_key = safe_ident(f"{cid}_rs_wg_{workgroup}")
    wg_body: Dict[str, Any] = {
        # `namespace_name` value reference creates the namespace → workgroup
        # ordering edge OpenTofu needs (no `depends_on` necessary).
        "namespace_name": tofu_ref(f"aws_redshiftserverless_namespace.{ns_key}.namespace_name"),
        "workgroup_name": workgroup,
        "tags": tags,
    }
    resources.setdefault("aws_redshiftserverless_workgroup", {}).setdefault(wg_key, wg_body)


def _emit_redshift_external_schema(
    resources: Dict[str, Any], loc: Mapping[str, Any], cid: str, tags: Dict[str, str]
) -> None:
    """``redshift_external_schema`` binding → ``null_resource`` running
    ``CREATE EXTERNAL SCHEMA ... FROM DATA CATALOG`` via the ``redshift-data`` API.

    The data-mesh interface: the upstream FLUID product publishes an Iceberg
    table to a Glue catalog database (the mesh-shared artefact). A downstream
    Redshift consumer registers an external schema in its workgroup pointing
    at that Glue database — both Athena (native) and Redshift (via this
    schema) then read the same physical Iceberg table. The ``hashicorp/aws``
    provider has no resource for this operation in v5 (filed upstream); the
    documented community bridge is a ``null_resource`` + ``local-exec`` that
    runs the SQL via ``aws redshift-data execute-statement``.

    Idempotency: ``IF NOT EXISTS`` at the SQL layer; ``triggers`` hash at the
    OpenTofu layer (a new IAM role / region re-runs the local-exec). Ordering:
    when the same module also emits the workgroup or the upstream Glue
    database, :func:`_wire_aws_deps` attaches the matching ``depends_on``.

    Snowflake-style "external container" path: leave ``workgroup`` /
    ``glue_database`` referencing pre-existing infrastructure and the bridge
    fires against them — no resources from this module need to be created
    first.
    """
    external_schema = loc.get("external_schema")
    workgroup = loc.get("workgroup")
    glue_database = loc.get("glue_database")
    iam_role_arn = loc.get("iam_role_arn")
    if not (external_schema and workgroup and glue_database and iam_role_arn):
        return
    database = loc.get("database") or "fluid"
    region = loc.get("region") or ""

    # --- Injection defenses (two independent layers) -------------------------
    # This binding values are attacker-influenced contract content
    # (binding.location.*) and `fluid apply`/`fluid generate iac` do NOT
    # JSON-schema-validate them first, so both layers are load-bearing:
    #
    # 1. SQL layer — the schema is an identifier (validate_ident, fail-closed on
    #    a malicious name); glue_database/iam_role/region are string literals
    #    (quote_string_literal doubles embedded quotes). This prevents a value
    #    like ``glue_database = "x' UNION ..."`` from breaking out of the
    #    CREATE EXTERNAL SCHEMA SQL run against Redshift under the IAM role.
    # 2. Shell layer — the command runs through ``local-exec`` (i.e. /bin/sh).
    #    Every untrusted value is passed via the subprocess ``environment``
    #    (data, never spliced into the command string) and referenced as a
    #    double-quoted ``"$VAR"``, so the shell cannot re-parse metacharacters
    #    (``;`` ``$(`` `` ` `` etc.). The command string is therefore STATIC.
    schema_ident = validate_ident(external_schema)
    sql = (
        f"CREATE EXTERNAL SCHEMA IF NOT EXISTS {schema_ident} "
        f"FROM DATA CATALOG "
        f"DATABASE {quote_string_literal(glue_database)} "
        f"IAM_ROLE {quote_string_literal(iam_role_arn)}"
        + (f" REGION {quote_string_literal(region)}" if region else "")
        + ";"
    )
    cmd = (
        "aws redshift-data execute-statement "
        '--workgroup-name "$FLUID_REDSHIFT_WORKGROUP" '
        '--database "$FLUID_REDSHIFT_DATABASE" '
        '--sql "$FLUID_REDSHIFT_SQL"'
    )
    res_key = safe_ident(f"{cid}_redshift_ext_{workgroup}_{external_schema}")
    resources.setdefault("null_resource", {}).setdefault(
        res_key,
        {
            # `triggers` carries every input that should re-fire the
            # local-exec when changed; the dep-wiring pass also reads these
            # to find matching workgroup / Glue database resources.
            "triggers": {
                "schema": external_schema,
                "workgroup": workgroup,
                "database": database,
                "glue_database": glue_database,
                "iam_role": iam_role_arn,
                "region": region,
            },
            "provisioner": [
                {
                    "local-exec": {
                        "command": cmd,
                        # Untrusted values reach the subprocess as env vars
                        # (data), keeping `command` a constant string.
                        "environment": {
                            "FLUID_REDSHIFT_WORKGROUP": workgroup,
                            "FLUID_REDSHIFT_DATABASE": database,
                            "FLUID_REDSHIFT_SQL": sql,
                        },
                    }
                }
            ],
        },
    )


# ---------------------------------------------------------------------------
# Cross-resource dependency wiring (post-emit pass)
# ---------------------------------------------------------------------------


def _wire_aws_deps(resources: Dict[str, Any], cid: str) -> None:
    """Attach ``depends_on`` edges that the resource fields don't already carry.

    Some emitters reference upstream resources by literal name (Redshift's
    ``CREATE EXTERNAL SCHEMA`` SQL names its workgroup and Glue database
    inside a shell command — OpenTofu sees no edge). This pass walks the
    emitted ``null_resource`` entries, reads the ``triggers`` keys that
    encode the upstream identity, and attaches ``depends_on`` for matches
    that exist in this same module. External (pre-existing) upstreams
    produce no edge — the bridge then applies against infrastructure that
    already exists, exactly as before.
    """
    null_resources = resources.get("null_resource") or {}
    for res_name, body in null_resources.items():
        if "redshift_ext" not in res_name:
            continue
        triggers = body.get("triggers") or {}
        deps: List[str] = []
        workgroup = triggers.get("workgroup")
        if workgroup:
            wg_key = safe_ident(f"{cid}_rs_wg_{workgroup}")
            if wg_key in resources.get("aws_redshiftserverless_workgroup", {}):
                deps.append(f"aws_redshiftserverless_workgroup.{wg_key}")
        glue_database = triggers.get("glue_database")
        if glue_database:
            glue_key = safe_ident(f"{cid}_{glue_database}")
            if glue_key in resources.get("aws_glue_catalog_database", {}):
                deps.append(f"aws_glue_catalog_database.{glue_key}")
        if deps:
            body["depends_on"] = deps


# ---------------------------------------------------------------------------
# Lake Formation — emit
# ---------------------------------------------------------------------------
#
# Two emit surfaces:
#
#   * ``_emit_lf_account_settings`` — fires ONCE per contract before any
#     per-exposure emit. Honours top-level ``governance.lakeFormation``:
#     ``admins`` is refused (:func:`refuse_lake_formation_admins`): the
#         account's authoritative ``aws_lakeformation_data_lake_settings``
#         belongs to the platform's bootstrap, never to a product's state,
#     ``tagDefinitions`` → one ``aws_lakeformation_lf_tag`` per key.
#     Must run before per-resource ``resource_lf_tags`` associations, which
#     reference the tags it wrote (see :func:`lf_tag_definitions`).
#
#   * ``_emit_lakeformation`` — fires per AWS exposure. Honours
#     ``binding.governance.lakeFormation``:
#     ``registerLocation`` → ``aws_lakeformation_resource`` on the
#         binding's ``s3://<bucket>/<path>``,
#     ``grants[]`` → one ``aws_lakeformation_permissions`` per principal
#         (with ``columns`` choosing ``table_with_columns`` vs ``table``; a
#         ``table_with_columns`` grant carries SELECT only, see
#         :func:`_lf_column_grant_permissions`),
#         plus, per ``bucketPolicy``, an ``aws_s3_bucket_policy`` for the
#         grantees in OTHER accounts (see :func:`_lf_bucket_policy`),
#     ``tags{}`` → one ``aws_lakeformation_resource_lf_tags`` per table
#         (see :func:`lf_tag_associations`), naming a tag the contract defines
#         or one owned outside the contract,
#     ``rowFilter`` → one ``aws_lakeformation_data_cells_filter``.
#
# Design notes:
#   - LF resources are emitted alongside the Glue catalog table they
#     reference; OpenTofu's value-reference edges (``${aws_glue_catalog_table
#     .{...}.name}``) provide the ordering, no manual ``depends_on``
#     needed. A tag association names its tag keys as literals, so it
#     gets an explicit ``depends_on`` on the tags this module defines, and
#     none for a tag owned outside the contract (its resource is not here).
#   - Empty governance blocks emit nothing — every existing contract
#     stays at zero LF surface area.
#   - LF is Glue-catalog-backed, so the per-exposure emit only fires where
#     ``_glue_cataloged`` does. Redshift / Kinesis / Lambda bindings ignore
#     any governance.lakeFormation block by design (LF doesn't manage those
#     resources); an Iceberg table in another catalog has its block REFUSED
#     (``refuse_lake_formation_on_external_catalog``), because there the
#     author asked LF to govern a table that only looks like one it could.


def _contract_uses_lakeformation(contract: Mapping[str, Any]) -> bool:
    """True if the contract has any LF block — top-level or per-exposure."""
    if (contract.get("governance") or {}).get("lakeFormation"):
        return True
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") or {}
        if (binding.get("governance") or {}).get("lakeFormation"):
            return True
    return False


def _references_caller_account(contract: Mapping[str, Any]) -> bool:
    """True if any AWS binding's warehouse falls back to the apply-time
    ``{aws_caller_identity}-fluid-data`` bucket, so the backing
    ``data.aws_caller_identity.fluid_lf_caller`` source must be declared (see
    :meth:`AwsIacPlugin.emit_data`).

    Reuses :func:`normalize_location` — the single function that interpolates
    ``_CALLER_ACCOUNT_TOKEN`` into the emitted HCL — so the declaration can never
    drift from the emission. The previous predicate hard-coded a narrower
    ``Glue-catalog format + table + no bucket`` check and missed standard tables
    and unresolved ``{{ env }}`` buckets, so those emitted the token without the
    backing data source → ``tofu plan`` failed with
    ``Reference to undeclared resource``."""
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") or {}
        if not is_cloud(binding, "aws"):
            continue
        loc = binding.get("location") or {}
        bucket, _ = _warehouse.normalize_location(
            loc, account_ref=_CALLER_ACCOUNT_TOKEN, default_path=False
        )
        if _CALLER_ACCOUNT_TOKEN in bucket:
            return True
    return False


def refuse_lake_formation_admins(contract: Mapping[str, Any]) -> None:
    """Refuse ``governance.lakeFormation.admins`` in any contract (founder decision,
    2026-11-16).

    It would emit ``aws_lakeformation_data_lake_settings``, the account's one Lake
    Formation settings object per region, and the resource is AUTHORITATIVE:
    ``PutDataLakeSettings`` replaces the admin list with the one sent, the provider
    clears every setting its configuration omits (the create-database and create-table
    default permissions, trusted resource owners, parameters), and its destroy empties
    the admins. A product's state is the wrong owner for that: destroying the product
    would leave the account with no Lake Formation admin, after which no grant or
    registration can be made. It belongs to the platform's bootstrap.
    """
    gov = (contract.get("governance") or {}).get("lakeFormation") or {}
    admins = gov.get("admins") if isinstance(gov, Mapping) else None
    if not admins:
        return
    raise UnsupportedBindingError(
        "lakeformation-admins-not-in-a-product",
        "governance.lakeFormation.admins would make this product's OpenTofu state own "
        "aws_lakeformation_data_lake_settings, the account's Lake Formation admin list. "
        "That resource is authoritative: apply replaces the list and clears the default "
        "permissions it does not set, and destroying the product empties it, leaving the "
        "account with no Lake Formation admin.",
        (
            "Remove governance.lakeFormation.admins from the contract.",
            "Manage Lake Formation admins in the platform's bootstrap state (one "
            "aws_lakeformation_data_lake_settings that lists every admin and keeps the "
            "account's other settings), or add one admin without touching the rest: read "
            "`aws lakeformation get-data-lake-settings`, append the principal to "
            "DataLakeAdmins, and send the whole object back with "
            "`aws lakeformation put-data-lake-settings`.",
        ),
    )


def _emit_lf_account_settings(
    resources: Dict[str, Any], contract: Mapping[str, Any], cid: str, tags: Dict[str, str]
) -> None:
    refuse_lake_formation_admins(contract)

    tag_defs = lf_tag_definitions(contract)
    if tag_defs:
        resources.setdefault("aws_lakeformation_lf_tag", {}).update(tag_defs)


def _lf_tag_name(cid: str, key: Any) -> str:
    """The ``aws_lakeformation_lf_tag`` resource name of the contract's tag ``key``."""
    return safe_ident(f"{cid}_lf_tag_{key}")


def _lf_tag_definitions(contract: Mapping[str, Any]) -> Mapping[Any, Any]:
    """The contract's ``governance.lakeFormation.tagDefinitions`` map, as written."""
    gov = (contract.get("governance") or {}).get("lakeFormation") or {}
    tag_defs = gov.get("tagDefinitions") if isinstance(gov, Mapping) else None
    return tag_defs if isinstance(tag_defs, Mapping) else {}


def _owns_lf_tag_vocabulary(contract: Mapping[str, Any]) -> bool:
    """Whether the contract's top-level ``packaging.containers.lfTagVocabulary`` is
    ``isolated``: the one statement that this state owns the account's LF-tag keys.

    Explicit only. The blanket ``mode: isolated`` most products declare resolves the
    kind OWNED too (``iac/packaging.py``), and reading it that way would hand every
    such product the domain's vocabulary.
    """
    packaging = contract.get("packaging") if isinstance(contract, Mapping) else None
    containers = packaging.get("containers") if isinstance(packaging, Mapping) else None
    return isinstance(containers, Mapping) and containers.get("lfTagVocabulary") == "isolated"


def lf_tag_definitions(contract: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """``{resource name: aws_lakeformation_lf_tag body}``: the tags this module creates.

    One per key of the contract's ``governance.lakeFormation.tagDefinitions``, named
    with the stem :meth:`AwsIacPlugin.emit` uses. Refused where the module could not
    create the tag as declared: a key with no values (Lake Formation needs at least
    one; the key used to be skipped, and an association to it then named a resource
    the module did not declare), and two keys that are one resource name (``a-b`` and
    ``a_b``; the later used to replace the earlier). Run here, where ``fluid validate``
    and the emitter both read the definitions, so stage 2 refuses them too. Refused
    first: definitions in a contract that does not own the vocabulary
    (:func:`_owns_lf_tag_vocabulary`).
    """
    definitions = _lf_tag_definitions(contract)
    if definitions and not _owns_lf_tag_vocabulary(contract):
        raise UnsupportedBindingError(
            "lakeformation-tag-vocabulary-not-owned",
            "governance.lakeFormation.tagDefinitions would make this product's OpenTofu "
            f"state own the account's Lake Formation tags {sorted(map(str, definitions))}. "
            "A tag key is one object per account, shared by every product that associates "
            "it, and destroying this product would delete it for all of them.",
            (
                "Define the tags in the domain's or the platform's state, and keep only the "
                "associations here: binding.governance.lakeFormation.tags names a tag "
                "defined outside the contract by its key.",
                "Or, in the contract that owns the vocabulary for the domain, declare it at "
                "the top level: packaging.containers.lfTagVocabulary: isolated (fluidVersion "
                f"0.7.7{', preview' if is_newer_than_default('0.7.7') else ''}). "
                "A packaging block makes the contract's other containers "
                "follow its mode (isolated by default); a contract with a Kafka or Confluent "
                "expose then also needs containers.cluster: shared and a pool.",
            ),
        )
    cid = aws_storage.contract_ident(contract)
    out: Dict[str, Dict[str, Any]] = {}
    for tag_key, tag_values in definitions.items():
        if not tag_values:
            raise UnsupportedBindingError(
                "lakeformation-tag-definition",
                f"governance.lakeFormation.tagDefinitions.{tag_key} lists no values, and a "
                "Lake Formation tag needs at least one, so the module cannot create it.",
                (
                    "List the values the tag allows.",
                    "Remove the key if the tag is created outside this contract; "
                    "associating it then needs no definition here.",
                ),
            )
        name = _lf_tag_name(cid, tag_key)
        if name in out:
            raise UnsupportedBindingError(
                "lakeformation-tag-definition",
                f"governance.lakeFormation.tagDefinitions keys {out[name]['key']!r} and "
                f"{str(tag_key)!r} are both the resource aws_lakeformation_lf_tag.{name}, "
                "so one definition would replace the other.",
                ("Rename one of the keys so that the two differ in a letter or a digit.",),
            )
        out[name] = {"key": str(tag_key), "values": list(tag_values)}
    return out


def lf_tag_associations(
    contract: Mapping[str, Any],
    exposure: Mapping[str, Any],
    binding: Mapping[str, Any],
    index: int = 0,
) -> List[Dict[str, str]]:
    """The ``lf_tag`` blocks of the binding's ``governance.lakeFormation.tags``.

    One per key that carries a value. A key the contract's ``tagDefinitions`` declare
    is a tag this module creates, and the value must be one of its values, compared
    case-folded since Lake Formation stores keys and values lower-cased. A key it does
    not declare is a tag owned outside the contract (a platform's central LF-tag
    ontology): it is associated as written, checked only by Lake Formation at apply,
    and :func:`_emit_lf_tag_association` orders nothing on it. Tags on a Glue-catalog
    binding that names no Glue table are refused, as they would be dropped. Run here,
    where ``fluid validate`` and the emitter both derive the associations, so stage 2
    refuses them too.
    """
    gov = (binding.get("governance") or {}).get("lakeFormation") or {}
    tags = gov.get("tags") if isinstance(gov, Mapping) else None
    if not isinstance(tags, Mapping):
        return []
    lf_tags = [{"key": str(k), "value": str(v)} for k, v in tags.items() if v]
    fmt = str(binding.get("format") or "parquet")
    if not lf_tags or not _glue_cataloged(binding, fmt):
        # Not a Glue-catalog table: _emit_lakeformation ignores the whole
        # governance.lakeFormation block of such a binding, by design (an Iceberg
        # table in another catalog is refused before this, by
        # :func:`refuse_lake_formation_on_external_catalog`).
        return []
    where = f"exposes[{exposure.get('exposeId') or index}] governance.lakeFormation.tags"
    loc = binding.get("location") or {}
    if not loc.get("database") or not loc.get("table"):
        raise UnsupportedBindingError(
            "lakeformation-tag-association",
            f"{where} associates {', '.join(t['key'] for t in lf_tags)}, but the binding "
            "names no Glue table (location.database and location.table), so the tags "
            "would be dropped.",
            (
                "Set location.database and location.table to the tags' Glue table.",
                "Remove governance.lakeFormation.tags.",
            ),
        )
    _refuse_a_value_the_tag_does_not_have(contract, lf_tags, where)
    return lf_tags


def _refuse_a_value_the_tag_does_not_have(
    contract: Mapping[str, Any], lf_tags: Sequence[Mapping[str, str]], where: str
) -> None:
    """Refuse an association whose value the contract's definition of its tag lacks.

    Only a key the contract defines is checked, case-folded, as Lake Formation stores
    keys and values lower-cased; a tag owned outside the contract is Lake Formation's
    to check, at apply.
    """
    defined = {str(k): v for k, v in _lf_tag_definitions(contract).items() if v}
    for tag in lf_tags:
        values = defined.get(tag["key"])
        if values is None:
            continue
        if tag["value"].casefold() not in {str(v).casefold() for v in values}:
            raise UnsupportedBindingError(
                "lakeformation-tag-value",
                f"{where}.{tag['key']} is {tag['value']!r}, but "
                f"governance.lakeFormation.tagDefinitions.{tag['key']} allows only "
                f"{[str(v) for v in values]}, and Lake Formation refuses to associate a "
                "value the tag does not have.",
                (
                    "Associate one of the values the tag allows.",
                    f"Add {tag['value']!r} to governance.lakeFormation.tagDefinitions."
                    f"{tag['key']}.",
                ),
            )


def _lf_location(loc: Mapping[str, Any], placement: _Placement) -> Tuple[Optional[str], str]:
    """The ``(bucket, path)`` one exposure's Lake Formation resources target.

    The bucket is resolved through the same derivation the ``data.aws_s3_bucket``
    lookup uses (:func:`_referenced_bucket_name` for a pool; ``normalize_location``
    otherwise). PR2 resolved it only inside the ``registerLocation`` branch, so a
    grants-only binding keyed the bucket policy off the raw contract value while
    the lookup used the resolved name.

    ``default_path=False`` keeps LF's register-the-prefix semantics (no
    ``{db}/{table}/`` default), which is what the raw ``location.path`` read
    already gave. The gate stays on the RAW value: an exposure that declares no
    bucket at all gets ``None`` here — it must never acquire the
    ``{account}-fluid-data`` fallback through this path.
    """
    path = (loc.get("path") or "").lstrip("/")
    if not loc.get("bucket"):
        return None, path
    if placement.bucket_referenced:
        return _referenced_bucket_name(loc), path
    bucket, _ = _warehouse.normalize_location(
        loc, account_ref=_CALLER_ACCOUNT_TOKEN, default_path=False
    )
    return bucket, path


def _literal(text: str) -> str:
    """``text`` escaped as the renderer escapes a plain string (``${`` and ``%{``).

    For contract-derived text that has to sit inside an emitter-built
    ``TofuExpr``, which the renderer leaves as it is.
    """
    return text.replace("${", "$${").replace("%{", "%%{")


def _lf_s3_arn(loc: Mapping[str, Any], bucket: str, suffix: str = "") -> str:
    """``arn:aws:s3:::<bucket><suffix>``, for the Lake Formation location and bucket policy.

    On the ``{account}-fluid-data`` fallback (:func:`_lf_location`) the bucket
    carries ``_CALLER_ACCOUNT_TOKEN``, and the ARN has to reach OpenTofu as an
    interpolation. As a plain string the renderer escaped it to ``$${...}``,
    a literal (the OpenTofu string docs: "Use ``$${`` to produce a literal
    ``${``"), so ``registerLocation`` registered an ARN whose account was
    never filled in. So the fallback ARN is a ``TofuExpr``, with the
    contract-derived ``suffix`` escaped first, the way :func:`_emit_glue`
    builds the table's location. The fallback is decided on the raw input
    (``bucket_uses_fallback``), which a contract cannot spoof by writing the
    token itself; every other ARN stays a plain string the renderer escapes.
    """
    if not _warehouse.bucket_uses_fallback(loc):
        return f"arn:aws:s3:::{bucket}{suffix}"
    return TofuExpr(f"arn:aws:s3:::{bucket}{_literal(suffix)}")


# ``binding.governance.lakeFormation.bucketPolicy`` (fluid-schema 0.7.6): which
# ``grants[]`` principals get a statement in the companion ``aws_s3_bucket_policy``.
_LF_BUCKET_POLICY_CROSS_ACCOUNT = "cross-account"  # the default
_LF_BUCKET_POLICY_NONE = "none"
_LF_BUCKET_POLICY_ALL_GRANTEES = "all-grantees"
_LF_BUCKET_POLICY_MODES = (
    _LF_BUCKET_POLICY_CROSS_ACCOUNT,
    _LF_BUCKET_POLICY_NONE,
    _LF_BUCKET_POLICY_ALL_GRANTEES,
)


@dataclass(frozen=True)
class _LfBucketGrants:
    """One exposure's statements in its bucket's policy (see :func:`_lf_bucket_policies`)."""

    #: The objects of the table (``aws_lf_files.object_patterns``).
    object_arns: Tuple[str, ...]
    #: ``s3:prefix`` values ListBucket is narrowed to on a shared pool, else ``()``.
    list_prefixes: Tuple[str, ...]
    principals: Tuple[str, ...]
    #: Index of the first of ``principals`` among every grantee of the policy.
    first: int = 0


@dataclass(frozen=True)
class _LfBucketPolicy:
    """The bucket policy of one bucket's LF grants (see :func:`_lf_bucket_policy`)."""

    mode: str
    #: Key of the ``aws_s3_bucket_policy`` resource, and of its policy-document
    #: data source in ``cross-account`` mode.
    policy_key: str
    bucket_ref: TofuExpr
    bucket_arn: str
    #: One entry per exposure whose grants land in the bucket, in contract order.
    grants: Tuple[_LfBucketGrants, ...]

    @property
    def principals(self) -> Tuple[str, ...]:
        """Every grantee of the policy, in index order."""
        return tuple(p for grants in self.grants for p in grants.principals)

    def grantee_key(self, index: int) -> str:
        """Key of the ``data.aws_arn`` that parses grantee ``index``'s ARN."""
        return f"{self.policy_key}_grantee_{index}"


def _lf_bucket_policy_mode(gov: Mapping[str, Any]) -> str:
    """The binding's ``bucketPolicy`` value; an unknown value fails closed."""
    mode = gov.get("bucketPolicy")
    if mode is None:
        return _LF_BUCKET_POLICY_CROSS_ACCOUNT
    if mode not in _LF_BUCKET_POLICY_MODES:
        raise UnsupportedBindingError(
            "lakeformation-bucket-policy",
            f"governance.lakeFormation.bucketPolicy is {mode!r}; it must be one of "
            + ", ".join(repr(m) for m in _LF_BUCKET_POLICY_MODES)
            + ".",
            (
                "Omit bucketPolicy (or set 'cross-account') to give only grantees in "
                "other AWS accounts a bucket-policy statement.",
                "Set 'none' when the location is registered with Lake Formation and "
                "every reader goes through Lake Formation.",
                "Set 'all-grantees' only to restore the old policy, which also lets "
                "same-account grantees read the objects straight from S3.",
            ),
        )
    return str(mode)


def _lf_bucket_principals(gov: Mapping[str, Any]) -> List[str]:
    """The ``grants[]`` principals that are bucket-policy candidates, in grant order.

    The same grant filter as the ``aws_lakeformation_permissions`` loop (a grant
    without a principal or permissions emits nothing, so it gets no statement),
    narrowed to ``arn:`` principals.
    """
    principals: List[str] = []
    for grant in gov.get("grants") or []:
        principal = grant.get("principal")
        if not grant.get("permissions") or not isinstance(principal, str):
            continue
        if principal.startswith("arn:"):
            principals.append(principal)
    return principals


def _lf_bucket_policy(
    binding: Mapping[str, Any],
    loc: Mapping[str, Any],
    fmt: str,
    cid: str,
    *,
    placement: _Placement = _LEGACY_PLACEMENT,
) -> Optional[_LfBucketPolicy]:
    """The ``aws_s3_bucket_policy`` one exposure's LF grants need, or ``None``.

    THE one derivation, which :func:`_lf_bucket_policies` merges per bucket
    for :meth:`AwsIacPlugin.emit` (the resource) and
    :meth:`AwsIacPlugin.emit_data` (its data sources), so the two halves can
    never disagree about keys, grantees or ARNs.

    SECURITY. A bucket-policy ``Allow`` lets its principal read the objects
    straight from S3, and a direct read skips everything Lake Formation
    enforces: column, row and cell filters, and revocation. Lake Formation
    itself needs no such statement: an integrated engine (Athena, EMR, Glue,
    Redshift Spectrum) reads a registered location with credentials Lake
    Formation vends, and "users don't need to update their Amazon S3 bucket
    policies" (AWS LF developer guide, *Storage access management*). What the
    statement is for is a reader in ANOTHER account whose access to the bytes
    still runs through IAM, e.g. an unregistered location. So ``bucketPolicy``:

    Whatever the mode, a grantee that may not read the whole table gets no
    statement, or is refused (:func:`_without_restricted_readers`).

    * ``cross-account`` (default): statements only for grantees whose ARN
      names an account other than the one running ``tofu``. That account is
      only known at plan time, so the filter is emitted as HCL: each grantee's
      ARN is parsed by a ``data.aws_arn`` and compared with
      ``data.aws_caller_identity.fluid_lf_caller.account_id``; the statements
      come from a ``data.aws_iam_policy_document`` with ``dynamic`` blocks,
      and the resource gets ``count = 0`` when no grantee is left, because
      the policy is authoritative and an empty one would still replace every
      other statement on the bucket. No account is ever guessed from the
      environment.
    * ``none``: no bucket policy at all.
    * ``all-grantees``: a statement for every ``arn:`` grantee — the emit
      before this field existed, byte for byte.

    ``None`` when there is no ``governance.lakeFormation`` block, the table is
    not in the Glue catalog (:func:`_glue_cataloged`), no database or bucket is
    bound, no grant names an ``arn:`` principal, or the mode is ``none``.
    """
    gov = (binding.get("governance") or {}).get("lakeFormation") or {}
    if not gov:
        return None
    if not _glue_cataloged(binding, fmt) or not loc.get("database"):
        return None
    mode = _lf_bucket_policy_mode(gov)
    principals = _lf_bucket_principals(gov)
    bucket, path = _lf_location(loc, placement)
    table_path = aws_lf_files.table_path(loc)
    if not principals or not bucket or mode == _LF_BUCKET_POLICY_NONE or table_path is None:
        return None
    # A pool bucket's grants MUST be prefix-scoped — without a path the
    # statements degrade to the whole bucket and this authoritative policy also
    # replaces the platform team's own. Fail closed.
    _require_pool_prefix(placement, path, what="governance.lakeFormation.grants[]")
    if _warehouse.bucket_uses_fallback(loc):
        # The ``{account}-fluid-data`` fallback is no ``aws_s3_bucket`` of this
        # module, so it is addressed by its name, interpolated at plan time.
        bucket_ref = TofuExpr(bucket)
    else:
        bucket_ref = _s3_bucket_ref(
            safe_ident(f"{cid}_{bucket}"), referenced=placement.bucket_referenced
        )
    return _LfBucketPolicy(
        mode=mode,
        policy_key=safe_ident(f"{cid}_lf_bucket_policy_{bucket}"),
        bucket_ref=bucket_ref,
        bucket_arn=_lf_s3_arn(loc, bucket),
        grants=(
            _LfBucketGrants(
                # ListBucket targets the bucket ARN itself; GetObject targets the objects
                # of the granted table, where the Glue table says they are, and no others.
                object_arns=tuple(
                    _lf_s3_arn(loc, bucket, each)
                    for each in aws_lf_files.object_patterns(table_path)
                ),
                # ListBucket is inherently bucket-scoped, so on a shared pool it is
                # narrowed with the standard ``s3:prefix`` condition; otherwise this
                # product's consumers could enumerate every other tenant's keys in the
                # pool. ``path`` is guaranteed non-empty here by ``_require_pool_prefix``.
                list_prefixes=(f"{path}*",) if placement.bucket_referenced else (),
                principals=tuple(principals),
            ),
        ),
    )


def lf_registration_findings(
    contract: Mapping[str, Any], exposure: Mapping[str, Any], binding: Mapping[str, Any], index: int
) -> Tuple[List[str], List[str]]:
    """``(warnings, notes)`` on a contract that withholds columns or rows on a location that it
    does not register with Lake Formation, there or by an expose above it. The restriction then
    holds for the catalog alone: an engine calls S3 with the reader's own rights, which reach
    every column and row.

    A note, and no warning, where ``registerLocation: false`` is written out: the contract's own
    word that somebody else registers the place. ``registerLocation: true`` without a bucket is a
    warning with or without a restriction, since the emitter then registers nothing."""
    lake = (binding.get("governance") or {}).get("lakeFormation") or {}
    loc = binding.get("location") or {}
    bucket, register = loc.get("bucket"), lake.get("registerLocation")
    path = aws_lf_files.table_path(loc) or ""
    if bucket and _lf_registered(contract, str(bucket), path):
        return [], []
    readers: List[str] = []
    if _lf_grants_of(binding):
        exclusions, row_filters, _views = lf_governance(exposure, binding, index)
        files = aws_lf_files.governed_files(
            ("", str(bucket or ""), path), exposure, binding, index, exclusions, row_filters
        )
        readers = [one for one in files.restricted if one not in files.without_rows]
    where = f"exposes[{_expose_id(exposure) or index}].governance.lakeFormation"
    place = f"s3://{bucket or '<account>-fluid-data'}/{path}"
    unprotected = (
        f"what the contract withholds from {', '.join(readers)} is not protected on the files: "
        "whoever has S3 rights on them reads every column and row"
    )
    if register and not bucket:
        so = f", so {unprotected}" if readers else ""
        return [
            f"{where}: registerLocation: true registers nothing with Lake Formation without "
            f"location.bucket{so}. Name the bucket"
        ], []
    if not readers:
        return [], []
    if register is False:
        return [], [
            f"{where}: registerLocation: false says that somebody else registers {place} with "
            f"Lake Formation, which forge did not check. If nobody does, {unprotected}. A "
            "registration does not end those rights either: take them away from the readers"
        ]
    unnamed = "" if bucket else " (which needs location.bucket: without it nothing is registered)"
    return [
        f"{where}: the contract does not register {place} with Lake Formation, so {unprotected}. "
        "Take those rights away from the readers, and set registerLocation: true if this product "
        f"is to register the location{unnamed}, or false if somebody else has registered it. "
        "With true, a destroy of this product takes the registration away, whoever made it"
    ], []


def _lf_registered(contract: Mapping[str, Any], bucket: str, path: str) -> bool:
    """Whether an expose of the contract registers ``bucket``/``path``, or a folder above it."""
    for other in contract.get("exposes") or []:
        binding = (other.get("binding") if isinstance(other, Mapping) else None) or {}
        lake = (binding.get("governance") or {}).get("lakeFormation") or {}
        loc = binding.get("location") or {}
        # What ``registerLocation`` registers: the path as written, or the whole bucket.
        above = aws_lf_files.folder(str(loc.get("path") or "").lstrip("/"))
        if (
            lake.get("registerLocation") is True
            and loc.get("bucket") == bucket
            # Without these two :func:`_emit_lakeformation` registers nothing.
            and loc.get("database")
            and _glue_cataloged(binding, binding.get("format") or "parquet")
            and aws_lf_files.folder(path).startswith(above)
        ):
            return True
    return False


def refuse_bucket_policies(contract: Mapping[str, Any]) -> None:
    """Refuse what :func:`_lf_bucket_policies` refuses, for ``fluid validate``. A location with a
    template that is not resolved yet is judged alone: two of them are not one bucket."""
    exposes = [
        one
        for one in contract.get("exposes") or []
        if isinstance(one, Mapping) and is_cloud(one.get("binding") or {}, "aws")
    ]
    if not any(_lf_grants_of(one["binding"]) for one in exposes):
        return
    named = [one for one in exposes if "{{" not in str((one["binding"].get("location") or {}))]
    alone = [[one] for one in exposes if one not in named]
    for group in [named, *alone]:
        _lf_bucket_policies(
            {**contract, "exposes": group},
            safe_ident(contract.get("id") or contract.get("name") or "x"),
        )


def _lf_governed_files(
    contract: Mapping[str, Any], packaging: Any
) -> List[aws_lf_files.GovernedFiles]:
    """The files of every AWS expose, with whom the contract keeps a part of them from. An expose
    whose policy is refused counts all of its grantees: the emit raises the refusal itself, and
    until then nobody gets more than the contract says."""
    found: List[aws_lf_files.GovernedFiles] = []
    for index, exposure in enumerate(contract.get("exposes") or []):
        binding = exposure.get("binding") or {}
        if not is_cloud(binding, "aws"):
            continue
        loc = binding.get("location") or {}
        bucket, _path = _lf_location(loc, _placement(packaging, exposure))
        path = aws_lf_files.table_path(loc) or ""
        place = (str(_expose_id(exposure) or index), str(bucket or ""), path)
        try:
            exclusions, row_filters, _views = lf_governance(exposure, binding, index)
            files = aws_lf_files.governed_files(
                place, exposure, binding, index, exclusions, row_filters
            )
        except (UnsupportedBindingError, ValueError):
            grantees = tuple(str(grant.get("principal")) for grant in _lf_grants_of(binding))
            files = aws_lf_files.GovernedFiles(*place, in_part=grantees)
        found.append(files)
    return found


def _lf_grants_of(binding: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    gov = (binding.get("governance") or {}).get("lakeFormation") or {}
    return [grant for grant in gov.get("grants") or [] if isinstance(grant, Mapping)]


def _without_restricted_readers(
    bp: Optional[_LfBucketPolicy],
    exposure: Mapping[str, Any],
    files: Sequence[aws_lf_files.GovernedFiles],
    packaging: Any,
) -> Optional[_LfBucketPolicy]:
    """One exposure's bucket policy less the readers it would let past a restriction, ``None``
    when nobody is left."""
    if bp is None:
        return None
    loc = (exposure.get("binding") or {}).get("location") or {}
    bucket, _path = _lf_location(loc, _placement(packaging, exposure))
    path = aws_lf_files.table_path(loc) or ""
    (grants,) = bp.grants
    kept: List[str] = []
    for principal in grants.principals:
        opened = aws_lf_files.opened_by(principal, str(bucket or ""), path, files)
        if opened is None:
            kept.append(principal)
        elif bp.mode == _LF_BUCKET_POLICY_ALL_GRANTEES:
            raise UnsupportedBindingError(
                "lakeformation-bucket-policy",
                f"governance.lakeFormation.bucketPolicy is 'all-grantees', which lets {principal} "
                f"read the files of {opened[0].expose} straight from S3, and the contract does not "
                f"let {opened[1]} read all of that table. A read from S3 passes every "
                "excluded column, mask and row filter.",
                (
                    "Omit bucketPolicy, or set 'cross-account': forge-cli then writes no "
                    "statement for a restricted reader.",
                    "Set 'none' when the location is registered with Lake Formation "
                    "(registerLocation: true) and every reader comes in through it.",
                ),
            )
    if not kept:
        return None
    return replace(bp, grants=(replace(grants, principals=tuple(kept)),))


def _lf_bucket_policies(contract: Mapping[str, Any], cid: str) -> Dict[str, _LfBucketPolicy]:
    """Every bucket's one ``aws_s3_bucket_policy``, by resource key, over all its exposures.

    S3 keeps one policy per bucket, and the hashicorp/aws docs warn that more
    than one ``aws_s3_bucket_policy`` on a bucket means "the policy applied
    last will silently override any previously applied policy". Each exposure
    used to emit its own under the bucket's key, so a second exposure on the
    bucket replaced the first one's statements: a grantee in another account
    lost ``s3:GetObject`` on the first prefix. So the exposures on a bucket are
    merged, in contract order, into one policy whose grantees are numbered
    across all of them (Sids and ``data.aws_arn`` keys stay unique). A bucket
    with one exposure gets exactly the policy it got before.

    Walks the exposures as :meth:`AwsIacPlugin.emit` does. Two exposures that
    ask the bucket for different ``bucketPolicy`` modes are refused, because
    the one policy cannot be both; ``none`` contributes no statement.

    A reader that the contract withholds something from under the same location gets no
    statement (``aws_lf_files``), and ``all-grantees`` beside one is refused.
    """
    packaging = resolve_packaging(contract)
    policies: Dict[str, _LfBucketPolicy] = {}
    files = _lf_governed_files(contract, packaging)
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") or {}
        if not is_cloud(binding, "aws"):
            continue
        bp = _lf_bucket_policy(
            binding,
            binding.get("location") or {},
            binding.get("format") or "parquet",
            cid,
            placement=_placement(packaging, exposure),
        )
        bp = _without_restricted_readers(bp, exposure, files, packaging)
        if bp is None:
            continue
        merged = policies.get(bp.policy_key)
        if merged is None:
            policies[bp.policy_key] = bp
            continue
        if merged.mode != bp.mode:
            raise UnsupportedBindingError(
                "lakeformation-bucket-policy",
                f"two exposes grant through Lake Formation on the bucket {bp.bucket_arn!r} "
                f"with different bucketPolicy values ({merged.mode!r} and {bp.mode!r}); a "
                "bucket has one bucket policy.",
                ("Declare the same bucketPolicy on every expose whose grants land in the bucket.",),
            )
        policies[bp.policy_key] = _LfBucketPolicy(
            mode=merged.mode,
            policy_key=merged.policy_key,
            bucket_ref=merged.bucket_ref,
            bucket_arn=merged.bucket_arn,
            grants=merged.grants
            + tuple(
                _LfBucketGrants(
                    object_arns=grants.object_arns,
                    list_prefixes=grants.list_prefixes,
                    principals=grants.principals,
                    first=len(merged.principals),
                )
                for grants in bp.grants
            ),
        )
    return policies


def _lf_other_account_grantees(
    bp: _LfBucketPolicy, grants: Optional[_LfBucketGrants] = None
) -> str:
    """HCL map ``{"<grantee index>" = <arn>}`` of the grantees NOT in the applying account.

    Of one exposure's ``grants``, or of the whole policy: a ``merge`` of every
    exposure's map, whose keys never collide because the grantees are numbered
    across the policy. A one-exposure policy's map is written as before.

    Only emitter-controlled text goes in: ``safe_ident`` keys and literal
    attribute names. The ARNs themselves stay in the ``data.aws_arn`` blocks,
    as plain strings the renderer escapes, so a contract cannot inject an
    interpolation through this expression.
    """
    if grants is None:
        maps = [_lf_other_account_grantees(bp, each) for each in bp.grants]
        return maps[0] if len(maps) == 1 else f"merge({', '.join(maps)})"
    grantees = ", ".join(
        f"data.aws_arn.{bp.grantee_key(grants.first + i)}" for i in range(len(grants.principals))
    )
    index = f"i + {grants.first}" if grants.first else "i"
    return (
        f"{{for i, g in [{grantees}] : tostring({index}) => g.arn "
        "if g.account != data.aws_caller_identity.fluid_lf_caller.account_id}"
    )


def _emit_lf_bucket_policy(resources: Dict[str, Any], bp: _LfBucketPolicy) -> None:
    """Emit the ``aws_s3_bucket_policy`` resource for one bucket's LF grants.

    One resource per bucket, carrying the statements of every exposure whose
    grants land in it (:func:`_lf_bucket_policies`).

    NOTE (v2): ``aws_s3_bucket_policy`` is authoritative for the whole bucket,
    so two products sharing one pool would each rewrite the other's policy on
    every apply. The prefix-scoped statements keep each grant narrow, but a
    tenancy registry that detects the collision is RFC v2 work — flagged, not
    silently accepted.
    """
    body: Dict[str, Any] = {"bucket": bp.bucket_ref}
    if bp.mode == _LF_BUCKET_POLICY_ALL_GRANTEES:
        # On the ``{account}-fluid-data`` fallback the ARNs interpolate the
        # account (:func:`_lf_s3_arn`), so the document is a ``TofuExpr`` and
        # the contract-derived text in it is escaped here instead of by the
        # renderer.
        live = isinstance(bp.bucket_arn, TofuExpr)
        text = _literal if live else str
        statements: List[Dict[str, Any]] = []
        for grants in bp.grants:
            for offset, principal in enumerate(grants.principals):
                sid_idx = grants.first + offset
                list_statement: Dict[str, Any] = {
                    "Sid": f"FluidLfBucketList{sid_idx}",
                    "Effect": "Allow",
                    "Principal": {"AWS": text(principal)},
                    "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
                    "Resource": bp.bucket_arn,
                }
                if grants.list_prefixes:
                    list_statement["Condition"] = {
                        "StringLike": {"s3:prefix": [text(p) for p in grants.list_prefixes]}
                    }
                statements.append(list_statement)
                statements.append(
                    {
                        "Sid": f"FluidLfBucketGet{sid_idx}",
                        "Effect": "Allow",
                        "Principal": {"AWS": text(principal)},
                        "Action": ["s3:GetObject"],
                        "Resource": (
                            grants.object_arns[0]
                            if len(grants.object_arns) == 1
                            else list(grants.object_arns)
                        ),
                    }
                )
        policy = json.dumps(
            {"Version": "2012-10-17", "Statement": statements},
            sort_keys=True,
            separators=(",", ":"),
        )
        body["policy"] = TofuExpr(policy) if live else policy
    else:
        # cross-account: the statements are built at plan time by the policy
        # document :func:`_emit_lf_bucket_policy_data` declares; no instance
        # at all when every grantee is in the applying account.
        body["count"] = tofu_ref(f"length({_lf_other_account_grantees(bp)}) > 0 ? 1 : 0")
        body["policy"] = tofu_ref(f"data.aws_iam_policy_document.{bp.policy_key}.json")
    resources.setdefault("aws_s3_bucket_policy", {})[bp.policy_key] = body


def _emit_lf_bucket_policy_data(
    data: Dict[str, Any], contract: Mapping[str, Any], cid: str
) -> None:
    """Declare the data sources a ``cross-account`` LF bucket policy reads.

    Asks :func:`_lf_bucket_policies` the same question as
    :meth:`AwsIacPlugin.emit`, so every ``data.`` reference
    :func:`_emit_lf_bucket_policy` writes has its declaration here. Per bucket
    policy: one ``aws_arn`` per grantee (the provider's own ARN parser supplies
    ``.account``) and one ``aws_iam_policy_document`` whose ``dynamic``
    statements iterate only over the grantees in other accounts, a pair per
    exposure on the bucket, each over its own grantees and scoped to its own
    prefix. Nothing is added for ``all-grantees`` or ``none``.
    """
    for bp in _lf_bucket_policies(contract, cid).values():
        if bp.mode != _LF_BUCKET_POLICY_CROSS_ACCOUNT:
            continue
        arns = data.setdefault("aws_arn", {})
        for index, principal in enumerate(bp.principals):
            arns[bp.grantee_key(index)] = {"arn": principal}
        statements: List[Dict[str, Any]] = []
        for grants in bp.grants:
            grantees = tofu_ref(_lf_other_account_grantees(bp, grants))
            list_content: Dict[str, Any] = {
                # ``statement.key`` is the grantee's index, so a Sid names the
                # same grantee as the all-grantees policy does.
                "sid": TofuExpr("FluidLfBucketList" + tofu_ref("statement.key")),
                "effect": "Allow",
                "principals": {"type": "AWS", "identifiers": [tofu_ref("statement.value")]},
                "actions": ["s3:ListBucket", "s3:GetBucketLocation"],
                "resources": [bp.bucket_arn],
            }
            if grants.list_prefixes:
                list_content["condition"] = {
                    "test": "StringLike",
                    "variable": "s3:prefix",
                    "values": list(grants.list_prefixes),
                }
            get_content: Dict[str, Any] = {
                "sid": TofuExpr("FluidLfBucketGet" + tofu_ref("statement.key")),
                "effect": "Allow",
                "principals": {"type": "AWS", "identifiers": [tofu_ref("statement.value")]},
                "actions": ["s3:GetObject"],
                "resources": list(grants.object_arns),
            }
            statements.append({"for_each": grantees, "content": list_content})
            statements.append({"for_each": grantees, "content": get_content})
        data.setdefault("aws_iam_policy_document", {})[bp.policy_key] = {
            "dynamic": {"statement": statements}
        }


def lf_column_exclusions(
    exposure: Mapping[str, Any], binding: Mapping[str, Any], index: int = 0
) -> Optional[Dict[int, Tuple[str, ...]]]:
    """``column_access.lf_exclusions``, refused where no Lake Formation grant can carry it.

    The exclusions reach a grant only as ``table_with_columns`` on a Glue-catalog
    table, so a restriction on another format, or on a binding that names no
    database and table, would be dropped by :func:`_emit_lakeformation`.

    An Iceberg table in another catalog (Lakekeeper, REST...) is refused first,
    by name: ``column_access`` would otherwise tell the author to add Lake
    Formation grants, which :func:`refuse_lake_formation_on_external_catalog`
    then refuses.
    """
    if column_access.restrictions_for(exposure, index) and not is_glue_cataloged(binding):
        kind = binding_catalog_kind(binding)
        raise UnsupportedBindingError(
            "column-restriction-unenforceable",
            f"exposes[{exposure.get('exposeId') or index}] restricts columns, but its Iceberg "
            f"table lives in the {kind!r} catalog (location.catalog), not in AWS Glue; the AWS "
            "emitter enforces column restrictions only through Lake Formation grants on a "
            "Glue-catalog table, so nothing would enforce them.",
            (
                f"Enforce the restriction in the {kind} catalog's own access control.",
                "Remove location.catalog (or set it to 'glue') to keep the table in the Glue "
                "catalog, where Lake Formation grants carry the restriction.",
            ),
        )
    exclusions = column_access.lf_exclusions(exposure, binding, index)
    loc = binding.get("location") or {}
    fmt = str(binding.get("format") or "parquet")
    if exclusions is not None and (
        not _glue_cataloged(binding, fmt) or not loc.get("database") or not loc.get("table")
    ):
        raise UnsupportedBindingError(
            "column-restriction-unenforceable",
            f"exposes[{exposure.get('exposeId') or index}] restricts columns, but its {fmt} "
            "binding names no Glue table; the AWS emitter enforces column restrictions "
            "through Lake Formation grants on a Glue-catalog table (location.database and "
            "location.table), and without one they would not reach the grants.",
            ("Restrict the columns of the Glue table expose instead.",),
        )
    if exclusions:
        _refuse_grants_left_no_column(exposure, binding, exclusions, index)
    return exclusions


def lf_row_filters(
    exposure: Mapping[str, Any], binding: Mapping[str, Any], index: int = 0
) -> Dict[int, RowFilter]:
    """``{grant index: row filter}``: the contract's row filters on their principals' grants.

    A filter's principal resolves through ``binding.principals`` to its IAM identities;
    each read grant held by one of them carries the filter (:func:`_emit_lakeformation`
    grants it on a data cells filter instead of the table). A grant is held by an
    identity when the two have one :func:`~fluid_build.iac.principals.aws_principal_key`
    (another path or case is the same role), and reads with ``SELECT`` or ``ALL`` in
    either of its lists (:func:`column_access.lf_grant_reads`).

    Refused, because Lake Formation unions grants and the filtered role would read every
    row: a filtered role's ``SELECT`` in ``permissionsWithGrantOption``; a read grant to
    a set that may hold a filtered role (``IAM_ALLOWED_PRINCIPALS``, its account, a SAML
    group of it, an organization or OU); two filters on one role. A filter with no read grant to carry
    it is refused too: Lake Formation would let nobody read less. So is a filter on a
    binding that names no Glue-catalog table (a Redshift or Kinesis format, or no
    ``location.database``), where :func:`_emit_lakeformation` writes nothing at all.
    """
    filters = row_filters_for(exposure, index, dialect="athena")
    if not filters:
        return {}
    where = f"exposes[{exposure.get('exposeId') or index}].policy.authz.rowFilters"
    if not is_glue_cataloged(binding):
        # Refused by name, as column restrictions are: the generic message below
        # would send the author to Lake Formation grants, which
        # :func:`refuse_lake_formation_on_external_catalog` then refuses.
        kind = binding_catalog_kind(binding)
        raise UnsupportedBindingError(
            "row-filter-unenforceable",
            f"{where} filters rows, but its Iceberg table lives in the {kind!r} catalog "
            "(location.catalog), not in AWS Glue; the AWS emitter enforces row filters only "
            "as Lake Formation data cells filters on a Glue-catalog table, so nothing would "
            "enforce it.",
            (
                f"Enforce the filter in the {kind} catalog's own access control.",
                "Remove location.catalog (or set it to 'glue') to keep the table in the Glue "
                "catalog, where a data cells filter carries the row filter.",
            ),
        )
    loc = binding.get("location") or {}
    fmt = str(binding.get("format") or "parquet")
    if not _glue_cataloged(binding, fmt) or not loc.get("database") or not loc.get("table"):
        formats = sorted(_GLUE_CATALOG_FORMATS)
        raise UnsupportedBindingError(
            "row-filter-unenforceable",
            f"{where} filters rows, but its {fmt} binding names no Glue-catalog table; the "
            "AWS emitter enforces row filters only as Lake Formation data cells filters on "
            f"one, a binding of format {', '.join(formats[:-1])} or {formats[-1]} with a "
            "location.database and location.table. It would not be enforced.",
            ("Move the filter to such an expose, or remove it from this one.",),
        )
    gov = (binding.get("governance") or {}).get("lakeFormation") or {}
    grants = gov.get("grants") if isinstance(gov, Mapping) else None
    if not grants:
        raise UnsupportedBindingError(
            "row-filter-unenforceable",
            f"{where} filters rows, but this aws binding has no governance.lakeFormation "
            "grants on a Glue table to carry the filter, so nothing would enforce it.",
            ("Grant the filtered principal SELECT in governance.lakeFormation.grants.",),
        )
    # Matched by key, not as written: a grant may spell the filtered role another way
    # (its path, its case), and Lake Formation unions grants, so one left on the table
    # would read every row beside the filter.
    by_key = _lf_row_filters_by_key(filters, principal_map(binding), where)
    out: Dict[int, RowFilter] = {}
    for i, grant in enumerate(grants):
        flt = _lf_grant_row_filter(grant, i, by_key, where)
        if flt is not None:
            out[i] = flt
    for flt in filters:
        if not any(held is flt for held in out.values()):
            raise UnsupportedBindingError(
                "row-filter-unenforceable",
                f"{where} filters {flt.principal}, but no governance.lakeFormation grant reads "
                "the table as it, so the filter would narrow nothing.",
                ("Grant the principal SELECT, or remove the filter.",),
            )
    return out


def _lf_row_filters_by_key(
    filters: Sequence[RowFilter], mapping: Any, where: str
) -> Dict[str, RowFilter]:
    """``{aws_principal_key: row filter}`` over every identity each filter's principal
    resolves to; two filters on one role are refused (Lake Formation unions grants)."""
    by_key: Dict[str, RowFilter] = {}
    for flt in filters:
        for identity in resolve_principal(flt.principal, mapping, platform=AWS, where=where):
            other = by_key.setdefault(aws_principal_key(identity), flt)
            if other is not flt:
                raise UnsupportedBindingError(
                    "row-filter-unenforceable",
                    f"{where} filters {other.principal} and {flt.principal}, which both "
                    f"resolve to {identity}; Lake Formation unions the two filters' grants, so "
                    "that role would read the rows of either.",
                    ("Combine the two predicates into one filter for the one role.",),
                )
    return by_key


def _refuse_what_reads_past_a_filter(
    at: str, principal: str, own: Optional[RowFilter], by_key: Mapping[str, RowFilter]
) -> None:
    """Refuse a read grant through which a filtered principal could still read other rows: one
    to a set that may hold it, or one to a role of an account that is filtered as a whole. A
    set with a filter of its own is no way past an equal one. A SAML user or group with one is
    the contract's own word on what its people read."""
    others = [
        held
        for held, flt in by_key.items()
        if held != aws_principal_key(principal) and (own is None or flt.where != own.where)
    ]
    own_word = own is not None and aws_principal_is_saml(principal)
    if not own_word and any(aws_principal_relation(principal, held) == HOLDS for held in others):
        raise column_access.lf_set_grant_refusal(
            "row-filter-unenforceable",
            at,
            principal,
            "every row" if own is None else f"the rows that {principal} reads",
            "one that is filtered",
            "Give it a row filter of its own: its people then read those rows, also the ones "
            "who are filtered elsewhere.",
        )
    if own is None and any(aws_principal_relation(principal, held) == MEMBER for held in others):
        raise UnsupportedBindingError(
            "row-filter-unenforceable",
            f"{at} lets {principal} read every row, and the filter names the whole account it "
            "belongs to. Lake Formation gives it what its own grant says.",
            ("Name each filtered role or user by its own ARN.",),
        )


def lf_shared_rows(
    exposure: Mapping[str, Any], binding: Mapping[str, Any], index: int
) -> Tuple[List[str], List[str]]:
    """``column_access.lf_shared_readers`` for row filters: ``(warnings, notes)`` on unfiltered
    read grants beside a filtered SAML user or group. One to another SAML group is a warning, as
    a filter of its own says what its people read. One to a role is a note: a role that writes
    cannot take a filter, so ``--strict`` would stop the contract for good."""
    held = lf_row_filters(exposure, binding, index)
    if not held:
        return [], []
    where = f"exposes[{exposure.get('exposeId') or index}].policy.authz.rowFilters"
    grants = ((binding.get("governance") or {}).get("lakeFormation") or {}).get("grants") or []
    mapping = principal_map(binding)
    filtered = [
        identity
        for flt in row_filters_for(exposure, index, dialect="athena")
        for identity in resolve_principal(flt.principal, mapping, platform=AWS, where=where)
    ]
    readers = [
        str(grant.get("principal"))
        for i, grant in enumerate(grants)
        if i not in held and column_access.lf_grant_reads(grant)
    ]
    found: Tuple[List[str], List[str]] = ([], [])
    for identity in filtered:
        near = [p for p in readers if aws_principal_relation(p, identity) == MAY_SHARE]
        groups = [p for p in near if aws_principal_is_saml(p)]
        roles = [p for p in near if p not in groups]
        if groups:
            line = column_access.lf_share_line(identity, groups, ())
            found[0].append(f"{where}: {line}. If that is meant, give each a row filter of its own")
        if roles:
            found[1].append(f"{where}: {column_access.lf_share_line(identity, roles, ())}")
    return found


def _lf_grant_row_filter(
    grant: Any, i: int, by_key: Mapping[str, RowFilter], where: str
) -> Optional[RowFilter]:
    """The row filter grant ``i`` must read through, or ``None`` when it reads unfiltered.

    Refused: a read grant past a filter (:func:`_refuse_what_reads_past_a_filter`), and a
    filtered role's ``SELECT`` with the grant option.
    """
    if not column_access.lf_grant_reads(grant):
        return None
    principal = str(grant.get("principal"))
    at = f"governance.lakeFormation.grants[{i}]"
    flt = by_key.get(aws_principal_key(principal))
    _refuse_what_reads_past_a_filter(f"{where} filters rows, but {at}", principal, flt, by_key)
    if flt is None:
        return None
    regrant = {str(p).upper() for p in grant.get("permissionsWithGrantOption") or ()}
    if column_access.LF_READ_PERMISSIONS & regrant:
        raise UnsupportedBindingError(
            "row-filter-unenforceable",
            f"{where} filters {flt.principal}, but {at} gives {principal} SELECT in "
            "permissionsWithGrantOption. The filtered role reads through a data cells "
            "filter, granted SELECT only: the grant option cannot go on the table without "
            "letting the role grant every row, to itself or anyone, and dropping it would "
            "take away a right the contract asks for.",
            (
                "Remove SELECT (and ALL) from permissionsWithGrantOption.",
                "Grant the grant option to a principal no row filter names.",
            ),
        )
    return flt


@dataclass(frozen=True)
class _LfMaskedView:
    """A protected Glue Data Catalog view that returns masked columns to one principal."""

    principal: str
    name: str
    sql: str
    definer: str
    validation_connection: str


def _athena_mask(column_sql: str, rule: str) -> str:
    """The column masked by ``rule``, in Athena SQL, as BigQuery's rule of the same name.

    ``XXXXX`` and the last (or first) four characters, a value of four characters or
    fewer hashed (SHA-256, hex) instead, and NULL kept NULL; ``nullify`` is NULL.
    """
    if rule == "nullify":
        return "CAST(NULL AS varchar)"
    shown = (
        f"concat('XXXXX', substr({column_sql}, -4))"
        if rule == "last_four"
        else f"concat(substr({column_sql}, 1, 4), 'XXXXX')"
    )
    return (
        f"CASE WHEN {column_sql} IS NULL THEN NULL "
        f"WHEN length({column_sql}) <= 4 THEN to_hex(sha256(to_utf8({column_sql}))) "
        f"ELSE {shown} END"
    )


_STRING_TYPES = frozenset({"string", "varchar", "text", "char"})


def _grant_raw_columns(
    grant: Mapping[str, Any],
    schema: Sequence[Mapping[str, Any]],
    derived_exclusions: Optional[Sequence[str]],
) -> set:
    """The columns a Lake Formation grant lets its principal read raw from the table.

    A protected view reads the table as its definer, so whatever it selects its reader
    reads, whatever the reader's own grant allows: the view must select no column the
    grant does not. A ``columns:`` list is the grant's allow list; otherwise every
    column less its exclusions, derived or written as ``excludedColumns`` (the two
    agree, or the emit is refused), as :func:`_emit_lakeformation` grants them.
    """
    declared = {str(c.get("name")) for c in schema if c.get("name")}
    listed = grant.get("columns")
    if listed:
        return declared & {str(c) for c in listed}
    excluded = derived_exclusions or grant.get("excludedColumns") or ()
    return declared - {str(c) for c in excluded}


def lf_masked_views(
    exposure: Mapping[str, Any],
    binding: Mapping[str, Any],
    index: int,
    exclusions: Mapping[int, Tuple[str, ...]],
    row_filters: Mapping[int, RowFilter],
) -> List[_LfMaskedView]:
    """The protected views the expose's masked principals read (Lake Formation cannot mask).

    One view per read grant whose principal ``access: mask`` names: every column the
    principal may read raw, plus its masked columns through :func:`_athena_mask`, and
    its row filter as the view's ``WHERE``, since the view reads the table as its
    definer. The definer and the Athena validation connection are the binding's
    ``governance.lakeFormation.maskedViews`` (``definer``, ``validationConnection``):
    without them a mask is refused, never dropped.
    """
    restrictions = column_access.restrictions_for(exposure, index)
    if not restrictions or not any(r.access == column_access.MASK for r in restrictions):
        return []
    where = f"exposes[{exposure.get('exposeId') or index}].policy.authz.columnRestrictions"
    gov = (binding.get("governance") or {}).get("lakeFormation") or {}
    grants = gov.get("grants") or []
    views_cfg = gov.get("maskedViews") if isinstance(gov, Mapping) else None
    definer = (views_cfg or {}).get("definer") if isinstance(views_cfg, Mapping) else None
    connection = (
        (views_cfg or {}).get("validationConnection") if isinstance(views_cfg, Mapping) else None
    )
    if not definer or not connection:
        raise UnsupportedBindingError(
            "column-mask-unenforceable",
            f"{where} masks columns, but Lake Formation cannot mask, and this aws binding "
            "declares no governance.lakeFormation.maskedViews (definer, validationConnection) "
            "for the protected view that would return them masked.",
            (
                "Add governance.lakeFormation.maskedViews: definer (an IAM role Glue and Lake "
                "Formation may assume) and validationConnection (a VIEW_VALIDATION_ATHENA Glue "
                "connection).",
                "Or deny the columns instead of masking them.",
            ),
        )
    loc = binding.get("location") or {}
    database, table = loc.get("database"), loc.get("table")
    mapping = principal_map(binding)

    def resolve(principal: str) -> Tuple[str, ...]:
        # Compared by key: a grant may spell the role another way (its path, its case).
        identities = resolve_principal(principal, mapping, platform=AWS, where=where)
        return tuple(aws_principal_key(identity) for identity in identities)

    readers = column_access.lf_readers(grants)
    masks = column_access.column_masks(exposure, restrictions, resolve, readers, where=where)
    schema = [
        c for c in ((exposure.get("contract") or {}).get("schema") or []) if isinstance(c, Mapping)
    ]
    types = {str(c.get("name")): str(c.get("type") or "").lower() for c in schema}
    for column in masks:
        if masks[column][0] != "nullify" and types.get(column) not in _STRING_TYPES:
            raise UnsupportedBindingError(
                "column-mask-type",
                f"{where} masks {column} ({types.get(column) or 'no type'}) by "
                f"{masks[column][0]}, which masks text; the protected view on AWS returns it "
                "as a string.",
                ("Mask a string column, or use mask: nullify.",),
            )
    views: List[_LfMaskedView] = []
    for i, grant in enumerate(grants):
        # Only a grant the emitter writes and that reads: a view is a read of its own,
        # run as its definer, so one built for a DESCRIBE grant would hand its role
        # the table without the read grant's exclusions or row filter.
        if not column_access.lf_grant_reads(grant) or not grant.get("permissions"):
            continue
        principal = str(grant.get("principal"))
        key = aws_principal_key(principal)
        mine = [c for c, (_rule, ids) in masks.items() if key in ids]
        if not mine:
            continue
        raw = _grant_raw_columns(grant, schema, exclusions.get(i)) - set(mine)
        select = []
        for col in schema:
            name = str(col.get("name"))
            if name not in mine and name not in raw:
                continue
            quoted = f'"{validate_ident(name)}"'
            select.append(
                f"{_athena_mask(quoted, masks[name][0])} AS {quoted}" if name in mine else quoted
            )
        sql = (
            f"SELECT {', '.join(select)} FROM "
            f'"{validate_ident(str(database))}"."{validate_ident(str(table))}"'
        )
        flt = row_filters.get(i)
        if flt is not None:
            sql += f" WHERE {flt.where}"
        suffix = "" if len(views) == 0 else f"_{len(views) + 1}"
        views.append(
            _LfMaskedView(
                principal=principal,
                name=f"{table}_masked{suffix}",
                sql=sql,
                definer=str(definer),
                validation_connection=str(connection),
            )
        )
    return views


def refuse_shared_lake_formation_places(contract: Mapping[str, Any]) -> None:
    """Refuse two exposes on one Glue table, and two names that fold to one key, where
    either has ``governance.lakeFormation`` (``aws_lf_addresses.refuse_shared_places``).
    ``fluid validate`` runs this too."""
    places = []
    for index, exposure in enumerate(contract.get("exposes") or []):
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if not isinstance(binding, Mapping) or not is_cloud(binding, "aws"):
            continue
        loc = binding.get("location") or {}
        if not isinstance(loc, Mapping) or not loc.get("database"):
            continue
        if not _glue_cataloged(binding, binding.get("format") or "parquet"):
            continue
        governance = binding.get("governance")
        governed = isinstance(governance, Mapping) and bool(governance.get("lakeFormation"))
        expose = str(_expose_id(exposure) or index)
        database = str(loc["database"])
        places.append((expose, database, str(loc.get("table") or ""), governed))
        if governed and loc.get("table"):
            # A policy it cannot read is refused by the expose's own check, with its reason.
            with contextlib.suppress(UnsupportedBindingError, ValueError):
                views = lf_governance(exposure, binding, index)[2]
                places.extend((expose, database, view.name, True) for view in views)
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    refuse_shared_places(places, cid)


def lf_governance(
    exposure: Mapping[str, Any], binding: Mapping[str, Any], index: int = 0
) -> Tuple[Optional[Dict[int, Tuple[str, ...]]], Dict[int, RowFilter], List[_LfMaskedView]]:
    """``(exclusions, row_filters, masked_views)``: one aws expose's Lake Formation policy.

    :func:`lf_column_exclusions`, :func:`lf_row_filters` and :func:`lf_masked_views`, in
    that order, as :meth:`AwsIacPlugin.emit` writes them, raising whatever it would.
    ``fluid validate`` runs this too (``iac/governance_validation.py``), so each refusal
    is reported at stage 2 with the emitter's own message, never first at apply.
    """
    exclusions = lf_column_exclusions(exposure, binding, index)
    row_filters = lf_row_filters(exposure, binding, index)
    masked_views = lf_masked_views(exposure, binding, index, exclusions or {}, row_filters)
    return exclusions, row_filters, masked_views


def _refuse_grants_left_no_column(
    exposure: Mapping[str, Any],
    binding: Mapping[str, Any],
    exclusions: Mapping[int, Tuple[str, ...]],
    index: int,
) -> None:
    """Refuse a read grant whose principal the column restrictions leave no column.

    The grant's excluded columns would be every column of the table, and
    :func:`_emit_lakeformation` would write a column wildcard that excludes all
    of them: the same grant :func:`_check_lf_grant_columns` refuses when it is
    written by hand as ``excludedColumns``. Run here, where ``fluid validate``
    and the emitter both derive the exclusions, so stage 2 refuses it too.
    """
    declared = {
        str(col.get("name"))
        for col in ((exposure.get("contract") or {}).get("schema") or [])
        if isinstance(col, Mapping) and col.get("name")
    }
    if not declared:
        return
    grants = ((binding.get("governance") or {}).get("lakeFormation") or {}).get("grants") or []
    for idx, excluded in sorted(exclusions.items()):
        if not declared <= set(excluded):
            continue
        principal = grants[idx].get("principal") if idx < len(grants) else None
        raise UnsupportedBindingError(
            "lakeformation-grant-columns",
            f"exposes[{exposure.get('exposeId') or index}] "
            f"governance.lakeFormation.grants[{idx}] gives {principal} read access, but "
            "the contract's column restrictions let it read no column of the table, so "
            "the grant would give it nothing to read.",
            (
                "Remove the grant if the principal should read nothing.",
                "Allow it at least one column in policy.authz.columnRestrictions.",
            ),
        )


def _emit_spark_writer_grants(
    resources: Dict[str, Any],
    names: LakeFormationNames,
    database: Any,
    table: Any,
    table_key: str,
    writers: Sequence["aws_ingest.Writer"],
    count: Any = None,
) -> None:
    """Each forge Spark job that writes the table gets ``INSERT``, ``ALTER``, ``DESCRIBE``
    and ``SELECT`` on it (and ``DELETE`` for a batch job, which overwrites): what an Iceberg
    commit through Lake Formation takes. ``count``, when given, decides at plan whether the
    grant exists (:func:`_where_lake_formation_governs`)."""
    for idx, writer in enumerate(writers):
        if writer.principal is None:
            continue  # emr-ec2: the cluster's own role, which forge does not know
        earlier = f"spark_writer_{table}_{idx}"
        permissions = ["ALTER", "DESCRIBE", "INSERT", "SELECT"]
        if writer.overwrites:
            permissions.append("DELETE")
        body: Dict[str, Any] = {
            "principal": writer.principal,
            "permissions": sorted(permissions),
            "table": [
                {
                    "database_name": tofu_ref(f"aws_glue_catalog_table.{table_key}.database_name"),
                    "name": tofu_ref(f"aws_glue_catalog_table.{table_key}.name"),
                }
            ],
        }
        if count is not None:
            body = {"count": count, **body}
        names.grant(resources, database, table, body, earlier=earlier)


def _where_lake_formation_governs(settings_key: str) -> TofuExpr:
    """1 where the account's Lake Formation settings govern new tables, else 0.

    An account that keeps the ``IAM_ALLOWED_PRINCIPALS`` default lets IAM alone decide who
    reads and writes a new table; one that removed it (Lake Formation's own advice) lets no
    principal at all until Lake Formation grants it. Read at plan from
    ``data.aws_lakeformation_data_lake_settings``, so the module is the same text in both."""
    defaults = (
        f"data.aws_lakeformation_data_lake_settings.{settings_key}"
        ".create_table_default_permissions"
    )
    return TofuExpr(
        f'${{length([for d in {defaults} : d if d.principal == "IAM_ALLOWED_PRINCIPALS"]) '
        "== 0 ? 1 : 0}"
    )


def _emit_default_spark_writer_grants(
    resources: Dict[str, Any],
    binding: Mapping[str, Any],
    loc: Mapping[str, Any],
    fmt: str,
    cid: str,
    names: LakeFormationNames,
    writers: Sequence["aws_ingest.Writer"],
    settings_key: Optional[str],
) -> None:
    """The grants a forge Spark job needs to write its own table through Lake Formation,
    for an output whose binding declares no ``governance.lakeFormation``: emitted where
    the account's settings say Lake Formation governs new tables, and nowhere else."""
    database, table = loc.get("database"), loc.get("table")
    if not (settings_key and writers and database and table and _glue_cataloged(binding, fmt)):
        return
    _emit_spark_writer_grants(
        resources,
        names,
        database,
        table,
        safe_ident(f"{cid}_{database}_{table}"),
        writers,
        count=_where_lake_formation_governs(settings_key),
    )


def _emit_lakeformation(
    resources: Dict[str, Any],
    binding: Mapping[str, Any],
    loc: Mapping[str, Any],
    fmt: str,
    cid: str,
    names: LakeFormationNames,
    *,
    placement: _Placement = _LEGACY_PLACEMENT,
    exclusions: Optional[Mapping[int, Tuple[str, ...]]] = None,
    row_filters: Optional[Mapping[int, RowFilter]] = None,
    masked_views: Sequence["_LfMaskedView"] = (),
    lf_tags: Sequence[Mapping[str, str]] = (),
    spark_writers: Sequence["aws_ingest.Writer"] = (),
    spark_registration_role: Optional[str] = None,
    spark_lf_settings: Optional[str] = None,
) -> None:
    """Emit per-exposure LF resources. Without a ``governance.lakeFormation`` block, only
    the forge Spark jobs' own grants, where Lake Formation governs new tables
    (:func:`_emit_default_spark_writer_grants`, ``spark_lf_settings``).

    ``spark_writers`` are the forge Spark jobs that write this table
    (:mod:`aws_ingest`): each job role gets ``INSERT``, ``ALTER``, ``DESCRIBE`` and
    ``SELECT`` on it (and ``DELETE`` for a batch job, which overwrites), what an Iceberg
    commit through Lake Formation takes. ``spark_registration_role`` is the role
    ``aws_ingest`` made for a location such a job writes: the location is registered with
    it, as the service-linked role cannot write.

    ``lf_tags`` is :func:`lf_tag_associations`: the table's one
    ``aws_lakeformation_resource_lf_tags``, naming a tag this module creates by
    reference to its key and a tag owned outside the contract by its literal key.

    ``row_filters`` is :func:`lf_row_filters`: a grant that carries one reads through a
    data cells filter (the filter's predicate, and the grant's excluded columns as its
    column wildcard's exclusions), so its ``SELECT`` is granted on the filter, not on
    the table. ``masked_views`` is :func:`lf_masked_views`: each becomes a protected
    Glue Data Catalog view (``VIRTUAL_VIEW``, SECURITY DEFINER), its definer is
    granted ``SELECT`` with grant option on the table and ``CREATE_TABLE`` and
    ``DESCRIBE`` on the database, and its principal ``SELECT`` and ``DESCRIBE`` on the view.

    ``exclusions`` is ``column_access.lf_exclusions``: for each grant index, the
    columns the contract's ``policy.authz.columnRestrictions`` do not let that
    grant's principal read. They become the grant's ``excluded_column_names``;
    a hand-written ``excludedColumns`` was checked to agree with them.

    Under a REFERENCED bucket the grants narrow to the binding's
    ``location.path`` prefix rather than the bucket root (RFC §Security —
    "LF registers the ``path`` prefix, not the bucket"), and every Glue /
    S3 reference switches to its ``data.`` address.
    """
    gov = (binding.get("governance") or {}).get("lakeFormation") or {}
    if not gov:
        _emit_default_spark_writer_grants(
            resources, binding, loc, fmt, cid, names, spark_writers, spark_lf_settings
        )
        return
    # LF only meaningfully manages access to Glue-catalog-backed formats
    # (file formats on S3). Redshift/Kinesis bindings have their own
    # access-control models and are skipped here. An Iceberg table in another
    # catalog never reaches this: ``emit`` refuses its LF block first
    # (:func:`refuse_lake_formation_on_external_catalog`).
    if not _glue_cataloged(binding, fmt):
        return

    database = loc.get("database")
    table = loc.get("table")
    if not database:
        return

    bucket, path = _lf_location(loc, placement)

    # 1. Register the S3 location with Lake Formation.
    if gov.get("registerLocation") and bucket:
        # Registering a *pool* bucket at its ROOT would hand this product's
        # LF service role access to every other tenant's data.
        _require_pool_prefix(placement, path, what="governance.lakeFormation.registerLocation")
        loc_key = safe_ident(f"{cid}_lf_loc_{bucket}_{path or 'root'}")
        registration: Dict[str, Any] = {
            "arn": _lf_s3_arn(loc, bucket, f"/{path}" if path else ""),
            # ``use_service_linked_role: true`` is the default safe path
            # — LF uses the AWSServiceRoleForLakeFormationDataAccess SLR
            # to access objects under the registered location.
            "use_service_linked_role": True,
        }
        if spark_registration_role:
            # A forge Spark job writes here, with the credentials LF vends, and the SLR
            # cannot write: register with the role that can. Created, with its policy,
            # before the (re-)registration. Moving a registered location from the SLR to
            # it re-registers it: LF vends no credentials for it in between.
            registration = {
                "arn": registration["arn"],
                "role_arn": tofu_ref(f"aws_iam_role.{spark_registration_role}.arn"),
                "use_service_linked_role": False,
                "depends_on": [
                    f"aws_iam_role.{spark_registration_role}",
                    f"aws_iam_role_policy.{spark_registration_role}",
                ],
            }
        resources.setdefault("aws_lakeformation_resource", {})[loc_key] = registration

    db_key = safe_ident(f"{cid}_{database}")
    table_key = safe_ident(f"{cid}_{database}_{table}") if table else None

    # 2. Principal grants: one aws_lakeformation_permissions resource for each principal,
    #    targeting either .table or .table_with_columns (when columns / excludedColumns
    #    is set, and then with SELECT only).
    for idx, grant in enumerate(gov.get("grants") or []):
        principal = grant.get("principal")
        perms = list(grant.get("permissions") or [])
        if not principal or not perms:
            continue
        body: Dict[str, Any] = {
            "principal": principal,
            "permissions": perms,
        }
        # Written also when there is none (``LakeFormationNames.grant`` says why).
        gp = grant.get("permissionsWithGrantOption")
        body["permissions_with_grant_option"] = list(gp or [])
        cols = grant.get("columns")
        excluded = (exclusions or {}).get(idx) or grant.get("excludedColumns")
        flt = (row_filters or {}).get(idx)
        if flt is not None and table_key:
            _emit_lf_filtered_grant(
                resources, names, database, table, table_key, idx, principal, flt, cols, excluded
            )
            continue
        if (cols or excluded) and table_key:
            if cols and excluded:
                # One block cannot hold both: Lake Formation takes either a column
                # list or a column wildcard (with its exclusions), never the two.
                raise UnsupportedBindingError(
                    "lakeformation-grant-columns",
                    f"governance.lakeFormation.grants[{idx}] sets both columns and "
                    "excludedColumns; they are mutually exclusive.",
                    (
                        "Keep columns to grant only the listed columns.",
                        "Keep excludedColumns to grant every column except the listed ones.",
                    ),
                )
            twc: Dict[str, Any] = {
                "database_name": tofu_ref(f"aws_glue_catalog_table.{table_key}.database_name"),
                "name": tofu_ref(f"aws_glue_catalog_table.{table_key}.name"),
            }
            if cols:
                # An allow-list: never a wildcard beside it.
                twc["column_names"] = list(cols)
            else:
                # Every column except these. hashicorp/aws: "If excluded_column_names
                # is included, wildcard must be set to true"; without it `tofu plan`
                # fails "Missing required argument" (`tofu validate` does not, as the
                # table name is unknown until plan). The provider also reads the grant
                # back with wildcard = true, so this is what keeps the plan clean.
                twc["wildcard"] = True
                twc["excluded_column_names"] = list(excluded)
            # SELECT only; nothing is split onto a table grant for the same
            # principal. See _lf_column_grant_permissions.
            body["permissions"], column_option = _lf_column_grant_permissions(
                idx, principal, perms, gp or (), excluding=bool(excluded)
            )
            body["permissions_with_grant_option"] = list(column_option or [])
            body["table_with_columns"] = [twc]
            # The principal's only grant on the table (_check_lf_grant_columns), at the address
            # a grant on the whole table has: a limit added or removed replaces it in order.
            resources.setdefault("aws_lakeformation_permissions", {})[
                names.name("grant", database, table, str(principal), earlier=f"grant_{table}_{idx}")
            ] = body
            continue
        if table_key:
            body["table"] = [
                {
                    "database_name": tofu_ref(f"aws_glue_catalog_table.{table_key}.database_name"),
                    "name": tofu_ref(f"aws_glue_catalog_table.{table_key}.name"),
                }
            ]
        else:
            if cols or excluded:
                # A database grant has no columns, so the limit would be dropped
                # without a word, and an exclusion is what keeps a column hidden.
                raise UnsupportedBindingError(
                    "lakeformation-grant-columns",
                    f"governance.lakeFormation.grants[{idx}] limits columns, but the binding "
                    "names no location.table, so the grant would be on the database "
                    f"{database!r} and the column limit would be dropped.",
                    (
                        "Set location.table to the Glue table the columns belong to.",
                        "Remove columns and excludedColumns to grant on the database.",
                    ),
                )
            # Database-level grant when no table is bound.
            body["database"] = [
                {"name": _glue_db_ref(db_key, database, referenced=placement.database_referenced)}
            ]
        names.grant(resources, database, table, body, earlier=f"grant_{table or database}_{idx}")

    # 2a. The forge Spark jobs that write the table, through Lake Formation.
    if table_key:
        _emit_spark_writer_grants(resources, names, database, table, table_key, spark_writers)

    # 2b. The S3 bucket policy for the grantees above (by default only those in
    #     another AWS account) is emitted once per bucket, over every exposure
    #     on it, by :meth:`AwsIacPlugin.emit`. See :func:`_lf_bucket_policies`.

    # 3. LF-tag associations on the table (LF-TBAC): the keys that carry a value,
    #    from :func:`lf_tag_associations`.
    if lf_tags and table_key:
        _emit_lf_tag_association(resources, cid, names, database, table, table_key, lf_tags)

    # 4. Row-level (and optional column-level) filter.
    row_filter = gov.get("rowFilter")
    if row_filter and table_key:
        filter_name = row_filter.get("name")
        row_expr = row_filter.get("rowExpression")
        if filter_name and row_expr:
            col_names = row_filter.get("columnNames")
            excluded_cols = row_filter.get("excludedColumnNames")
            all_cols = bool(row_filter.get("allColumns"))
            # Exactly one of column_names / column_wildcard must be set.
            # When the contract gives explicit columnNames, use those;
            # excludedColumnNames maps to column_wildcard with excludes;
            # otherwise default to wildcard (every column visible — the
            # row-only-filter case).
            col_block: Dict[str, Any]
            if col_names:
                col_block = {"column_names": list(col_names)}
            elif excluded_cols:
                col_block = {"column_wildcard": [{"excluded_column_names": list(excluded_cols)}]}
            else:
                # ``allColumns`` is the explicit form; absence defaults to it
                # because LF requires one of these and "wildcard" is the
                # natural row-only-filter behaviour. The empty list is written
                # out: see _emit_lf_filtered_grant (an omitted one fails apply).
                col_block = {"column_wildcard": [{"excluded_column_names": []}]}
            filter_key = names.name(
                "filter", database, table, filter_name, earlier=f"filter_{table}_{filter_name}"
            )
            resources.setdefault("aws_lakeformation_data_cells_filter", {})[filter_key] = {
                "table_data": [_lf_filter_table_data(table_key, filter_name, row_expr, col_block)]
            }

    # 5. The protected views masked principals read: Lake Formation cannot mask.
    if masked_views and table_key:
        _emit_lf_masked_views(resources, cid, names, database, table, table_key, masked_views)


def _lf_filter_table_data(
    table_key: str, name: str, row_expr: str, col_block: Mapping[str, Any]
) -> Dict[str, Any]:
    """An ``aws_lakeformation_data_cells_filter``'s ``table_data`` on the product's table."""
    return {
        "table_catalog_id": tofu_ref("data.aws_caller_identity.fluid_lf_caller.account_id"),
        "database_name": tofu_ref(f"aws_glue_catalog_table.{table_key}.database_name"),
        "table_name": tofu_ref(f"aws_glue_catalog_table.{table_key}.name"),
        "name": name,
        "row_filter": [{"filter_expression": row_expr}],
        **col_block,
    }


def _emit_lf_tag_association(
    resources: Dict[str, Any],
    cid: str,
    names: LakeFormationNames,
    database: Any,
    table: str,
    table_key: str,
    lf_tags: Sequence[Mapping[str, str]],
) -> None:
    """The table's ``aws_lakeformation_resource_lf_tags``: :func:`lf_tag_associations`.

    A tag must exist before it is associated. A key this module creates names its
    tag by reference, ``key = aws_lakeformation_lf_tag.<name>.key``, as the provider's
    own example does, so OpenTofu orders the association after the tag from the
    expression (OpenTofu recommends a reference over ``depends_on``). That is the
    ``aws_lakeformation_lf_tag`` of the contract's ``tagDefinitions``, which
    :func:`_emit_lf_account_settings` wrote before any exposure, and only when that
    resource's key is this key (one resource name can stand for ``a-b`` and
    ``a_b``). The reference evaluates to the same string, so a deployed association
    plans no change. A key the contract does not define is a tag owned outside the
    contract, already in the account: a reference to it would name a resource the
    module does not declare, and ``tofu validate`` refuses the whole module. It stays
    a plain string, which the renderer escapes.
    """
    owned = resources.get("aws_lakeformation_lf_tag") or {}
    lf_tag: List[Dict[str, Any]] = []
    for tag in lf_tags:
        name = _lf_tag_name(cid, tag["key"])
        if (owned.get(name) or {}).get("key") == tag["key"]:
            # ``name`` is ``safe_ident`` output, so the expression is emitter text.
            lf_tag.append({**tag, "key": tofu_ref(f"aws_lakeformation_lf_tag.{name}.key")})
        else:
            lf_tag.append(dict(tag))
    assoc: Dict[str, Any] = {
        "table": [
            {
                "database_name": tofu_ref(f"aws_glue_catalog_table.{table_key}.database_name"),
                "name": tofu_ref(f"aws_glue_catalog_table.{table_key}.name"),
            }
        ],
        "lf_tag": lf_tag,
    }
    resources.setdefault("aws_lakeformation_resource_lf_tags", {})[
        names.name("tags", database, table, earlier=f"tags_{table}")
    ] = assoc


def _emit_lf_filtered_grant(
    resources: Dict[str, Any],
    names: LakeFormationNames,
    database: Any,
    table: str,
    table_key: str,
    idx: int,
    principal: str,
    flt: RowFilter,
    cols: Any,
    excluded: Any,
) -> None:
    """Grant ``idx`` read through the contract's row filter: a data cells filter holding
    the predicate and the grant's excluded columns, and ``SELECT`` on the filter, never
    on the table."""
    if cols:
        raise UnsupportedBindingError(
            "lakeformation-grant-columns",
            f"governance.lakeFormation.grants[{idx}] lists columns, and the contract's "
            f"row filter {flt.name} filters its principal: a data cells filter takes "
            "excluded columns, not a column list.",
            ("Restrict its columns with policy.authz.columnRestrictions instead.",),
        )
    filter_key = names.name("rows", database, table, flt.name, earlier=f"rows_{table}_{flt.name}")
    columns_block: Dict[str, Any] = {
        # Always written, [] when nothing is excluded: hashicorp/aws reads an empty
        # set back for an omitted list, and `tofu apply` then fails "Provider produced
        # inconsistent result after apply ... excluded_column_names: was null, but now
        # cty.SetValEmpty(cty.String)" (seen on real AWS, 2026-11-16).
        "column_wildcard": [{"excluded_column_names": list(excluded or ())}]
    }
    resources.setdefault("aws_lakeformation_data_cells_filter", {})[filter_key] = {
        "table_data": [_lf_filter_table_data(table_key, flt.name, flt.where, columns_block)]
    }
    # SELECT only, as on a column-limited grant: on the filter, never the table.
    resources.setdefault("aws_lakeformation_permissions", {})[
        names.name(
            "filtered_grant",
            database,
            table,
            str(principal),
            flt.name,
            earlier=f"grant_{table}_{idx}",
        )
    ] = {
        "principal": principal,
        "permissions": ["SELECT"],
        "permissions_with_grant_option": [],
        "data_cells_filter": [
            {
                "database_name": tofu_ref(f"aws_glue_catalog_table.{table_key}.database_name"),
                "table_name": tofu_ref(f"aws_glue_catalog_table.{table_key}.name"),
                "table_catalog_id": tofu_ref("data.aws_caller_identity.fluid_lf_caller.account_id"),
                "name": flt.name,
            }
        ],
        "depends_on": [f"aws_lakeformation_data_cells_filter.{filter_key}"],
    }


def _emit_lf_masked_views(
    resources: Dict[str, Any],
    cid: str,
    names: LakeFormationNames,
    database: str,
    table: str,
    table_key: str,
    masked_views: Sequence["_LfMaskedView"],
) -> None:
    """Each masked view as a protected Glue Data Catalog view (``VIRTUAL_VIEW``, run as its
    definer), the definer's grants it is validated with, and its principal's grant."""
    db_ref = tofu_ref(f"aws_glue_catalog_table.{table_key}.database_name")
    tbl_ref = tofu_ref(f"aws_glue_catalog_table.{table_key}.name")
    for view in masked_views:
        # Lake Formation's prerequisites for a view: its definer holds SELECT with the
        # grant option on every table it reads and CREATE_TABLE on the view's database.
        definer_table = names.grant(
            resources,
            database,
            table,
            {
                "principal": view.definer,
                "permissions": ["SELECT"],
                "permissions_with_grant_option": ["SELECT"],
                "table": [{"database_name": db_ref, "name": tbl_ref}],
            },
            earlier=f"view_definer_{table}_{view.definer}",
        )
        definer_db = names.grant(
            resources,
            database,
            None,
            {
                "principal": view.definer,
                "permissions": ["CREATE_TABLE", "DESCRIBE"],
                "database": [{"name": db_ref}],
            },
            earlier=f"view_definer_db_{database}_{view.definer}",
        )
        view_key = safe_ident(f"{cid}_{database}_{view.name}")
        resources.setdefault("aws_glue_catalog_table", {})[view_key] = {
            "name": view.name,
            "database_name": db_ref,
            **_emulator_catalog_id(),
            "table_type": "VIRTUAL_VIEW",
            "view_definition": [
                {
                    "definer": view.definer,
                    "is_protected": True,
                    "representations": [
                        {
                            "dialect": "ATHENA",
                            "dialect_version": "3",
                            "validation_connection": view.validation_connection,
                            "view_original_text": view.sql,
                        }
                    ],
                }
            ],
            # Glue validates the view as its definer, so the definer's grants first.
            "depends_on": [definer_table, definer_db],
        }
        view_grant = {
            "principal": view.principal,
            "permissions": ["SELECT", "DESCRIBE"],
            "table": [
                {
                    "database_name": db_ref,
                    "name": tofu_ref(f"aws_glue_catalog_table.{view_key}.name"),
                }
            ],
        }
        names.grant(resources, database, view.name, view_grant, earlier=f"view_grant_{view.name}")


def _check_lf_grant_columns(
    binding: Mapping[str, Any],
    loc: Mapping[str, Any],
    fmt: str,
    schema: List[Mapping[str, Any]],
    exclusions: Optional[Mapping[int, Tuple[str, ...]]] = None,
) -> None:
    """Refuse a Lake Formation grant whose ``columns`` / ``excludedColumns`` name a
    column the table does not have, or exclude every column it has, or that sits
    beside another grant for the same principal (see
    :func:`_refuse_a_second_grant_beside_a_column_limit`).

    :func:`_emit_lakeformation` writes those names into ``table_with_columns`` on
    the Glue table that :func:`_emit_glue` creates from ``schema``, and ``tofu
    plan`` passes any name. A misspelt exclusion is the dangerous one: the grant
    becomes a column wildcard that still includes the column it meant to hide.
    Only a binding whose grants are emitted against a Glue table is checked.
    ``exclusions`` are the ones the column restrictions derive
    (:func:`lf_column_exclusions`): what the emitter writes, so what is checked.
    """
    gov = (binding.get("governance") or {}).get("lakeFormation") or {}
    if not gov or not _glue_cataloged(binding, fmt):
        return
    if not loc.get("database") or not loc.get("table"):
        return
    declared = [col.get("name") for col in schema or []]
    limited: List[int] = []
    for idx, grant in enumerate(gov.get("grants") or []):
        cols = list(grant.get("columns") or [])
        excluded = list((exclusions or {}).get(idx) or grant.get("excludedColumns") or [])
        unknown = [c for c in cols + excluded if c not in declared]
        if unknown:
            raise UnsupportedBindingError(
                "lakeformation-grant-columns",
                f"governance.lakeFormation.grants[{idx}] names the columns {unknown}, which "
                "the expose's contract.schema does not declare, so the Glue table has no "
                "such column. A misspelt excludedColumns entry would leave the real column "
                "readable.",
                ("Name columns of exposes[].contract.schema, or add the column to it.",),
            )
        if excluded and set(declared) <= set(excluded):
            raise UnsupportedBindingError(
                "lakeformation-grant-columns",
                f"governance.lakeFormation.grants[{idx}] excludes every column of the table, "
                "so it would grant no column to read.",
                (
                    "Remove the grant if the principal should read nothing.",
                    "Leave at least one column out of excludedColumns.",
                ),
            )
        if cols or excluded:
            limited.append(idx)
    _refuse_a_second_grant_beside_a_column_limit(gov.get("grants") or [], limited)


def _refuse_a_second_grant_beside_a_column_limit(
    grants: List[Mapping[str, Any]], limited: List[int]
) -> None:
    """Refuse a column-limited grant when another grant names the same principal.

    ``limited`` are the indexes of the grants that limit columns, however the
    limit was supplied. Every grant of one binding is on the same Glue table (a
    column limit needs ``location.table``), so a second grant for the principal is
    a second grant on that table, and none can be emitted:

    * Lake Formation refuses ``DESCRIBE`` on the table to a principal holding a
      partial ``SELECT`` ("You can't grant DESCRIBE to a user who has partial
      select on a table"), and ``ALTER``, ``DROP``, ``DELETE`` and ``INSERT`` too
      (*Lake Formation permissions reference*, ``SELECT``);
    * a table-level ``SELECT`` or ``ALL`` would read the columns the limit
      withholds;
    * hashicorp/aws reads a ``table_with_columns`` grant back through the
      principal's whole listing on the table (``filterTableWithColumnsPermissions``
      matches its ``Table`` entries), and ``permissions`` forces replacement, so
      a second column grant would not plan clean either.

    A grant with no principal or no permissions is skipped, as the emitter
    writes nothing for it. Principals are compared by
    :func:`~fluid_build.iac.principals.aws_principal_key`.
    """
    for idx in limited:
        principal = grants[idx].get("principal")
        if not principal or not grants[idx].get("permissions"):
            continue
        # By key: the same role in another spelling (its path, its case) is the same
        # principal to Lake Formation.
        key = aws_principal_key(principal)
        others = [
            other
            for other, grant in enumerate(grants)
            if other != idx
            and aws_principal_key(grant.get("principal")) == key
            and grant.get("permissions")
        ]
        if not others:
            continue
        first, second = sorted((idx, others[0]))
        raise UnsupportedBindingError(
            "lakeformation-grant-columns",
            f"governance.lakeFormation.grants[{first}] and grants[{second}] both grant "
            f"{principal} on this table, and grants[{idx}] limits its columns. Lake "
            "Formation will not grant DESCRIBE, ALTER, DROP, DELETE or INSERT on a table "
            "to a principal holding a column-limited SELECT on it, a table-level SELECT or "
            "ALL would read the withheld columns, and OpenTofu reads the two grants back "
            "as one, so the plan would never settle.",
            (
                "Merge them into one grant for the principal, with one column limit.",
                "Grant the other permissions to a principal that has no column limit.",
            ),
        )


#: The one permission a column-limited (``TableWithColumns``) Lake Formation
#: resource takes. AWS LF developer guide, *Lake Formation permissions
#: reference*: "Table with column filter — Permission: SELECT"; API reference,
#: ``TableWithColumnsResource``: "This object is only used when granting a SELECT
#: permission."
_LF_COLUMN_PERMISSION = "SELECT"

#: Asked for beside a column limit, and already held through the column-limited
#: SELECT, so it is not sent at all. Same page: "If a user has other Lake
#: Formation permissions on a ... table ..., DESCRIBE is implicitly granted", and
#: with a partial SELECT "the user is restricted to seeing just those columns";
#: "You can't grant DESCRIBE to a user who has partial select on a table", so it
#: cannot move to a separate table grant either.
_LF_HELD_THROUGH_COLUMN_SELECT = frozenset({"DESCRIBE"})


def _lf_column_grant_permissions(
    idx: int,
    principal: str,
    permissions: Iterable[str],
    grant_option: Iterable[str],
    *,
    excluding: bool,
) -> Tuple[List[str], List[str]]:
    """``(permissions, permissions_with_grant_option)`` for a column-limited grant.

    THE one place a ``table_with_columns`` grant's permissions are decided:
    whatever supplies the columns (``columns``, ``excludedColumns``, or a
    derivation from the contract's policy) goes through it. ``excluding`` is true
    when the limit is an exclusion list (a column wildcard with
    ``excluded_column_names``), false for an allow-list (``column_names``).

    Lake Formation takes only ``SELECT`` on a column-limited resource and answers
    anything else with ``InvalidInputException: Permissions modification is
    invalid`` at apply; ``tofu plan`` and moto accept it. So:

    * ``SELECT`` stays on the column resource;
    * ``DESCRIBE`` is not sent, and this is logged: Lake Formation implies it
      with the ``SELECT``, restricted to the granted columns, and refuses
      ``DESCRIBE`` on the table to a principal that holds a partial ``SELECT``;
    * any other permission is refused here: ``ALTER``, ``DROP``, ``DELETE`` and
      ``INSERT`` cannot be granted to a principal with a column-limited
      ``SELECT`` on the same table, and ``ALL`` would reach the columns the limit
      withholds;
    * a column limit with no ``SELECT`` is refused: it would limit nothing;
    * ``SELECT``'s grant option is kept beside an allow-list and refused beside
      an exclusion list. *Data filtering limitations*: "To grant SELECT with the
      grant option and column filtering, you must use an include list, not an
      exclude list." (The permissions reference says the grant option cannot go
      with column filtering at all, and the console page offers it for simple
      column-based access; the limitations page is the specific one. Not yet
      tried on a live account: see HONESTLY_TESTED.md.)
    * ``DESCRIBE``'s grant option is refused: no resource can carry it for this
      principal, and dropping it would take away a right the contract asked for.
    """
    asked = [str(p).upper() for p in permissions]
    regrant = [str(p).upper() for p in grant_option]
    where = f"governance.lakeFormation.grants[{idx}]"
    held = {_LF_COLUMN_PERMISSION} | _LF_HELD_THROUGH_COLUMN_SELECT
    table_level = sorted({p for p in asked + regrant if p not in held})
    if table_level:
        raise UnsupportedBindingError(
            "lakeformation-grant-columns",
            f"{where} limits columns and also asks for {table_level}. Lake Formation "
            "takes only SELECT on a column-limited grant, and will not grant "
            "ALTER, DROP, DELETE or INSERT on the table to a principal holding a "
            "column-limited SELECT on it (ALL would reach the withheld columns), so the "
            "apply would fail with 'Permissions modification is invalid'.",
            (
                "Keep only SELECT (and DESCRIBE, which it carries) on the column-limited grant.",
                "Grant the other permissions to a principal that has no column limit.",
            ),
        )
    if _LF_COLUMN_PERMISSION not in asked:
        raise UnsupportedBindingError(
            "lakeformation-grant-columns",
            f"{where} limits columns but does not grant SELECT. A column limit applies "
            "only to SELECT, and Lake Formation takes no column list for DESCRIBE.",
            (
                "Add SELECT to grant the listed columns.",
                "Remove columns and excludedColumns to grant DESCRIBE on the whole table.",
            ),
        )
    if "DESCRIBE" in regrant:
        raise UnsupportedBindingError(
            "lakeformation-grant-columns",
            f"{where} limits columns and puts DESCRIBE in permissionsWithGrantOption. Lake "
            "Formation takes only SELECT on a column-limited grant and will not grant "
            "DESCRIBE on the table to a principal holding a column-limited SELECT, so no "
            "grant can carry DESCRIBE's grant option for this principal.",
            (
                "Remove DESCRIBE from permissionsWithGrantOption.",
                "Grant DESCRIBE with the grant option to a principal that has no column limit.",
            ),
        )
    if _LF_COLUMN_PERMISSION in regrant and excluding:
        raise UnsupportedBindingError(
            "lakeformation-grant-columns",
            f"{where} grants SELECT with the grant option and excludes columns from it. "
            "Lake Formation takes the grant option on a column-limited SELECT only with "
            "an include list, not an exclude list, so the apply would fail.",
            (
                "Name the columns the principal may read in columns instead of excludedColumns.",
                "Remove SELECT from permissionsWithGrantOption.",
            ),
        )
    if any(p in _LF_HELD_THROUGH_COLUMN_SELECT for p in asked):
        LOG.info(
            "lf_column_grant_describe_not_sent %s principal=%s: Lake Formation takes only "
            "SELECT on a column-limited grant and implies DESCRIBE with it, restricted to "
            "the granted columns",
            where,
            principal,
        )
    kept_option = [_LF_COLUMN_PERMISSION] if _LF_COLUMN_PERMISSION in regrant else []
    return [_LF_COLUMN_PERMISSION], kept_option


# ---------------------------------------------------------------------------
# Retention and encryption at rest — emit
# ---------------------------------------------------------------------------
#
# What each exposure asks for is derived in ``aws_storage`` (shared with
# ``fluid verify``); this section turns it into resources, per bucket, because
# both S3 controls are per bucket:
#
#   * ``exposes[].lifecycle {retention, expire: true}`` → one rule per exposure,
#     filtered to its prefix, in the bucket's single
#     ``aws_s3_bucket_lifecycle_configuration``;
#   * ``binding.encryption.kms`` → the bucket's
#     ``aws_s3_bucket_server_side_encryption_configuration`` (SSE-KMS with an S3
#     Bucket Key), plus, for ``product``, an ``aws_kms_key`` and
#     ``aws_kms_alias`` and the key policy's ``aws_iam_policy_document``; for an
#     existing key, a ``data.aws_kms_key`` whose ARN S3 is given and whose
#     manager, state and spec the configuration's preconditions check.
#
# Both S3 resources are AUTHORITATIVE for the whole bucket ("S3 Buckets only
# support a single lifecycle configuration", terraform-provider-aws; the same
# holds for the default encryption), so they are written only for a bucket
# this product owns. On a shared pool they would replace the pool owner's and
# every other tenant's configuration, so nothing is written there: the pool
# owner holds the lifecycle rule and the default key, and ``fluid verify``
# checks them against the contract. The resource shapes follow
# cloudposse/terraform-aws-s3-bucket (``lifecycle.tf``) and
# terraform-aws-modules/terraform-aws-kms (the ``Default`` key-policy statement).
#
# On a bucket this product adopts (brownfield), both are imported with it
# (:meth:`AwsIacPlugin.discover_imports`), so the plan shows the operator's
# rules and default encryption being changed in place rather than a create
# that silently replaces them.


@dataclass
class _BucketStorage:
    """What one bucket this product owns carries, gathered over its exposures."""

    #: The contract's bucket value, exactly as :func:`_emit_s3` keys it.
    bucket: str
    bucket_key: str
    tags: Dict[str, str]
    rules: List[Retention] = field(default_factory=list)
    #: ``(prefix, retention days or None, label)`` of every AWS exposure landing here.
    landings: List[Tuple[str, Optional[int], str]] = field(default_factory=list)
    #: ``product``, an existing key's alias / ARN, or ``None`` (not declared).
    kms: Optional[str] = None
    kms_from: str = ""
    lakeformation: bool = False
    registers_location: bool = False
    bucket_policy: Optional[_LfBucketPolicy] = None

    @property
    def product_key(self) -> bool:
        return self.kms == aws_storage.KMS_PRODUCT

    @property
    def key_res(self) -> str:
        """Key of the ``aws_kms_key`` / ``aws_kms_alias`` for this bucket."""
        return safe_ident(f"{self.bucket_key}_kms")

    def add(
        self,
        label: str,
        loc: Mapping[str, Any],
        retention: Optional[Retention],
        encryption: Optional[aws_storage.Encryption],
    ) -> None:
        """Record one exposure landing in this bucket."""
        self.landings.append(
            (aws_storage.data_prefix(loc), retention.days if retention else None, label)
        )
        if retention is not None:
            self.rules.append(retention)
        if encryption is None:
            return
        if self.kms is not None and self.kms != encryption.kms:
            raise UnsupportedBindingError(
                "encryption-conflict",
                f"{self.kms_from} and {label} write into the bucket {self.bucket!r} but "
                f"declare different binding.encryption.kms values ({self.kms!r} and "
                f"{encryption.kms!r}); a bucket has one default encryption.",
                ("Declare the same kms on every expose that writes into the bucket.",),
            )
        self.kms, self.kms_from = encryption.kms, label


def _storage_by_bucket(
    contract: Mapping[str, Any], cid: str, *, log: bool = False
) -> Dict[str, _BucketStorage]:
    """Every bucket this product owns that an exposure asks retention or encryption of.

    THE one walk, shared by :meth:`AwsIacPlugin.emit` (the resources) and
    :meth:`AwsIacPlugin.emit_data` (the key policies), so the two halves agree
    on which keys exist. Buckets that no exposure asks anything of are left
    out, which is what keeps every existing contract's emit unchanged. ``log``
    is set by the emit only, so a shared bucket's notice is logged once.
    """
    packaging = resolve_packaging(contract)
    unmanaged = aws_maintained.unmanaged(contract).buckets
    owned: Dict[str, _BucketStorage] = {}
    policies: Optional[Dict[str, _LfBucketPolicy]] = None
    for index, exposure in enumerate(contract.get("exposes") or []):
        binding = exposure.get("binding") or {}
        if not is_cloud(binding, "aws"):
            continue
        retention = aws_storage.retention_for(exposure, index)
        encryption = aws_storage.encryption_for(binding)
        loc = binding.get("location") or {}
        bucket = loc.get("bucket")
        label = f"exposes[{_expose_id(exposure) or index}]"
        if not bucket:
            _require_bucket(label, retention, encryption)
            continue
        placement = _placement(packaging, exposure)
        if placement.bucket_referenced:
            _shared_bucket_storage(label, str(bucket), retention, encryption, log=log)
            continue
        if safe_ident(f"{cid}_{bucket}") in unmanaged:
            if log and (retention is not None or encryption is not None):
                LOG.warning(
                    "aws_maintained_bucket_settings_not_emitted bucket=%s expose=%s: forge "
                    "only maintains this table, so its bucket's lifecycle rules and default "
                    "encryption stay its team's; fluid verify checks them",
                    bucket,
                    label,
                )
                if encryption is not None and encryption.product_key:
                    LOG.warning(
                        "aws_maintained_bucket_settings_not_emitted bucket=%s expose=%s: the "
                        "product key forge made stays, and its policy no longer follows the "
                        "contract: a new grantee gets no decrypt and a removed one keeps it. "
                        "Change the key's policy by hand",
                        bucket,
                        label,
                    )
            continue
        state = owned.setdefault(
            str(bucket),
            _BucketStorage(
                bucket=str(bucket),
                bucket_key=safe_ident(f"{cid}_{bucket}"),
                tags=_tags_for({"managed_by": "fluid", **tags_for("aws", contract)}, placement),
            ),
        )
        state.add(label, loc, retention, encryption)
        gov = (binding.get("governance") or {}).get("lakeFormation") or {}
        state.lakeformation = state.lakeformation or bool(gov)
        state.registers_location = state.registers_location or bool(gov.get("registerLocation"))
        bucket_policy = _lf_bucket_policy(
            binding, loc, binding.get("format") or "parquet", cid, placement=placement
        )
        if bucket_policy is not None:
            # The bucket's one policy, over every exposure on it: the policy
            # :func:`_emit_lf_bucket_policy` writes, whose readers the key lets
            # decrypt.
            if policies is None:
                policies = _lf_bucket_policies(contract, cid)
            # None when every reader is a restricted one: nobody reads the objects from S3.
            state.bucket_policy = policies.get(bucket_policy.policy_key, state.bucket_policy)
    for state in owned.values():
        _check_retention_overlaps(state)
        _check_key_usable_by_lakeformation(state)
    return {bucket: s for bucket, s in owned.items() if s.rules or s.kms is not None}


def _require_bucket(
    label: str,
    retention: Optional[Retention],
    encryption: Optional[aws_storage.Encryption],
) -> None:
    """Retention and encryption apply to a bucket; a binding without one cannot have them."""
    if retention is None and encryption is None:
        return
    raise UnsupportedBindingError(
        "storage-requires-bucket",
        f"{label} asks for "
        + ("retention" if retention else "encryption at rest")
        + " but its binding names no location.bucket, so there is no bucket this product "
        "owns to apply it to.",
        ("Add binding.location.bucket.",),
    )


def _shared_bucket_storage(
    label: str,
    bucket: str,
    retention: Optional[Retention],
    encryption: Optional[aws_storage.Encryption],
    *,
    log: bool,
) -> None:
    """A shared (pool) bucket: nothing is written, and ``product`` cannot work."""
    if encryption is not None and encryption.product_key:
        raise PackagingError(
            "shared-bucket-encryption",
            f"{label} declares binding.encryption.kms: product on the shared (pool) bucket "
            f"{bucket!r}. A product key only takes effect as the bucket's default "
            "encryption, which is authoritative for the whole bucket and belongs to the "
            "pool's owner; it would re-key every other tenant's new objects. Name the "
            "pool's key (kms: alias/<name> or its ARN) so `fluid verify` checks the "
            "objects use it, or declare the bucket `isolated` if this product owns it.",
        )
    if not log:
        return
    if retention is not None:
        LOG.warning(
            "aws_shared_bucket_retention_not_emitted bucket=%s prefix=%s days=%d rule=%s: "
            "a lifecycle configuration is authoritative for the whole bucket, so the pool's "
            "owner must hold this rule; fluid verify checks it",
            bucket,
            retention.prefix,
            retention.days,
            retention.rule_id,
        )
    if encryption is not None:
        LOG.info(
            "aws_shared_bucket_encryption_not_emitted bucket=%s: the pool's default "
            "encryption is its owner's; fluid verify checks the objects use the declared key",
            bucket,
        )


def _check_retention_overlaps(state: _BucketStorage) -> None:
    """Refuse a rule that would expire another exposure's objects on another schedule.

    S3 applies every enabled rule whose filter matches, and the earliest
    expiration wins, so a rule on ``bronze/`` also expires what an exposure
    landing under ``bronze/orders/`` declared it keeps longer, or forever.
    Rule ids must also be unique within the configuration.
    """
    seen: Dict[str, str] = {}
    for rule in state.rules:
        if rule.rule_id in seen:
            raise UnsupportedBindingError(
                "retention-overlap",
                f"two exposes on the bucket {state.bucket!r} would both write the lifecycle "
                f"rule {rule.rule_id!r}; expose ids must be unique.",
                ("Give every expose a distinct exposeId.",),
            )
        seen[rule.rule_id] = rule.prefix
        for prefix, days, label in state.landings:
            if prefix.startswith(rule.prefix) and days != rule.days:
                kept = f"{days} day(s)" if days is not None else "no retention period"
                raise UnsupportedBindingError(
                    "retention-overlap",
                    f"{label} lands under {prefix!r}, inside the prefix {rule.prefix!r} that the "
                    f"lifecycle rule {rule.rule_id} expires after {rule.days} day(s), but "
                    f"{label} declares {kept} with expire; S3 would expire its objects on "
                    "the other expose's schedule.",
                    (
                        "Give the two exposes prefixes that do not contain each other.",
                        "Or declare the same lifecycle.retention and expire on both.",
                    ),
                )


def _check_key_usable_by_lakeformation(state: _BucketStorage) -> None:
    """An AWS managed key cannot be used by the service-linked role forge-cli registers with.

    The early refusal, by name, before any plan. It cannot see the AWS managed
    key named by its key ARN; the plan-time precondition on
    ``data.aws_kms_key``'s ``key_manager`` does
    (:func:`_existing_key_preconditions`).
    """
    if state.kms is None or state.product_key or not state.registers_location:
        return
    name = state.kms.split(":", 5)[5] if state.kms.startswith("arn:") else state.kms
    if name in aws_storage.AWS_MANAGED_S3_ALIASES:
        raise UnsupportedBindingError(
            "encryption-aws-managed-key",
            f"{state.kms_from} encrypts the bucket {state.bucket!r} with the AWS managed key "
            f"{state.kms!r} and registers the location with Lake Formation, which forge-cli "
            "does with the service-linked role. Lake Formation cannot use that role on a "
            "location encrypted with an AWS managed key (LF developer guide, Registering an "
            "encrypted Amazon S3 location).",
            (
                "Use kms: product, or a customer managed key whose policy lets "
                "AWSServiceRoleForLakeFormationDataAccess use it.",
            ),
        )


def _emit_storage_policies(
    resources: Dict[str, Any], contract: Mapping[str, Any], cid: str
) -> None:
    """Emit the lifecycle rules and default encryption of every owned bucket that asks."""
    for state in _storage_by_bucket(contract, cid, log=True).values():
        bucket_ref = _s3_bucket_ref(state.bucket_key, referenced=False)
        if state.rules:
            _emit_bucket_lifecycle(resources, state, bucket_ref)
        if state.kms is not None:
            _emit_bucket_encryption(resources, state, bucket_ref, cid)


def _lifecycle_rule(rule_id: str, prefix: str, days: int) -> Dict[str, Any]:
    return {
        "id": rule_id,
        "status": "Enabled",
        # Always a filter: with neither ``filter`` nor ``prefix`` the provider
        # defaults the rule to the whole bucket.
        "filter": [{"prefix": prefix}],
        "expiration": [{"days": days}],
        "noncurrent_version_expiration": [{"noncurrent_days": aws_storage.NONCURRENT_VERSION_DAYS}],
        "abort_incomplete_multipart_upload": [
            {"days_after_initiation": min(days, aws_storage.ABORT_INCOMPLETE_UPLOAD_DAYS)}
        ],
    }


def _emit_bucket_lifecycle(
    resources: Dict[str, Any], state: _BucketStorage, bucket_ref: TofuExpr
) -> None:
    """One ``aws_s3_bucket_lifecycle_configuration`` per owned bucket, one rule per exposure.

    Plus a rule for ``fluid verify``'s own Athena results prefix under the
    bucket (``aws_storage.VERIFY_RESULTS_PREFIX``): the configuration replaces
    any rule an operator put there, and those result files are counts over this
    product's data, so they are kept no longer than the shortest period
    declared on the bucket.
    """
    rules = [_lifecycle_rule(r.rule_id, r.prefix, r.days) for r in state.rules]
    rules.append(
        _lifecycle_rule(
            "fluid-verify-athena-results",
            aws_storage.VERIFY_RESULTS_PREFIX,
            min(r.days for r in state.rules),
        )
    )
    resources.setdefault("aws_s3_bucket_lifecycle_configuration", {})[state.bucket_key] = {
        "bucket": bucket_ref,
        "rule": rules,
    }


def _emit_bucket_encryption(
    resources: Dict[str, Any], state: _BucketStorage, bucket_ref: TofuExpr, cid: str
) -> None:
    """The bucket's default SSE-KMS, and the product key when ``kms`` is ``product``."""
    kms_key: Any
    if state.product_key:
        key_res = state.key_res
        resources.setdefault("aws_kms_key", {})[key_res] = {
            # Contract-derived text stays a plain string; the renderer escapes it.
            "description": f"FLUID data product {cid}: objects in s3://{state.bucket}",
            "enable_key_rotation": True,
            # ``tofu destroy`` schedules the deletion; 7 is KMS's minimum.
            "deletion_window_in_days": aws_storage.KEY_DELETION_WINDOW_DAYS,
            "policy": tofu_ref(f"data.aws_iam_policy_document.{key_res}_policy.json"),
            "tags": state.tags,
        }
        resources.setdefault("aws_kms_alias", {})[key_res] = {
            "name": aws_storage.product_key_alias(cid, state.bucket),
            "target_key_id": tofu_ref(f"aws_kms_key.{key_res}.key_id"),
        }
        kms_key = tofu_ref(f"aws_kms_key.{key_res}.arn")
    else:
        # An existing key named by the contract, looked up at plan time
        # (:func:`_emit_existing_key_data`) and handed to S3 by its key ARN:
        # AWS recommends the full ARN, because S3 resolves an alias or a bare
        # key id in the account of whoever writes the object, which for a
        # writer in another account is not the key the contract named.
        kms_key = tofu_ref(f"data.aws_kms_key.{state.key_res}.arn")
    sse: Dict[str, Any] = {
        "bucket": bucket_ref,
        "rule": [
            {
                "apply_server_side_encryption_by_default": [
                    {"sse_algorithm": "aws:kms", "kms_master_key_id": kms_key}
                ],
                # An S3 Bucket Key: S3 asks KMS for a bucket-level data key
                # instead of one per object, which cuts KMS requests.
                "bucket_key_enabled": True,
            }
        ],
    }
    if not state.product_key:
        sse["lifecycle"] = {"precondition": _existing_key_preconditions(state)}
    resources.setdefault("aws_s3_bucket_server_side_encryption_configuration", {})[
        state.bucket_key
    ] = sse


def _existing_key_preconditions(state: _BucketStorage) -> List[Dict[str, Any]]:
    """What the named key must be for S3, and Lake Formation, to use it; checked at plan.

    The name check in :func:`_check_key_usable_by_lakeformation` refuses
    ``alias/aws/s3`` early, but a name is not the key: the AWS managed key
    named by its key ARN passes it. ``data.aws_kms_key`` reads what the key
    is, so the plan fails, before anything is written, when:

    * the location is registered with Lake Formation and the key is AWS
      managed (``key_manager``): Lake Formation cannot use its service-linked
      role on such a location (LF developer guide, *Registering an encrypted
      Amazon S3 location*);
    * the key is not ``Enabled``: S3 refuses every write and read under a key
      that is disabled or pending deletion;
    * the key is not a symmetric encryption key: S3 default encryption takes
      only ``SYMMETRIC_DEFAULT`` keys.

    The key named in the messages is contract text, validated by
    ``aws_storage.encryption_for``, and stays a plain string the renderer
    escapes; only the conditions, built here, are interpolated.
    """
    key = f"data.aws_kms_key.{state.key_res}"
    named = f"The KMS key {state.kms} ({state.kms_from}, bucket {state.bucket})"
    checks: List[Tuple[str, str]] = []
    if state.registers_location:
        checks.append(
            (
                f'{key}.key_manager == "CUSTOMER"',
                f"{named} is an AWS managed key, and the location is registered with Lake "
                "Formation, which cannot use its service-linked role on a location encrypted "
                "with an AWS managed key. Use kms: product, or a customer managed key whose "
                "policy lets AWSServiceRoleForLakeFormationDataAccess use it.",
            )
        )
    checks.append(
        (
            f'{key}.key_state == "Enabled"',
            f"{named} is not Enabled: S3 can neither write nor read objects under a key that "
            "is disabled or pending deletion. Enable it (kms:EnableKey), or cancel its "
            "scheduled deletion (kms:CancelKeyDeletion) and then enable it.",
        )
    )
    checks.append(
        (
            f'{key}.customer_master_key_spec == "SYMMETRIC_DEFAULT"',
            f"{named} is not a symmetric encryption key (SYMMETRIC_DEFAULT), the only kind "
            "S3 default encryption accepts. Name a symmetric encryption key, or use "
            "kms: product.",
        )
    )
    return [{"condition": tofu_ref(cond), "error_message": message} for cond, message in checks]


#: The Lake Formation service-linked role, the role forge-cli registers
#: locations with (``use_service_linked_role`` on ``aws_lakeformation_resource``).
_LF_SERVICE_LINKED_ROLE = (
    "role/aws-service-role/lakeformation.amazonaws.com/AWSServiceRoleForLakeFormationDataAccess"
)

#: What that role needs on a customer managed key: the "Allow use of the key"
#: actions in the LF developer guide (*Registering an encrypted Amazon S3
#: location*).
_LF_KEY_ACTIONS = [
    "kms:Encrypt",
    "kms:Decrypt",
    "kms:ReEncrypt*",
    "kms:GenerateDataKey*",
    "kms:DescribeKey",
]


def _emit_product_key_policy_data(data: Dict[str, Any], storage: Mapping[str, Any]) -> None:
    """The ``aws_iam_policy_document`` of each product key.

    * ``EnableIamPolicies``: the KMS default key policy, ``kms:*`` for the
      account root, which hands the decision to the account's IAM policies
      (the writer and anyone else the account authorises).
    * ``AllowLakeFormationDataAccess``, when the bucket carries
      ``governance.lakeFormation``: the actions the LF guide lists for the
      service-linked role. Lake Formation assumes that role and vends its
      scoped-down credentials to Athena, so "you don't have to grant
      permissions on the KMS key to principals accessing underlying data ...
      with integrated services such as Amazon Athena" (LF guide, *Registering
      an encrypted Amazon S3 location across AWS accounts*). The role is
      matched by ``aws:PrincipalArn`` under ``Principal: *`` rather than
      named as the principal, because KMS refuses a key policy whose principal
      does not exist yet, and the role only exists once Lake Formation has
      registered a location with it (the pattern the IAM Identity Center guide
      uses for roles that are re-created). ``aws:PrincipalArn`` is the role's
      ARN, path included, for every session of the role.
    * the bucket policy's readers, when there is one: a grantee that
      :func:`_lf_bucket_policy` lets read the objects straight from S3 cannot
      decrypt them without the key, and one in another account can only be
      allowed by this policy. ``kms:Decrypt`` only, and only through S3. The
      same grantee filter as the bucket policy, evaluated at plan time.

    Account-derived text is interpolated; contract-derived text (grantee ARNs)
    stays a plain string the renderer escapes.
    """
    account = tofu_ref("data.aws_caller_identity.fluid_lf_caller.account_id")
    for state in storage.values():
        if not state.product_key:
            continue
        statements: List[Dict[str, Any]] = [
            {
                "sid": "EnableIamPolicies",
                "effect": "Allow",
                "principals": [
                    {"type": "AWS", "identifiers": [TofuExpr(f"arn:aws:iam::{account}:root")]}
                ],
                "actions": ["kms:*"],
                "resources": ["*"],
            }
        ]
        if state.lakeformation:
            statements.append(
                {
                    "sid": "AllowLakeFormationDataAccess",
                    "effect": "Allow",
                    "principals": [{"type": "AWS", "identifiers": ["*"]}],
                    "actions": list(_LF_KEY_ACTIONS),
                    "resources": ["*"],
                    "condition": [
                        {
                            "test": "ArnEquals",
                            "variable": "aws:PrincipalArn",
                            "values": [
                                TofuExpr(f"arn:aws:iam::{account}:{_LF_SERVICE_LINKED_ROLE}")
                            ],
                        }
                    ],
                }
            )
        document: Dict[str, Any] = {"statement": statements}
        if state.bucket_policy is not None:
            _add_bucket_policy_readers(document, state.bucket_policy)
        data.setdefault("aws_iam_policy_document", {})[f"{state.key_res}_policy"] = document


def _emit_existing_key_data(data: Dict[str, Any], storage: Mapping[str, Any]) -> None:
    """A ``data.aws_kms_key`` for each existing key a bucket's default encryption names.

    Read at plan time with ``kms:DescribeKey``, which the applying principal
    therefore needs on that key. Its ``arn`` is what S3 is given
    (:func:`_emit_bucket_encryption`) and its ``key_manager``, ``key_state``
    and ``customer_master_key_spec`` are what the preconditions check
    (:func:`_existing_key_preconditions`). ``key_id`` is contract text, a plain
    string the renderer escapes.
    """
    for state in storage.values():
        if state.kms is None or state.product_key:
            continue
        data.setdefault("aws_kms_key", {})[state.key_res] = {"key_id": state.kms}


def _add_bucket_policy_readers(document: Dict[str, Any], bp: _LfBucketPolicy) -> None:
    """Let the bucket policy's readers decrypt, through S3 only.

    ``all-grantees`` names every grantee in a static statement; the default
    ``cross-account`` iterates over the same plan-time map of other-account
    grantees the bucket policy's own ``dynamic`` statements use.
    """
    reader: Dict[str, Any] = {
        "effect": "Allow",
        "actions": ["kms:Decrypt"],
        "resources": ["*"],
        "condition": {
            "test": "StringLike",
            "variable": "kms:ViaService",
            "values": ["s3.*.amazonaws.com"],
        },
    }
    if bp.mode == _LF_BUCKET_POLICY_ALL_GRANTEES:
        document["statement"].append(
            {
                "sid": "AllowBucketPolicyReaders",
                "principals": [{"type": "AWS", "identifiers": list(bp.principals)}],
                **reader,
            }
        )
        return
    document["dynamic"] = {
        "statement": [
            {
                "for_each": tofu_ref(_lf_other_account_grantees(bp)),
                "content": {
                    "sid": TofuExpr("FluidLfKmsRead" + tofu_ref("statement.key")),
                    "principals": {"type": "AWS", "identifiers": [tofu_ref("statement.value")]},
                    **reader,
                },
            }
        ]
    }
