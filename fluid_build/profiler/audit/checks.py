# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The exact-match share and the nearest-record share, computed in DuckDB.

``exactMatchShare``: the share of synthetic rows equal to some training row on every
audited column, a missing value equal to a missing value.

``closerToTrainingExcess``: how far the share of synthetic rows whose nearest training row
is strictly closer than their nearest holdout row (a tie counting the share independent rows get) lies above what
independent synthetic rows would give. Independent rows are nearer the larger sample more
often, by chance alone: with a training sample of ``t`` rows and a holdout sample of ``h`` rows
the share to expect is ``b = t / (t + h)``, and the figure is ``(share - b) / (1 - b)``: about
0 for rows independent of both tables, 1 for copies of training rows, below 0 when the rows sit
nearer the holdout. This is the pattern of SDMetrics' ``DCROverfittingProtection`` (MIT), with
the baseline for unequal sample sizes. Because the figure divides by ``1 - b``, a holdout of
fewer than a quarter as many rows as the training records is refused: its noise would be
magnified. Above 20,000 training rows the check sees a sample of them, so it finds near copies
of the sampled share only; the exact match reads every row.

The distance is Gower's, averaged over the audited columns: a number, date or timestamp
column contributes the absolute difference over the range the contract declares, else
over the training range, capped at one; a category, boolean or text column contributes 0
when the values are equal and 1 otherwise; a missing value against a missing value is 0
and against a value 1.

