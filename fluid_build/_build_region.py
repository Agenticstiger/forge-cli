# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The regions a build itself names, and what each decides, in one place.

Most builds write where the bindings of their outputs say. Some name a region of their own, which
the engine takes before any binding. The runners read it here, and so does the sovereignty check
(:func:`build_places`), so the two cannot name different places.

=================  ===============================================  =============================
engine             setting                                          decides
=================  ===============================================  =============================
dbt on BigQuery    ``execution.runtime.resources.location``         where data goes: dbt creates a
                                                                    missing dataset there
dbt on Athena      ``resources.region``, ``region_name``            where data goes (Glue tables)
dbt on Glue        ``resources.region``                             where the job runs, and data
dbt on Redshift    ``resources.region``                             where data goes: the driver
                                                                    looks up the host there. With
                                                                    ``REDSHIFT_HOST`` or a
                                                                    password neither, not asked
Meltano            ``target_config``                                where data goes
Airbyte            ``destination_config``                           where data goes
Kafka Connect      ``sink_connector_config``,                       where data goes
                   ``iceberg_catalog_overrides``
Debezium           ``server.sink.config``, and in ``extra_config``  where data goes
                   the schema history and the offsets
dlt on BigQuery    none of the build: dlt's own ``location``, as    where data goes, not asked:
                   ``DESTINATION__BIGQUERY__LOCATION`` or in its    only the binding is, which
                   files, then the binding, then ``LOCATION``, and  comes second here
                   the US
DuckDB             ``connection.s3.region``                         neither, not asked: how a
                                                                    bucket that is there is
                                                                    addressed
=================  ===============================================  =============================

The four with raw settings take what their connectors take, so no list of names is whole, and a name
alone does not tell: a column may be called ``sales_region``. Name and value decide together
(:func:`_settings_in`). A setting counts whether or not the build's deployment mode sends it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Collection, Mapping
from typing import Any, NamedTuple, Optional

from fluid_build._gcp_project import DEFAULT_LOCATION, GCP_REGION_ENV
from fluid_build.util.contract import get_expose_id

RESOURCES = "execution.runtime.resources"

#: What a finding calls the location dbt takes where nothing names one.
BIGQUERY_DEFAULT = "BigQuery's default location"

#: The keys of ``resources`` this module reads. None of them is a credential.
_RESOURCE_KEYS = (
    "location",
    "region",
    "region_name",
    "workgroup",
    "serverless_work_group",
    "cluster_id",
)

_ATHENA = frozenset({"athena", "aws-athena"})
_GLUE = frozenset({"glue", "aws-glue"})
_REDSHIFT = frozenset({"aws", "redshift"})
_BIGQUERY = frozenset({"gcp", "bigquery"})

#: ``engine -> the blocks of properties.<engine>`` that go to the connector that writes.
_TARGET_SETTINGS: Mapping[str, tuple[tuple[str, ...], ...]] = {
    "meltano": (("target_config",),),
    "airbyte": (("destination_config",),),
    "kafka-connect": (("sink_connector_config",), ("iceberg_catalog_overrides",)),
    "debezium": (("server", "sink", "config"),),
}

#: ``gcp.bigquery.location``, ``awsRegion`` and ``s3_bucket_region`` as their words.
_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_PLACE_WORDS = frozenset({"region", "regions", "location"})
#: With one of these a setting names no place: a signature or a sign-in is made for the region, or
#: it is the name of a tag, which the user chose.
_NO_PLACE_WORDS = frozenset({"signing", "sts", "tag", "tags", "label", "labels"})
#: Settings that shape records. A name in them is a column's or a table's.
_RECORD_SETTINGS = ("stream_maps", "stream_map_config", "transforms", "predicates", "iceberg.table")
#: Where the schema history and the offsets of a Debezium connector go, in its ``extra_config``.
_DEBEZIUM_STORES = ("schema.history.internal.", "offset.storage.")
_PLAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]*")

#: Where :func:`placement_view <fluid_build.policy.sovereignty.placement_view>` keeps what
#: :func:`build_views` read. No contract has the key: the schema admits no other.
VIEW_KEY = "buildRegions"


