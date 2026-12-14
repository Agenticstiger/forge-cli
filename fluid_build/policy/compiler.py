# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from typing import Any, Dict, Iterable, List, Mapping, Tuple

from ._common import iter_exposes

SAFE_BQ_PERMS = {
    "readData": ["roles/bigquery.dataViewer"],
    "readMetadata": ["roles/bigquery.metadataViewer"],
    "manage": ["roles/bigquery.dataOwner"],  # tighten in prod
}
SAFE_GCS_PERMS = {
    "readData": ["roles/storage.objectViewer"],
    "readMetadata": ["roles/storage.legacyBucketReader"],
    "manage": ["roles/storage.objectAdmin"],  # tighten in prod
}

# AWS permission mappings
SAFE_S3_PERMS = {
    "readData": ["s3:GetObject", "s3:ListBucket"],
    "readMetadata": ["s3:ListBucket", "s3:GetBucketLocation"],
    "manage": ["s3:PutObject", "s3:DeleteObject", "s3:GetObject", "s3:ListBucket"],
}
SAFE_GLUE_PERMS = {
    "readData": [
        "glue:GetTable",
        "glue:GetDatabase",
        "athena:StartQueryExecution",
        "athena:GetQueryResults",
    ],
    "readMetadata": ["glue:GetTable", "glue:GetDatabase"],
    "manage": ["glue:CreateTable", "glue:UpdateTable", "glue:DeleteTable"],
}

# Snowflake permission mappings
SAFE_SNOWFLAKE_PERMS = {
    "readData": ["SELECT"],
    "readMetadata": ["USAGE"],
    "manage": ["INSERT", "UPDATE", "DELETE", "SELECT"],
}

#: The Snowflake privileges that change data, by the permission that names each.
#: Snowflake grants every one on its own, so a grant carries only those its
#: permissions name; ``write`` names all three, as the Permifrost project
#: reads it (MIT licence).
_SNOWFLAKE_CHANGE_PRIVILEGES = {
    "insert": ("INSERT",),
    "update": ("UPDATE",),
    "delete": ("DELETE",),
    "write": ("INSERT", "UPDATE", "DELETE"),
}


def snowflake_table_privileges(permissions: Iterable[Any]) -> List[str]:
    """The Snowflake privileges an ``accessPolicy`` grant's permissions compile to.

    The one map from permissions to Snowflake table privileges: policy compile
    writes it into each Snowflake binding, and whatever applies or verifies those
    bindings reads it from there. ``INSERT``, ``UPDATE`` and ``DELETE`` come only
    from a permission that names them, in that order, then ``SELECT``, which
    every Snowflake grant carries, as it always has (Snowflake refuses an
    ``UPDATE`` by a role without it). Any of ``write``, ``insert``, ``update`` or
    ``delete`` used to bring all three, so a grant to read, insert and update
    could also delete. A pure function of the permissions:

    =====================  ==============================
    permission             privileges it adds
    =====================  ==============================
    read, select, query    SELECT
    insert                 INSERT, SELECT
    update                 UPDATE, SELECT
    delete                 DELETE, SELECT
    write                  INSERT, UPDATE, DELETE, SELECT
    admin, manage, create  SELECT
    =====================  ==============================

    ``tests/test_policy_compiler.py::TestSnowflakePrivileges`` pins the table.
    """
    named = {p for p in _permission_list(permissions) if isinstance(p, str)}
    changes = [
        privilege
        for privilege in ("INSERT", "UPDATE", "DELETE")
        if any(privilege in _SNOWFLAKE_CHANGE_PRIVILEGES.get(p, ()) for p in named)
    ]
    return changes + SAFE_SNOWFLAKE_PERMS["readData"]


def _permission_list(permissions: Any) -> List[Any]:
    """A grant's ``permissions`` as a list, for the messages and checks that read it before
    the schema has vetted the contract: a string is one permission, anything that is not a
    list (``null`` included) is none."""
    if isinstance(permissions, str):
        return [permissions]
    if isinstance(permissions, (list, tuple, set, frozenset)):
        return list(permissions)
    return []


#: The message for a contract with no grants. It stays in ``warnings`` (and
#: so in ``bindings.json``), but it reports a legitimate no-op, not a grant
#: left unenforced, so ``fluid policy compile`` / ``apply`` do not show it as
#: a WARNING.
NO_GRANTS = "No grants found in accessPolicy"


