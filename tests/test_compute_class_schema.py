# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``computeClass`` is a documented property of a build's ``runtime.resources`` in the 0.7.7
schema: a class name, nothing else."""

from __future__ import annotations

import json
from importlib import resources as importlib_resources
from typing import Any, Dict

import jsonschema
import pytest

pytestmark = pytest.mark.unit


def _validator() -> jsonschema.Draft202012Validator:
    text = (
        importlib_resources.files("fluid_build.schemas")
        .joinpath("fluid-schema-0.7.7.json")
        .read_text(encoding="utf-8")
    )
    schema: Dict[str, Any] = json.loads(text)
    return jsonschema.Draft202012Validator({"$ref": "#/$defs/runtime", "$defs": schema["$defs"]})


def _runtime(**resources: Any) -> Dict[str, Any]:
    return {"platform": "snowflake", "resources": resources}


@pytest.mark.parametrize("name", ["transform-small", "serve_bi", "A", "a" * 63])
def test_a_class_name_is_accepted(name: str) -> None:
    assert list(_validator().iter_errors(_runtime(computeClass=name))) == []


@pytest.mark.parametrize(
    "value", ["", "1x", "has space", "a" * 64, "x;y", "small\n", 3, ["a"], None]
)
def test_anything_else_is_refused(value: Any) -> None:
    assert list(_validator().iter_errors(_runtime(computeClass=value)))


def test_a_build_with_no_class_and_the_older_resources_still_validates() -> None:
    runtime = _runtime(cpu="2", memory="4Gi", warehouse="LOANS_WH")
    assert list(_validator().iter_errors(runtime)) == []
