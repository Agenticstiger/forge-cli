# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A gym's contract with consumers that state an audience and a clearance.

``dues`` is confidential (its ``amount`` is a confidential column, masked by a scale rule),
``clubs`` is public, ``rooms`` is internal and holds no sensitive column, ``lessons`` is
internal and holds one confidential column, and ``members`` is restricted.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional, Tuple

CONSUMERS: List[Dict[str, Any]] = [
    {
        "name": "partner_portal",
        "type": "application",
        "audience": "external",
        "clearance": "internal",
        "exposeIds": ["dues", "clubs", "rooms", "lessons", "members"],
    },
    {
        "name": "front_desk",
        "type": "application",
        "audience": "internal",
        "clearance": "confidential",
    },
    {
        "name": "newsletter",
        "type": "application",
        "audience": "external",
        "clearance": "public",
        "exposeIds": ["clubs"],
    },
    {"name": "audit_team", "type": "analysis", "audience": "internal", "clearance": "restricted"},
    {"name": "legacy_board", "type": "dashboard"},
]


def _binding(name: str) -> Dict[str, Any]:
    return {"platform": "local", "format": "parquet", "location": {"path": f"./out/{name}.parquet"}}


def _column(name: str, type_name: str, level: Optional[str] = None, **more: Any) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"name": name, "type": type_name, **more}
    if level is not None:
        entry["sensitivity"] = level
    return entry


def contract(consumers: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """A fresh 0.7.7 contract; *consumers* replaces the gym's own."""
    levels = ", ".join(f"'club{n:02d}'" for n in range(12))
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gym.dues",
        "name": "Gym dues",
        "metadata": {"owner": {"team": "gym-team"}},
        "consumers": copy.deepcopy(CONSUMERS if consumers is None else consumers),
        "exposes": [
            {
                "exposeId": "dues",
                "kind": "table",
                "binding": _binding("dues"),
                "policy": {
                    "classification": "Confidential",
                    "privacy": {
                        "masking": [
                            {"column": "amount", "strategy": "scale"},
                            {"column": "paid_on", "strategy": "shift"},
                            {"column": "club", "strategy": "permute"},
                        ]
                    },
                },
                "contract": {
                    "schema": [
                        _column(
                            "amount",
                            "decimal(10,2)",
                            "confidential",
                            validationRules=[{"type": "range", "constraint": ">= 0 and <= 5000"}],
                        ),
                        _column("paid_on", "date", "confidential"),
                        _column("club", f"enum({levels})", "confidential"),
                        _column("region", "enum('north', 'south', 'west')"),
                    ]
                },
            },
            {
                "exposeId": "clubs",
                "kind": "table",
                "binding": _binding("clubs"),
                "policy": {"classification": "Public"},
                "contract": {
                    "schema": [
                        _column("club", f"enum({levels})"),
                        _column("region", "enum('north', 'south', 'west')"),
                    ]
                },
            },
            {
                "exposeId": "rooms",
                "kind": "table",
                "binding": _binding("rooms"),
                "policy": {"classification": "Internal"},
                "contract": {"schema": [_column("room", "string"), _column("floor", "int")]},
            },
            {
                "exposeId": "lessons",
                "kind": "table",
                "binding": _binding("lessons"),
                "policy": {"classification": "Internal"},
                "contract": {
                    "schema": [
                        _column("lesson", "string"),
                        _column("fee", "decimal(8,2)", "confidential"),
                    ]
                },
            },
            {
                "exposeId": "members",
                "kind": "table",
                "binding": _binding("members"),
                "policy": {"classification": "Restricted"},
                "contract": {"schema": [_column("member", "string"), _column("plan", "string")]},
            },
        ],
    }


def without_region(built: Dict[str, Any]) -> Dict[str, Any]:
    """The gym with ``dues`` holding only columns a masking rule moves (``region`` is gone)."""
    built = copy.deepcopy(built)
    schema = built["exposes"][0]["contract"]["schema"]
    schema[:] = [each for each in schema if each["name"] != "region"]
    return built


