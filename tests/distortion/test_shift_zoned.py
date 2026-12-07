# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A shift refuses a timestamp with a time zone: moved by whole days, an instant keeps its local
clock in one zone and not in another, and a daylight saving change then shows the offset. A
plain timestamp moves by whole days."""

from __future__ import annotations

import copy
import re
from typing import Any, Dict

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.distortion import _apply, _keys  # noqa: E402
from tests.distortion import _world  # noqa: E402

pytestmark = pytest.mark.unit

ENV = {_keys.DEFAULT_SECRET_ENV: _world.SECRET}

CONTRACT: Dict[str, Any] = yaml.safe_load("""
fluidVersion: "0.7.7"
kind: DataProduct
id: garden.visits
name: Garden visits
metadata:
  owner:
    team: garden-team
exposes:
  - exposeId: visit
    kind: table
    binding:
      platform: local
      format: parquet
      location: { path: ./out/visit.parquet }
    policy:
      privacy:
        masking:
          - { column: arrived_at, strategy: shift, params: { family: visit_times } }
    contract:
      schema:
        - { name: visit_id, type: INT, required: true }
        - { name: arrived_at, type: "TIMESTAMP WITH TIME ZONE", required: true }
        - { name: left_at, type: "TIMESTAMP WITH TIME ZONE", required: true }
      invariants:
        - id: left_after_arriving
          check: left_at >= arrived_at
""")

# Around the spring and autumn changes of a zone with daylight saving time.
ROWS = [
    (1, "2026-03-29 00:30:00+00", "2026-03-29 01:10:00+00"),
    (2, "2026-03-28 23:50:00+00", "2026-03-29 00:20:00+00"),
    (3, "2026-10-25 00:40:00+00", "2026-10-25 01:05:00+00"),
    (4, "2026-10-25 00:59:00+00", "2026-10-25 01:00:00+00"),
    (5, "2026-07-01 12:00:00+00", "2026-07-01 12:00:00+00"),
]


def _contract(declared: str) -> Dict[str, Any]:
    doc = copy.deepcopy(CONTRACT)
    for column in doc["exposes"][0]["contract"]["schema"][1:]:
        column["type"] = declared
    return doc


def _load(con: Any, stored: str) -> None:
    con.execute(f"CREATE TABLE visit (visit_id INTEGER, arrived_at {stored}, left_at {stored})")
    con.executemany(
        f"INSERT INTO visit VALUES (?, CAST(? AS {stored}), CAST(? AS {stored}))",
        [(i, a[:19], b[:19]) if stored == "TIMESTAMP" else (i, a, b) for i, a, b in ROWS],
    )


@pytest.mark.parametrize("zone", ["Europe/Zurich", "UTC"])
@pytest.mark.parametrize("declared", ["TIMESTAMP WITH TIME ZONE", "TIMESTAMP"])
def test_a_zoned_timestamp_refuses_whatever_the_contract_declares(zone, declared):
    con = duckdb.connect()
    try:
        con.execute(f"SET TimeZone = '{zone}'")
        _load(con, "TIMESTAMPTZ")
        plan = _apply.DistortionPlan.build(_contract(declared), environ=ENV)
        with pytest.raises(_apply.DistortionRefused) as refused:
            _world.distort(con, plan)
        text = str(refused.value)
        assert "visit.arrived_at" in text or "visit.left_at" in text
        assert "time zone" in text
        assert not re.search(r"\d{4}-\d{2}-\d{2}", text)
    finally:
        con.close()


def test_a_plain_timestamp_moves_by_whole_days_and_keeps_its_order():
    con = duckdb.connect()
    try:
        _load(con, "TIMESTAMP")
        plan = _apply.DistortionPlan.build(_contract("TIMESTAMP"), environ=ENV)
        _world.distort(con, plan)
        before = dict(
            (r[0], r[1:])
            for r in con.execute("SELECT visit_id, arrived_at, left_at FROM visit").fetchall()
        )
        moves = set()
        for visit_id, arrived, left in con.execute(
            'SELECT visit_id, arrived_at, left_at FROM "d_visit"'
        ).fetchall():
            arrived0, left0 = before[visit_id]
            assert left >= arrived
            moves.add(arrived - arrived0)
            moves.add(left - left0)
        assert len(moves) == 1
        (move,) = moves
        assert move.days != 0 and move.seconds == 0 and move.microseconds == 0
    finally:
        con.close()
