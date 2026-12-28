# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where a data vault or a dimensional model forged from a warehouse puts its tables.

Such a model describes NEW tables. They go beside the tables they are made of, so three things
hold for every contract with one:

* each expose names a table of its own, never one of the source;
* what holds those tables, the source's database and schema, exists already and belongs to
  somebody else. The contract says so in ``packaging.containers``: ``shared`` makes the module look
  it up and never create, change or take it over;
* Databricks refuses a ``packaging`` block, and its module owns the schema a table is in. There
  the tables go into a schema of the product's own, in the source's catalog.

A ``flat`` contract describes the source tables themselves and is not made here.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Set, Tuple

from fluid_build.copilot.schemas.stage_outputs import LogicalDraft

#: By catalog: the keys of ``binding.location`` that hold a table, as the platform's module reads
#: them, and the containers of ``packaging`` they stand for. A warehouse is the platform team's as
#: well: ``isolated``, the default beside a block, would create one as soon as a binding names it.
_HOLDERS: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {
    "snowflake": (("database", "schema"), ("database", "schema", "warehouse")),
    "bigquery": (("project", "dataset"), ("dataset",)),
    "dataplex": (("project", "dataset"), ("dataset",)),
    "glue": (("database",), ("database",)),
    "unity": (("database", "schema"), ()),
}


def free_name(name: str, taken: Set[str]) -> str:
    """``name``, or ``name`` with an ending where ``taken`` has it in any letter case. The answer
    is taken from now on."""
    while name.casefold() in taken:
        name = f"{name}_model"
    taken.add(name.casefold())
    return name


def leave_source_names(logical: LogicalDraft, source_tables: Iterable[str]) -> Dict[str, str]:
    """Rename each table of a data vault or a dimensional model that bears the name of one of
    ``source_tables``, and what refers to it. Returns the new names by the old ones.

    In the model and not in the binding alone: the DDL and the dbt project take their names from
    the model, and a dbt model that bears the source's name would replace the source table."""
    sources = {table.casefold() for table in source_tables}
    vault, star = logical.dv2, logical.dimensional
    named: List[Tuple[Any, str]] = []
    if vault is not None:
        named += [(hub, "hub_table_name") for hub in vault.hubs]
        named += [(link, "link_table_name") for link in vault.links]
        named += [(satellite, "satellite_table_name") for satellite in vault.satellites]
        named += [(pit, "pit_table_name") for pit in vault.pits]
        named += [(bridge, "bridge_table_name") for bridge in vault.bridges]
    if star is not None:
        named += [(table, "name") for table in (*star.facts, *star.dimensions)]
    # A new name is free of the sources and of every other table of the model: of two tables with
    # one name the model keeps the first.
    taken = sources | {getattr(artifact, field).casefold() for artifact, field in named}
    renamed: Dict[str, str] = {}
    for artifact, field in named:
        name = getattr(artifact, field)
        if name.casefold() in sources:
            renamed[name] = free_name(name, taken)
            setattr(artifact, field, renamed[name])

    def follow(artifacts: Iterable[Any], field: str) -> None:
        for artifact in artifacts:
            held = getattr(artifact, field)
            if isinstance(held, list):
                setattr(artifact, field, [renamed.get(name, name) for name in held])
            else:
                setattr(artifact, field, renamed.get(held, held))

    if vault is not None:
        follow(vault.links, "hubs_involved")
        follow([*vault.satellites, *vault.pits], "parent_hub")
        follow(vault.pits, "satellites")
        follow(vault.bridges, "source_links")
    if star is not None:
        follow([star], "conformed_dimensions")
        follow([star], "bridges")
        star.slowly_changing = {
            renamed.get(name, name): kind for name, kind in star.slowly_changing.items()
        }
    return renamed


