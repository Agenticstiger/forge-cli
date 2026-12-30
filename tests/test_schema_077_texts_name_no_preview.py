# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The texts inside the 0.7.7 schema hold before and after 0.7.7 becomes the default version.

The file stays as it is on that day: only one line of ``_schema_versions`` changes. A text that
calls 0.7.7 a preview would then be wrong, in an editor and on every page made from the schema.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator, Tuple

import pytest

import fluid_build

SCHEMAS = Path(fluid_build.__file__).parent / "schemas"


def _texts(node: Any, where: str = "") -> Iterator[Tuple[str, str]]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("title", "description", "$comment") and isinstance(value, str):
                yield f"{where}/{key}", value
            else:
                yield from _texts(value, f"{where}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _texts(value, f"{where}/{index}")


@pytest.mark.parametrize("name", ["fluid-schema-0.7.7.json", "fluid-authoring-schema-0.7.7.json"])
def test_no_text_calls_the_version_a_preview(name: str) -> None:
    schema = json.loads((SCHEMAS / name).read_text(encoding="utf-8"))
    texts = dict(_texts(schema))
    assert len(texts) > 500
    assert [where for where, text in texts.items() if "preview" in text.lower()] == []
