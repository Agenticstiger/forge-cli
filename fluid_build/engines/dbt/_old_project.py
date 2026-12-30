# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whether dbt, run in a project as it stands, fills a declared table with grants or policies on
Snowflake, with a row filter or a column mask on Databricks, or with row access policies or policy
tags on BigQuery, or another table without them.

A project that an earlier forge generated can hold a filled-in model of such a table without the
names of that table. The files say when a model has them. When they do not, dbt is asked: it alone
knows every place that names a table (a model's ``config()``, a properties file,
``dbt_project.yml``, the profile, a macro of the project) and which models a run selects. For
Databricks and BigQuery dbt is always asked: forge writes the alias of a model there, not the
rest of its name."""

from __future__ import annotations

import logging
import os
import re
import shlex
from pathlib import Path
from typing import (
    AbstractSet,
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Set,
    Tuple,
)

import yaml

from fluid_build._gcp_project import TOFU_PROJECT_ENV
from fluid_build.util.contract import get_build_engine, get_expose_id, get_exposes
from fluid_build.util.dbt_engine import (
    PROFILE_TARGET_ADAPTERS,
    WAREHOUSE_PLATFORMS,
    adapter_for_build,
    dbt_engine_adapter,
    declared_platform,
    is_dbt_engine,
    written_warehouses,
)
from fluid_build.util.env_templates import render_text

from ._exposes import _starts_with
from ._pins import _SCHEMA_YML, _VERSION, FolderPins, _is_empty_mart, _text, pinned_models
from ._types import PLATFORM_OF_WAREHOUSE, _build_position
from .profiles import _ENV_VAR_DEFAULT_RE, _ENV_VAR_JINJA_RE

logger = logging.getLogger(__name__)

_Table = Tuple[str, str, str]
_SNOWFLAKE, _DATABRICKS, _BIGQUERY = "Snowflake", "Databricks", "BigQuery"
_PARTS = ("database", "schema", "alias")
#: What a model's file may hold that wins over the names forge writes elsewhere.
_NAMES_ITSELF = re.compile(r"\b(?:alias|schema|database)\b|\*\*")
_IS_A_TABLE = re.compile(r"""\bmaterialized\b['"]?\s*[=:]\s*['"](?:table|incremental)['"]""")
#: Kinds of dbt-snowflake and dbt-databricks that replace a table of that name, with its grants
#: and policies. A materialization of the project's own is its author's.
_TAKES_THE_PLACE = frozenset(
    {"view", "materialized_view", "dynamic_table", "interactive_table", "streaming_table"}
)
#: A macro of the project that names tables in dbt's place.
_NAMING_MACRO = re.compile(r"\bgenerate_(?:schema|alias|database)_name\b")
_NAME_PART = re.compile(r'"((?:[^"]|"")*)"|([^".]+)')
_DATABRICKS_NAME_PART = re.compile(r"`((?:[^`]|``)*)`|([^`.]+)")


class UntiedModelError(RuntimeError):
    """dbt would fill another table than the declared one, or cannot say which one it fills."""


class DbtListError(Exception):
    """dbt did not list the models of the project. ``str()`` says why."""


class ContractSource(NamedTuple):
    """Where the applied contract comes from, for the command that a message names: the name of
    its file, the environment, and each build's place in that file. The contract that is applied
    can hold fewer builds: those that a managed job runs are taken out."""

    name: Optional[str] = None
    env: Optional[str] = None
    places: Mapping[Any, int] = {}

    @classmethod
    def of(cls, path: Path, env: Optional[str]) -> "ContractSource":
        from fluid_build.contract_refs import quiet_ref_warnings
        from fluid_build.loader import load_contract_fields

        if path.suffix.lower() not in (".yaml", ".yml"):
            return cls(env=env)
        try:
            with quiet_ref_warnings(
                "the dbt runner read this contract for the places of its builds"
            ):
                builds = load_contract_fields(path, "builds").get("builds") or []
            places = {
                b["id"]: i for i, b in enumerate(builds) if isinstance(b, dict) and b.get("id")
            }
        except Exception as exc:  # noqa: BLE001 - only the number in a message depends on it
            logger.debug("contract_places_unread: %s", type(exc).__name__)
            places = {}
        return cls(path.name, env, places)

    def place(self, build_id: Any, index: int) -> int:
        return self.places.get(build_id, index)

    def where(self, index: int) -> str:
        """``builds[1] of loans.fluid.yaml with --env prod``."""
        name = f" of {self.name}" if self.name else ""
        return f"builds[{index}]{name}" + (f" with --env {self.env}" if self.env else "")

    def generate_again(self, project: Path, index: int) -> str:
        name = f" {shlex.quote(self.name)}" if self.name else ""
        overlay = f" --env {shlex.quote(self.env)}" if self.env else ""
        return (
            f"fluid generate transformation{name}{overlay} --build-index {index} "
            f"-o {shlex.quote(str(project))} --overwrite"
        )


class _Wanted(NamedTuple):
    """A governed table that a dbt build of the folder writes."""

    expose_id: str
    table: _Table
    build_id: Any
    build_index: int
    #: The ids of the other exposes, in upper case: a model of that name is theirs.
    others: FrozenSet[str] = frozenset()
    #: The warehouse, and what the module puts on the table.
    warehouse: str = _SNOWFLAKE
    guard: str = "grants or policies"
    #: What to change in the contract before the project is generated again.
    first: str = ""


def _yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(_text(path))
    except (yaml.YAMLError, LookupError, TypeError, ValueError, RecursionError):
        return None


def _ties(project: Path) -> Iterator[Tuple[str, Dict[str, str]]]:
    """``(model, its names)`` for each model with all three where forge writes them: in
    ``schema.yml``, itself or in a version, or for a modelling layout in ``dbt_project.yml``."""

    def names(config: Any) -> Dict[str, str]:
        if not isinstance(config, Mapping) or not all(part in config for part in _PARTS):
            return {}
        return {part: str(config[part]) for part in _PARTS}

    document = _yaml(project / _SCHEMA_YML)
    models = document.get("models") if isinstance(document, Mapping) else None
    for model in models if isinstance(models, list) else ():
        versions = model.get("versions") if isinstance(model, Mapping) else None
        for each in (model, *(versions if isinstance(versions, list) else ())):
            found = names(each.get("config")) if isinstance(each, Mapping) else {}
            if found:
                yield str(model.get("name")), found
    document = _yaml(project / "dbt_project.yml")
    waiting = [("", document.get("models") if isinstance(document, Mapping) else None)]
    while waiting:
        name, node = waiting.pop()
        found = names(node)
        if found:
            yield name, found
        if isinstance(node, Mapping):
            waiting += [(str(key), item) for key, item in node.items()]


def _names(name: str, wanted: _Wanted) -> Set[str]:
    """What a model file or a model is called, with and without a version. ``orders_v2`` is no
    version of ``orders`` where it is an expose of its own."""
    if name.upper() in wanted.others:
        return set()
    return {name.upper(), _VERSION.sub("", name).upper()}


def _files(project: Path, wanted: _Wanted) -> Tuple[List[Path], str]:
    """The filled-in model files of the expose, and the name they go by: the expose's, or that
    of its table when no such file has the expose's. No file and ``""`` when there is none with
    either name, and no file for models that nobody has filled in."""
    models = [p for p in sorted((project / "models").rglob("*")) if p.suffix in (".sql", ".py")]
    known = ""
    for name in (wanted.expose_id.upper(), wanted.table[2].upper()):
        named = [path for path in models if name in _names(path.stem, wanted)]
        filled = [path for path in named if not _is_empty_mart(_text(path))]
        if filled:
            return filled, name
        known = known or (name if named else "")
    return [], known


def _as_dbt_reads(name: str, environ: Callable[[], Mapping[str, str]]) -> Optional[str]:
    """``name`` with each ``env_var`` that forge writes filled in from ``environ``, or ``None``
    when only dbt can say it: a variable that is not set, or another template."""
    if "{" not in name:
        return name
    if "{" in _ENV_VAR_JINJA_RE.sub("", name):
        return None
    held, missing = environ(), []

    def read(call: "re.Match[str]") -> str:
        default = _ENV_VAR_DEFAULT_RE.search(call[0])
        value = held.get(call[1], default[1] if default else None)
        if value is None:
            missing.append(call[1])
        return value or ""

    text = _ENV_VAR_JINJA_RE.sub(read, name)
    return None if missing else text


def _is_tied(
    project: Path,
    wanted: _Wanted,
    files: List[Path],
    environ: Callable[[], Mapping[str, str]],
) -> bool:
    """Whether one of ``files`` has the names of the table as forge writes them: it is in the
    list of forge's macro, its names are the declared ones with the variables of ``environ``,
    and neither the file nor another macro sets names. Only for Snowflake does forge write all
    three names."""
    from .schema_yml import _SCHEMA_NAME_MACRO_PATH as macro

    if wanted.warehouse != _SNOWFLAKE:
        return False
    listed = pinned_models(_text(project / macro))
    if any(
        path != project / macro and _NAMING_MACRO.search(_text(path))
        for path in (project / "macros").rglob("*.sql")
    ):
        return False
    ties = list(_ties(project)) if listed else []
    declared = dict(zip(_PARTS, wanted.table, strict=True))
    for path in files:
        text = _text(path)
        if _NAMES_ITSELF.search(text) or not _IS_A_TABLE.search(text):
            continue
        for name in {path.stem, _VERSION.sub("", path.stem)} & listed:
            if any(
                model == name
                and all(
                    _as_dbt_reads(value, environ) == declared[part] for part, value in names.items()
                )
                for model, names in ties
            ):
                return True
    return False


def _built_table(model: Mapping[str, Any], warehouse: str) -> Optional[_Table]:
    """The table dbt names for ``model``, as the warehouse reads it: Snowflake a name without
    quotes in upper case, Databricks each name without regard to case."""
    relation = model.get("relation_name")
    if isinstance(relation, str) and relation:
        if warehouse == _BIGQUERY:  # with its case, as BigQuery reads a table's name
            parts = [
                plain or quoted.replace("``", "`")
                for quoted, plain in _DATABRICKS_NAME_PART.findall(relation)
            ]
        elif warehouse == _DATABRICKS:
            parts = [
                (plain or quoted.replace("``", "`")).strip('"').lower()
                for quoted, plain in _DATABRICKS_NAME_PART.findall(relation)
            ]
        else:
            parts = [
                plain.upper() if plain else quoted.replace('""', '"')
                for quoted, plain in _NAME_PART.findall(relation)
            ]
    else:  # a dbt that names the relation only when it builds it
        parts = [str(model[part]) for part in _PARTS if model.get(part)]
        if warehouse != _BIGQUERY:
            parts = [part.lower() if warehouse == _DATABRICKS else part.upper() for part in parts]
    return (parts[0], parts[1], parts[2]) if len(parts) == 3 else None


def _wanted(
    contract: Mapping[str, Any], build: Mapping[str, Any], warehouse: str
) -> Iterator[_Wanted]:
    """The governed tables of ``warehouse`` that ``build`` writes, and those of the other dbt
    builds with its ``repository``: dbt builds every model of the project, and for a build that
    names one also those it reads from."""
    from fluid_build.iac.providers.gcp import bigquery_table_name
    from fluid_build.iac.providers.snowflake_platform import (
        build_writes,
        declared_snowflake_table,
        governs_snowflake_table,
    )

    from ._databricks_names import declared_places
    from ._own_place import governed_bigquery_models

    ids = {
        str(get_expose_id(expose)).upper()
        for expose in get_exposes(contract)
        if isinstance(expose, Mapping)
    }
    for index, other in enumerate(contract.get("builds") or []):
        if not isinstance(other, Mapping) or not is_dbt_engine(get_build_engine(other) or "dbt"):
            continue
        # A build needs no id, and two without one are not the same.
        own = other is build or (build.get("id") and other.get("id") == build.get("id"))
        if not own and FolderPins._folder(other) != FolderPins._folder(build):
            continue
        if warehouse == _DATABRICKS:
            for each in declared_places(contract, other):
                catalog, schema, table = (render_text(part).lower() for part in each[1:4])
                if each.protected and "{{" not in catalog + schema + table:
                    yield _Wanted(
                        each.expose_id,
                        (catalog, schema, table),
                        other.get("id"),
                        index,
                        frozenset(ids - {each.expose_id.upper()}),
                        _DATABRICKS,
                        "a row filter or a column mask",
                        (
                            ""
                            if adapter_for_build(other, contract) == "databricks"
                            else f"Set the engine of build {other.get('id')!r} to dbt-databricks, "
                            "or forge generates it for another warehouse. "
                        ),
                    )
            continue
        if warehouse == _BIGQUERY:
            for expose_id, expose in governed_bigquery_models(contract, other):
                location = expose["binding"].get("location") or {}
                names = (location.get("project"), location.get("dataset"))
                project, dataset, table = (
                    render_text(str(part or "")) for part in (*names, bigquery_table_name(expose))
                )
                if any(mark in project + dataset + table for mark in ("{{", "${")):
                    logger.warning(
                        "dbt_bigquery_model_untied: binding.location of exposes[%s] has a "
                        "placeholder that is not set or that is not {{ env.NAME }}, so it was not "
                        "checked that dbt builds its table, which has row access policies or "
                        "policy tags.",
                        expose_id,
                    )
                else:
                    yield _Wanted(
                        expose_id,
                        (project or _tofu_project(), dataset or "default", table),
                        other.get("id"),
                        index,
                        frozenset(ids - {expose_id.upper()}),
                        _BIGQUERY,
                        "row access policies or policy tags",
                    )
            continue
        for place, expose in enumerate(get_exposes(contract)):
            expose_id = get_expose_id(expose) if isinstance(expose, Mapping) else None
            declared = declared_snowflake_table(expose) if isinstance(expose_id, str) else None
            if (
                isinstance(expose_id, str)
                and declared is not None
                and governs_snowflake_table(contract, expose, place)
                and build_writes(contract, other, expose_id)
            ):
                database, schema, table = (render_text(part) for part in declared)
                yield _Wanted(
                    expose_id,
                    (database, schema, table),
                    other.get("id"),
                    index,
                    frozenset(ids - {expose_id.upper()}),
                )


def _warn_of_no_build(
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    project: Path,
    warehouse: str,
    environ: Callable[[], Mapping[str, str]],
    checked: AbstractSet[str],
) -> None:
    """Name each governed table of ``warehouse`` that is not among the ``checked`` exposes and
    that no build has in its ``outputs``, when the project has a filled-in model of it whose names
    the files do not show. Its tables are found as if ``build`` wrote them."""
    exposes = [expose for expose in get_exposes(contract) if isinstance(expose, Mapping)]
    builds = [each for each in contract.get("builds") or [] if isinstance(each, Mapping)]
    outputs = [each["outputs"] for each in builds if isinstance(each.get("outputs"), list)]
    left = [
        expose
        for expose in exposes
        if isinstance(expose.get("binding"), Mapping)
        and isinstance(expose["binding"].get("location"), Mapping)
        and str(get_expose_id(expose)) not in checked
        and not any(get_expose_id(expose) in names for names in outputs)
    ]
    if not left:
        return
    ids = {str(get_expose_id(expose)).upper() for expose in exposes}
    writer = {key: value for key, value in build.items() if key != "outputs"}
    for wanted in _wanted({**contract, "exposes": left, "builds": [writer]}, writer, warehouse):
        wanted = wanted._replace(others=frozenset(ids - {wanted.expose_id.upper()}))
        filled, _name = _files(project, wanted)
        if filled and not _is_tied(project, wanted, filled, environ):
            logger.warning(
                "dbt_%s_model_untied: the dbt project has a filled-in model of exposes[%s], the "
                "%s table %s, which has %s, but no build names that expose in its outputs, so it "
                "was not checked that dbt builds that table. Name it in the outputs of the build "
                "that writes it.",
                warehouse.lower(),
                wanted.expose_id,
                warehouse,
                _shown(wanted.table),
                wanted.guard,
            )


def refuse_old_project(
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    project: Path,
    models_of_run: Optional[Callable[[], List[Mapping[str, Any]]]],
    *,
    adapter: Optional[str] = None,
    source: Optional[ContractSource] = None,
    environ: Callable[[], Mapping[str, str]] = lambda: os.environ,
) -> None:
    """Stop a dbt run in a project that forge generated when a filled-in model of a table with
    grants or policies builds another table. ``models_of_run`` asks dbt for the models that the
    run selects, with their names (:class:`DbtListError` when it cannot); it is called only when
    the files leave a doubt, and is ``None`` where dbt must not start: the doubt is then named in
    the log. A project without forge's header is the author's own. ``adapter`` is the
    type of the profile that dbt runs with; the contract may name another engine. ``environ``
    gives the environment that dbt gets. A filled-in model of such a table that no build names in
    its ``outputs`` stops nothing: a warning names it."""
    from .project_yml import _HEADER

    warehouse = {
        "snowflake": _SNOWFLAKE,
        "databricks": _DATABRICKS,
        "bigquery": _BIGQUERY,
    }.get(adapter or adapter_for_build(build, contract))
    if warehouse is None or not _starts_with(project / "dbt_project.yml", _HEADER):
        return
    event = f"dbt_{warehouse.lower()}_model_untied"
    tables = list(_wanted(contract, build, warehouse))
    checked = {wanted.expose_id for wanted in tables}
    _warn_of_no_build(contract, build, project, warehouse, environ, checked)
    doubtful: List[Tuple[_Wanted, str]] = []
    for wanted in tables:
        filled, name = _files(project, wanted)
        if not name:
            logger.warning(
                "%s: the dbt project has no model named after "
                "exposes[%s] or its %s table %s, which has %s, so it was "
                "not checked that dbt builds that table.",
                event,
                wanted.expose_id,
                warehouse,
                wanted.table[2],
                wanted.guard,
            )
        elif filled and not _is_tied(project, wanted, filled, environ):
            doubtful.append((wanted, name))
    if not doubtful:
        return
    if models_of_run is None:
        # Elsewhere dbt is always asked, so that says nothing about this project.
        logger.log(
            logging.WARNING if warehouse == _SNOWFLAKE else logging.INFO,
            "%s: the files of the dbt project do not show that it builds "
            "%s, which has %s. The run asks dbt which table it builds, and stops "
            "when that is another one.",
            event,
            ", ".join(sorted({_shown(wanted.table) for wanted, _name in doubtful})),
            doubtful[0][0].guard,
        )
        return
    try:
        models = models_of_run()
    except DbtListError as exc:
        first = doubtful[0][0]
        source = source or ContractSource()
        index = source.place(first.build_id, first.build_index)
        raise UntiedModelError(
            f"exposes[{first.expose_id}] is the {warehouse} table {_shown(first.table)}, which "
            f"has {first.guard}, and the files of this dbt project do not show that it "
            f"builds that table, so dbt has to say it. {exc}. Correct that and run again, or "
            f"generate the project again with {source.generate_again(project, index)}."
        ) from exc
    for wanted, name in doubtful:
        _judge(project, wanted, name, models, source)


# A model that forge wrote before 0.56.0 for SQL that nobody had written. dbt built it: the
# table it names got rows of NULLs, one row, none, or the rows of the stage before it. Each
# pattern is a whole file, the header and the TODO lines included, so that a file with any
# change of its own is the author's and is never taken for one.
_REF = r"\{\{ ref\('[^'\n]*'\) \}\}"
#: A column's name as forge wrote it: plain, quoted, or through the adapter's quoting.
_COLUMN = (
    r"""(?:[\w$]+|"(?:[^"\n]|"")*"|`[^`\n]*`|\[[^\]\n]*\]"""
    r"""|\{\{ adapter\.quote\((?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')\) \}\})"""
)
#: A type as ``cast(null as ...)`` had it: words, a size, what is in ``<>``, ``[]``. No other
#: bracket, so that an expression an author wrote around the cast is not read as a type.
_TYPE = r"[A-Za-z_][\w ]*(?:\([\d, ]*\)[\w ]*)?(?:<[\w<>,: ()`]*>)?(?:\[\])*"
_NULL_COLUMN = rf"    cast\(null as {_TYPE}\) as {_COLUMN}"
_CATALOG = r"(?:, catalog_name='[^'\n]*')?"
_MART_CONFIG = rf"\{{\{{ config\(materialized='table'{_CATALOG}\) \}}\}}\n\n"
_STAGE_CONFIG = rf"\{{\{{ config\(materialized='(?:table|view)'{_CATALOG}\) \}}\}}\n\n"
_STAGE_TODO = r"    -- TODO: Add transformation logic for stage '[^\n]*'\n\n"
_UNWRITTEN = tuple(
    re.compile(
        r"-- Generated by fluid generate — do not edit manually\.\n"
        r"-- Regenerate with: fluid generate\n\n" + body
    )
    for body in (
        # An expose of a hybrid-reference build.
        _MART_CONFIG
        + rf"(?:select\n{_NULL_COLUMN}(?:,\n{_NULL_COLUMN})*\n\n"
        + r"|select\n    \*\n    -- TODO: Define output columns\n\n)"
        + rf"(?:from {_REF}\n(?:-- TODO: join \{{ ref\('[^'\n]*'\) \}}\n)*"
        + r"|-- TODO: Add source references\nfrom dual\n)"
        + r"\n-- TODO: Add transformation logic \(joins, aggregations, filters\)\n",
        # A stage that depends on another, and one that does not.
        _STAGE_CONFIG
        + rf"(?:-- depends on: {_REF}\n)+select\n    \*\n"
        + _STAGE_TODO
        + rf"from {_REF}\n",
        _STAGE_CONFIG + r"select\n    \*\n" + _STAGE_TODO + r"-- TODO: Add source references\n",
        # A stage of a forged model for which there was no SQL.
        _STAGE_CONFIG + r"-- TODO: AI could not generate SQL for stage '[^\n]*'\nselect 1\n",
    )
)


