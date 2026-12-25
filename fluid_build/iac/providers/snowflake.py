# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Snowflake IaC plugin — FLUID contract → database / schema / table ``.tf.json``.

Translates Snowflake-bound exposures into ``snowflakedb/snowflake``
resources. A pure function of the contract; no credentials, no network.

**Packaging modes (RFC-packaging-modes.md file 5).** ``resolve_packaging``
decides, per container kind, whether this contract owns a container or
merely writes into a platform-owned pool:

* ``LEGACY`` (no ``packaging`` block): the emit of a contract that owns every container.
* ``OWNED``  — the container is a managed resource (same shape as LEGACY),
  plus, for ``warehouse``, a dedicated ``snowflake_warehouse``.
* ``REFERENCED`` — **no resource, and no data source either**. Snowflake's
  data sources are thin (they list, they don't address a single object by
  name), so v1 addresses a pooled database / schema by its **literal name**.
  This is load-bearing: dropping the ``snowflake_database`` resource while
  leaving the schema and table bodies pointing at
  ``${snowflake_database.<res>.name}`` would fail ``tofu validate`` with
  "Reference to undeclared resource" — so :func:`_emit_snowflake` rewrites
  *every* consumer of a referenced container in the same branch that drops
  it. A missing pool then surfaces as a raw provider error at ``tofu plan``;
  the friendlier pre-flight probe is ``fluid verify``'s job (RFC file 9).
"""

from __future__ import annotations

import atexit
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from functools import cached_property
from types import MappingProxyType
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from ...observability.secret_redactor import collect_secret_values
from ...providers._iceberg_catalog import (
    FAMILY_GLUE,
    STORAGE_PROVIDERS,
    binding_catalog_kind,
    catalog_kind_info,
    iceberg_external_volume_name,
)
from ...providers._sql_safety import validate_ident
from ...util.masked_values import contract_secrets, mask_record_text
from .. import column_types
from ..base import UnsupportedBindingError
from ..contract_record import contract_record_yaml
from ..importer import ImportBlock
from ..naming import safe_ident, tofu_ref
from ..packaging import ContainerDecision, PackagingResolution, resolve_packaging
from ..provider_match import is_cloud
from ..published_texts import published_texts, refuse_labels
from ..versions import required_providers
from . import (
    snowflake_adoption,
    snowflake_apply_hints,
    snowflake_columns,
    snowflake_governance,
    snowflake_identifiers,
    snowflake_lifecycle,
    snowflake_ownership,
    snowflake_quality,
    snowflake_retention,
    snowflake_semantics,
    snowflake_tags,
    snowflake_tasks,
    snowflake_view_reads,
)
from .snowflake_bindings import snowflake_column_name
from .snowflake_platform import (
    SNOWFLAKE_CATALOG,
    dbt_base_location,
    iceberg_outcome,
    iceberg_storage,
    is_snowflake_cataloged,
    is_snowflake_iceberg,
    replacement_notices,
    replacement_refusal,
)

_logger = logging.getLogger(__name__)


def _emit_warning(message: str, *args: Any) -> None:
    """Log a warning of :meth:`SnowflakeIacPlugin.emit`, unless the module is being emitted only
    to read its addresses (``snowflake_adoption.reading_addresses``), which would repeat it once
    for each read."""
    if not snowflake_adoption.is_reading_addresses():
        _logger.warning(message, *args)


def _marker_comment(contract: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The ``comment`` of a database or a schema the module creates: the line that says whose it
    is (:mod:`snowflake_ownership`), so a later run that finds it without state can tell it from
    another product's. It is written when the object is created and never changed after: a
    database or a schema that exists keeps its comment, and its owner may be another role, which
    could not set it. ``{}`` for a contract with no id that line can hold."""
    line = snowflake_ownership.marker_line((contract or {}).get("id"))
    if not line:
        return {}
    return {"comment": line, "lifecycle": {"ignore_changes": ["comment"]}}


_EMPTY_PROVIDER_CONFIG: List[str] = []


def _empty_provider_config() -> str:
    """An empty, owner-only Snowflake provider config file for this process.

    Owner-only, as the provider expects of its config file; empty, so no
    profile of the operator's reaches the run. Removed at exit.
    """
    if not _EMPTY_PROVIDER_CONFIG:
        directory = tempfile.mkdtemp(prefix="fluid-snowflake-")
        atexit.register(shutil.rmtree, directory, True)
        path = os.path.join(directory, "config")
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        _EMPTY_PROVIDER_CONFIG.append(path)
    return _EMPTY_PROVIDER_CONFIG[0]


# Keys a binding location may carry an explicit view body under. The
# ``bindingLocation`` schema has ``additionalProperties: false`` and declares
# none of them today, so in practice an ``exposes[]`` view has no body and is
# reference-only — but an overlay/extension that adds one must not silently
# fall back to a self-referential ``SELECT * FROM <itself>``.
_VIEW_BODY_KEYS = ("query", "statement", "sql", "viewDefinition")

#: Snowflake's decimal spellings, all NUMBER, which this emitter writes as NUMBER.
_SF_DECIMALS = frozenset({"NUMBER", "DECIMAL", "NUMERIC"})


def _sf_type(raw: Any) -> str:
    """FLUID column type to Snowflake SQL type, through the type table the dbt engine
    reads too (:mod:`fluid_build.util.type_table`).

    The Databricks emitter types its columns the same way, so a dbt model and the
    table ``fluid apply`` creates agree (``tests/iac/test_iac_type_table_drift.py``
    holds the two together). Spelled as this emitter always wrote its types: upper
    case, and a decimal as NUMBER, NUMBER(38,0) when it declares no precision.
    """
    from ...util import type_table

    resolved = type_table.sql_type(str(raw or "string"), "snowflake")
    base, args = type_table.split_parameterized(resolved)
    base = base.upper()
    if base in _SF_DECIMALS:
        return f"NUMBER({args})" if args else "NUMBER(38,0)"
    return f"{base}({args})" if args else base


#: The fix for a type Snowflake has no column type for and no hint is known for.
_SF_UNMAPPED_FIX = (
    "Declare a FLUID type with the same meaning (string, integer, float, decimal(p,s), "
    "boolean, date, timestamp) instead."
)


def _sf_outcome(raw: Any) -> column_types.TypeOutcome:
    """What ``raw`` becomes in a Snowflake table: refused when it declares arguments its
    Snowflake type cannot take (``decimal(40,20)``, ``decimal(1;x)``, ``varchar(0)``,
    ``time(12)``: :func:`~fluid_build.util.type_table.argument_problem`), which would
    otherwise go into the table's DDL or be dropped from it, and when the type table does
    not map it (``bit``, ``interval``), which would otherwise be a VARCHAR; otherwise exactly
    :func:`_sf_type`."""
    from ...util import type_table

    declared = str(raw or "string")
    problem = type_table.argument_problem(declared, "snowflake")
    if problem is not None:
        return column_types.refused(*problem)
    if not type_table.known_type(declared, "snowflake"):
        hint = type_table.unmapped_hint(declared, "snowflake")
        return column_types.refused(
            "which Snowflake has no column type for",
            f"Declare {hint}." if hint else _SF_UNMAPPED_FIX,
        )
    return column_types.exact(_sf_type(raw))


def _sf_column_type_findings(
    expose: str, schema: Iterable[Any], iceberg: bool = False
) -> Tuple[Optional[UnsupportedBindingError], List[str]]:
    """``(refusal, warnings)`` for the columns of a Snowflake table, or of a Snowflake Iceberg
    table when ``iceberg`` (:func:`snowflake_platform.iceberg_outcome`)."""
    if iceberg:
        return column_types.column_type_findings(
            expose,
            schema,
            lambda raw: iceberg_outcome(_sf_outcome(raw)),
            "a Snowflake Iceberg table",
        )
    return column_types.column_type_findings(expose, schema, _sf_outcome, "Snowflake")


def _sf_table_binding(binding: Mapping[str, Any]) -> bool:
    """Whether :func:`_emit_snowflake` writes a table, with typed columns, for the
    binding: a database, a schema and a table, and not a ``snowflake_view``."""
    loc = binding.get("location") or {}
    if not isinstance(loc, Mapping) or binding.get("format") == "snowflake_view":
        return False
    return bool(loc.get("database") and loc.get("schema") and (loc.get("table") or loc.get("view")))


def snowflake_tables(
    contract: Mapping[str, Any],
) -> Iterator[Tuple[str, List[Any], Mapping[str, Any]]]:
    """``(expose id, columns, binding)`` for each Snowflake table :func:`_emit_snowflake` writes
    typed columns for: the tables :func:`validate_snowflake_column_types` judges."""
    for exposure in column_types.exposes_of(contract):
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
            continue
        if _sf_table_binding(binding):
            yield _expose_id(exposure) or "?", column_types.schema_of(exposure), binding


def validate_snowflake_column_types(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """``(errors, warnings)`` for what the emitter refuses for Snowflake bindings: the
    column types of its tables and the shape of each binding (``snowflake_bindings``). The
    warnings name each column the module writes, other than as declared: of an Iceberg
    table in Snowflake's own catalog, a declared length or a scale above 6 it does not
    keep; a plain table's lossy columns are passed through the same way. Also the
    ``orchestration.tasks`` entries the Snowflake planner cannot turn into one task as
    written (``snowflake_tasks``). ``fluid
    validate`` runs this, so ``generate iac`` finds nothing new."""
    from . import snowflake_account
    from .snowflake_bindings import binding_shape_findings

    errors: List[str] = []
    lossy: List[str] = []
    for expose, schema, binding in snowflake_tables(contract):
        # Judged by its own binding, as the emitter judges it.
        iceberg = is_snowflake_cataloged(binding)
        refusal, warned = _sf_column_type_findings(expose, schema, iceberg=iceberg)
        lossy.extend(warned)
        if refusal is not None:
            errors.append(f"{refusal} {' '.join(refusal.remediation)}".strip())
    refusals, warnings = binding_shape_findings(contract)
    # The orchestration.tasks entries the Snowflake planner would read two ways or could not
    # schedule (``snowflake_tasks.py``), refused by the emitter too.
    refusals.extend(snowflake_tasks.task_findings(contract))
    # The account a binding names: Snowflake's identifier rules (``snowflake_account.py``).
    refusals.extend(snowflake_account.account_findings(contract))
    for refusal in refusals + snowflake_identifiers.identifier_findings(contract):
        errors.append(f"{refusal} {' '.join(refusal.remediation)}".strip())
    # What a semantic view refuses (``snowflake_semantics``); what it does not carry is
    # descriptive only, and the plan names it.
    semantic_errors, _none = snowflake_semantics.validate_findings(contract)
    errors.extend(semantic_errors)
    return errors, lossy + warnings


@dataclass(frozen=True)
class _Placement:
    """One exposure's resolved container ownership (see the module docstring).

    ``database_referenced`` / ``schema_referenced`` drive the literal-inlining
    branch; ``warehouse_owned`` is true only for an explicit ``isolated``
    warehouse (never under LEGACY, which emits no warehouse at all).
    """

    database_referenced: bool
    schema_referenced: bool
    warehouse_owned: bool
    pool: Optional[str]


#: Every container LEGACY — today's emit path, selected when no contract
#: declares a ``packaging`` block.
_LEGACY_PLACEMENT = _Placement(
    database_referenced=False,
    schema_referenced=False,
    warehouse_owned=False,
    pool=None,
)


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
        database_referenced=(
            resolution.decision_for("database", expose_id) is ContainerDecision.REFERENCED
        ),
        schema_referenced=(
            resolution.decision_for("schema", expose_id) is ContainerDecision.REFERENCED
        ),
        warehouse_owned=(
            resolution.decision_for("warehouse", expose_id) is ContainerDecision.OWNED
        ),
        pool=(pool_exposure.pool if pool_exposure is not None else resolution.pool),
    )


def _literal_ident(name: Any) -> str:
    """The literal identifier for a REFERENCED (platform-owned) container.

    Emitted verbatim in place of a ``${snowflake_*.<res>.name}`` reference.
    Routed through the repo's central :func:`validate_ident` — the same guard
    every SQL DDL boundary uses — so a pool name that is not a plain Snowflake
    identifier fails loudly at emit time instead of reaching the provider.

    **Deliberately verbatim, not upper-cased.** The owned path configures
    ``snowflake_database`` with ``name: <location.database>``, so the
    reference it replaces resolved to exactly this string. Upper-casing here
    would make the ``shared`` form of a contract address a *different*
    database than the ``isolated`` form of the same contract — and a
    quoted-lowercase pool would become unaddressable from the contract at
    all. Verbatim keeps the failure mode loud, symmetric, and fixable by
    typing the pool's real name.
    """
    return validate_ident(str(name))


@dataclass(frozen=True)
class _Emitted:
    """Where :func:`_emit_snowflake` put an expose's relation."""

    kind: str  # "snowflake_table", "snowflake_iceberg_table" or "snowflake_view"
    key: str  # its resource name
    database: Any  # a reference to the database, or its literal name
    schema: Any  # a reference to the schema, or its literal name
    placement: _Placement
    name: str
    #: The database and schema resources the module creates; ``None`` for a referenced one.
    db_key: Optional[str]
    sc_key: Optional[str]


#: What the contract's access declarations (``accessPolicy.grants``, ``policy.authz.readers``
#: and ``writers``) grant, by the object it is on: ``("RELATION", db, schema, name)``,
#: ``("DATABASE", db)`` or ``("SCHEMA", db, schema)``, to the expose that first declares it and
#: the privileges each role holds there.
_Declared = Dict[Tuple[str, ...], Tuple[str, Dict[str, set]]]


def _relation_identity(loc: Any) -> Optional[str]:
    """What names the relation an expose writes (its database, schema and table or view), or
    ``None`` when it writes none. Two exposes with one identity share one resource."""
    if not isinstance(loc, Mapping):
        return None
    database, schema = loc.get("database"), loc.get("schema")
    name = loc.get("table") or loc.get("view")
    if not (database and schema and name):
        return None
    return safe_ident(f"{database}_{schema}_{name}")


