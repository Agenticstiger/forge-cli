# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The readers every consumer of a declared rule shares are one set of functions."""

from __future__ import annotations

import sys
from fractions import Fraction

from fluid_build.providers import quality_engine
from fluid_build.util import quality_rule_readers as readers


def test_the_quality_engine_reads_a_rule_through_the_shared_functions():
    for name in ("parse_range", "parse_range_exact", "extract_valid_values", "column_constraint"):
        assert getattr(quality_engine, name) is getattr(readers, name)


def test_a_range_reads_as_exact_numbers():
    assert readers.parse_range_exact("between 0 and 0.1") == [
        (">=", Fraction(0)),
        ("<=", Fraction(1, 10)),
    ]
    assert readers.parse_range_exact("> 1 and nonsense") == []


def test_a_value_list_comes_from_the_rule_then_the_columns_enum():
    schema = [{"name": "kind", "validationRules": [{"type": "enum", "constraint": "a | b"}]}]
    assert readers.extract_valid_values({"selector": "kind"}, schema) == ["a", "b"]
    assert readers.extract_valid_values({"selector": "kind", "validValues": ["x"]}, schema) == ["x"]


def test_the_module_pulls_in_no_provider_or_build_runner():
    """It is a leaf: ``fluid validate``'s import chain may reach it (``[tool.importlinter]``)."""
    import subprocess

    code = (
        "import sys; import fluid_build.util.quality_rule_readers; "
        "bad = [m for m in sys.modules if m.startswith(('fluid_build.providers', "
        "'fluid_build.build_runners', 'fluid_build.cli'))]; print(bad)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"
