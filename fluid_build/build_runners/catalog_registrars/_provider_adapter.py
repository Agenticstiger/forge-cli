# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Adapter — expose an async ``BaseCatalogProvider`` as a sync
``CatalogRegistrar`` so the two top-level surface targets
(``fluid-command-center`` and ``datamesh-manager``) are reachable from
the acquisition-pipeline ``properties.catalog.register: [...]`` path.

The symmetric counterpart of ``providers/catalogs/_registrar_adapter.py``.
Together they make every catalog backend reachable from both surfaces.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from fluid_build.api.catalog import CatalogRegistrar, RegistrationResult
from fluid_build.util.run_coroutine import run_blocking

LOG = logging.getLogger("fluid.acquire.catalog.provider_adapter")


@dataclass
class ProviderBackedRegistrar(CatalogRegistrar):
    """Wrap an async ``BaseCatalogProvider`` instance behind the sync
    ``CatalogRegistrar`` Protocol.

    The provider is constructed lazily so registrar instantiation at
    module import does not pull in optional HTTP dependencies for
    targets the user never publishes to.
    """

    target: str = "provider-backed"
    provider_name: str = ""
    config: Dict[str, Any] = field(default_factory=dict)
    _provider: Optional[Any] = None  # BaseCatalogProvider (lazy)

    def _resolved_provider(self):
        if self._provider is None:
            from fluid_build.providers.catalogs import get_catalog_provider

            self._provider = get_catalog_provider(self.provider_name or self.target, self.config)
        return self._provider

    def register(
        self,
        product_id: str,
        expose_id: str,
        contract: Dict[str, Any],
        classifications: Dict[str, List[str]],
    ) -> RegistrationResult:
        urn = f"forge://{product_id}/{expose_id}"
        try:
            provider = self._resolved_provider()
            asset = provider.map_contract_to_asset(contract)
            try:
                import yaml as _yaml

                from fluid_build._forge_extensions import as_written

                asset.contract_yaml = _yaml.safe_dump(as_written(contract), sort_keys=False)
            except Exception:  # noqa: BLE001 — best-effort serialisation
                LOG.debug("contract_yaml round-trip failed for %s", product_id, exc_info=True)
            publish_result = run_blocking(provider.publish(asset))
        except Exception as exc:  # noqa: BLE001
            return RegistrationResult(target=self.target, urn=urn, succeeded=False, error=str(exc))
        return RegistrationResult(
            target=self.target,
            urn=publish_result.catalog_url or urn,
            succeeded=publish_result.success,
            error=publish_result.error,
            metadata=publish_result.details or {},
        )

    def unregister(self, product_id: str, expose_id: str) -> RegistrationResult:
        urn = f"forge://{product_id}/{expose_id}"
        try:
            provider = self._resolved_provider()
            ok = run_blocking(provider.delete(product_id))
        except Exception as exc:  # noqa: BLE001
            return RegistrationResult(target=self.target, urn=urn, succeeded=False, error=str(exc))
        return RegistrationResult(target=self.target, urn=urn, succeeded=bool(ok))


__all__ = ["ProviderBackedRegistrar"]