def with_invoices(built: Dict[str, Any], *, total_from: str) -> Dict[str, Any]:
    """The gym plus ``invoices``: internal, a scaled ``amount``, and a
    confidential ``total`` derived from ``total_from`` times twelve.

    ``total_from`` is ``amount`` (a column the rules move: ``total`` moves with it) or ``fee``
    (a confidential column no rule moves: ``total`` does not move).
    """
    built = copy.deepcopy(built)
    for each in built["consumers"]:
        if each["name"] == "partner_portal":
            each["exposeIds"].append("invoices")
    schema = [
        _column(
            "amount",
            "decimal(10,2)",
            "confidential",
            validationRules=[{"type": "range", "constraint": ">= 0 and <= 5000"}],
        ),
        _column("total", "decimal(12,2)", "confidential"),
    ]
    if total_from == "fee":
        schema.append(_column("fee", "decimal(8,2)", "confidential"))
    built["exposes"].append(
        {
            "exposeId": "invoices",
            "kind": "table",
            "binding": _binding("invoices"),
            "policy": {
                "classification": "Internal",
                "privacy": {
                    "masking": [
                        {"column": "amount", "strategy": "scale", "params": {"family": "bills"}}
                    ]
                },
            },
            "contract": {
                "schema": schema,
                "invariants": [
                    {
                        "id": "total_from_source",
                        "derive": "total",
                        "expr": f"ROUND({total_from} * 12, 2)",
                    }
                ],
            },
        }
    )
    return built


def with_dues_totals(*, when: Optional[str] = None, board: bool = False) -> Dict[str, Any]:
    """A gym of internal tables that sum one another, with the external ``partner_portal``.

    ``dues.total`` is twelve times the scaled ``dues.amount``, under *when* if one is given;
    ``club.dues_total`` sums ``dues.total``; with *board*, ``region_board.total`` sums
    ``club.dues_total``. Each of the three holds one confidential column and no other
    sensitive one, so a table is served at a distorted tier only if that column moves in
    every row.
    """
    arm: Dict[str, Any] = {"id": "total_from_amount", "derive": "total"}
    arm["expr"] = "ROUND(amount * 12, 2)"
    if when is not None:
        arm["when"] = when
    exposes: List[Dict[str, Any]] = [
        {
            "exposeId": "dues",
            "kind": "table",
            "binding": _binding("dues"),
            "policy": {
                "classification": "Internal",
                "privacy": {"masking": [{"column": "amount", "strategy": "scale"}]},
            },
            "contract": {
                "schema": [
                    _column("dues_id", "int"),
                    _column("club_id", "int"),
                    _column("status", "enum('paid', 'open')"),
                    _column("amount", "decimal(10,2)", "confidential"),
                    _column("total", "decimal(12,2)", "confidential"),
                ],
                "invariants": [arm],
            },
            "semantics": {
                "relationships": [
                    {
                        "name": "club",
                        "to": "club",
                        "fromColumns": ["club_id"],
                        "toColumns": ["club_id"],
                        "cardinality": "many_to_one",
                    }
                ]
            },
        },
        {
            "exposeId": "club",
            "kind": "table",
            "binding": _binding("club"),
            "policy": {"classification": "Internal"},
            "contract": {
                "schema": [
                    _column("club_id", "int"),
                    _column("region_id", "int"),
                    _column("dues_total", "decimal(14,2)", "confidential"),
                ],
                "invariants": [
                    {
                        "id": "dues_total_from_dues",
                        "derive": "dues_total",
                        "aggregate": {
                            "function": "sum",
                            "column": "total",
                            "from": "dues",
                            "via": "club",
                            "ifNone": 0,
                        },
                    }
                ],
            },
            "semantics": {
                "relationships": [
                    {
                        "name": "board",
                        "to": "region_board",
                        "fromColumns": ["region_id"],
                        "toColumns": ["region_id"],
                        "cardinality": "many_to_one",
                    }
                ]
            },
        },
    ]
    if board:
        exposes.append(
            {
                "exposeId": "region_board",
                "kind": "table",
                "binding": _binding("region_board"),
                "policy": {"classification": "Internal"},
                "contract": {
                    "schema": [
                        _column("region_id", "int"),
                        _column("total", "decimal(16,2)", "confidential"),
                    ],
                    "invariants": [
                        {
                            "id": "total_from_clubs",
                            "derive": "total",
                            "aggregate": {
                                "function": "sum",
                                "column": "dues_total",
                                "from": "club",
                                "via": "board",
                                "ifNone": 0,
                            },
                        }
                    ],
                },
            }
        )
    built = contract(
        [
            {
                "name": "partner_portal",
                "type": "application",
                "audience": "external",
                "clearance": "internal",
            }
        ]
    )
    built["exposes"] = exposes
    return built


