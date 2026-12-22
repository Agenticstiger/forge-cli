# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Related Parquet tables of a gym, profiled with their reads held in DuckDB and without.

A ``member`` has ``visit`` rows and ``locker`` rows; a visit names its member. The request asks
for what a profile measures across tables: histograms and level histograms, rank correlations,
two-way groupings of a table's own columns, a relationship's children per parent grouped by
parent columns, and a child column grouped through the relationship by a parent column.

:func:`write_tables` writes the records with DuckDB from ``hash(i, seed)``, so a seed is the
same records on every run, and a *shape* bends them toward an edge: nulls, ties, values whose
grid points leave 128-bit integers, keys no parent holds, parents that share a key.
:func:`profile` runs ``fluid profile`` on them, every read held (``HOLD_FROM_ROWS = 0``) or none
(``None``); the two documents must be byte-identical.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from fluid_build.profiler import sources

REQUEST_URL = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-2-0/FluxProfileRequest.json"
)
TABLES = ("member", "visit", "locker")

CONTRACT: Dict[str, Any] = yaml.safe_load("""
fluidVersion: "0.7.7"
kind: DataProduct
id: gym.visits
name: Gym
metadata:
  owner:
    team: gym-team
exposes:
  - exposeId: member
    kind: table
    binding:
      platform: local
      format: parquet
      location: { path: ./out/member.parquet }
    contract:
      schema:
        - { name: id, type: INT, required: false }
        - { name: plan, type: "enum('basic','plus')", required: false }
        - name: age
          type: INT
          required: false
          validationRules:
            - { type: range, constraint: ">= 0 and <= 100" }
        - { name: joined, type: timestamp, required: false }
    semantics:
      entities:
        - { name: member, type: primary, expr: id }
  - exposeId: visit
    kind: table
    binding:
      platform: local
      format: parquet
      location: { path: ./out/visit.parquet }
    contract:
      schema:
        - { name: visit_id, type: INT, required: true }
        - { name: member_id, type: INT, required: false }
        - { name: room, type: "enum('gym','pool','sauna')", required: false }
        - name: minutes
          type: INT
          required: false
          validationRules:
            - { type: range, constraint: ">= 0 and <= 300" }
        - { name: fee, type: "decimal(10,2)", required: false }
        - { name: weight, type: "decimal(12,6)", required: false }
        - { name: big, type: "decimal(38,6)", required: false }
        - { name: checked_in, type: timestamp, required: false }
    semantics:
      entities:
        - { name: visit, type: primary, expr: visit_id }
      relationships:
        - name: made_by
          to: member
          fromColumns: [member_id]
          toColumns: [id]
          cardinality: many_to_one
  - exposeId: locker
    kind: table
    binding:
      platform: local
      format: parquet
      location: { path: ./out/locker.parquet }
    contract:
      schema:
        - { name: locker_id, type: INT, required: true }
        - { name: member_id, type: INT, required: false }
        - { name: size, type: "enum('s','m','l')", required: false }
    semantics:
      entities:
        - { name: locker, type: primary, expr: locker_id }
      relationships:
        - name: held_by
          to: member
          fromColumns: [member_id]
          toColumns: [id]
          cardinality: many_to_one
""")


def request_document(digest: str) -> Dict[str, Any]:
    """The request of format 1-2-0 over the three tables."""
    pairs = ["minutes", "fee", "weight", "big", "checked_in"]
    return {
        "_schemaURL": REQUEST_URL,
        "encoding": {"fractionalBits": 16, "rounding": "floor"},
        "contract": {"digest": digest},
        "tables": {
            "member": {
                "columns": {
                    "id": {"domain": "number"},
                    "plan": {"domain": "category", "statistics": ["levelHistogram/1"]},
                    "age": {"domain": "number", "statistics": ["marginalHistogram/1"]},
                    "joined": {"domain": "timestamp"},
                },
            },
            "visit": {
                "columns": {
                    "visit_id": {"domain": "number"},
                    "member_id": {"domain": "number"},
                    "room": {"domain": "category", "statistics": ["levelHistogram/1"]},
                    "minutes": {"domain": "number", "statistics": ["marginalHistogram/1"]},
                    "fee": {"domain": "number"},
                    "weight": {"domain": "number"},
                    "big": {"domain": "number"},
                    "checked_in": {"domain": "timestamp"},
                },
                "rankCorrelations": [
                    {"definition": "kendallTau/1", "columns": pairs},
                    {"definition": "spearmanRho/1", "columns": pairs},
                ],
                "cliqueColumns": ["room", "minutes"],
            },
            "locker": {
                "columns": {
                    "locker_id": {"domain": "number"},
                    "member_id": {"domain": "number"},
                    "size": {"domain": "category", "statistics": ["levelHistogram/1"]},
                },
            },
        },
        "relationships": [
            {
                "parent": {"table": "member", "columns": ["id"]},
                "child": {"table": "visit", "columns": ["member_id"]},
                "statistics": ["marginalHistogram/1"],
                "groupBy": ["plan", "age"],
                "linked": [{"column": "room", "parentColumn": "plan"}],
            },
            {
                "parent": {"table": "member", "columns": ["id"]},
                "child": {"table": "locker", "columns": ["member_id"]},
                "statistics": ["marginalHistogram/1"],
                "groupBy": ["plan"],
                "linked": [{"column": "size", "parentColumn": "plan"}],
            },
        ],
    }


#: The edges a seed's records can be bent toward.
SHAPES = ("plain", "nulls", "ties", "huge", "orphans", "shared-keys", "empty-child")


