# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The exact-match share and the nearest-record share, computed in DuckDB.

``exactMatchShare``: the share of synthetic rows equal to some training row on every
audited column, a missing value equal to a missing value.

``closerToTrainingShare``: the share of synthetic rows whose nearest training row is
strictly closer than their nearest holdout row, a tie counting one half. A figure near
one half says the synthetic records sit no nearer the records they were made from than
the records they never saw; a figure near one says they copy the training set. This is
the pattern of SDMetrics' ``DCROverfittingProtection`` (MIT).

The distance is Gower's, averaged over the audited columns: a number, date or timestamp
column contributes the absolute difference over the range the contract declares, else
over the training range, capped at one; a category, boolean or text column contributes 0
when the values are equal and 1 otherwise; a missing value against a missing value is 0
and against a value 1.

Each table is read whole. The exact match runs over every row. The distance checks run on
at most :data:`SAMPLE_ROWS` rows of each table, the ones with the smallest hash of their
position and :data:`SAMPLE_SEED`, so the same tables give the same sample.

DuckDB is imported inside the functions that open it. A message from here names a column,
a row number or a table's role, never a value or a count.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "AuditColumn",
    "AuditRefused",
    "PreparedTable",
    "SAMPLE_ROWS",
    "SAMPLE_SEED",
    "Workspace",
    "audit_columns",
    "prepare_table",
]

#: The most rows of each table the distance checks use.
SAMPLE_ROWS = 20_000

#: Fixed and public: the sample is repeatable, and the seed says nothing about the records.
SAMPLE_SEED = 7_309_811

_CHUNK = 50_000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MICROSECOND = timedelta(microseconds=1)
_MOST_DIGITS_OUT = 300  # a number's decimal exponent past this is refused, not read

NUMBER, CATEGORY, TIMESTAMP = "number", "category", "timestamp"


class AuditRefused(Exception):
    """The audit cannot go on. ``event`` is a stable code, ``context`` its details."""

    def __init__(self, event: str, message: str, context: Optional[Mapping[str, str]] = None):
        super().__init__(message)
        self.event = event
        self.context = dict(context or {})


@dataclass(frozen=True)
class AuditColumn:
    """One audited column: its domain and the range the contract declares, if any.

    ``low`` and ``high`` are in the unit the distance reads: the number itself, or a
    timestamp's milliseconds since the epoch. Both are set, or neither.
    """

    name: str
    domain: str
    low: Optional[float] = None
    high: Optional[float] = None


def audit_columns(
    contract: Mapping[str, Any], expose_id: str
) -> Tuple[List[AuditColumn], List[Tuple[str, str]]]:
    """The columns of *expose_id* the audit reads, and those left out with the reason."""
    from fluid_build.policy._common import iter_exposes
    from fluid_build.profiler import defaults, runner

    plan = runner.plan_expose(contract, expose_id)
    expose = next(
        item for item in iter_exposes(dict(contract)) if item.get("exposeId") == expose_id
    )
    entries = {str(item.get("name")): item for item in expose["contract"]["schema"]}
    columns: List[AuditColumn] = []
    for each in plan.columns:
        low: Optional[float] = None
        high: Optional[float] = None
        if each.domain == runner.NUMBER:
            declared = defaults.declared_range(entries[each.name])
            if declared[0] is not None and declared[1] is not None and declared[0] < declared[1]:
                low, high = float(declared[0]), float(declared[1])
        elif each.domain == runner.TIMESTAMP and each.extreme_bounds is not None:
            floor, ceiling = each.extreme_bounds
            if floor is not None and ceiling is not None and floor < ceiling:
                low, high = float(floor), float(ceiling)
        columns.append(AuditColumn(each.name, each.domain, low, high))
    return columns, list(plan.skipped)


# ---------------------------------------------------------------------------
# Reading a table's values
# ---------------------------------------------------------------------------


@dataclass
class PreparedTable:
    """A table as the checks read it: per column its keys and, for a number or a
    timestamp, its values as floats. A missing value is ``None`` in both."""

    role: str
    rows: int
    keys: List[List[Optional[str]]]
    values: List[Optional[List[Optional[float]]]]


