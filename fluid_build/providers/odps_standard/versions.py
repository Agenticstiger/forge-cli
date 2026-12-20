# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Bitol Open Data Product Standard versions the exporter can write, and how one is spelled.

Bitol's ODPS names its version in ``apiVersion`` as ``v<major>.<minor>.<patch>``. The exporter
writes one of :data:`~.validation.SUPPORTED_API_VERSIONS`, chosen by the caller:
:data:`~.validation.DEFAULT_API_VERSION` unless asked, so nothing that already exports
(``fluid odps export``, ``fluid generate standard``) changes when a newer version is
vendored. ``v1.1.0`` adds the top-level ``type`` (sourceAligned, aggregate, consumerAligned),
which the exporter writes from the contract's ``metadata.productType``.
"""

from __future__ import annotations

import re
from typing import Any

from fluid_build.providers.base import ProviderError

from .validation import DEFAULT_API_VERSION, SUPPORTED_API_VERSIONS

#: The newest version the exporter writes.
NEWEST_API_VERSION = SUPPORTED_API_VERSIONS[-1]

_SPELLING = re.compile(r"[vV]?(\d+)\.(\d+)\.(\d+)", re.ASCII)


class BitolVersionError(ProviderError):
    """A version the exporter does not write. The message names the ones it does."""


def normalize_api_version(value: Any) -> str:
    """``"1.1.0"``, ``"v1.1.0"`` and ``"V1.1.0"`` as ``"v1.1.0"``; ``None`` is the default.

    Raises :class:`BitolVersionError`, naming every supported version, for a spelling that is
    not a version or one the exporter does not write.
    """
    if value is None or value == "":
        return DEFAULT_API_VERSION
    match = _SPELLING.fullmatch(str(value).strip())
    version = f"v{match.group(1)}.{match.group(2)}.{match.group(3)}" if match else None
    if version not in SUPPORTED_API_VERSIONS:
        supported = ", ".join(v.lstrip("v") for v in SUPPORTED_API_VERSIONS)
        raise BitolVersionError(
            f"Bitol ODPS version {str(value)[:40]!r} is not one the exporter writes "
            f"(supported: {supported})"
        )
    return version


__all__ = [
    "BitolVersionError",
    "DEFAULT_API_VERSION",
    "NEWEST_API_VERSION",
    "SUPPORTED_API_VERSIONS",
    "normalize_api_version",
]
