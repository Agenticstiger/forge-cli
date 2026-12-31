# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The service levels and quality targets of an export, and what it leaves out.

A document states only what the contract says:

* A build schedule is a plan, and ``qos.freshnessSLO`` limits the time since the last write.
  Neither states how often the data is updated, so neither becomes ``updateFrequency``.
* A quality objective is a whole number in every version of the specification. A target that is
  not one is left out, never rounded.
* Only ``completeness`` and ``uniqueness`` ask for all rows without a threshold.
* An objective is a level to reach, so a rule whose operator is not ``>=`` states none
  (``== 1`` asks for the same as ``>= 1``).
* A service level and a quality target are about one output, and name it.

Each thing left out is an entry ``{"from": <JSON pointer into the contract>, "why": <reason>}``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Any, Dict, List, Optional, Tuple

# The FLUID rule type -> data-quality dimension table and the reading of a rule's ``selector``
# live with the ODCS quality mapper: both standards name the same dimensions and columns.
from fluid_build.providers.odcs.mappers.quality import _DQ_LIBRARY_METRICS, _dq_rule_columns
from fluid_build.util.contract import get_expose_contract
from fluid_build.util.dq_checks import reading_of

#: The data-quality dimensions of the specification (``$defs.DQDimension.dimension``).
DQ_DIMENSIONS = (
    "accuracy",
    "completeness",
    "conformity",
    "consistency",
    "coverage",
    "timeliness",
    "validity",
    "uniqueness",
)

#: The rule types that ask for every row when they state no threshold.
_ALL_ROWS_WITHOUT_THRESHOLD = ("completeness", "uniqueness")

_MEASURES = {
    "completeness": "Share of rows in which the column has a value.",
    "uniqueness": "Different values, as a share of the rows in which the column has a value.",
    "valid_values": "Share of the column's values that the rule accepts.",
}
_KEY_MEASURE = "Different keys, as a share of the rows in which the key has a value."

NO_PERIOD = "The contract states no measurement period."

#: The operators of ``contract.dq.rules[]``. Another is not quoted in a reason.
_OPERATORS = (">=", ">", "<=", "<", "==", "!=")

#: Whether the export writes a string, or leaves it out as one that can hold a secret.
Written = Callable[[str], bool]

_PERCENTAGE = re.compile(r"\d+(\.\d+)?", re.ASCII)
_COLUMN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*", re.ASCII)

#: ``qos`` keys no version of the export writes, and why.
_UNNAMEABLE = "Its output or column name reads as a credential, so no text can name it."

_QOS_NOT_WRITTEN = {
    "freshnessSLO": (
        "It limits the time since the last write. The specification has no service level for "
        "that, and updateFrequency states a rhythm, which the contract does not."
    ),
    "latencyP95": "It is a 95th percentile, and the specification has no percentile.",
    "errorBudget": "The contract does not say what the share of errors is of.",
    "completenessTarget": "It is about the whole output, and no export rule maps it.",
    "dataLossSLO": "It is free text, with no service level for it.",
}

SCHEDULE_IS_NO_SERVICE_LEVEL = "A schedule says when a build is planned. It is not a service level."


@dataclass(frozen=True)
class Output:
    """One entry of ``exposes[]``: where it is, the name of its profiles and its own name."""

    index: int
    key: str
    name: str
    expose: Mapping[str, Any]
    #: The contract's ``fluidVersion``: from 0.8.0 its quality rules are read as it defines them.
    fluid_version: Any = None


def _pointer_part(key: str) -> str:
    """``key`` as one part of a JSON pointer."""
    return key.replace("~", "~0").replace("/", "~1")


def leave_out(left_out: List[Dict[str, str]], source: str, why: str) -> None:
    left_out.append({"from": source, "why": why})


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _availability(target: Any) -> Optional[Any]:
    """``"99%"`` as ``99`` and ``"99.5%"`` as ``"99.5"``: the objective may be text, so a
    value that is not whole is written as it stands. ``None`` for no percentage."""
    if isinstance(target, bool) or not isinstance(target, (int, float, str)):
        return None
    text = str(target).strip().rstrip("%").strip()
    if not _PERCENTAGE.fullmatch(text) or len(text) > 64:
        return None
    value = Fraction(text)
    return int(value) if value.denominator == 1 else text


