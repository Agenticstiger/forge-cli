# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The gym world of :mod:`tests.distortion._gym` as records, for the application tests.

Every date column of the shift family carries its own rule, so the columns the contract's
date orders relate move together.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any, Dict, List, Tuple

from tests.distortion import _gym

SECRET = "gym-distortion-secret-0123456789abcdef-0123456789"  # pragma: allowlist secret
OTHER_SECRET = "gym-other-secret-fedcba9876543210-fedcba9876543210"  # pragma: allowlist secret

CLUBS = [(1, "north", dt.date(2018, 3, 1)), (2, "south", dt.date(2019, 6, 15))]
ACCOUNTS = [
    (10, 1, dt.date(2019, 1, 10), "basic"),
    (11, 1, dt.date(2019, 2, 20), "premium"),
    (12, 2, dt.date(2020, 5, 5), "family"),
    (13, 2, dt.date(2020, 7, 7), "student"),
]
#: dues_id, account_id, club_id, period_start, paid_on, amount, months
DUES = [
    (100, 10, 1, dt.date(2019, 2, 1), dt.date(2019, 2, 3), Decimal("30.00"), 1),
    (101, 10, 1, dt.date(2019, 3, 1), dt.date(2019, 3, 2), Decimal("30.00"), 1),
    (102, 11, 1, dt.date(2019, 3, 1), dt.date(2019, 3, 5), Decimal("45.50"), 3),
    (103, 12, 2, dt.date(2020, 6, 1), dt.date(2020, 6, 9), Decimal("80.00"), 2),
    (104, 12, 2, dt.date(2020, 7, 1), dt.date(2020, 7, 12), Decimal("80.00"), 2),
    (105, 13, 2, dt.date(2020, 8, 1), dt.date(2020, 8, 3), Decimal("12.25"), 1),
]


def contract(*, shift_all: bool = True) -> Dict[str, Any]:
    doc = _gym.contract()
    if shift_all:
        for expose_id, column in (
            ("dues", "period_start"),
            ("account", "joined_on"),
            ("club", "opened_on"),
        ):
            privacy = _gym.expose(doc, expose_id)["policy"]["privacy"]
            privacy.setdefault("masking", []).append({"column": column, "strategy": "shift"})
    return doc


def load(con: Any) -> None:
    """Create ``club``, ``account`` and ``dues`` as tables of ``con``."""
    con.execute(
        "CREATE TABLE club (club_id INTEGER, region VARCHAR, opened_on DATE, "
        "dues_total DECIMAL(14,2))"
    )
    con.execute(
        "CREATE TABLE account (account_id INTEGER, club_id INTEGER, joined_on DATE, "
        "plan_tier VARCHAR)"
    )
    con.execute(
        "CREATE TABLE dues (dues_id INTEGER, account_id INTEGER, club_id INTEGER, "
        "period_start DATE, paid_on DATE, amount DECIMAL(10,2), months INTEGER, "
        "total DECIMAL(12,2))"
    )
    totals: Dict[int, Decimal] = {}
    for row in DUES:
        totals[row[2]] = totals.get(row[2], Decimal(0)) + row[5]
    for club_id, region, opened in CLUBS:
        con.execute(
            "INSERT INTO club VALUES (?, ?, ?, ?)", [club_id, region, opened, totals[club_id]]
        )
    for row in ACCOUNTS:
        con.execute("INSERT INTO account VALUES (?, ?, ?, ?)", list(row))
    for d in DUES:
        con.execute(
            "INSERT INTO dues VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [*d, (d[5] * d[6]).quantize(Decimal("0.01"))],
        )


def distort(con: Any, plan: Any) -> Dict[str, List[Tuple[Any, ...]]]:
    """Every expose's records after distortion, children first."""
    views: Dict[str, str] = {}
    out: Dict[str, List[Tuple[Any, ...]]] = {}
    for expose_id in plan.order:
        sql = plan.layer(con, expose_id, f'SELECT * FROM "{expose_id}"', views)
        con.execute(f'CREATE OR REPLACE TEMP VIEW "d_{expose_id}" AS {sql}')
        views[expose_id] = f'SELECT * FROM "d_{expose_id}"'
        out[expose_id] = con.execute(f'SELECT * FROM "d_{expose_id}" ORDER BY 1').fetchall()
    return out
