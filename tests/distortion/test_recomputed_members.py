# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column recomputed from a scaled input moves with it: a rule that sets it against a column
that does not move refuses, at landing and in the records path."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

pytest.importorskip("duckdb")

from fluid_build.distortion import _apply, _keys  # noqa: E402
from tests.distortion import _world  # noqa: E402

pytestmark = pytest.mark.unit

ENV = {_keys.DEFAULT_SECRET_ENV: _world.SECRET}


def _expose(expose_id, schema, rules=(), invariants=(), **extra: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": f"./out/{expose_id}.parquet"},
        },
        "policy": {"privacy": {"masking": list(rules)}},
        "contract": {"schema": schema, "invariants": list(invariants)},
    }
    body.update(extra)
    return body


def _world_of(check: str) -> Dict[str, Any]:
    account = _expose(
        "account",
        [{"name": "account_id", "type": "INTEGER"}, {"name": "credit", "type": "INTEGER"}],
    )
    dues = _expose(
        "dues",
        [
            {"name": "dues_id", "type": "INTEGER"},
            {"name": "account_id", "type": "INTEGER"},
            {"name": "amount", "type": "INTEGER"},
            {"name": "total", "type": "INTEGER"},
        ],
        [{"column": "amount", "strategy": "scale"}],
        [
            {"id": "total_is_double", "check": "total = amount * 2"},
            {"id": "total_covers_credit", "check": check},
        ],
        semantics={
            "relationships": [
                {
                    "name": "account",
                    "to": "account",
                    "fromColumns": ["account_id"],
                    "toColumns": ["account_id"],
                    "cardinality": "many_to_one",
                }
            ]
        },
    )
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gym.dues",
        "name": "Dues",
        "exposes": [account, dues],
    }


def _plan(doc: Dict[str, Any], landed: Optional[str] = None):
    return _apply.DistortionPlan.build(doc, environ=ENV, landed=landed)


@pytest.mark.parametrize("landed", [None, "dues"])
def test_a_recomputed_column_set_against_a_column_that_does_not_move_refuses(landed):
    with pytest.raises(_apply.DistortionRefused, match="total_covers_credit"):
        _plan(_world_of("total >= account.credit"), landed=landed)


@pytest.mark.parametrize("landed", [None, "dues"])
def test_a_rule_that_does_not_touch_a_recomputed_column_still_plans(landed):
    assert _plan(_world_of("amount >= 0"), landed=landed) is not None


def test_a_recomputed_column_set_against_a_moving_column_of_its_kind_plans():
    doc = _world_of("total >= account.credit")
    doc["exposes"][0]["policy"]["privacy"]["masking"] = [{"column": "credit", "strategy": "scale"}]
    columns: List[Any] = [e["policy"]["privacy"]["masking"] for e in doc["exposes"]]
    assert columns[0] and columns[1]
    assert _plan(doc) is not None