def validate_snowflake_governance(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """``(errors, warnings)`` for the governance of the contract's Snowflake exposes: every
    refusal :func:`_emit_governance` raises. ``fluid validate`` runs this, so ``generate iac``
    finds nothing new."""
    tables: Dict[int, Tuple[str, List[Tuple[str, str]]]] = {}
    relations: Dict[int, str] = {}
    unplaced: List[int] = []
    unprovisioned: List[int] = []
    for index, exposure in enumerate(column_types.exposes_of(contract)):
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
            continue
        placed, provisioned = _placed_and_provisioned(binding)
        if not placed:
            unplaced.append(index)
        elif not provisioned:
            unprovisioned.append(index)
        identity = _relation_identity(binding.get("location"))
        if identity is not None:
            relations[index] = identity
        if not _sf_table_binding(binding) or str(binding.get("format") or "").lower() in (
            _ICEBERG_FORMATS
        ):
            continue
        loc = binding.get("location") or {}
        tables[index] = (
            str(loc.get("table") or loc.get("view") or ""),
            [
                (str(col.get("name")), _sf_type(col.get("type")))
                for col in column_types.schema_of(exposure)
                if isinstance(col, Mapping) and col.get("name")
            ],
        )
    return snowflake_governance.validate_snowflake_governance(
        contract, tables, relations, unplaced=unplaced, unprovisioned=unprovisioned
    )


def _placed_and_provisioned(binding: Mapping[str, Any]) -> Tuple[bool, bool]:
    """Whether the binding names its object in full (database, schema and table or view, as the
    binding-shape check reads them; it refuses the binding otherwise), and whether ``fluid
    apply`` then creates it: a view with no body is its build's (:func:`_emit_snowflake`)."""
    loc = binding.get("location")
    if not isinstance(loc, Mapping):
        return False, False

    def named(key: str) -> bool:
        value = loc.get(key)
        return bool(value.strip()) if isinstance(value, str) else value not in (None, [], {}, ())

    placed = named("database") and named("schema") and (named("table") or named("view"))
    # The emitter writes a relation only for a database and a schema it can name.
    creates = bool(loc.get("database")) and bool(loc.get("schema"))
    if binding.get("format") == "snowflake_view":
        return placed, creates and _expose_view_statement(loc) is not None
    return placed, creates


#: The removals that hold no data, one entry per module (``retired_definitions``): the data
#: metric function steps a table created again replaces (``snowflake_quality``), the
#: semantic views and their definition digests a changed definition replaces
#: (``snowflake_semantics``), and a storage lifecycle policy and its attachment, whose removal
#: stops deleting rows (``snowflake_lifecycle``). The plugin's ``retired_definitions_label`` names
#: the kinds present.
_RETIRED_DEFINITIONS: Tuple[Callable[[List[Tuple[str, str]]], List[str]], ...] = (
    snowflake_quality.quality_definitions,
    snowflake_semantics.semantic_view_definitions,
    snowflake_lifecycle.expiry_definitions,
)

#: What each entry of :data:`_RETIRED_DEFINITIONS` spares, in the gate's line.
_RETIRED_LABELS = (
    "data metric function steps that a rebuilt table replaces",
    "semantic views and their definitions, which the contract creates again",
    "storage lifecycle policies (removing one deletes no row)",
)

#: What reads a table's columns, and the planned actions with which it reads them anew
#: (:meth:`SnowflakeIacPlugin.plan_unbuilt_columns`).
_COLUMN_READERS: Mapping[str, FrozenSet[str]] = {
    "snowflake_semantic_view": frozenset({"create"}),
    "snowflake_execute": frozenset({"create"}),
    snowflake_lifecycle.ATTACHMENT_TYPE: frozenset({"create", "update"}),
}

#: The notice functions of :meth:`SnowflakeIacPlugin.refreshed_notices`, one per module, each
#: ``(contract, read_prior) -> lines``: a table that keeps more than a day of Time Travel and that
#: is transient (``snowflake_retention``). A module that adds notes adds its function here.
_REFRESHED_NOTICES = (snowflake_retention.transient_notices,)

#: The entries of :meth:`SnowflakeIacPlugin.apply_failure_hints`, one per module, each
#: ``(diagnostic) -> hint or None`` for one diagnostic of a failed ``tofu apply``
#: (``snowflake_apply_hints``): an object of a type forge does not adopt that already exists, a
#: Time Travel retention Snowflake refused, an object the applying role cannot see, a data
#: metric function step that failed (``snowflake_quality``), and a storage lifecycle policy or its
#: attachment that Snowflake refused (``snowflake_lifecycle``). Each matches only its own
#: resource types and errors. A module that adds a hint adds its entry here.
_APPLY_FAILURE_HINTS: Tuple[snowflake_apply_hints.Entry, ...] = (
    snowflake_apply_hints.brownfield_hint,
    snowflake_retention.failure_hint,
    snowflake_retention.ownership_hint,
    snowflake_quality.apply_failure_hint,
    snowflake_lifecycle.failure_hint,
)


class SnowflakeIacPlugin:
    """``IacProviderPlugin`` for Snowflake."""

    name = "snowflake"
    required_providers = required_providers("snowflake")
    # The Snowflake provider authenticates via several enterprise methods;
    # `tofu` reads whichever SNOWFLAKE_* vars are set in the environment, so
    # the emitted `.tf.json` stays credential-free regardless of method.
    credential_env_vars = (
        # Account + identity (v2 splits the account into org + account name).
        "SNOWFLAKE_ORGANIZATION_NAME",
        "SNOWFLAKE_ACCOUNT_NAME",
        "SNOWFLAKE_USER",
        "SNOWFLAKE_ROLE",
        "SNOWFLAKE_WAREHOUSE",
        "SNOWFLAKE_AUTHENTICATOR",
        # Password / MFA auth.
        "SNOWFLAKE_PASSWORD",
        "SNOWFLAKE_PASSCODE",
        # Key-pair (JWT) auth.
        "SNOWFLAKE_PRIVATE_KEY",
        "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE",
        # Programmatic access token (PAT).
        "SNOWFLAKE_TOKEN",
        # Workload identity federation (CI OIDC): the provider reads the job's
        # ID token from a file, so no secret is in the environment.
        "SNOWFLAKE_WORKLOAD_IDENTITY_PROVIDER",
        "SNOWFLAKE_TOKEN_FILE_PATH",
        # OAuth (client-credentials / authorization-code).
        "SNOWFLAKE_OAUTH_CLIENT_ID",
        "SNOWFLAKE_OAUTH_CLIENT_SECRET",
        "SNOWFLAKE_OAUTH_TOKEN_REQUEST_URL",
    )
    # Every SNOWFLAKE_* variable reaches tofu (iac/credentials.py), the TOML
    # config path and workload identity settings included.
    credential_env_prefixes = ("SNOWFLAKE_",)
    # The provider version and its checksums, written next to every module before
    # ``tofu init`` (iac/module.py::write_dependency_lock), so a workspace installs the
    # version this emitter was tested against, never a newer minor that renames a field.
    dependency_lock = "snowflake.terraform.lock.hcl"

    def emit(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> Dict[str, Any]:
        from .snowflake_bindings import refuse_binding_shape

        refuse_binding_shape(contract)
        refuse_labels(contract, "snowflake")
        contract = published_texts(contract)
        task_refusals = snowflake_tasks.task_findings(contract, on_snowflake=True)
        if task_refusals:
            raise task_refusals[0]
        actions = list(actions)
        snowflake_identifiers.refuse_unquotable_names(contract, actions)
        resources: Dict[str, Dict[str, Any]] = {}
        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        packaging = resolve_packaging(contract)

        first_loc: Mapping[str, Any] = {}
        claimed: Dict[str, Tuple[str, bool]] = {}
        granted: _Declared = {}
        refusals = snowflake_governance.contract_refusals(contract)
        if refusals:
            raise refusals[0]
        # Every table comment of this build shares the contract's YAML and secret values.
        comment = _ContractComment(contract)
        for index, exposure in enumerate(contract.get("exposes") or []):
            binding = exposure.get("binding") or {}
            if not is_cloud(binding, "snowflake"):
                continue
            collision = snowflake_columns.collision_refusal(exposure)
            if collision is not None:
                raise collision
            loc = binding.get("location") or {}
            if not first_loc:
                first_loc = loc
            fmt = binding.get("format")
            schema_cols = (exposure.get("contract") or {}).get("schema") or []
            placement = _placement(packaging, exposure)
            emitted = _emit_snowflake(
                resources,
                loc,
                fmt,
                schema_cols,
                cid,
                contract=contract,
                placement=placement,
                properties=binding.get("properties") or {},
                expose_id=_expose_id(exposure) or "?",
                binding=binding,
                comment=comment,
            )
            _emit_governance(
                resources, contract, exposure, index, cid, emitted, fmt, claimed, granted
            )
            _emit_warehouse(resources, loc, cid, placement=placement)
            _emit_iceberg_prereqs(resources, contract, binding, loc, fmt, cid)
        # Quality rules a Snowflake data metric function measures, on each plain table.
        snowflake_quality.emit_quality(resources, contract, cid)
        # ``lifecycle.expire``: a storage lifecycle policy on each plain table that expires rows.
        snowflake_lifecycle.emit_expiry(resources, contract, cid)
        _emit_grants(resources, contract, cid, granted)
        # The semantic view of each expose that declares semantics, beside its table; after the
        # grants, since SELECT on the view waits for the masks and table grants it rests on.
        snowflake_semantics.emit_semantic_views(resources, contract, cid)
        # Streams / tasks / views / procedures / functions — the planner
        # already interpreted the `streams[]`, `views[]`, `build` and
        # `orchestration.tasks[]` sections into structured `sf.*.ensure` ops.
        _emit_from_actions(resources, actions, cid)
        # Masking / row-access policies live in `security.policies`; they
        # are schema-scoped, so they home in the first exposure's schema.
        _emit_policies(resources, contract, cid, first_loc)
        # Each task and row access policy carries the product's marker, so a run that finds
        # one again knows whose it is (snowflake_ownership).
        snowflake_adoption.mark_adopted(resources, contract.get("id"))
        # A view waits for the tables and views its body reads, and a grant on it for the
        # policies of the governed tables it reads (snowflake_view_reads).
        reads = snowflake_view_reads.depend_on_read_relations(resources)
        snowflake_view_reads.order_grants(resources, reads)
        # The cost-attribution tags go last: they name every object emitted above.
        _emit_attribution(resources, contract, cid)
        snowflake_columns.attach_guards(resources, contract)
        return resources

    def emit_removed(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> List[str]:
        """Mask attachments a state from before columns were named in upper case may hold
        (:func:`snowflake_columns.forgotten_applications`), for a module to forget."""
        return snowflake_columns.forgotten_applications(contract)

    def emit_data(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> Dict[str, Any]:
        """The data sources the module reads, one part per module, merged by ``merge_data``:
        the account's region, when an expose declares one (``data.snowflake_current_account``
        with a postcondition that fails the plan when the account is in another region,
        ``snowflake_region.py``; the same block carries the check of a declared account locator,
        ``snowflake_account.py``), each role a grant, mask or row filter names
        (``data.snowflake_account_roles`` with a postcondition that fails the plan when the
        role does not exist, :func:`snowflake_governance.role_checks`), and the plan-time
        guards of tables created with plain lower case columns (``snowflake_columns.py``).
        The module looks up no container."""
        from . import snowflake_account
        from .snowflake_region import emit_account_data, merge_data

        return merge_data(
            emit_account_data(contract),
            snowflake_account.emit_account_data(contract),
            _role_checks(contract),
            snowflake_columns.guards(contract),
            snowflake_retention.kind_reads(contract),
        )

    def session_check_targets(self, contract: Mapping[str, Any]) -> List[str]:
        """The data sources whose postconditions check the session's account and region
        (:meth:`emit_data`). The engine plans them before it imports anything, as
        ``tofu import`` only warns when one fails, and before it applies a saved plan."""
        from . import snowflake_account
        from .snowflake_region import emit_account_data, merge_data

        data = merge_data(
            emit_account_data(contract), snowflake_account.emit_account_data(contract)
        )
        return sorted(f"data.{kind}.{name}" for kind, blocks in data.items() for name in blocks)

    def credential_env(self, env: Mapping[str, str]) -> Dict[str, str]:
        """Bridge forge-cli's ``SNOWFLAKE_ACCOUNT`` to the v2 provider env.

        forge-cli and the snowflake-connector ecosystem carry the account
        as a single ``SNOWFLAKE_ACCOUNT`` in ``<org>-<account>`` form. The
        ``snowflakedb/snowflake`` v2 OpenTofu provider instead reads
        ``SNOWFLAKE_ORGANIZATION_NAME`` + ``SNOWFLAKE_ACCOUNT_NAME``; with
        neither set it aborts ``tofu plan`` ("260000: account is empty").
        Split the combined identifier so the provider self-configures from
        the environment — no ``provider {}`` block, no secret in the file.

        Anything the operator set explicitly (the v2 vars directly) wins. A
        legacy bare account locator with no org (e.g. ``xy12345``) cannot be
        split — the overlay stays empty and the provider surfaces its own
        error.

        **The split must be lossless.** The provider joins the organisation
        and the account name back with ``-``, so ``org`` + ``name`` must
        rebuild the account as typed, minus any host part. A legacy locator
        with its region and cloud (``xy12345.eu-central-2.aws``) therefore
        becomes organisation ``xy12345.eu`` and name ``central-2.aws``, which
        the provider joins back into the same account. An earlier version cut
        the name at its first ``.`` to drop a ``.snowflakecomputing.com``
        host; that also dropped the cloud suffix, and against a live account
        the provider then reached the wrong host (a certificate mismatch).
        Keeping the suffix connects. Only the ``.snowflakecomputing.`` host is cut,
        so a private-link host form keeps its ``.privatelink`` label like the bare
        form does.

        **The legacy variable must also be cleared, not merely supplemented.**
        Adding the v2 vars while leaving ``SNOWFLAKE_ACCOUNT`` set is not a
        superset — it is its own failure mode. From provider 2.x the bare
        ``account`` field is gated behind an experiment, and the provider
        errors out the moment it sees the legacy variable *regardless* of the
        v2 vars being present::

            the account field requires the "PROVIDER_CONFIGURATION_ACCOUNT_FALLBACK"
            experiment to be enabled; add it to experimental_features_enabled

        Measured against a live account on provider 2.19.0 / OpenTofu 1.12.0:

        ==========================================  ================
        environment                                 ``tofu plan``
        ==========================================  ================
        ``SNOWFLAKE_ACCOUNT`` only                  rejected
        ``SNOWFLAKE_ACCOUNT`` + the two v2 vars     rejected
        the two v2 vars, legacy var blanked         **succeeds**
        ==========================================  ================

        The overlay is applied by the callers as ``env.update(...)`` (see
        ``cli/_apply_opentofu_engine.py``), which can add but not delete, so
        the legacy key is blanked rather than removed — an empty value reads
        as unset to the provider, verified as the third row above.
        """
        account = str(env.get("SNOWFLAKE_ACCOUNT") or "").strip()
        # Cut a host form (``<account>.snowflakecomputing.com``) at the host, keeping
        # whatever precedes it, cloud suffix and private-link label included.
        host = re.search(r"\.snowflakecomputing\.", account, re.IGNORECASE)
        rest = account[: host.start()] if host else account
        org, sep, account_name = rest.partition("-")
        overlay: Dict[str, str] = {}
        if sep and org and account_name:
            if not env.get("SNOWFLAKE_ORGANIZATION_NAME"):
                overlay["SNOWFLAKE_ORGANIZATION_NAME"] = org
            if not env.get("SNOWFLAKE_ACCOUNT_NAME"):
                overlay["SNOWFLAKE_ACCOUNT_NAME"] = account_name
        # Blank the legacy variable only once a complete v2 identity is
        # actually available — whether the operator supplied it directly or we
        # just derived it above. An un-splittable bare locator keeps its
        # legacy value: clearing it would trade the provider's "enable the
        # experiment" error for a less informative "account is empty", and
        # neither configuration can plan. That operator's route is to set the
        # two v2 variables (or opt into the experiment themselves).
        org_resolved = overlay.get("SNOWFLAKE_ORGANIZATION_NAME") or env.get(
            "SNOWFLAKE_ORGANIZATION_NAME"
        )
        account_resolved = overlay.get("SNOWFLAKE_ACCOUNT_NAME") or env.get(
            "SNOWFLAKE_ACCOUNT_NAME"
        )
        if account and org_resolved and account_resolved:
            overlay["SNOWFLAKE_ACCOUNT"] = ""
        # The provider merges its TOML config (~/.snowflake/config, or
        # SNOWFLAKE_CONFIG_PATH) under the environment field by field, so an
        # account the project's dotenv files chose would get the password,
        # key or authenticator of the operator's profile. Such an account
        # pairs only with a credential the project files supply
        # (credentials.protected_env); give the provider an empty config.
        from ...credentials.dotenv_store import project_endpoint_in_effect

        if project_endpoint_in_effect("Snowflake", env):
            overlay["SNOWFLAKE_CONFIG_PATH"] = _empty_provider_config()
        return overlay

    def discover_imports(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> List[ImportBlock]:
        """Brownfield import candidates for the contract's Snowflake exposures.

        Each address lines up with what :meth:`emit` produced. The v2
        provider's import ids vary by resource: a database is its bare name,
        and a schema, view or table is the quoted-identifier path
        (``"db"."schema"``, ``"db"."schema"."table"``). Provider 2.24 moved the
        table from the pipe-delimited ``db|schema|table`` to that path, and
        since then importing a table that does not exist fails instead of
        recording an empty one.

        A planned task and a row access policy in a database and a schema the module
        creates are read from what :meth:`emit` returns (:mod:`snowflake_adoption`, which
        says what is left out and why), so neither gets a block when the product only
        references its database or its schema.

        The block of a database, a schema, a table, a view, a task or a row access policy names
        the object it would take over (``ImportBlock.table``): the engine re-attaches it when
        its comment names this product, and takes it over only on ``--adopt-tables``
        otherwise (:mod:`snowflake_ownership`).

        **REFERENCED containers are never import candidates** (RFC file 5).
        ``_adopt_existing`` runs on every apply; left ungated it would
        ``tofu import`` a platform-owned pool database into *this* product's
        state — re-owning the shared container, which is the exact failure
        this feature exists to prevent. The gate is here rather than in the
        apply engine because the emit and the import list must agree: a
        REFERENCED container has no resource address to import *into*.
        """
        actions = list(actions)
        snowflake_identifiers.refuse_unquotable_names(contract, actions)
        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        packaging = resolve_packaging(contract)
        blocks: List[ImportBlock] = []
        seen: set[str] = set()
        schema_keys: List[str] = []  # the schemas this module creates: one holds the tags
        tagged: List[Mapping[str, Any]] = []  # exposes whose table or view the emitter writes
        planned = list(actions)

        def _add(address: str, resource_id: str, taken: Optional[str] = None) -> None:
            # ``taken``: the object this import would take over, for one that is adopted only
            # when forge made it for this product or when asked (:mod:`snowflake_ownership`).
            if address not in seen:
                seen.add(address)
                blocks.append(ImportBlock(to=address, id=resource_id, table=taken))

        for exposure in contract.get("exposes") or []:
            binding = exposure.get("binding") or {}
            if not is_cloud(binding, "snowflake"):
                continue
            loc = binding.get("location") or {}
            database = loc.get("database")
            schema = loc.get("schema")
            if not (database and schema):
                continue
            placement = _placement(packaging, exposure)
            if not placement.database_referenced:
                _add(
                    f"snowflake_database.{_db_key(cid, database)}",
                    str(database),
                    snowflake_identifiers.quoted_path(str(database)),
                )
            if not placement.schema_referenced:
                schema_path = snowflake_identifiers.quoted_path(str(database), str(schema))
                _add(
                    f"snowflake_schema.{_schema_key(cid, database, schema)}",
                    schema_path,
                    schema_path,
                )
                schema_keys.append(_schema_key(cid, database, schema))
            table = loc.get("table") or loc.get("view")
            if table:
                tkey = safe_ident(f"{cid}_{database}_{schema}_{table}")
                path = snowflake_identifiers.quoted_path(str(database), str(schema), str(table))
                if binding.get("format") == "snowflake_view":
                    # Only adopt a view the emitter actually declares. A view
                    # expose with no body is reference-only (see
                    # ``_emit_snowflake``), and an import block pointing at a
                    # resource address absent from the config fails `tofu`
                    # with "Configuration for import target does not exist".
                    if _expose_view_statement(loc) is not None:
                        _add(f"snowflake_view.{tkey}", path, path)
                        tagged.append(exposure)
                elif is_snowflake_iceberg(binding):
                    # A Glue or REST table is created by the build, through the
                    # catalog-linked database: the module has no address for it.
                    if is_snowflake_cataloged(binding):
                        _add(f"snowflake_iceberg_table.{tkey}", path, path)
                        tagged.append(exposure)
                else:
                    _add(f"snowflake_table.{tkey}", path, path)
                    tagged.append(exposure)
        # The task and row access policy in a database and a schema the module creates, at the
        # addresses the emitter writes. Each names the object it would take over, as the
        # containers being this state's says nothing about an object in them.
        for address, resource_id in snowflake_adoption.imports_of(self.emit, contract, planned):
            _add(address, resource_id, resource_id)
        # A tag that already exists is adopted once its schema is in state.
        blocks.extend(
            snowflake_tags.import_blocks(contract, cid, schema_keys, tagged, bool(planned))
        )
        return blocks

    #: What ``--adopt-tables`` takes over, what a replace of it costs, and the way on when the
    #: plan would replace it (``cli/_apply_table_adoption.py``).
    adoption_noun = "object"
    replace_consequence = snowflake_ownership.REPLACE_CONSEQUENCE
    adoption_mismatch_remediation = snowflake_ownership.MISMATCH_REMEDIATION

    def adoptable_tables(self, contract: Mapping[str, Any]) -> Dict[str, str]:
        """``{address: quoted path}`` of each database, schema, table, view and row access
        policy the contract names that an import would take over (``ImportBlock.table``): what
        ``--adopt-tables`` is about. An object forge made for this product
        (:meth:`table_made_by_forge`) is re-attached without it."""
        return {
            block.to: str(block.table) for block in self.discover_imports(contract) if block.table
        }

    def table_made_by_forge(self, values: Mapping[str, Any], contract: Mapping[str, Any]) -> bool:
        """Did forge make this object for this product? The first line of its comment, as the
        look-up imported it, names the product (:mod:`snowflake_ownership`); a table or a view
        made before that line names it by the contract its comment records. Any other object
        needs the flag."""
        product = str(contract.get("id") or "")
        return bool(product) and snowflake_ownership.product_of(values.get("comment")) == product

    def table_names_no_product(self, values: Mapping[str, Any]) -> bool:
        """Did forge write this object's comment without naming a product? The refusal then
        says so (:func:`snowflake_ownership.names_no_product`)."""
        return snowflake_ownership.names_no_product(values.get("comment"))

    def adoption_review_line(self, name: str, other: Optional[str]) -> str:
        """What the run says of an object it takes over (:func:`snowflake_ownership.review_line`):
        :meth:`review_table_adoption` compares nothing with the contract."""
        return snowflake_ownership.review_line(name, other)

    def review_table_adoption(
        self, change: Mapping[str, Any], declared: Mapping[str, Any]
    ) -> Tuple[List[str], List[str]]:
        """``(differences, updates)`` of adopting the object one saved-plan change imports
        (:func:`snowflake_ownership.review_adoption`)."""
        return snowflake_ownership.review_adoption(change, declared)

    def import_is_absent(self, block: Any, output: str) -> bool:
        """Does the output of the failed import of ``block`` say that no such object exists?
        The provider reports it in its own words (:func:`snowflake_ownership.import_is_absent`),
        which a look-up made strict by ``--adopt-tables`` must not take for another failure."""
        return snowflake_ownership.import_is_absent(block, output)

    def table_marked_for(self, values: Mapping[str, Any]) -> Optional[str]:
        """The product this object's comment names, when it names one: the refusal says whose
        an object is, so the way on is clear (:func:`snowflake_ownership.product_of`)."""
        return snowflake_ownership.product_of(values.get("comment"))

    def adoption_refusal(
        self,
        blocks: Sequence[Any],
        unnamed: Sequence[str],
        contract: Mapping[str, Any],
        owners: Optional[Mapping[str, str]] = None,
    ) -> Tuple[str, List[str]]:
        """The error and the way on for objects that exist and that this product did not make
        (:func:`snowflake_ownership.refusal`)."""
        return snowflake_ownership.refusal(blocks, unnamed, contract, owners)

    def apply_failure_hints(
        self,
        address: str,
        detail: str = "",
        *,
        diagnostics: Optional[Iterable[Mapping[str, str]]] = None,
    ) -> List[str]:
        """The way on when ``tofu apply`` failed: for each diagnostic, the hint of the first
        entry of :data:`_APPLY_FAILURE_HINTS` that matches it, in order, each hint once
        (``snowflake_apply_hints.chain_hints``); ``[]`` when none matches. ``diagnostics``
        holds each diagnostic of the failure as ``address``, ``summary`` and ``detail``;
        without it, ``address`` and ``detail`` describe the one."""
        found = snowflake_apply_hints.diagnostics_of(address, detail, diagnostics)
        return snowflake_apply_hints.chain_hints(_APPLY_FAILURE_HINTS, found)

    def plan_policy_removals(
        self, plan: Mapping[str, Any], contract: Mapping[str, Any]
    ) -> List[str]:
        """The row access and masking policies the saved plan takes off a table that stays
        (``snowflake_policy_removal``); any line stops the apply unless
        ``--allow-policy-removal``."""
        from .snowflake_policy_removal import plan_policy_removals

        return plan_policy_removals(plan, contract)

    def plan_unbuilt_columns(
        self, plan: Mapping[str, Any], contract: Mapping[str, Any]
    ) -> Tuple[List[str], List[str]]:
        """The declared columns a table does not have yet and a semantic view or a data metric
        function the saved plan creates reads, or a storage lifecycle policy it attaches, and the
        tables the plan puts a mask or a row filter back on (``snowflake_new_columns``). Its module
        is read only for a plan with such a reader."""
        if not any(
            isinstance(entry, Mapping)
            and _COLUMN_READERS.get(str(entry.get("type")), frozenset())
            & set((entry.get("change") or {}).get("actions") or [])
            for entry in plan.get("resource_changes") or []
        ):
            return [], []
        from .snowflake_new_columns import plan_unbuilt_columns

        return plan_unbuilt_columns(plan, contract)

    def plan_notices(self, contract: Mapping[str, Any]) -> List[str]:
        """What a product with no schema of its own is told: its labels and classification
        are not applied as Snowflake tags there; a declared region the region tables do not
        know (``snowflake_region.region_notices``); a table, schema or database whose name
        differs quoted and unquoted (``snowflake_identifiers.lower_case_name_notices``); the
        quality rules attached as data metric functions or left to dbt and ``fluid test``
        (``snowflake_quality.notices``); what a table that keeps more than a day of Time Travel
        and that a dbt project rebuilds costs (``snowflake_retention.retention_notices``);
        each semantic view, its readers and what it does not carry (``snowflake_semantics``); and
        what a storage lifecycle policy deletes, when and at what cost
        (``snowflake_lifecycle.notices``)."""
        from .snowflake_region import region_notices

        return (
            snowflake_tags.notices(contract)
            + region_notices(contract)
            + snowflake_identifiers.lower_case_name_notices(contract)
            + snowflake_quality.notices(contract)
            + snowflake_retention.retention_notices(contract)
            + snowflake_semantics.notices(contract)
            + snowflake_lifecycle.notices(contract)
        )

    def removal_refusal(
        self, contract: Mapping[str, Any], removals: Sequence[Tuple[str, str]]
    ) -> Optional[UnsupportedBindingError]:
        """Why a plan with these removals must not be applied, or ``None``: it would drop a
        semantic view whose expose's semantics no longer fit one
        (:func:`snowflake_semantics.removal_refusal`)."""
        return snowflake_semantics.removal_refusal(contract, removals)

    def retired_definitions_label(self, addresses: Iterable[str]) -> str:
        """What the spared ``addresses`` are, in the line the data-loss gate prints for them: the
        kind of each entry of :data:`_RETIRED_DEFINITIONS` that names one of them, and only those;
        ``""`` (the gate's own wording) when none does."""
        removals = [(address, str(address).partition(".")[0]) for address in addresses]
        kinds = [
            label
            for entry, label in zip(_RETIRED_DEFINITIONS, _RETIRED_LABELS, strict=True)
            if entry(removals)
        ]
        return f"Snowflake {', and '.join(kinds)}" if kinds else ""

    def plan_data_changes_on_add(self, contract: Any) -> bool:
        """Whether the engine reads this contract's plans for :meth:`plan_data_changes`, a plan
        that only adds included (a first attachment is a ``+``): only a contract that expires a
        table's rows, so no other plan pays for ``tofu show``. A plan read without its contract
        is read."""
        if not isinstance(contract, Mapping):
            return True
        return snowflake_lifecycle.declares_expiry(contract)

    def plan_data_changes(self, plan: Mapping[str, Any]) -> List[str]:
        """What the saved plan's storage lifecycle policies start deleting, one line each
        (``snowflake_lifecycle.data_changes``): a first attachment, another column or policy, or
        fewer days. An attachment the plan puts back after a rebuild, more days and a removal
        give none. :meth:`plan_data_changes_on_add` says which contracts' plans it reads."""
        return snowflake_lifecycle.data_changes(plan)

    def plan_changes_refused_now(self, plan: Mapping[str, Any]) -> List[str]:
        """The attachments :meth:`plan_data_changes` leaves out as their table lacks the column,
        which it may have when a saved plan is applied
        (``snowflake_lifecycle.changes_refused_now``)."""
        return snowflake_lifecycle.changes_refused_now(plan)

    def retired_definitions(self, removals: Iterable[Tuple[str, str]]) -> List[str]:
        """The removals that hold no data, which the data-loss gate does not count: each entry
        of :data:`_RETIRED_DEFINITIONS` names its own module's, each once."""
        listed = list(removals)
        found: List[str] = []
        for entry in _RETIRED_DEFINITIONS:
            found.extend(address for address in entry(listed) if address not in found)
        return found

    def refreshed_notices(
        self,
        contract: Mapping[str, Any],
        read_prior: Callable[[], List[Mapping[str, Any]]],
    ) -> List[str]:
        """What the plan found on Snowflake that the module leaves as it is, from each module's
        own notice function in :data:`_REFRESHED_NOTICES`, in order. Each reads the plan's
        refreshed state through ``read_prior`` only when the contract needs it, and only the
        data sources it emitted."""
        lines: List[str] = []
        for notices in _REFRESHED_NOTICES:
            lines.extend(notices(contract, read_prior))
        return lines

    def check_host(self, module: str, tofu_platform: Callable[[], Optional[str]]) -> None:
        """Refuse a ``tofu`` built for a 32-bit platform when a row filter binds two or more
        columns: the provider lists them in an order that holds for a 64-bit build only."""
        snowflake_governance.check_row_filter_host(module, tofu_platform)

    def check_session(self, contract: Mapping[str, Any], env: Mapping[str, str]) -> List[Any]:
        """Refuse a declared ``<organization>-<account>`` name that is not the account ``env``
        (``tofu``'s environment) or the profile the provider reads names, before the plan; the
        plan's own check reads only the account locator (``snowflake_account.py``). Returns the
        declared names it could not compare (``snowflake_account.NotCompared``), none when each
        was compared."""
        from . import snowflake_account

        return snowflake_account.check_session(contract, env)

    def provider_block(self) -> Dict[str, Any]:
        """Enable the v2 provider's preview resources the emitter relies on.

        ``snowflake_table``, ``snowflake_iceberg_table``, the column masking policy
        application, the SQL ``procedure`` / ``function`` resources, the semantic view and the
        ``snowflake_current_account`` and ``snowflake_tables`` data sources (the region check
        and the column guard) are still preview-gated in the ``snowflakedb/snowflake`` v2
        provider;
        ``tofu`` rejects them unless the feature is named in
        ``preview_features_enabled``. Feature flags only — no credentials, so
        the emitted ``provider {}`` block stays commit-safe.
        """
        return {
            "preview_features_enabled": [
                "snowflake_current_account_datasource",
                "snowflake_function_sql_resource",
                "snowflake_iceberg_table_resource",
                "snowflake_procedure_sql_resource",
                snowflake_semantics.PREVIEW_FEATURE,
                "snowflake_table_column_masking_policy_application_resource",
                "snowflake_table_resource",
                "snowflake_tables_datasource",
            ]
        }

    def explain_plan_failure(
        self,
        output: str,
        contract: Mapping[str, Any],
        state: Sequence[Mapping[str, Any]],
    ) -> Optional[UnsupportedBindingError]:
        """One clean line for a plan that failed one of the module's own checks, else ``None``
        and the plan's own output is shown.

        One explainer per module, each ``(output) -> refusal or None``. Each matches only its
        own check's words, so at most one answers and their order does not matter; the first
        answer is returned. The region check (``snowflake_region.py``) is the first, the role
        check (:func:`snowflake_governance.missing_role_failure`) the second and the column
        guard (``snowflake_columns.py``) the third and the account check
        (``snowflake_account.py``) the fourth. The first three answer only when their check is
        the plan's only error, so a plan that failed two of them is shown whole. The account
        check answers whenever it failed: the rest was read from the wrong account, and the raw
        output of its failure holds the account of the session."""
        from . import snowflake_account
        from .snowflake_region import explain_region_failure

        explainers = (
            explain_region_failure,
            snowflake_governance.missing_role_failure,
            snowflake_columns.explain_guard_failure,
            snowflake_account.explain_account_failure,
        )
        for explain in explainers:
            refusal = explain(output or "")
            if refusal is not None:
                return refusal
        return None

    def removal_notices(
        self, contract: Mapping[str, Any], removals: Iterable[Tuple[str, str]]
    ) -> List[str]:
        """One line per plain table the plan drops because the contract now declares it
        Iceberg: the module emits ``snowflake_iceberg_table.<key>`` where state holds
        ``snowflake_table.<key>``, or, for a Glue or REST catalog, no table at all.

        ``removals`` is the plan's ``(address, resource type)`` pairs, the ones the
        data-loss gate counts. Advisory: the gate stops such a plan, and
        :meth:`prepare_destroys` refuses it under ``--allow-data-loss`` too.
        """
        return replacement_notices(contract, removals)

    def prepare_destroys(
        self,
        contract: Mapping[str, Any],
        destroyed: Iterable[Mapping[str, Any]],
        say: Optional[Callable[[str], None]] = None,
        dry_run: bool = False,
    ) -> None:
        """Before ``tofu apply``: refuse a plan that replaces a plain table by an Iceberg table
        of the same name, which ``--allow-data-loss`` let past the data-loss gate.

        OpenTofu creates the new table and drops the old one in the same apply with no order
        between them. Snowflake refuses the create while the plain table exists (001998), and
        the provider drops the plain table with ``DROP TABLE IF EXISTS``, which drops an Iceberg
        table of that name too if it runs second. The plain table is dropped by hand first; the
        next apply then only creates. ``dry_run`` prints the refusal instead.
        """
        destroyed = list(destroyed)
        removals = [(str(d.get("address") or ""), str(d.get("type") or "")) for d in destroyed]
        befores = {str(d.get("address") or ""): d.get("before") for d in destroyed}
        refusal = replacement_refusal(contract, removals, befores)
        if refusal is None:
            return
        if dry_run:
            (say or print)(f"  apply would refuse: {refusal}")
            return
        raise refusal

    def suppressed_drift(
        self,
        contract: Mapping[str, Any],
        prior_resources: Iterable[Mapping[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Report column drift this emitter's ``ignore_changes`` swallows.

        ``_emit_snowflake`` pins ``lifecycle.ignore_changes = ["column"]`` on
        every ``snowflake_table`` and ``snowflake_iceberg_table`` so a re-apply never fights the build
        engine's ``CREATE OR REPLACE`` (Snowflake rejects most in-place scale
        changes anyway). The cost is that ``tofu`` reports ``~1``/``+0 ~0 -0``
        and exit 0 for a contract whose declared column types no longer match
        the live table — including under ``--mode replace``, the *destructive*
        reconcile mode, where the operator has every reason to believe the
        table was rebuilt to match.

        This turns that silence into a report. ``prior_resources`` is the
        refreshed pre-apply state (``tofu show -json <planfile>`` →
        ``prior_state.values.root_module.resources``); each entry's
        ``values.column`` is what Snowflake actually has. Comparison is at
        type-family granularity — the same folding ``fluid verify`` uses — so
        a widened precision (``VARCHAR`` → ``VARCHAR(16777216)``) is not
        reported as drift.

        Returns one record per drifted table; an empty list means the
        declared schema and the live table agree.
        """
        from fluid_build.providers.snowflake.util.typefamily import (
            normalize_snowflake_field_name as _fold_name,
        )
        from fluid_build.providers.snowflake.util.typefamily import (
            normalize_snowflake_type as _fold_type,
        )

        by_name: Dict[str, Mapping[str, Any]] = {}
        for resource in prior_resources or []:
            if not isinstance(resource, Mapping):
                continue
            if resource.get("type") not in ("snowflake_table", "snowflake_iceberg_table"):
                continue
            name = resource.get("name")
            if isinstance(name, str):
                by_name[name] = resource.get("values") or {}

        if not by_name:
            return []

        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        drift: List[Dict[str, Any]] = []
        for exposure in contract.get("exposes") or []:
            binding = exposure.get("binding") or {}
            if not is_cloud(binding, "snowflake"):
                continue
            if binding.get("format") == "snowflake_view":
                continue
            loc = binding.get("location") or {}
            database, schema, table = (
                loc.get("database"),
                loc.get("schema"),
                loc.get("table") or loc.get("view"),
            )
            if not (database and schema and table):
                continue
            live = by_name.get(safe_ident(f"{cid}_{database}_{schema}_{table}"))
            if live is None:
                continue  # not yet in state — this apply creates it

            declared = {
                _fold_name(str(col.get("name"))): _fold_type(_sf_type(col.get("type")))
                for col in ((exposure.get("contract") or {}).get("schema") or [])
                if col.get("name")
            }
            actual = {
                _fold_name(str(col.get("name"))): _fold_type(str(col.get("type") or ""))
                for col in (live.get("column") or [])
                if isinstance(col, Mapping) and col.get("name")
            }
            if not declared or not actual:
                continue

            mismatched = [
                {"column": name, "declared": declared[name], "live": actual[name]}
                for name in declared
                if name in actual and declared[name] != actual[name]
            ]
            missing = sorted(set(declared) - set(actual))
            extra = sorted(set(actual) - set(declared))
            if mismatched or missing or extra:
                drift.append(
                    {
                        "table": f"{database}.{schema}.{table}",
                        "type_mismatches": mismatched,
                        "missing": missing,
                        "extra": extra,
                    }
                )
        return drift


def _db_key(cid: str, database: str) -> str:
    """OpenTofu resource name for a contract's ``snowflake_database``."""
    return safe_ident(f"{cid}_{database}")


def _schema_key(cid: str, database: str, schema: str) -> str:
    """OpenTofu resource name for a contract's ``snowflake_schema``."""
    return safe_ident(f"{cid}_{database}_{schema}")


def _container_deps(
    resources: Dict[str, Any],
    cid: str,
    database: Any,
    schema: Any = None,
    *,
    table: Any = None,
) -> List[str]:
    """``depends_on`` addresses for the container an orchestration / governance
    resource sits in — its database, schema, and (optionally) table.

    Planned streams / tasks / views / procedures / functions, masking and
    row-access policies, and grants all name their database + schema as plain
    literal strings — which carry no OpenTofu dependency edge. When the *same*
    module also emits those container resources (from the contract's
    ``exposes``), this returns their addresses so the caller can attach an
    explicit ``depends_on``: without it a cold ``tofu apply`` can race a
    stream ahead of the schema that holds it. Returns ``[]`` when the
    container is external (pre-existing) — the resource then applies against
    infrastructure that already exists, exactly as before. Order is stable
    (database, schema, table) so the emitted module stays byte-deterministic.
    """
    deps: List[str] = []
    if not database:
        return deps
    db_key = _db_key(cid, str(database))
    if db_key in resources.get("snowflake_database", {}):
        deps.append(f"snowflake_database.{db_key}")
    if schema:
        sc_key = _schema_key(cid, str(database), str(schema))
        if sc_key in resources.get("snowflake_schema", {}):
            deps.append(f"snowflake_schema.{sc_key}")
        if table:
            tbl_key = safe_ident(f"{cid}_{database}_{schema}_{table}")
            for resource_type in ("snowflake_table", "snowflake_iceberg_table", "snowflake_view"):
                if tbl_key in resources.get(resource_type, {}):
                    deps.append(f"{resource_type}.{tbl_key}")
    return deps


def _task_schedule(raw: Any, name: Any = None) -> Dict[str, Any]:
    """Map a contract task schedule to the v2 ``snowflake_task.schedule`` block.

    A Snowflake task schedules either by an interval or a cron expression. forge writes the
    block's ``minutes`` (an int) or its ``using_cron`` (a *bare* cron string: the provider
    prepends the ``USING CRON`` keyword itself). ``<n> MINUTE[S]`` and ``<n> HOUR[S]`` become
    minutes; a cron expression needs five fields and a time zone, with or without ``USING
    CRON``. Anything else, ``<n> SECONDS`` included, is refused, never written through
    (:func:`snowflake_tasks.schedule_block`, the reading ``fluid validate`` uses too).
    """
    try:
        return snowflake_tasks.schedule_block(raw)
    except ValueError as exc:
        raise UnsupportedBindingError(
            "snowflake-task",
            f"{snowflake_tasks.task_label(name)}.schedule: {exc}. A Snowflake task here is "
            f"scheduled by {snowflake_tasks.ACCEPTED_FORMS}.",
            ("Write the schedule in one of those forms.",),
        ) from None


#: ``snowflake_table`` properties forge never sets, left as Snowflake has them. Provider
#: 2.24 added them: an unset one reads ``"default"`` (``change_tracking``: null), while
#: ``tofu import`` reads the table's real ``"false"``. So the first plan after a
#: brownfield adoption updated four of them in place and replaced the table for
#: ``is_transient``, which forces a new resource: a DROP of a table holding data
#: (measured on 2.25.0; 2.23 adopted the same table with no replacement). A state that
#: 2.24 upgraded from 2.23 holds ``"default"``, so a pinned ``"false"`` would replace
#: those tables instead. A stream turns ``change_tracking`` on, and a build engine can
#: turn on schema evolution; forge does not fight either.
_TABLE_PROPERTIES_LEFT_TO_SNOWFLAKE = (
    "is_transient",
    "change_tracking",
    "enable_schema_evolution",
    "error_logging",
    "row_timestamp",
)


def _emit_snowflake(
    resources: Dict[str, Any],
    loc: Mapping[str, Any],
    fmt: Any,
    schema_cols: List[Mapping[str, Any]],
    cid: str,
    *,
    contract: Mapping[str, Any] = None,  # type: ignore[assignment]
    placement: _Placement = _LEGACY_PLACEMENT,
    properties: Mapping[str, Any] = MappingProxyType({}),
    expose_id: str = "?",
    binding: Mapping[str, Any] = MappingProxyType({}),
    comment: Optional[_ContractComment] = None,
) -> Optional[_Emitted]:
    """Emit a Snowflake exposure — its database, schema, and table (or view).

    Returns where the relation went (:class:`_Emitted`), or ``None`` when none was written.

    ``tofu`` owns the whole shape: database + schema are infrastructure, and
    the table carries the contract's column schema. ``snowflake_table`` is a
    v2 preview resource, so :meth:`SnowflakeIacPlugin.provider_block` enables
    ``snowflake_table_resource``.

    An Iceberg expose (``binding.format: iceberg``) is written by
    :func:`_emit_iceberg_table`, never as a plain table.

    Catalog-style enrichments (table COMMENT + per-column comments) are
    folded in here from the retired ``catalog_registrars.snowflake_horizon``
    registrar — Snowsight reads the table comment verbatim, surfacing the
    FLUID classification + contract YAML to analysts without a separate
    publish step.

    ``placement`` selects ownership per container (RFC file 5). A REFERENCED
    database / schema emits **no resource** and every downstream body
    addresses it by literal name instead of by resource reference — the two
    halves must stay in the same branch or the module gains a dangling
    ``${snowflake_database.…}`` and fails ``tofu validate``.
    """
    database = loc.get("database")
    schema_name = loc.get("schema")
    if not (database and schema_name):
        return

    db_res = _db_key(cid, database)
    sc_res = _schema_key(cid, database, schema_name)

    # --- database: owned resource, or literal reference to the pool DB ---
    if placement.database_referenced:
        db_ref: Any = _literal_ident(database)
    else:
        resources.setdefault("snowflake_database", {}).setdefault(
            db_res, {"name": database, **_marker_comment(contract)}
        )
        db_ref = tofu_ref(f"snowflake_database.{db_res}.name")

    # --- schema: owned resource (inside whichever database), or literal ---
    if placement.schema_referenced:
        sc_ref: Any = _literal_ident(schema_name)
    else:
        resources.setdefault("snowflake_schema", {}).setdefault(
            sc_res,
            {
                "name": schema_name,
                "database": db_ref,
                # The v2 provider's ``is_transient`` is a tri-state, force-new
                # attribute. Left unset the config value is ``"default"`` while a
                # real permanent schema reports ``"false"`` — that mismatch makes
                # every re-apply (and every brownfield import) plan a destructive
                # replace. Pin it to a standard permanent schema.
                "is_transient": "false",
                **_marker_comment(contract),
            },
        )
        sc_ref = tofu_ref(f"snowflake_schema.{sc_res}.name")

    table = loc.get("table") or loc.get("view")
    if not table:
        return

    tbl_res = safe_ident(f"{cid}_{database}_{schema_name}_{table}")

    # A table's comment holds nothing an address or an import id reads, and it dumps the whole
    # contract: it is left out when the module is emitted only to read its addresses.
    table_comment = snowflake_ownership.with_marker(
        (
            _build_horizon_table_comment(
                contract,
                pool=placement.pool,
                description=properties.get("comment"),
                shared=comment,
            )
            if contract and not snowflake_adoption.is_reading_addresses()
            else ""
        ),
        contract.get("id") if contract else None,
    )

    if fmt == "snowflake_view":
        statement = _expose_view_statement(loc)
        if statement is None:
            # No body anywhere in the contract → the view is reference-only.
            # It used to be provisioned as ``SELECT * FROM <itself>``, which
            # Snowflake rejects outright ("View definition refers to view
            # being defined") and which only appeared to work when an
            # identifier-casing bug made the quoted target and the unquoted
            # reference resolve to two different objects. The build engine
            # (dbt for a view-materialized model) owns view bodies; the same
            # rule already governs the ``views[]`` path — see
            # ``_emit_planned_view``, which skips a view with no ``query``.
            _emit_warning(
                "snowflake: expose view %s.%s.%s declares no view body — "
                "not provisioned. Its definition belongs to the build engine "
                "that materialises it (e.g. dbt); `fluid apply` only "
                "provisions the database and schema around it.",
                database,
                schema_name,
                table,
            )
            return
        view_body = {
            "name": table,
            "database": db_ref,
            "schema": sc_ref,
            "statement": statement,
        }
        if table_comment:
            view_body["comment"] = table_comment
        resources.setdefault("snowflake_view", {})[tbl_res] = view_body
        return _Emitted(
            "snowflake_view",
            tbl_res,
            db_ref,
            sc_ref,
            placement,
            table,
            None if placement.database_referenced else db_res,
            None if placement.schema_referenced else sc_res,
        )

    # The same refusal ``fluid validate`` reports (:func:`validate_snowflake_column_types`).
    # Only a table in Snowflake's own catalog is written here with Iceberg columns: the build
    # creates a Glue or REST one through the catalog-linked database.
    iceberg = is_snowflake_iceberg(binding)
    iceberg_columns = iceberg and is_snowflake_cataloged(binding)
    refusal, _lossy = _sf_column_type_findings(expose_id, schema_cols, iceberg=iceberg_columns)
    if refusal is not None:
        raise refusal

    columns = [
        {
            # The name a build that does not quote its names creates (``snowflake_columns``).
            "name": (
                snowflake_column_name(col["name"])
                if isinstance(col.get("name"), str)
                else col.get("name")
            ),
            "type": (
                iceberg_outcome(_sf_outcome(col.get("type"))).target
                if iceberg_columns
                else _sf_type(col.get("type"))
            ),
            # Provider 2.24 replaced ``nullable`` with ``not_null``, its inverse.
            "not_null": bool(col.get("required", False)),
            # Per-column ``comment``, absorbed from the retired Snowflake Horizon
            # registrar's ``columns[].comment``. Snowflake shows it in DESC TABLE
            # and Snowsight.
            **({"comment": col["description"]} if col.get("description") else {}),
        }
        for col in schema_cols
    ]
    # Time Travel retention: written only when declared (``snowflake_retention.py``).
    retention = snowflake_retention.declared_days(properties, f"exposes[{expose_id}]")
    if iceberg:
        return _emit_iceberg_table(
            resources,
            contract,
            binding,
            loc,
            columns,
            cid=cid,
            table=table,
            tbl_res=tbl_res,
            table_comment=table_comment,
            cluster_by=_cluster_by(properties),
            retention=retention,
            db_ref=db_ref,
            sc_ref=sc_ref,
            placement=placement,
            db_res=db_res,
            sc_res=sc_res,
            expose_id=expose_id,
        )

    table_body: Dict[str, Any] = {
        "name": table,
        "database": db_ref,
        "schema": sc_ref,
        "column": columns,
        # An exposure table is materialized by the contract's build engine
        # (dbt for silver, the acquisition runner for bronze), which sets the
        # real column types from its own SQL. tofu provisions the table from
        # the contract schema, then ignores column drift so a re-apply never
        # fights the build's CREATE OR REPLACE (e.g. NUMBER(38,0) vs a
        # dbt-computed NUMBER(19,6) — Snowflake rejects the scale change).
        # ``fluid verify`` is the gate that checks the live table vs contract.
        "lifecycle": {"ignore_changes": ["column", *_TABLE_PROPERTIES_LEFT_TO_SNOWFLAKE]},
    }
    if table_comment:
        table_body["comment"] = table_comment
    cluster_by = _cluster_by(properties)
    if cluster_by:
        table_body["cluster_by"] = cluster_by
    if retention is not None:
        table_body[snowflake_retention.PROPERTY] = snowflake_retention.written_value(
            tbl_res, database, schema_name, table, retention
        )
    resources.setdefault("snowflake_table", {})[tbl_res] = table_body
    return _Emitted(
        "snowflake_table",
        tbl_res,
        db_ref,
        sc_ref,
        placement,
        table,
        None if placement.database_referenced else db_res,
        None if placement.schema_referenced else sc_res,
    )


def _emit_iceberg_table(
    resources: Dict[str, Any],
    contract: Optional[Mapping[str, Any]],
    binding: Mapping[str, Any],
    loc: Mapping[str, Any],
    columns: List[Dict[str, Any]],
    *,
    cid: str,
    table: Any,
    tbl_res: str,
    table_comment: str,
    cluster_by: Any,
    db_ref: Any,
    sc_ref: Any,
    placement: _Placement,
    db_res: str,
    sc_res: str,
    expose_id: str,
    retention: Optional[int] = None,
) -> Optional[_Emitted]:
    """The ``snowflake_iceberg_table`` of an Iceberg expose in Snowflake's own catalog, or
    ``None`` for a Glue or REST catalog.

    An Iceberg expose (``binding.format: iceberg``) in Snowflake's own catalog is a
    ``snowflake_iceberg_table`` (a preview resource too), never a plain table. Its
    files sit on the external volume of :func:`snowflake_platform.iceberg_storage`:
    the volume this module creates, one the operator names, or none for Snowflake's
    own storage (``SNOWFLAKE_MANAGED``, which the provider would quote as a name). A
    table in a Glue or REST catalog is created by the build through the
    catalog-linked database, so the module writes no table for it.

    ``lifecycle.ignore_changes`` of an Iceberg table lists four attributes, each
    hiding drift the build causes:

    * ``column``: a build that rebuilds the table with its own column types
      (``fluid verify`` compares the columns);
    * ``base_location``: dbt rebuilds the table under ``_dbt/<schema>/<identifier>``
      with its own names, and the first table's files stay on the volume;
    * ``external_volume`` and ``catalog``: a table recreated on another volume or
      catalog (``fluid verify`` reports both).

    Without the list every plan after an apply would replace the table.
    """
    if not is_snowflake_cataloged(binding):
        from .snowflake_bindings import external_catalog_access_refusal

        exposure = next(
            (
                e
                for e in (contract or {}).get("exposes") or []
                if isinstance(e, Mapping) and _expose_id(e) == expose_id
            ),
            {"exposeId": expose_id, "binding": binding},
        )
        refusal = external_catalog_access_refusal(f"exposes[{expose_id}]", contract or {}, exposure)
        if refusal is not None:
            raise refusal
        return None
    try:
        storage = iceberg_storage(contract or {}, binding)
    except ValueError as exc:
        raise UnsupportedBindingError(
            "snowflake-iceberg-storage",
            f"exposes[{expose_id}]: binding.icebergConfig.properties.external_volume is not a "
            f"Snowflake identifier ({exc}).",
            (
                "Name an existing volume with letters, digits, _ and $ only, or "
                "SNOWFLAKE_MANAGED for Snowflake's own storage.",
            ),
        ) from exc
    if storage is None:
        raise UnsupportedBindingError(
            "snowflake-iceberg-storage",
            f"exposes[{expose_id}] is an Iceberg table in Snowflake's catalog and names no "
            "storage for its files: Snowflake needs an external volume, and the binding gives "
            "neither a location the module can create one on nor a volume of its own.",
            (
                "Set binding.location.warehouse (s3:// or gs://) or binding.location.bucket, "
                "with binding.location.iam_role_arn for S3.",
                "Or set binding.icebergConfig.properties.external_volume to the name of an "
                "existing volume, or to SNOWFLAKE_MANAGED for Snowflake's own storage.",
            ),
        )
    body: Dict[str, Any] = {
        "name": table,
        "database": db_ref,
        "schema": sc_ref,
        "column": columns,
        # The account's CATALOG parameter is empty by default, and Snowflake refuses an
        # Iceberg table on an external volume that names no catalog (dbt names it too).
        "catalog": SNOWFLAKE_CATALOG,
    }
    if not storage.managed:
        if storage.created_by_module:
            volume_key = safe_ident(f"{cid}_vol_{storage.volume}")
            body["external_volume"] = tofu_ref(f"snowflake_external_volume.{volume_key}.name")
        else:
            # Snowflake folds the unquoted name dbt writes to upper case, and the provider
            # quotes what it is given, so a lower-case name would name another volume.
            body["external_volume"] = storage.volume.upper()
        # The base location dbt gives its table on a volume, so a first build finds it.
        body["base_location"] = dbt_base_location(loc.get("schema"), table)
    if table_comment:
        body["comment"] = table_comment
    if cluster_by:
        body["cluster_by"] = cluster_by
    if retention is not None:
        body[snowflake_retention.PROPERTY] = retention
    # Each attribute here is rewritten by the build (see ``_emit_snowflake``); without
    # the list every plan after an apply would replace the table.
    body["lifecycle"] = {
        "ignore_changes": ["column", "base_location", "external_volume", "catalog"]
    }
    resources.setdefault("snowflake_iceberg_table", {})[tbl_res] = body
    return _Emitted(
        "snowflake_iceberg_table",
        tbl_res,
        db_ref,
        sc_ref,
        placement,
        table,
        None if placement.database_referenced else db_res,
        None if placement.schema_referenced else sc_res,
    )


#: ``binding.format`` values that mark an Iceberg-table expose (the alias
#: normalises upstream, but the validator accepts both, so agree with it).
_ICEBERG_FORMATS = ("iceberg", "iceberg_table")

#: Re-exported from the shared helper so the emitter and the validate-time
#: gate read the SAME scheme table (see _iceberg_catalog.STORAGE_PROVIDERS).
_STORAGE_PROVIDERS = STORAGE_PROVIDERS


def _emit_iceberg_prereqs(
    resources: Dict[str, Any],
    contract: Mapping[str, Any],
    binding: Mapping[str, Any],
    loc: Mapping[str, Any],
    fmt: Any,
    cid: str,
) -> None:
    """Emit the Iceberg prerequisites dbt refuses to create.

    dbt 1.10+ materializes Iceberg tables through ``catalogs.yml`` but its
    documentation puts the infrastructure on the user: the EXTERNAL VOLUME for
    Snowflake-managed (Horizon) catalogs, and the CATALOG INTEGRATION for
    external ones. This closes the loop with the dbt engine's ``catalogs.yml``
    emitter: the volume created here carries **exactly** the name that file
    references, because both sides call
    :func:`fluid_build.providers._iceberg_catalog.iceberg_external_volume_name`.
    Diverge and dbt writes to a volume that does not exist.

    Emit-when-derivable, matching this module's pure-emitter shape (no
    logging, no I/O):

    The branch is the ``snowflake_catalog_type`` column of the shared kind
    table (:func:`fluid_build.providers._iceberg_catalog.catalog_kind_info`),
    the same column dbt's ``catalogs.yml`` writes as ``catalog_type``, so the
    two sides partition every spelling identically:

    - ``glue``: a ``snowflake_catalog_integration_aws_glue``. Needs
      ``location.iam_role_arn`` (the role Snowflake assumes) and
      ``location.account`` (the AWS account id).
    - ``iceberg_rest`` (rest / iceberg_rest / lakekeeper / polaris / unity /
      nessie / bigquery): nothing yet. Their integrations authenticate with
      OAuth client secrets or bearer tokens, and this emitter's ``.tf.json``
      is credential-free by invariant, so wiring them needs a variables
      design first. Documented follow-up; ``fluid validate`` warns.
    - ``None`` (hive / jdbc / hadoop / dynamodb): nothing, ever. Snowflake
      has no catalog integration for them, and ``fluid validate`` refuses
      the contract.
    - ``built_in`` (no ``location.catalog``, ``snowflake``, or a value the
      table does not know): a ``snowflake_external_volume``. Needs a
      ``location.warehouse`` with an ``s3://`` or ``gs://`` scheme (or a
      ``bucket``, treated as S3); S3 also needs ``location.iam_role_arn``.
      ``allow_writes`` is pinned ``"true"``, which the provider requires for
      Iceberg tables using Snowflake as the catalog. An unknown value lands
      here because dbt's fallback for it is ``built_in`` too, so dbt never
      references a volume this side does not create; ``fluid validate``
      refuses the value itself.

    This used to lower the raw string and test it against a hand-kept set,
    which missed ``lakekeeper``: a Lakekeeper table got an EXTERNAL VOLUME
    and a Snowflake-managed dbt table while its streaming sink wrote to
    Lakekeeper over REST.

    An explicit ``binding.icebergConfig.properties.external_volume`` means
    "I already have a volume": dbt references it and NO resource is emitted
    here, so apply never collides with the operator's own object.

    Two exposes deriving the same volume name with DIFFERENT storage raise
    ``ValueError`` at emit time. First-expose-wins would silently route the
    second expose's data into the first one's bucket, which is a data-
    placement (and potentially a compliance-isolation) failure that must
    never be quiet.
    """
    if str(fmt or "").lower() not in _ICEBERG_FORMATS:
        return

    kind = catalog_kind_info(binding_catalog_kind(binding))

    if kind.family == FAMILY_GLUE:
        role_arn = loc.get("iam_role_arn")
        account = loc.get("account")
        if not (role_arn and account):
            return
        name = iceberg_external_volume_name(contract, binding).removesuffix("_VOL") + "_GLUE_CAT"
        key = safe_ident(f"{cid}_glue_catalog_integration")
        resources.setdefault("snowflake_catalog_integration_aws_glue", {}).setdefault(
            key,
            {
                "name": validate_ident(name),
                "enabled": True,
                "glue_aws_role_arn": str(role_arn),
                "glue_catalog_id": str(account),
            },
        )
        return

    if kind.snowflake_catalog_type != "built_in":
        # ``iceberg_rest``: secret-bearing auth, see docstring. ``None``:
        # Snowflake cannot integrate the catalog at all.
        return

    storage = iceberg_storage(contract, binding)
    if storage is None or not storage.created_by_module:
        # A volume the operator names (reference-only on the dbt side, no CREATE,
        # SNOWFLAKE_MANAGED included), or storage the module cannot build one on (an S3
        # volume needs the role Snowflake assumes). The table decides through the same
        # rule, so it never names a volume this function does not create.
        return

    # Snowflake-managed (Horizon) catalog: the EXTERNAL VOLUME path. An
    # unknown ``catalog`` value lands here too, mirroring the dbt emitter's
    # built_in fallback.
    warehouse = str(loc.get("warehouse") or "")
    base_url = ""
    provider = ""
    for scheme, provider_name in _STORAGE_PROVIDERS:
        if warehouse.startswith(scheme):
            base_url, provider = warehouse, provider_name
            break
    if not base_url and loc.get("bucket"):
        path = str(loc.get("path") or "").strip("/")
        base_url = f"s3://{loc['bucket']}/{path}" if path else f"s3://{loc['bucket']}/"
        provider = "S3"
    role_arn = loc.get("iam_role_arn")

    volume_name = iceberg_external_volume_name(contract, binding)
    storage_location: Dict[str, Any] = {
        # The provider forbids `|`, `.` and `"` in location names; the volume
        # name is validate_ident-clean so a derived suffix stays legal.
        "storage_location_name": f"{volume_name}_LOC",
        "storage_provider": provider,
        "storage_base_url": base_url,
    }
    if provider == "S3":
        storage_location["storage_aws_role_arn"] = str(role_arn)

    # Keyed per volume NAME, not per contract: several exposes sharing one
    # warehouse coalesce into one resource, and a same-name/different-storage
    # pair fails loudly instead of first-expose-wins.
    key = safe_ident(f"{cid}_vol_{volume_name}")
    volumes = resources.setdefault("snowflake_external_volume", {})
    existing = volumes.get(key)
    if existing is not None:
        if existing["storage_location"] != [storage_location]:
            raise ValueError(
                f"two Iceberg exposes derive external volume '{volume_name}' with "
                f"different storage locations ({existing['storage_location'][0]['storage_base_url']!r} "
                f"vs {storage_location['storage_base_url']!r}); set an explicit "
                "binding.icebergConfig.properties.external_volume on one of them"
            )
        return
    volumes[key] = {
        "name": volume_name,
        # Required "true" for Iceberg tables that use Snowflake as the
        # catalog; the provider's tri-state default would leave it unset.
        "allow_writes": "true",
        "comment": f"Iceberg external volume for FLUID product {contract.get('id') or cid}",
        "storage_location": [storage_location],
    }


def _cluster_by(properties: Mapping[str, Any]) -> List[str]:
    """``binding.properties.cluster_by`` → the provider's ``cluster_by`` list.

    The v2 ``snowflake_table`` resource models the clustering key as
    ``list(string)``, so the declared columns map straight across. Before this
    existed the field was read by nobody: ``apply`` reported success, the
    emitted ``main.tf.json`` carried no clustering attribute, and Snowflake's
    ``CLUSTERING_KEY`` stayed NULL — a declared physical-layout property
    silently dropped (the shipped ``examples/snowflake/smoke`` contract
    included).

    Each entry is routed through :func:`validate_ident`, the same guard every
    other identifier in this module uses, so a non-identifier clustering
    column fails loudly at emit time instead of reaching the provider. A
    non-list value (or a list of non-strings) is a contract error and raises
    for the same reason. ``snowflake_view`` has no clustering key, so views
    never reach here.
    """
    raw = properties.get("cluster_by")
    if raw in (None, "", [], ()):
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"binding.properties.cluster_by must be a list of columns, got {raw!r}")
    return [validate_ident(str(col)) for col in raw]


def _warehouse_type() -> str:
    """The type of the warehouse :func:`_emit_warehouse` writes: STANDARD, whose size and
    auto-suspend apply. Written, not left to the provider: a warehouse created without a
    type takes the account's default, and where that is ADAPTIVE the size and the
    auto-suspend are not kept (measured: no size, no auto-suspend, and the warehouse
    running). Provider 2.25 sends STANDARD itself today. One place, so a later choice of
    type per warehouse changes it here."""
    return "STANDARD"


def _emit_warehouse(
    resources: Dict[str, Any],
    loc: Mapping[str, Any],
    cid: str,
    *,
    placement: _Placement,
) -> None:
    """An ``isolated`` warehouse → a dedicated ``snowflake_warehouse``.

    Only fires when the contract explicitly declares ``containers.warehouse:
    isolated`` (or a blanket ``mode: isolated``) — the point being per-product
    cost attribution, the RFC's flagship hybrid tier: pooled database, own
    schema, own compute. A LEGACY contract's warehouse decision is neither
    OWNED nor REFERENCED, so no warehouse is emitted and today's output is
    untouched; a ``shared`` warehouse is likewise left to the platform team
    and referenced by the literal name the task / binding already carries.

    Sizing knobs are deliberately absent: ``bindingLocation`` has no size
    field (``additionalProperties: false``), and the RFC schedules warehouse
    sizing for v2. The defaults suspend aggressively so a dedicated warehouse
    does not bill while idle. The type is written too (:func:`_warehouse_type`),
    since the size and the auto-suspend apply only to the type that has them.
    """
    if not placement.warehouse_owned:
        return
    warehouse = loc.get("warehouse")
    if not warehouse:
        return
    resources.setdefault("snowflake_warehouse", {}).setdefault(
        safe_ident(f"{cid}_wh_{warehouse}"),
        {
            "name": warehouse,
            "warehouse_type": _warehouse_type(),
            "warehouse_size": "XSMALL",
            "auto_suspend": 60,
            # The v2 provider models tri-state booleans as strings.
            "auto_resume": "true",
            "initially_suspended": "true",
        },
    )


#: The parts of an object ``description`` (FLUID 0.7.6+), in the order the comment shows them.
_DESCRIPTION_PARTS = ("purpose", "usage", "limitations")


def _description_text(description: Any) -> str:
    """A description as the comment's text. A string stays as written; the object form
    ``{purpose, usage, limitations}`` becomes one labelled line per part that is set, any
    other key after them in sorted order, so the text is the same for every apply input."""
    if not isinstance(description, Mapping):
        return "" if description is None else str(description).strip()
    keys = [k for k in _DESCRIPTION_PARTS if k in description]
    keys += sorted((k for k in description if k not in _DESCRIPTION_PARTS), key=str)
    lines = []
    for key in keys:
        value = description[key]
        if value is not None and str(value).strip():
            lines.append(f"{str(key).capitalize()}: {value}")
    return "\n".join(lines)


class _ContractComment:
    """What every table comment of one module build takes from the whole contract: the
    ``FLUID contract`` section, the secret values the contract holds inline, and each comment
    once it has been through the redactor.

    All three read the whole contract, and a build writes one comment per table, so working them
    out per table made a build grow with the square of its exposes. Each is worked out on first
    use and then shared by every table of the build; the comments are the same bytes as before.

    The section is held before redaction and is never published on its own: a comment leaves
    only through :meth:`redacted`, which runs the redactor over the whole comment, the section
    included, with these secret values. Tables whose comments read the same (most of them: only
    a binding's own comment and its pool tell them apart) share that one pass.
    """

    def __init__(self, contract: Mapping[str, Any]) -> None:
        self.contract = contract
        self._redacted: Dict[str, str] = {}

    def redacted(self, text: str) -> str:
        """``text`` through the redactor with the contract's secret values, once per text."""
        done = self._redacted.get(text)
        if done is None:
            done = mask_record_text(text, self.secrets)
            self._redacted[text] = done
        return done

    @cached_property
    def section(self) -> Optional[str]:
        """The ``FLUID contract`` section, or ``None`` when the YAML is too long or fails."""
        try:
            # ``sort_keys=True`` is load-bearing, not cosmetic. This YAML is
            # written into the table COMMENT, and `tofu` diffs the COMMENT
            # attribute on every apply. The contract dict's insertion order
            # differs by apply input: a ``.fluid.yaml`` preserves author order,
            # a ``plan.json`` round-trips through the plan writer's sorted JSON,
            # so with insertion order the SAME contract produced two different
            # comment strings and alternating `apply c.yaml` / `apply plan.json`
            # re-issued ``ALTER TABLE … SET COMMENT`` forever, never converging.
            # Canonical key order makes the embedded contract byte-identical for
            # both documented inputs, so a re-apply of an unchanged product is a
            # true no-op and drift detection stays quiet.
            fluid_yaml = contract_record_yaml(self.contract, sort_keys=True)
        except Exception:  # noqa: BLE001 - best-effort, drop on yaml error
            return None
        # Snowflake's table comment is unbounded but Snowsight renders
        # long comments awkwardly; cap at ~50 KB which fits a fairly
        # large contract verbatim.
        if len(fluid_yaml) > 50_000:
            return None
        return "FLUID contract:\n```yaml\n" + fluid_yaml + "\n```"

    @cached_property
    def secrets(self) -> Tuple[str, ...]:
        """The contract's own credential literals, masked by exact value in every comment, the
        longest first: one that is part of another must not be masked before it."""
        held = {*collect_secret_values(self.contract), *contract_secrets(self.contract)}
        return tuple(sorted(held, key=lambda secret: (-len(secret), secret)))


def _build_horizon_table_comment(
    contract: Mapping[str, Any],
    *,
    pool: Optional[str] = None,
    description: Any = None,
    shared: Optional[_ContractComment] = None,
) -> str:
    """Render the markdown table COMMENT that Snowsight + DESC TABLE expose
    to analysts. Mirrors the retired ``SnowflakeHorizonRegistrar._build_payload``
    so existing reader tooling keeps working — sections in the same order
    (description → FLUID classification → FLUID contract YAML).

    ``pool`` (the packaging pool id, absent for every LEGACY contract) is
    appended to the classification section as ``fluid_pool`` so an analyst
    reading the table in Snowsight can see which platform pool it lives in.

    ``description`` is the binding's own ``properties.comment``: it describes this
    table, so when it is set it takes the place of the product's description.

    ``shared`` is the build's :class:`_ContractComment`; one made for another contract is not
    used, so the section always comes from ``contract``.
    """
    meta = contract.get("metadata") or {}
    sections: List[str] = []
    # The first of the three that has any text: an empty one does not hide the next.
    texts = (description, meta.get("description"), contract.get("description"))
    desc = next((t for t in map(_description_text, texts) if t), "")
    if desc:
        sections.append(desc)
    meta_lines: List[str] = []
    if meta.get("layer"):
        meta_lines.append(f"- fluid_layer: {meta['layer']}")
    product_type = meta.get("productType") or meta.get("product_type")
    if product_type:
        meta_lines.append(f"- fluid_product_type: {product_type}")
    if contract.get("domain"):
        meta_lines.append(f"- fluid_domain: {contract['domain']}")
    if contract.get("fluidVersion"):
        meta_lines.append(f"- fluid_version: {contract['fluidVersion']}")
    if pool:
        meta_lines.append(f"- fluid_pool: {pool}")
    if meta_lines:
        sections.append("FLUID classification:\n" + "\n".join(meta_lines))
    whole = shared if shared is not None and shared.contract is contract else None
    if whole is None:
        whole = _ContractComment(contract)
    if whole.section is not None:
        sections.append(whole.section)
    # This string is a PUBLISHED sink: it lands in main.tf.json, in the
    # OpenTofu state file, and in the live Snowflake COMMENT that every role
    # with schema access can read (SHOW TABLES / INFORMATION_SCHEMA /
    # Snowsight). The contract body is masked already, the texts above it are
    # not, so route the whole comment through the central redactor before it
    # leaves — a contract that spells a credential inline (``password:
    # hunter2`` in a connection block) must not publish it to the catalog.
    #
    # The contract's own credential literals are passed as ``extra_secrets``
    # rather than being registered process-wide: we HOLD them (they are right
    # there in the mapping), so they are masked by exact value and cannot be
    # truncated at a ``;`` / ``"`` / space inside the password the way the
    # pattern layer would. Scoping them to this call keeps one contract's
    # inline strings from altering redaction anywhere else in the run.
    return whole.redacted("\n\n".join(sections))


# Snowflake object types granted via ``on_account_object``; every other
# object type is schema-scoped (``on_schema_object``).
_ACCOUNT_LEVEL_OBJECTS = {"DATABASE", "WAREHOUSE", "INTEGRATION"}


def _object_parts(object_name: Any) -> Tuple[str, ...]:
    """The parts of a dotted object name as the provider reads them: split on the dots outside
    double quotes, each part without its quotes (``""`` inside one is a quote) and otherwise
    as written, since the provider quotes every part it is given."""
    parts: List[str] = []
    current: List[str] = []
    quoted = False
    text = str(object_name)
    i = 0
    while i < len(text):
        char = text[i]
        if char == '"':
            if quoted and text[i + 1 : i + 2] == '"':
                current.append('"')
                i += 2
                continue
            quoted = not quoted
        elif char == "." and not quoted:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
        i += 1
    parts.append("".join(current))
    return tuple(parts)


#: Object types a legacy grant names that are one relation to the contract's declarations.
_RELATION_TYPES = ("TABLE", "VIEW", "ICEBERG TABLE")


def _declared_key(object_type: str, parts: Tuple[str, ...]) -> Optional[Tuple[str, ...]]:
    """The key :data:`_Declared` holds an object by, for a legacy grant on it."""
    if object_type in _RELATION_TYPES and len(parts) == 3:
        return ("RELATION",) + parts
    if object_type == "DATABASE" and len(parts) == 1:
        return ("DATABASE",) + parts
    if object_type == "SCHEMA" and len(parts) == 2:
        return ("SCHEMA",) + parts
    return None


def _refuse_incomplete_object(at: str, grant: Mapping[str, Any], object_type: str) -> None:
    """A legacy grant that names an object type without the object, or the object without its
    type, fell through to a grant on the whole account. ``ACCOUNT`` with no object says that
    on purpose."""
    has_name = bool(grant.get("object_name"))
    if object_type == "ACCOUNT":
        if not has_name:
            return
        problem = "names object_type ACCOUNT and an object_name, and an account has no name"
        fixes: Tuple[str, ...] = (
            "For an account privilege, drop object_name; otherwise name the object's type.",
        )
    elif bool(object_type) == has_name:
        return
    else:
        named, missing = (
            ("object_type", "object_name") if object_type else ("object_name", "object_type")
        )
        problem = f"names its {named} but no {missing}, so it would be granted on the whole account"
        fixes = (
            f"Name the {missing} the privilege is for.",
            "For an account privilege, write object_type: ACCOUNT with no object_name.",
        )
    raise UnsupportedBindingError(
        "snowflake-grant-object-incomplete",
        f"{at} grants {grant.get('privilege')} to {grant.get('role')} and {problem}.",
        fixes,
    )


def _legacy_role(role: Any) -> str:
    """The role a ``security.access_control.grants[]`` entry grants to, as the provider reads
    its ``account_role_name``: its quotes off, its case kept."""
    parts = _object_parts(role)
    return parts[0] if len(parts) == 1 else str(role)


def _refuse_grant_twice(
    at: str,
    grant: Mapping[str, Any],
    object_type: str,
    parts: Tuple[str, ...],
    declared: "_Declared",
) -> None:
    """A privilege the contract's declarations already grant the role on the same object: two
    resources would hold it, and removing either would revoke it. The role is compared as the
    provider reads it (its quotes off, its case kept)."""
    key = _declared_key(object_type, parts)
    held = declared.get(key) if key else None
    role = _legacy_role(grant.get("role"))
    privilege = str(grant.get("privilege")).strip().upper()
    if held is None or privilege not in held[1].get(role, ()):
        return
    raise UnsupportedBindingError(
        "snowflake-grant-twice",
        f"{at} grants {grant.get('privilege')} on {grant.get('object_name')} to "
        f"{grant.get('role')}, which {held[0]} also grants it (accessPolicy.grants or "
        "policy.authz). Two resources would hold one privilege, and removing either would "
        "revoke it.",
        (f"Declare it once: remove it from {at}, or from the contract's access declarations.",),
    )


def _legacy_grant_deps(
    resources: Dict[str, Any], cid: str, object_type: str, parts: Tuple[str, ...]
) -> List[str]:
    """The resources a legacy grant must wait for, when this module also emits its target."""
    parts = tuple(p for p in parts if p)
    if object_type in _ACCOUNT_LEVEL_OBJECTS:
        return _container_deps(resources, cid, parts[0]) if parts else []
    if len(parts) == 3:
        return _container_deps(resources, cid, parts[0], parts[1], table=parts[2])
    return []


def _emit_grants(
    resources: Dict[str, Any],
    contract: Mapping[str, Any],
    cid: str,
    declared: "_Declared" = MappingProxyType({}),  # type: ignore[assignment]
) -> None:
    """``security.access_control.grants[]`` → ``snowflake_grant_privileges_to_account_role``.

    Mirrors the retired native ``sf.grant.privilege`` op: each grant names an account role, a
    privilege, and the target object. Refused: a grant that names an object type without the
    object, or the object without its type (:func:`_refuse_incomplete_object`), and a privilege
    the contract's access declarations already grant the role on the same object
    (:func:`_refuse_grant_twice`).
    """
    access = (contract.get("security") or {}).get("access_control") or {}
    for index, grant in enumerate(access.get("grants") or []):
        if not isinstance(grant, Mapping):
            continue
        role = grant.get("role")
        privilege = grant.get("privilege")
        if not (role and privilege):
            continue
        object_type = str(grant.get("object_type") or "").strip().upper()
        object_name = grant.get("object_name")
        at = f"security.access_control.grants[{index}]"
        _refuse_incomplete_object(at, grant, object_type)
        body: Dict[str, Any] = {"account_role_name": role, "privileges": [privilege]}
        if object_type and object_name:
            block = (
                "on_account_object" if object_type in _ACCOUNT_LEVEL_OBJECTS else "on_schema_object"
            )
            body[block] = {"object_type": object_type, "object_name": object_name}
            parts = _object_parts(object_name)
            _refuse_grant_twice(at, grant, object_type, parts, declared)
            # Order the grant after the object it targets when this module
            # also emits it — a schema-qualified name is ``db.schema.object``.
            deps = _legacy_grant_deps(resources, cid, object_type, parts)
            if deps:
                body["depends_on"] = deps
        else:
            body["on_account"] = True
        name = safe_ident(
            f"{cid}_grant_{role}_{privilege}_{object_name or object_type or 'account'}"
        )
        _claim_unless_governed(
            resources.setdefault("snowflake_grant_privileges_to_account_role", {}), name, body
        )


def _record_declared(
    declared: "_Declared", where: str, loc: Mapping[str, Any], emitted: "_Emitted", spec: Any
) -> None:
    """Add what ``spec`` grants on ``emitted`` (and the ``USAGE`` on the containers this module
    owns, which ``emit_governance`` grants with it) to ``declared``."""
    database, schema = loc.get("database"), loc.get("schema")
    if not (database and schema):
        return
    for grant in spec.grants:
        held = [(("RELATION", str(database), str(schema), str(emitted.name)), grant.privileges)]
        if emitted.db_key is not None:
            held.append((("DATABASE", str(database)), ("USAGE",)))
        if emitted.sc_key is not None:
            held.append((("SCHEMA", str(database), str(schema)), ("USAGE",)))
        for key, privileges in held:
            roles = declared.setdefault(key, (where, {}))[1]
            roles.setdefault(grant.role, set()).update(privileges)


def _emit_governance(
    resources: Dict[str, Any],
    contract: Mapping[str, Any],
    exposure: Mapping[str, Any],
    index: int,
    cid: str,
    emitted: Optional[_Emitted],
    fmt: Any,
    claimed: Dict[str, Tuple[str, bool]],
    granted: Optional["_Declared"] = None,
) -> None:
    """The expose's grants, column masks and row filter (:mod:`snowflake_governance`).

    Compiled for every Snowflake expose, so what Snowflake cannot express is refused even when
    no relation is written (a view with no body). ``claimed`` holds, for each relation an
    earlier expose wrote, that expose and whether it declares access: a second expose on the
    same relation would replace the first one's policies, so it is refused.
    """
    binding = exposure.get("binding") or {}
    is_table = (
        emitted is not None
        and emitted.kind == "snowflake_table"
        and str(fmt or "").lower() not in _ICEBERG_FORMATS
    )
    spec = snowflake_governance.compile_governance(
        contract,
        exposure,
        index,
        columns=_governance_columns(exposure),
        table=emitted.name if emitted else str((binding.get("location") or {}).get("table") or ""),
        is_table=is_table,
    )
    where = f"exposes[{_expose_id(exposure) or index}]"
    if emitted is None:
        if spec.grants:
            raise snowflake_governance.unprovisioned_refusal(exposure, index, spec)
        return
    _claim_relation(claimed, binding.get("location"), where, spec.empty)
    if spec.empty:
        return
    if granted is not None:
        _record_declared(granted, where, binding.get("location") or {}, emitted, spec)
    snowflake_governance.emit_governance(
        resources,
        spec,
        cid=cid,
        kind=emitted.kind,
        key=emitted.key,
        database=emitted.database,
        schema=emitted.schema,
        db_key=emitted.db_key,
        sc_key=emitted.sc_key,
    )


def _governance_columns(exposure: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """The expose's ``(column, Snowflake type)`` pairs, in declared order."""
    schema_cols = (exposure.get("contract") or {}).get("schema") or []
    return [
        (str(col.get("name")), _sf_type(col.get("type")))
        for col in schema_cols
        if isinstance(col, Mapping) and col.get("name")
    ]


def _role_checks(contract: Mapping[str, Any]) -> Dict[str, Any]:
    """:func:`snowflake_governance.role_checks` for every role the contract names."""
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    return snowflake_governance.role_checks(cid, _named_roles(contract))


def _named_roles(contract: Mapping[str, Any]) -> set[str]:
    """Every role the module grants to, or whose reads a mask or row filter covers: the roles
    of what :func:`_emit_governance` compiles for each Snowflake expose, and of each
    ``security.access_control.grants[]`` entry :func:`_emit_grants` writes. A contract the
    emitter refuses is refused by :meth:`SnowflakeIacPlugin.emit` first."""
    roles: set[str] = set()
    for index, exposure in enumerate(contract.get("exposes") or []):
        binding = exposure.get("binding") or {}
        if not is_cloud(binding, "snowflake"):
            continue
        spec = snowflake_governance.compile_governance(
            contract,
            exposure,
            index,
            columns=_governance_columns(exposure),
            table=str((binding.get("location") or {}).get("table") or ""),
        )
        roles.update(spec.roles)
    access = (contract.get("security") or {}).get("access_control") or {}
    for grant in access.get("grants") or []:
        if isinstance(grant, Mapping) and grant.get("role") and grant.get("privilege"):
            roles.add(_legacy_role(grant["role"]))
    return roles


def _claim_relation(
    claimed: Dict[str, Tuple[str, bool]], location: Any, here: str, empty: bool
) -> None:
    """Record that ``here`` writes the relation at ``location`` and whether it declares access
    (``empty`` is false). A second expose on the same relation would replace the first one's
    policies when either declares access, so it is refused."""
    identity = _relation_identity(location)
    if identity is None:
        return
    earlier = claimed.get(identity)
    if earlier is not None and (not empty or earlier[1]):
        raise snowflake_governance.shared_table_refusal(here, earlier[0])
    if earlier is None or not empty:
        claimed[identity] = (here, not empty)


def _emit_from_actions(
    resources: Dict[str, Any], actions: Iterable[Mapping[str, Any]], cid: str
) -> None:
    """Translate the planner's structured ``sf.*.ensure`` ops into resources.

    The planner has already resolved each contract section (``streams[]`` /
    ``views[]`` / ``orchestration.tasks[]``) into a flat action carrying
    explicit ``database`` / ``schema`` names. Raw-SQL ops (``sf.sql.execute``
    — masking / row-access policy DDL, embedded SQL) have no declarative
    form and are intentionally skipped (the R8 boundary).
    """
    # `sf.task.resume` flips an already-created task's `started` state;
    # collect the resumed names so the task body can carry it directly.
    resumed = {
        action.get("name")
        for action in actions or []
        if isinstance(action, Mapping) and action.get("op") == "sf.task.resume"
    }
    for action in actions or []:
        if not isinstance(action, Mapping):
            continue
        op = action.get("op")
        if op == "sf.stream.ensure":
            _emit_planned_stream(resources, action, cid)
        elif op == "sf.task.ensure":
            _emit_planned_task(resources, action, cid, started=action.get("name") in resumed)
        elif op in ("sf.view.ensure", "sf.view.materialized.ensure"):
            _emit_planned_view(resources, action, cid)
        elif op == "sf.procedure.ensure":
            _emit_planned_procedure(resources, action, cid)
        elif op == "sf.udf.ensure":
            _emit_planned_function(resources, action, cid)
    _order_task_graphs(resources)


def _order_task_graphs(resources: Dict[str, Any]) -> None:
    """Make the tasks that run after one another wait for each other, one at a time, each after
    the tasks it runs after (named by ``DATABASE.SCHEMA.NAME``, or by a name in its own schema).

    Snowflake changes a task of a graph only while the graph's root is suspended, so for each
    task the provider suspends the root and starts it again. Two tasks of one graph changed at
    once (the marker is written on every task) would meet a root the other one has started, and
    a task cannot be created after one that is not there yet. Tasks that share a root the module
    does not write are one graph too. With a cycle none is ordered: Snowflake refuses it."""
    from graphlib import CycleError, TopologicalSorter
    from itertools import pairwise

    tasks = resources.get("snowflake_task") or {}
    placed = {key: (str(body["database"]), str(body["schema"])) for key, body in tasks.items()}
    keys = {(*placed[key], str(body["name"])): key for key, body in tasks.items()}
    graph: Dict[Any, List[Any]] = {}
    for key, body in tasks.items():
        for name in body.get("after") or []:
            parts = _object_parts(name)
            path = parts if len(parts) == 3 else (*placed[key], str(name))
            graph.setdefault(key, []).append(keys.get(path, path))
    try:
        order = [key for key in TopologicalSorter(graph).static_order() if key in tasks]
    except CycleError:
        return
    for earlier, key in pairwise(order):
        waits = tasks[key].setdefault("depends_on", [])
        waits.append(f"snowflake_task.{earlier}")


def _emit_planned_stream(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``sf.stream.ensure`` → ``snowflake_stream_on_table`` (a CDC stream)."""
    name = action.get("name")
    database = action.get("database")
    schema = action.get("schema")
    source = action.get("source_table")
    if not (name and database and schema and source):
        return
    body: Dict[str, Any] = {
        "name": name,
        "database": database,
        "schema": schema,
        "table": f'"{database}"."{schema}"."{source}"',
    }
    if action.get("append_only"):
        # The v2 provider models tri-state booleans as strings.
        body["append_only"] = "true"
    deps = _container_deps(resources, cid, database, schema, table=source)
    if deps:
        body["depends_on"] = deps
    res = safe_ident(f"{cid}_stream_{database}_{schema}_{name}")
    resources.setdefault("snowflake_stream_on_table", {})[res] = body


def _emit_planned_task(
    resources: Dict[str, Any], action: Mapping[str, Any], cid: str, *, started: bool
) -> None:
    """``sf.task.ensure`` → ``snowflake_task`` (scheduled SQL). A task with no database or
    schema to be created in is refused, not left out (``snowflake_tasks.placement_refusal``)."""
    name = action.get("name")
    database = action.get("database")
    schema = action.get("schema")
    sql = action.get("sql")
    if not (name and sql):
        return
    refusal = snowflake_tasks.placement_refusal(action)
    if refusal is not None:
        raise refusal
    body: Dict[str, Any] = {
        "name": name,
        "database": database,
        "schema": schema,
        "sql_statement": sql,
        # `sf.task.resume` (auto-resume) → the task ships started.
        "started": started,
    }
    warehouse = action.get("warehouse")
    if warehouse:
        body["warehouse"] = warehouse
    schedule = action.get("schedule")
    if schedule:
        body["schedule"] = _task_schedule(schedule, name)
    after = [str(dep) for dep in action.get("after") or [] if dep]
    if after:
        body["after"] = after
    deps = _container_deps(resources, cid, database, schema)
    if deps:
        body["depends_on"] = deps
    res = safe_ident(f"{cid}_task_{database}_{schema}_{name}")
    resources.setdefault("snowflake_task", {})[res] = body


def _emit_planned_view(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``sf.view.ensure`` / ``sf.view.materialized.ensure`` → ``snowflake_view``.

    A ``views[]`` view is distinct from an ``exposes[]`` view (emitted by
    the binding walk above). Materialized views fall back to a plain view —
    ``snowflake_materialized_view`` needs a warehouse the action does not
    carry; the ``secure`` flag is preserved.
    """
    name = action.get("name")
    database = action.get("database")
    schema = action.get("schema")
    query = action.get("query")
    if not (name and database and schema and query):
        return
    body: Dict[str, Any] = {
        "name": name,
        "database": database,
        "schema": schema,
        "statement": query,
    }
    if action.get("secure"):
        body["is_secure"] = "true"
    deps = _container_deps(resources, cid, database, schema)
    if deps:
        body["depends_on"] = deps
    res = safe_ident(f"{cid}_view_{database}_{schema}_{name}")
    resources.setdefault("snowflake_view", {})[res] = body


def _sf_arguments(parameters: Iterable[Any]) -> List[Dict[str, str]]:
    """Map a planner ``parameters`` list to v2 ``arguments`` blocks.

    Defensive — the ``build.procedures`` / ``udfs`` contract section is
    informal; a parameter that does not yield both a name and a type is
    skipped rather than emitted malformed.
    """
    args: List[Dict[str, str]] = []
    for param in parameters or []:
        if not isinstance(param, Mapping):
            continue
        name = param.get("name") or param.get("arg_name")
        dtype = param.get("type") or param.get("data_type") or param.get("arg_data_type")
        if name and dtype:
            args.append({"arg_name": str(name), "arg_data_type": str(dtype)})
    return args


def _emit_planned_procedure(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``sf.procedure.ensure`` → ``snowflake_procedure_sql`` (SQL procedures only).

    Non-SQL procedures (Python / Java / Scala) need runtime / handler /
    package config the contract does not carry — they are skipped.
    """
    if str(action.get("language", "SQL")).strip().upper() != "SQL":
        return
    name = action.get("name")
    database = action.get("database")
    schema = action.get("schema")
    body = action.get("body")
    if not (name and database and schema and body):
        return
    res = safe_ident(f"{cid}_proc_{database}_{schema}_{name}")
    proc: Dict[str, Any] = {
        "name": name,
        "database": database,
        "schema": schema,
        "arguments": _sf_arguments(action.get("parameters")),
        # FLUID `build.procedures` carries no return type; a SQL procedure
        # conventionally returns a status string.
        "return_type": "VARCHAR",
        "procedure_definition": body,
    }
    deps = _container_deps(resources, cid, database, schema)
    if deps:
        proc["depends_on"] = deps
    resources.setdefault("snowflake_procedure_sql", {})[res] = proc


def _emit_planned_function(resources: Dict[str, Any], action: Mapping[str, Any], cid: str) -> None:
    """``sf.udf.ensure`` → ``snowflake_function_sql`` (SQL UDFs only)."""
    if str(action.get("language", "SQL")).strip().upper() != "SQL":
        return
    name = action.get("name")
    database = action.get("database")
    schema = action.get("schema")
    body = action.get("body")
    if not (name and database and schema and body):
        return
    res = safe_ident(f"{cid}_udf_{database}_{schema}_{name}")
    function: Dict[str, Any] = {
        "name": name,
        "database": database,
        "schema": schema,
        "arguments": _sf_arguments(action.get("parameters")),
        "return_type": str(action.get("return_type") or "VARCHAR"),
        "function_definition": body,
    }
    deps = _container_deps(resources, cid, database, schema)
    if deps:
        function["depends_on"] = deps
    resources.setdefault("snowflake_function_sql", {})[res] = function


_SIGNATURE_RE = re.compile(r"^\s*\((.*?)\)\s*RETURNS\s+(.+?)\s*$", re.IGNORECASE | re.DOTALL)


def _parse_policy_signature(
    signature: Any, default_return: str
) -> Tuple[List[Dict[str, str]], str]:
    """Parse ``(name TYPE, ...) RETURNS TYPE`` into ``(arguments, return_type)``."""
    arguments: List[Dict[str, str]] = []
    return_type = default_return
    match = _SIGNATURE_RE.match(str(signature or ""))
    if match:
        return_type = match.group(2).strip() or default_return
        for part in match.group(1).split(","):
            tokens = part.split()
            if len(tokens) >= 2:
                arguments.append({"name": tokens[0], "type": " ".join(tokens[1:])})
    if not arguments:
        arguments = [{"name": "val", "type": "VARCHAR"}]
    return arguments, return_type


#: Snowflake object type of each emitted resource that can carry a tag. A resource type
#: missing here is not tagged: a masking policy, a grant or a function has no tag to carry, and
#: a database or schema is shared between products, so a tag on it would name whichever product
#: applied last (the tables, views and tasks inside it carry the keys).
_TAGGABLE_OBJECT_TYPES = (
    ("snowflake_warehouse", "WAREHOUSE"),
    ("snowflake_table", "TABLE"),
    # Snowflake refuses ALTER TABLE ... SET TAG on an Iceberg table.
    ("snowflake_iceberg_table", "ICEBERG TABLE"),
    ("snowflake_view", "VIEW"),
    ("snowflake_task", "TASK"),
    ("snowflake_stream_on_table", "STREAM"),
)


def _tag_home(resources: Dict[str, Any]) -> Optional[Tuple[Any, Any, List[str], str]]:
    """``(database, schema, depends_on, schema key)`` the object tags are created in.

    The first schema this module creates itself. Tags have fixed names, so a schema that
    another product also uses (a pooled or referenced one) is never their home: two products
    would declare the same tag object, and the second apply would fail. ``None`` when the
    module owns no schema: such a product's objects carry no tags.
    """
    for key, body in sorted(resources.get("snowflake_schema", {}).items()):
        if body.get("database") and body.get("name"):
            return body["database"], tofu_ref(f"snowflake_schema.{key}.name"), [], key
    return None


def _emit_attribution(resources: Dict[str, Any], contract: Mapping[str, Any], cid: str) -> None:
    """The object tags (``snowflake_tags``): the cost-attribution keys, and the contract's
    labels, classification and lineage, on every taggable object emitted above."""
    snowflake_tags.emit_tags(resources, contract, cid, _tag_home(resources), _TAGGABLE_OBJECT_TYPES)


def _emit_policies(
    resources: Dict[str, Any], contract: Mapping[str, Any], cid: str, loc: Mapping[str, Any]
) -> None:
    """``security.policies.{masking,row_access}[]`` → ``snowflake_*_policy``."""
    database = loc.get("database")
    schema = loc.get("schema")
    if not (database and schema):
        # Policies are schema-scoped — with no home schema, skip them.
        return
    policies = (contract.get("security") or {}).get("policies") or {}
    for policy in policies.get("masking") or []:
        if isinstance(policy, Mapping):
            _emit_masking_policy(resources, policy, cid, database, schema)
    for policy in policies.get("row_access") or []:
        if isinstance(policy, Mapping):
            _emit_row_access_policy(resources, policy, cid, database, schema)


def _claim_unless_governed(section: Dict[str, Any], key: str, body: Dict[str, Any]) -> None:
    """``section[key] = body``, refused when the key holds what the contract's access
    declarations derived: two names of the contract author's making must not leave a declared
    mask, filter or grant unapplied."""
    if snowflake_governance.is_governed(section.get(key)):
        raise snowflake_governance.governed_clash(key)
    section[key] = body


def _emit_masking_policy(
    resources: Dict[str, Any], policy: Mapping[str, Any], cid: str, database: str, schema: str
) -> None:
    """A named masking policy → ``snowflake_masking_policy``."""
    name = policy.get("name")
    body = policy.get("body")
    if not (name and body):
        return
    arguments, return_type = _parse_policy_signature(policy.get("signature"), "VARCHAR")
    res = safe_ident(f"{cid}_masking_{database}_{schema}_{name}")
    masking: Dict[str, Any] = {
        "name": name,
        "database": database,
        "schema": schema,
        "argument": arguments,
        "body": body,
        "return_data_type": return_type,
    }
    deps = _container_deps(resources, cid, database, schema)
    if deps:
        masking["depends_on"] = deps
    _claim_unless_governed(resources.setdefault("snowflake_masking_policy", {}), res, masking)


def _emit_row_access_policy(
    resources: Dict[str, Any], policy: Mapping[str, Any], cid: str, database: str, schema: str
) -> None:
    """A named row-access policy → ``snowflake_row_access_policy``."""
    name = policy.get("name")
    body = policy.get("condition")
    if not (name and body):
        return
    arguments, _ = _parse_policy_signature(policy.get("signature"), "BOOLEAN")
    res = safe_ident(f"{cid}_rowaccess_{database}_{schema}_{name}")
    row_access: Dict[str, Any] = {
        "name": name,
        "database": database,
        "schema": schema,
        "argument": arguments,
        "body": body,
    }
    deps = _container_deps(resources, cid, database, schema)
    if deps:
        row_access["depends_on"] = deps
    _claim_unless_governed(resources.setdefault("snowflake_row_access_policy", {}), res, row_access)


def _expose_view_statement(loc: Mapping[str, Any]) -> Optional[str]:
    """The explicit SELECT body an ``exposes[]`` view binding carries, if any.

    Returns ``None`` when the contract supplies no body — the caller then
    leaves the view unprovisioned rather than inventing one.
    """
    for key in _VIEW_BODY_KEYS:
        value = loc.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None
