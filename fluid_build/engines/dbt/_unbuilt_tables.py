# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which declared BigQuery table no model of a generated dbt project builds.

``fluid apply`` creates the table that ``binding.location.table`` names. The generated model is
named after the expose or the build, and dbt builds a table of that name. Where the two differ,
the rows are in the second table and the declared one stays as it is. That is only said, with no
advice: a model that takes the declared name replaces the rows of that table, needs its partitions
and its required columns in its own config, and can meet a table of that name in another dataset."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from fluid_build.util.contract import (
    build_models_expose,
    get_expose_id,
    get_expose_producer,
    get_exposes,
)

from ._model_sql import UNKNOWN
from ._relations import Relation, full_name
from ._table_writers import (
    _compared,
    _is_fallback,
    _models,
    _parts,
    _tables,
    also_written_by,
    readable,
    written_by_another,
)

_BQ = "bigquery"


def unbuilt_lines(
    files: Mapping[str, str],
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    output_dir: Optional[Path] = None,
) -> Dict[str, str]:
    """A sentence, by table, for each declared BigQuery table that ``build`` writes and no model
    builds. A table that something else may write is left out, and so is one whose name only the
    environment knows. The models that lie in ``output_dir`` already count."""
    from fluid_build.iac.providers.gcp import bigquery_table_name

    models = _models({**_models_on_disk(output_dir), **files}, _BQ)
    tables, usual = dict(_tables(contract)), _usual_place(contract, build)
    said: Dict[str, str] = {}
    for expose in get_exposes(contract) if models else []:
        name = bigquery_table_name(expose) if isinstance(expose, Mapping) else None
        expose_id = str(get_expose_id(expose)) if name else ""
        declared = tables.get(expose_id)
        if (
            declared is None
            or any(mark in str(name) for mark in "{$")
            or not build_models_expose(contract, build, expose_id)
            or written_by_another(contract, build, expose_id)
            or also_written_by(contract, build, expose_id, str(name))
            or get_expose_producer(expose)
            or any(
                UNKNOWN in (m.relation.database, m.relation.schema, m.relation.name) for m in models
            )
            # A table that a model reads is a source, whatever the contract says of who fills it.
            or any(_compared(t, declared, _BQ) is not False for m in models for t in m.sql.reads)
        ):
            continue
        found = {_is_the_table(model.relation, declared, _BQ, usual) for model in models}
        if True in found:
            continue
        place = full_name(declared)
        if None in found:
            said[place] = (
                f"exposes[{expose_id}] declares the BigQuery table {place}. It may be that no dbt "
                "model of this project builds it: only the environment names the project or dataset "
                "that dbt builds in."
            )
            continue
        by_name = {model.name: model for model in models}
        fills = by_name.get(expose_id) or by_name.get(str(build.get("id")))
        other = (
            f": the model {fills.name!r} fills {readable(_placed(fills.relation, usual))}"
            if fills and fills.kind not in ("view", "ephemeral", UNKNOWN)
            else ""
        )
        said[place] = (
            f"exposes[{expose_id}] declares the BigQuery table {place}, and no dbt model of this "
            f"project builds it{other}. The declared table stays as it is."
        )
    return said


def _models_on_disk(output_dir: Optional[Path]) -> Dict[str, str]:
    """The models that lie in the project already, and what its files say of them: one of them may
    build the table."""
    found: Dict[str, str] = {}
    if output_dir is None:
        return found
    for path in sorted((output_dir / "models").rglob("*")):
        if path.suffix not in (".sql", ".yml", ".yaml"):
            continue
        try:
            found[path.relative_to(output_dir).as_posix()] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return found


def _is_the_table(
    model: Relation, table: Relation, adapter: Optional[str], usual: Tuple[str, str]
) -> Optional[bool]:
    """:func:`_compared`, where the contract's usual place answers for the environment. ``None``
    when the environment could name the place of ``table`` against it."""
    as_written = _compared(model, table, adapter)
    if as_written is None and _compared(_placed(model, usual), table, adapter):
        return True
    return as_written


def _usual_place(contract: Mapping[str, Any], build: Mapping[str, Any]) -> Tuple[str, str]:
    """Where the contract puts what ``build`` writes, for a profile that leaves the database or the
    schema to the environment: the build's own ``resources``, else the place that the tables it
    writes agree on, else the one that all the contract's do."""
    execution = build.get("execution")
    runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
    named = runtime.get("resources") if isinstance(runtime, Mapping) else None
    named = named if isinstance(named, Mapping) else {}
    tables = list(_tables(contract))
    own = [table for each, table in tables if build_models_expose(contract, build, each)]
    places = [_parts(table)[:2] for table in own or [table for _each, table in tables]]
    usual = []
    for at, keys in enumerate((("database", "catalog", "project"), ("schema", "dataset"))):
        found = {place[at] for place in places}
        written = next((named[key] for key in keys if named.get(key)), None)
        one = written or (next(iter(found)) if len(found) == 1 else "")
        usual.append(one if isinstance(one, str) and "{" not in one and "$" not in one else "")
    return usual[0], usual[1]


def _placed(relation: Relation, usual: Tuple[str, str]) -> Relation:
    """``relation`` with the usual place where a generated profile leaves it to the environment."""
    place = [
        usual[at] if usual[at] and (not part or _is_fallback(part)) else written
        for at, (part, written) in enumerate(
            zip(_parts(relation), (relation.database, relation.schema), strict=False)
        )
    ]
    return Relation(place[0] or None, place[1] or None, relation.name)
