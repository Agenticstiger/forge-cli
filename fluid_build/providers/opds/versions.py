# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Linux Foundation ODPS versions the exporter can write, and how a version is spelled.

The Open Data Product Specification names its version in the document's ``version`` as
``<major>.<minor>`` (``4.1``, ``4.2``). The exporter writes one of the versions below, chosen
by the caller: :data:`DEFAULT_VERSION` unless asked, so nothing that already exports
(``fluid odps export``, ``fluid generate standard``) changes when a newer version is
vendored. A version is supported when its JSON Schema is vendored next to this module
(``opds-schema-v<version>.0.json``): the document an export writes is validated against the
schema of the version it declares.

``4.2`` names its data access interfaces and data contracts in profiles (``default`` is
required) and a data access item states its ``outputPortType``; the exporter writes that
shape for ``4.2`` and the ``4.1`` shape for ``4.1``. A document is never converted from one
version to the other: the version is the caller's choice, made again for each export.

The schema URL of each version is the one the specification publishes it at.
"""

from __future__ import annotations

import re
from typing import Any, Optional, Tuple

from fluid_build.providers.base import ProviderError

#: Every version with a vendored schema, oldest first.
SUPPORTED_VERSIONS: Tuple[str, ...] = ("4.1", "4.2")

#: What an export writes unless it is asked for another version.
DEFAULT_VERSION = "4.1"

#: The newest version the exporter writes.
NEWEST_VERSION = SUPPORTED_VERSIONS[-1]

_SPELLING = re.compile(r"[vV]?(\d+)\.(\d+)(?:\.0)?", re.ASCII)


class OpdsVersionError(ProviderError):
    """A version the exporter does not write. The message names the ones it does."""


def normalize_version(value: Any) -> str:
    """``"4.2"``, ``"v4.2"``, ``"4.2.0"`` and ``4.2`` as ``"4.2"``; ``None`` is the default.

    Raises :class:`OpdsVersionError`, naming every supported version, for a spelling that is
    not a version or one that has no vendored schema.
    """
    if value is None or value == "":
        return DEFAULT_VERSION
    match = _SPELLING.fullmatch(str(value).strip())
    version = f"{match.group(1)}.{match.group(2)}" if match else None
    if version not in SUPPORTED_VERSIONS:
        raise OpdsVersionError(
            f"ODPS version {str(value)[:40]!r} is not one the exporter writes "
            f"(supported: {', '.join(SUPPORTED_VERSIONS)})"
        )
    return version


def schema_url(version: str) -> str:
    """The URL the specification publishes the schema of ``version`` at (already normalized)."""
    return f"https://opendataproducts.org/v{version}/schema/odps.json"


def version_of(document: Any) -> Optional[str]:
    """The supported version a document declares in ``version``, else ``None``.

    ``None`` for a document that declares no version, or one with no vendored schema: the
    caller then validates against the default schema.
    """
    declared = document.get("version") if hasattr(document, "get") else None
    if not isinstance(declared, (str, int, float)) or isinstance(declared, bool):
        return None
    try:
        return normalize_version(declared) if declared != "" else None
    except OpdsVersionError:
        return None


def at_least(version: str, minimum: str) -> bool:
    """Whether ``version`` is ``minimum`` or newer (both normalized)."""
    return SUPPORTED_VERSIONS.index(version) >= SUPPORTED_VERSIONS.index(minimum)


__all__ = [
    "DEFAULT_VERSION",
    "NEWEST_VERSION",
    "OpdsVersionError",
    "SUPPORTED_VERSIONS",
    "at_least",
    "normalize_version",
    "schema_url",
    "version_of",
]