class OwnTables:
    """The locations of one contract's own tables, each named once."""

    def __init__(self, summary: Mapping[str, Any], product: str) -> None:
        self._catalog = str(summary.get("source_catalog_name") or "").lower()
        self._keys, self._containers = _HOLDERS.get(self._catalog, ((), ()))
        self._product = product
        self._sources: Dict[str, Mapping[str, Any]] = summary.get("source_table_bindings") or {}
        homes = Counter(self._home(source) for source in self._sources.values())
        scope = (summary.get("source_database"), summary.get("source_schema"))
        self._usual = homes.most_common(1)[0][0] if homes else scope[: len(self._keys)]
        self._taken: Set[str] = {name.casefold() for name in self._sources}

    def _home(self, source: Mapping[str, Any]) -> Tuple[Any, ...]:
        return (source.get("database"), source.get("schema"))[: len(self._keys)]

    def location(self, name: str, source_tables: Sequence[str] = ()) -> Dict[str, str]:
        """``binding.location`` for the table ``name``, beside the first of ``source_tables`` that
        is known."""
        found = [
            self._sources[source.strip().lower()]
            for source in source_tables
            if source.strip().lower() in self._sources
        ]
        home = self._home(found[0]) if found else self._usual
        if self._catalog == "unity" and home[0]:
            home = (home[0], self._own_schema())
        table = free_name(name, self._taken)
        location = {key: str(part) for key, part in zip(self._keys, home, strict=True) if part}
        # The module quotes a name, and dbt does not, which Snowflake reads in upper case.
        location["table"] = table.upper() if self._catalog == "snowflake" else table
        return location

    def _own_schema(self) -> str:
        return free_name(
            self._product, {str(s.get("schema")).casefold() for s in self._sources.values()}
        )

    def packaging(self) -> Dict[str, Any]:
        """The ``packaging`` block: what holds the tables is shared, also where the catalog did not
        name it and somebody fills it in. Empty where the platform takes no block."""
        if not self._containers:
            return {}
        pool = "_".join(str(part) for part in self._usual if part).lower() or self._product
        return {
            "pool": "".join(c if c.isalnum() else "_" for c in pool)[:63],
            "containers": {container: "shared" for container in self._containers},
        }


def binding_notes(
    contract: Mapping[str, Any], summary: Mapping[str, Any], *, new_tables: bool
) -> List[str]:
    """What somebody has to know about the bindings of a contract forged from a warehouse.
    ``new_tables`` is false for the ``flat`` shape, which describes the source tables."""
    catalog = str(summary.get("source_catalog_name") or "").lower()
    if catalog not in _HOLDERS:
        return []
    keys = _HOLDERS[catalog][0]
    placed = [
        (str(expose.get("exposeId")), (expose.get("binding") or {}).get("location") or {})
        for expose in contract.get("exposes") or []
    ]
    notes = []
    builds = contract.get("builds") or [{}]
    runtime = (builds[0].get("execution") or {}).get("runtime") or {}
    if catalog == "unity" and builds[0].get("engine") == "dbt" and not runtime.get("platform"):
        notes.append(
            "say where dbt runs before you validate: builds[0].execution.runtime.platform is "
            "databricks (a Databricks job) or local (this machine)."
        )
    if not new_tables:
        if keys == ("project", "dataset"):
            notes.append(
                "this contract names a database and a schema, and BigQuery reads a project and a "
                "dataset: fluid apply would put the tables into a dataset called default, in the "
                "US. With the source's dataset in its place, fluid apply takes the source tables "
                "over."
            )
        return notes
    renamed = [
        f"{expose} as {location['table']}"
        for expose, location in placed
        if location.get("table") and str(location["table"]).casefold() != expose.casefold()
    ]
    if renamed:
        notes.append(
            f"a source table has the name already, so the contract binds {', '.join(renamed)}."
        )
    missing = sorted({key for _, location in placed for key in keys if not location.get(key)})
    if missing:
        notes.append(
            f"the catalog did not say where the tables go. Fill in binding.location "
            f"({', '.join(missing)}) of each expose before you apply."
        )
    return notes
