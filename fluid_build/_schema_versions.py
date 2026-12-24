# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The contract schema versions this package bundles, read from the file names alone.

Apart from :mod:`fluid_build.schema_manager` because that module loads ``jsonschema``, which a
command that only writes a version into a contract does not need.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Collection, FrozenSet, List, Sequence, Tuple

SCHEMA_FILE_PATTERN = re.compile(r"^fluid-schema-(\d+\.\d+(?:\.\d+)?)\.json$")


def _in_order(version: str) -> Tuple[int, ...]:
    numbers = [int(part) for part in version.split(".")]
    return (*numbers, *[0] * (3 - len(numbers)))


def bundled_versions() -> List[str]:
    """The version of each bundled schema file, oldest first."""
    folder = Path(__file__).parent / "schemas"
    found = {m.group(1) for f in folder.glob("*.json") if (m := SCHEMA_FILE_PATTERN.match(f.name))}
    return sorted(found or {"0.7.1", "0.7.2", "0.7.3", "0.7.4"}, key=_in_order)


BUNDLED_VERSIONS: List[str] = bundled_versions()

# Preview / opt-in schema versions: bundled and fully validatable when a
# contract explicitly declares ``fluidVersion``, but deliberately EXCLUDED
# from ``latest_bundled_version`` so adding one never silently re-defaults
# untagged contracts (which would churn plan/bundle digests install-wide —
# RFC-streaming-extension §8). Graduate a version by removing it here.
#
# This mirrors Kubernetes' API-version lifecycle: an *alpha* version is
# served (validatable) but disabled-by-default behind a feature gate; it
# becomes the default only on promotion to stable/GA. Here PREVIEW_VERSIONS
# is the feature gate and removing an entry is the GA promotion.
# (0.7.5 was promoted to stable 2026-07-18: Redshift-Serverless/Kinesis
# bindingLocation fields + the vector/embeddings vectorConfig output port.
# 0.7.6 opened as the next preview, identical at open.)
# (0.7.6 was promoted to stable 2026-10-29, against the criteria #752 wrote
# down: packaging modes, engine flink, the continuous trigger,
# identity-keyed overlay merges, column masking and row filters, and the
# exporter fields. 0.7.7 opened as the next preview, identical at open.)
PREVIEW_VERSIONS: FrozenSet[str] = frozenset({"0.7.7"})


def newest_stable(bundled: Sequence[str], preview: Collection[str]) -> str:
    """The newest of ``bundled`` that is no preview, else the newest there is."""
    stable = [version for version in bundled if version not in preview]
    return (stable or list(bundled) or ["0.7.4"])[-1]


def latest_bundled_version() -> str:
    """The newest STABLE bundled schema version, the default for untagged contracts."""
    return newest_stable(BUNDLED_VERSIONS, PREVIEW_VERSIONS)
