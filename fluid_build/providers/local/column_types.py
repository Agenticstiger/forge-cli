# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column type of a 0.8.0 contract that DuckDB has none of, on a file on this machine.

0.8.0 takes any text as a type. The cloud emitters name one their tables cannot hold;
:func:`local_type_refusals` does the same for ``platform: local``, in the same words. A text
that is not one type is :mod:`fluid_build._column_type_gate`'s.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping

from ..._column_type_gate import columns_of
from ..._open_names import LOCAL_LOAD_FORMATS
from ..._schema_versions import at_least
from ..._tool_parts import SINCE
from ...build_runners._schema_evolution import _FAMILY_OF
from ...iac import column_types
from ...util import type_table
from ...util.contract import get_expose_id
from ...util.one_type import is_one_type

#: The platforms whose files DuckDB writes here.
_LOCAL = ("local", "duckdb")
_FIX = (
    "Declare a FLUID column type such as string, integer, bigint, decimal(12,2), double, "
    "boolean, date or timestamp."
)
_LIST_SUFFIX = re.compile(r"(?:\s*\[\d*\])+$")


def local_type_refusals(contract: Any) -> List[str]:
    """One refusal for each local expose of a 0.8.0 contract with a column type, nested ones
    too, that DuckDB has none of."""
    if not isinstance(contract, Mapping) or not at_least(contract.get("fluidVersion"), SINCE):
        return []
    columns: Dict[int, List[Dict[str, str]]] = {}
    for index, name, node, _path in columns_of(contract):
        kind = node.get("type")
        if isinstance(kind, str) and is_one_type(kind):
            columns.setdefault(index, []).append({"name": name, "type": kind})
    found: List[str] = []
    for index, schema in columns.items():
        expose = contract["exposes"][index]
        binding = expose.get("binding")
        if not isinstance(binding, Mapping) or binding.get("platform") not in _LOCAL:
            continue
        # A topic or another thing that is no file has type names of its own.
        if binding.get("format") not in (None, "", *LOCAL_LOAD_FORMATS):
            continue
        refusal, _warnings = column_types.column_type_findings(
            get_expose_id(expose) or str(index), schema, _outcome, "DuckDB"
        )
        if refusal is not None:
            found.append(f"{refusal} {' '.join(refusal.remediation)}")
    return found


def _outcome(raw: Any) -> column_types.TypeOutcome:
    """Whether DuckDB has a type for ``raw``: by the table the dbt engine types a DuckDB
    model with, or by a name the schema gate of a load reads as one of DuckDB's."""
    base = _LIST_SUFFIX.sub("", column_types.split_type(raw)[0])
    if base.startswith("interval "):
        base = "interval"
    if type_table.known_type(base, "duckdb") or base in _FAMILY_OF or base == "geometry":
        return column_types.exact(base)
    return column_types.refused("which DuckDB has no column type for", _FIX)
