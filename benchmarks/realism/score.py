# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Joint-fidelity scores of synthetic rows against the rows a profile was taken from.

Every score compares two tables over the same cells. A category column has one cell per
declared level and one more for a null or any value outside the levels. A number column is
binned two ways:

* ``profile``: the edges of the exact profile's ``marginalHistogram/1`` for that column, the
  bins the generator itself draws on, so the shape inside a bin does not count;
* ``sdmetrics``: ten equal-width bins over the real column's non-null range with open outer
  edges, as SDMetrics forms them (``discretize_column``, SDMetrics v0.33.1, MIT).

In both, a null is a cell of its own in the one-, two- and three-way tables alike. That is the
rule of SDMetrics' ContingencySimilarity, which keeps nulls (its TVComplement drops them), and
one rule is pinned here for every score.

Scores, lower is better: ``tvd1``, ``tvd2_mean``, ``tvd2_p90`` and ``tvd3_mean`` are the mean
(or 90th percentile) total variation distance over all columns, pairs and triples;
``cramerv_gap`` and ``mi_gap`` are the mean over pairs of |V_real - V_synthetic|, Cramér's V
over the cells either side fills, and of |MI_real - MI_synthetic| in nats. The formulas follow
the SDMetrics definitions and the NIST k-marginal pattern of averaging over every pair.

Train-on-synthetic AUC (higher is better) fits a gradient-boosted classifier on the synthetic
rows and scores it on held-out real rows (scikit-learn, BSD-3-Clause, imported only here).
"""

from __future__ import annotations

import csv
import itertools
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np

#: The scores every binning reports, in the order the results list them.
SCORES = ("tvd1", "tvd2_mean", "tvd2_p90", "tvd3_mean", "cramerv_gap", "mi_gap")
BINNINGS = ("profile", "sdmetrics")
SDMETRICS_BINS = 10


class ScoreError(ValueError):
    """A table that cannot be scored: missing columns, no rows, or bins that disagree."""


@dataclass(frozen=True)
class Column:
    name: str
    kind: str  # "category" or "number"
    levels: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Schema:
    """The prepared table's columns (``schema.json``), without the row key."""

    table: str
    columns: Tuple[Column, ...]
    target: str

    @classmethod
    def load(cls, path: Path) -> "Schema":
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
        columns = []
        for each in doc["columns"]:
            if each["kind"] not in ("category", "number"):
                raise ScoreError(f"column {each['name']}: unknown kind {each['kind']!r}")
            columns.append(Column(each["name"], each["kind"], tuple(each.get("levels", ()))))
        schema = cls(doc["table"], tuple(columns), doc["target"])
        if schema.target not in schema.names:
            raise ScoreError(f"the target {schema.target!r} is not a column")
        return schema

    @property
    def names(self) -> Tuple[str, ...]:
        return tuple(column.name for column in self.columns)


Values = Dict[str, np.ndarray]


def _number(text: str) -> float:
    return float(text) if text not in ("", None) else math.nan


