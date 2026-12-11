# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A key of a mapping that came from a contract is text, not an OpenTofu expression.

The JSON syntax of OpenTofu reads a property name as a string expression, so a template in a key
(a function call or a ``for`` directive) is evaluated by ``tofu plan`` on the machine that runs
it. The module writer escaped every string value and left the keys as they were; it now escapes
both, and a normal key is written byte for byte as before.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.module import _escape_tofu_literals, build_module, render_tofu_json

pytestmark = pytest.mark.unit

_TOFU = shutil.which("tofu")
READ = '${file("/etc/hostname")}'
LOOP = "%{ for x in [1] }a%{ endfor }"


class TestTheWriter:
    def test_a_template_in_a_key_is_escaped_like_one_in_a_value(self) -> None:
        escaped = _escape_tofu_literals({READ: READ, LOOP: LOOP})
        doubled = LOOP.replace("%{", "%%{")
        assert escaped == {"$$" + READ[1:]: "$$" + READ[1:], doubled: doubled}

    def test_a_normal_key_and_a_nested_one_are_written_as_they_were(self) -> None:
        document = {"resource": {"aws_glue_catalog_table": {"orders_tbl": {"tags": {"team": "x"}}}}}
        assert _escape_tofu_literals(document) == document
        assert render_tofu_json(document) == json.dumps(document, indent=2, sort_keys=True) + "\n"

    def test_a_key_that_is_not_a_string_is_left_alone(self) -> None:
        assert _escape_tofu_literals({1: "a", None: "b"}) == {1: "a", None: "b"}

    def test_a_key_nested_in_a_list_of_mappings_is_escaped(self) -> None:
        assert _escape_tofu_literals([{READ: 1}]) == [{"$$" + READ[1:]: 1}]


def _base(exposes: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "demo.p",
        "name": "P",
        "domain": "demo",
        "metadata": {"layer": "Bronze", "owner": {"team": "t"}},
        "labels": {READ: "v", LOOP: "v"},
        "exposes": exposes,
    }


_SCHEMA = {"schema": [{"name": "a", "type": "string"}]}


def _table(binding: Dict[str, Any]) -> Dict[str, Any]:
    return _base(
        [
            {
                "exposeId": "e",
                "kind": "table",
                "binding": binding,
                "labels": {READ: "v", LOOP: "v"},
                "contract": _SCHEMA,
            }
        ]
    )


_CONTRACTS = {
    "aws": _table(
        {
            "platform": "aws",
            "format": "parquet",
            "location": {"bucket": "b", "path": "p/", "region": "eu-west-1"},
        }
    ),
    "gcp": _table(
        {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": {"project": "pr", "dataset": "d", "table": "t", "region": "EU"},
        }
    ),
    "snowflake": _table(
        {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "D", "schema": "S", "table": "T"},
        }
    ),
}


@pytest.mark.parametrize("cloud", sorted(_CONTRACTS))
def test_no_emitter_writes_a_contract_label_key_as_an_expression(cloud: str) -> None:
    """A guard, not the fix: the emitters sanitise a label key before it is written, so this
    passes on the base tree too. Whatever an emitter does with a contract's label keys (writes,
    sanitises or refuses them), none may reach main.tf.json as an unescaped template. The writer
    tests above are the rows that fail without the escape."""
    try:
        text = build_module(get_iac_plugin(cloud), _CONTRACTS[cloud])
    except Exception:  # noqa: BLE001 - a refusal is as safe as an escape
        return
    # An escaped template (`$${`, `%%{`) is text; an unescaped one is evaluated.
    assert not re.search(r"(?<!\$)\$\{file\(", text)
    assert not re.search(r"(?<!%)%\{ for", text)


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
def test_tofu_reads_an_escaped_key_as_text_and_evaluates_an_unescaped_one(tmp_path: Path) -> None:
    """The proof the escape is needed and enough: with no provider, ``tofu plan`` evaluates the
    key as written (and fails on the file it names), and prints the escaped one as text."""
    missing = '${file("/nonexistent/forge-key")}'
    unescaped = tmp_path / "unescaped"
    unescaped.mkdir()
    (unescaped / "main.tf.json").write_text(
        json.dumps({"output": {"x": {"value": {missing: "v"}}}})
    )
    evaluated = subprocess.run(
        [_TOFU, "plan", "-no-color", "-input=false"], cwd=unescaped, capture_output=True, text=True
    )
    assert evaluated.returncode != 0 and "/nonexistent/forge-key" in evaluated.stderr

    escaped = tmp_path / "escaped"
    escaped.mkdir()
    (escaped / "main.tf.json").write_text(
        render_tofu_json({"output": {"x": {"value": {missing: "v"}}}})
    )
    literal = subprocess.run(
        [_TOFU, "plan", "-no-color", "-input=false"], cwd=escaped, capture_output=True, text=True
    )
    assert literal.returncode == 0, literal.stderr
    assert "/nonexistent/forge-key" in literal.stdout
