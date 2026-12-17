# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/snowflake/util/metadata.py
"""
Snowflake metadata extraction utilities.

Mirrors GCP's label extraction approach for Snowflake tags and metadata.
"""

from typing import Any, Dict


def extract_snowflake_tags(contract: Dict[str, Any], exposure: Dict[str, Any]) -> Dict[str, str]:
    """The Snowflake tags of the exposure's table or view: the ones ``fluid apply`` sets.

    The OpenTofu emitter plans them (``iac/providers/snowflake_tags.py``): the cost-attribution
    keys, the product's own tags, the contract's labels, classification and lineage, and the
    expose's own. The plan file shows what apply writes, from the same function.

    Args:
        contract: FLUID contract dict
        exposure: Exposure specification dict

    Returns:
        Dictionary of Snowflake tag name -> value mappings
    """
    from fluid_build.iac.providers.snowflake_tags import expose_tags

    return expose_tags(contract, exposure)
