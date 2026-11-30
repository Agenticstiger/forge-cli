# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Read a ``builds[].engine`` that names dbt: ``dbt`` or ``dbt-<adapter>``.

The schema accepts any ``dbt-<adapter>`` engine. The project generator
(``engines/dbt``) and the dbt runner (``build_runners/dbt``) both read the adapter
from it, through these two functions, so the profile ``fluid generate`` writes and
the one the runner builds name the same adapter. Stdlib only: the runner and
``fluid doctor`` import it.
"""

from __future__ import annotations

from typing import Any, Optional

#: PyPI distributions whose dbt plugin goes by another name. dbt lists a plugin
#: under its import package, ``dbt/adapters/<name>/``, and that is the profile's
#: ``type:``. ``dbt-athena-community`` wraps ``dbt-athena``, whose package is
#: ``athena``.
_ADAPTER_PLUGIN_NAMES = {"athena-community": "athena"}


def is_dbt_engine(engine: Any) -> bool:
    """True for ``dbt`` and any ``dbt-<adapter>`` engine."""
    if not isinstance(engine, str):
        return False
    name = engine.strip().lower()
    return name == "dbt" or name.startswith("dbt-")


def dbt_engine_adapter(engine: Any) -> Optional[str]:
    """The dbt adapter a ``dbt-<adapter>`` engine names, as the profile's ``type:``.

    ``None`` for ``dbt`` and ``dbt-core`` (they name dbt itself, so the platform
    says which adapter) and for an engine that is not dbt. An import package spells
    a distribution's ``-`` as ``_``.
    """
    if not isinstance(engine, str) or not is_dbt_engine(engine):
        return None
    name = engine.strip().lower()[len("dbt-") :]
    if not name or name == "core":
        return None
    return _ADAPTER_PLUGIN_NAMES.get(name, name.replace("-", "_"))
