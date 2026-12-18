# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ODCS and ODPS versions a registrar sends, whatever the exporters' defaults.

A catalog reads the standard versions it reads. The exporters write their default
version unless asked, and that default moves when a newer version becomes the
standard one; a registrar that sent whatever the default was would change what it
sends to its catalog with it. So each registrar names the versions its catalog was
verified to accept, and its payload is rendered in those.
"""

from __future__ import annotations

from typing import Any, Optional


def _declared_version(document_yaml: Optional[str]) -> Optional[str]:
    if not document_yaml:
        return None
    import yaml

    try:
        parsed = yaml.safe_load(document_yaml)
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, dict):
        return None
    version = parsed.get("apiVersion")
    return str(version) if version else None


def at_versions(payload: Any, *, odcs: Optional[str], odps: Optional[str]) -> Any:
    """``payload`` with its ODCS documents in version ``odcs`` and its ODPS one in
    ``odps``; ``None`` keeps whatever the payload has. Rendered again only when a
    document declares another version."""
    stale = (
        bool(odps)
        and payload.specs.odps_yaml
        and (_declared_version(payload.specs.odps_yaml) != odps)
    )
    stale = stale or (
        bool(odcs)
        and any(
            asset.odcs_yaml and _declared_version(asset.odcs_yaml) != odcs
            for asset in payload.assets
        )
    )
    if not stale:
        return payload
    from fluid_build.api.catalog_publication import CatalogPublicationPayload

    return CatalogPublicationPayload.from_contract(
        payload.contract,
        {column: list(labels) for column, labels in payload.classifications.items()},
        odcs_version=odcs,
        odps_version=odps,
    )


__all__ = ["at_versions"]
