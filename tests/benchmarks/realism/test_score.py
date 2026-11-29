# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The realism scorer: its cells, its null rule and every score, checked by hand."""

from __future__ import annotations

import itertools
import json
import math
from collections import Counter

import numpy as np
import pytest

from benchmarks.realism import score


def _schema(tmp_path, columns, target="kind"):
    path = tmp_path / "schema.json"
    path.write_text(
        json.dumps({"table": "garden", "key": "id", "target": target, "columns": columns})
    )
    return score.Schema.load(path)


COLUMNS = [
    {"name": "kind", "kind": "category", "levels": ["fern", "rose", "tulip"]},
    {"name": "bed", "kind": "category", "levels": ["east", "west"]},
    {"name": "height", "kind": "number", "range": [0, 100]},
]


def _profile(edges):
    return {
        "tables": {
            "garden": {
                "columns": {
                    "height": {
                        "statistics": [
                            {"definition": "marginalHistogram/1", "bins": [str(e) for e in edges]},
                            {
                                "definition": "marginalHistogram/1",
                                "groupBy": "bed",
                                "bins": ["0", "1"],
                            },
                        ]
                    }
                }
            }
        }
    }


def _values(kinds, beds, heights):
    return {
        "kind": np.array(kinds, dtype=object),
        "bed": np.array(beds, dtype=object),
        "height": np.array(heights, dtype=float),
    }


def test_cramers_v_and_mutual_information_of_a_known_table():
    p = np.array([0.4, 0.1, 0.1, 0.4])
    assert score.cramers_v(p, 2, 2) == pytest.approx(0.6)
    expected = 0.8 * math.log(1.6) + 0.2 * math.log(0.4)
    assert score.mutual_information(p, 2, 2) == pytest.approx(expected)
    # an empty row and column do not count toward V's degrees of freedom
    padded = np.array([0.4, 0.1, 0.0, 0.1, 0.4, 0.0, 0.0, 0.0, 0.0])
    assert score.cramers_v(padded, 3, 3) == pytest.approx(0.6)
    assert score.cramers_v(np.array([0.5, 0.5, 0.0, 0.0]), 2, 2) == 0.0


def test_profile_bins_clip_to_the_end_bins_and_give_a_null_its_own_cell(tmp_path):
    schema = _schema(tmp_path, COLUMNS)
    binning = score.profile_binning(_profile([0, 10, 50, 100]), schema)
    codes = score.encode(
        _values(["fern"] * 5, ["east"] * 5, [-5, 0, 10, 99.9, math.nan]), schema, binning
    )
    assert codes[:, 2].tolist() == [0, 0, 1, 2, 3]
    assert binning.sizes(schema) == (4, 3, 4)


def test_sdmetrics_bins_are_ten_equal_widths_of_the_real_range_with_open_ends(tmp_path):
    schema = _schema(tmp_path, COLUMNS)
    real = _values(["fern"] * 3, ["east"] * 3, [0.0, 50.0, 100.0])
    binning = score.sdmetrics_binning(real, schema)
    edges = binning.edges["height"]
    assert edges[0] == -np.inf and edges[-1] == np.inf
    assert edges[1:-1].tolist() == pytest.approx([10, 20, 30, 40, 50, 60, 70, 80, 90])
    codes = score.encode(
        _values(["fern"] * 5, ["east"] * 5, [-1e9, 9.99, 10.0, 1e9, math.nan]), schema, binning
    )
    assert codes[:, 2].tolist() == [0, 0, 1, 9, 10]


def test_an_undeclared_level_and_a_null_share_the_last_cell(tmp_path):
    schema = _schema(tmp_path, COLUMNS)
    binning = score.profile_binning(_profile([0, 100]), schema)
    codes = score.encode(_values(["rose", "daisy", None], ["east"] * 3, [1, 2, 3]), schema, binning)
    assert codes[:, 0].tolist() == [1, 3, 3]


def _naive(real, synthetic, schema, binning):
    """The scores by counting rows in dictionaries, independently of the scorer's arrays."""
    r = score.encode(real, schema, binning)
    s = score.encode(synthetic, schema, binning)
    sizes = binning.sizes(schema)

    def dist(codes, cols):
        counts = Counter(tuple(row[list(cols)]) for row in codes)
        return {k: v / len(codes) for k, v in counts.items()}

    def tvd(cols):
        p, q = dist(r, cols), dist(s, cols)
        return 0.5 * sum(abs(p.get(k, 0) - q.get(k, 0)) for k in set(p) | set(q))

    def table(codes, a, b):
        t = np.zeros((sizes[a], sizes[b]))
        for (x, y), v in dist(codes, (a, b)).items():
            t[x, y] = v
        return t.ravel()

    d = len(schema.columns)
    pairs = list(itertools.combinations(range(d), 2))
    return {
        "tvd1": np.mean([tvd((j,)) for j in range(d)]),
        "tvd2_mean": np.mean([tvd(p) for p in pairs]),
        "tvd3_mean": np.mean([tvd(t) for t in itertools.combinations(range(d), 3)]),
        "cramerv_gap": np.mean(
            [
                abs(
                    score.cramers_v(table(r, a, b), sizes[a], sizes[b])
                    - score.cramers_v(table(s, a, b), sizes[a], sizes[b])
                )
                for a, b in pairs
            ]
        ),
    }