def unwritten_models(project: Path) -> List[Path]:
    """The models of ``project`` that an earlier forge wrote and nobody has filled in."""
    return [
        path
        for path in sorted((project / "models").rglob("*.sql"))
        if any(pattern.fullmatch(_text(path)) for pattern in _UNWRITTEN)
    ]


#: Every place a Jinja comment, or an expression or statement, may start.
_COMMENT_STARTS = re.compile(r"(?=\{#)")
_BLOCK_STARTS = re.compile(r"(?=\{\{|\{%)")
_CLOSERS = {"{": "}}", "%": "%}", "#": "#}"}
_REF_CALL = re.compile(r"""\bref\s*\(\s*(?:['"][^'"]*['"]\s*,\s*)?['"]([^'"]+)['"]""")
#: ``enabled`` given to ``config(...)``, as an argument or as a key of a dict.
_ENABLED_ARGUMENT = re.compile(
    r"""\bconfig\s*\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*?(?:\benabled\s*=|['"]\+?enabled['"]\s*:)"""
)


def surely_built(project: Path, models: List[Path], selectors: List[str]) -> List[Path]:
    """Those of ``models`` that a run with ``selectors`` builds, as far as the files tell
    without dbt: all of them without a selection, else those it names, with what they build
    on for a leading ``+`` and what builds on them for a trailing one. None where the project
    has a setting that can leave a model out: only dbt knows then."""
    if _can_leave_a_model_out(project):
        return []
    if not selectors:
        return models
    chosen = _selected(project, selectors)
    return [path for path in models if path.stem in chosen]


