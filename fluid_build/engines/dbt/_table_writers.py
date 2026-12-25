# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which build's table a generated dbt model builds.

At a full build dbt replaces the table of a model with the rows of the model. So a model does not
get the name of a table that only another build of the contract writes
(:func:`left_to_another_build`). Whatever else would replace rows is said and not refused
(:func:`table_lines`): a model that builds such a table by a name of its own, one whose SQL reads
the table it builds, and a table that two builds write. Each of them can be meant.

A model is judged by the table it builds, as the files of its project say it, whatever its name.
What is certain is said as it is. What only the environment can say (the profile's database, where
the contract names none) is said with "may", and of two different places nothing is said."""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Container, Mapping, Set
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from typing import Any, Dict, FrozenSet, Iterator, List, NamedTuple, Optional, Tuple, Union

from fluid_build._gcp_project import DBT_PROJECT_ENV, PROJECT_ENV
from fluid_build.util.contract import (
    build_models_expose,
    build_pattern,
    get_build_engine,
    get_expose_id,
    get_exposes,
)
from fluid_build.util.dbt_engine import adapter_for_build, is_dbt_engine

from ._model_sql import UNKNOWN, ModelSql, read_model
from ._relations import (
    Relation,
    _entry,
    _parsed,
    _project_config,
    _schema_entries,
    _target,
    full_name,
    relations_of,
)

logger = logging.getLogger(__name__)

_SCHEMA_NAME_MACRO_PATH = "macros/fluid_generate_schema_name.sql"
_ONE_AT_A_TIME = threading.Lock()
#: Set while :func:`contract_lines` generates: it reads the files itself.
_SAID_LATER: ContextVar[bool] = ContextVar("dbt_tables_said_later", default=False)
_ENV_VAR = re.compile(r"env_var\(\s*'([^']+)'")
_LAST_CHOICE = re.compile(r"\bor\s+'((?:[^'\\]|\\.)*)'\s*\}\}\s*$")
#: The variables that a generated profile reads where the contract names no place.
_FALLBACKS = frozenset(
    {
        *PROJECT_ENV,
        "GCP_PROJECT",
        "BIGQUERY_DATASET",
        "DATABRICKS_CATALOG",
        "DATABRICKS_SCHEMA",
        "SNOWFLAKE_DATABASE",
        "SNOWFLAKE_DBT_SCHEMA",
        "SNOWFLAKE_FLUID_SCHEMA",
    }
)
_BUILDS_NOTHING = frozenset({"ephemeral"})


class _Model(NamedTuple):
    name: str
    relation: Relation
    sql: ModelSql
    kind: str


# ── Who writes an expose ──────────────────────────────────────────────────


def _others(contract: Mapping[str, Any], build: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    build_id = build.get("id")
    return [
        each
        for each in contract.get("builds") or []
        if isinstance(each, Mapping)
        and each is not build
        and (each.get("id") != build_id if build_id is not None else each != build)
    ]


def _names(build: Mapping[str, Any], expose_id: str) -> bool:
    outputs = build.get("outputs")
    return isinstance(outputs, list) and expose_id in outputs


def _exposes(contract: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    return [expose for expose in get_exposes(contract) if isinstance(expose, Mapping)]


def _names_an_expose(contract: Mapping[str, Any], build: Mapping[str, Any]) -> bool:
    return any(_names(build, str(get_expose_id(e))) for e in _exposes(contract))


def _called(build: Mapping[str, Any]) -> str:
    return repr(str(build["id"])) if build.get("id") else "without an id"


def written_by_another(
    contract: Mapping[str, Any], build: Mapping[str, Any], expose_id: str
) -> Optional[str]:
    """The build that names the expose in its ``outputs``, where ``build`` does not."""
    if _names(build, expose_id):
        return None
    return next((_called(b) for b in _others(contract, build) if _names(b, expose_id)), None)


def also_written_by(
    contract: Mapping[str, Any], build: Mapping[str, Any], expose_id: str, table: str = ""
) -> Optional[str]:
    """Another build that writes the expose too: both name it in their ``outputs``, or neither
    names any. In the second case a dbt build counts only with a model of the expose's or the
    table's name."""
    others = _others(contract, build)
    if _names(build, expose_id):
        return next((_called(b) for b in others if _names(b, expose_id)), None)
    if _names_an_expose(contract, build) or any(_names(b, expose_id) for b in others):
        return None
    for other in others:
        if _names_an_expose(contract, other) or other.get("outputs") == []:
            continue
        if _is_dbt(other):
            models = _models_in_the_contract(other)
            if models is not None and not models & {expose_id, table}:
                continue
        return _called(other)
    return None


