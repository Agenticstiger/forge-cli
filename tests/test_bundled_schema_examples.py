# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every bundled contract schema accepts its own root examples."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

SCHEMAS = sorted(
    (Path(__file__).resolve().parent.parent / "fluid_build" / "schemas").glob("fluid-schema-*.json")
)


@pytest.mark.parametrize("path", SCHEMAS, ids=lambda p: p.stem.rsplit("-", 1)[-1])
class TestBundledSchemaExamples:
    def test_every_root_example_passes_the_schema(self, path: Path) -> None:
        schema = json.loads(path.read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema)
        problems = [
            f"examples[{index}] {list(error.absolute_path)}: {error.message[:120]}"
            for index, example in enumerate(schema.get("examples", []))
            for error in validator.iter_errors(example)
        ]
        assert not problems, "\n".join(problems[:10])
