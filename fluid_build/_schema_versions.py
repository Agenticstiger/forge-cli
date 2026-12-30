# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every question about a ``fluidVersion``: ask here, compare none by hand.

The bundled versions are read from the file names alone. Apart from
:mod:`fluid_build.schema_manager`, which loads ``jsonschema``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Collection, FrozenSet, List, Mapping, Optional, Sequence, Tuple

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
    stable = [version for version in bundled if not is_preview(version, preview)]
    return (stable or list(bundled) or ["0.7.4"])[-1]


def latest_bundled_version() -> str:
    """The newest STABLE bundled schema version, the default for untagged contracts."""
    return newest_stable(BUNDLED_VERSIONS, PREVIEW_VERSIONS)


#: A number of more than nine digits is no version (``int`` refuses very long ones).
_VERSION = re.compile(r"\s*([0-9]{1,9})\.([0-9]{1,9})(?:\.([0-9]{1,9}))?(?:-(.*\S))?\s*\Z")

#: The lines whose schemas were removed: ``fluid validate`` and ``fluid plan`` refuse them in
#: their own words, and every other command reads such a contract as it did.
_REMOVED_LINES = ("0.4", "0.5", "0.6")


def order_key(version: object) -> Optional[Tuple[Any, ...]]:
    """Where ``version`` stands among the FLUID versions, or ``None`` when it is not one.

    A missing patch is 0. A number with a hyphen is a preview: it comes before the finished
    version of the same number and is not equal to it, and ``preview.2`` before ``preview.10``.
    """
    match = _VERSION.match(str(version))
    if match is None:
        return None
    major, minor, patch, tag = match.groups()
    parts = tuple(
        (0, int(part), "") if part.isascii() and part.isdigit() and len(part) < 10 else (1, 0, part)
        for part in (tag.split(".") if tag else ())
    )
    return (int(major), int(minor), int(patch or 0), 0 if tag else 1, parts)


def at_least(version: object, floor: str) -> bool:
    """Whether ``version`` is a version and is ``floor`` or later."""
    key, wanted = order_key(version), order_key(floor)
    return key is not None and wanted is not None and key >= wanted


def older_than(version: object, floor: str) -> bool:
    """Whether ``version`` is a version and comes before ``floor``."""
    key, wanted = order_key(version), order_key(floor)
    return key is not None and wanted is not None and key < wanted


def names_a_patch(version: object) -> bool:
    """Whether ``version`` is a version written with all three numbers."""
    match = _VERSION.match(str(version))
    return match is not None and match.group(3) is not None


def is_preview(version: object, preview: Collection[str] = PREVIEW_VERSIONS) -> bool:
    """Whether ``version`` is one a contract has to ask for: a number with a hyphen, or one
    listed in ``preview``."""
    key = order_key(version)
    return str(version) in preview or (key is not None and not key[3])


def of_a_removed_line(version: object) -> bool:
    """Whether ``version`` names 0.4, 0.5 or 0.6, whose schemas this package no longer has."""
    text = str(version).strip()
    return any(text == line or text.startswith(line + ".") for line in _REMOVED_LINES)


def is_known(version: object) -> bool:
    """Whether this package bundles the schema of ``version``."""
    return str(version).strip() in BUNDLED_VERSIONS


def why_not_act(contract: object) -> Optional[Tuple[str, str]]:
    """Why no command may act on ``contract``: ``(the error's event, the reason)``, or ``None``.

    A version this package bundles no schema for, and any ``requiredExtensions`` entry, mean a
    part of the contract would be ignored without anybody knowing what it says. A contract
    without a ``fluidVersion``, or of a line before 0.7, is left to the checks that have
    always judged it.
    """
    if not isinstance(contract, Mapping):
        return None
    version = contract.get("fluidVersion")
    key = order_key(version)
    before_07 = of_a_removed_line(version) or (key is not None and key[:2] < (0, 7))
    if version not in (None, "") and not before_07 and not is_known(version):
        return (
            "contract_version_unknown",
            f"The contract says fluidVersion {_shown(version)}, which this data-product-forge "
            f"does not know. It knows {', '.join(BUNDLED_VERSIONS)}.",
        )
    required = contract.get("requiredExtensions")
    if required not in (None, []):
        names = required if isinstance(required, list) else [required]
        return (
            "contract_required_extension_unknown",
            f"The contract lists requiredExtensions {', '.join(map(_shown, names[:5]))}, and "
            "this data-product-forge does not know any required extension. It knows FLUID "
            f"{', '.join(BUNDLED_VERSIONS)}.",
        )
    return None


def _shown(value: object) -> str:
    """``value`` from a contract as an error may quote it: one line, and not a long one."""
    return repr(str(value)[:64])


def is_newer_than_default(version: str) -> bool:
    """Whether ``version`` is newer than the default: what a text calls a preview."""
    return older_than(latest_bundled_version(), version)


def schema_label(version: str) -> str:
    """``0.7.7 preview`` while ``version`` is newer than the default, else ``0.7.7``."""
    return f"{version} preview" if is_newer_than_default(version) else version


def marked_if_preview(version: str) -> str:
    """``0.7.7 (preview)`` while ``version`` is newer than the default, else ``0.7.7``."""
    return f"{version} (preview)" if is_newer_than_default(version) else version