class Named(NamedTuple):
    """A region, and what names it: a setting of the build, or a variable the engine takes
    where the build has none. ``region`` is what the contract holds, of whatever type."""

    region: Any
    setting: str
    by_build: bool = True
    #: Whether the setting can name nothing but a region.
    only: bool = True


class BuildPlace(NamedTuple):
    """A place a build names, as a finding calls it."""

    where: str
    region: str
    build_id: str
    setting: str
    by_build: bool


def _first(
    resources: Mapping[str, Any], keys: Collection[str], variables: Collection[str]
) -> Optional[Named]:
    for key in keys:
        if resources.get(key):
            return Named(resources[key], f"{RESOURCES}.{key}")
    for name in variables:
        if os.getenv(name):
            return Named(os.environ[name], name, by_build=False)
    return None


def athena_region(resources: Mapping[str, Any]) -> Optional[Named]:
    return _first(resources, ("region", "region_name"), ("AWS_REGION", "AWS_DEFAULT_REGION"))


def glue_region(resources: Mapping[str, Any]) -> Optional[Named]:
    return _first(resources, ("region",), ("AWS_REGION", "AWS_DEFAULT_REGION"))


def redshift_region(resources: Mapping[str, Any]) -> Optional[Named]:
    return _first(resources, ("region",), ("REDSHIFT_REGION", "AWS_REGION"))


def redshift_workgroup(resources: Mapping[str, Any]) -> Any:
    return (
        resources.get("workgroup")
        or resources.get("serverless_work_group")
        or os.getenv("REDSHIFT_SERVERLESS_WORKGROUP")
    )


def redshift_uses_iam(resources: Mapping[str, Any]) -> bool:
    signed_in = (
        os.getenv("REDSHIFT_IAM_PROFILE")
        or os.getenv("AWS_PROFILE")
        or os.getenv("REDSHIFT_USE_IAM")
    )
    cluster = resources.get("cluster_id") or os.getenv("REDSHIFT_CLUSTER_ID")
    return bool(signed_in) and bool(cluster or redshift_workgroup(resources))


def _redshift_place(resources: Mapping[str, Any]) -> Optional[Named]:
    """The region the host is in, where nothing names one: the profile makes a serverless host of
    it, and the driver looks up the one of a cluster or a workgroup there. ``REDSHIFT_HOST`` names
    the host whole, and the region then says only where the sign-in is asked for."""
    looked_up = not os.getenv("REDSHIFT_HOST") and redshift_uses_iam(resources)
    return redshift_region(resources) if looked_up else None


def bigquery_location(resources: Mapping[str, Any], *, placed: bool = False) -> Optional[Named]:
    """The location a build names, else the variable dbt takes, else its default. ``placed`` says
    that the bindings place its datasets: dbt then runs there, and takes neither."""
    found = _first(resources, ("location",), () if placed else (GCP_REGION_ENV,))
    if found or placed:
        return found
    return Named(DEFAULT_LOCATION, BIGQUERY_DEFAULT, by_build=False)


def meltano_location(target_config: Mapping[str, Any]) -> Any:
    """The location a build gives the BigQuery target, before that of the binding."""
    return target_config.get("location")


def build_name(contract: Mapping[str, Any], build: Any) -> str:
    """What a finding calls ``build``, one of ``contract``: its id, or its place in the list."""
    if build.get("id"):
        return str(build["id"])
    index = next(i for i, other in enumerate(contract["builds"]) if other is build)
    return f"builds[{index}]"


