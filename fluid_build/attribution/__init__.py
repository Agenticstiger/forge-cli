# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Cost attribution: the key registry, the resource classification and the plan block.

Stdlib only at module scope; ``block`` imports the IaC plugins when it builds a block.
"""

from fluid_build.attribution.keys import (
    CANONICAL_KEYS,
    CLOUDS,
    LEGACY_SPELLINGS,
    attribution_values,
    environment_from_args,
    key_set,
    product_hash,
    resolve_environment,
    tags_for,
    use_environment,
)

__all__ = [
    "CANONICAL_KEYS",
    "CLOUDS",
    "LEGACY_SPELLINGS",
    "attribution_values",
    "environment_from_args",
    "key_set",
    "product_hash",
    "resolve_environment",
    "tags_for",
    "use_environment",
]
