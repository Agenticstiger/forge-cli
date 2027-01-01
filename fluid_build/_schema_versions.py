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

#: A number with ``-preview.N`` is a preview: the hyphen says so, no list.
SCHEMA_FILE_PATTERN = re.compile(r"^fluid-schema-(\d+\.\d+(?:\.\d+)?(?:-preview\.\d+)?)\.json$")


def _in_order(version: str) -> Tuple[int, ...]:
    number, _, preview = version.partition("-preview.")
    numbers = [int(part) for part in number.split(".")]
    finished = (0, int(preview)) if preview else (1, 0)
    return (*numbers, *[0] * (3 - len(numbers)), *finished)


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
# (0.7.7 was promoted to stable with the first preview of 0.8.0, whose name
# says that it is one, so no entry is left here.)
PREVIEW_VERSIONS: FrozenSet[str] = frozenset()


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


def newer_preview(version: object) -> Optional[str]:
    """The bundled preview that took the place of ``version``, an earlier preview of the same
    number, or ``None``. Only the newest preview of a number is read."""
    key = order_key(version)
    if key is None or key[3] or key[4][0] != (1, 0, "preview"):
        return None
    for known in BUNDLED_VERSIONS:
        found = order_key(known)
        if found is not None and not found[3] and found[:3] == key[:3] and key < found:
            return known
    return None


def why_preview_replaced(version: object) -> Optional[str]:
    """Why ``version`` is not read, when a newer preview of its number is bundled."""
    newest = newer_preview(version)
    if newest is None:
        return None
    return (
        f"The contract says fluidVersion {_shown(version)}, an earlier preview. This "
        f"data-product-forge reads only the newest one: set fluidVersion to '{newest}' and "
        "check the contract with fluid validate."
    )


def from_08_on(version: object) -> bool:
    """Whether ``version`` is 0.8 or later, a preview of it included. Such a contract writes
    each name as it is meant, and its quality rules mean what FLUID 0.8.0 says. Of such a
    version no schema is downloaded, written to the download cache or read from it: a release
    from before this one would read the file there and act on a contract it does not know."""
    key = order_key(version)
    return key is not None and key[:2] >= (0, 8)


def why_no_schema(version: object) -> str:
    """What to say when there is no schema of ``version`` to check a contract against."""
    said = f"Schema not available for version {version}"
    if not from_08_on(version):
        return said
    return (
        f"{said}: this data-product-forge does not know it. It knows "
        f"{', '.join(BUNDLED_VERSIONS)}. Upgrade data-product-forge."
    )


def why_not_act(contract: object) -> Optional[Tuple[str, str]]:
    """Why no command may act on ``contract``: ``(the error's event, the reason)``, or ``None``.

    A version this package bundles no schema for, and a ``requiredExtensions`` entry that is no
    extension of Forge (:mod:`fluid_build._forge_extensions`), mean a part of the contract would
    be ignored without anybody knowing what it says. Either form of a contract is judged as it
    is written. A contract without a ``fluidVersion``, or of a line before 0.7, is left to the
    checks that have always judged it. So do an earlier preview, and a tool part at its old
    place in a contract of 0.8.0 (:mod:`fluid_build._tool_parts`).
    """
    if not isinstance(contract, Mapping):
        return None
    version = contract.get("fluidVersion")
    read_here: FrozenSet[str] = frozenset()
    if from_08_on(version):
        from ._forge_extensions import as_written, names  # it asks this module for the version

        contract, read_here = as_written(contract), names()
    key = order_key(version)
    before_07 = of_a_removed_line(version) or (key is not None and key[:2] < (0, 7))
    replaced = why_preview_replaced(version)
    if replaced is not None:
        return "contract_preview_replaced", replaced
    if version not in (None, "") and not before_07 and not is_known(version):
        return (
            "contract_version_unknown",
            f"The contract says fluidVersion {_shown(version)}, which this data-product-forge "
            f"does not know. It knows {', '.join(BUNDLED_VERSIONS)}.",
        )
    required = contract.get("requiredExtensions")
    listed = [] if required is None else required if isinstance(required, list) else [required]
    unread = [name for name in listed if not (isinstance(name, str) and name in read_here)]
    if unread:
        known = f"FLUID {', '.join(BUNDLED_VERSIONS)}."
        if read_here:  # from 0.8 on: only those it does not know are named, beside those it does
            said = (
                "which this data-product-forge does not know. It knows the extensions "
                f"{', '.join(sorted(read_here))} and {known}"
            )
        else:
            said = (
                "and this data-product-forge does not know any required extension. "
                f"It knows {known}"
            )
        return (
            "contract_required_extension_unknown",
            f"The contract lists requiredExtensions {', '.join(map(_shown, unread[:5]))}, {said}",
        )
    from ._column_type_gate import why_not_act as why_type  # it asks this module too
    from ._tool_parts import refusal  # it asks this module for the version

    reason = refusal(contract)
    return ("contract_tool_part_not_read", reason) if reason else why_type(contract)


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