def compile_policy(contract: dict) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Compile accessPolicy from contract into provider IAM bindings.

    Reads binding.platform from the contract schema to determine the
    provider and generate appropriate bindings.  The provider and project
    are embedded in the output so downstream tools (policy-apply) don't
    need separate flags. An Iceberg expose is granted where its catalog
    lives: Glue grants only for a Glue-cataloged table (see
    :func:`_compile_catalog_managed_iceberg` for every other catalog); a
    Snowflake Iceberg table in Glue is granted in Snowflake too
    (:func:`_compile_snowflake_glue_iceberg`).
    Each grant compiles onto the exposes its ``resources`` name, and only
    those (:func:`_covered_exposes`).

    Returns:
        (bindings, warnings) where bindings is a list of IAM binding dicts
    """
    bindings = []
    warnings = []
    grants = (contract.get("accessPolicy") or {}).get("grants", [])

    # A Lakekeeper table is granted in Lakekeeper, from every surface that
    # declares access to it (``exposes[].policy.authz`` too, which needs no
    # accessPolicy), so it compiles on its own; see ``policy/lakekeeper.py``.
    lakekeeper_bindings, lakekeeper_warnings = _compile_lakekeeper(contract)

    if not grants:
        warnings.append(NO_GRANTS)
        return lakekeeper_bindings, warnings + lakekeeper_warnings

    exposes = iter_exposes(contract)
    for g in grants:
        principal = g.get("principal")
        if not principal:
            warnings.append("Grant missing principal, skipping")
            continue

        permissions = g.get("permissions", ["read"])

        for exp in _covered_exposes(g, principal, exposes, warnings):
            binding = exp.get("binding", {})
            platform = binding.get("platform", "")
            fmt = binding.get("format", "")
            loc = binding.get("location", {})

            if platform == "gcp" or fmt in ("bigquery_table", "gcs_parquet_files", "gcs_file"):
                _compile_gcp_bindings(bindings, fmt, loc, principal, permissions)
            elif not _glue_cataloged(binding):
                _compile_catalog_managed_iceberg(
                    bindings, warnings, exp, binding, principal, permissions
                )
            elif _is_iceberg_on(binding, "confluent"):
                _compile_tableflow_bindings(
                    bindings, warnings, exp, fmt, loc, principal, permissions
                )
            elif _is_iceberg_on(binding, "snowflake"):
                _compile_snowflake_glue_iceberg(
                    bindings, warnings, exp, fmt, loc, principal, permissions
                )
            elif platform == "aws" or fmt in ("s3_file", "iceberg", "parquet"):
                _compile_aws_bindings(bindings, fmt, loc, principal, permissions)
            elif platform == "snowflake" or fmt == "snowflake_table":
                _compile_snowflake_bindings(bindings, fmt, loc, principal, permissions)
            else:
                message = f"Unsupported platform/format: {platform}/{fmt}"
                if platform == "kafka" or fmt == "kafka_topic":
                    message += (
                        f" (expose {exp.get('exposeId')!r}: nothing applies a grant on a Kafka "
                        "topic, so the broker's own ACLs decide who may read it)"
                    )
                warnings.append(message)

    if not bindings and not lakekeeper_bindings:
        warnings.append("No IAM bindings generated from contract")

    return bindings + lakekeeper_bindings, warnings + lakekeeper_warnings


def _covered_exposes(
    grant: Mapping[str, Any],
    principal: Any,
    exposes: List[Dict[str, Any]],
    warnings: List[str],
) -> List[Dict[str, Any]]:
    """The exposes a grant's ``resources`` name: the only ones it compiles onto.

    Read by :func:`~fluid_build.providers._access_grants.read_grant_scope`, in the
    shapes the Databricks emitter and ``policy/lakekeeper.py`` place: no ``resources``,
    ``$.exposes`` or ``$.exposes[*]`` is every expose, and
    ``$.exposes[?(@.exposeId=='<id>')]`` is that expose. Every grant used to compile
    onto every expose, so ``bindings.json`` listed a grant scoped to one table on all
    of them.

    A scope with any other resource could cover any expose, so the grant covers none,
    with a warning that names the resource. An ``exposeId`` that no expose has is a
    warning too: the grant would compile to nothing there, silently.
    """
    # Imported where used, as the routing helpers below import theirs, so this module
    # stays cheap to import.
    from ..providers._access_grants import read_grant_scope

    resources = grant.get("resources")
    scope = read_grant_scope(resources)
    if isinstance(resources, list) and not resources:
        warnings.append(
            f"Grant to {principal} has an empty resources list, which names no expose, so no "
            "binding was compiled for it. Name the exposes it is for, or drop resources to "
            "grant it on every expose."
        )
        return []
    if scope.unevaluable:
        warnings.append(
            f"Grant to {principal} names resources {list(scope.unevaluable)}, which are not "
            "$.exposes[*] or $.exposes[?(@.exposeId=='<id>')]. It could cover any expose, so "
            "no binding was compiled for it. Scope the grant to exposes by id, or drop "
            "resources to grant it on every expose."
        )
        return []
    unknown = sorted(scope.expose_ids - {str(exp.get("exposeId")) for exp in exposes})
    if unknown:
        warnings.append(
            f"Grant to {principal} is scoped to exposeId {', '.join(repr(i) for i in unknown)}, "
            "which no expose of this contract has, so no binding was compiled there. "
            "Correct the exposeId in resources, or remove that resource."
        )
    return [exp for exp in exposes if scope.covers(exp.get("exposeId"))]


def _compile_lakekeeper(contract) -> Tuple[List[Dict[str, Any]], List[str]]:
    """The Lakekeeper bindings and warnings, ``([], [])`` without a Lakekeeper table."""
    from .lakekeeper import compile_lakekeeper_bindings, is_lakekeeper_binding

    exposes = [exp for exp in iter_exposes(contract) if is_lakekeeper_binding(exp.get("binding"))]
    if not exposes:
        return [], []
    return compile_lakekeeper_bindings(contract, exposes)


def _compile_gcp_bindings(bindings, fmt, loc, principal, permissions):
    """Generate GCP IAM bindings."""
    if fmt == "bigquery_table":
        dataset = loc.get("dataset")
        project = loc.get("project")
        if dataset:
            perm_key = (
                "manage"
                if any(p in permissions for p in ("write", "insert", "update", "delete"))
                else "readData"
            )
            bindings.append(
                {
                    "provider": "gcp",
                    "resource_type": "bigquery.dataset",
                    "resource_id": f"{project}.{dataset}" if project else dataset,
                    "project": project,
                    "dataset": dataset,
                    "principal": principal,
                    "roles": SAFE_BQ_PERMS.get(perm_key, SAFE_BQ_PERMS["readData"]),
                }
            )
    elif fmt in ("gcs_parquet_files", "gcs_file"):
        bucket = loc.get("bucket")
        if bucket:
            perm_key = (
                "manage"
                if any(p in permissions for p in ("write", "insert", "update", "delete"))
                else "readData"
            )
            bindings.append(
                {
                    "provider": "gcp",
                    "resource_type": "gcs.bucket",
                    "resource_id": bucket,
                    "bucket": bucket,
                    "principal": principal,
                    "roles": SAFE_GCS_PERMS.get(perm_key, SAFE_GCS_PERMS["readData"]),
                }
            )


def _glue_cataloged(binding) -> bool:
    """Is this expose's table registered in AWS Glue?

    True for every non-Iceberg format and for an Iceberg table whose catalog
    is Glue (named, or the AWS default). The format check used to be enough
    on its own: every ``iceberg`` expose was routed to the AWS compiler, so a
    Lakekeeper table, a Snowflake-managed table and a ``platform: local``
    table each got a ``glue.table`` grant on a Glue table that does not
    exist. Reads the classification every emitter shares, imported lazily so
    this module stays cheap to import.
    """
    from ..providers._iceberg_catalog import is_glue_cataloged

    if not isinstance(binding.get("location") or {}, dict):
        return True  # malformed: keep the historic routing, schema reports it
    return is_glue_cataloged(binding)


def _compile_catalog_managed_iceberg(bindings, warnings, exp, binding, principal, permissions):
    """Compile an Iceberg expose whose catalog is not AWS Glue.

    The catalog owns the table, so the table-level grant belongs to the
    catalog's own access control (Snowflake RBAC for a Snowflake-managed
    table; Lakekeeper / Polaris / Unity authorization for a REST catalog).
    Snowflake RBAC is compiled here, for an expose bound to Snowflake. A grant
    this compiler cannot express is reported as a warning, the same channel as
    an unsupported platform, never dropped: a contract that reads as "principal
    X may read this table" must not compile to silence.

    On AWS the bucket the binding names is still the table's storage, so its
    S3 statement is emitted; the Glue statement is not. Not for a table Snowflake
    manages: a bucket grant there would reach its files around Snowflake's own
    access control, row access and masking.
    """
    from ..iac.provider_match import canonical_cloud
    from ..providers._iceberg_catalog import (
        FAMILY_SNOWFLAKE_MANAGED,
        binding_catalog_kind,
        catalog_kind_info,
    )

    kind = binding_catalog_kind(binding)
    fmt = binding.get("format", "")
    loc = binding.get("location") or {}
    cloud = canonical_cloud(binding.get("platform"))
    snowflake_managed = catalog_kind_info(kind).family == FAMILY_SNOWFLAKE_MANAGED
    expose_id = exp.get("exposeId") or exp.get("id") or "?"
    perms = _permission_list(permissions)

    granted = cloud == "snowflake" and _compile_snowflake_table_grant(
        bindings, warnings, expose_id, fmt, loc, principal, permissions
    )
    if cloud == "aws" and not snowflake_managed:
        _compile_aws_bindings(bindings, fmt, loc, principal, permissions, glue=False)

    if snowflake_managed and cloud != "snowflake":
        warnings.append(
            f"Iceberg expose '{expose_id}' is managed by Snowflake (catalog '{kind}') but bound "
            f"to platform '{binding.get('platform')}', whose location names no Snowflake table, "
            f"so no Snowflake grant was compiled for {principal} {perms}. Bind it to platform "
            "snowflake with location.database, schema and table."
        )
    if snowflake_managed or kind == "lakekeeper":
        # Lakekeeper's own grants are compiled by :func:`_compile_lakekeeper`,
        # which warns for whatever it cannot grant there.
        return
    if granted:
        warnings.append(
            f"Iceberg expose '{expose_id}' is cataloged in '{kind}': the Snowflake grant "
            f"compiled for {principal} covers Snowflake readers only. Enforce {perms} for "
            f"every other engine in the '{kind}' catalog's own access control."
        )
    elif cloud != "snowflake":  # without a database, that is already reported
        warnings.append(
            f"Iceberg expose '{expose_id}' is cataloged in '{kind}', not AWS Glue, so no "
            f"table grant was compiled for {principal} {perms}. Enforce it in the "
            f"'{kind}' catalog's own access control."
        )


def _compile_snowflake_table_grant(
    bindings, warnings, expose_id, fmt, loc, principal, permissions
) -> bool:
    """The Snowflake grant on an Iceberg expose's table: whether one was compiled.

    Without ``location.database`` there is no table to grant on, which used to
    compile to nothing, silently (any sibling expose's binding hid it from the
    "No IAM bindings" warning), so it is reported for the expose.
    """
    before = len(bindings)
    _compile_snowflake_bindings(bindings, fmt, loc, principal, permissions)
    if len(bindings) > before:
        return True
    warnings.append(
        f"Iceberg expose '{expose_id}' names no binding.location.database, so no Snowflake "
        f"grant was compiled for {principal} {_permission_list(permissions)}. Set location.database, "
        "schema and table to the table's place in Snowflake."
    )
    return False


def _compile_snowflake_glue_iceberg(bindings, warnings, exp, fmt, loc, principal, permissions):
    """Compile a Snowflake Iceberg table whose catalog is AWS Glue.

    Snowflake readers are granted in Snowflake: Snowflake reaches Glue through
    its catalog integration's own IAM role, so they need no Glue grant. Every
    other engine reads the table through Glue, so the grant also compiles to a
    Glue table grant, in the Glue database the table is in: ``glue_database``,
    else ``database``, as the dbt catalogs config names it
    (``engines/dbt/catalogs_yml.py``). The bucket, when the binding names it, is
    the table's storage. The table used to get only an AWS grant, on a Glue
    table named after the Snowflake database. The binding's region is the
    Snowflake account's, not the Glue catalog's, so the AWS grants carry none.
    """
    expose_id = exp.get("exposeId") or exp.get("id") or "?"
    _compile_snowflake_table_grant(bindings, warnings, expose_id, fmt, loc, principal, permissions)
    glue = {
        "bucket": loc.get("bucket"),
        "database": loc.get("glue_database") or loc.get("database"),
        "table": loc.get("table"),
    }
    _compile_aws_bindings(bindings, fmt, glue, principal, permissions)


def _is_iceberg_on(binding, cloud: str) -> bool:
    """Is this an Iceberg expose on ``cloud``? Matched the way that cloud's IaC
    matches its exposes (``is_cloud``), so a platform alias it accepts is matched
    here too: Confluent's Tableflow publishes a Glue-cataloged one, and Snowflake
    reads one through its catalog integration.
    """
    from ..iac.provider_match import is_cloud
    from ..providers._iceberg_catalog import is_iceberg_format

    return is_cloud(binding, cloud) and is_iceberg_format(binding.get("format"))


def _compile_tableflow_bindings(bindings, warnings, exp, fmt, loc, principal, permissions):
    """Compile a Confluent Tableflow expose: its bucket and the Glue table it publishes.

    Tableflow publishes the table for the Kafka topic, not ``location.table``:
    the Tableflow IaC names it with ``_topic_name`` (topic > table > exposeId)
    and publishes it into ``location.database`` (``custom_database``). With no
    database, Tableflow's Glue database is the Kafka cluster id ("By default,
    the Glue database name is the cluster ID, and each topic becomes a table
    under it": docs.confluent.io/cloud/current/topics/tableflow/how-to-guides/
    catalog-integration/integrate-with-aws-glue-catalog). When neither names
    the database, the Glue grant is reported as a warning, not widened to a
    database.
    """
    from ..iac.providers.confluent import _topic_name

    topic = _topic_name(loc, exp)
    database = loc.get("database") or loc.get("kafka_cluster_id")
    if database:
        published = {**loc, "database": database, "dataset": None, "table": topic}
        _compile_aws_bindings(bindings, fmt, published, principal, permissions)
        return
    _compile_aws_bindings(bindings, fmt, loc, principal, permissions, glue=False)
    expose_id = exp.get("exposeId") or exp.get("id") or "?"
    warnings.append(
        f"Iceberg expose '{expose_id}' (platform confluent) names neither "
        f"binding.location.database nor kafka_cluster_id, so the Glue database Tableflow "
        f"publishes topic '{topic}' into is unknown and no Glue table grant was compiled "
        f"for {principal} {list(permissions)}."
    )


def _compile_aws_bindings(bindings, fmt, loc, principal, permissions, *, glue=True):
    """Generate AWS IAM policy statements.

    ``glue=False`` emits only the S3 statement, for an Iceberg table whose
    catalog is not Glue (:func:`_compile_catalog_managed_iceberg`).
    """
    bucket = loc.get("bucket")
    if bucket:
        perm_key = (
            "manage"
            if any(p in permissions for p in ("write", "insert", "update", "delete"))
            else "readData"
        )
        bindings.append(
            {
                "provider": "aws",
                "resource_type": "s3.bucket",
                "resource_id": bucket,
                "bucket": bucket,
                "region": loc.get("region"),
                "principal": principal,
                "actions": SAFE_S3_PERMS.get(perm_key, SAFE_S3_PERMS["readData"]),
            }
        )

    # Glue/Athena bindings
    database = loc.get("database") or loc.get("dataset")
    table = loc.get("table")
    if glue and database:
        perm_key = (
            "manage"
            if any(p in permissions for p in ("write", "insert", "update", "delete"))
            else "readData"
        )
        bindings.append(
            {
                "provider": "aws",
                "resource_type": "glue.table",
                "resource_id": f"{database}.{table}" if table else database,
                "database": database,
                "table": table,
                "region": loc.get("region"),
                "principal": principal,
                "actions": SAFE_GLUE_PERMS.get(perm_key, SAFE_GLUE_PERMS["readData"]),
            }
        )


def _compile_snowflake_bindings(bindings, fmt, loc, principal, permissions):
    """Generate Snowflake RBAC grants."""
    database = loc.get("database")
    schema = loc.get("schema")
    table = loc.get("table")
    if database:
        resource_id = ".".join(filter(None, [database, schema, table]))
        bindings.append(
            {
                "provider": "snowflake",
                "resource_type": "snowflake.table" if table else "snowflake.schema",
                "resource_id": resource_id,
                "database": database,
                "schema": schema,
                "table": table,
                "principal": principal,
                "grants": snowflake_table_privileges(permissions),
            }
        )
