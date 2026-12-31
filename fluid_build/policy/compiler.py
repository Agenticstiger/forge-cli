# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from ._common import iter_exposes
from .unkept_rules import leave_out_unkept, refuse_lakekeeper_grants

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

#: The Snowflake table privileges each permission needs, and no more. Snowflake grants each
#: privilege on its own. It runs an ``INSERT`` without ``SELECT``, but refuses an ``UPDATE`` or
#: a ``DELETE`` by a role without ``SELECT`` ("must have SELECT granted"), with or without a
#: ``WHERE`` clause, so those two carry it. ``write`` names the three changes, as the
#: Permifrost project reads it (MIT licence).
_SNOWFLAKE_TABLE_PRIVILEGES = {
    "read": ("SELECT",),
    "select": ("SELECT",),
    "query": ("SELECT",),
    "insert": ("INSERT",),
    "update": ("UPDATE", "SELECT"),
    "delete": ("DELETE", "SELECT"),
    "write": ("INSERT", "UPDATE", "DELETE", "SELECT"),
}

#: The order Snowflake lists a grant's privileges in: the changes, then the read.
_SNOWFLAKE_PRIVILEGE_ORDER = ("INSERT", "UPDATE", "DELETE", "SELECT")


#: What a permission word looks like. A value that does not is described, never shown: a
#: malformed contract can carry a connection string with a password where a word belongs.
_PERMISSION_WORD_RE = re.compile(r"[A-Za-z][A-Za-z_ -]{0,31}")


def _shown_permission(value: Any) -> str:
    """``value`` for a message: quoted when it reads as a permission word, else its kind."""
    if isinstance(value, str) and _PERMISSION_WORD_RE.fullmatch(value.strip()):
        return repr(value)
    return "a value that is not a permission word"


def _shown_permissions(permissions: Any) -> str:
    """A grant's permissions for a warning, each as :func:`_shown_permission` gives it."""
    return "[" + ", ".join(_shown_permission(p) for p in _permission_list(permissions)) + "]"


class SnowflakePermissionError(ValueError):
    """A grant's permissions name no Snowflake table privilege, or name none at all.

    Raised rather than read as ``SELECT``, which is what an unknown permission, ``admin``,
    ``manage``, ``create`` and an empty list used to compile to: a role read a table its
    grant did not say it may read.
    """


class _ReadByDefault(list):
    """``["read"]``, standing for a grant that names no ``permissions``.

    Policy compile has always read such a grant as ``read`` on the clouds it maps to IAM
    roles, and still does. A Snowflake grant needs its permissions named
    (:func:`snowflake_table_privileges` refuses this one), since applying a Snowflake
    contract grants nothing for it.
    """