def write_tables(folder: Path, *, members: int, seed: int, shape: str = "plain") -> None:
    """The three tables for *members* members, bent toward *shape* (:data:`SHAPES`)."""
    import duckdb

    folder.mkdir(parents=True, exist_ok=True)
    spread = 3 if shape == "ties" else 1_000_000

    def maybe_null(row: str, salt: int, expression: str) -> str:
        if shape != "nulls":
            return expression
        return f"CASE WHEN hash({row}, {seed}, {salt}) % 7 = 0 THEN NULL ELSE {expression} END"

    def h(row: str, salt: int, modulus: int) -> str:
        return f"(hash({row}, {seed}, {salt}) % {modulus})"

    v = "m.id, k"  # a visit's row
    big = (
        f"({h(v, 31, 9)} + 1)::DECIMAL(38,6) * 1e31::DECIMAL(38,0)"
        if shape == "huge"
        else f"{h(v, 31, 2000000)}::DECIMAL(38,6) / 1000"
    )
    member_id = f"m.id + ({h('m.id', 41, 3)} = 0)::INT * 100000" if shape == "orphans" else "m.id"
    parent_id = "(i + 1) // 2" if shape == "shared-keys" else "i"
    visits = "0" if shape == "empty-child" else h("m.id", 10, 5)
    sql = f"""
    CREATE TABLE member AS
      SELECT {maybe_null('i', 1, parent_id)}::INTEGER AS id,
             {maybe_null('i', 2, f"(['basic','plus'])[1 + {h('i', 2, 2)}::BIGINT]")} AS plan,
             {maybe_null('i', 3, h('i', 3, 101))}::INTEGER AS age,
             {maybe_null('i', 4, f"TIMESTAMP '2020-01-01' + INTERVAL ({h('i', 4, 1000)}) DAY")}
               AS joined
      FROM range(1, {members} + 1) t(i);
    CREATE TABLE visit AS
      SELECT (row_number() OVER (ORDER BY m.id, k))::INTEGER AS visit_id,
             ({member_id})::INTEGER AS member_id,
             {maybe_null(v, 5, f"(['gym','pool','sauna'])[1 + {h(v, 5, 3)}::BIGINT]")} AS room,
             {maybe_null(v, 6, h(v, 6, min(spread, 301)))}::INTEGER AS minutes,
             ({maybe_null(v, 7, f"{h(v, 7, spread)}::DECIMAL(12,2) / 100")})::DECIMAL(10,2) AS fee,
             ({maybe_null(v, 8, f"{h(v, 8, spread)}::DECIMAL(14,6) / 1000")})::DECIMAL(12,6)
               AS weight,
             ({maybe_null(v, 9, big)})::DECIMAL(38,6) AS big,
             {maybe_null(v, 11, f"TIMESTAMP '2024-01-01' + INTERVAL ({h(v, 11, spread)}) MINUTE")}
               AS checked_in
      FROM (SELECT DISTINCT id FROM member WHERE id IS NOT NULL) m,
           range(({visits})::BIGINT) r(k);
    CREATE TABLE locker AS
      SELECT (row_number() OVER (ORDER BY m.id, k))::INTEGER AS locker_id,
             m.id AS member_id,
             (['s','m','l'])[1 + {h('m.id, k', 12, 3)}::BIGINT] AS size
      FROM (SELECT DISTINCT id FROM member WHERE id IS NOT NULL) m,
           range({h('m.id', 13, 3)}::BIGINT) r(k);
    """
    con = duckdb.connect()
    try:
        con.execute(sql)
        for table in TABLES:
            target = str(folder / f"{table}.parquet").replace("'", "''")
            con.execute(f"COPY (SELECT * FROM {table} ORDER BY ALL) TO '{target}' (FORMAT parquet)")
    finally:
        con.close()


def write_contract(folder: Path) -> None:
    """``gym.fluid.yaml`` and its request, pinned to the contract's digest."""
    from fluid_build.profiler import _stats

    text = yaml.safe_dump(CONTRACT, sort_keys=False)
    (folder / "gym.fluid.yaml").write_text(text, encoding="utf-8")
    digest = _stats.load_backend().contract_digest(text, name="gym.fluid.yaml")
    (folder / "gym.profile-request.yml").write_text(
        yaml.safe_dump(request_document(digest), sort_keys=False), encoding="utf-8"
    )


def argv(folder: Path, out: Path) -> List[str]:
    sourced: List[str] = []
    for table in TABLES:
        sourced += ["--source", f"{table}={folder / (table + '.parquet')}"]
    return [
        "profile",
        str(folder / "gym.fluid.yaml"),
        "--request",
        str(folder / "gym.profile-request.yml"),
        *sourced,
        "--allow-non-dp-release",
        "--out",
        str(out),
    ]


def profile(monkeypatch: Any, folder: Path, *, held: bool, name: Optional[str] = None) -> str:
    """The document ``fluid profile`` writes, every read held in DuckDB or none, as text.

    A refusal is returned as its exit code and output instead, so a refused profile compares too.
    """
    from fluid_build.cli import main

    out = folder / f"{name or ('held' if held else 'listed')}.profile.json"
    with monkeypatch.context() as patched:
        patched.setattr(sources, "HOLD_FROM_ROWS", 0 if held else None)
        patched.chdir(folder)
        code = main(argv(folder, out))
    if code != 0 or not out.exists():
        return f"exit {code}"
    text = out.read_text(encoding="utf-8")
    out.unlink()
    return text