def _can_leave_a_model_out(project: Path) -> bool:
    """Whether the project sets ``enabled``, as a key of its YAML or an argument of a model's
    ``config()``, or has selectors of its own; also where a file cannot be read as YAML."""
    if (project / "selectors.yml").exists():
        return True
    for path in [project / "dbt_project.yml", *(project / "models").rglob("*.y*ml")]:
        try:
            document = yaml.safe_load(_text(path))
        except (yaml.YAMLError, LookupError, TypeError, ValueError, RecursionError):
            return True
        if _has_an_enabled_key(document):
            return True
    return any(
        _ENABLED_ARGUMENT.search(_without_comments(_text(path)))
        for path in (project / "models").rglob("*")
        if path.suffix in (".sql", ".py")
    )


def _has_an_enabled_key(document: Any) -> bool:
    todo, seen = [document], set()
    while todo:
        node = todo.pop()
        if id(node) in seen:  # an alias of YAML can hold itself
            continue
        seen.add(id(node))
        if isinstance(node, dict):
            if any(str(key).lstrip("+") == "enabled" for key in node):
                return True
            todo.extend(node.values())
        elif isinstance(node, list):
            todo.extend(node)
    return False


def _spans(text: str, starts: "re.Pattern[str]") -> Iterator[Tuple[int, int]]:
    """``(start, end)`` of each block of ``text`` that opens at one of ``starts``, ended by the
    first closer after it. In one pass: an opener whose closer never comes is not looked for
    again, where a lazy pattern searches to the end of the text from each of them."""
    unclosed: Set[str] = set()
    end = 0
    for found in starts.finditer(text):
        at = found.start()
        closer = _CLOSERS[text[at + 1]]
        if at < end or closer in unclosed:
            continue
        close = text.find(closer, at + 2)
        if close < 0:
            unclosed.add(closer)
            continue
        end = close + 2
        yield at, end


