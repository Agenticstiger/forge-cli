# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The alias that makes a generated dbt model build the Databricks table its binding declares.

dbt names a relation after its model (``<model>_v<n>`` for a versioned one), and forge names the
model after the expose. The OpenTofu module puts the grants, tags and policies on
``binding.location.table``, so the model takes that name as its ``alias``. The catalog and the
schema stay those of the profile, or of the Databricks job.

dbt refuses a project in which two nodes build one relation, so the names of a project are chosen
together: a model whose table another node builds keeps dbt's own name. A warning says so, and a
table with a row filter or a column mask is refused: dbt would write its rows to a table without
them.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from pathlib import Path
from types import MappingProxyType
from typing import (
    AbstractSet,
    Any,
    Dict,
    FrozenSet,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Set,
    Tuple,
)

from fluid_build.util.contract import get_expose_contract, get_expose_id, get_exposes

logger = logging.getLogger(__name__)

#: The folders of a project that dbt builds relations from, and the files it reads there.
_FOLDERS = ("models", "seeds", "snapshots")
_SUFFIXES = frozenset({".sql", ".py", ".csv", ".yml", ".yaml"})
#: The properties file that forge writes, with the aliases of an earlier run.
_SCHEMA_YML = Path("models/marts/schema.yml")
#: The most characters of one file that are searched for a name.
_MOST_TEXT = 1_000_000

#: ``alias="x"`` in a ``config()``, ``alias: x`` in YAML, ``{% snapshot x %}``, and the names in a
#: YAML file that defines snapshots.
_ALIAS = re.compile(r"""\balias\b["']?\s*[:=]\s*["']?(\w+)""")
_SNAPSHOT_BLOCK = re.compile(r"\{%-?\s*snapshot\s+(\w+)")
_SNAPSHOTS_KEY = re.compile(r"^snapshots\s*:", re.MULTILINE)
_NAME_KEY = re.compile(r"""\bname\s*:\s*["']?(\w+)""")

#: Why a table gets no alias, and the way on (``databricks_dbt_names.NOT_PLAIN`` says the same).
_NOT_PLAIN = (
    "the name is not a plain one. Write binding.location.table plainly in the contract: letters, "
    "digits and _, no digit first"
)
_NO_MODEL = (
    "the project has no model named after the expose. Name the build with embedded SQL, or the "
    "last stage of a build with stages, after the expose"
)
_LAYOUT = (
    "the modelling layout has no model of that name. Name the table after the model that builds "
    "it, or generate without the modelling technique"
)
_TAKEN = (
    "another expose, model, seed or snapshot of the project uses that name, and dbt builds a name "
    "once. Rename one of them"
)
#: Said to a build that does not write the protected table and has a model of its name here.
_WITHOUT_THEM = (
    " That table has a row filter or a column mask, and a run of dbt in this folder would write the "
    "rows of the model to a table without them. If the model is that of another build, take it out "
    "of this folder and generate that build into a folder of its own."
)


class _Declared(NamedTuple):
    """The table of a Databricks expose."""

    #: As the contract has it.
    table: str
    #: The relations dbt builds without an alias, in lower case.
    own: FrozenSet[str]
    #: Whether the contract puts a row filter or a column mask on it.
    protected: bool


def _is_protected(expose: Mapping[str, Any], index: int) -> bool:
    """A policy the readers refuse counts: the apply refuses it too."""
    from fluid_build.iac.column_access import restrictions_for
    from fluid_build.iac.row_access import row_filters_for

    try:
        return bool(
            restrictions_for(expose, index, rule_per_principal=True)
            or row_filters_for(expose, index, dialect="databricks")
        )
    except Exception:  # noqa: BLE001 - malformed, so refused at apply; keep it protected
        return True


def _declared_tables(contract: Mapping[str, Any]) -> Dict[str, _Declared]:
    """The table of each Databricks expose that has one, by the expose's id."""
    from fluid_build.iac.provider_match import is_cloud

    found: Dict[str, _Declared] = {}
    for index, expose in enumerate(get_exposes(contract)):
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        location = binding.get("location") if isinstance(binding, Mapping) else None
        table = location.get("table") if isinstance(location, Mapping) else None
        expose_id = get_expose_id(expose) if table else None
        if not expose_id or not is_cloud(binding, "databricks"):
            continue
        name, version = str(expose_id).lower(), (get_expose_contract(expose) or {}).get("version")
        # dbt writes a dot in a version as "_", and may put a view of the model's name beside it.
        own = {name, f"{name}_v{version}".lower().replace(".", "_")} if version else {name}
        found[str(expose_id)] = _Declared(
            str(table).strip(), frozenset(own), _is_protected(expose, index)
        )
    return found


class Place(NamedTuple):
    """Where a contract declares a Databricks expose, as it is written there."""

    expose_id: str
    catalog: str
    schema: str
    table: str
    #: Whether the contract puts a row filter or a column mask on the table.
    protected: bool


def declared_places(contract: Mapping[str, Any], build: Mapping[str, Any]) -> List[Place]:
    """The place of each Databricks expose that a project generated for ``build`` has a model of.
    One without a catalog, a schema or a table is left out."""
    from fluid_build.iac.provider_match import is_cloud
    from fluid_build.util.contract import build_models_expose

    found = []
    for index, expose in enumerate(get_exposes(contract)):
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        location = binding.get("location") if isinstance(binding, Mapping) else None
        if not isinstance(location, Mapping) or not is_cloud(binding, "databricks"):
            continue
        expose_id = get_expose_id(expose)
        catalog, schema, table = (
            str(location.get(key) or "").strip() for key in ("database", "schema", "table")
        )
        if (
            isinstance(expose_id, str)
            and catalog
            and schema
            and table
            and build_models_expose(contract, build, expose_id)
        ):
            found.append(Place(expose_id, catalog, schema, table, _is_protected(expose, index)))
    return found


