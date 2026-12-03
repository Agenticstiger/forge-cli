# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/snowflake/util/metadata.py
"""
Snowflake metadata extraction utilities.

Mirrors GCP's label extraction approach for Snowflake tags and metadata.
"""

import re
from typing import Any, Dict

from fluid_build.attribution.keys import tags_for


def extract_snowflake_tags(contract: Dict[str, Any], exposure: Dict[str, Any]) -> Dict[str, str]:
    """
    Extract Snowflake tags from contract and exposure metadata.

    Mirrors GCP's 8-source label extraction for consistency:
    1. Contract ID/name
    2. Metadata (layer, domain, owner)
    3. Contract custom labels → tags
    4. Contract tags → Snowflake tags
    5. Exposure labels → tags
    6. Exposure tags → Snowflake tags
    7. Policy classification/authn
    8. Policy labels/tags

    Args:
        contract: FLUID contract dict
        exposure: Exposure specification dict

    Returns:
        Dictionary of Snowflake tag name → value mappings
    """
    tags = {}

    def sanitize_tag_key(key: str) -> str:
        """Snowflake tag names: alphanumeric + underscore only."""
        sanitized = re.sub(r"[^a-zA-Z0-9_]", "_", key.upper())
        if sanitized and not sanitized[0].isalpha():
            sanitized = f"TAG_{sanitized}"
        return sanitized[:256]  # Snowflake max identifier length

    def sanitize_tag_value(value: str) -> str:
        """Truncate a Snowflake tag value to the 256-char limit.

        The single-quote escaping / literal-wrapping is owned by the
        DDL boundary (every consumer routes the value through
        ``_sql_safety.quote_string_literal`` when emitting ``SET TAG``).
        Escaping here too would double-escape the literal.
        """
        return str(value)[:256]

    # 1. Contract-level metadata
    # The cost-attribution key set (product id and hash, environment, domain) comes from the
    # registry, with the deprecated contract-id spelling it still carries.
    attribution = tags_for("snowflake", contract)
    if contract.get("name"):
        tags["FLUID_CONTRACT_NAME"] = sanitize_tag_value(contract["name"])

    metadata = contract.get("metadata", {})
    if metadata.get("layer"):
        tags["FLUID_LAYER"] = sanitize_tag_value(metadata["layer"])
    if metadata.get("productType"):
        tags["FLUID_PRODUCT_TYPE"] = sanitize_tag_value(metadata["productType"])
    if metadata.get("owner", {}).get("team"):
        tags["FLUID_TEAM"] = sanitize_tag_value(metadata["owner"]["team"])

    # 2. Contract custom labels → tags
    for key, value in contract.get("labels", {}).items():
        sanitized_key = sanitize_tag_key(key)
        if sanitized_key:
            tags[sanitized_key] = sanitize_tag_value(str(value))

    # 3. Contract tags → Snowflake tags
    for tag in contract.get("tags", []):
        safe_tag = sanitize_tag_key(tag)
        if safe_tag:
            tags[f"TAG_{safe_tag}"] = "true"

    # 4. Exposure-level labels → tags
    for key, value in exposure.get("labels", {}).items():
        sanitized_key = sanitize_tag_key(key)
        if sanitized_key:
            tags[sanitized_key] = sanitize_tag_value(str(value))

    # 5. Exposure tags → Snowflake tags
    for tag in exposure.get("tags", []):
        safe_tag = sanitize_tag_key(tag)
        if safe_tag:
            tags[f"TAG_{safe_tag}"] = "true"

    # 6. Policy governance metadata
    policy = exposure.get("policy", {})
    if policy.get("classification"):
        tags["DATA_CLASSIFICATION"] = sanitize_tag_value(policy["classification"])
    if policy.get("authn"):
        tags["AUTHN_METHOD"] = sanitize_tag_value(policy["authn"])

    # 7. Policy labels → tags
    for key, value in policy.get("labels", {}).items():
        sanitized_key = sanitize_tag_key(f"POLICY_{key}")
        if sanitized_key:
            tags[sanitized_key] = sanitize_tag_value(str(value))

    # 8. Policy tags → Snowflake tags
    for tag in policy.get("tags", []):
        safe_tag = sanitize_tag_key(tag)
        if safe_tag:
            tags[f"POLICY_{safe_tag}"] = "true"

    # 9. Sovereignty metadata (NEW in 0.7.1)
    sovereignty = contract.get("sovereignty", {})
    if sovereignty.get("jurisdiction"):
        tags["DATA_JURISDICTION"] = sanitize_tag_value(sovereignty["jurisdiction"])
    if sovereignty.get("dataResidency"):
        tags["DATA_RESIDENCY"] = "enforced"

    # Sovereignty tags
    for tag in sovereignty.get("tags", []):
        safe_tag = sanitize_tag_key(tag)
        if safe_tag:
            tags[f"SOVEREIGNTY_{safe_tag}"] = "true"

    # Last, so a label the contract writes (``labels:``, a policy) never replaces a key.
    tags.update(attribution)
    return tags
