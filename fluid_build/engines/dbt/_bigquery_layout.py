# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the dbt model of a declared BigQuery table has to say to keep the table as declared: its
partitioning, clustering and the labels that name its product.

``fluid apply`` creates the table with the layout that the contract declares. dbt-bigquery
replaces a table in place only when the model's ``partition_by`` and ``cluster_by`` equal the
table's. Otherwise it drops the table and makes it again as the model says, so a model that names
no layout leaves a table without partitions, whose rows never expire. BigQuery cannot partition
an existing table, and the OpenTofu provider does not report partitions that are gone.

Which table a model fills is read from text. So the model gets a layout only where that is certain
(:class:`TableLayouts`), and a table that is left out is named in a warning. The model then says
what the module declares, read with the module's own functions
(``iac/providers/gcp_governance.py``, ``layout_for``; ``attribution``). A required column stays
required through the model's enforced contract (``schema_yml.py``, ``_contract_model``).

The model never names the partition expiry. One generated project can build in several
environments, whose contracts declare another one, and an expiry deletes rows. dbt leaves the table
without one, and ``fluid apply`` sets it back in place, also after a dbt build that it runs itself
(``cli/_apply_opentofu_engine.py``, ``bigquery_governance_after_dbt``)."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping, Set
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from fluid_build.util.contract import get_expose_contract, get_expose_id, get_exposes
from fluid_build.util.dbt_jinja import inert

logger = logging.getLogger(__name__)

_PLAIN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: GoogleSQL's reserved keywords ("Lexical structure and syntax"): a column of that name needs
#: quotes. sqlglot has the same list, and a test compares the two.
_RESERVED = frozenset(
    "all and any array as asc assert_rows_modified at between by case cast collate contains create "
    "cross cube current default define desc distinct else end enum escape except exclude exists "
    "extract false fetch following for from full group grouping groups hash having if ignore in "
    "inner intersect interval into is join lateral left like limit lookup merge natural new no not "
    "null nulls of on or order outer over partition preceding proto qualify range recursive respect "
    "right rollup rows select set some struct tablesample then to treat true unbounded union unnest "
    "using when where window with within".split()
)


_CONFIG = re.compile(r"\{\{-?\s*config\s*\((.*?)\)\s*-?\}\}", re.DOTALL)
_PLACE_KEY = re.compile(r"\b(?:alias|schema|database|project|dataset)\b['\"]?\s*[=:]")


def names_its_place(sql: str) -> bool:
    """Whether a model's SQL says itself which table, dataset or project it builds."""
    return any(_PLACE_KEY.search(config) for config in _CONFIG.findall(sql))


def needs_quotes(name: str) -> bool:
    return not _PLAIN_NAME.fullmatch(name) or name.lower() in _RESERVED


def no_contract_because(columns: Iterable[Any]) -> Optional[str]:
    """Why forge writes no dbt model contract over ``columns`` by default, or ``None``. A nested
    column has no type in the contract that dbt would find in the model's SQL."""
    from fluid_build.iac.providers.gcp import _bq_field

    for column in columns:
        if not isinstance(column, Mapping) or not column.get("name"):
            continue
        field = _bq_field(column)
        if field["type"] == "RECORD" or field["mode"] == "REPEATED":
            return f"column {column['name']!r} is nested, and forge does not write its type yet"
        if re.search(r"[`.\\\x00-\x1f]", str(column["name"])):
            return f"column {column['name']!r} cannot be quoted"
    return None


def requires(fields: Iterable[Mapping[str, Any]]) -> bool:
    """Whether the module makes one of these BigQuery fields, or one inside them, ``REQUIRED``. An
    array is ``REPEATED`` there."""
    return any(f.get("mode") == "REQUIRED" or requires(f.get("fields") or []) for f in fields)


def _product_labels(contract: Mapping[str, Any]) -> Dict[str, str]:
    """The labels that say whose table it is, as the module writes them. dbt writes the model's
    labels only. The others are not named here, because one project serves several environments:
    the next ``fluid apply`` puts them back."""
    from fluid_build.attribution.keys import ALWAYS_PRESENT_KEYS, tags_for

    labels = tags_for("gcp", contract, legacy=False)
    return {"managed_by": "fluid", **{k: labels[k] for k in ALWAYS_PRESENT_KEYS if k in labels}}


class _Table(NamedTuple):
    """A BigQuery table as one expose declares it."""

    expose_id: str
    name: str
    project: Optional[str]
    dataset: Optional[str]
    partition_field: Optional[str]
    partition_type: str
    clustering: Tuple[str, ...]
    #: By the time a row arrives: a retention without a partition column.
    by_arrival: bool
    #: Each column as the module writes it, without its description.
    columns: str
    required: bool
    #: Why the module refuses the layout, where it does.
    refused: str = ""

    @property
    def shape(self) -> Tuple[Any, ...]:
        return self[4:]

    @property
    def can_lose(self) -> bool:
        """Whether a rebuild that names nothing takes something from the table."""
        return bool(
            self.partition_field
            or self.clustering
            or self.by_arrival
            or self.required
            or self.refused
        )

    @property
    def place(self) -> str:
        return ".".join((self.project or "(no project)", self.dataset or "(no dataset)", self.name))