Each table is read whole. The exact match runs over every row. The distance checks run on
a sample of each table: the rows with the smallest hash of their position and
:data:`SAMPLE_SEED`, at most :data:`SAMPLE_ROWS` rows from each table on its own. The sample
sizes are not stated, though the width of the nearest-record interval and the stated excess
together give a rough estimate of the ratio of the two samples when either table holds fewer
than :data:`SAMPLE_ROWS` rows. The same rows come on every run over the same input in the same order
with the same DuckDB version (the hash is DuckDB's).

A holdout that is the training table is refused. The training sample is split in two halves by
the same hash order, A and B; the share of holdout-sample rows equal to a row of A, less the
share of B rows equal to a row of A (both against the same reference, so a table's own
repetition cancels), above :data:`OVERLAP_EXCESS_LIMIT` refuses the holdout. No figure is stated.

DuckDB is imported inside the functions that open it. A message from here names a column,
a row number or a table's role, never a value or a count.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from fluid_build.providers._duckdb_compat import one_row

__all__ = [
    "AuditColumn",
    "AuditRefused",
    "PreparedTable",
    "MIN_HOLDOUT_SHARE",
    "MIN_SYNTHETIC_ROWS",
    "OVERLAP_EXCESS_LIMIT",
    "SAMPLE_ROWS",
    "SAMPLE_SEED",
    "Workspace",
    "audit_columns",
    "prepare_table",
    "training_excess",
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

#: What a table is called in a message: the records a profile was released from are the
#: training records.
_ROLE_NAMES = {"source": "training", "synthetic": "synthetic", "holdout": "holdout"}

#: ASCII number text only: a digit from another script, an underscore or a thousands
#: separator is refused, not read as a number it might not be.
_NUMBER_TEXT = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", re.ASCII)

_TRUE_TEXT = frozenset({"true", "1"})
_FALSE_TEXT = frozenset({"false", "0"})

#: How much more of the holdout sample than of the training sample's own second half equals a
#: row of the training sample's first half, above which the holdout is refused. Public.
OVERLAP_EXCESS_LIMIT = Fraction(1, 4)

#: The fewest holdout rows, as a share of the training rows, the nearest-record figure is
#: stated for: it divides by one minus the share expected from independent rows. Public.
MIN_HOLDOUT_SHARE = Fraction(1, 4)

#: The fewest synthetic rows the nearest-record check reads. Under independence its figure
#: spreads by about sqrt(b / ((1 - b) n)); at the largest b the quarter rule allows (0.8),
#: 1,000 rows keep the default threshold of 0.2 about three spreads from 0. Synthetic records
#: are published, so the rule discloses nothing.
MIN_SYNTHETIC_ROWS = 1_000


def _role(role: str) -> str:
    return _ROLE_NAMES.get(role, role)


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
    timestamp's milliseconds since the epoch. Both are set, or neither. ``boolean`` is set
    for a column the contract types as a boolean, which is read as a category whose two
    levels have several spellings.
    """

    name: str
    domain: str
    low: Optional[float] = None
    high: Optional[float] = None
    boolean: bool = False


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
        boolean = each.domain == runner.CATEGORY and defaults._is_boolean(
            entries[each.name].get("type")
        )
        columns.append(AuditColumn(each.name, each.domain, low, high, boolean))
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
        f"column {column!r} row {row} of the {_role(role)} records is not {kind}",
        {"written": "nothing", "next": "fix the value, or leave the column out of the contract"},
    )


def _number(value: Any) -> Tuple[str, float]:
    """The key and the float of a number. The key is exact (its digits and exponent, trailing
    zeros dropped), so two numbers that differ in any digit have two keys."""
    if isinstance(value, bool):
        raise ValueError
    text = str(value).strip()
    if _NUMBER_TEXT.fullmatch(text) is None:
        raise ValueError
    try:
        number = Decimal(text)
    except InvalidOperation:
        raise ValueError from None
    sign, digits, exponent = number.as_tuple()
    if not any(digits):
        return "0", 0.0
    if number.adjusted() > _MOST_DIGITS_OUT:
        raise ValueError
    kept = list(digits)
    while kept[-1] == 0:
        kept.pop()
        exponent += 1  # type: ignore[operator]
    return f"{'-' if sign else ''}{''.join(map(str, kept))}e{exponent}", float(number)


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


def _boolean(value: Any) -> str:
    """``true``, ``false``, ``1`` and ``0`` in any case are the two levels of a boolean."""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value).strip().lower()
    if text in _TRUE_TEXT:
        return "true"
    if text in _FALSE_TEXT:
        return "false"
    raise ValueError


def _category(value: Any) -> str:
    """A category's key: its text, composed (NFC), so a letter and its decomposed spelling
    are one level. Raises :class:`UnicodeEncodeError` for text that cannot be stored."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Decimal):  # a fraction is no category; fluid profile refuses it too
        raise ValueError
    text = str(value)
    text.encode("utf-8")
    return unicodedata.normalize("NFC", text)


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
                try:
                    column_keys.append(_boolean(value) if column.boolean else _category(value))
                except ValueError:  # includes UnicodeEncodeError
                    raise _unreadable(
                        role,
                        column.name,
                        row,
                        "true, false, 1 or 0" if column.boolean else "text that can be stored",
                    ) from None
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


# No column name, table name or value is ever written into the SQL below: columns are
# ``k{i}`` and ``d{i}`` by position, the tables have fixed names, and every value reaches
# DuckDB as a parameter. So ``providers/_sql_safety.py``, which guards identifiers and
# literals taken from a contract, has nothing to guard here.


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


def training_excess(share: Fraction, baseline: Fraction) -> Fraction:
    """``(share - baseline) / (1 - baseline)``: 0 at the share independent rows give, 1 for
    copies. *baseline* is the training sample's share of the two samples' rows."""
    return (share - baseline) / (1 - baseline)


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
                    f"the {_role(each.role)} records hold no row",
                    {"written": "nothing", "next": "give a table with records"},
                )
        self.columns = list(columns)
        self._spans = [self._span(index, column, training) for index, column in enumerate(columns)]
        for column, span in zip(columns, self._spans, strict=True):
            if not math.isfinite(span):
                raise AuditRefused(
                    "privacy_audit_range_unusable",
                    f"column {column.name!r} spans a range too wide to measure",
                    {"written": "nothing", "next": "declare a narrower range for the column"},
                )
        self._rows = {
            "training": training.rows,
            "synthetic": synthetic.rows,
            "holdout": 0 if holdout is None else holdout.rows,
        }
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

    def _same(self, a: str, b: str) -> str:
        return " AND ".join(
            f"{a}.k{index} IS NOT DISTINCT FROM {b}.k{index}" for index in range(len(self.columns))
        )

    def exact_match_counts(self) -> Tuple[int, int]:
        """The synthetic rows that equal a training row on every column, and all synthetic rows."""
        row = one_row(
            self._con.execute(
                "SELECT count(*) FROM synthetic s "
                f"WHERE EXISTS (SELECT 1 FROM training t WHERE {self._same('t', 's')})"
            )
        )
        return int(row[0]), self._rows["synthetic"]

    def exact_match_share(self) -> Fraction:
        """The share of synthetic rows that equal a training row on every column."""
        hits, rows = self.exact_match_counts()
        return Fraction(hits, rows)

    def require_holdout_large_enough(self) -> None:
        """Refuse a holdout of fewer than a quarter as many rows as the training records: the
        nearest-record figure divides by one minus the share independent rows would give, and
        a small holdout would make it noise. No count is stated."""
        if not self.has_holdout:
            return
        if self._sample_size("holdout") < self._sample_size("training") * MIN_HOLDOUT_SHARE:
            raise AuditRefused(
                "privacy_audit_holdout_too_small",
                "the holdout holds too few rows next to the training records for the "
                "nearest-record check to be steady",
                {
                    "written": "nothing",
                    "next": "hold out at least a fifth of the records (at least a quarter as "
                    "many rows as the training records)",
                },
            )
        if self._sample_size("synthetic") < MIN_SYNTHETIC_ROWS:
            raise AuditRefused(
                "privacy_audit_synthetic_too_small",
                f"the nearest-record check needs at least {MIN_SYNTHETIC_ROWS:,} synthetic rows "
                "to tell copies from chance",
                {
                    "written": "nothing",
                    "next": f"generate at least {MIN_SYNTHETIC_ROWS:,} synthetic rows, or run "
                    "with --without-holdout",
                },
            )

    def require_distinct_holdout(self) -> None:
        """Refuse a holdout that is mostly the training table: the distance and membership
        checks would then compare a table with itself. The share is never stated."""
        if not self.has_holdout:
            return
        excess = self.holdout_overlap_excess()
        if excess is not None and excess > OVERLAP_EXCESS_LIMIT:
            raise AuditRefused(
                "privacy_audit_holdout_overlaps",
                "the holdout overlaps the training records, so the checks would compare a "
                "table with itself",
                {"written": "nothing", "next": "give real records the profile never read"},
            )

    def holdout_overlap_excess(self) -> Optional[Fraction]:
        """The share of holdout-sample rows equal to a row of the training sample's first half
        (A) less the share of its second half (B) equal to one: both against A, so the table's
        own repetition cancels. ``None`` when the training sample is a single row."""
        train = self._sample("training")
        hold = self._sample("holdout")
        count = one_row(self._con.execute(f"SELECT count(*) FROM {train}"))
        if int(count[0]) < 2:
            return None
        self._con.execute(
            "CREATE TABLE IF NOT EXISTS training_a AS SELECT * FROM "
            f"(SELECT *, row_number() OVER (ORDER BY hash(rid + {SAMPLE_SEED}), rid) AS pos "
            f"FROM {train}) WHERE pos <= (SELECT (count(*) + 1) // 2 FROM {train})"
        )
        self._con.execute(
            "CREATE TABLE IF NOT EXISTS training_b AS SELECT * FROM "
            f"(SELECT *, row_number() OVER (ORDER BY hash(rid + {SAMPLE_SEED}), rid) AS pos "
            f"FROM {train}) WHERE pos > (SELECT (count(*) + 1) // 2 FROM {train})"
        )

        def share(name: str) -> Fraction:
            row = one_row(
                self._con.execute(
                    f"SELECT count(*) FILTER (WHERE EXISTS (SELECT 1 FROM training_a t "
                    f"WHERE {self._same('t', 'x')})), count(*) FROM {name} x"
                )
            )
            return Fraction(int(row[0]), int(row[1]))

        return share(hold) - share("training_b")

    def _sample_size(self, name: str) -> int:
        """Rows of *name* the distance checks use: the table's own size, at most
        :data:`SAMPLE_ROWS`. Each table is sampled on its own."""
        return min(self._rows[name], SAMPLE_ROWS)

    def _sample(self, name: str) -> str:
        sample = f"{name}_sample"
        self._con.execute(
            f"CREATE TABLE IF NOT EXISTS {sample} AS SELECT * FROM {name} "
            f"ORDER BY hash(rid + {SAMPLE_SEED}), rid LIMIT {self._sample_size(name)}"
        )
        return sample

    def _distance(self, a: str, b: str) -> str:
        terms = [
            _term(index, column, self._spans[index], a, b)
            for index, column in enumerate(self.columns)
        ]
        return f"round(({' + '.join(terms)}) / {len(terms)}.0, 12)"

    def _baseline(self) -> Fraction:
        """The share independent rows give: the training sample's part of the two samples."""
        training = self._sample_size("training")
        return Fraction(training, training + self._sample_size("holdout"))

    def nearest_record_share(self) -> Fraction:
        """The share of sampled synthetic rows nearer the training sample than the holdout's.

        A row equally near both is credited with :meth:`_baseline`, the share an independent
        row gets, not one half: a table of categories ties often, and a tie credited at one
        half would move the figure by the samples' sizes alone and let them be read back.
        """
        nearer, tied, rows = self.nearest_record_counts()
        return (nearer + tied * self._baseline()) / rows

    def nearest_record_counts(self) -> Tuple[int, int, int]:
        """The sampled synthetic rows nearer the training sample, those equally near both, and all.

        The counts feed :meth:`nearest_record_share` and the interval of the excess; none of
        them is ever stated.
        """
        if not self.has_holdout:
            raise AuditRefused("privacy_audit_no_holdout", "no holdout records were read")
        synth = self._sample("synthetic")
        train = self._sample("training")
        hold = self._sample("holdout")
        row = one_row(self._con.execute(f"""
            WITH t AS (SELECT s.rid AS rid, min({self._distance('s', 'x')}) AS dist
                       FROM {synth} s, {train} x GROUP BY s.rid),
                 h AS (SELECT s.rid AS rid, min({self._distance('s', 'x')}) AS dist
                       FROM {synth} s, {hold} x GROUP BY s.rid)
            SELECT count(*) FILTER (WHERE t.dist < h.dist),
                   count(*) FILTER (WHERE t.dist = h.dist),
                   count(*)
            FROM t JOIN h USING (rid)
            """))
        nearer, tied, rows = (int(each) for each in row)
        return nearer, tied, rows

    def closer_to_training_excess(self) -> Fraction:
        """The nearest-record share above what independent rows give, scaled so copies are 1."""
        return training_excess(self.nearest_record_share(), self._baseline())

    def closer_to_training_figure(self) -> Tuple[Fraction, Tuple[float, float]]:
        """The excess and its bootstrap interval from one pass over the samples."""
        from fluid_build.profiler.audit import intervals

        nearer, tied, rows = self.nearest_record_counts()
        baseline = self._baseline()
        excess = training_excess((nearer + tied * baseline) / rows, baseline)
        return excess, intervals.bootstrap_excess(nearer, tied, rows, baseline)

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
