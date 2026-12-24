# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every bundled contract schema accepts its own root examples, from 0.7.7 on."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "fluid_build" / "schemas"

#: Released schemas whose example declares a ``fluidVersion`` they refuse. They are
#: published as they are, so their files stay. No later version belongs here.
PUBLISHED_AS_THEY_ARE = ("0.7.1", "0.7.2", "0.7.3", "0.7.4", "0.7.5", "0.7.6")

SCHEMAS = sorted(
    path
    for path in SCHEMA_DIR.glob("fluid-schema-*.json")
    if path.stem.rsplit("-", 1)[-1] not in PUBLISHED_AS_THEY_ARE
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