def with_ledger(kind: str) -> Dict[str, Any]:
    """The totals gym plus an unasked ``ledger`` whose ``net`` is derived from a scaled column
    in a way the profile cannot state (``kind`` is ``not_plain``) or is not sensitive."""
    built = with_dues_totals(board=True)
    arm = {"id": "net_from_amount", "derive": "net", "expr": "ROUND(amount * 2, 2)"}
    column = {"name": "net", "type": "decimal(12,2)"}
    if kind == "not_plain":
        arm["expr"] = "ROUND(amount * amount, 2)"
        column["sensitivity"] = "confidential"
    built["exposes"].append(
        {
            "exposeId": "ledger",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": "l.parquet"},
            },
            "policy": {
                "classification": "Internal",
                "privacy": {"masking": [{"column": "amount", "strategy": "scale"}]},
            },
            "contract": {
                "schema": [
                    {"name": "ledger_id", "type": "int"},
                    {"name": "amount", "type": "decimal(10,2)", "sensitivity": "confidential"},
                    column,
                ],
                "invariants": [arm],
            },
        }
    )
    return built


READERS: List[Dict[str, Any]] = [
    {"name": "reader", "type": "analysis", "audience": "internal", "clearance": "public"},
    {"name": "outsider", "type": "analysis", "audience": "external", "clearance": "public"},
    {"name": "desk", "type": "analysis", "audience": "internal", "clearance": "internal"},
    {"name": "desk_out", "type": "analysis", "audience": "external", "clearance": "internal"},
    {"name": "steward", "type": "analysis", "audience": "internal", "clearance": "confidential"},
    {"name": "keeper", "type": "analysis", "audience": "internal", "clearance": "restricted"},
    {"name": "auditor", "type": "analysis", "audience": "external", "clearance": "restricted"},
]


def _visits() -> Dict[str, Any]:
    return _column(
        "visits",
        "int",
        "confidential",
        validationRules=[{"type": "range", "constraint": ">= 0 and <= 500"}],
    )


