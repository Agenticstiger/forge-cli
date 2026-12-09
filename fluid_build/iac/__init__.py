# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Modular IaC emitter framework: compile a FLUID contract to OpenTofu ``.tf.json``.

forge-cli's autogenerator path: rather than re-implementing per-cloud
provisioning, it *compiles* the contract to OpenTofu configuration and
delegates apply / state / drift to ``tofu``.

One ``IacProviderPlugin`` per cloud is the unit of modularity. A new
cloud plugs in by adding a module under ``iac/providers/`` and calling
``register_builtin_iac_plugin`` (by module and class name): zero edits to the framework core (the
dbt-adapter pattern).
"""

from __future__ import annotations

from .base import IacProviderPlugin
from .cutover import OPENTOFU_DEFAULT_PROVIDERS, default_engine, resolve_engine
from .importer import ImportBlock
from .module import assemble_tofu_document, build_module, provider_config, render_tofu_json
from .provider_match import is_cloud
from .registry import (
    IAC_PLUGINS,
    discover_iac_entrypoints,
    get_iac_plugin,
    known_iac_platforms,
    register_builtin_iac_plugin,
    register_iac_plugin,
)
from .shadow import LogicalResource, ShadowReport, shadow_compare
from .versions import PROVIDER_PINS, REQUIRED_TOFU_VERSION, required_providers

__all__ = [
    "IacProviderPlugin",
    "ImportBlock",
    "IAC_PLUGINS",
    "is_cloud",
    "register_iac_plugin",
    "register_builtin_iac_plugin",
    "get_iac_plugin",
    "discover_iac_entrypoints",
    "known_iac_platforms",
    "assemble_tofu_document",
    "build_module",
    "provider_config",
    "render_tofu_json",
    "PROVIDER_PINS",
    "REQUIRED_TOFU_VERSION",
    "required_providers",
    "OPENTOFU_DEFAULT_PROVIDERS",
    "default_engine",
    "resolve_engine",
    "LogicalResource",
    "ShadowReport",
    "shadow_compare",
]


# ── Built-in plugins: named on import (one per cloud), imported on first use ──
# Each emitter is thousands of lines, and `fluid validate` reaches this package for
# helpers that need none of them, so a cloud's module loads when its plugin is read
# (`get_iac_plugin(name)`, `IAC_PLUGINS[name]`) and not before.
register_builtin_iac_plugin("aws", f"{__name__}.providers.aws", "AwsIacPlugin")
register_builtin_iac_plugin("confluent", f"{__name__}.providers.confluent", "ConfluentIacPlugin")
register_builtin_iac_plugin("databricks", f"{__name__}.providers.databricks", "DatabricksIacPlugin")
register_builtin_iac_plugin("gcp", f"{__name__}.providers.gcp", "GcpIacPlugin")
register_builtin_iac_plugin("kafka", f"{__name__}.providers.kafka", "KafkaIacPlugin")
register_builtin_iac_plugin("snowflake", f"{__name__}.providers.snowflake", "SnowflakeIacPlugin")

# External clouds (pip-installed, entry-point group ``fluid_build.iac_providers``)
# are NOT discovered here: ``get_iac_plugin(name)`` loads one by name, the first
# time a contract's platform needs it. Importing this package, and so
# ``fluid --help``, never imports third-party code. A plugin can add a platform;
# it cannot replace a built-in (``registry.reserved_iac_names``).