def read_csv(path: Path, schema: Schema) -> Values:
    """A CSV with a header row: numbers as floats (NaN for an empty field), categories as text
    (None for an empty field). Refuses a file that lacks a column or holds no row."""
    with Path(path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        missing = [name for name in schema.names if name not in (reader.fieldnames or ())]
        if missing:
            raise ScoreError(f"{Path(path).name}: no column {', '.join(missing)}")
        rows = list(reader)
    if not rows:
        raise ScoreError(f"{Path(path).name}: no rows")
    out: Values = {}
    for column in schema.columns:
        cells = [row[column.name] for row in rows]
        if column.kind == "number":
            out[column.name] = np.array([_number(cell) for cell in cells], dtype=float)
        else:
            out[column.name] = np.array([cell if cell != "" else None for cell in cells], object)
    return out


def read_parquet(directory: Path, schema: Schema) -> Values:
    """Every ``*.parquet`` file of a sink directory, in name order (DuckDB, the ``[profile]``
    extra). Refuses a directory with no file or no row."""
    import duckdb

    files = sorted(str(each) for each in Path(directory).glob("*.parquet"))
    if not files:
        raise ScoreError(f"{directory}: no parquet file")
    connection = duckdb.connect()
    try:
        names = ", ".join('"' + name.replace('"', '""') + '"' for name in schema.names)
        data = connection.execute(f"SELECT {names} FROM read_parquet(?)", [files]).fetchnumpy()
    finally:
        connection.close()
    out: Values = {}
    for column in schema.columns:
        raw = data[column.name]
        if column.kind == "number":
            mask = np.ma.getmaskarray(raw)
            out[column.name] = np.where(mask, math.nan, np.ma.getdata(raw)).astype(float)
        else:
            values = np.ma.getdata(raw).astype(object)
            values[np.ma.getmaskarray(raw)] = None
            out[column.name] = values
    if not len(out[schema.names[0]]):
        raise ScoreError(f"{directory}: no rows")
    return out


def rows_of(values: Values) -> int:
    return len(next(iter(values.values())))


@dataclass(frozen=True)
class Binning:
    """The edges of every number column under one rule."""

    rule: str
    edges: Mapping[str, np.ndarray]

    def sizes(self, schema: Schema) -> Tuple[int, ...]:
        out = []
        for column in schema.columns:
            if column.kind == "category":
                out.append(len(column.levels) + 1)
            elif self.rule == "profile":
                out.append(len(self.edges[column.name]) - 1 + 1)
            else:
                out.append(SDMETRICS_BINS + 1)
        return tuple(out)


def profile_binning(profile: Mapping[str, Any], schema: Schema) -> Binning:
    """The edges of each number column's ``marginalHistogram/1`` in an exact profile."""
    columns = profile["tables"][schema.table]["columns"]
    edges = {}
    for column in schema.columns:
        if column.kind != "number":
            continue
        found = [
            each
            for each in columns[column.name]["statistics"]
            if each.get("definition") == "marginalHistogram/1"
            and "groupBy" not in each
            and "groupByBins" not in each
        ]
        if not found:
            raise ScoreError(f"the profile holds no marginalHistogram/1 for {column.name}")
        bins = np.array([float(edge) for edge in found[0]["bins"]])
        if len(bins) < 2 or np.any(np.diff(bins) <= 0):
            raise ScoreError(f"{column.name}: the profile's bins are not increasing")
        edges[column.name] = bins
    return Binning("profile", edges)


def sdmetrics_binning(real: Values, schema: Schema) -> Binning:
    """Ten equal-width bins over each real number column's non-null values, outer edges open."""
    edges = {}
    for column in schema.columns:
        if column.kind != "number":
            continue
        present = real[column.name][~np.isnan(real[column.name])]
        if not len(present):
            raise ScoreError(f"{column.name}: no real value to bin")
        bins = np.histogram_bin_edges(present, bins=SDMETRICS_BINS).astype(float)
        bins[0], bins[-1] = -np.inf, np.inf
        edges[column.name] = bins
    return Binning("sdmetrics", edges)


def encode(values: Values, schema: Schema, binning: Binning) -> np.ndarray:
    """One cell index per row and column, under ``binning``; the last cell of each column holds
    nulls (and, for a category, any value outside its levels)."""
    n = rows_of(values)
    codes = np.empty((n, len(schema.columns)), dtype=np.int64)
    for j, column in enumerate(schema.columns):
        raw = values[column.name]
        if column.kind == "category":
            index = {level: i for i, level in enumerate(column.levels)}
            other = len(column.levels)
            codes[:, j] = [index.get(value, other) for value in raw]
            continue
        x = np.asarray(raw, dtype=float)
        null = np.isnan(x)
        edges = binning.edges[column.name]
        if binning.rule == "profile":
            k = len(edges) - 1
            cell = np.clip(
                np.searchsorted(edges, np.where(null, edges[0], x), side="right") - 1, 0, k - 1
            )
            codes[:, j] = np.where(null, k, cell)
        else:
            cell = np.digitize(np.where(null, 0.0, x), edges) - 1
            codes[:, j] = np.where(null, SDMETRICS_BINS, np.clip(cell, 0, SDMETRICS_BINS - 1))
    return codes


def _flat(
    codes: np.ndarray, sizes: Sequence[int], columns: Sequence[int]
) -> Tuple[np.ndarray, int]:
    flat = np.zeros(len(codes), dtype=np.int64)
    cells = 1
    for j in columns:
        flat = flat * sizes[j] + codes[:, j]
        cells *= sizes[j]
    return flat, cells


def _distribution(flat: np.ndarray, cells: int, weights: Optional[np.ndarray] = None) -> np.ndarray:
    counts = np.bincount(flat, weights=weights, minlength=cells).astype(float)
    total = counts.sum()
    if total <= 0:
        raise ScoreError("a table with no weight")
    return counts / total


def tvd(p: np.ndarray, q: np.ndarray) -> float:
    return float(0.5 * np.abs(p - q).sum())


def cramers_v(p: np.ndarray, rows: int, cols: int) -> float:
    """Cramér's V of a two-way distribution, over the rows and columns it fills."""
    t = p.reshape(rows, cols)
    a, b = t.sum(1), t.sum(0)
    t = t[np.ix_(a > 0, b > 0)]
    if min(t.shape) < 2:
        return 0.0
    expected = np.outer(a[a > 0], b[b > 0])
    chi2 = ((t - expected) ** 2 / expected).sum()
    return float(np.sqrt(chi2 / (min(t.shape) - 1)))


def mutual_information(p: np.ndarray, rows: int, cols: int) -> float:
    t = p.reshape(rows, cols)
    expected = np.outer(t.sum(1), t.sum(0))
    filled = t > 0
    return float((t[filled] * np.log(t[filled] / expected[filled])).sum())


class Reference:
    """The real table under one binning, with every one-, two- and three-way table formed once,
    so many synthetic tables are scored against it cheaply."""

    def __init__(self, real: Values, schema: Schema, binning: Binning) -> None:
        self.schema = schema
        self.binning = binning
        self.sizes = binning.sizes(schema)
        codes = encode(real, schema, binning)
        if not len(codes):
            raise ScoreError("the real table holds no row")
        self.rows = len(codes)
        d = len(schema.columns)
        self.singles = [(j,) for j in range(d)]
        self.pairs = list(itertools.combinations(range(d), 2))
        self.triples = list(itertools.combinations(range(d), 3))
        self.tables: Dict[Tuple[int, ...], np.ndarray] = {}
        for each in self.singles + self.pairs + self.triples:
            flat, cells = _flat(codes, self.sizes, each)
            self.tables[each] = _distribution(flat, cells)
        self.v = {pair: cramers_v(self.tables[pair], *self._shape(pair)) for pair in self.pairs}
        self.mi = {
            pair: mutual_information(self.tables[pair], *self._shape(pair)) for pair in self.pairs
        }

    def _shape(self, pair: Tuple[int, ...]) -> Tuple[int, int]:
        return self.sizes[pair[0]], self.sizes[pair[1]]

    def score(self, synthetic: Values) -> Dict[str, float]:
        """The scores of one synthetic table."""
        codes = encode(synthetic, self.schema, self.binning)
        if not len(codes):
            raise ScoreError("the synthetic table holds no row")
        t1, t2, t3, cv, mi = [], [], [], [], []
        for each in self.singles + self.pairs + self.triples:
            flat, cells = _flat(codes, self.sizes, each)
            q = _distribution(flat, cells)
            distance = tvd(self.tables[each], q)
            if len(each) == 1:
                t1.append(distance)
            elif len(each) == 2:
                t2.append(distance)
                cv.append(abs(self.v[each] - cramers_v(q, *self._shape(each))))
                mi.append(abs(self.mi[each] - mutual_information(q, *self._shape(each))))
            else:
                t3.append(distance)
        return {
            "tvd1": float(np.mean(t1)),
            "tvd2_mean": float(np.mean(t2)) if t2 else 0.0,
            "tvd2_p90": float(np.percentile(t2, 90)) if t2 else 0.0,
            "tvd3_mean": float(np.mean(t3)) if t3 else 0.0,
            "cramerv_gap": float(np.mean(cv)) if cv else 0.0,
            "mi_gap": float(np.mean(mi)) if mi else 0.0,
        }


def _features(values: Values, schema: Schema) -> np.ndarray:
    columns = []
    for column in schema.columns:
        if column.name == schema.target:
            continue
        raw = values[column.name]
        if column.kind == "category":
            index = {level: float(i) for i, level in enumerate(column.levels)}
            columns.append(np.array([index.get(value, math.nan) for value in raw], dtype=float))
        else:
            columns.append(np.asarray(raw, dtype=float))
    return np.column_stack(columns)


def train_on_synthetic_auc(
    synthetic: Values, holdout: Values, schema: Schema, real: Values, seed: int = 0
) -> float:
    """ROC AUC on the held-out rows of a classifier fitted on ``synthetic``.

    A two-level target scores its rarer level in the real rows as the positive class; a target
    with more levels scores the one-against-rest mean over the levels the held-out rows hold.
    A synthetic table with one target level scores 0.5, as a constant guess does."""
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.metrics import roc_auc_score

    target = next(column for column in schema.columns if column.name == schema.target)
    if target.kind != "category":
        raise ScoreError(f"the target {target.name} is not a category")
    levels = list(target.levels)
    mask = [c.kind == "category" for c in schema.columns if c.name != schema.target]
    y_syn = np.array([value for value in synthetic[target.name]], dtype=object)
    keep = np.array([value in levels for value in y_syn])
    y_hold = holdout[target.name]
    if not keep.any():
        raise ScoreError("no synthetic row holds a declared target level")
    model = HistGradientBoostingClassifier(random_state=seed, categorical_features=mask)
    x_syn = _features(synthetic, schema)[keep]
    x_hold = _features(holdout, schema)
    y_fit = y_syn[keep]
    if len(levels) == 2:
        counts = {level: int(np.sum(real[target.name] == level)) for level in levels}
        positive = min(levels, key=lambda level: (counts[level], levels.index(level)))
        y_bin = (y_fit == positive).astype(int)
        if y_bin.min() == y_bin.max():
            return 0.5
        model.fit(x_syn, y_bin)
        truth = (y_hold == positive).astype(int)
        return float(roc_auc_score(truth, model.predict_proba(x_hold)[:, 1]))
    if len(set(y_fit)) < 2:
        return 0.5
    model.fit(x_syn, y_fit)
    classes = list(model.classes_)
    probabilities = model.predict_proba(x_hold)
    aucs = []
    for level in levels:
        truth = (y_hold == level).astype(int)
        if truth.min() == truth.max():
            continue
        if level in classes:
            aucs.append(float(roc_auc_score(truth, probabilities[:, classes.index(level)])))
        else:
            aucs.append(0.5)
    return float(np.mean(aucs)) if aucs else 0.5


def score_all(
    references: Mapping[str, Reference],
    synthetic: Values,
    holdout: Values,
    real: Values,
    schema: Schema,
    *,
    auc_seed: int = 0,
    auc: bool = True,
    auc_rows: Optional[Values] = None,
) -> Dict[str, Any]:
    """Every score of one synthetic table under every binning, and the train-on-synthetic AUC
    (the classifier is fitted on ``auc_rows`` when given, else on ``synthetic``)."""
    out: Dict[str, Any] = {"rows": rows_of(synthetic), "scores": {}}
    for rule, reference in references.items():
        out["scores"][rule] = reference.score(synthetic)
    if auc:
        out["tstrAuc"] = train_on_synthetic_auc(
            synthetic if auc_rows is None else auc_rows, holdout, schema, real, seed=auc_seed
        )
    return out
