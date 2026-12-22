# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which resource types carry the attribution keys, and where, per cloud.

One declarative table, read by three things: the plan and MANIFEST ``attribution`` block
(:mod:`fluid_build.attribution.block`), ``fluid describe --self`` and the cross-provider test. A
resource type an emitter produces that is in neither table fails that test, so a new emitter
decides, in this file, whether its resource is billable and where its keys go.

A **carrier** names the body field that holds the keys:

``tags`` / ``labels`` / ``custom_tags`` / ``parameters``
    A key to value map on the resource itself (AWS and Databricks tags, GCP labels, Databricks
    custom tags, the Glue table parameters that stand in for tags the table does not have).
``association``
    The keys live on separate resources that point at it (Snowflake tag associations, Databricks
    Unity Catalog tag assignments); the block lists the pointing resources.

A resource that **cannot carry** the keys is listed with the reason, so the block can say why a
line of the bill will not join to a product.
"""

from __future__ import annotations

from typing import Dict, Mapping, Optional, Tuple

FIELD_TAGS = "tags"
FIELD_LABELS = "labels"
FIELD_CUSTOM_TAGS = "custom_tags"
FIELD_PARAMETERS = "parameters"
FIELD_ASSOCIATION = "association"

#: cloud -> resource type -> the field that holds the keys.
CARRIERS: Dict[str, Dict[str, str]] = {
    "aws": {
        "aws_s3_bucket": FIELD_TAGS,
        "aws_s3_object": FIELD_TAGS,
        "aws_s3_object_copy": FIELD_TAGS,
        "aws_kinesis_stream": FIELD_TAGS,
        "aws_redshiftserverless_namespace": FIELD_TAGS,
        "aws_redshiftserverless_workgroup": FIELD_TAGS,
        "aws_glue_job": FIELD_TAGS,
        "aws_glue_connection": FIELD_TAGS,
        "aws_glue_catalog_table": FIELD_PARAMETERS,
        "aws_glue_registry": FIELD_TAGS,
        "aws_glue_schema": FIELD_TAGS,
        "aws_lambda_function": FIELD_TAGS,
        "aws_lambda_event_source_mapping": FIELD_TAGS,
        "aws_cloudwatch_event_rule": FIELD_TAGS,
        "aws_cloudwatch_log_group": FIELD_TAGS,
        "aws_sfn_state_machine": FIELD_TAGS,
        "aws_kms_key": FIELD_TAGS,
        "aws_emrserverless_application": FIELD_TAGS,
        "aws_emrcontainers_virtual_cluster": FIELD_TAGS,
        "aws_msk_cluster": FIELD_TAGS,
        "aws_eks_cluster": FIELD_TAGS,
        "aws_iam_role": FIELD_TAGS,
        "aws_iam_policy": FIELD_TAGS,
    },
    "gcp": {
        "google_bigquery_dataset": FIELD_LABELS,
        "google_bigquery_table": FIELD_LABELS,
        "google_storage_bucket": FIELD_LABELS,
        "google_pubsub_topic": FIELD_LABELS,
        "google_pubsub_subscription": FIELD_LABELS,
        "google_cloud_run_v2_service": FIELD_LABELS,
        "google_cloud_run_v2_job": FIELD_LABELS,
        "google_kms_crypto_key": FIELD_LABELS,
    },
    "snowflake": {
        "snowflake_warehouse": FIELD_ASSOCIATION,
        "snowflake_table": FIELD_ASSOCIATION,
        "snowflake_iceberg_table": FIELD_ASSOCIATION,
        "snowflake_view": FIELD_ASSOCIATION,
        "snowflake_task": FIELD_ASSOCIATION,
        "snowflake_stream_on_table": FIELD_ASSOCIATION,
    },
    "databricks": {
        "databricks_job": FIELD_TAGS,
        "databricks_pipeline": FIELD_TAGS,
        "databricks_sql_table": FIELD_ASSOCIATION,
    },
}

#: The types that hold the keys of the ones they point at (the ``association`` carriers).
ASSOCIATION_TYPES: Dict[str, Tuple[str, ...]] = {
    "snowflake": ("snowflake_tag_association",),
    "databricks": ("databricks_entity_tag_assignment",),
}
#: Types that only define a tag, never apply one.
DEFINITION_TYPES: Dict[str, Tuple[str, ...]] = {
    "snowflake": ("snowflake_tag",),
    "databricks": (),
}

_NO_TAG_API = "the service has no tagging API for it"
_CONFIGURES = "configures a resource that carries the keys itself; it is not billed on its own"
_FREE = "is free of charge and so never a line of the bill"
_SHARED = "is shared between products, so a tag on it would name whichever applied last; the tables inside it carry the keys"

#: cloud -> resource type -> why it cannot carry the keys.
CANNOT_CARRY: Dict[str, Dict[str, str]] = {
    "aws": {
        "aws_lakeformation_permissions": _NO_TAG_API,
        "aws_lakeformation_resource": _NO_TAG_API,
        "aws_lakeformation_resource_lf_tags": "attaches Lake Formation tags, which govern access; "
        + _NO_TAG_API,
        "aws_lakeformation_lf_tag": "defines a Lake Formation tag, which governs access; "
        + _NO_TAG_API,
        "aws_lakeformation_data_cells_filter": _NO_TAG_API,
        "aws_lakeformation_data_lake_settings": _NO_TAG_API,
        "aws_s3_bucket_policy": _CONFIGURES,
        "aws_s3_bucket_lifecycle_configuration": _CONFIGURES,
        "aws_s3_bucket_server_side_encryption_configuration": _CONFIGURES,
        "aws_s3_bucket_notification": _CONFIGURES,
        "aws_kms_alias": _NO_TAG_API,
        "aws_glue_catalog_table_optimizer": _CONFIGURES,
        "aws_glue_catalog_database": f"a Glue database {_FREE}; its tables carry the keys",
        "aws_lambda_permission": _NO_TAG_API,
        "aws_cloudwatch_event_target": _CONFIGURES,
        "aws_scheduler_schedule": "the schedule has no tags (only its schedule group does); the invoked target carries the keys",
        "aws_iam_role_policy": _NO_TAG_API,
        "aws_redshiftserverless_endpoint_access": _NO_TAG_API,
        "null_resource": "runs a command and is not a cloud resource",
    },
    "gcp": {
        "google_bigquery_dataset_iam_member": _NO_TAG_API,
        "google_bigquery_table_iam_member": _NO_TAG_API,
        "google_storage_bucket_iam_member": _NO_TAG_API,
        "google_storage_bucket_object": "an object's bytes are billed to its bucket, which carries the keys",
        "google_bigquery_row_access_policy": _NO_TAG_API,
        "google_bigquery_datapolicy_data_policy": _NO_TAG_API,
        "google_bigquery_datapolicy_data_policy_iam_member": _NO_TAG_API,
        "google_data_catalog_taxonomy": _NO_TAG_API,
        "google_data_catalog_policy_tag": _NO_TAG_API,
        "google_data_catalog_policy_tag_iam_member": _NO_TAG_API,
        "google_kms_key_ring": "a key ring has no labels; its keys carry them",
        "google_kms_crypto_key_iam_member": _NO_TAG_API,
        "terraform_data": "runs a command and is not a cloud resource",
        "google_cloud_scheduler_job": "a scheduler job has no labels; the target it calls carries the keys",
    },
    "snowflake": {
        "snowflake_database": "a database " + _SHARED,
        "snowflake_schema": "a schema " + _SHARED,
        "snowflake_tag": "defines a tag; the tag associations carry the keys",
        "snowflake_external_volume": "storage configuration only; Snowflake cannot tag it and the bytes are billed by the cloud storage",
        "snowflake_tag_association": "applies the keys to the objects it names",
        "snowflake_grant_privileges_to_account_role": _NO_TAG_API,
        "snowflake_masking_policy": _NO_TAG_API,
        "snowflake_row_access_policy": _NO_TAG_API,
        "snowflake_catalog_integration_aws_glue": _NO_TAG_API,
        "snowflake_function_sql": _NO_TAG_API,
        "snowflake_procedure_sql": _NO_TAG_API,
        "snowflake_execute": "runs SQL on a table the module creates (its data metric functions); "
        "the table carries the keys",
        "snowflake_semantic_view": "a definition over tables that carry the keys; it holds no data "
        "and is not billed on its own",
        "terraform_data": "holds a value that replaces other resources and is not a cloud resource",
    },
    "databricks": {
        "databricks_catalog": "a catalog " + _SHARED,
        "databricks_schema": "a schema " + _SHARED,
        "databricks_entity_tag_assignment": "applies the keys to the securable it names",
        "databricks_grant": _NO_TAG_API,
        "databricks_data_quality_monitor": _NO_TAG_API,
        "databricks_alert_v2": "an alert has no tags; its hourly query runs on a warehouse that carries the keys",
        "databricks_workspace_file": _FREE,
        "databricks_directory": _FREE,
        "databricks_genie_space": "a Genie space has no tags; its queries run on a warehouse that carries them",
        "databricks_metric_view": _FREE,
    },
}


#: Carriers that hold the canonical keys only, never the deprecated spellings, and why.
LEGACY_EXEMPT: Dict[str, Dict[str, str]] = {
    "aws": {
        "aws_s3_object": "S3 allows 10 tags on an object; the spellings would pass it",
        "aws_s3_object_copy": "S3 allows 10 tags on an object; the spellings would pass it",
    },
}


def carrier_field(cloud: str, resource_type: str) -> Optional[str]:
    """The field that holds the keys of ``resource_type``, or ``None`` when it cannot carry them."""
    return CARRIERS.get(cloud, {}).get(resource_type)


def cannot_carry_reason(cloud: str, resource_type: str) -> Optional[str]:
    """Why ``resource_type`` cannot carry the keys, or ``None`` when it can or is unclassified."""
    return CANNOT_CARRY.get(cloud, {}).get(resource_type)


def is_classified(cloud: str, resource_type: str) -> bool:
    """Whether the registry has decided about ``resource_type`` (carries them, or cannot)."""
    return carrier_field(cloud, resource_type) is not None or (
        cannot_carry_reason(cloud, resource_type) is not None
    )


def carrier_types(cloud: str) -> Tuple[str, ...]:
    """The resource types of ``cloud`` that carry the keys, sorted."""
    return tuple(sorted(CARRIERS.get(cloud, {})))


def cloud_of_resource_type(resource_type: str) -> Optional[str]:
    """The cloud a Terraform resource type belongs to, by its provider prefix."""
    prefixes: Mapping[str, str] = {
        "aws_": "aws",
        "google_": "gcp",
        "snowflake_": "snowflake",
        "databricks_": "databricks",
    }
    for prefix, cloud in prefixes.items():
        if resource_type.startswith(prefix):
            return cloud
    return None
