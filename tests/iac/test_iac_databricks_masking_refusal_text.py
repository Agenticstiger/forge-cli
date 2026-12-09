# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Databricks refusal of unapplied ``policy.privacy.masking``, pinned word for word.

The question "which builds apply an expose's masking" is answered once, in
``iac/masking_gate.py``, and the Databricks emitter reads it from there. Moving the helpers
changes no message: the text, the kind and the remediation below are what the emitter wrote
before, and ``fluid validate`` reports the same refusal with its remediation appended.
"""

from __future__ import annotations

import copy

import pytest

from fluid_build.iac import IAC_PLUGINS, masking_gate
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers import databricks as dbx
from tests.iac.test_iac_databricks_masking_at_landing import _build, _contract

pytestmark = [pytest.mark.unit, pytest.mark.databricks]

_PREFIX = (
    "exposes[0] (orders) declares policy.privacy.masking, which only forge-cli's DuckDB "
    "acquisition runner applies, at landing, before the rows leave the machine. "
)
_SUFFIX = " Applied anyway, the table would hold the values the contract promises to mask."
_REMEDY = (
    "Write this expose with a DuckDB acquisition build (pattern: acquisition, engine: "
    "duckdb), which masks the columns before it loads the table. Or remove "
    "policy.privacy.masking and enforce access with policy.authz.columnRestrictions, which "
    "become Unity Catalog column masks."
)


@pytest.fixture(autouse=True)
def _warehouse(monkeypatch):
    monkeypatch.setenv(dbx.WAREHOUSE_ENV, "wh-0123456789abcdef")


def _refusal(contract) -> UnsupportedBindingError:
    with pytest.raises(UnsupportedBindingError) as caught:
        IAC_PLUGINS["databricks"].emit(copy.deepcopy(contract))
    return caught.value


def test_the_refusal_without_a_writer_is_unchanged():
    refusal = _refusal(_contract())
    expected = _PREFIX + "No build writes it, so nothing would apply the mask." + _SUFFIX
    assert str(refusal) == expected
    assert refusal.kind == "databricks-governance-unmapped"
    assert list(refusal.remediation) == [_REMEDY]
    assert dbx.validate_databricks_binding(copy.deepcopy(_contract()))[0] == [
        f"{expected} {_REMEDY}"
    ]


def test_the_refusal_naming_a_dbt_writer_is_unchanged():
    refusal = _refusal(_contract(_build("models", engine="dbt", pattern="embedded-logic")))
    assert str(refusal) == (
        _PREFIX
        + "Build 'models' (engine 'dbt', pattern 'embedded-logic') writes it and applies no "
        "mask." + _SUFFIX
    )
    assert refusal.kind == "databricks-governance-unmapped"


def test_two_writers_are_named_in_one_sentence():
    refusal = _refusal(
        _contract(
            _build("a", engine="dbt", pattern="embedded-logic"),
            _build("b", engine="spark", pattern=None),
        )
    )
    assert (
        "Build 'a' (engine 'dbt', pattern 'embedded-logic'), build 'b' (engine 'spark') write "
        "it and applies no mask."
    ) in str(refusal)


def test_the_helpers_are_the_shared_ones_and_databricks_keeps_its_names():
    assert dbx.masking_unapplied_reason is masking_gate.masking_unapplied_reason
    assert dbx._describe_writer is masking_gate.describe_writer
    assert masking_gate.masking_unapplied_reason({"exposeId": "x"}, []) == (
        "no build writes it, so nothing would apply the mask."
    )
    assert masking_gate.describe_writer({"id": "m", "engine": "dbt", "pattern": "p"}) == (
        "build 'm' (engine 'dbt', pattern 'p')"
    )
    assert masking_gate.describe_writer({"id": "m"}) == "build 'm' (no engine)"
