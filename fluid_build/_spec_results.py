# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What FLUID 0.8 says about a contract beyond its schema: not consistent, and advice.

``fluid validate`` has three results for such a contract. Not valid is the schema's. Not
consistent is an error of the event :data:`INCONSISTENT`, by the rules of
:mod:`fluid_build._consistency`. Advice is a note of the event :data:`ADVICE`, from the
``advice.json`` bundled with the version: a JSON Schema whose refusals never make a contract
invalid. A contract of 0.7 gets neither.

``jsonschema`` is imported when advice is asked for, not before.
"""

from __future__ import annotations

import functools
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ._consistency import RULES, problems
from ._schema_versions import BUNDLED_VERSIONS, at_least
from ._tool_parts import SINCE, pointer
from ._validation_issues import dotted

LOG = logging.getLogger(__name__)

#: The catalog events of the two results.
INCONSISTENT = "contract_inconsistent"
ADVICE = "contract_advice"
#: The advice every command that acts gives too, not ``fluid validate`` alone: the schema of
#: 0.8.0 takes a password written in ``connection.password``, which 0.7.7 refused.
SAID_BY_EVERY_COMMAND = "secret-without-reference"

_FIXES = {
    "output-id": "Give each output its own exposeId.",
    "build-id": "Give each build its own id.",
    "build-output": "Name the exposeId of an output of exposes, or remove the name.",
    "unused-extension": "Use the extension, or take it out of requiredExtensions.",
    "open-gap": "Write the contract or the sql, or require the extension that stands in for it.",
}
#: A value longer than this is not compared with the known names.
_LONGEST_NAME = 100


def has_rules(contract: Any) -> bool:
    """Whether ``contract`` names a version that has rules of consistency and advice."""
    return isinstance(contract, Mapping) and at_least(contract.get("fluidVersion"), SINCE)


def _place(document: Any, where: str) -> Tuple[List[Any], Any]:
    """The parts of the JSON Pointer ``where``, list positions as numbers, and the value there."""
    parts: List[Any] = []
    node = document
    for step in where.split("/")[1:]:
        step = step.replace("~1", "/").replace("~0", "~")
        part: Any = int(step) if isinstance(node, list) else step
        parts.append(part)
        try:
            node = node[part]
        except (KeyError, IndexError, TypeError):
            node = None
    return parts, node


def add_consistency(result: Any, contract: Mapping[str, Any]) -> bool:
    """An error in ``result`` for each rule of consistency ``contract`` breaks; ``False`` when
    there is one. Only for a contract the schema accepts."""
    if not has_rules(contract):
        return True
    found = problems(dict(contract))
    for problem in found:
        rule, where = problem["rule"], problem["pointer"]
        parts, value = _place(contract, where)
        named = f" ({value[:80]!r})" if isinstance(value, str) else ""
        message = f"{dotted(parts)}: not consistent: {RULES[rule]}{named}"
        result.add_error(message, event=INCONSISTENT, pointer=where, fix=_FIXES[rule])
        result.spec_ids[message] = rule
    return not found


def build_breaks_a_rule(contract: Any) -> bool:
    """Whether a rule of consistency is about the legacy ``build`` of ``contract``: the loader,
    which drops it beside ``builds``, keeps it then, so that the contract is refused."""
    if not has_rules(contract):
        return False
    try:
        found = problems(contract)
    except Exception:  # noqa: BLE001 - a shape the schema refuses, which says so itself
        return False
    return any(p["rule"] == "build-id" or p["pointer"].startswith("/build/") for p in found)


@functools.lru_cache(maxsize=None)
def _advisor(version: str) -> Optional[Tuple[Any, Tuple[str, ...]]]:
    """The validator of the advice bundled for ``version``, and the registered column types."""
    folder = Path(__file__).parent / "schemas" / version
    # Only a bundled version is a part of a path.
    if version not in BUNDLED_VERSIONS or not (folder / "advice.json").is_file():
        return None
    from .schema_manager import schema_validator

    schema = json.loads((folder / "advice.json").read_text(encoding="utf-8"))
    register = json.loads((folder / "register.json").read_text(encoding="utf-8"))
    types = tuple(n for n, entry in register["names"].items() if "columnType" in entry["kinds"])
    return schema_validator(schema), types


def _likely(value: Any, known: Iterable[Any]) -> str:
    """The registered name ``value`` most likely means, or ``""``. Case does not count."""
    if not isinstance(value, str) or not 0 < len(value) <= _LONGEST_NAME:
        return ""
    from difflib import get_close_matches

    names = {name.lower(): name for name in known if isinstance(name, str)}
    close = get_close_matches(value.lower(), list(names), n=1, cutoff=0.7)
    return names[close[0]] if close else ""


def _suggestion(error: Any, rule: str, types: Sequence[str]) -> str:
    """``Did you mean ...?`` for a name the register does not know. Only registered names are
    written: the contract's own value could be anything."""
    if rule == "unknown-name" and error.validator == "enum":
        likely = _likely(error.instance, error.validator_value)
    elif rule == "unknown-type" and isinstance(error.instance, str):
        first = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)", error.instance)
        likely = _likely(first.group(1), types) if first else ""
    else:
        return ""
    return f" Did you mean '{likely}'?" if likely else ""