def with_column_sensitivity() -> Dict[str, Any]:
    """The gym plus two public tables that hold a sensitive column, and a set of readers.

    ``notes`` is public and holds a restricted ``memo`` no masking rule moves; ``tips`` is
    public and holds a confidential ``amount`` that a scale rule moves in every row. The gym's
    ``lessons`` is internal and holds a confidential ``fee`` no rule moves. A table's class says
    nothing of the sensitivity of its columns, so the readers show where a column counts. Both
    ``notes`` and ``lessons`` have a scale rule on a confidential column (``visits``), so a distorted
    tier can be asked of them and still leaves their other sensitive column as measured.
    """
    built = contract(READERS)
    for each in built["exposes"]:
        if each["exposeId"] == "lessons":
            each["policy"]["privacy"] = {"masking": [{"column": "visits", "strategy": "scale"}]}
            each["contract"]["schema"].append(_visits())
    built["exposes"].append(
        {
            "exposeId": "notes",
            "kind": "table",
            "binding": _binding("notes"),
            "policy": {
                "classification": "Public",
                "privacy": {"masking": [{"column": "visits", "strategy": "scale"}]},
            },
            "contract": {
                "schema": [
                    _column("note", "string"),
                    _column("memo", "string", "restricted"),
                    _visits(),
                ]
            },
        }
    )
    built["exposes"].append(
        {
            "exposeId": "tips",
            "kind": "table",
            "binding": _binding("tips"),
            "policy": {
                "classification": "Public",
                "privacy": {"masking": [{"column": "amount", "strategy": "scale"}]},
            },
            "contract": {
                "schema": [
                    _column("tip_id", "int"),
                    _column(
                        "amount",
                        "decimal(10,2)",
                        "confidential",
                        validationRules=[{"type": "range", "constraint": ">= 0 and <= 5000"}],
                    ),
                ]
            },
        }
    )
    built["exposes"].append(
        {
            "exposeId": "pub",
            "kind": "table",
            "binding": _binding("pub"),
            "policy": {"classification": "Public"},
            "contract": {
                "schema": [
                    _column("id", "int"),
                    _column("ssn", "string", "restricted"),
                    _column("score", "int", "restricted"),
                ]
            },
        }
    )
    built["exposes"].append(
        {
            "exposeId": "pay",
            "kind": "table",
            "binding": _binding("pay"),
            "policy": {
                "classification": "Internal",
                "privacy": {"masking": [{"column": "salary", "strategy": "scale"}]},
            },
            "contract": {
                "schema": [
                    _column("id", "int"),
                    _column(
                        "salary",
                        "decimal(10,2)",
                        "restricted",
                        validationRules=[{"type": "range", "constraint": ">= 0 and <= 500000"}],
                    ),
                ]
            },
        }
    )
    return built


def with_unlabelled_summary(*, board: bool = False) -> Dict[str, Any]:
    """The totals gym whose summary column ``club.dues_total`` states no sensitivity.

    It sums the confidential ``dues.total``; the readers are those of
    :func:`with_column_sensitivity`. With *board*, ``region_board.total`` (also unlabelled) sums
    ``club.dues_total``.
    """
    built = with_dues_totals(board=board)
    built["consumers"] = copy.deepcopy(READERS)
    for each in built["exposes"]:
        if each["exposeId"] == "club" or (board and each["exposeId"] == "region_board"):
            for column in each["contract"]["schema"]:
                if column["name"] in ("dues_total", "total"):
                    column.pop("sensitivity", None)
    return built


def with_listed(entries: List[Any]) -> Dict[str, Any]:
    """The gym with its ``consumers`` replaced by *entries*, whatever their shape."""
    built = contract([])
    built["consumers"] = entries
    return built


