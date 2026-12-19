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

from fluid_build.providers._export_safety import DROP, report_left_out, strip_internal


def published(value: Any, where: str, *, in_location: bool = False) -> Any:
    """``value`` as a document sent to Entropy may carry it, or ``None`` when nothing of it may go.

    It loses what names or holds a credential or a connection, by the rule every export is held
    to (``providers/_export_safety``); one warning says how many values were left out, never
    which. ``in_location`` says ``value`` is, or sits in, a binding's ``location``.
    """
    dropped = [0]
    kept = strip_internal(value, dropped, in_location)
    report_left_out(where, dropped[0])
    return None if kept is DROP else kept


def sendable(contract: Mapping[str, Any]) -> Mapping[str, Any]:
    """``contract`` without the strings a dry run would print masked, so a native publish sends
    what its preview shows (:func:`~fluid_build.util.contract.without_masked_text`)."""
    from fluid_build.util.contract import without_masked_text

    dropped = [0]
    kept = without_masked_text(contract, dropped)
    report_left_out("the contract a Data Mesh Manager publish sends", dropped[0])
    return kept


def _text_keys(value: Any) -> Any:
    """``value`` with every mapping key as text: YAML allows ``1: a``, and JSON cannot sort a
    mix of numbers and text."""
    if isinstance(value, dict):
        return {str(key): _text_keys(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_text_keys(item) for item in value]
    return value


def _stringify_implementation(check: Any) -> None:
    """In place: a quality check's dict or list ``implementation`` becomes JSON text."""
    if isinstance(check, dict) and isinstance(check.get("implementation"), (dict, list)):
        check["implementation"] = json.dumps(
            _text_keys(check["implementation"]), sort_keys=True, ensure_ascii=False, default=str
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


__all__ = ["entropy_contract_body", "published", "sendable"]
