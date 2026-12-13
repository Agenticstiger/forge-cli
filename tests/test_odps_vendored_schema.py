# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The vendored ODPS v4.1 schema is the upstream file, byte for byte.

``opds-schema-v4.1.0.json`` is a copy of ``source/schema/odps.json`` from
github.com/Open-Data-Product-Initiative/v4.1 at commit
79ac90cff7d982fafe2090603e95042828f0d205 (2026-10-22, "Align ODPS 4.1 schema
representations"). A hand edit, or a copy of another revision, changes the hash
and fails here; re-vendor the file and update the hash and the provenance in
``validator.py`` together.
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
