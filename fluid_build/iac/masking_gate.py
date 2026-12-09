# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which builds apply an expose's ``policy.privacy.masking``.

One source of truth for the question every cloud asks of a masked expose. Only forge-cli's
DuckDB acquisition runner masks, at landing, before the rows leave the machine
(``build_runners/_masking.py``); a dbt model, another engine, or no build at all writes rows
nothing masked. The Databricks emitter refuses an expose that declares masking nothing
applies (``iac/providers/databricks.py``), reading its reason from here.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from ..util.contract import builds_writing_expose, is_duckdb_acquisition_build


def describe_writer(build: Mapping[str, Any]) -> str:
    engine = build.get("engine")
    parts = [f"engine {engine!r}" if engine else "no engine"]
    if build.get("pattern"):
        parts.append(f"pattern {build.get('pattern')!r}")
    return f"build {build.get('id')!r} ({', '.join(parts)})"


def masking_unapplied_reason(exposure: Mapping[str, Any], builds: Any) -> Optional[str]:
    """Why no mask would be applied to this expose's rows, or ``None`` when one is.

    ``policy.privacy.masking`` is applied by the DuckDB acquisition runner at landing, before
    the rows leave the machine (``build_runners/_masking.py``), so it holds on a table only
    when every build that writes the table is such a build (``is_duckdb_acquisition_build``).
    A dbt model, another engine, or no build at all writes rows nothing masked.
    """
    writers = builds_writing_expose(exposure.get("exposeId"), builds)
    if not writers:
        return "no build writes it, so nothing would apply the mask."
    unmasked = [build for build in writers if not is_duckdb_acquisition_build(build)]
    if not unmasked:
        return None
    return (
        f"{', '.join(describe_writer(build) for build in unmasked)} "
        f"{'writes' if len(unmasked) == 1 else 'write'} it and applies no mask."
    )
