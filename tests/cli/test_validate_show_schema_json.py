# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate --show-schema --format json`` prints the schema as JSON.

It printed a text header, then the schema through the word-wrapping console, which put a real
newline inside a string and masked a schema key such as ``password`` as if it were a value.
It now writes ``json.dumps`` of the schema straight to standard output, with no credential masker
over it (the schema is package data, and its strings name credential words). The schema comes
first, then the validation result, each one JSON document.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, List

import pytest

from fluid_build.cli import main

pytestmark = pytest.mark.unit

CONTRACT = """
fluidVersion: "0.7.7"
kind: DataProduct
id: loans
name: loans
metadata: {owner: {team: circulation}}
exposes:
  - exposeId: loans
    kind: table
    binding: {platform: local, format: parquet, location: {path: ./loans}}
    contract: {schema: [{name: id, type: string}]}
"""


def _documents(text: str) -> List[Any]:
    """Every JSON document in ``text``, one after the other."""
    decoder = json.JSONDecoder()
    found, at = [], 0
    while at < len(text):
        if text[at].isspace():
            at += 1
            continue
        document, at = decoder.raw_decode(text, at)
        found.append(document)
    return found


def _keys(node: Any) -> set:
    if isinstance(node, dict):
        return set(node) | {k for v in node.values() for k in _keys(v)}
    if isinstance(node, list):
        return {k for v in node for k in _keys(v)}
    return set()


def _validate(tmp_path: Path, capsys, *flags: str) -> str:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(CONTRACT, encoding="utf-8")
    assert main(["validate", str(path), "--offline", "--show-schema", *flags]) == 0
    return capsys.readouterr().out


def test_the_json_schema_has_no_header_and_parses(tmp_path, capsys):
    out = _validate(tmp_path, capsys, "--format", "json")
    assert out.startswith("{"), out[:80]
    schema, result = _documents(out)
    assert schema["$schema"].startswith("https://json-schema.org/")
    assert result["valid"] is True


def test_the_json_schema_keeps_the_key_password(tmp_path, capsys):
    out = _validate(tmp_path, capsys, "--format", "json")
    schema, _result = _documents(out)
    assert "password" in _keys(schema)
    assert '"password":' in out


def _patterns(node: Any) -> List[str]:
    if isinstance(node, dict):
        own = [node["pattern"]] if isinstance(node.get("pattern"), str) else []
        return own + [p for v in node.values() for p in _patterns(v)]
    if isinstance(node, list):
        return [p for v in node for p in _patterns(v)]
    return []


def test_the_json_schema_is_the_bundled_schema_unchanged(tmp_path, capsys):
    """The schema is package data, so no string of it is rewritten by the credential masker."""
    bundled = Path(__file__).resolve().parents[2] / "fluid_build" / "schemas"
    expected = json.loads((bundled / "fluid-schema-0.7.7.json").read_text(encoding="utf-8"))
    schema, _result = _documents(_validate(tmp_path, capsys, "--format", "json"))
    assert schema == expected
    assert "***REDACTED***" not in json.dumps(schema)
    patterns = _patterns(schema)
    assert patterns
    for pattern in patterns:
        re.compile(pattern)


def test_the_text_view_prints_the_schema_title_and_description_unchanged(tmp_path, capsys):
    bundled = Path(__file__).resolve().parents[2] / "fluid_build" / "schemas"
    expected = json.loads((bundled / "fluid-schema-0.7.7.json").read_text(encoding="utf-8"))
    out = " ".join(_validate(tmp_path, capsys, "--format", "text").split())
    assert "***REDACTED***" not in out and "<redacted>" not in out
    assert " ".join(f"Title: {expected['title']}".split()) in out
    assert " ".join(f"Description: {expected['description']}".split()) in out


def test_the_text_mode_is_as_it_was(tmp_path, capsys):
    out = _validate(tmp_path, capsys, "--format", "text")
    assert "Schema Information for v0.7.7:" in out
    assert "Schema URL:" in out
    assert not out.startswith("{")
