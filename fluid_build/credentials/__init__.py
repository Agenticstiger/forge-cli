# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
FLUID CLI - Unified Credential Management

Secure credential resolution across all providers with multiple sources:
- CLI arguments (highest priority)
- Environment variables
- .env files
- OS Keyring (macOS Keychain, Windows Credential Manager, Linux Secret Service)
- The operator's secret store, when FLUID_CREDENTIAL_STORE names one
  (OpenBao / Vault KV v2, AWS Secrets Manager), through fluid_build.secrets
- Provider defaults (e.g. GCP ADC)
- Interactive prompts (lowest priority)
"""

import copy
import threading
from typing import Any, Callable, Dict, Optional, Tuple, cast

from .adapters import (
    AWSCredentialAdapter,
    GCPCredentialAdapter,
    SnowflakeCredentialAdapter,
)
from .resolver import (
    BaseCredentialResolver,
    CredentialConfig,
    CredentialError,
    CredentialSource,
)

# Convenience functions. One adapter per provider AND configuration: a library caller that serves
# several projects (another project root or environment) gets that project's own adapter, never
# the first caller's resolved values. Bounded, oldest first out.
_MAX_ADAPTERS = 32
_adapters: Dict[Tuple[Any, ...], BaseCredentialResolver] = {}
# Held across the get, build, evict and insert, so concurrent first calls for one key build one adapter.
_adapters_lock = threading.Lock()


def _hashable_or_id(value: Any) -> Any:
    """``value`` itself when it can be a dict key, else its ``id``."""
    try:
        hash(value)
    except TypeError:
        return id(value)
    return value


def _adapter_key(provider: str, config: Optional[CredentialConfig]) -> Tuple[Any, ...]:
    """What an adapter's resolution depends on: the provider and the configuration's fields."""
    if config is None:
        return (provider, None)
    sources = tuple(config.required_sources) if config.required_sources else None
    return (
        provider,
        None if config.project_root is None else str(config.project_root),
        config.environment,
        config.allow_prompt,
        config.cache_duration_seconds,
        sources,
        _hashable_or_id(config.on_keyring_save),
    )


def _own_copy(config: Optional[CredentialConfig]) -> Optional[CredentialConfig]:
    """A copy the adapter keeps, so a caller that changes its config after the first call does not
    change the adapter another caller is handed for the config as it was."""
    return None if config is None else copy.copy(config)


def _cached_adapter(
    provider: str, config: Optional[CredentialConfig], build: Callable[[], BaseCredentialResolver]
) -> BaseCredentialResolver:
    key = _adapter_key(provider, config)
    with _adapters_lock:
        adapter = _adapters.get(key)
        if adapter is None:
            adapter = build()
            while len(_adapters) >= _MAX_ADAPTERS:
                _adapters.pop(next(iter(_adapters)), None)
            _adapters[key] = adapter
        return adapter


def get_snowflake_adapter(config: CredentialConfig = None) -> SnowflakeCredentialAdapter:
    """Get or create the Snowflake credential adapter for ``config``."""
    adapter = _cached_adapter(
        "snowflake", config, lambda: SnowflakeCredentialAdapter(config=_own_copy(config))
    )
    return cast(SnowflakeCredentialAdapter, adapter)


def get_gcp_adapter(config: CredentialConfig = None) -> GCPCredentialAdapter:
    """Get or create the GCP credential adapter for ``config``."""
    adapter = _cached_adapter("gcp", config, lambda: GCPCredentialAdapter(config=_own_copy(config)))
    return cast(GCPCredentialAdapter, adapter)


def get_aws_adapter(config: CredentialConfig = None) -> AWSCredentialAdapter:
    """Get or create the AWS credential adapter for ``config``."""
    adapter = _cached_adapter("aws", config, lambda: AWSCredentialAdapter(config=_own_copy(config)))
    return cast(AWSCredentialAdapter, adapter)


def get_adapter(provider: str, config: CredentialConfig = None) -> BaseCredentialResolver:
    """Get credential adapter for any provider."""
    adapters = {
        "snowflake": get_snowflake_adapter,
        "gcp": get_gcp_adapter,
        "aws": get_aws_adapter,
    }

    adapter_func = adapters.get(provider.lower())
    if not adapter_func:
        raise ValueError(f"Unknown provider: {provider}")

    return adapter_func(config)


__all__ = [
    "BaseCredentialResolver",
    "CredentialConfig",
    "CredentialSource",
    "CredentialError",
    "SnowflakeCredentialAdapter",
    "GCPCredentialAdapter",
    "AWSCredentialAdapter",
    "get_snowflake_adapter",
    "get_gcp_adapter",
    "get_aws_adapter",
    "get_adapter",
]