def snowflake_table_privileges(permissions: Iterable[Any]) -> List[str]:
    """The Snowflake privileges an ``accessPolicy`` grant's permissions compile to.

    The one map from permissions to Snowflake table privileges: policy compile
    writes it into each Snowflake binding, ``fluid apply`` grants it, and ``fluid
    verify`` expects it. A pure function of the permissions, each one read
    lower-cased:

    =====================  ==============================
    permission             privileges it adds
    =====================  ==============================
    read, select, query    SELECT
    insert                 INSERT
    update                 UPDATE, SELECT
    delete                 DELETE, SELECT
    write                  INSERT, UPDATE, DELETE, SELECT
    =====================  ==============================

    Raises :class:`SnowflakePermissionError` for a permission with no table privilege here
    (``admin``, ``manage`` and ``create`` among them: Snowflake has no single privilege that
    says them), for a grant that names none, and for permissions written as text rather than
    a list (the schema refuses both, but ``generate iac`` and ``policy compile`` do not read
    the schema).
    """
    if isinstance(permissions, str):
        raise SnowflakePermissionError(
            "lists its permissions as text, not a list: write them as a list, for example "
            "permissions: [read]"
        )
    named = [] if isinstance(permissions, _ReadByDefault) else _permission_list(permissions)
    if not named:
        raise SnowflakePermissionError(
            "names no permission, so it would grant nothing on Snowflake: list the ones the "
            "role needs (read, insert, update, delete or write)"
        )
    unmapped = [
        p
        for p in named
        if not isinstance(p, str) or p.strip().lower() not in _SNOWFLAKE_TABLE_PRIVILEGES
    ]
    if unmapped:
        raise SnowflakePermissionError(
            f"names permission {', '.join(_shown_permission(p) for p in unmapped)}, which no "
            "Snowflake table "
            "privilege expresses: use read, select, query, insert, update, delete or write, and "
            "grant ownership, schema privileges and administration in Snowflake itself"
        )
    held = {
        privilege for p in named for privilege in _SNOWFLAKE_TABLE_PRIVILEGES[p.strip().lower()]
    }
    return [privilege for privilege in _SNOWFLAKE_PRIVILEGE_ORDER if privilege in held]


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
    those (:func:`_covered_exposes`). One with ``conditions`` compiles onto none, with a
    warning: a binding would give the access without them.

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

    from .gcp_bindings import compile_gcp_bindings, is_on_gcp

    gcp_bindings, gcp_warnings = compile_gcp_bindings(contract)
    exposes = iter_exposes(contract)
    # Refused before anything is written: policy apply would write these grants.
    refuse_lakekeeper_grants(lakekeeper_bindings, exposes)
    if not grants:
        warnings.append(NO_GRANTS)
        return (
            gcp_bindings + lakekeeper_bindings,
            warnings + gcp_warnings + lakekeeper_warnings,
        )

    from ..providers._access_grants import has_conditions

    at: Optional[int] = None  # where the entries of the first expose on GCP go
    #: ``(expose, binding)`` of each grant, for the check of the expose's rules.
    granted: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for index, g in enumerate(grants):
        principal = g.get("principal")
        if not principal:
            warnings.append("Grant missing principal, skipping")
            continue
        if has_conditions(g):
            warnings.append(
                f"Grant to {principal} has conditions, which a binding cannot hold, so none was "
                "compiled for it. Remove conditions if the access may hold without them. If not, "
                "remove the grant and give the access outside the contract, in a way that holds "
                "the condition."
            )
            continue

        permissions = g.get("permissions") if "permissions" in g else _ReadByDefault(["read"])

        for exp in _covered_exposes(g, principal, exposes, warnings):
            if at is None and is_on_gcp(exp.get("binding")):
                at = len(bindings)
            if _in_redshift(contract, exp):
                warnings.append(
                    f"Grant to {principal} on expose {exp.get('exposeId')!r}: Redshift Serverless "
                    "keeps this table, and nothing applies a grant there, so no binding was "
                    "compiled for it. Grant it in Redshift."
                )
                continue
            before = len(bindings)
            try:
                _compile_grant_on(bindings, warnings, exp, principal, permissions)
            except SnowflakePermissionError as exc:
                expose_id = exp.get("exposeId") or exp.get("id") or "?"
                raise SnowflakePermissionError(
                    f"accessPolicy.grants[{index}] ({principal}) on Snowflake expose "
                    f"'{expose_id}' {exc}"
                ) from exc
            granted += [(exp, binding) for binding in bindings[before:]]

    # ``policy-apply`` hands the file to the provider of its first entry.
    at = len(bindings) if at is None else at
    bindings[at:at] = gcp_bindings
    warnings += gcp_warnings

    bindings, left_out = leave_out_unkept(contract, bindings, granted)
    warnings += left_out
    if not bindings and not lakekeeper_bindings:
        warnings.append(
            "Every binding was left out: bindings.json holds no access for this contract, only "
            "the rest of it."
            if left_out
            else "No IAM bindings generated from contract"
        )

    return bindings + lakekeeper_bindings, warnings + lakekeeper_warnings


