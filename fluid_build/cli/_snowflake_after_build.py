# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Apply the Snowflake module again after a build that ran on Snowflake.

A build can recreate a table ``fluid apply`` governs: dbt-snowflake builds a ``table`` model,
and an ``incremental`` one under ``--full-refresh``, with CREATE OR REPLACE TABLE, and an
embedded-SQL build runs its SQL as written. Snowflake drops everything attached to the table it
replaces: the grants, the column masking policies, the row access policy, the object tags, the
data metric functions and their schedule (measured: all of them, on a table the module had
governed). The policies themselves, which
live in the schema, stay. So after the build phase of ``fluid apply --mode amend-and-build`` or
``replace-and-build`` the module is applied a second time: ``tofu`` finds what is missing and
attaches it again, and a table nothing replaced plans ``+0 ~0 -0``.

The pattern is the BigQuery one in ``_apply_opentofu_engine.bigquery_governance_after_dbt``.
dbt's own ``copy_grants`` and Snowflake's ``COPY GRANTS`` and ``COPY TAGS`` keep grants and tags
only, and only for builds that ask for them; masks and row filters have no such clause, so the
module, which declares all of them, puts them back. The data metric functions are SQL the
provider does not read back, so the module replaces them when the table's ``created_on``
changes (``iac/providers/snowflake_quality.py``).
"""

from __future__ import annotations

import logging
from typing import Any, List, Mapping


def _runs_on_snowflake_here(build: Mapping[str, Any]) -> bool:
    """Whether the build runner runs ``build`` in this process against Snowflake.

    Inline SQL runs there when it declares ``execution.runtime.platform: snowflake``. Any other
    build that declares a platform runs where that platform is, or as its job there (a Databricks
    job, an AWS Glue job, local DuckDB); a platform still written as a ``{{ env.* }}`` template is
    judged once resolved. A ``dbt-snowflake`` build always counts. With no platform, or
    ``snowflake``, a dbt build counts unless its engine names another adapter (``dbt-bigquery``):
    a generated profile for no platform targets local DuckDB, but the project's own
    ``profiles.yml`` may target Snowflake. A script or an acquisition counts too: it may write to
    the warehouse. Not a Flink job or a
    streaming connector (Kafka Connect, Debezium), which forge-cli deploys or leaves running and
    which recreate no table."""
    from fluid_build.build_runners.base import (
        STREAMING_ACQUISITION_ENGINES,
        embedded_sql_platform,
        is_dbt_build,
        is_embedded_sql_build,
    )
    from fluid_build.util.contract import (
        get_build_engine,
        is_databricks_job_build,
        is_externally_run_build,
    )
    from fluid_build.util.dbt_engine import dbt_engine_adapter

    build = dict(build)
    if is_databricks_job_build(build) or is_externally_run_build(build):
        return False
    platform = embedded_sql_platform(build)
    if is_embedded_sql_build(build):
        return platform == "snowflake"
    engine = get_build_engine(build)
    adapter = dbt_engine_adapter(engine) if is_dbt_build(build) else None
    if adapter == "snowflake":  # its own profiles.yml may target Snowflake whatever it declares
        return True
    if platform not in ("", "snowflake"):
        return False
    if is_dbt_build(build):
        return adapter is None
    return str(engine or "").strip().lower() not in STREAMING_ACQUISITION_ENGINES


def _binds_snowflake(contract: Mapping[str, Any]) -> bool:
    """Whether an expose of ``contract``, as given, is bound to Snowflake: whether to assume
    the Snowflake module when the contract cannot be read again."""
    exposes = contract.get("exposes")
    return isinstance(exposes, list) and any(
        isinstance(expose, Mapping)
        and isinstance(expose.get("binding"), Mapping)
        and any(
            str(expose["binding"].get(key) or "").strip().lower() == "snowflake"
            for key in ("platform", "provider")
        )
        for expose in exposes
    )


def snowflake_governance_after_build(
    args: Any, logger: logging.Logger, contract: Mapping[str, Any]
) -> int:
    """Apply the module again after a build that ran on Snowflake. Returns the apply's exit
    code, 0 when nothing ran.

    The data-loss gate stays on whatever the run passed: a table the build recreated in a shape
    the module would replace is refused, not dropped. Between the build and this apply the
    table is readable without what it lost; Snowflake runs each DDL statement in a transaction
    of its own, so no build that recreates a table can close that window.
    """
    from fluid_build.build_runners._databricks_job_run import selected_builds
    from fluid_build.cli import _apply_opentofu_engine as engine

    assumed = "snowflake" if _binds_snowflake(contract) else "unknown"
    resolved, provider = engine.resolved_with_provider(args, logger, contract, assumed=assumed)
    if provider != "snowflake":
        return 0
    build_id = getattr(args, "build_id", None)
    # The runner reads a contract's builds as written and a plan's resolved: either may run.
    if not any(selected_builds(c, build_id, _runs_on_snowflake_here) for c in (contract, resolved)):
        return 0
    from fluid_build.iac.providers.snowflake_lifecycle import declares_expiry
    from fluid_build.iac.providers.snowflake_retention import declares_retention

    # A recreated table also gets the schema's Time Travel retention, which the module sets back,
    # and has no storage lifecycle policy, which the module attaches again.
    declared = [c for c in (contract, resolved) if isinstance(c, Mapping)]
    retention = any(declares_retention(c) for c in declared)
    expiry = any(declares_expiry(c) for c in declared)
    resets = " and resets its Time Travel retention" if retention else ""
    dropped = _listed(["tags", "data metric functions"] + ["storage lifecycle policy"] * expiry)
    lost = _listed(
        ["tags", "data metric functions"]
        + ["Time Travel retention"] * retention
        + ["storage lifecycle policy"] * expiry
    )
    # The gate refuses an attachment the plan cannot show the build took off.
    attach_again = (
        ". If it is the storage lifecycle policy, which the plan cannot show the build took "
        "off, run fluid apply --allow-data-loss to attach it again"
        if expiry
        else ""
    )
    engine.cprint_literal(
        "\n  A build on Snowflake can recreate a table with CREATE OR REPLACE, which drops its "
        f"grants, masking policies, row access policy, {dropped}{resets}: applying them again."
    )
    return engine.apply_again_after_build(
        args,
        logger,
        contract,
        lambda losses: "applying the module again after the build, to put back the grants, "
        f"masking policies, row access policy, {lost} a recreated Snowflake table loses, was "
        f"refused ({losses}), so a table the build recreated stays without them. "
        "--allow-data-loss does not apply to this step. Make the build create the table the "
        f"contract declares (the same columns and types), then run fluid apply again{attach_again}",
    )


def _listed(parts: List[str]) -> str:
    """``a, b and c``."""
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