def advice(contract: Mapping[str, Any]) -> List[Tuple[str, str, str]]:
    """``(pointer, id, message)`` for each piece of advice on a valid ``contract``."""
    if not has_rules(contract):
        return []
    from ._forge_extensions import as_written

    contract = as_written(contract)  # a part read for the engines is not at its old place
    bundled = _advisor(str(contract.get("fluidVersion")))
    if bundled is None:
        return []
    validator, types = bundled
    found: Dict[Tuple[str, str, str], None] = {}
    for error in validator.iter_errors(contract):
        rule = error.schema if isinstance(error.schema, Mapping) else {}
        # Only a rule with a text for people is advice; the others are parts of one.
        if not rule.get("description"):
            continue
        where = list(error.absolute_path)
        # The validator's own message can repeat a secret: the rule's text is shown.
        text = rule["description"] + _suggestion(error, rule["title"], types)
        # The place comes last: a masked report reads the word after "password:" as its value.
        message = f"{text} (at {dotted(where)})" if where else text
        found[(pointer(tuple(where)), rule["title"], message)] = None
    return sorted(found)


def add_advice(result: Any, contract: Mapping[str, Any]) -> None:
    """The advice on ``contract`` as notes of ``result``: a note never decides a result."""
    try:
        found = advice(contract)
    except Exception as exc:  # noqa: BLE001 - advice never stops a run
        LOG.warning("The advice could not be worked out (%s)", type(exc).__name__)
        return
    for where, name, message in found:
        result.add_note(message, event=ADVICE, pointer=where)
        result.spec_ids[message] = name


def warn_of_unreferenced_secrets(contract: Any) -> None:
    """For a command that acts on ``contract``: a warning, once, for each secret it should name
    with ``secretRef``. It stays advice: nothing stops and no exit code changes."""
    if not has_rules(contract):
        return
    try:
        found = [said for _, name, said in advice(contract) if name == SAID_BY_EVERY_COMMAND]
    except Exception as exc:  # noqa: BLE001 - advice never stops a run
        LOG.warning("The advice could not be worked out (%s)", type(exc).__name__)
        return
    if not found:
        return
    from .loader import _log_warning_once

    for said in found:
        _log_warning_once(f"Advice on {contract.get('id')!r}: {said}", {"event": ADVICE})


def of_event(result: Any, event: str, messages: Sequence[str]) -> List[str]:
    """Those of ``messages`` that ``event`` recorded."""
    meta = getattr(result, "issue_meta", None) or {}
    return [m for m in messages if (meta.get(m) or ("",))[0] == event]


def listed(result: Any) -> Dict[str, List[Dict[str, str]]]:
    """``consistency`` and ``advice`` of ``fluid validate --format json``, each only when it has
    an entry, so that the document of any other contract stays as it was."""
    found: Dict[str, List[Dict[str, str]]] = {}
    for key, event, messages, name in (
        ("consistency", INCONSISTENT, result.errors, "rule"),
        ("advice", ADVICE, result.notes, "id"),
    ):
        entries = [
            {"pointer": result.issue_meta[m][1], name: result.spec_ids.get(m, ""), "message": m}
            for m in of_event(result, event, messages)
        ]
        if entries:
            found[key] = entries
    return found