def test_scores_match_a_count_by_hand_on_random_tables(tmp_path):
    schema = _schema(tmp_path, COLUMNS)
    rng = np.random.default_rng(3)

    def draw(n):
        return _values(
            rng.choice(["fern", "rose", "tulip"], n).tolist(),
            rng.choice(["east", "west"], n).tolist(),
            rng.integers(0, 101, n).astype(float),
        )

    real, synthetic = draw(400), draw(300)
    binning = score.profile_binning(_profile([0, 25, 50, 75, 100]), schema)
    got = score.Reference(real, schema, binning).score(synthetic)
    want = _naive(real, synthetic, schema, binning)
    for key, value in want.items():
        assert got[key] == pytest.approx(value, abs=1e-12), key


def test_a_table_scored_against_itself_scores_zero(tmp_path):
    schema = _schema(tmp_path, COLUMNS)
    real = _values(
        ["fern", "rose", "tulip", "rose"], ["east", "west", "west", "east"], [1, 40, 70, 99]
    )
    reference = score.Reference(real, schema, score.profile_binning(_profile([0, 50, 100]), schema))
    assert all(value == 0 for value in reference.score(real).values())


def test_reading_refuses_a_missing_column_and_an_empty_file(tmp_path):
    schema = _schema(tmp_path, COLUMNS)
    (tmp_path / "a.csv").write_text("\n".join(["id,kind,bed", "1,fern,east", ""]))
    with pytest.raises(score.ScoreError, match="no column height"):
        score.read_csv(tmp_path / "a.csv", schema)
    (tmp_path / "b.csv").write_text("id,kind,bed,height\n")
    with pytest.raises(score.ScoreError, match="no rows"):
        score.read_csv(tmp_path / "b.csv", schema)
    (tmp_path / "c.csv").write_text("\n".join(["id,kind,bed,height", "1,fern,,", ""]))
    got = score.read_csv(tmp_path / "c.csv", schema)
    assert got["bed"].tolist() == [None] and math.isnan(got["height"][0])


def test_a_profile_without_the_column_histogram_is_refused(tmp_path):
    schema = _schema(tmp_path, COLUMNS)
    with pytest.raises(score.ScoreError, match="no marginalHistogram/1 for height"):
        score.profile_binning(
            {"tables": {"garden": {"columns": {"height": {"statistics": []}}}}}, schema
        )
    with pytest.raises(score.ScoreError, match="not increasing"):
        score.profile_binning(_profile([0, 0, 1]), schema)


def test_a_schema_whose_target_is_not_a_column_is_refused(tmp_path):
    with pytest.raises(score.ScoreError, match="target"):
        _schema(tmp_path, COLUMNS, target="colour")


def test_parquet_output_reads_back_with_nulls(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    schema = _schema(tmp_path, COLUMNS)
    out = tmp_path / "out"
    out.mkdir()
    connection = duckdb.connect()
    connection.execute(
        f"COPY (SELECT * FROM (VALUES (1, 'fern', 'east', 3), (2, 'rose', NULL, NULL)) "
        f"t(id, kind, bed, height)) TO '{out / 'a.parquet'}' (FORMAT parquet)"
    )
    got = score.read_parquet(out, schema)
    assert got["kind"].tolist() == ["fern", "rose"]
    assert got["bed"].tolist() == ["east", None]
    assert got["height"][0] == 3 and math.isnan(got["height"][1])
    with pytest.raises(score.ScoreError, match="no parquet file"):
        score.read_parquet(tmp_path / "missing", schema)


def test_train_on_synthetic_auc_scores_the_rarer_level(tmp_path):
    pytest.importorskip("sklearn")
    columns = [
        {"name": "kind", "kind": "category", "levels": ["rare", "common"]},
        {"name": "height", "kind": "number", "range": [0, 100]},
    ]
    schema = _schema(tmp_path, columns)
    rng = np.random.default_rng(0)
    heights = rng.integers(0, 101, 600).astype(float)
    kinds = np.where(heights > 80, "rare", "common").astype(object)
    rows = {"kind": kinds, "height": heights}
    auc = score.train_on_synthetic_auc(rows, rows, schema, rows, seed=0)
    assert auc > 0.95
    constant = {"kind": np.array(["common"] * 600, dtype=object), "height": heights}
    assert score.train_on_synthetic_auc(constant, rows, schema, rows) == 0.5


def test_the_holdout_reference_is_fitted_on_the_real_rows_not_on_itself(tmp_path):
    pytest.importorskip("sklearn")
    columns = [
        {"name": "kind", "kind": "category", "levels": ["rare", "common"]},
        {"name": "height", "kind": "number", "range": [0, 100]},
        {"name": "age", "kind": "number", "range": [0, 100]},
    ]
    schema = _schema(tmp_path, columns)
    rng = np.random.default_rng(1)

    def rows(n):
        return {
            "kind": rng.choice(np.array(["rare", "common"], dtype=object), n),
            "height": rng.integers(0, 101, n).astype(float),
            "age": rng.integers(0, 101, n).astype(float),
        }

    real, holdout = rows(400), rows(400)  # the target is independent of the features
    own = score.score_all({}, holdout, holdout, real, schema)["tstrAuc"]
    fitted = score.score_all({}, holdout, holdout, real, schema, auc_rows=real)["tstrAuc"]
    assert own > 0.8  # a classifier scored on the rows it was fitted on
    assert fitted < 0.6
