# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The FLUID SQL/1 conformance vectors whose tree lies in the subset a managed Flink job prints.

Shared by the unit tests (each prints, and prints what the evaluator means) and the live
job, which evaluates the same rows on Flink and compares (``test_flink_rules_live``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fluid_build import fluid_sql as fs
from fluid_build.fluid_sql import _nodes as n
from fluid_build.fluid_sql import _vectors as vectors
from fluid_build.streaming import flink_sql
from fluid_build.streaming.types import LogicalType, parse_type


@dataclass(frozen=True)
class SubsetVector:
    id: str
    text: str
    tree: n.Node
    sql: str
    #: The columns the tree reads, with their Flink types.
    columns: tuple[tuple[str, LogicalType], ...]
    #: ``(row, expected)`` for each evaluation case: the row's columns the tree reads, in
    #: their JSON form, and what the evaluator says.
    cases: tuple[tuple[dict[str, Any], bool], ...]


def _fields(model: fs.Model) -> list[tuple[str, LogicalType]]:
    """The model's columns that have a Flink type; the rest cannot be named by a subset text."""
    fields = []
    for name, column in model.columns.items():
        try:
            fields.append((name, parse_type({"type": column.declared})))
        except ValueError:
            continue
    return fields


def subset_vectors() -> list[SubsetVector]:
    """Every accepted predicate vector the printer prints, whatever the evaluator says."""
    document = vectors.load_vectors()
    models = vectors.build_models(document)
    found: list[SubsetVector] = []
    for vector in document["vectors"]:
        if vector["expect"]["verdict"] != "accepted":
            continue
        if vector.get("site", fs.PREDICATE) != fs.PREDICATE:
            continue
        model = models[vector["model"]]
        fields = _fields(model)
        tree = fs.parse(vector["text"])
        try:
            sql = flink_sql.print_predicate(tree, flink_sql.column_model(fields))
        except (flink_sql.Unsupported, fs.FluidSqlError):
            continue
        reads = {node.name for node in fs.walk(tree) if isinstance(node, n.Column)}
        columns = tuple((name, dtype) for name, dtype in fields if name in reads)
        cases = tuple(
            (
                {name: case["row"].get(name) for name, _ in columns},
                bool(case["result"]),
            )
            for case in vector["expect"].get("eval", [])
            if not case.get("links")
        )
        found.append(SubsetVector(vector["id"], vector["text"], tree, sql, columns, cases))
    return found
