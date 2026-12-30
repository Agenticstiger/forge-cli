# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Contracts for each of FLUID 0.7.1 to 0.7.6, for the comparison with the last release.

The examples and templates name some versions often and 0.7.2 never, and few of them
generate cloud files. So one garden shop's harvest table is written here for every version
and every cloud ``fluid generate iac`` serves, in a plain form and in a governed one (a
build on a schedule, access rules, masking, labels and a ``prod`` overlay). A version whose
schema refuses a field is compared too: both trees have to refuse it in the same words.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, Tuple

import yaml

#: The released versions of FLUID 0.7 that a contract can name.
VERSIONS: Tuple[str, ...] = ("0.7.1", "0.7.2", "0.7.3", "0.7.4", "0.7.5", "0.7.6")

#: Where the harvest table lives, per cloud.
_BINDINGS: Dict[str, Dict[str, Any]] = {
    "local": {
        "platform": "local",
        "format": "csv",
        "location": {"path": "runtime/out/harvests.csv"},
    },
    "gcp": {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {
            "project": "garden-shop",
            "dataset": "produce",
            "table": "harvests",
            "region": "europe-west3",
        },
    },
    "aws": {
        "platform": "aws",
        "format": "parquet",
        "location": {
            "database": "garden_shop",
            "table": "harvests",
            "bucket": "garden-shop-lake",
            "path": "curated/harvests/",
            "region": "eu-central-1",
        },
    },
    "snowflake": {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {
            "account": "garden-account",
            "database": "GARDEN",
            "schema": "PRODUCE",
            "table": "HARVESTS",
        },
    },
    "databricks": {
        "platform": "databricks",
        "format": "delta_table",
        "location": {"database": "garden", "schema": "produce", "table": "harvests"},
    },
    "kafka": {
        "platform": "kafka",
        "format": "kafka_topic",
        "location": {"topic": "garden.harvests"},
        "properties": {"topic": {"partitions": 3, "replicationFactor": 3}},
    },
    "confluent": {
        "platform": "confluent",
        "format": "iceberg",
        "location": {
            "topic": "garden.harvests",
            "environment_id": "env-garden",
            "kafka_cluster_id": "lkc-garden",
            "bucket": "garden-shop-lake",
            "database": "garden_shop",
            "region": "eu-central-1",
            "confluent_role_arn": "arn:aws:iam::000000000000:role/garden",
        },
    },
}

#: The clouds ``fluid generate iac`` writes files for, and the first version each is in.
CLOUDS: Dict[str, str] = {
    "gcp": "0.7.1",
    "aws": "0.7.1",
    "snowflake": "0.7.1",
    "databricks": "0.7.1",
    "kafka": "0.7.1",
    "confluent": "0.7.5",
}

_COLUMNS = [
    {"name": "harvest_id", "type": "string", "required": True, "description": "One picking."},
    {"name": "bed_number", "type": "integer", "required": True},
    {"name": "picked_on", "type": "date", "required": True},
    {"name": "recorded_at", "type": "timestamp"},
    {"name": "weight_kg", "type": "decimal(8,3)"},
    {"name": "organic", "type": "boolean"},
    {"name": "picker_email", "type": "string", "sensitivity": "pii"},
]


def name_of(cloud: str, form: str, version: str) -> str:
    """The name the comparison lists a generated contract under."""
    return f"made/{cloud}-{form}-{version}"


def _plain(version: str, cloud: str) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "garden.harvests",
        "name": "Garden harvests",
        "domain": "garden",
        "description": "Harvest weights per bed and day, one row per picking.",
        "metadata": {
            "layer": "Silver",
            "owner": {"team": "garden-ops", "email": "ops@example.com"},
        },
        "exposes": [
            {
                "exposeId": "harvests",
                "kind": "table",
                "version": "1.0.0",
                "binding": copy.deepcopy(_BINDINGS[cloud]),
                "contract": {"schema": copy.deepcopy(_COLUMNS)},
            }
        ],
    }