def _is_dbt(build: Mapping[str, Any]) -> bool:
    """A build without an engine is generated as a dbt one. It is taken for one when its SQL
    stands in the contract."""
    engine = get_build_engine(build)
    return bool(is_dbt_engine(engine) if engine else _models_in_the_contract(build))


def _models_in_the_contract(build: Mapping[str, Any]) -> Optional[Set[str]]:
    """The names of the models whose SQL stands in the contract, ``None`` where none does."""
    properties = build.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}
    stages = properties.get("stages")
    if isinstance(stages, list) and stages:
        names = set()
        for stage in (each for each in stages if isinstance(each, Mapping)):
            outputs = stage.get("outputs")
            names |= {
                str(stage.get("name")),
                *map(str, outputs if isinstance(outputs, list) else ()),
            }
        return names
    return {str(build.get("id"))} if properties.get("sql") else None


# ── Which table a model builds ────────────────────────────────────────────


def _tables(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Relation]]:
    """The table of each expose that has one, as its binding names it and dbt would."""
    from .profiles import contract_jinja

    for expose in _exposes(contract):
        binding = expose.get("binding")
        location = binding.get("location") if isinstance(binding, Mapping) else None
        expose_id = get_expose_id(expose)
        if not expose_id or not isinstance(binding, Mapping) or not isinstance(location, Mapping):
            continue
        if not (location.get("table") or str(binding.get("format")).endswith("_table")):
            continue
        parts = (
            location.get("database") or location.get("catalog") or location.get("project"),
            location.get("schema") or location.get("dataset"),
            location.get("table") or expose_id,
        )
        yield str(expose_id), Relation(*(contract_jinja(part)[0] for part in parts))


def _models(files: Mapping[str, str], adapter: Optional[str]) -> List[_Model]:
    """The models among ``files``, each with the table it builds. dbt takes what the SQL of a
    model says before what the project's files say."""
    relations, entries = relations_of(files), _schema_entries(files)
    project = _parsed(files.get("dbt_project.yml"))
    schema = _target(_parsed(files.get("profiles.yml")))[1] or ""
    pinned = files.get(_SCHEMA_NAME_MACRO_PATH, "")
    found = []
    for path, text in sorted(files.items()):
        name = PurePosixPath(path).stem
        if name not in relations or not (path.startswith("models/") and path.endswith(".sql")):
            continue
        sql, base = read_model(text, adapter), relations[name]
        own = sql.config
        config = {**_project_config(project, path), **_entry(entries.get(name, {}), name)[1], **own}
        relation = Relation(
            database=str(
                own.get("database")
                or own.get("project")
                or own.get("catalog")
                or base.database
                or ""
            ),
            schema=_own_schema(own, schema, name in _pinned_models(pinned)) or base.schema,
            name=str(own.get("alias") or base.name or name),
        )
        kind = "" if config.get("enabled", True) is not False else "ephemeral"
        found.append(_Model(name, relation, sql, kind or str(config.get("materialized") or "")))
    return found


def _pinned_models(macro: str) -> Set[str]:
    """The models that forge's schema macro takes the schema of as it is written."""
    listed = re.search(r"set pinned = \[(.*?)\]", macro, re.DOTALL)
    return set(re.findall(r"['\"]([^'\"]+)['\"]", listed[1])) if listed else set()


def _own_schema(own: Mapping[str, Any], target: str, pinned: bool) -> str:
    """The schema that the SQL of a model names. dbt puts the profile's before it, unless a
    macro of the project says otherwise."""
    named = str(own.get("schema") or own.get("dataset") or "")
    if not named or pinned or named == UNKNOWN:
        return named
    settled = _settled(target)
    return f"{settled}_{named}" if isinstance(settled, str) and settled != UNKNOWN else UNKNOWN


def _settled(part: Optional[str]) -> Union[str, FrozenSet[str]]:
    """A part of a name for a comparison: its text, or the choice that a generated profile falls
    back to, or the names of the variables that dbt takes it from. Empty where nothing names it."""
    text = part or ""
    if "{{" not in text or text == UNKNOWN:
        return text
    last = _LAST_CHOICE.search(text)
    if last:
        return last[1]
    return frozenset(_ENV_VAR.findall(text)) - {DBT_PROJECT_ENV} or UNKNOWN


def _same_part(ours: Any, theirs: Any, adapter: Optional[str]) -> Optional[bool]:
    """Whether the part of a model and that of a table are one. ``None`` where only the
    environment can say it: the profile's own variable against a name."""
    if UNKNOWN in (ours, theirs):
        return False
    if not theirs or ours == theirs:  # a table that names no place is in the profile's
        return True
    variables = [part for part in (ours, theirs) if isinstance(part, frozenset)]
    if len(variables) == 2 and ours & theirs:
        return True
    if not ours or any(part <= _FALLBACKS for part in variables):
        return None
    return not variables and adapter != "bigquery" and ours.lower() == theirs.lower()


