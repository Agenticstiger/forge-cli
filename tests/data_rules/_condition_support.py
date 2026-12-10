# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A neutral contract for the tests of the dq rule type ``condition``: study room bookings and
document versions, with the two group rules and the row rule the type exists for."""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Mapping, Optional

BOOKINGS, VERSIONS, ROOMS = "room_bookings", "document_versions", "rooms"

OVERLAP: Dict[str, Any] = {
    "id": "bookings_do_not_overlap",
    "type": "condition",
    "severity": "error",
    "description": "Bookings of one room must not overlap in time.",
    "group": {
        "by": ["room_id"],
        "orderBy": ["booked_from", "booked_to"],
        "summaries": {"earlier_end": {"function": "max", "column": "booked_to", "rows": "before"}},
    },
    "check": "earlier_end IS NULL OR booked_from >= earlier_end",
}

ONE_CURRENT: Dict[str, Any] = {
    "id": "one_approved_current_per_key",
    "type": "condition",
    "severity": "error",
    "group": {
        "by": ["doc_key"],
        "summaries": {
            "approved_current": {
                "function": "count",
                "filter": "status = 'APPROVED' AND is_current",
            }
        },
    },
    "when": "status = 'APPROVED' AND is_current",
    "check": "approved_current <= 1",
}

REFUND: Dict[str, Any] = {
    "id": "refund_within_booking",
    "type": "condition",
    "severity": "error",
    "check": "refunded_minutes <= booked_minutes AND (refund_class <> 'NONE' OR refunded_minutes = 0)",
}


def binding(platform: str, table: str) -> Dict[str, Any]:
    if platform == "local":
        return {"platform": "local", "format": "parquet", "location": {"path": f"{table}.parquet"}}
    if platform == "gcp":
        return {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": {
                "properties": {"project": "study-demo-001", "dataset": "rooms_ds", "table": table}
            },
        }
    if platform == "aws":
        return {"platform": "aws", "format": "glue_table", "location": {"path": table}}
    return {
        "platform": platform,
        "location": {"database": "main", "schema": "rooms_ds", "table": table},
    }


def library(
    platform: str = "local", rules: Optional[Mapping[str, List[Dict[str, Any]]]] = None
) -> Dict[str, Any]:
    """A 0.7.7 contract with three exposes; ``rules`` replaces the dq rules by expose id."""
    by_expose = {
        BOOKINGS: [copy.deepcopy(OVERLAP), copy.deepcopy(REFUND)],
        VERSIONS: [copy.deepcopy(ONE_CURRENT)],
        ROOMS: [],
    }
    if rules is not None:
        by_expose = {k: copy.deepcopy(v) for k, v in rules.items()}
    schemas = {
        BOOKINGS: [
            {"name": "booking_id", "type": "string"},
            {"name": "room_id", "type": "string"},
            {"name": "booked_from", "type": "timestamp"},
            {"name": "booked_to", "type": "timestamp"},
            {"name": "status", "type": "string"},
            {"name": "booked_minutes", "type": "integer"},
            {"name": "refunded_minutes", "type": "integer"},
            {"name": "refund_class", "type": "string"},
            {"name": "fee", "type": "decimal(10,2)"},
            {"name": "ratio", "type": "double"},
            {"name": "attendee_ok", "type": "boolean"},
            {"name": "day", "type": "date"},
            {"name": "notes", "type": "json"},
            {"name": "Net Fee", "type": "decimal(10,2)"},
        ],
        VERSIONS: [
            {"name": "doc_key", "type": "string"},
            {"name": "status", "type": "string"},
            {"name": "is_current", "type": "boolean"},
            {"name": "version_no", "type": "integer"},
        ],
        ROOMS: [
            {"name": "room_id", "type": "string"},
            {"name": "capacity", "type": "integer"},
        ],
    }
    exposes: List[Dict[str, Any]] = []
    for expose_id, schema in schemas.items():
        contract: Dict[str, Any] = {"schema": schema}
        if by_expose.get(expose_id):
            contract["dq"] = {"rules": by_expose[expose_id]}
        expose: Dict[str, Any] = {
            "exposeId": expose_id,
            "kind": "table",
            "binding": binding(platform, expose_id),
            "contract": contract,
        }
        if expose_id == BOOKINGS:
            expose["semantics"] = {
                "entities": [{"name": "room", "type": "foreign", "expr": "room_id"}],
                "relationships": [
                    {
                        "name": "room",
                        "to": ROOMS,
                        "fromColumns": ["room_id"],
                        "toColumns": ["room_id"],
                        "cardinality": "many_to_one",
                    }
                ],
            }
        if expose_id == ROOMS:
            expose["semantics"] = {
                "entities": [{"name": "room", "type": "primary", "expr": "room_id"}]
            }
        exposes.append(expose)
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.rooms",
        "name": "Rooms",
        "metadata": {"owner": {"team": "library-data"}},
        "exposes": exposes,
    }


def rules_of(contract: Dict[str, Any], expose_id: str = BOOKINGS) -> List[Dict[str, Any]]:
    expose = next(e for e in contract["exposes"] if e["exposeId"] == expose_id)
    return expose["contract"]["dq"]["rules"]


# -- a DuckDB connection holding the exposes as tables -------------------------------------

BOOKINGS_DDL = (
    "booking_id VARCHAR, room_id VARCHAR, booked_from TIMESTAMP, booked_to TIMESTAMP, "
    "status VARCHAR, booked_minutes INTEGER, refunded_minutes INTEGER, refund_class VARCHAR, "
    "fee DECIMAL(10,2), ratio DOUBLE, attendee_ok BOOLEAN, day DATE, notes VARCHAR, "
    '"Net Fee" DECIMAL(10,2)'
)
VERSIONS_DDL = "doc_key VARCHAR, status VARCHAR, is_current BOOLEAN, version_no INTEGER"
ROOMS_DDL = "room_id VARCHAR, capacity INTEGER"


def duck(
    bookings: List[Dict[str, Any]] | None = None,
    versions: List[Dict[str, Any]] | None = None,
    rooms: List[Dict[str, Any]] | None = None,
) -> Any:
    """An in-memory DuckDB with one table per expose; a row is a dict of the columns it sets."""
    import duckdb

    con = duckdb.connect()
    for table, ddl, rows in (
        (BOOKINGS, BOOKINGS_DDL, bookings or []),
        (VERSIONS, VERSIONS_DDL, versions or []),
        (ROOMS, ROOMS_DDL, rooms or []),
    ):
        con.execute(f'CREATE TABLE "{table}" ({ddl})')
        names = [
            part.split(" ")[0].strip('"') if not part.startswith('"') else part.split('"')[1]
            for part in _split_ddl(ddl)
        ]
        quoted = ", ".join(f'"{n}"' for n in names)
        marks = ", ".join("?" for _ in names)
        for row in rows:
            con.execute(
                f'INSERT INTO "{table}" ({quoted}) VALUES ({marks})',
                [row.get(n) for n in names],
            )
    return con


def _split_ddl(ddl: str) -> List[str]:
    parts: List[str] = []
    depth, current = 0, ""
    for char in ddl:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += char
    parts.append(current.strip())
    return parts