def _governed(version: str, cloud: str) -> Dict[str, Any]:
    doc = _plain(version, cloud)
    doc["tags"] = ["garden", "harvest"]
    doc["labels"] = {"cost_center": "beds", "team": "garden-ops"}
    doc["consumes"] = [{"productId": "garden.beds", "exposeId": "beds", "purpose": "bed list"}]
    doc["sovereignty"] = {"jurisdiction": "EU", "dataResidency": True}
    # An identity is an IAM ARN on AWS, a role on Snowflake, a group elsewhere.
    growers, visitors = {
        "aws": (
            "arn:aws:iam::000000000000:role/growers",
            "arn:aws:iam::000000000000:role/visitors",
        ),
        "snowflake": ("role:GROWERS", "role:VISITORS"),
    }.get(cloud, ("group:growers@example.com", "group:visitors@example.com"))
    doc["accessPolicy"] = {"grants": [{"principal": growers, "permissions": ["read", "select"]}]}
    doc["builds"] = [
        {
            "id": "weigh",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {"sql": "SELECT 'a' AS harvest_id, 1 AS bed_number"},
            "execution": {
                "trigger": {"type": "schedule", "cron": "0 2 * * *"},
                # Kafka and Confluent are no runtime platform of the schema.
                "runtime": {"platform": "kubernetes" if cloud in ("kafka", "confluent") else cloud},
                "retries": {"count": 2, "backoff": "exponential"},
            },
        }
    ]
    expose = doc["exposes"][0]
    expose["title"] = "Harvests"
    expose["tags"] = ["weights"]
    expose["labels"] = {"retention_years": "3"}
    expose["policy"] = {
        "classification": "Internal",
        "authn": "iam",
        "authz": {"readers": [growers]},
    }
    # Column rules and masking where ``generate iac`` can write them; elsewhere it refuses
    # the whole contract. binding.governance, which AWS needs for them, is in the schema
    # from 0.7.3.
    lake_formation = cloud == "aws" and version >= "0.7.3"
    if cloud in ("local", "gcp", "kafka", "confluent", "snowflake") or lake_formation:
        expose["policy"]["authz"]["columnRestrictions"] = [
            {"principal": visitors, "columns": ["picker_email"], "access": "deny"}
        ]
    if cloud in ("local", "gcp", "kafka", "confluent") or lake_formation:
        expose["policy"]["privacy"] = {"masking": [{"column": "picker_email", "strategy": "hash"}]}
    # A strict sovereignty policy needs to know where the data lies.
    if cloud in ("snowflake", "databricks"):
        expose["binding"]["location"]["region"] = "eu-central-1"
    expose["qos"] = {"availability": "99.0%", "freshnessSLO": "PT2H"}
    expose["contract"]["dq"] = {
        "rules": [
            {
                "id": "harvest_id_not_null",
                "type": "completeness",
                "selector": "harvest_id",
                "threshold": 1.0,
                "operator": ">=",
                "severity": "error",
            }
        ]
    }
    if lake_formation:
        expose["binding"]["governance"] = {
            "lakeFormation": {
                "registerLocation": True,
                "grants": [{"principal": growers, "permissions": ["SELECT", "DESCRIBE"]}],
            }
        }
    return doc


def _overlay(cloud: str) -> Dict[str, Any]:
    """What ``prod`` changes: the table, the file or the topic."""
    key = {"local": "path", "kafka": "topic"}.get(cloud, "table")
    value = {"local": "runtime/out/harvests-prod.csv"}.get(cloud, "harvests_prod")
    return {
        "exposes": [{"exposeId": "harvests", "binding": {"location": {key: value}}}],
        "labels": {"environment": "prod"},
    }


#: A project file ends the workspace in the contract's folder. Without it ``validate``,
#: looking for the products a contract consumes, reads every other contract beside it.
_WORKSPACE_END = {"pyproject.toml": "# The workspace of one made contract ends here.\n"}


def made_contracts() -> Dict[str, Dict[str, str]]:
    """name -> {relative path: text}; the first path is the contract. A governed contract
    carries its ``prod`` overlay."""
    made: Dict[str, Dict[str, str]] = {}
    for version in VERSIONS:
        for cloud in _BINDINGS:
            made[name_of(cloud, "plain", version)] = {
                "contract.fluid.yaml": yaml.safe_dump(_plain(version, cloud), sort_keys=False)
            }
            made[name_of(cloud, "governed", version)] = {
                "contract.fluid.yaml": yaml.safe_dump(_governed(version, cloud), sort_keys=False),
                "overlays/prod.yaml": yaml.safe_dump(_overlay(cloud), sort_keys=False),
            }
    return {name: {**files, **_WORKSPACE_END} for name, files in made.items()}