def _compile_grant_on(bindings, warnings, exp, principal, permissions) -> None:
    """Compile one grant onto one expose it covers, by where the expose lives."""
    from .gcp_bindings import is_on_gcp, not_deployed

    binding = exp.get("binding", {})
    platform = binding.get("platform", "")
    fmt = binding.get("format", "")
    loc = binding.get("location", {})
    if is_on_gcp(binding):
        # Compiled from the module (``compile_gcp_bindings``); here only what it leaves out.
        asked = [] if isinstance(permissions, _ReadByDefault) else permissions
        why = not_deployed(binding, asked)
        if why:
            warnings.append(f"Grant to {principal} on GCP expose {exp.get('exposeId')!r}: {why}.")
    elif not _glue_cataloged(binding):
        _compile_catalog_managed_iceberg(bindings, warnings, exp, binding, principal, permissions)
    elif _is_iceberg_on(binding, "confluent"):
        _compile_tableflow_bindings(bindings, warnings, exp, fmt, loc, principal, permissions)
    elif _is_iceberg_on(binding, "snowflake"):
        _compile_snowflake_glue_iceberg(bindings, warnings, exp, fmt, loc, principal, permissions)
    elif platform == "aws" or fmt in ("s3_file", "iceberg", "parquet"):
        _compile_aws_bindings(bindings, fmt, loc, principal, permissions)
    elif platform == "snowflake" or fmt == "snowflake_table":
        expose_id = exp.get("exposeId") or exp.get("id") or "?"
        _compile_snowflake_table_grant(
            bindings, warnings, expose_id, fmt, loc, principal, permissions, kind="Snowflake"
        )
    else:
        message = f"Unsupported platform/format: {platform}/{fmt}"
        if platform == "kafka" or fmt == "kafka_topic":
            message += (
                f" (expose {exp.get('exposeId')!r}: nothing applies a grant on a Kafka "
                "topic, so the broker's own ACLs decide who may read it)"
            )
        warnings.append(message)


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


def _in_redshift(contract, exp) -> bool:
    """Whether Redshift Serverless keeps this expose's table, so that it has none in Glue (the
    module's own rule, imported lazily as the routing helpers are)."""
    from ..iac.providers.aws_redshift import keeps_table

    return keeps_table(contract, exp)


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
    perms = _shown_permissions(permissions)

    granted = cloud == "snowflake" and _compile_snowflake_table_grant(
        bindings, warnings, expose_id, fmt, loc, principal, permissions
    )
    if cloud == "aws" and not snowflake_managed:
        _compile_aws_bindings(bindings, fmt, loc, principal, permissions, glue=False)

    if snowflake_managed and cloud != "snowflake":
        warnings.append(
            f"Iceberg expose '{expose_id}' is managed by Snowflake (catalog '{kind}') but bound "
            f"to platform '{binding.get('platform')}', whose location names no Snowflake table, "
            f"so no Snowflake grant was compiled for {principal} {perms}, and no grant on its "
            "bucket either: one would reach the table's files around Snowflake's own access "
            "control. Bind it to platform snowflake with location.database, schema and table."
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
    bindings, warnings, expose_id, fmt, loc, principal, permissions, *, kind: str = "Iceberg"
) -> bool:
    """The Snowflake grant on an expose's table (``kind`` names the expose in the warning):
    whether one was compiled.

    Without ``location.database`` there is no table to grant on, which used to
    compile to nothing, silently (any sibling expose's binding hid it from the
    "No IAM bindings" warning), so it is reported for the expose.
    """
    # Refused before the database is read, as validate and apply refuse it.
    privileges = snowflake_table_privileges(permissions)
    before = len(bindings)
    _compile_snowflake_bindings(bindings, fmt, loc, principal, permissions)
    if len(bindings) > before:
        return True
    warnings.append(
        f"{kind} expose '{expose_id}' names no binding.location.database, so no Snowflake "
        f"grant was compiled for {principal} ({', '.join(privileges)}). Set location.database, "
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