def _without_comments(text: str) -> str:
    kept: List[str] = []
    last = 0
    for at, end in _spans(text, _COMMENT_STARTS):
        kept.append(text[last:at])
        last = end
    return "".join([*kept, text[last:]])


def _jinja_blocks(text: str) -> Iterator[str]:
    return (text[at:end] for at, end in _spans(text, _BLOCK_STARTS))


def _selected(project: Path, selectors: List[str]) -> Set[str]:
    """The model files, by name, that ``selectors`` choose, following ``ref()``."""
    files = {path.stem: path for path in (project / "models").rglob("*.sql")}

    def named(name: str) -> Set[str]:
        return {stem for stem in files if name in (stem, _VERSION.sub("", stem))}

    builds_on: Dict[str, Set[str]] = {}
    used_by: Dict[str, Set[str]] = {}
    for stem, path in files.items():
        text = _without_comments(_text(path))
        # Jinja runs inside a comment of SQL too, so a ref there counts; a bare one does not.
        refs = (ref for block in _jinja_blocks(text) for ref in _REF_CALL.findall(block))
        builds_on[stem] = {found for ref in refs for found in named(ref)}
        for other in builds_on[stem]:
            used_by.setdefault(other, set()).add(stem)
    chosen: Set[str] = set()
    for selector in selectors:
        start = named(selector.strip("+@"))
        chosen |= start
        if selector.startswith("+"):
            chosen |= _reach(start, builds_on)
        if selector.endswith("+"):
            chosen |= _reach(start, used_by)
        if selector.startswith("@"):
            chosen |= _reach(_reach(start, used_by), builds_on)
    return chosen