class TableLayouts:
    """Decides which model of one generated dbt project gets the layout of which declared BigQuery
    table. The ``schema.yml`` and the ``dbt_project.yml`` entries both come from here.

    A model gets one only when every expose of the contract that declares a table of its name
    declares the same layout and the same columns, and when one of them is in the project and the
    dataset that the project's profile names."""

    def __init__(
        self,
        contract: Dict[str, Any],
        build: Optional[Mapping[str, Any]],
        *,
        own_place: Set[str] = frozenset(),
    ) -> None:
        #: The models whose SQL names the table, dataset or project itself.
        self._own_place = own_place
        self._contract = contract
        self._build = dict(build or {})
        self._tables = _declared_tables(contract)
        #: The exposes whose table has its layout in a model, or that a warning named.
        self._settled: set = set()

    def config(self, model: str, *, expose_id: Optional[str] = None) -> Dict[str, Any]:
        """The dbt config of the model whose table is named ``model``, empty where it gets none.
        With ``expose_id``, the model is described by that expose, which then has to declare the
        table too.

        Raises ``ValueError`` for a layout that dbt cannot keep (:func:`_config_of`)."""
        found = [table for table in self._tables if table.name == model]
        if expose_id is not None and expose_id not in {table.expose_id for table in found}:
            return {}
        if not found:
            return {}
        if (expose_id or model) in self._own_place:
            self._leave_out(found, model, "its SQL names a table, dataset or project itself")
            return {}
        if len({table.shape for table in found}) > 1:
            self._leave_out(found, model, "they declare different layouts or columns")
            return {}
        if not any(self._in_the_profile_s_place(table) for table in found):
            places = " and ".join(dict.fromkeys(table.place for table in found))
            self._leave_out(
                found,
                model,
                f"it is not certain that dbt builds in {places}, because the profile takes its "
                "project or dataset from elsewhere",
            )
            return {}
        self._settled.update(table.expose_id for table in found)
        return {**_config_of(found[0]), "labels": _product_labels(self._contract)}

    def warn_of_the_rest(self, models: Set[str]) -> None:
        """Name each table that a model of ``models`` could fill, by its name, and that no model
        got the layout of. The name of a table can be known only when it is read
        (``{{ env.TABLE }}``): then the model of the expose could fill it."""
        for table in self._tables:
            templated = any(mark in table.name for mark in ("{", "$"))
            model = table.expose_id if templated else table.name
            if model in models:
                self._leave_out([table], model, "no generated model is certain to fill it")

    def _leave_out(self, tables: List[_Table], model: str, why: str) -> None:
        new = [table for table in tables if table.expose_id not in self._settled]
        self._settled.update(table.expose_id for table in tables)
        if not any(table.can_lose for table in new):
            return
        logger.warning(
            "dbt_bigquery_layout_skipped: exposes %s declare a BigQuery table that the dbt model "
            "%r could fill, and the model names none of its partitions, clustering and required "
            "columns: %s. If dbt builds that table, a full build makes it again without them.",
            ", ".join(sorted(repr(table.expose_id) for table in tables)),
            model,
            why,
        )

    def _in_the_profile_s_place(self, table: _Table) -> bool:
        from fluid_build._gcp_project import DBT_PROJECT_ENV, TOFU_PROJECT_ENV

        from .profiles import _env_vars, _jinja_value, resolve_project_expr, resolve_schema_expr

        if not table.dataset or table.dataset != resolve_schema_expr(self._contract, self._build):
            return False
        chosen = resolve_project_expr(self._contract, self._build)
        if table.project:
            certain = [*_env_vars((DBT_PROJECT_ENV,)), _jinja_value(table.project)]
            return chosen == "{{ " + " or ".join(certain) + " }}"
        # OpenTofu creates a table without a project in the one that these variables name.
        return chosen.startswith(
            "{{ " + " or ".join(_env_vars((DBT_PROJECT_ENV, *TOFU_PROJECT_ENV)))
        )


