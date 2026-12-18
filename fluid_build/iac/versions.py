# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""OpenTofu engine + provider version pins — the single source of truth.

Pins use the pessimistic ``~>`` constraint so patch/minor updates flow
while majors are held. Re-verify against the OpenTofu registry before a
release; scattered version literals elsewhere are a regression.
"""

from __future__ import annotations

from typing import Dict

#: Minimum OpenTofu version. 1.10 added S3-native state locking
#: (``use_lockfile``) and 1.11 added ephemeral values and write-only
#: arguments. The floor is 1.12 because 1.11 does not fire
#: ``lifecycle.replace_triggered_by`` when the referenced resource is
#: *created*: adding retention to a live BigQuery table then plans an in-place
#: update instead of a replacement, and the data-loss gate never sees it
#: (tests/iac/test_iac_gcp_governance_plan.py pins this).
REQUIRED_TOFU_VERSION = ">= 1.12"

#: Provider local-name -> ``{source, version}``. ``source`` addresses are
#: OpenTofu-registry namespaces; the Snowflake provider moved out of the
#: ``Snowflake-Labs`` org to the official ``snowflakedb`` org at v2.
PROVIDER_PINS: Dict[str, Dict[str, str]] = {
    "google": {"source": "hashicorp/google", "version": "~> 6.0"},
    "aws": {"source": "hashicorp/aws", "version": "~> 6.0"},
    # Held to one minor, like Databricks: ``snowflake_table`` and
    # ``snowflake_iceberg_table`` are preview resources whose schema moves between
    # minors (2.24 replaced ``column.nullable`` with ``column.not_null`` and made the import id the
    # quoted ``"db"."schema"."table"``). The checksums are in the committed lock
    # (``iac/providers/locks/snowflake.terraform.lock.hcl``); a bump moves this
    # pin and that lock together, after a live plan, apply and destroy.
    "snowflake": {"source": "snowflakedb/snowflake", "version": "~> 2.25.0"},
    # Confluent Cloud — Tableflow (managed Kafka→Iceberg) + Glue catalog /
    # provider integration. The managed control plane owns compaction +
    # snapshot-expiry (RFC-streaming-extension §15).
    "confluent": {"source": "confluentinc/confluent", "version": "~> 2.0"},
    # `archive` zips Lambda source inline (`data.archive_file`) so the AWS
    # emitter ships function code without a separate packaging step.
    "archive": {"source": "hashicorp/archive", "version": "~> 2.0"},
    # `null` provides ``null_resource`` — the documented community bridge for
    # operations that have no first-party Terraform resource in
    # ``hashicorp/aws``. The AWS plugin uses it to run the
    # ``CREATE EXTERNAL SCHEMA ... FROM DATA CATALOG`` SQL via the
    # ``redshift-data`` API (no ``aws_redshiftserverless_external_schema``
    # exists today; filed upstream — see ``AUTOGEN_SPIKE.md``).
    "null": {"source": "hashicorp/null", "version": "~> 3.0"},
    # Databricks Unity Catalog. Pinned to one minor, not ``~> 1.0``: the
    # provider releases weekly, 1.114.x shipped a state regression, and the
    # OpenTofu registry serves no GPG key for it (opentofu/opentofu#4814), so
    # the checksums in the committed lock file
    # (``iac/providers/locks/databricks.terraform.lock.hcl``) are the only
    # integrity check ``tofu init`` has. A bump moves this pin and that lock
    # together, and re-checks the provider messages the plugin's fix-its match
    # (``_TYPE_CHANGE``, ``_IDENTITY_CHANGE``, ``_MIXED_CHANGE``,
    # ``_NO_CREDENTIALS`` in ``iac/providers/databricks.py``) and its
    # ``resource_sql_table.go`` diff rules: only the type change is exercised
    # against the real provider in CI.
    "databricks": {"source": "databricks/databricks", "version": "~> 1.140.0"},
    # Kafka topics (the ``kafka`` plugin): Mongey/terraform-provider-kafka, MIT, on the OpenTofu
    # registry. Held to ``~> 0.13``: the provider is 0.x and has changed attribute names between
    # minors. Its checksums are in the committed lock file
    # (``iac/providers/locks/kafka.terraform.lock.hcl``); a bump moves both.
    "kafka": {"source": "Mongey/kafka", "version": "~> 0.13.0"},
}


def required_providers(*names: str) -> Dict[str, Dict[str, str]]:
    """Return the OpenTofu ``required_providers`` map for the given
    provider local-names (e.g. ``required_providers("google")``)."""
    return {name: dict(PROVIDER_PINS[name]) for name in names}
