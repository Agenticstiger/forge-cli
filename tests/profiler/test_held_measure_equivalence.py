# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Measuring in DuckDB, where a read is held, writes the same profile as measuring in Python.

Each case writes one Parquet table of columns of every kind the held path measures (whole
numbers, decimals at several scales, dates, timestamps, booleans, text) and of kinds it leaves to
Python (text that is not ASCII, a timestamp below the millisecond, a float), with nulls, repeated
values, a column of zeros, a constant column, negative values and extremes few records hold. The
profile is written twice from the same records: once as the command runs, and once with the
DuckDB measures turned off, so every column is measured in Python as before. The two documents
must be the same bytes, and so must the command's output. Every read here is held
(``sources.HOLD_FROM_ROWS`` at 0), whatever the default.
"""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

pytest.importorskip("flux_stats")
duckdb = pytest.importorskip("duckdb")

from fluid_build.cli import main  # noqa: E402
from fluid_build.profiler import _duck_declared, _duck_measure, sources  # noqa: E402
from fluid_build.providers import _duckdb_sandbox  # noqa: E402


@pytest.fixture(autouse=True)
def every_read_held(monkeypatch):
    monkeypatch.setattr(sources, "HOLD_FROM_ROWS", 0)
    # The notice about a DuckDB release's path check is given once per process; each run
    # below starts from none given, so both print it alike.
    monkeypatch.setattr(_duckdb_sandbox, "_PATH_CHECK_WARNED", set())


COLUMNS = [
    ("id", "BIGINT", "BIGINT", {"required": True}),
    ("small", "INT", "INTEGER", {}),
    ("signed", "INT", "INTEGER", {}),
    ("zeros", "INT", "INTEGER", {}),
    ("constant", "INT", "INTEGER", {}),
    ("price", "decimal(10,2)", "DECIMAL(10,2)", {}),
    ("rate", "decimal(9,6)", "DECIMAL(9,6)", {}),
    ("bounded", "decimal(6,2)", "DECIMAL(6,2)", {"range": ">= 0 and <= 500"}),
    ("day", "date", "DATE", {}),
    ("moment", "timestamp", "TIMESTAMP", {}),
    ("fine", "timestamp", "TIMESTAMP", {}),
    ("flag", "boolean", "BOOLEAN", {}),
    ("label", "string", "VARCHAR", {}),
    ("accented", "string", "VARCHAR", {}),
    ("level", "enum('lo','mid','hi')", "VARCHAR", {}),
]


def _value(name: str, rng: random.Random, row: int, rows: int) -> Any:
    if name == "id":
        return row
    if rng.random() < 0.12 and name != "constant":
        return None
    if name == "small":
        return rng.choice([1, 2, 2, 3, 40])
    if name == "signed":
        return rng.randint(-50, 50) * (1000 if row == 0 else 1)
    if name == "zeros":
        return 0
    if name == "constant":
        return 7
    if name == "bounded" and rows > 3 and row == 1 and rng.random() < 0.2:
        return Decimal("600.00")  # outside its declared range: refused, naming the record
    if name == "price":
        return Decimal(rng.randint(-2000, 90000)) / 100
    if name == "rate":
        return Decimal(rng.randint(0, 999999)) / 1000000
    if name == "bounded":
        return Decimal(rng.randint(0, 50000)) / 100
    if name == "day":
        return date(2020, 1, 1) + timedelta(days=rng.randint(0, 900))
    if name == "moment":
        base = datetime(2023, 3, 1, tzinfo=timezone.utc)
        return base + timedelta(milliseconds=rng.randint(0, 400 * 86_400_000))
    if name == "fine":
        if rows > 3 and row == rows // 2 and rng.random() < 0.2:
            return datetime(2023, 3, 1, 0, 0, 0, 1)  # below the millisecond: the reader refuses it
        return datetime(2023, 3, 1) + timedelta(seconds=rng.randint(0, 10**6))
    if name == "flag":
        return rng.random() < 0.3
    if name == "label":
        return rng.choice(["a", "b", "c", "dd", "e"])
    if name == "accented":
        return rng.choice(["cafe", "café", "café", "tea"])
    if name == "level":
        return rng.choice(["lo", "mid", "hi"])
    raise AssertionError(name)


def _write(folder: Path, seed: int, rows: int) -> None:
    rng = random.Random(seed)
    records: Dict[str, List[Any]] = {name: [] for name, *_ in COLUMNS}
    for row in range(rows):
        for name, *_ in COLUMNS:
            records[name].append(_value(name, rng, row, rows))
    con = duckdb.connect()
    try:
        selects = ", ".join(f'unnest(?)::{kind} AS "{name}"' for name, _, kind, _ in COLUMNS)
        con.execute(
            f"COPY (SELECT {selects}) TO '{folder / 'records.parquet'}' (FORMAT parquet)",
            [records[name] for name, *_ in COLUMNS],
        )
    finally:
        con.close()
    schema = []
    for name, declared, _, extra in COLUMNS:
        entry: Dict[str, Any] = {"name": name, "type": declared}
        if extra.get("required"):
            entry["required"] = True
        if "range" in extra:
            entry["validationRules"] = [{"type": "range", "constraint": extra["range"]}]
        schema.append(entry)
    contract = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.records",
        "name": "Garden records",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "records",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "./records.parquet"},
                },
                "contract": {"schema": schema},
            }
        ],
    }
    (folder / "garden.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))


def _profile(folder: Path, out: str, capsys) -> str:
    _duckdb_sandbox._PATH_CHECK_WARNED.clear()
    rc = main(
        [
            "profile",
            "--allow-non-dp-release",
            str(folder / "garden.fluid.yaml"),
            "--source",
            f"records={folder / 'records.parquet'}",
            "--out",
            str(folder / out),
        ]
    )
    said = capsys.readouterr()
    return f"rc={rc}\n{said.out}\n{said.err}".replace(out, "OUT")


def _in_python(monkeypatch) -> None:
    monkeypatch.setattr(_duck_measure, "summarise", lambda *a, **k: {})
    monkeypatch.setattr(_duck_measure, "unit_counts", lambda *a, **k: None)
    monkeypatch.setattr(_duck_declared, "measure_declared", lambda *a, **k: {})


@pytest.mark.parametrize("seed, rows", [(1, 40), (2, 120), (3, 9), (4, 300), (5, 1)])
def test_duckdb_and_python_write_the_same_profile(tmp_path, monkeypatch, capsys, seed, rows):
    monkeypatch.chdir(tmp_path)
    _write(tmp_path, seed, rows)
    held = _profile(tmp_path, "held.json", capsys)
    with monkeypatch.context() as patched:
        _in_python(patched)
        python = _profile(tmp_path, "python.json", capsys)
    assert held == python
    if (tmp_path / "python.json").exists():
        assert (tmp_path / "held.json").read_bytes() == (tmp_path / "python.json").read_bytes()
    if rows == 300:  # the same cells withheld both ways, and some are
        assert b'"status":"C"' in (tmp_path / "held.json").read_bytes().replace(b" ", b"")


@pytest.mark.slow
@pytest.mark.parametrize("seed", range(10, 40))
def test_duckdb_and_python_agree_on_many_tables(tmp_path, monkeypatch, capsys, seed):
    monkeypatch.chdir(tmp_path)
    rows = random.Random(seed).choice([2, 5, 11, 30, 90, 400])
    _write(tmp_path, seed, rows)
    held = _profile(tmp_path, "held.json", capsys)
    with monkeypatch.context() as patched:
        _in_python(patched)
        python = _profile(tmp_path, "python.json", capsys)
    assert held == python
    if (tmp_path / "python.json").exists():
        assert (tmp_path / "held.json").read_bytes() == (tmp_path / "python.json").read_bytes()


def test_the_held_path_measures_the_columns_it_can(tmp_path, monkeypatch, capsys):
    """The case above is not vacuous: DuckDB measures the columns it reads as the registry does."""
    monkeypatch.chdir(tmp_path)
    _write(tmp_path, 4, 300)
    measured: Dict[str, Any] = {}
    summarise = _duck_measure.summarise

    def spy(*args, **kwargs):
        found = summarise(*args, **kwargs)
        measured.update(found)
        return found

    monkeypatch.setattr(_duck_measure, "summarise", spy)
    _profile(tmp_path, "held.json", capsys)
    assert {"id", "small", "price", "rate", "day", "moment", "flag", "label"} <= set(measured)
    assert "accented" not in measured


def test_duckdb_and_python_give_the_sum_checks_the_same_shape(tmp_path):
    """The sum checks read, from DuckDB, what they read from the values in Python: the counts, the
    contributors, the distinct values, and the total and largest sizes on one common scale (equal
    up to one positive multiplier, which the checks do not see). A sum one record dominates is
    withheld either way; a sum no record dominates is published either way."""
    from fractions import Fraction

    from fluid_build.profiler import disclosure, runner

    path = tmp_path / "sums.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            "COPY (SELECT range AS id, 1 + range % 40 AS spread, "
            "CASE WHEN range = 0 THEN 1000000 ELSE 1 END AS dominated, "
            "((range % 997) * 0.25 - 50)::DECIMAL(10,2) AS price, "
            f"CASE WHEN range % 9 = 0 THEN NULL ELSE range % 5 END AS sparse FROM range(600)) TO '{path}'"
        )
    finally:
        con.close()
    names = ["spread", "dominated", "price", "sparse"]
    read = sources.read_columns(str(path), ["id", *names])
    assert isinstance(read.values, sources.HeldColumns)
    rule = disclosure.ACRO_DEFAULT
    summaries = _duck_measure.summarise(
        read.values,
        [(name, "number") for name in names],
        levels=runner.DEFAULT_QUANTILE_LEVELS,
        fractional_bits=16,
        rule=rule,
    )
    assert set(summaries) == set(names)
    verdicts = {}
    for name in names:
        values = [Fraction(v) for v in read.values[name] if v is not None]
        summary = summaries[name]
        _, scaled = disclosure._on_common_scale(values)
        python = disclosure.sum_shape(scaled, rule)
        duck = summary.shape
        assert duck is not None
        assert (summary.count, summary.distinct) == (len(values), len(set(values)))
        assert (duck.contributors, duck.distinct) == (python.contributors, python.distinct)
        assert len(duck.largest) == len(python.largest)
        assert all(
            d * python.total == p * duck.total
            for d, p in zip(duck.largest, python.largest, strict=True)
        )
        by_duck = disclosure.check_sum_shape(duck, rule)
        by_python = disclosure.check_sum(values, rule)
        assert (by_duck.status, by_duck.reason) == (by_python.status, by_python.reason), name
        verdicts[name] = by_duck.published
    assert verdicts["dominated"] is False and verdicts["spread"] is True


def test_a_level_a_float_cannot_hold_is_not_sent_to_quantile_disc():
    """quantile_disc takes its level as a float: 1/2 + 2^-60 would arrive as 1/2, a rank off."""
    from fractions import Fraction

    for measured in (_duck_measure, _duck_declared):
        assert measured._is_binary_fraction(Fraction(1, 4))
        assert not measured._is_binary_fraction(Fraction(1, 2) + Fraction(1, 2**60))
        assert not measured._is_binary_fraction(Fraction(1, 2**21))
        assert measured._is_binary_fraction(Fraction(3, 2**20))
        assert not measured._is_binary_fraction(Fraction(1, 3))


def test_a_decimal_of_eighteen_digits_is_measured_in_duckdb(tmp_path):
    """A DECIMAL(18,6) value of 2,000,000.5 overflowed the scaling product, which sent the whole
    table to Python; widened first, the column is measured in DuckDB."""
    from fluid_build.profiler import disclosure, runner

    path = tmp_path / "wide-decimal.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            "COPY (SELECT range AS a, (CASE WHEN range = 0 THEN 2000000.5 ELSE range * 0.25 END)"
            f"::DECIMAL(18,6) AS b FROM range(50)) TO '{path}'"
        )
    finally:
        con.close()
    read = sources.read_columns(str(path), ["a", "b"])
    found = _duck_measure.summarise(
        read.values,
        [("a", "number"), ("b", "number")],
        levels=runner.DEFAULT_QUANTILE_LEVELS,
        fractional_bits=16,
        rule=disclosure.ACRO_DEFAULT,
        means=["b"],
    )
    assert set(found) == {"a", "b"} and found["b"].maximum is not None


@pytest.mark.parametrize("per_query", [1, 100])
def test_measuring_a_few_columns_at_a_time_writes_the_same_profile(
    tmp_path, monkeypatch, capsys, per_query
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_duck_measure, "COLUMNS_PER_QUERY", per_query)
    _write(tmp_path, 4, 300)
    held = _profile(tmp_path, "held.json", capsys)
    with monkeypatch.context() as patched:
        _in_python(patched)
        python = _profile(tmp_path, "python.json", capsys)
    assert held == python
    assert (tmp_path / "held.json").read_bytes() == (tmp_path / "python.json").read_bytes()


def test_a_decimal_past_eighteen_digits_is_measured_in_duckdb(tmp_path):
    """DECIMAL(38,18) at 150.5 left DECIMAL(38) when scaled, which sent the table to Python; its
    digits are now read as the whole number they are, exactly."""
    from decimal import Decimal

    from fluid_build.profiler import disclosure, runner

    path = tmp_path / "long-decimal.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            "COPY (SELECT range AS a, (CASE WHEN range = 0 THEN 150.5 WHEN range = 1 THEN -0.25 "
            f"ELSE range * 0.125 END)::DECIMAL(38,18) AS b FROM range(60)) TO '{path}'"
        )
    finally:
        con.close()
    read = sources.read_columns(str(path), ["a", "b"])
    found = _duck_measure.summarise(
        read.values,
        [("a", "number"), ("b", "number")],
        levels=runner.DEFAULT_QUANTILE_LEVELS,
        fractional_bits=16,
        rule=disclosure.ACRO_DEFAULT,
        means=["b"],
    )
    assert set(found) == {"a", "b"}
    values = [Decimal(v) for v in read.values["b"]]
    assert found["b"].minimum == min(values) and found["b"].maximum == max(values)
    assert found["b"].total == sum(values)


def test_every_level_reaches_quantile_disc_exactly(tmp_path):
    """A level written as a decimal beside one written with an exponent could reach DuckDB 1.5 one
    unit off and take the next rank; each level is now parsed from text as a DOUBLE."""
    from fractions import Fraction

    from fluid_build.profiler import disclosure

    rows = 196_608
    path = tmp_path / "ranks.parquet"
    con = duckdb.connect()
    try:
        con.execute(f"COPY (SELECT range + 1 AS x FROM range({rows})) TO '{path}'")
    finally:
        con.close()
    read = sources.read_columns(str(path), ["x"])
    levels = [Fraction(1, 16384), Fraction(59467, 65536), Fraction(1, 2)]
    (summary,) = _duck_measure.summarise(
        read.values,
        [("x", "number")],
        levels=levels,
        fractional_bits=16,
        rule=disclosure.ACRO_DEFAULT,
    ).values()
    for level in levels:
        exact = -((-level.numerator * rows) // level.denominator)  # ceil(level * n)-th of 1..n
        assert summary.quantiles[level] == exact, level


def test_the_mean_of_a_count_and_a_total_is_the_mean_of_the_values():
    """``mean/1`` from DuckDB hands the registry only the count and the total of the grid points;
    the group it measures must be the one the values themselves give."""
    from fluid_build.profiler import runner
    from fluid_build.profiler._stats import load_backend

    (mean,) = [each for each in load_backend().statistics() if each.identifier == "mean/1"]
    values = [3, -4, 11, 0, 7]
    assert mean.measure("", runner._Summed(len(values), sum(values))) == mean.measure("", values)


def test_a_read_that_will_not_be_held_is_read_whole(tmp_path, monkeypatch):
    from fluid_build.providers import _duckdb_sandbox

    path = tmp_path / "beds.parquet"
    con = duckdb.connect()
    try:
        con.execute(f"COPY (SELECT range AS bed FROM range(100000)) TO '{path}'")
    finally:
        con.close()
    opened = []
    connect = _duckdb_sandbox.secure_duckdb_connect
    monkeypatch.setattr(
        _duckdb_sandbox,
        "secure_duckdb_connect",
        lambda *a, **k: opened.append(k.get("config")) or connect(*a, **k),
    )
    read = sources.read_columns(str(path), ["bed"], hold=False)
    assert type(read.values) is dict and read.row_count == 100000 and opened == [None]


def test_a_timestamp_of_nanoseconds_is_measured_in_duckdb(tmp_path):
    """DuckDB 2.0 takes no epoch_ms of a TIMESTAMP_NS; read as a TIMESTAMP once the probe finds
    no digit below the millisecond, the column is measured in DuckDB on every version."""
    from fluid_build.profiler import disclosure, runner

    path = tmp_path / "moments.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            "COPY (SELECT (TIMESTAMP '2024-01-01' + INTERVAL (range) MILLISECOND)::TIMESTAMP_NS "
            f"AS at FROM range(50)) TO '{path}'"
        )
    finally:
        con.close()
    read = sources.read_columns(str(path), ["at"])
    assert read.values.types["at"] == "TIMESTAMP_NS"
    found = _duck_measure.summarise(
        read.values,
        [("at", "timestamp")],
        levels=runner.DEFAULT_QUANTILE_LEVELS,
        fractional_bits=16,
        rule=disclosure.ACRO_DEFAULT,
    )
    assert set(found) == {"at"} and found["at"].count == 50