def _reach(start: Set[str], following: Mapping[str, Set[str]]) -> Set[str]:
    found, todo = set(start), list(start)
    while todo:
        for name in following.get(todo.pop(), ()):
            if name not in found:
                found.add(name)
                todo.append(name)
    return found


def unwritten_refusal(project: Path, models: List[Path]) -> str:
    """Why dbt must not build ``models``, unwritten ones of an earlier forge."""
    shown = ", ".join(path.relative_to(project).as_posix() for path in models[:5])
    if len(models) > 5:
        shown += f" and {len(models) - 5} more"
    one = len(models) == 1
    return (
        f"{shown} {'is a placeholder' if one else 'each is a placeholder'} that an earlier "
        "forge-cli wrote, and nobody has written its SQL. dbt would replace the table with what "
        "the placeholder selects (rows of NULLs, one row, none, or those of another model). "
        "Write the model's SQL and delete its TODO lines. A project that you generate again holds "
        "new placeholders only, and they stop too where the table has rows."
    )


def refuse_unwritten_models(
    project: Path,
    selectors: List[str],
    models_of_run: Optional[Callable[[], List[Mapping[str, Any]]]],
) -> None:
    """Stop a dbt run that would build a model an earlier forge wrote and nobody has filled
    in, on every warehouse. ``models_of_run`` asks dbt what the run selects; it is called only
    when there is such a file, and is ``None`` where dbt must not start."""
    found = unwritten_models(project)
    if not found:
        return
    if models_of_run is None:
        built = surely_built(project, found, selectors)
    else:
        try:
            listed = models_of_run()
        except DbtListError as exc:
            raise UntiedModelError(
                f"{unwritten_refusal(project, found)} Whether this run builds it, dbt "
                f"has to say, and it did not: {exc}."
            ) from exc
        run = set()
        for model in listed:
            config = model.get("config")
            if not (isinstance(config, Mapping) and config.get("materialized") == "ephemeral"):
                run.add(Path(str(model.get("original_file_path"))).as_posix())
        built = [path for path in found if path.relative_to(project).as_posix() in run]
    if built:
        raise UntiedModelError(unwritten_refusal(project, built))
    if models_of_run is None:
        logger.warning("dbt_unwritten_models: %s", unwritten_refusal(project, found))


