# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The environment forge starts cosign with: its own, without the sign-ins cosign never reads.

cosign reads names of its own for each key service, each registry and each CI's identity
(``tests/test_cosign_env_classification.py`` lists them), so a list of what it may get would break
signing for each one it missed. This lists what it does not get instead.
"""

from __future__ import annotations

import os
from typing import Dict, Tuple

#: ``(group, prefixes, names)``
NOT_FOR_COSIGN: Tuple[Tuple[str, Tuple[str, ...], Tuple[str, ...]], ...] = (
    ("forge's own settings", ("FLUID_",), ()),
    (
        # and every <NAME>_API_KEY whose <NAME>_API_BASE litellm knows (_model_keys)
        "model providers",
        (
            "ANTHROPIC_",
            "AZURE_AI_",
            "AZURE_OPENAI_",
            "CLAUDE_",
            "CODEX_",
            "COHERE_",
            "CURSOR_",
            "GEMINI_",
            "GROQ_",
            "HF_",
            "HUGGINGFACE_",
            "HUGGING_FACE_",
            "KIRO_",
            "LITELLM_",
            "MISTRAL_",
            "OLLAMA_",
            "OPENAI_",
            "WATSONX_",
            "WX_",
        ),
        (
            "AWS_BEARER_TOKEN_BEDROCK",
            "AZURE_AD_TOKEN",
            "AZURE_API_KEY",
            "CO_API_KEY",
            "FIREWORKSAI_API_KEY",
            "GITHUB_API_KEY",  # GitHub Models; GITHUB_TOKEN stays
            "GOOGLE_API_KEY",
            "GOOGLE_GENAI_ACCESS_TOKEN",
            "GOOGLE_GENAI_API_KEY",
            "GOOGLE_GENERATIVE_AI_API_KEY",
            "PERPLEXITYAI_API_KEY",
            "TOGETHERAI_API_KEY",
            "VERTEXAI_CREDENTIALS",
        ),
    ),
    (
        # warehouses, databases, streams, dbt, dlt and data catalogs
        "data platforms",
        (
            "ALATION_",
            "ATLAS_",
            "BIGQUERY_",
            "CLICKHOUSE_",
            "COLLIBRA_",
            "CONFLUENT_",
            "CUSTOM_CATALOG_",
            "DATABRICKS_",
            "DATAHUB_",
            "DATAMESH_MANAGER_",
            "DBT_",
            "DESTINATION__",
            "DMM_",
            "KAFKA_",
            "MYSQL_",
            "OPENLINEAGE_",
            "OPENMETADATA_",
            "PG_",
            "POSTGRES_",
            "REDIS_",
            "REDSHIFT_",
            "SCHEMA_REGISTRY_",
            "SNOWFLAKE_",
            "SNOWSQL_",
            "SOURCES__",
            "TABLEFLOW_",
        ),
        (
            "CREDENTIALS",
            "MOTHERDUCK_TOKEN",
            "OAUTH_TOKEN",
            "PASSWORD",
            "PGPASSFILE",
            "PGPASSWORD",
            "PGSSLKEY",
            "PRIVATE_KEY_PATH",
            "SF_PASSWORD",
        ),
    ),
)

_PREFIXES = tuple(prefix for _, prefixes, _ in NOT_FOR_COSIGN for prefix in prefixes)
_NAMES = frozenset(name for _, _, names in NOT_FOR_COSIGN for name in names)


def _model_keys() -> frozenset[str]:
    from fluid_build.credentials.litellm_endpoints import LITELLM_ENDPOINT_NAMES

    base = "_API_BASE"
    return frozenset(
        name[: -len(base)] + "_API_KEY" for name in LITELLM_ENDPOINT_NAMES if name.endswith(base)
    )


def cosign_env(key_ref: str = "") -> Dict[str, str]:
    """This process's environment without :data:`NOT_FOR_COSIGN`. ``key_ref`` is the key cosign
    is started with: one it reads from a variable (``env://NAME``) keeps that variable."""
    names = _NAMES | _model_keys()
    scheme, _, named = key_ref.partition("://")
    key_name = named if scheme == "env" else None

    def stays(name: str) -> bool:
        name = name.upper()
        # dlt puts a pipeline or a section before the part that names a credential.
        of_dlt = "CREDENTIALS__" in name or name.endswith("__CREDENTIALS")
        return not (name.startswith(_PREFIXES) or name in names or of_dlt)

    return {
        name: value for name, value in os.environ.items() if name == key_name or stays(name)
    }


__all__ = ["NOT_FOR_COSIGN", "cosign_env"]