def names_on_disk(project: Optional[Path], written: AbstractSet[str]) -> FrozenSet[str]:
    """The names, in lower case, that the author's files in the folder ``project`` may give a
    relation: the name of each model, seed and snapshot file, each ``alias`` in SQL, Python or
    YAML, and each snapshot a file defines. The files of the models in ``written`` are left out,
    and so is forge's own schema.yml.

    The text is searched, not parsed, so a name may be found that dbt does not build. Then a
    model keeps its own name, with a warning; a name that is missed stops dbt."""
    if project is None:
        return frozenset()
    found: Set[str] = set()
    for folder in _FOLDERS:
        for path in sorted((project / folder).rglob("*")):
            if path.suffix not in _SUFFIXES or path == project / _SCHEMA_YML:
                continue
            node = path.suffix not in (".yml", ".yaml")
            if folder == "models" and node and path.stem in written:
                continue
            if node:
                found.add(path.stem)
            if path.suffix == ".csv":
                continue
            try:
                with path.open(encoding="utf-8", errors="replace") as handle:
                    text = handle.read(_MOST_TEXT)
            except OSError:
                continue
            found.update(_ALIAS.findall(text))
            found.update(_SNAPSHOT_BLOCK.findall(text))
            if not node and _SNAPSHOTS_KEY.search(text):
                found.update(_NAME_KEY.findall(text))
    return frozenset(name.lower() for name in found)


def databricks_aliases(
    contract: Mapping[str, Any],
    *,
    emitted_models: Optional[AbstractSet[str]],
    on_disk: AbstractSet[str] = frozenset(),
    elsewhere: AbstractSet[str] = frozenset(),
    left: AbstractSet[str] = frozenset(),
    misplaced: Mapping[str, str] = MappingProxyType({}),
    build: Optional[Mapping[str, Any]] = None,
) -> Dict[str, str]:
    """The alias of each model that needs one to build its declared Databricks table, by the
    expose's id, with a warning for each model that cannot take it, or a ``ValueError`` when the
    contract protects the table.

    ``emitted_models`` are the models of this project that forge knows (``None``: not told),
    ``on_disk`` what :func:`names_on_disk` found, and an expose in ``elsewhere`` has no model
    here. A model in ``left`` gets no alias, because only another build writes its table
    (``_table_writers``): that name stays taken, so that no other model gets it. Unity Catalog
    reads a name without regard to case and the module writes it in lower case, so the alias is
    in lower case too. A versioned model always needs one. A model in ``misplaced`` gets none:
    another expose has that name in another place, or the project builds in another place than the
    table is in (``profiles.misplaced_tables``). That stops only the ``build`` that writes the
    table: another one has no say in its place, and dbt is asked before the run."""
    from fluid_build.providers._sql_safety import validate_ident
    from fluid_build.util.contract import build_models_expose

    declared = _declared_tables(contract)
    aliases: Dict[str, str] = {}
    withheld = {declared.pop(expose_id)[0].lower() for expose_id in left & declared.keys()}
    for expose_id, (table, own, protected) in list(declared.items()):
        if expose_id in elsewhere:
            del declared[expose_id]
            continue
        if emitted_models is not None and expose_id not in emitted_models:
            del declared[expose_id]
            if table.lower() not in {name.lower() for name in emitted_models}:
                _not_aliased(expose_id, table, _NO_MODEL, protected)
            continue
        if own == {table.lower()}:
            continue
        if expose_id in misplaced:
            writes = build is None or build_models_expose(contract, build, expose_id)
            _not_aliased(expose_id, table, misplaced[expose_id], protected, stops=writes)
            continue
        try:
            aliases[expose_id] = validate_ident(table.lower())
        except ValueError:
            _not_aliased(expose_id, table, _NOT_PLAIN, protected)

    models = {name.lower() for name in emitted_models or () if name not in declared}
    fixed = models | on_disk | withheld
    while True:
        built = Counter(fixed)
        for expose_id, (_, own, _) in declared.items():
            built.update({aliases[expose_id]} if expose_id in aliases else own)
        taken = [expose_id for expose_id, alias in aliases.items() if built[alias] > 1]
        if not taken:
            return aliases
        for expose_id in taken:  # each goes back to its own name, which may be another's alias
            table, _, protected = declared[expose_id]
            _not_aliased(expose_id, table, _TAKEN, protected)
            del aliases[expose_id]


def warn_of_layout(
    contract: Mapping[str, Any],
    *,
    emitted_models: AbstractSet[str],
    elsewhere: AbstractSet[str] = frozenset(),
) -> None:
    """A modelling layout names its own models and writes its own schema.yml: warn for each
    declared table that none of them is named after, and refuse a protected one."""
    names = {name.lower() for name in emitted_models}
    for expose_id, (table, _, protected) in _declared_tables(contract).items():
        if expose_id not in elsewhere and table.lower() not in names:
            _not_aliased(expose_id, table, _LAYOUT, protected)


def _not_aliased(
    expose_id: str, table: str, why: str, protected: bool, *, stops: bool = True
) -> None:
    if protected and stops:
        raise ValueError(
            f"exposes[{expose_id}] is the Databricks table {table!r} with a row filter or a "
            f"column mask, and forge can give no dbt model that name: {why}. dbt would write its "
            "rows to a table without them."
        )
    logger.warning(
        "dbt_databricks_table_not_aliased: exposes[%s]: forge gives no dbt model the name of "
        "binding.location.table, %r, the table with the grants, tags and policies: %s.%s",
        expose_id,
        table,
        why,
        _WITHOUT_THEM if protected else "",
    )