def refuse_profile_of_another_warehouse(
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    project: Path,
    profiles: Path,
    output: Mapping[str, Any],
    *,
    source: Optional[ContractSource] = None,
) -> None:
    """Stop a dbt run whose ``profiles.yml``, written by forge into the project, does not target
    the warehouse of the build. An earlier forge wrote it for the contract's first expose (a
    DuckDB one where that is a topic), or the contract has changed since. ``output`` is the entry
    dbt reads from it. A profile without forge's header is the author's own, and so is a target
    of an adapter that forge writes none for. A build that names no warehouse and writes none, such
    as one that writes files, is not judged."""
    from .profiles import _HEADER

    named = dbt_engine_adapter(get_build_engine(build))
    wanted = adapter_for_build(build, contract)
    found = str(output.get("type") or "").strip().lower()
    if (
        not (
            named == wanted
            or (named is None and declared_platform(build) in WAREHOUSE_PLATFORMS)
            or (named is None and written_warehouses(build, contract))
        )
        or wanted == found
        or wanted not in WAREHOUSE_PLATFORMS
        or found not in PROFILE_TARGET_ADAPTERS
        or not _starts_with(profiles / "profiles.yml", _HEADER)
    ):
        return
    source = source or ContractSource()
    index = source.place(build.get("id"), _build_position(build, contract))
    overlay = ", in an overlay if only this machine uses it" if found == "duckdb" else ""
    if named is None:
        way = f"set builds[{index}].execution.runtime.platform to {PLATFORM_OF_WAREHOUSE[found]}"
        way += f"{overlay}."
    else:  # the engine names the adapter, and a platform does not change it
        way = f"set builds[{index}].engine to dbt-{found}{overlay}, or name the folder of a "
        way += "profile of your own in DBT_PROFILES_DIR."
    raise UntiedModelError(
        f"build {build.get('id')!r} writes to {wanted}, but the profiles.yml of its dbt project "
        f"targets {found}, so its rows would land there. dbt did not run. Keep the SQL of its "
        "models, generate the project again in the folder of the contract with "
        f"{source.generate_again(project, index)}, and put the SQL back. If the profile is right, "
        + way
    )


