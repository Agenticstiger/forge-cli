# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The relation each model of a generated dbt project builds, read from the project's files.

Each adapter has rules of its own for the alias and the schema a model gets (``schema_yml.py``,
``project_yml.py``), and the author of a model has the last word. They all end in the files, so
the answer is read there, as dbt reads it: the model's own ``config(alias=...)``, then its entry in a
``schema.yml`` (the newest version's), then its entry in ``dbt_project.yml``, then its file name; and
the schema and the database of the profile's target where the model has none of its own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any, Container, Dict, Iterator, List, Mapping, Optional, Tuple

import yaml

_ALIAS = re.compile(r"\{\{\s*config\((?:[^{}]*,)?\s*alias\s*=\s*(['\"])([^'\"{}]+)\1")
_JINJA = ("{{", "{%")


@dataclass(frozen=True)
class Relation:
    """What one model builds. ``None`` is a part that nothing names; a part with a placeholder
    (``{{ env_var(...) }}``) is kept as written, and only dbt can fill it in."""

    database: Optional[str]
    schema: Optional[str]
    name: Optional[str]


def relations_of(files: Mapping[str, str]) -> Dict[str, Relation]:
    """The relation of each model among ``files`` (text by path below the project), by the
    model's name."""
    entries = _schema_entries(files)
    project = _parsed(files.get("dbt_project.yml"))
    database, schema = _target(_parsed(files.get("profiles.yml")))
    found = {}
    for path, text in sorted(files.items()):
        if not (path.startswith("models/") and path.endswith(".sql")):
            continue
        model = PurePosixPath(path).stem
        name, config = _entry(entries.get(model, {}), model)
        config = {**_project_config(project, path), **config}
        own = _ALIAS.search(text)
        found[model] = Relation(
            database=_text(config.get("database") or config.get("catalog") or database),
            schema=_text(config.get("schema") or config.get("dataset") or schema),
            name=_text(own[2] if own else config.get("alias") or name),
        )
    return found


def same_relation(one: Relation, other: Relation, adapter: Optional[str]) -> Optional[bool]:
    """Whether two relations are one table, as ``adapter`` compares names: without regard to case,
    except on BigQuery. A part that one side does not name counts as equal. ``None`` when no part
    differs and one of them only dbt can fill in."""
    unknown = False
    for left, right in (
        (one.database, other.database),
        (one.schema, other.schema),
        (one.name, other.name),
    ):
        if left is None or right is None:
            continue
        if _is_open(left) or _is_open(right):
            unknown = True
        elif left != right and (adapter == "bigquery" or left.lower() != right.lower()):
            return False
    return None if unknown else True


def _entry(entry: Mapping[str, Any], stem: str) -> Tuple[str, Dict[str, Any]]:
    """The default name and the config of a model's ``schema.yml`` entry."""
    config = dict(entry.get("config") or {})
    versions = [v for v in entry.get("versions") or [] if isinstance(v, Mapping)]
    if not versions:
        return stem, config
    newest = versions[-1]
    config.pop("alias", None)  # a version has its own
    config.update(newest.get("config") or {})
    return f"{stem}_v{str(newest.get('v')).replace('.', '_')}", config


def _schema_entries(files: Mapping[str, str]) -> Dict[str, Mapping[str, Any]]:
    return {
        str(model.get("name")): model
        for path, text in files.items()
        if path.startswith("models/") and path.endswith((".yml", ".yaml"))
        for model in _parsed(text).get("models") or []
        if isinstance(model, Mapping)
    }


def _project_config(project: Mapping[str, Any], path: str) -> Dict[str, Any]:
    """The ``+`` settings of ``dbt_project.yml`` that reach the model at ``path``: those of each
    folder on the way to it and its own, the nearest last."""
    node: Any = (project.get("models") or {}).get(project.get("name"))
    config: Dict[str, Any] = {}
    steps = [*PurePosixPath(path).with_suffix("").parts[1:], None]
    for step in steps:
        if not isinstance(node, Mapping):
            break
        config.update({key[1:]: value for key, value in node.items() if str(key).startswith("+")})
        node = node.get(step)
    return config


def _target(profiles: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    for output in _outputs(profiles):
        return (
            next(
                (output[k] for k in ("database", "catalog", "project", "dbname") if output.get(k)),
                None,
            ),
            output.get("schema") or output.get("dataset"),
        )
    return None, None


def _outputs(profiles: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    for profile in profiles.values():
        outputs = profile.get("outputs") if isinstance(profile, Mapping) else None
        if isinstance(outputs, Mapping):
            first = outputs.get(profile.get("target"))
            if isinstance(first, Mapping):
                yield first


def _parsed(text: Optional[str]) -> Mapping[str, Any]:
    """The YAML document, or nothing where it is none (a file of the author's own)."""
    try:
        document = yaml.safe_load(text or "")
    except yaml.YAMLError:
        return {}
    return document if isinstance(document, Mapping) else {}


def _text(value: Any) -> Optional[str]:
    return None if value is None or value == "" else str(value)


def _is_open(part: str) -> bool:
    return any(mark in part for mark in _JINJA)


# ── A model never builds the table it is made from ─────────────────────────


def models_of_their_own_source(
    files: Mapping[str, str],
    summary: Mapping[str, Any],
    contract: Mapping[str, Any],
    adapter: Optional[str],
    *,
    written: Container[str] = (),
) -> Tuple[Dict[str, Relation], Dict[str, Relation]]:
    """The models that would build one of the tables ``contract`` was forged from, each with that
    table, and those that might, because only dbt fills in where they build. ``summary`` is the
    logical model's ``source_summary``.

    The models in ``written`` have SQL of the contract: to fill a source table with it is their
    author's own decision. A profile without a schema (DuckDB's file) is not where a warehouse has
    its tables. A database that dbt fills in is taken for the one the contract names, when it names
    one: that is where the forge read the tables. When the contract names another by now, dbt may
    still fill in the source's."""
    sources = []
    for name, held in (summary.get("source_table_bindings") or {}).items():
        database, schema = _text(held.get("database")), _text(held.get("schema"))
        if schema is None:  # Glue: a database holds the tables, which dbt calls the schema
            database, schema = None, database
        if schema:
            sources.append(Relation(database, schema, _text(held.get("table")) or name))
    declared = _declared_databases(contract)
    only = declared[0] if len(declared) == 1 else None
    certain: Dict[str, Relation] = {}
    possible: Dict[str, Relation] = {}
    for model, relation in relations_of(files).items():
        if model in written or relation.schema is None:
            continue
        filled_in = relation
        if only and relation.database and _is_open(relation.database):
            filled_in = replace(relation, database=only)
        for source in sources:
            same = same_relation(filled_in, source, adapter) or same_relation(
                relation, source, adapter
            )
            if same:
                certain[model] = source
                break
            if same is None:
                possible.setdefault(model, source)
    return certain, {m: source for m, source in possible.items() if m not in certain}


def _declared_databases(contract: Mapping[str, Any]) -> List[str]:
    found = set()
    for expose in contract.get("exposes") or []:
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        location = binding.get("location") if isinstance(binding, Mapping) else None
        if isinstance(location, Mapping):
            named = _text(location.get("database") or location.get("project"))
            if named and not _is_open(named):
                found.add(named)
    return sorted(found)


def full_name(relation: Relation) -> str:
    return ".".join(part for part in (relation.database, relation.schema, relation.name) if part)
