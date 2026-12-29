# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The provider settings a DAG is rendered with, resolved the way the provider resolves them.

``fluid export`` takes them from the provider object. ``fluid generate schedule`` has no
provider object, so this reads the same sources: the contract's ``metadata`` first, then the
environment variables the provider reads. A value that cannot be resolved is left out, and the
renderer refuses a task that needs it; no placeholder is ever written into a DAG.
"""

import os
from typing import Any, Dict

from fluid_build._gcp_project import project_of_the_exposes

#: The Airflow connection the Snowflake tasks of a DAG sign in with. The operator's to name: a
#: project's own .env cannot set a variable of this prefix (``credentials/protected_env.py``).
SNOWFLAKE_CONNECTION_ENV = "FLUID_AIRFLOW_SNOWFLAKE_CONNECTION"


def snowflake_connection() -> str:
    """The connection ``FLUID_AIRFLOW_SNOWFLAKE_CONNECTION`` names, else Airflow's default."""
    return os.environ.get(SNOWFLAKE_CONNECTION_ENV, "").strip() or "snowflake_default"


def _operators_snowflake_connection(metadata: Dict[str, Any]) -> str:
    """:func:`snowflake_connection`; ``ValueError`` when the contract names one. An Airflow holds
    several logins, and a contract may be somebody else's: it must not pick the one its SQL runs
    with."""
    if metadata.get("snowflake_connection_id"):
        raise ValueError(
            "metadata.snowflake_connection_id is not read: a contract does not choose the Airflow "
            "connection its SQL runs with. Remove it, and name the connection in "
            f"{SNOWFLAKE_CONNECTION_ENV} where you generate the DAG (default: snowflake_default)."
        )
    return snowflake_connection()


def resolve_provider_config(provider: str, contract: Dict[str, Any]) -> Dict[str, Any]:
    """``provider_config`` for ``render_dag``: only values that resolved."""
    metadata = contract.get("metadata") or {}
    provider = (provider or "").lower()
    config: Dict[str, Any] = {}

    if provider == "gcp":
        from fluid_build.providers.gcp.util.config import resolve_project_and_region

        try:
            project, region = resolve_project_and_region(
                metadata.get("gcp_project"), metadata.get("gcp_region")
            )
            config = {"project": project, "region": region}
        except ValueError:
            # No setting names a project. The one the contract's exposes are in, if they agree;
            # else leave it out, and a task that needs one is refused.
            config = {
                "region": metadata.get("gcp_region") or "us-central1",
                "project": project_of_the_exposes(contract),
            }
    elif provider == "aws":
        config = {
            "region": metadata.get("aws_region")
            or os.environ.get("AWS_DEFAULT_REGION")
            or os.environ.get("AWS_REGION")
            or "us-east-1",
            "account_id": metadata.get("aws_account_id") or os.environ.get("AWS_ACCOUNT_ID") or "",
        }
    elif provider == "snowflake":
        config = {
            "connection_id": _operators_snowflake_connection(metadata),
            "account": metadata.get("snowflake_account") or os.environ.get("SNOWFLAKE_ACCOUNT"),
            "database": metadata.get("snowflake_database") or os.environ.get("SNOWFLAKE_DATABASE"),
            "warehouse": metadata.get("snowflake_warehouse")
            or os.environ.get("SNOWFLAKE_WAREHOUSE"),
        }
    return {key: value for key, value in config.items() if value}
