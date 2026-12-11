# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Per-provider apply-engine registry.

``fluid apply`` resolves its engine per provider — there is no user-facing
switch. A provider listed in ``OPENTOFU_DEFAULT_PROVIDERS`` compiles its
contract to ``.tf.json`` and runs ``tofu``; any other provider keeps its
native apply. The OpenTofu migration cut the clouds over one at a time
behind this registry (the strangler-fig pattern — see ``AUTOGEN_SPIKE.md``);
it is now the stable extension point for adding a new cloud.
"""

from __future__ import annotations

from typing import FrozenSet, Optional

#: Providers whose default apply engine is OpenTofu. A cutover PR adds a
#: name here and, in the same PR, retires that provider's native CRUD.
#:
#: ``gcp``, ``aws``, ``snowflake`` — all cut over: their ``actions/``
#: packages and native apply paths are retired (see ``AUTOGEN_SPIKE.md``);
#: ``fluid apply`` compiles their contracts to ``.tf.json`` and runs
#: ``tofu``. The OpenTofu engine is the default for every provider.
#: ``databricks`` was born on it: its planner (``providers/databricks``) only
#: plans, so there is no native CRUD to retire. So was ``kafka``: it creates topics
#: through OpenTofu and has no native path, and only ``--provider kafka`` selects it
#: (``provider_match.COMPANION_CLOUDS``).
OPENTOFU_DEFAULT_PROVIDERS: FrozenSet[str] = frozenset(
    {"aws", "gcp", "snowflake", "confluent", "databricks", "kafka"}
)


def default_engine(provider: str) -> str:
    """Return the default apply engine (``native``/``opentofu``) for ``provider``.

    ``OPENTOFU_DEFAULT_PROVIDERS`` stays authoritative for the in-tree clouds
    — it is the strangler-fig cutover switch, and a cloud with an emitter but
    no entry in the set is deliberately still on its native path.

    An **out-of-tree** cloud, served by an entry point in the
    ``fluid_build.iac_providers`` group, cannot appear in that frozenset without
    a core edit. Such a plugin exists only to emit an OpenTofu module, so a
    platform it serves routes to the OpenTofu engine. This is the point where
    the plugin is loaded (``get_iac_plugin``): only a platform that is not
    in-tree and not ``local`` triggers an entry-point lookup, and a plugin the
    allow/block policy or the version gate refused routes ``native``, so it
    is reported as unsupported rather than half-run.
    """
    if provider in OPENTOFU_DEFAULT_PROVIDERS:
        return "opentofu"
    # Local import: ``iac/__init__`` registers every provider plugin by name
    # (none is imported until read), and this module is imported on the apply cold path.
    try:
        from .registry import IAC_ENTRYPOINT_PLUGINS, get_iac_plugin

        # Only a plugin LOADED from the entry-point group counts: an in-tree
        # cloud missing from the frozenset is deliberately still native.
        if provider and get_iac_plugin(provider) is not None:
            if provider.strip().lower().replace("-", "_") in IAC_ENTRYPOINT_PLUGINS:
                return "opentofu"
    except Exception:  # noqa: BLE001 — registry unavailable → the safe default
        pass
    return "native"


def resolve_engine(explicit: Optional[str], provider: str) -> str:
    """Resolve the apply engine for a run.

    A non-``None`` ``explicit`` (``native``/``opentofu``) is a programmatic
    override and wins; ``None`` or ``"auto"`` means "no override" — the
    per-provider default from ``OPENTOFU_DEFAULT_PROVIDERS`` applies.
    """
    if explicit in ("native", "opentofu"):
        return explicit
    return default_engine(provider)
