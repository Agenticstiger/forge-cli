# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a refusal of SQL outside FLUID SQL/1 tells its reader (RFC-data-rules.md §2).

The text outside the subset can go in ``contract.quality[]``, and only FLUID SQL/1 is read by
the simulator: both halves of the closing sentence are part of the message.
"""

from __future__ import annotations

import pytest

from fluid_build import fluid_sql as fs

pytestmark = pytest.mark.unit

WORDING = (
    "; SQL outside FLUID SQL/1 can go in contract.quality[]; the simulator reads FLUID SQL/1 only"
)


def _model() -> fs.Model:
    model = fs.Model("e")
    for name, declared in {"label": "string", "ts": "timestamp"}.items():
        model.columns[name] = fs.Column(name, declared, fs.column_type(declared))
    return model


@pytest.mark.parametrize(
    "text",
    [
        "LOWER(label) = 'a'",
        "label IN (ts)",
        "CAST(ts AS DATE) IS NULL",
        "DATE_TRUNC('day', ts) IS NULL",
        "label =",
    ],
)
def test_every_outside_refusal_says_where_the_rule_can_go_and_who_reads_it(text: str) -> None:
    with pytest.raises(fs.FluidSqlError) as caught:
        fs.check(fs.parse(text), _model(), fs.PREDICATE)
    assert caught.value.detail.endswith(WORDING), caught.value.detail


def test_the_lint_fix_for_a_refused_text_says_the_same() -> None:
    from fluid_build.data_rules._lint import _GRAMMAR_FIX

    assert "belongs" not in _GRAMMAR_FIX
    assert "contract.quality[]" in _GRAMMAR_FIX
    assert "the simulator reads FLUID SQL/1 only" in _GRAMMAR_FIX