def service_levels(
    outputs: Sequence[Output],
    left_out: List[Dict[str, str]],
    written: Written,
    sources: Optional[List[Tuple[str, str]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """``SLA.declarative``: for each output the ``uptime`` its ``qos.availability`` states.
    ``sources`` collects, for each value, its place in the block and in the contract."""
    declarative: Dict[str, Dict[str, Any]] = {}
    for output in outputs:
        qos = _mapping(output.expose.get("qos"))
        source = f"/exposes/{output.index}/qos"
        if output.expose.get("qos") is not None and not qos:
            if not isinstance(output.expose["qos"], Mapping):
                leave_out(left_out, source, "It is not a map of service levels.")
        for field, why in _QOS_NOT_WRITTEN.items():
            if field in qos:
                leave_out(left_out, f"{source}/{field}", why)
        if "availability" not in qos:
            continue
        objective = _availability(qos["availability"])
        if objective is None:
            leave_out(left_out, f"{source}/availability", "It is not a percentage.")
            continue
        title = f"Service levels of the output {output.name}."
        if not written(title):
            leave_out(left_out, f"{source}/availability", _UNNAMEABLE)
            continue
        if sources is not None:
            place = f"{_pointer_part(output.key)}/dimensions/0/objective"
            sources.append((place, f"{source}/availability"))
        declarative[output.key] = {
            "description": {"en": title},
            "dimensions": [
                {
                    "dimension": "uptime",
                    "objective": objective,
                    "unit": "percent",
                    "description": f"Output {output.name}. {NO_PERIOD}",
                }
            ],
        }
    return declarative


def product_service_level(declared: Mapping[str, Any], declarative: Dict[str, Any]) -> None:
    """Add to ``declarative`` the ``uptime`` that ``metadata.sla.availability.target`` states
    for the product as a whole."""
    target = _mapping(declared.get("availability")).get("target")
    objective = _availability(target)
    if objective is None:
        return
    name, number = "default" if "default" not in declarative else "product", 2
    while name in declarative:
        name, number = f"product-{number}", number + 1
    declarative[name] = {
        "description": {"en": "Service levels of the product, from metadata.sla."},
        "dimensions": [{"dimension": "uptime", "objective": objective, "unit": "percent"}],
    }


def _rules_of(output: Output, left_out: List[Dict[str, str]]) -> Tuple[str, List[Any]]:
    """The quality rules of an output and where the contract holds them: ``dq.rules``, else
    ``quality.rules``. Each other place a contract states a rule in is named in ``left_out``."""
    source = f"/exposes/{output.index}/contract"
    declared = get_expose_contract(output.expose)
    if declared is not None and not isinstance(declared, Mapping):
        leave_out(left_out, source, "It is not a map.")
    section = _mapping(declared)
    place, rules = "contract/dq/rules", []
    for name in ("dq", "quality"):
        block = section.get(name)
        if block is None:
            continue
        if name == "quality" and isinstance(block, list):
            if block:
                why = "SQL expression rules have no data quality dimension."
                leave_out(left_out, f"{source}/{name}", why)
            continue
        listed = block.get("rules") if isinstance(block, Mapping) else None
        if not isinstance(block, Mapping) or (listed is not None and not isinstance(listed, list)):
            leave_out(left_out, f"{source}/{name}", "It does not hold a list of rules.")
        elif listed and not rules:
            place, rules = f"contract/{name}/rules", listed
        elif listed:
            why = "Only the rules of contract.dq are read."
            leave_out(left_out, f"{source}/{name}/rules", why)
    if section.get("invariants"):
        why = "Rules about valid data have no data quality dimension."
        leave_out(left_out, f"{source}/invariants", why)
    return place, rules


def _columns(rule: Mapping[str, Any], expose: Mapping[str, Any]) -> Tuple[List[str], str]:
    """The columns a rule names, or ``([], reason)``."""
    section = _mapping(get_expose_contract(expose))
    schema = section.get("schema")
    properties: Dict[str, Any] = {
        column["name"]: column
        for column in (schema if isinstance(schema, list) else [])
        if isinstance(column, Mapping) and isinstance(column.get("name"), str)
    }
    if not properties:
        # No schema to hold the selector to: a bare column name is taken at its word.
        selector = rule.get("selector")
        parts = [part.strip() for part in selector.split(",")] if isinstance(selector, str) else []
        properties = {part: {} for part in parts if _COLUMN_NAME.fullmatch(part)}
    return _dq_rule_columns(rule, properties)


def _whole_percentage(
    rule: Mapping[str, Any], rule_type: str
) -> Tuple[Optional[int], Optional[str]]:
    """``(objective, None)``, or ``(None, reason)`` when the rule states no whole percentage."""
    threshold = rule.get("threshold")
    if threshold is None:
        if rule_type not in _ALL_ROWS_WITHOUT_THRESHOLD:
            return None, (
                "It states no threshold, and only completeness and uniqueness ask for all "
                "rows without one."
            )
        share = Decimal(1)
    elif (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not 0 <= threshold <= 1
    ):
        return None, "Its threshold is not a share from 0 to 1."
    else:
        # str(): 0.995 is meant, not its binary neighbour.
        share = Decimal(str(threshold))
    operator = str(rule.get("operator") or ">=").strip()
    if operator not in _OPERATORS:
        return None, "Its operator is not one of the contract's."
    if operator != ">=" and not (operator == "==" and share == 1):
        return None, (
            f"Its operator is {operator}. An objective is a level to reach, so only >= is written."
        )
    percentage = Fraction(share) * 100
    if percentage.denominator != 1:
        stated = format((share * 100).normalize(), "f")
        return None, f"The target is {stated} percent. A quality objective is a whole number."
    return int(percentage), None


def _as_its_version_reads(
    rule: Mapping[str, Any], rule_type: str, output: Output
) -> Tuple[Mapping[str, Any], Optional[str]]:
    """``(rule, None)`` with the share a 0.8.0 rule asks for written out, or ``(rule, reason)``
    for one that version reads as not checked. An older rule comes back as it is."""
    if rule_type not in _DQ_LIBRARY_METRICS and rule_type != "accuracy":
        return rule, None
    schema = _mapping(get_expose_contract(output.expose)).get("schema")
    reading = reading_of(rule, schema, output.fluid_version)
    if reading is None:
        return rule, None
    if reading.not_checked is None and rule_type == "valid_values":
        # One column of a list that declares no values is enough.
        for column in str(rule.get("selector")).split(","):
            of_column = reading_of(
                {**rule, "selector": column.strip()}, schema, output.fluid_version
            )
            if of_column is not None and of_column.not_checked is not None:
                reading = of_column
                break
    if reading.not_checked is not None:
        return rule, "It {}. {}.".format(*reading.not_checked)
    if rule.get("threshold") is None:
        return {**rule, "threshold": 1, "operator": ">="}, None
    return rule, None


def _quality_entries(
    rule: Mapping[str, Any], output: Output, written: Written
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """The dimension entries of one rule, or ``([], reason)``."""
    rule_type = str(rule.get("type") or "").lower()
    rule, reason = _as_its_version_reads(rule, rule_type, output)
    if reason:
        return [], reason
    if rule_type == "accuracy":
        return [], (
            "Its threshold is a limit on values, not a share of rows, and accuracy in the "
            "specification compares data with its source."
        )
    if rule_type in _DQ_LIBRARY_METRICS:
        dimension = _DQ_LIBRARY_METRICS[rule_type][1]
    elif rule_type in DQ_DIMENSIONS:
        dimension = rule_type
    else:
        return [], "No data quality dimension of the specification states a rule of this type."
    objective, reason = _whole_percentage(rule, rule_type)
    if reason:
        return [], reason
    columns, reason = _columns(rule, output.expose)
    if not columns:
        return [], f"It names no column of the output: {reason}."
    # A uniqueness rule over several columns is one key; any other rule checks each column.
    if rule_type == "uniqueness" and len(columns) > 1:
        covered = [(f"columns {', '.join(columns)} together", _KEY_MEASURE)]
    else:
        covered = [(f"column {column}", _MEASURES.get(rule_type, "")) for column in columns]
    own = rule.get("description")
    own = own.strip() if isinstance(own, str) else ""
    entries = []
    for what, measure in covered:
        parts = [f"Output {output.name}, {what}.", measure]
        text = " ".join(part for part in parts if part)
        if not written(text):
            return [], _UNNAMEABLE
        entries.append(
            {
                "dimension": dimension,
                "objective": objective,
                "unit": "percentage",
                "description": f"{text} {own}" if own and written(f"{text} {own}") else text,
            }
        )
    return entries, None


def _text_left_out(
    rule: Mapping[str, Any],
    entries: Sequence[Mapping[str, Any]],
    source: str,
    left_out: List[Dict[str, str]],
) -> None:
    """Name what a written rule states that its entries do not hold."""
    if "window" in rule:
        leave_out(left_out, f"{source}/window", "A quality target has no window.")
    own = rule.get("description")
    own = own.strip() if isinstance(own, str) else ""
    if own and not entries[0]["description"].endswith(own):
        leave_out(left_out, f"{source}/description", "It can hold a credential.")


def quality_targets(
    outputs: Sequence[Output],
    left_out: List[Dict[str, str]],
    written: Written,
    sources: Optional[List[Tuple[str, str]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """``dataQuality.declarative``: for each output the targets its rules state.
    ``sources`` collects, for each value, its place in the block and in the contract."""
    declarative: Dict[str, Dict[str, Any]] = {}
    for output in outputs:
        place, rules = _rules_of(output, left_out)
        dimensions: List[Dict[str, Any]] = []
        for number, rule in enumerate(rules):
            source = f"/exposes/{output.index}/{place}/{number}"
            if not isinstance(rule, Mapping):
                leave_out(left_out, source, "It is not a rule.")
                continue
            entries, reason = _quality_entries(rule, output, written)
            if reason:
                leave_out(left_out, source, reason)
            else:
                _text_left_out(rule, entries, source, left_out)
            if sources is not None:
                for position in range(len(dimensions), len(dimensions) + len(entries)):
                    at = f"{_pointer_part(output.key)}/dimensions/{position}/objective"
                    sources.append((at, source))
            dimensions.extend(entries)
        if dimensions:
            declarative[output.key] = {
                "description": {
                    "en": f"Quality targets of the output {output.name}. Targets, not measurements."
                },
                "dimensions": dimensions,
            }
    return declarative
