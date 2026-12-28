# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The vendored ODPS v4.1 and v4.2 schemas are the upstream files, byte for byte.

``opds-schema-v4.1.0.json`` is a copy of ``source/schema/odps.json`` from
github.com/Open-Data-Product-Initiative/v4.1 at commit
79ac90cff7d982fafe2090603e95042828f0d205 (2026-10-22, "Align ODPS 4.1 schema
representations"). A hand edit, or a copy of another revision, changes the hash
and fails here; re-vendor the file and update the hash and the provenance in
``validator.py`` together.

``opds-schema-v4.2.0.json`` is the file the specification publishes at
https://opendataproducts.org/v4.2/schema/odps.json, fetched on 2026-12-18.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import fluid_build

pytestmark = pytest.mark.unit

_SCHEMA = Path(fluid_build.__file__).parent / "providers" / "opds" / "opds-schema-v4.1.0.json"
_UPSTREAM_SHA256 = (
    "7f6a1cb0ad1e22fb24d8cdab94d0aa11113206f76981e016d907ab0bdd00a66e"  # pragma: allowlist secret
)
_UPSTREAM_COMMIT = "79ac90cff7d982fafe2090603e95042828f0d205"  # pragma: allowlist secret


def test_vendored_schema_is_the_upstream_file() -> None:
    assert hashlib.sha256(_SCHEMA.read_bytes()).hexdigest() == _UPSTREAM_SHA256


def test_vendored_schema_has_the_shapes_the_exporter_writes() -> None:
    schema = json.loads(_SCHEMA.read_text(encoding="utf-8"))
    defs = schema["$defs"]
    assert defs["DataAccess"]["additionalProperties"] == {"$ref": "#/$defs/DataAccessItem"}
    assert defs["DataQuality"]["properties"]["declarative"]["type"] == "object"
    assert defs["Sla"]["properties"]["declarative"]["type"] == "object"
    assert "patternProperties" in defs["DataHolder"]


def test_provenance_names_the_upstream_commit() -> None:
    from fluid_build.providers.opds import validator

    assert _UPSTREAM_COMMIT in (validator.__doc__ or "")
    assert _UPSTREAM_SHA256 in (validator.__doc__ or "")


_SCHEMA_4_2 = Path(fluid_build.__file__).parent / "providers" / "opds" / "opds-schema-v4.2.0.json"
_UPSTREAM_4_2_URL = "https://opendataproducts.org/v4.2/schema/odps.json"
_UPSTREAM_4_2_SHA256 = (
    "c34b7f0f6083384c1fd461649b31b7330504cbce97915f5bb820a5ebe37aee19"  # pragma: allowlist secret
)


def test_vendored_4_2_schema_is_the_upstream_file() -> None:
    assert hashlib.sha256(_SCHEMA_4_2.read_bytes()).hexdigest() == _UPSTREAM_4_2_SHA256


def test_vendored_4_2_schema_has_the_shapes_the_exporter_writes() -> None:
    defs = json.loads(_SCHEMA_4_2.read_text(encoding="utf-8"))["$defs"]
    assert defs["DataAccess"]["required"] == ["default"]
    assert defs["DataAccessItem"]["required"] == ["outputPortType"]
    assert defs["ContractProfileCollection"]["required"] == ["default"]
    assert {"JSONL", "Parquet"} <= set(defs["DataAccessItem"]["properties"]["format"]["enum"])
    assert defs["DataAccessItem"]["properties"]["compression"]["enum"] == ["none", "gzip", "zstd"]
    assert defs["Contract"]["properties"]["type"]["enum"] == ["ODCS", "DCS"]


def test_provenance_names_the_4_2_url_and_hash() -> None:
    from fluid_build.providers.opds import validator

    assert _UPSTREAM_4_2_URL in (validator.__doc__ or "")
    assert _UPSTREAM_4_2_SHA256 in (validator.__doc__ or "")


def test_the_exporter_writes_the_url_the_specification_publishes_each_schema_at() -> None:
    from fluid_build.providers.opds.opds import ODPS_4_1_SCHEMA_URL
    from fluid_build.providers.opds.versions import schema_url

    assert schema_url("4.1") == ODPS_4_1_SCHEMA_URL
    assert schema_url("4.2") == _UPSTREAM_4_2_URL


_SCHEMA_4_3_DRAFT = (
    Path(fluid_build.__file__).parent / "providers" / "opds" / "opds-schema-v4.3-draft.json"
)
_UPSTREAM_4_3_COMMIT = "c5bb79f07658ec7f7a3cb13f3e27dd26df3e6de8"  # pragma: allowlist secret
_UPSTREAM_4_3_SHA256 = (
    "ce3cf8c0a13c847c23f5c1d128eef64606d6a0e2d5fca5d6d0ccc5236744f4f3"  # pragma: allowlist secret
)


def test_vendored_4_3_draft_schema_is_the_upstream_file() -> None:
    assert hashlib.sha256(_SCHEMA_4_3_DRAFT.read_bytes()).hexdigest() == _UPSTREAM_4_3_SHA256


def test_provenance_names_the_draft_commit_and_says_it_is_not_released() -> None:
    from fluid_build.providers.opds import validator

    doc = validator.__doc__ or ""
    assert _UPSTREAM_4_3_COMMIT in doc
    assert _UPSTREAM_4_3_SHA256 in doc
    assert "not released" in doc
