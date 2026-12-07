# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A distortion rule that the landing cannot find in its plan refuses the run; it is never
skipped with the source values landed and the run record claiming otherwise."""

from __future__ import annotations

import pytest

pytest.importorskip("duckdb")

from tests.build_runners import test_duckdb_distortion_fix_round as T  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv(T._keys.DEFAULT_SECRET_ENV, T.SECRET)


def _world(tmp_path, key, value):
    source = T._table(tmp_path, T.FEE_DDL, T.FEE_ROWS)
    expose = T._expose("loans", T.FEE_SCHEMA, T.SCALE_FEE)
    del expose["exposeId"]
    expose[key] = value
    contract = T._contract(source, [expose])
    if value != "loans" or key != "exposeId":
        contract["builds"][0].pop("outputs")
    return contract


class TestAnExposeTheLandingCannotMatchRefuses:
    @pytest.mark.parametrize("key,value", [("id", "loans"), ("exposeId", 7), ("id", 7)])
    def test_a_distortion_rule_is_never_skipped(self, tmp_path, key, value):
        contract = _world(tmp_path, key, value)
        rc, record = T._run(tmp_path, contract)
        assert rc != 0, T._run_text(record)
        assert T._landed(tmp_path) == []
        assert "at_landing" not in T._run_text(record)

    def test_the_string_exposeid_still_lands_distorted(self, tmp_path):
        contract = _world(tmp_path, "exposeId", "loans")
        rc, record = T._run(tmp_path, contract)
        assert rc == 0, T._run_text(record)
        fees = [row[1] for row in T._landed(tmp_path)]
        assert fees != [row[1] for row in T.FEE_ROWS]