def _declared_tables(contract: Mapping[str, Any]) -> List[_Table]:
    from fluid_build.iac.providers.gcp import _bq_fields, bigquery_table_name
    from fluid_build.iac.providers.gcp_governance import (
        BqLayout,
        _declared_columns,
        layout_for,
        retention_for,
    )

    from .profiles import contract_jinja

    tables = []
    for index, expose in enumerate(get_exposes(contract)):
        name = bigquery_table_name(expose) if isinstance(expose, Mapping) else None
        if not name or not isinstance(name, str):
            continue
        location = (expose.get("binding") or {}).get("location")
        location = location if isinstance(location, Mapping) else {}
        refused, layout, retention = "", BqLayout(), None
        try:
            layout, retention = layout_for(expose, index), retention_for(expose, index)
        except ValueError as exc:  # said only for a table that a model of this project fills
            refused = str(exc)
        schema = [
            column
            for column in (get_expose_contract(expose) or {}).get("schema") or []
            if isinstance(column, Mapping)
        ]
        fields = _bq_fields(schema)
        field = layout.partition_field
        tables.append(
            _Table(
                expose_id=str(get_expose_id(expose)),
                name=name,
                project=contract_jinja(location.get("project"))[0],
                dataset=contract_jinja(location.get("dataset"))[0],
                partition_field=field,
                partition_type=_type_of(_declared_columns(expose)[field]) if field else "",
                clustering=tuple(layout.clustering),
                by_arrival=retention is not None and not field,
                columns=json.dumps(_without_descriptions(fields), sort_keys=True),
                required=requires(fields),
                refused=refused,
            )
        )
    return tables


def _type_of(column: Mapping[str, Any]) -> str:
    from fluid_build.iac.providers.gcp import _bq_type

    return _bq_type(column.get("type")).lower()


def _without_descriptions(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _without_descriptions(v) for k, v in value.items() if k != "description"}
    if isinstance(value, list):
        return [_without_descriptions(each) for each in value]
    return value


def _config_of(table: _Table) -> Dict[str, Any]:
    """The dbt config for the layout of ``table``.

    Raises ``ValueError`` for what the module refuses, for a retention without a partition column
    (that table is partitioned by ingestion time, which dbt-bigquery never replaces in place,
    whatever its model says), and for a column that dbt-bigquery would have to quote."""
    from fluid_build.iac.providers.gcp_governance import PARTITION_TYPE

    if table.refused:
        raise ValueError(table.refused)
    config: Dict[str, Any] = {}
    if table.partition_field:
        config["partition_by"] = {
            "field": table.partition_field,
            "data_type": table.partition_type,
            "granularity": PARTITION_TYPE.lower(),
        }
    elif table.by_arrival:
        raise ValueError(
            f"exposes[{table.expose_id}].lifecycle expires the rows of a BigQuery table that a "
            "dbt model builds, and binding.location.partitionBy names no column. The table is "
            "then partitioned by ingestion time, which dbt cannot keep: it would drop the table "
            "and make it again without partitions, and no row would expire. Name one DATE, "
            "TIMESTAMP or DATETIME column in binding.location.partitionBy, or drop expire: true. "
            "With a column, rows expire by its date. Partitions cannot be changed, so an existing "
            "table has to be made again: copy it first."
        )
    for name in filter(None, (table.partition_field, *table.clustering)):
        if needs_quotes(name):
            raise ValueError(
                f"exposes[{table.expose_id}] partitions or clusters a BigQuery table that a dbt "
                f"model builds by the column {name!r}. dbt writes the name into its SQL without "
                "quotes, and BigQuery reads this one only with quotes. Use a column with a plain "
                "name (letters, digits and _, no digit first, no reserved word)."
            )
    if table.clustering:
        config["cluster_by"] = list(table.clustering)
    return config


def layout_pins(
    contract: Dict[str, Any],
    *,
    build: Mapping[str, Any],
    written: Set[str],
    beside: Set[str],
    own_place: Set[str] = frozenset(),
) -> Dict[str, Dict[str, Any]]:
    """For a modelling layout, which writes its own ``schema.yml``: the ``dbt_project.yml`` config
    of each model in ``written`` that fills a declared BigQuery table, by the model's name. The
    models in ``beside`` lie in the same folder and are not of this run."""
    layouts = TableLayouts(contract, build, own_place=own_place)
    pins: Dict[str, Dict[str, Any]] = {}
    for table in layouts._tables:
        if table.name not in written or table.name in pins:
            continue
        # dbt renders this file as Jinja, so contract text is written as text it never runs.
        config = inert(layouts.config(table.name))
        if not config:
            continue
        pins[table.name] = {f"+{key}": value for key, value in config.items()}
        if table.required:
            logger.warning(
                "dbt_model_contract_skipped: the modelling layout writes the schema.yml of model "
                "%r, so forge adds no contract to it (expose %r). A rebuild by dbt makes the "
                "required columns of the BigQuery table optional, and the next fluid apply then "
                "stops, because it would have to replace the table.",
                table.name,
                table.expose_id,
            )
    layouts.warn_of_the_rest({*written, *beside})
    return pins