def _judge(
    project: Path,
    wanted: _Wanted,
    name: str,
    models: List[Mapping[str, Any]],
    source: Optional[ContractSource],
) -> None:
    """Stop unless a filled-in model among ``models`` builds the table, or none of them is
    called ``name``: the run then does not write it."""
    other: Optional[str] = None
    other_place = False
    for model in models:
        path = str(model.get("original_file_path") or "")
        if _is_empty_mart(_text(project / path)):
            continue
        config = model.get("config")
        kind = config.get("materialized") if isinstance(config, Mapping) else None
        if kind == "ephemeral":
            continue
        shown, built = path or model.get("name"), _built_table(model, wanted.warehouse)
        if _is_it(built, wanted) and kind in _TAKES_THE_PLACE:
            other = (
                f"dbt builds {shown} as a {kind}, which takes the place of the table and of them"
            )
            break
        if _is_it(built, wanted):
            if wanted.warehouse == _BIGQUERY and not wanted.table[0]:
                raise UntiedModelError(
                    f"exposes[{wanted.expose_id}] is the BigQuery table "
                    f"{'.'.join(wanted.table[1:])}, which has {wanted.guard}. Its binding.location "
                    f"names no project, and neither does the environment ({', '.join(TOFU_PROJECT_ENV)}), "
                    f"so it is not known whether that is the table dbt builds, {'.'.join(built)}. "
                    "dbt did not run. Set binding.location.project."
                )
            return
        if other is None and name in _names(str(model.get("name")), wanted):
            where = ".".join(built) if built else "a table that dbt does not name"
            other = f"dbt builds {shown} as {where}, without them"
            other_place = built is not None and not _is_it((*built[:2], wanted.table[2]), wanted)
    if other is not None:
        raise UntiedModelError(_refusal(project, wanted, other, other_place, source))