#: (reader, table, tier name) -> served. The readers and tables are those of
#: :func:`with_column_sensitivity`; the tier names are ``full``, ``coarse``, ``distorted``, ``both``.
COLUMN_CELLS: Dict[Tuple[str, str, str], bool] = {
    # lessons: internal class, an unmoved confidential column
    ("desk", "lessons", "full"): False,
    ("desk", "lessons", "coarse"): True,
    ("desk", "lessons", "distorted"): False,
    ("desk", "lessons", "both"): True,
    ("desk_out", "lessons", "full"): False,
    ("desk_out", "lessons", "coarse"): True,
    ("desk_out", "lessons", "distorted"): False,
    ("desk_out", "lessons", "both"): True,
    ("steward", "lessons", "full"): True,
    ("steward", "lessons", "distorted"): True,
    # notes: public class, an unmoved restricted column; no tier of it leaves the organisation,
    # and a tier that lowers it serves it as confidential
    ("reader", "notes", "full"): False,
    ("reader", "notes", "coarse"): False,
    ("reader", "notes", "distorted"): False,
    ("reader", "notes", "both"): False,
    ("outsider", "notes", "full"): False,
    ("outsider", "notes", "coarse"): False,
    ("outsider", "notes", "distorted"): False,
    ("outsider", "notes", "both"): False,
    ("auditor", "notes", "full"): False,
    ("auditor", "notes", "coarse"): False,
    ("auditor", "notes", "both"): False,
    ("desk", "notes", "full"): False,
    ("desk", "notes", "coarse"): False,
    ("desk", "notes", "both"): False,
    ("steward", "notes", "full"): False,
    ("steward", "notes", "coarse"): True,
    ("steward", "notes", "distorted"): False,
    ("steward", "notes", "both"): True,
    ("keeper", "notes", "full"): True,
    ("keeper", "notes", "distorted"): True,
    # tips: public class, one confidential column a rule moves in every row; a tier that lowers
    # it serves it as internal
    ("reader", "tips", "full"): False,
    ("reader", "tips", "coarse"): False,
    ("reader", "tips", "distorted"): False,
    ("reader", "tips", "both"): False,
    ("outsider", "tips", "full"): False,
    ("outsider", "tips", "coarse"): False,
    ("outsider", "tips", "distorted"): False,
    ("outsider", "tips", "both"): False,
    ("desk", "tips", "full"): False,
    ("desk", "tips", "coarse"): True,
    ("desk", "tips", "distorted"): True,
    ("desk", "tips", "both"): True,
    ("desk_out", "tips", "full"): False,
    ("desk_out", "tips", "coarse"): True,
    ("desk_out", "tips", "distorted"): True,
    ("desk_out", "tips", "both"): True,
    ("steward", "tips", "full"): True,
    # pub: public class, two restricted columns no rule moves
    ("reader", "pub", "full"): False,
    ("reader", "pub", "coarse"): False,
    ("reader", "pub", "distorted"): False,
    ("reader", "pub", "both"): False,
    ("outsider", "pub", "full"): False,
    ("outsider", "pub", "coarse"): False,
    ("outsider", "pub", "distorted"): False,
    ("outsider", "pub", "both"): False,
    ("desk", "pub", "full"): False,
    ("desk", "pub", "coarse"): False,
    ("desk", "pub", "both"): False,
    ("desk_out", "pub", "coarse"): False,
    ("desk_out", "pub", "both"): False,
    ("steward", "pub", "full"): False,
    ("steward", "pub", "coarse"): True,
    ("steward", "pub", "distorted"): False,
    ("keeper", "pub", "full"): True,
    ("auditor", "pub", "full"): False,
    ("auditor", "pub", "coarse"): False,
    # pay: internal class, one restricted column a rule moves in every row
    ("reader", "pay", "full"): False,
    ("reader", "pay", "coarse"): False,
    ("reader", "pay", "distorted"): False,
    ("desk", "pay", "full"): False,
    ("desk", "pay", "coarse"): False,
    ("desk", "pay", "distorted"): False,
    ("desk", "pay", "both"): False,
    ("desk_out", "pay", "coarse"): False,
    ("desk_out", "pay", "distorted"): False,
    ("desk_out", "pay", "both"): False,
    ("outsider", "pay", "distorted"): False,
    ("auditor", "pay", "full"): False,
    ("auditor", "pay", "coarse"): False,
    ("auditor", "pay", "distorted"): False,
    ("auditor", "pay", "both"): False,
    ("steward", "pay", "full"): False,
    ("steward", "pay", "coarse"): True,
    ("steward", "pay", "distorted"): True,
    ("steward", "pay", "both"): True,
    ("keeper", "pay", "full"): True,
}

#: Tables that hold a restricted column: no tier of one leaves the organisation.
RESTRICTED_PEAK = ("notes", "pub", "pay")
EXTERNAL_READERS = ("outsider", "desk_out", "auditor")


def expected_event(reader: str, table: str) -> str:
    """The event a refused cell carries: an external reader's refusal of a table holding a
    restricted column is the rule that comes before clearance."""
    if reader in EXTERNAL_READERS and table in RESTRICTED_PEAK:
        return "consumer_restricted_never_leaves"
    return "consumer_above_clearance"
