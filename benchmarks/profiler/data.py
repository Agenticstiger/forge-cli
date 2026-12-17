# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The benchmark's inputs: deterministic Parquet tables written by DuckDB, with no download.

Every value is ``hash(i, seed) % m`` of DuckDB's own hash, so a scale is the same bytes on every
run of the same DuckDB version. Three shapes:

- ``wide-<rows>.parquet``: 16 columns of mixed types and null shares (whole numbers, exact
  decimals, text, dates, timestamps, a boolean), for the output-checked profile of one table;
- ``orders-<rows>.parquet``: the six columns of ``tests/profiler/fixtures/release/orders``, about
  ``rows / 5`` customers, for the private release keyed on ``customer_id``;
- ``billing-<accounts>/``: the five related tables of the billing contract in
  ``tests/profiler/dp/_follow_data.py`` (account to invoice to line, account to ticket, product to
  invoice), with ``billing.fluid.yaml`` and its rich request beside them.

A decimal is formed as an integer times a power of ten in DECIMAL arithmetic, never through a
double, so its digits are exact.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Dict

import yaml

BILLING_TABLES = ("account", "invoice", "line", "ticket", "product")


def _connect():
    import duckdb

    con = duckdb.connect()
    con.execute("SET threads = 4")
    return con


def _h(seed: int, mod: int) -> str:
    """``hash(i, seed) % mod`` as a BIGINT."""
    return f"(hash(i, {seed}) % {mod})::BIGINT"


def _cents(seed: int, mod: int, scale: str) -> str:
    """An exact decimal: ``(hash % mod) * 10^-k`` in DECIMAL arithmetic."""
    return f"(({_h(seed, mod)})::DECIMAL(18,0) * {scale})"


def write_wide(path: Path, rows: int) -> None:
    """The 16-column table of ``wide.fluid.yaml``, ``rows`` records."""
    partial = _partial(path)
    h, cents = _h, _cents
    sql = f"""
    COPY (
      SELECT
        i::BIGINT                                                         AS order_id,
        {h(1, max(rows // 5, 1))}                                         AS customer_id,
        {h(2, 400)}::INTEGER                                              AS store_id,
        (['IE','GB','DE','FR','ES','IT','NL','PL'])[1 + {h(3, 8)}]        AS market,
        (['web','store','app','phone'])[1 + {h(4, 4)}]                    AS channel,
        (['placed','paid','shipped','returned','void'])[1 + {h(5, 5)}]    AS status,
        CASE WHEN {h(6, 10)} = 0 THEN NULL
             ELSE 'sku-' || {h(7, 5000)}::VARCHAR END                     AS sku,
        {h(8, 20)}::INTEGER                                               AS quantity,
        {cents(9, 100000, '0.01')}::DECIMAL(10,2)                         AS amount,
        {cents(10, 3000, '0.0001')}::DECIMAL(6,4)                         AS discount,
        {cents(11, 20000, '0.01')}::DECIMAL(10,2)                         AS tax,
        DATE '2024-01-01' + {h(12, 730)}::INTEGER                         AS order_date,
        TIMESTAMP '2024-01-01' + to_seconds({h(13, 63072000)})            AS created_at,
        CASE WHEN {h(14, 5)} = 0 THEN NULL
             ELSE TIMESTAMP '2024-01-02' + to_seconds({h(15, 63072000)}) END AS shipped_at,
        ({h(16, 2)} = 0)                                                  AS is_member,
        CASE WHEN {h(17, 10)} < 3 THEN NULL
             ELSE 'note-' || {h(18, 200)}::VARCHAR END                    AS note
      FROM range({int(rows)}) t(i)
    ) TO '{_sql_path(partial)}' (FORMAT parquet, ROW_GROUP_SIZE 122880)
    """
    with closing(_connect()) as con:
        con.execute(sql)
    partial.replace(path)


