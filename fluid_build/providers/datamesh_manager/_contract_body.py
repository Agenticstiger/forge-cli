# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An ODCS document in the form Entropy Data reads.

The registrar (``fluid publish --target datamesh_manager``) and the native provider
(``fluid datamesh-manager publish``) send the same ODCS document to the same server, so
the one adaptation both make is here.

ODCS 3.1 and 3.2 let a custom quality check's ``implementation`` be a string or an
object, and the export carries the freshness rule's as an object. Entropy models it as a
string and answers HTTP 500 to an object. The adaptation is at the one catalog that needs
it, so the export stays spec-valid for every other reader: a dict (or list)
``implementation`` goes out as JSON with sorted keys, so the same rule is the same bytes
on every publish and a re-publish does not diff. A string is left as it is.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict, Mapping


def _stringify_implementation(check: Any) -> None:
    """In place: a quality check's dict or list ``implementation`` becomes JSON text."""
    if isinstance(check, dict) and isinstance(check.get("implementation"), (dict, list)):
        check["implementation"] = json.dumps(
            check["implementation"], sort_keys=True, ensure_ascii=False, default=str
        )


def _stringify_quality_implementations(node: Any) -> None:
    """In place: every ``quality[].implementation`` that is a dict or a list becomes JSON text."""
    if isinstance(node, list):
        for item in node:
            _stringify_quality_implementations(item)
        return
    if not isinstance(node, dict):
        return
    for key, value in node.items():
        if key == "quality" and isinstance(value, list):
            for check in value:
                _stringify_implementation(check)
        _stringify_quality_implementations(value)


def entropy_contract_body(document: Mapping[str, Any]) -> Dict[str, Any]:
    """A copy of the ODCS ``document`` in the form Entropy accepts; ``document`` is not changed."""
    adapted = copy.deepcopy(dict(document))
    _stringify_quality_implementations(adapted)
    return adapted


__all__ = ["entropy_contract_body"]
