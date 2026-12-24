# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An upstream contract does not choose which credential of this environment dbt reads."""

from __future__ import annotations

import json
from typing import Any, Dict

import pytest
import yaml

from fluid_build.engines.dbt.sources import UpstreamCredentialError, generate_sources

pytestmark = [pytest.mark.unit]

_CONSUMER: Dict[str, Any] = {
    "id": "library.reports",
    "builds": [{"id": "b", "engine": "dbt", "execution": {"runtime": {"platform": "snowflake"}}}],
    "consumes": [{"productId": "library.loans", "exposeId": "loans"}],
}


def _sources(folder: Any, location: Dict[str, Any]) -> str:
    upstream = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "exposes": [
            {"exposeId": "loans", "binding": {"platform": "snowflake", "location": location}}
        ],
    }
    (folder / "up").mkdir()
    (folder / "up" / "contract.fluid.yaml").write_text(json.dumps(upstream), encoding="utf-8")
    return generate_sources(_CONSUMER, workspace_root=folder) or ""


_PLAIN = {"database": "LIBRARY", "schema": "RAW", "table": "LOANS"}


@pytest.mark.parametrize(
    "written",
    [
        "{{ env.SNOWFLAKE_PASSWORD }}",
        "${FLUID_ENCRYPTION_KEY}",
        "$TEAM_KEY",
        "raw_{{ env_var('API_TOKEN', 'x') }}",
    ],
)
@pytest.mark.parametrize(
    "key,field",
    [("database", "database"), ("schema", "schema"), ("dataset", "schema"), ("table", "table")],
)
def test_a_credential_in_a_location_is_refused(tmp_path, monkeypatch, key, field, written):
    location = {k: v for k, v in _PLAIN.items() if not (key == "dataset" and k == "schema")}
    for name in ("SNOWFLAKE_PASSWORD", "FLUID_ENCRYPTION_KEY", "TEAM_KEY", "API_TOKEN"):
        monkeypatch.setenv(name, "a-value-to-keep")
    with pytest.raises(UpstreamCredentialError) as refused:
        _sources(tmp_path, {**location, key: written})
    extras = refused.value.extras
    assert (extras["product"], extras["expose"], extras["field"]) == (
        "library.loans",
        "loans",
        field,
    )
    assert extras["variable"] in written and "library.loans" in refused.value.what
    assert "a-value-to-keep" not in str(refused.value)


def test_other_variables_and_plain_names_pass(tmp_path):
    text = _sources(
        tmp_path, {"database": "{{ env.LIBRARY_DB }}", "schema": "${STAGE}", "table": "LOANS"}
    )
    (source,) = yaml.safe_load(text)["sources"]
    assert source["database"] == "{{ env_var('LIBRARY_DB') }}"
    assert source["schema"] == "{{ env_var('STAGE') }}"