def _unreadable(role: str, column: str, row: int, kind: str) -> AuditRefused:
    return AuditRefused(
        "privacy_audit_value_unreadable",
        f"column {column!r} row {row} of the {role} records is not {kind}",
        {"written": "nothing", "next": "fix the value, or leave the column out of the contract"},
    )


def _number(value: Any) -> Tuple[str, float]:
    if isinstance(value, bool):
        raise ValueError
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError from None
    if not number.is_finite() or abs(number.adjusted()) > _MOST_DIGITS_OUT:
        raise ValueError
    key = "0" if number == 0 else format(number.normalize(), "f")
    return key, float(number)


def _instant(value: Any) -> Tuple[str, float]:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    else:
        text = str(value).strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        moment = datetime.fromisoformat(text)  # ValueError when it is not one
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    micro = (moment - _EPOCH) // _MICROSECOND
    return str(micro), micro / 1000.0


def _category(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def prepare_table(role: str, read: Any, columns: Sequence[AuditColumn]) -> PreparedTable:
    """Turn the values *read* returned into keys and floats; refuse one that is no number
    or instant, naming its column and row."""
    keys: List[List[Optional[str]]] = []
    values: List[Optional[List[Optional[float]]]] = []
    for column in columns:
        raw = read.values[column.name]
        column_keys: List[Optional[str]] = []
        column_values: List[Optional[float]] = []
        for row, value in enumerate(raw, start=1):
            if value is None:
                column_keys.append(None)
                column_values.append(None)
            elif column.domain == CATEGORY:
                column_keys.append(_category(value))
            else:
                try:
                    key, number = _number(value) if column.domain == NUMBER else _instant(value)
                except (ValueError, OverflowError):
                    raise _unreadable(
                        role,
                        column.name,
                        row,
                        "a number" if column.domain == NUMBER else "a date or timestamp",
                    ) from None
                column_keys.append(key)
                column_values.append(number)
        keys.append(column_keys)
        values.append(None if column.domain == CATEGORY else column_values)
    return PreparedTable(role, read.row_count, keys, values)


# ---------------------------------------------------------------------------
# DuckDB
# ---------------------------------------------------------------------------


def _create(con: Any, name: str, columns: Sequence[AuditColumn]) -> None:
    parts = ["rid BIGINT"]
    for index, column in enumerate(columns):
        parts.append(f"k{index} VARCHAR")
        if column.domain != CATEGORY:
            parts.append(f"d{index} DOUBLE")
    con.execute(f"CREATE TABLE {name} ({', '.join(parts)})")


def _load(con: Any, name: str, columns: Sequence[AuditColumn], table: PreparedTable) -> None:
    _create(con, name, columns)
    selects = ["unnest(CAST(? AS BIGINT[]))"]
    for index, column in enumerate(columns):
        selects.append("unnest(CAST(? AS VARCHAR[]))")
        if column.domain != CATEGORY:
            selects.append("unnest(CAST(? AS DOUBLE[]))")
    sql = f"INSERT INTO {name} SELECT {', '.join(selects)}"
    for start in range(0, table.rows, _CHUNK):
        stop = min(start + _CHUNK, table.rows)
        params: List[Any] = [list(range(start, stop))]
        for index, column in enumerate(columns):
            params.append(table.keys[index][start:stop])
            if column.domain != CATEGORY:
                numbers = table.values[index]
                assert numbers is not None
                params.append(numbers[start:stop])
        con.execute(sql, params)


def _term(index: int, column: AuditColumn, span: float, a: str, b: str) -> str:
    if column.domain == CATEGORY:
        return f"CASE WHEN {a}.k{index} IS NOT DISTINCT FROM {b}.k{index} THEN 0.0 ELSE 1.0 END"
    x, y = f"{a}.d{index}", f"{b}.d{index}"
    present = (
        f"least(abs({x} - {y}) / {span!r}, 1.0)"
        if span > 0
        else (f"CASE WHEN {x} = {y} THEN 0.0 ELSE 1.0 END")
    )
    return (
        f"CASE WHEN {x} IS NULL AND {y} IS NULL THEN 0.0 "
        f"WHEN {x} IS NULL OR {y} IS NULL THEN 1.0 ELSE {present} END"
    )


class Workspace:
    """The three tables in an in-memory DuckDB, and the checks over them."""

    def __init__(
        self,
        columns: Sequence[AuditColumn],
        training: PreparedTable,
        synthetic: PreparedTable,
        holdout: Optional[PreparedTable] = None,
    ) -> None:
        from fluid_build._optional import require

        require("duckdb", "profile", "fluid privacy-audit")
        from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

        for each in (training, synthetic, holdout):
            if each is not None and each.rows == 0:
                raise AuditRefused(
                    "privacy_audit_table_empty",
                    f"the {each.role} records hold no row",
                    {"written": "nothing", "next": "give a table with records"},
                )
        self.columns = list(columns)
        self._spans = [self._span(index, column, training) for index, column in enumerate(columns)]
        self._synthetic_rows = synthetic.rows
        self._con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
        _load(self._con, "training", self.columns, training)
        _load(self._con, "synthetic", self.columns, synthetic)
        self.has_holdout = holdout is not None
        if holdout is not None:
            _load(self._con, "holdout", self.columns, holdout)

    @staticmethod
    def _span(index: int, column: AuditColumn, training: PreparedTable) -> float:
        """The range a column's difference is divided by: declared, else the training range."""
        if column.domain == CATEGORY:
            return 0.0
        if column.low is not None and column.high is not None:
            return column.high - column.low
        present = [item for item in (training.values[index] or []) if item is not None]
        return max(present) - min(present) if present else 0.0

    def close(self) -> None:
        self._con.close()

    def exact_match_share(self) -> Fraction:
        """The share of synthetic rows that equal a training row on every column."""
        same = " AND ".join(
            f"t.k{index} IS NOT DISTINCT FROM s.k{index}" for index in range(len(self.columns))
        )
        row = self._con.execute(
            f"SELECT count(*) FROM synthetic s WHERE EXISTS (SELECT 1 FROM training t WHERE {same})"
        ).fetchone()
        assert row is not None
        return Fraction(int(row[0]), self._synthetic_rows)

    def _sample(self, name: str) -> str:
        sample = f"{name}_sample"
        self._con.execute(
            f"CREATE TABLE IF NOT EXISTS {sample} AS SELECT * FROM {name} "
            f"ORDER BY hash(rid + {SAMPLE_SEED}), rid LIMIT {SAMPLE_ROWS}"
        )
        return sample

    def _distance(self, a: str, b: str) -> str:
        terms = [
            _term(index, column, self._spans[index], a, b)
            for index, column in enumerate(self.columns)
        ]
        return f"round(({' + '.join(terms)}) / {len(terms)}.0, 12)"

    def nearest_record_share(self) -> Fraction:
        """The share of sampled synthetic rows nearer the training sample than the holdout's."""
        if not self.has_holdout:
            raise AuditRefused("privacy_audit_no_holdout", "no holdout records were read")
        synth = self._sample("synthetic")
        train = self._sample("training")
        hold = self._sample("holdout")
        row = self._con.execute(f"""
            WITH t AS (SELECT s.rid AS rid, min({self._distance('s', 'x')}) AS dist
                       FROM {synth} s, {train} x GROUP BY s.rid),
                 h AS (SELECT s.rid AS rid, min({self._distance('s', 'x')}) AS dist
                       FROM {synth} s, {hold} x GROUP BY s.rid)
            SELECT sum(CASE WHEN t.dist < h.dist THEN 2 WHEN t.dist = h.dist THEN 1 ELSE 0 END),
                   count(*)
            FROM t JOIN h USING (rid)
            """).fetchone()
        assert row is not None
        return Fraction(int(row[0]), 2 * int(row[1]))

    def sampled_frames(self) -> Dict[str, Dict[str, List[Any]]]:
        """The sampled tables as column name to values, for the membership check: a number
        or timestamp as a float, a category as its text, a missing value as ``None``."""
        frames: Dict[str, Dict[str, List[Any]]] = {}
        for name in ("training", "synthetic", "holdout"):
            if name == "holdout" and not self.has_holdout:
                continue
            sample = self._sample(name)
            picks = [
                f"k{index}" if column.domain == CATEGORY else f"d{index}"
                for index, column in enumerate(self.columns)
            ]
            rows = self._con.execute(
                f"SELECT {', '.join(picks)} FROM {sample} ORDER BY rid"
            ).fetchall()
            frames[name] = {
                column.name: [row[index] for row in rows]
                for index, column in enumerate(self.columns)
            }
        return frames
