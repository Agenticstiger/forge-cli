# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Read a ``builds[].engine`` that names dbt: ``dbt`` or ``dbt-<adapter>``.

The schema accepts any ``dbt-<adapter>`` engine. The project generator
(``engines/dbt``) and the dbt runner (``build_runners/dbt``) both read the adapter
from it, through :func:`is_dbt_engine` and :func:`dbt_engine_adapter`, so the profile
``fluid generate`` writes and the one the runner builds name the same adapter.
:func:`adapter_for_build` is the adapter the generated project targets; the Snowflake IaC
module reads it too, which may not import the dbt engine. Stdlib only: the runner and
``fluid doctor`` import it.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional

#: PyPI distributions whose dbt plugin goes by another name. dbt lists a plugin
#: under its import package, ``dbt/adapters/<name>/``, and that is the profile's
#: ``type:``. ``dbt-athena-community`` wraps ``dbt-athena``, whose package is
#: ``athena``. The dbt runner holds the same entry (``build_runners/dbt/runner.py``).
_ADAPTER_PLUGIN_NAMES = {"athena-community": "athena"}

#: ``dbt``, or ``dbt-`` and whatever follows it, case-insensitive.
_DBT_ENGINE = re.compile(r"dbt(?:-(?P<adapter>.*))?", re.IGNORECASE | re.DOTALL)


def _match(engine: Any) -> Optional["re.Match[str]"]:
    return _DBT_ENGINE.fullmatch(engine.strip()) if isinstance(engine, str) else None


def is_dbt_engine(engine: Any) -> bool:
    """True for ``dbt`` and any ``dbt-<adapter>`` engine."""
    return _match(engine) is not None


def dbt_engine_adapter(engine: Any) -> Optional[str]:
    """The dbt adapter a ``dbt-<adapter>`` engine names, as the profile's ``type:``.

    ``None`` for ``dbt`` and ``dbt-core`` (they name dbt itself, so the platform
    says which adapter) and for an engine that is not dbt. An import package spells
    a distribution's ``-`` as ``_``.
    """
    match = _match(engine)
    name = (match.group("adapter") or "").lower() if match else ""
    if not name or name == "core":
        return None
    return _ADAPTER_PLUGIN_NAMES.get(name, name.replace("-", "_"))


def build_platform(build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None) -> str:
    """The platform a build runs on, lower-cased.

    ``builds[].execution.runtime.platform`` when the build declares it, else the
    platform of the contract's first ``exposes[].binding`` (where the build's
    output lands), else ``local``. Without the binding fallback a contract that
    names its platform only on the binding got a DuckDB profile and DuckDB
    column types, whatever the binding said.
    """
    execution = build.get("execution", {}) if isinstance(build, Mapping) else {}
    runtime = execution.get("runtime", {}) if isinstance(execution, Mapping) else {}
    platform = runtime.get("platform") if isinstance(runtime, Mapping) else None
    if not platform and isinstance(contract, Mapping):
        for expose in contract.get("exposes", []) or []:
            binding = expose.get("binding") if isinstance(expose, Mapping) else None
            if isinstance(binding, Mapping) and binding.get("platform"):
                platform = binding["platform"]
                break
    return str(platform or "local").lower()


#: The adapter each platform gets a ``profiles.yml`` target for from ``fluid generate``,
#: the same dispatch as ``engines/dbt/profiles.py::_profile_for_platform``. Any other
#: platform gets DuckDB. Not the dbt runner's ``build_runners/dbt/runner.py::
#: _PLATFORM_ADAPTERS``, which also names the adapters of platforms the runner builds a
#: profile for and the generator does not (postgres, spark, athena, glue).
_PROFILE_TARGET_ADAPTERS: Dict[str, str] = {
    "gcp": "bigquery",
    "bigquery": "bigquery",
    "snowflake": "snowflake",
    "aws": "redshift",
    "redshift": "redshift",
    "databricks": "databricks",
    "local": "duckdb",
    "duckdb": "duckdb",
}

#: The adapters ``engines/dbt/profiles.py`` writes a target for.
PROFILE_TARGET_ADAPTERS = frozenset(_PROFILE_TARGET_ADAPTERS.values())


def adapter_for_build(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
) -> str:
    """Resolve the dbt profile adapter for a contract build.

    The adapter a ``dbt-<adapter>`` engine names when ``profiles.py`` writes a target
    for it, else the platform read with :func:`build_platform` through the same
    dispatch as ``profiles.py::_profile_for_platform``, so the contract ``data_type``
    always matches the adapter the generated ``profiles.yml`` targets.
    """
    named = dbt_engine_adapter(build.get("engine") if isinstance(build, Mapping) else None)
    if named in PROFILE_TARGET_ADAPTERS:
        return named
    return _PROFILE_TARGET_ADAPTERS.get(build_platform(build, contract), "duckdb")