def write_orders(path: Path, rows: int) -> None:
    """The six columns of the release fixture's ``orders``, ``rows`` records."""
    partial = _partial(path)
    h, cents = _h, _cents
    sql = f"""
    COPY (
      SELECT
        i::INTEGER                                                        AS order_id,
        {h(1, max(rows // 5, 1))}::INTEGER                                AS customer_id,
        (['paid','placed','returned','shipped'])[1 + {h(5, 4)}]           AS status,
        (['online','store'])[1 + {h(4, 2)}]                               AS channel,
        {cents(9, 100000, '0.01')}::DECIMAL(10,2)                         AS amount,
        CASE WHEN {h(17, 10)} < 3 THEN NULL
             ELSE 'note-' || {h(18, 200)}::VARCHAR END                    AS note
      FROM range({int(rows)}) t(i)
    ) TO '{_sql_path(partial)}' (FORMAT parquet, ROW_GROUP_SIZE 122880)
    """
    with closing(_connect()) as con:
        con.execute(sql)
    partial.replace(path)


def write_billing(folder: Path, accounts: int) -> Dict[str, int]:
    """The five billing tables for ``accounts`` accounts; returns each table's row count.

    An account has 0 to 6 invoices, an invoice 0 to 4 lines, an account 0 to 2 tickets plus one
    ticket that names no account; 600 products. Same columns, levels and ranges as the test
    contract.
    """
    accounts = int(accounts)
    folder.mkdir(parents=True, exist_ok=True)
    with closing(_connect()) as con:
        con.execute(f"""
        CREATE TABLE account AS
          SELECT i::INTEGER AS id,
                 (['business','personal'])[1 + (hash(i, 1) % 2)::BIGINT] AS segment,
                 (hash(i, 2) % 101)::INTEGER AS age
          FROM range(1, {accounts} + 1) t(i);
        CREATE TABLE ticket AS
          SELECT (row_number() OVER (ORDER BY a.id, k))::INTEGER AS ticket_id, a.id AS account_id,
                 (['lo','hi'])[1 + (hash(a.id, k, 3) % 2)::BIGINT] AS severity
          FROM account a, range((hash(a.id, 4) % 3)::BIGINT) r(k)
          UNION ALL SELECT 2000000000, {accounts} + 500, 'lo';
        CREATE TABLE invoice AS
          SELECT (row_number() OVER (ORDER BY a.id, k))::INTEGER AS invoice_id,
                 a.id AS account_id,
                 (1 + hash(a.id, k, 5) % 600)::INTEGER AS product_id,
                 (['open','paid'])[1 + (hash(a.id, k, 6) % 2)::BIGINT] AS status,
                 (['web','shop'])[1 + (hash(a.id, k, 7) % 2)::BIGINT] AS channel,
                 (hash(a.id, k, 8) % 11)::INTEGER AS qty,
                 (hash(a.id, k, 9) % 6)::INTEGER AS units
          FROM account a, range((hash(a.id, 10) % 7)::BIGINT) r(k);
        CREATE TABLE line AS
          SELECT (row_number() OVER (ORDER BY v.invoice_id, k))::INTEGER AS line_id,
                 v.invoice_id,
                 (['a','b'])[1 + (hash(v.invoice_id, k, 11) % 2)::BIGINT] AS kind
          FROM invoice v, range((hash(v.invoice_id, 12) % 5)::BIGINT) r(k);
        CREATE TABLE product AS
          SELECT i::INTEGER AS product_id, (['x','y','z'])[1 + i % 3] AS category,
                 (['lo','hi'])[1 + i % 2] AS tier
          FROM range(1, 601) t(i);
        """)
        counts: Dict[str, int] = {}
        for table in BILLING_TABLES:
            target = _sql_path(folder / f"{table}.parquet")
            con.execute(f"COPY (SELECT * FROM {table} ORDER BY ALL) TO '{target}' (FORMAT parquet)")
            counts[table] = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    return counts


def write_billing_contract(folder: Path) -> None:
    """``billing.fluid.yaml`` and its rich request, pinned to the contract's digest."""
    from fluid_build.profiler import _stats
    from tests.profiler.dp import _follow_data as follow

    folder.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(follow.CONTRACT, sort_keys=False)
    (folder / "billing.fluid.yaml").write_text(text, encoding="utf-8")
    digest = _stats.load_backend().contract_digest(text, name="billing.fluid.yaml")
    request = follow.request_document(digest=digest, rich=True)
    (folder / "billing.profile-request.yml").write_text(
        yaml.safe_dump(request, sort_keys=False), encoding="utf-8"
    )


def _partial(path: Path) -> Path:
    """Where a table is written before it takes its name, so a cut write is never reused."""
    return path.with_name(path.name + ".partial")


def _sql_path(path: Path) -> str:
    """A path inside a single-quoted SQL literal."""
    return str(path).replace("'", "''")