def _compared(model: Relation, table: Relation, adapter: Optional[str]) -> Optional[bool]:
    """Whether a model builds ``table``: ``None`` where all that is known agrees and the database
    or the schema of one of them is known to the environment only."""
    name, *place = (
        _same_part(ours, theirs, adapter)
        for ours, theirs in zip(reversed(_parts(model)), reversed(_parts(table)), strict=True)
    )
    if not name or False in place:
        return False
    return None if None in place else True


def _is_fallback(part: Any) -> bool:
    return isinstance(part, frozenset) and part <= _FALLBACKS


def readable(relation: Relation) -> str:
    """The full name of ``relation``, without a part that nothing in the contract names."""
    shown = []
    for part in _parts(relation):
        if isinstance(part, frozenset):
            part = "" if _is_fallback(part) else "{{ env." + " or ".join(sorted(part)) + " }}"
        shown.append(part)
    return ".".join(part for part in shown if part)


def _parts(relation: Relation) -> Tuple[Any, Any, Any]:
    return (_settled(relation.database), _settled(relation.schema), _settled(relation.name))


# ── What is said ──────────────────────────────────────────────────────────


def table_lines(
    files: Mapping[str, str],
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    adapter: Optional[str],
) -> Dict[str, str]:
    """What the models of a generated project would replace that is not theirs alone: a sentence
    by table."""
    tables = list(_tables(contract))
    target = Relation(*_target(_parsed(files.get("profiles.yml"))), None)
    said: Dict[str, str] = {}
    for model in _models(files, adapter):
        if model.kind in _BUILDS_NOTHING:
            continue
        built = [
            (expose_id, table, sure)
            for expose_id, table in tables
            if (sure := _compared(model.relation, table, adapter)) is not False
        ]
        ours = any(sure and build_models_expose(contract, build, each) for each, _t, sure in built)
        for expose_id, table, sure in built:
            place = full_name(table)
            other = written_by_another(contract, build, expose_id)
            if other and not sure:
                said.setdefault(
                    place,
                    f"exposes[{expose_id}]: the build {other} writes the table {place}, and the "
                    f"dbt model {model.name!r} of the build {_called(build)} may build the same one: "
                    "only the environment says in which database or schema. dbt would then replace "
                    "its rows at every full build.",
                )
            elif other and not ours:
                said.setdefault(
                    place,
                    f"exposes[{expose_id}]: the build {other} writes the table {place}, and the "
                    f"dbt model {model.name!r} of the build {_called(build)} builds the same one: "
                    "dbt replaces its rows at every full build. If this build writes the table "
                    "too, name everything that it writes in its outputs. If not, the model needs "
                    "another name, and its old file in models/ has to be deleted.",
                )
            named = other or (_names(build, expose_id) and expose_id)
            other = other or also_written_by(contract, build, expose_id, str(table.name))
            if other and named:
                write = "write the same table" if sure else "may write the same table"
                known = "" if sure else " Only the environment says in which database or schema."
                said.setdefault(
                    place,
                    f"exposes[{expose_id}]: the dbt build {_called(build)} and the build {other} "
                    f"{write}, {place}.{known} dbt replaces it with its own rows at every full "
                    "build.",
                )
            elif other:
                said.setdefault(
                    place,
                    f"exposes[{expose_id}]: no build names it in its outputs. The dbt model "
                    f"{model.name!r} of the build {_called(build)} {'builds' if sure else 'may build'} "
                    f"the table {place}, and dbt replaces it with its own rows at every full build, "
                    f"also what the build {other} may have written to it.",
                )
            if other is None and model.name != expose_id and _taken_by(contract, build, model.name):
                builds = "builds" if sure else "may build"
                said.setdefault(
                    place,
                    f"exposes[{expose_id}]: the dbt model {model.name!r} of the build "
                    f"{_called(build)} {builds} the table {place}, which the contract declares for "
                    f"{expose_id!r}. It does not get the name of its own expose's table, because "
                    f"the build {_taken_by(contract, build, model.name)} writes that one. Give the "
                    "model another name, and delete its old file in models/.",
                )
        _say_its_source(model, target, adapter, said)
    return said


