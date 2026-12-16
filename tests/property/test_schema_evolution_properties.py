# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Hypothesis properties on the schema-evolution decision engine.

Invariants checked across a randomized space of (baseline, current, policy):

  - same baseline == current: no fail, no decisions
  - strict policy: any change → must_fail True (STRING and VARCHAR are one type)
  - evolve_all: never fails on add/remove (always include / drop / cast)
  - column-order independence: shuffling baseline or current preserves decisions
  - stricter override always overrides default unless default is already stricter
"""

from __future__ import annotations

import random
from itertools import product
from typing import Dict

from hypothesis import example, given, settings
from hypothesis import strategies as st

from fluid_build.api.schema import EvolutionAction, SchemaColumn, SchemaPolicy
from fluid_build.build_runners._schema_evolution import resolve

#: The type names a column is drawn with.
_TYPES = ("int", "bigint", "smallint", "string", "varchar", "double", "boolean")

#: The names in ``_TYPES`` that are one type under another name. STRING and VARCHAR are one
#: DuckDB type, so the engine reads a change between them as no change (``_VARCHAR_NAMES`` in
#: ``fluid_build/build_runners/_schema_evolution.py``). The test of every pair of ``_TYPES``
#: below fails when the engine reads another pair as one type and this table does not say so.
_ONE_TYPE: Dict[str, str] = {"string": "varchar"}


def _same_type(old: str, new: str) -> bool:
    """Whether a column whose type goes from ``old`` to ``new`` keeps its type."""
    old, new = old.lower(), new.lower()
    return _ONE_TYPE.get(old, old) == _ONE_TYPE.get(new, new)


_col_name = st.text(
    alphabet=st.characters(whitelist_categories=("L",)),
    min_size=1,
    max_size=15,
).map(str.lower)
_col_type = st.sampled_from(_TYPES)
_column = st.builds(SchemaColumn, name=_col_name, type=_col_type, nullable=st.booleans())
_columns = st.lists(_column, min_size=0, max_size=8, unique_by=lambda c: c.name)


@given(cols=_columns)
@settings(max_examples=80)
def test_no_change_yields_no_decisions(cols):
    """If baseline == current, no decisions, never fail."""
    plan = resolve(cols, cols, SchemaPolicy.STRICT)
    assert not plan.has_failure
    assert plan.decisions == []


@given(baseline=_columns, current=_columns)
@example(
    baseline=[SchemaColumn(name="title", type="string")],
    current=[SchemaColumn(name="title", type="varchar")],
)
@settings(max_examples=80)
def test_strict_fails_on_any_change(baseline, current):
    """Strict: any difference → must fail."""
    plan = resolve(baseline, current, SchemaPolicy.STRICT)
    differs = {c.name for c in current} != {c.name for c in baseline} or any(
        not _same_type(b.type, c.type) for b in baseline for c in current if b.name == c.name
    )
    assert plan.has_failure == differs


def test_strict_judges_every_pair_of_drawn_types_as_the_property_does():
    """Strict fails on a change between two of ``_TYPES`` exactly when they are not one type.

    The property above meets a given pair only in the draws that hold it, so a pair the engine
    and ``_same_type`` judge apart fails it in a few runs only. Here every pair runs every time.
    """
    disagree = [
        (old, new)
        for old, new in product(_TYPES, repeat=2)
        if resolve(
            [SchemaColumn("pages", old)], [SchemaColumn("pages", new)], SchemaPolicy.STRICT
        ).has_failure
        == _same_type(old, new)
    ]
    assert disagree == []


@given(cols_only_added=st.lists(_column, min_size=1, max_size=3, unique_by=lambda c: c.name))
@settings(max_examples=50)
def test_evolve_all_never_fails_on_add(cols_only_added):
    """Adding columns is always safe under evolve_all."""
    plan = resolve([], cols_only_added, SchemaPolicy.EVOLVE_ALL)
    assert not plan.has_failure
    for d in plan.decisions:
        assert d.action in (EvolutionAction.INCLUDE, EvolutionAction.OK)


@given(baseline=_columns, current=_columns)
@settings(max_examples=80)
def test_column_order_invariance(baseline, current):
    """Shuffling either side must produce the same set of decisions."""
    plan_a = resolve(baseline, current, SchemaPolicy.EVOLVE_SAFE)
    shuffled_baseline = list(baseline)
    shuffled_current = list(current)
    random.Random(42).shuffle(shuffled_baseline)
    random.Random(42).shuffle(shuffled_current)
    plan_b = resolve(shuffled_baseline, shuffled_current, SchemaPolicy.EVOLVE_SAFE)
    set_a = {(d.column, d.event, d.action) for d in plan_a.decisions}
    set_b = {(d.column, d.event, d.action) for d in plan_b.decisions}
    assert set_a == set_b


@given(
    base=_column,
)
@settings(max_examples=50)
def test_override_fail_overrides_default_include(base):
    """When baseline is empty and current has a column (added event),
    evolve_all default = INCLUDE; overriding onAddedColumn=fail should win.
    """
    plan = resolve([], [base], SchemaPolicy.EVOLVE_ALL, overrides={"onAddedColumn": "fail"})
    assert plan.has_failure