def build_views(contract: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What :func:`build_places` reads of each build that forge-cli runs: the names above and
    nothing beside them, because a caller fills it in from the environment."""
    from fluid_build.util.contract import is_externally_run_build

    views = []
    builds = contract.get("builds")
    for build in builds if isinstance(builds, list) else []:
        if not isinstance(build, Mapping) or is_externally_run_build(build):
            continue
        engine = str(build.get("engine") or "").strip().lower()
        view: dict[str, Any] = {"id": build_name(contract, build), "engine": engine}
        outputs = _outputs(contract, build)
        if engine == "dbt" or engine.startswith("dbt-"):
            runtime = _block(build, "execution", "runtime")
            given = _block(runtime, "resources")
            view["platform"] = str(runtime.get("platform") or "local").strip().lower()
            view["resources"] = {key: given[key] for key in _RESOURCE_KEYS if given.get(key)}
            if view["platform"] in _BIGQUERY:
                view["placed"] = _bindings_place_its_datasets(contract, build)
            elif view["platform"] == "local" and _generated_for_bigquery(contract, build, engine):
                view["adapter"] = "bigquery"
        elif engine in _TARGET_SETTINGS:
            view["settings"] = _loader_settings(engine, build, outputs)
            if not view["settings"]:
                continue
        else:
            continue
        view["outputs"] = [str(get_expose_id(expose)) for expose in outputs]
        views.append(view)
    return views


def _generated_for_bigquery(
    contract: Mapping[str, Any], build: Mapping[str, Any], engine: str
) -> bool:
    """Whether the project ``fluid generate`` writes for a build on no warehouse of its own is one
    of dbt-bigquery: its engine says so or, where it names no platform, the bindings. Inline SQL
    has no project, whatever its engine is called: it runs in DuckDB on this machine."""
    from fluid_build.build_runners.base import is_embedded_sql_build
    from fluid_build.util.dbt_engine import adapter_for_build

    pattern, properties = str(build.get("pattern") or ""), dict(_block(build, "properties"))
    if is_embedded_sql_build({"engine": engine, "pattern": pattern, "properties": properties}):
        return False
    exposes = contract.get("exposes")
    readable = contract if isinstance(exposes, list) else {**contract, "exposes": []}
    return adapter_for_build(build, readable) == "bigquery"


def _bindings_place_its_datasets(contract: Mapping[str, Any], build: Mapping[str, Any]) -> bool:
    """Whether dbt on BigQuery finds its location in the bindings, as its profile looks it up."""
    from fluid_build._gcp_project import SeveralLocations, datasets_of_the_build, location_of

    if not isinstance(contract.get("exposes"), list):
        return False
    try:
        return bool(location_of(datasets_of_the_build(contract, build, str)))
    except SeveralLocations:  # the run refuses it
        return True


def _outputs(contract: Mapping[str, Any], build: Mapping[str, Any]) -> list[dict[str, Any]]:
    from fluid_build.util.contract import BuildOutputsError, build_output_exposes

    if not isinstance(contract.get("exposes"), list):
        return []
    try:
        return build_output_exposes(contract, build)
    except BuildOutputsError:  # the run refuses it
        return []


def _loader_settings(
    engine: str, build: Mapping[str, Any], outputs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The settings that may name a region (:func:`_settings_in`) among those the build of
    ``engine`` has for the connector that writes."""
    own = _block(build, "properties", engine)
    found: list[dict[str, Any]] = []
    for path in _TARGET_SETTINGS[engine]:
        bigquery = any(_is_bigquery(expose) for expose in outputs)
        if engine == "debezium":
            bigquery = str(_block(own, *path[:-1]).get("type")).startswith("bigquery")
        found += _settings_in(_block(own, *path), ".".join(path), bigquery=bigquery)
    if engine == "debezium":
        extra = _block(own, "extra_config")
        stores = {k: v for k, v in extra.items() if str(k).startswith(_DEBEZIUM_STORES)}
        found += _settings_in(stores, "extra_config")
    return [{**each, "setting": f"properties.{engine}.{each['setting']}"} for each in found]


def _settings_in(settings: Any, name: str, *, bigquery: bool = False) -> list[dict[str, Any]]:
    """Each setting below ``name`` whose name holds the word region or location. ``only`` says it
    can name nothing else: its value then counts whatever it is, so that ``strict`` refuses one
    nobody knows. Any other counts when its value is a region the tables know."""
    found: list[dict[str, Any]] = []

    def walk(value: Any, path: tuple[str, ...]) -> None:
        if isinstance(value, Mapping):
            for key, below in value.items():
                if not path and f"{key}.".startswith(tuple(f"{r}." for r in _RECORD_SETTINGS)):
                    continue
                walk(below, (*path, str(key)))
        elif isinstance(value, list):
            for each in value:
                walk(each, path)
        elif value and isinstance(value, str):
            words = [word.lower() for key in path for word in _WORDS.findall(key)]
            if not _PLACE_WORDS & set(words) or _NO_PLACE_WORDS & set(words):
                return
            ends = words[-1] == "region" or words[-2:] in (
                *(["region", "name"], ["bigquery", "location"], ["dataset", "location"]),
            )
            only = ends or (bigquery and words == ["location"])
            found.append({"setting": ".".join((name, *path)), "region": value, "only": only})

    walk(settings, ())
    return found


def _block(value: Any, *keys: str) -> Mapping[str, Any]:
    for key in keys:
        value = value.get(key) if isinstance(value, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def _is_bigquery(expose: Mapping[str, Any]) -> bool:
    binding = _block(expose, "binding")
    on_it = str(binding.get("platform") or "").strip().lower() in _BIGQUERY
    return on_it or str(binding.get("format") or "").lower().startswith("bigquery_")


def _named(view: Mapping[str, Any]) -> list[Named]:
    """The regions the build of ``view`` runs with that are places."""
    if "settings" in view:
        return [Named(s["region"], s["setting"], only=s["only"]) for s in view["settings"]]
    resources = view.get("resources") or {}
    platform = str(view.get("platform"))
    # A generated project of dbt-bigquery gets it without a platform too, but no variable. Any other
    # platform decides the profile, whatever the engine is called.
    generated = view.get("adapter") == "bigquery"
    if platform in _BIGQUERY or generated:
        found = bigquery_location(resources, placed=generated or bool(view.get("placed")))
    elif platform in _ATHENA:
        found = athena_region(resources)
    elif platform in _GLUE:
        found = glue_region(resources)
    elif platform in _REDSHIFT:
        found = _redshift_place(resources)
    else:
        found = None
    return [found] if found else []


def build_places(
    contract: Mapping[str, Any],
    bound: Mapping[str, Optional[str]],
    *,
    known: Callable[[str], bool],
    builds: Optional[Collection[str]] = None,
    own_profile: Collection[str] = (),
    by_variables: bool = False,
    as_written: bool = False,
) -> list[BuildPlace]:
    """Each place a build names that no binding of its outputs says already.

    ``contract`` is one, as it is written, or its placement view, which is filled in from the
    environment. ``bound`` is the region of each expose as the policy compares it, and ``known``
    says whether a text is a region that the policy's tables have. ``builds`` are the names
    (:func:`build_name`) of the ones that run, ``None`` for all. ``by_variables`` counts the
    variable an engine takes where the build names nothing too: only the shell that runs the build
    has it. A build in ``own_profile`` is left out of that, because
    dbt reads a profile there that forge-cli did not write. ``as_written`` gives the text of the
    contract, for a finding, and leaves out nothing."""
    views = contract.get(VIEW_KEY)
    out: list[BuildPlace] = []
    for view in build_views(contract) if views is None else views:
        build_id = str(view["id"])
        if builds is not None and build_id not in builds:
            continue
        said = [str(bound[name]).strip() for name in view["outputs"] if bound.get(name)]
        for named in _named(view):
            text = str(named.region).strip()
            region = text if as_written or views is None else _read(text)
            same = {region.lower(), text.lower()} & {place.lower() for place in said}
            if same and not as_written:
                continue
            if "settings" in view and not (known(region) or known(region.lower())):
                variable = "$" in region or "{{" in region
                if not named.only or not (variable or _PLAIN.fullmatch(region)):
                    continue  # a path, a column or an expression
            if named.by_build or (by_variables and build_id not in own_profile):
                where = f"{named.setting} of build {build_id}"
                out.append(BuildPlace(where, region, build_id, named.setting, named.by_build))
    return out


def _read(text: str) -> str:
    """``text`` with ``${NAME}`` and dbt's ``env_var`` filled in, as the dbt runner does; as it is
    written where a variable is not set, which the policy cannot place either."""
    if "$" in text or "{{" in text:
        from fluid_build.engines.dbt.profiles import filled_in

        return filled_in(text) or text
    return text