def _tofu_project() -> str:
    """Where the module creates a table whose binding names no project."""
    return next((os.environ[name] for name in TOFU_PROJECT_ENV if os.environ.get(name)), "")


def _is_it(built: Optional[_Table], wanted: _Wanted) -> bool:
    """On BigQuery without a project in the binding or the environment, the rest is compared."""
    if built is not None and wanted.warehouse == _BIGQUERY and not wanted.table[0]:
        return built[1:] == wanted.table[1:]
    return built == wanted.table


def _shown(table: _Table) -> str:
    """Without the project that nothing names."""
    return ".".join(part for part in table if part)


def _refusal(
    project: Path,
    wanted: _Wanted,
    found: str,
    other_place: bool,
    source: Optional[ContractSource] = None,
) -> str:
    source = source or ContractSource()
    index = source.place(wanted.build_id, wanted.build_index)
    table = _shown(wanted.table)
    said = (
        f"exposes[{wanted.expose_id}] is the {wanted.warehouse} table {table}, which has "
        f"{wanted.guard}, but {found}. "
    )
    if other_place and wanted.warehouse == _DATABRICKS:
        return said + (
            "dbt puts a model in the catalog and schema of its profile unless the project names "
            f"others. Make that {'.'.join(wanted.table[:2])} for build {wanted.build_id!r} "
            f"({source.where(index)}): as catalog and schema in execution.runtime.resources of the "
            "build, from which forge writes profiles.yml, or in a profile of your own. Builds with "
            "tables in different schemas each need a repository of their own."
        )
    if wanted.warehouse == _BIGQUERY:
        return said + (
            "Build the model as a table, and take alias, schema, dataset, database and project out "
            "of its config(): the contract names the table. If the SQL sets none, look at what else "
            "names a table (a properties file, dbt_project.yml, a macro of the project), and at the "
            "project and dataset of profiles.yml and execution.runtime.resources for build "
            f"{wanted.build_id!r} ({source.where(index)}). A build fills one dataset: such tables in "
            "different datasets need a build each, with a repository of its own and its dataset in "
            "execution.runtime.resources."
        )
    return said + (
        f"{wanted.first}Keep the SQL of the models of build {wanted.build_id!r}, "
        "generate them again in the folder of the contract with "
        f"{source.generate_again(project, index)}, "
        "and put the SQL back, "
        "without an alias, a schema or a database, and as a table."
    )