def _say_its_source(
    model: _Model,
    target: Relation,
    adapter: Optional[str],
    said: Dict[str, str],
) -> None:
    """The line for a model that reads the table it builds. One that keeps its table
    (``incremental``) is meant to."""
    if model.kind in ("incremental", UNKNOWN):
        return
    # A name without a schema or a database is one of the profile's.
    read = [
        Relation(table.database or target.database, table.schema or target.schema, table.name)
        for table in model.sql.reads
    ]
    place = readable(model.relation)
    if model.sql.reads_itself or any(_compared(model.relation, t, adapter) for t in read):
        said.setdefault(
            place,
            f"The SQL of the dbt model {model.name!r} reads {place}, the table that the model "
            "builds: dbt replaces the table by the result at every full build.",
        )
        return
    for table in read:
        if _compared(model.relation, table, adapter) is None:
            said.setdefault(
                full_name(table),
                f"The SQL of the dbt model {model.name!r} reads {full_name(table)}, and the model "
                "may build that same table: only the environment says in which database or "
                "schema. dbt would then replace the table by the result at every full build.",
            )


def say_tables(
    files: Mapping[str, str],
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    adapter: Optional[str],
    left: Set[str],
    output_dir: Optional[Path],
) -> None:
    """Log :func:`table_lines`, and a line for each model in ``left``, which did not get the name
    of another build's table. It never stops a generation."""
    if _SAID_LATER.get():
        return
    try:
        said = table_lines(files, contract, build, adapter)
        for sentence in said.values():
            logger.warning("dbt_table_replaced: %s", sentence)
        for sentence in _unbuilt(files, contract, build, adapter, output_dir).values():
            logger.warning("dbt_bigquery_table_not_built: %s", sentence)
        _say_what_was_left(contract, build, left, said)
    except Exception as exc:  # noqa: BLE001 - said, and the project is right without it
        logger.warning("dbt_tables_not_compared: %s: %s", type(exc).__name__, exc)


def left_to_another_build(
    contract: Mapping[str, Any], build: Mapping[str, Any], models: Set[str]
) -> FrozenSet[str]:
    """The models among ``models`` that have the name of an expose which only another build
    writes. They keep their entries and do not get the name of its table (:func:`say_tables`)."""
    return frozenset(m for m in models if _taken_by(contract, build, m))


def _taken_by(
    contract: Mapping[str, Any], build: Mapping[str, Any], expose_id: str
) -> Optional[str]:
    """The other build that writes the expose, or another expose with the same table that this
    build does not write."""
    other = written_by_another(contract, build, expose_id)
    if other or build_models_expose(contract, build, expose_id):
        return other
    tables = dict(_tables(contract))
    if expose_id not in tables:
        return None
    place = full_name(tables[expose_id]).lower()
    same = [each for each, table in tables.items() if full_name(table).lower() == place]
    if any(build_models_expose(contract, build, each) for each in same):
        return None
    return next(filter(None, (written_by_another(contract, build, e) for e in same)), None)


def _say_what_was_left(
    contract: Mapping[str, Any], build: Mapping[str, Any], left: Set[str], said: Container[str]
) -> None:
    """One line for each model in ``left``, but for one that builds the table by its own name."""
    tables = dict(_tables(contract))
    for model in sorted(left):
        other = _taken_by(contract, build, model)
        if other and not (model in tables and full_name(tables[model]) in said):
            logger.warning(
                "dbt_table_of_another_build: exposes[%s]: the build %s writes the table%s, so the "
                "dbt model %r of the build %s does not get its name and fills another table. If "
                "this build writes the table too, name everything that it writes in its outputs.",
                model,
                other,
                f" {full_name(tables[model])}" if model in tables else "",
                model,
                _called(build),
            )


# ── Before anything is generated ──────────────────────────────────────────


def contract_lines(contract: Mapping[str, Any], build: Mapping[str, Any]) -> Dict[str, str]:
    """What :func:`say_tables` says of ``build``, generated in memory. The project of a build
    whose SQL does not stand in the contract, with a repository, is its author's."""
    if not _is_dbt(build) or (
        _models_in_the_contract(build) is None
        and build_pattern(build) == "hybrid-reference"
        and build.get("repository")
    ):
        return {}
    from . import DbtEngine

    quiet = logging.getLogger("fluid_build")
    with _ONE_AT_A_TIME:
        level, later = quiet.level, _SAID_LATER.set(True)
        quiet.setLevel(logging.CRITICAL + 1)
        try:
            files = DbtEngine().generate(dict(contract), dict(build))
        except Exception:  # noqa: BLE001 - what generation refuses has words and checks of its own
            return {}
        finally:
            _SAID_LATER.reset(later)
            quiet.setLevel(level)
    adapter = adapter_for_build(build, contract)
    unbuilt = _unbuilt(files, contract, build, adapter, None)
    return {
        **table_lines(files, contract, build, adapter),
        **{f"{table} is not built": sentence for table, sentence in unbuilt.items()},
    }


def _unbuilt(
    files: Mapping[str, str],
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    adapter: Optional[str],
    output_dir: Optional[Path],
) -> Dict[str, str]:
    from ._unbuilt_tables import unbuilt_lines

    return unbuilt_lines(files, contract, build, output_dir) if adapter == "bigquery" else {}
