# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One secret, two data products: every parameter differs. One product, two runs: they match."""

from __future__ import annotations

import copy

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.distortion import _apply, _keys  # noqa: E402
from tests.distortion import _world  # noqa: E402

pytestmark = pytest.mark.unit

ENV = {_keys.DEFAULT_SECRET_ENV: _world.SECRET}


def _distorted(product: str):
    doc = copy.deepcopy(_world.contract())
    doc["id"] = product
    con = duckdb.connect()
    try:
        _world.load(con)
        plan = _apply.DistortionPlan.build(doc, environ=ENV)
        return _world.distort(con, plan)
    finally:
        con.close()


class TestProductSeparation:
    def test_two_products_with_the_same_secret_distort_differently(self):
        library = _distorted("library.loans")
        garden = _distorted("garden.beds")
        for expose in ("club", "account", "dues"):
            assert library[expose] != garden[expose], expose

    def test_the_same_product_in_two_runs_distorts_identically(self):
        assert _distorted("library.loans") == _distorted("library.loans")

    def test_every_derivation_carries_the_product(self, monkeypatch):
        seen = []
        real = _keys.DistortionKey.derive

        def spy(self, kind, *parts):
            seen.append((kind, parts))
            return real(self, kind, *parts)

        monkeypatch.setattr(_keys.DistortionKey, "derive", spy)
        _distorted("library.loans")
        kinds = {kind for kind, _ in seen}
        assert {"scale/tail/contributor", "shift/days"} <= kinds
        for kind, parts in seen:
            assert "library.loans" in "\0".join(parts), kind

    def test_the_key_derives_without_a_product(self):
        key = _keys.read_key(_keys.SecretSource(), environ=ENV)
        assert key.derive("scale/tail/family", "x") == key.derive("scale/tail/family", "x")
        assert len(key.derive("anything", "a", "b")) == 32


def _named(product: str):
    doc = copy.deepcopy(_world.contract())
    doc["id"] = product
    for expose in doc["exposes"]:
        for rule in expose["policy"]["privacy"].get("masking", []):
            rule["params"] = {**rule.get("params", {}), "family": f"{rule['strategy']}_family"}
    con = duckdb.connect()
    try:
        _world.load(con)
        plan = _apply.DistortionPlan.build(doc, environ=ENV)
        return _world.distort(con, plan)
    finally:
        con.close()


class TestNamedFamiliesSeparate:
    def test_two_products_with_every_rule_named_still_distort_differently(self):
        library = _named("library.loans")
        garden = _named("garden.beds")
        for expose in ("club", "account", "dues"):
            assert library[expose] != garden[expose], expose
        # The family parameter alone (no contributor part): the permutation and the shifts.
        tiers = lambda out: [row[3] for row in out["account"]]  # noqa: E731
        assert tiers(library) != tiers(garden)
        assert [r[3] for r in library["dues"]] != [r[3] for r in garden["dues"]]
        assert [r[2] for r in library["club"]] != [r[2] for r in garden["club"]]

    def test_the_same_product_with_named_rules_is_identical(self):
        assert _named("library.loans") == _named("library.loans")
