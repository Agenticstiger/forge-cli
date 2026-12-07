# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A coarse profile forms no consumer query and no grouping over a sensitive column.

The records are a gym's dues (``tests/profiler/_gym.py``): ``amount`` and ``club`` are
confidential, ``region`` is not. A query that reads, filters on or groups by a sensitive column
would count the column at the rounding base, finer than the limits allow, so it is named under
Not measured with the coarse reason, ``--strict`` refuses it before any record is read, and a
finished document that holds one is refused.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

import pytest

from fluid_build.profiler import confidentiality as conf
from fluid_build.profiler import request as asked_for
from fluid_build.profiler import sources
from fluid_build.profiler._stats import load_backend
from fluid_build.profiler.runner import ProfileError
from tests.profiler import _gym

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.request")

URL = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-5-0/FluxProfileRequest.json"
)
COARSE = conf.Release(("coarse",), conf.DEFAULT_COARSENING)
COLUMNS: Dict[str, Any] = {
    "amount": {"domain": "number", "metrics": ["sum"], "statistics": ["marginalHistogram/1"]},
    "club": {"domain": "category", "statistics": ["levelHistogram/1"]},
    "region": {"domain": "category", "statistics": ["levelHistogram/1"]},
}


@pytest.fixture
def no_reading(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a record was read")

    monkeypatch.setattr(sources, "read_columns", refuse)


def _request(sql: str, by: Optional[str] = None, **more: Any):
    query: Dict[str, Any] = {"name": "q", "sql": sql, "unit": {"table": "dues"}}
    if by is not None:
        query["groupBy"] = by
    built = {
        "_schemaURL": URL,
        "tables": {"dues": {"rowCount": True, "columns": json.loads(json.dumps(COLUMNS)), **more}},
        "queries": [query],
        "tier": "coarse",
    }
    return load_backend().read_request(json.dumps(built), name="dues.yml")


QUERIES = [
    pytest.param("SELECT region FROM dues WHERE amount > 990", None, id="threshold"),
    pytest.param("SELECT club FROM dues WHERE club = 'club00'", None, id="folded-level"),
    pytest.param("SELECT club FROM dues", "club", id="grouped-by-sensitive"),
    pytest.param("SELECT region, club FROM dues WHERE amount > 500", "club", id="grouped-filtered"),
]


@pytest.mark.parametrize(("sql", "by"), QUERIES)
def test_a_query_over_a_sensitive_column_is_named_and_not_formed(tmp_path, sql, by):
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path), request=_request(sql, by))
    named = [why for what, why in result.not_measured if what.startswith("query")]
    assert named and asked_for.COARSE_FACT in named[0]
    assert not result.document.get("queries")


@pytest.mark.parametrize(("sql", "by"), QUERIES)
def test_strict_refuses_a_query_over_a_sensitive_column_before_reading(
    tmp_path, no_reading, sql, by
):
    with pytest.raises(ProfileError) as refused:
        _gym.profile(_gym.contract(), _gym.write(tmp_path), request=_request(sql, by), strict=True)
    assert refused.value.event == "profile_request_not_formed"


def test_a_query_that_names_no_sensitive_column_is_still_formed(tmp_path):
    result = _gym.profile(
        _gym.contract(),
        _gym.write(tmp_path),
        request=_request("SELECT region FROM dues WHERE region = 'north'"),
    )
    assert result.document["queries"]
    assert not [what for what, _ in result.not_measured if what.startswith("query")]


def test_a_finished_document_with_a_query_over_a_sensitive_column_is_refused():
    document = {
        "tables": {"dues": {"columns": {}}},
        "queries": [{"name": "q", "statistics": [{"definition": "levelHistogram/1"}]}],
    }
    held = {"dues": frozenset({"club"})}
    for reads in ({"q": [("dues", "club")]}, {}, None):
        with pytest.raises(conf.ConfidentialityError):
            conf.check_coarse(document, held, conf.DEFAULT_COARSENING, reads)
    conf.check_coarse(document, held, conf.DEFAULT_COARSENING, {"q": [("dues", "region")]})
