# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whether a DuckDB acquisition build can land its rows where its exposes say.

The runner reads ``binding.location`` only for one stream with a ``location.path``. Every other
shape fell to ``out/<stream>.<ext>`` on this machine, a cloud binding among them, and the build
reported success over an empty table. :func:`refused_destination` names those shapes before
anything connects.

Local exposes keep ``out/``: ``fluid discover`` writes one build that reads a stream per table
into one local expose each. So does an ``aws`` binding with a local path and no bucket, or one
that names nothing (a contract tried out on a laptop), as for an inline-SQL build. An expose on
any other platform lands in its object store or its table, or the build is refused.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from fluid_build.util.location_scheme import url_scheme

from ._landing_place import is_on_this_machine

#: The clouds whose object store DuckDB writes, with the location keys that name a place there.
_STORES = {
    "aws": ("bucket", "database", "table"),
    "gcp": ("bucket",),
    "azure": ("bucket",),
}

#: What a DuckDB build writes on a cloud whose binding names no bucket.
_WRITES = {
    "gcp": (
        "On Google Cloud a DuckDB build writes a file in a bucket (location.bucket and "
        "location.path) or a BigQuery table (format bigquery_table)."
    ),
    "azure": (
        "On Azure a DuckDB build writes a file in a container (location.bucket and location.path)."
    ),
}

#: The location keys of the places on AWS that are no file in a bucket: Kinesis and Redshift.
_NO_FILE_ON_AWS = ("stream", "namespace", "workgroup", "external_schema")


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _platform(binding: Mapping[str, Any]) -> str:
    from fluid_build.iac.provider_match import canonical_cloud

    spelled = str(binding.get("platform") or "").strip().lower()
    return canonical_cloud(spelled) or spelled


def _is_unset(value: Any) -> bool:
    """Whether ``value`` is a template whose variable is not set."""
    from fluid_build.providers.aws.util.warehouse import resolve_env_templates

    return "{{" in str(resolve_env_templates(value) or "")


def _path_to_add(platform: str, loc: Mapping[str, Any]) -> str:
    """The field to add. A Glue table without a path already has a location in the bucket: that
    path is named, since another one would move the table."""
    if platform == "aws" and loc.get("database") and loc.get("table"):
        path = f"{loc['database']}/{loc['table']}/"
        return f"binding.location.path: {path} (where fluid apply puts this table)"
    return "binding.location.path, the prefix in the bucket"


def _loaded_into(expose: Mapping[str, Any], binding: Mapping[str, Any]) -> str:
    """The warehouse whose table this expose is, if the runner has a load for it, else ``""``."""
    from fluid_build.iac.provider_match import is_cloud

    from ._bigquery_load import bigquery_load_target

    if is_cloud(binding, "databricks"):
        return "Databricks"
    is_table = isinstance(binding.get("location"), Mapping) and is_cloud(binding, "gcp")
    return "BigQuery" if is_table and bigquery_load_target(binding, expose) else ""


def _refused_expose(expose: Mapping[str, Any], stream_count: int) -> str:
    binding = _mapping(expose.get("binding"))
    loc = _mapping(binding.get("location"))
    platform = _platform(binding)
    path = loc.get("path")
    who = f"expose {expose.get('exposeId')!r} is bound to {platform}"
    on_this_machine = "so its rows would be a file on this machine"

    scheme = url_scheme(path)
    if scheme is None and is_on_this_machine(binding):
        return ""
    loaded = _loaded_into(expose, binding)
    if loaded:
        if stream_count == 1:
            return ""  # its load refuses what it cannot take
        return (
            f"{who}, and the build reads {stream_count} streams. A build loads one stream into a "
            f"{loaded} table. Write one build per stream, each with its own output."
        )
    if platform == "snowflake":
        return (
            f"{who}, which a DuckDB build does not write, {on_this_machine}. Use an engine that "
            "loads Snowflake, such as dlt."
        )
    if platform not in _STORES and scheme is None:
        return (
            f"{who}, which a DuckDB build does not write, {on_this_machine}. Use an engine that "
            f"writes to {platform}, or bind the expose as local to keep a file here."
        )

    bucket = loc.get("bucket")
    if stream_count > 1 and (scheme is not None or bucket):
        where = who if platform in _STORES else f"expose {expose.get('exposeId')!r} names a URI"
        return (
            f"{where}, and the build reads {stream_count} streams. A build lands one stream in an "
            "object store. Write one build per stream, each with its own output."
        )
    no_file = [f"location.{key}" for key in _NO_FILE_ON_AWS if loc.get(key)]
    fmt = str(binding.get("format") or "").strip().lower()
    if fmt.startswith("redshift"):
        no_file.append(f"format {fmt}")
    if platform == "aws" and no_file and not path:
        return (
            f"{who} ({', '.join(no_file)}), which a DuckDB build does not write, "
            f"{on_this_machine}. On AWS it writes a file in a bucket (location.bucket and "
            "location.path)."
        )
    if platform in _WRITES and scheme is None and not bucket:
        return f"{who} and names no location.bucket, {on_this_machine}. {_WRITES[platform]}"
    named = [f"location.{key}" for key in _STORES.get(platform, ()) if loc.get(key)]
    if named and not path:
        add = _path_to_add(platform, loc)
        if not bucket:
            add = f"binding.location.bucket and {add}"
        return (
            f"{who} ({', '.join(named)}) and names no location.path, {on_this_machine}. Add {add}."
        )
    if path and scheme is None and bucket and _is_unset(bucket):
        return (
            f"{who}, and the variable in its location.bucket ({bucket}) is not set, "
            f"{on_this_machine}. Set the variable."
        )
    return ""


def _split_delivered(
    exposes: Sequence[Mapping[str, Any]],
) -> Tuple[List[Mapping[str, Any]], List[Mapping[str, Any]]]:
    """The outputs this build has to land, and the further ones another stage delivers: a port on
    pgvector or Kafka that names no URI, read as for an inline-SQL build."""
    from ._embedded_sql_io import _DELIVERED_PLATFORMS

    landed, delivered = list(exposes[:1]), []
    for expose in exposes[1:]:
        binding = _mapping(expose.get("binding"))
        is_uri = url_scheme(_mapping(binding.get("location")).get("path")) is not None
        port = _platform(binding) in _DELIVERED_PLATFORMS and not is_uri
        (delivered if port else landed).append(expose)
    return landed, delivered


def _place(expose: Mapping[str, Any]) -> Tuple[str, ...]:
    """Where the expose is, to tell two names of one file or table from two of them. Anything
    this cannot tell for sure is a place of its own: a build refused for one output too many says
    so, one that leaves an output empty does not."""
    binding = _mapping(expose.get("binding"))
    loc = _mapping(binding.get("location"))
    own = ("expose", str(expose.get("exposeId")))
    path = str(loc.get("path") or "")
    if is_on_this_machine(binding) and url_scheme(path) is None:
        return ("file", path.rstrip("/").removeprefix("./")) if path else own
    if _loaded_into(expose, binding):  # the table counts, whatever else the location names
        keys = ("project", "dataset", "database", "schema", "table")
        named = tuple(str(loc.get(key) or "") for key in keys)
        return (_platform(binding), *named) if loc.get("table") else own
    return (_platform(binding), str(loc.get("bucket") or ""), path) if path else own


def at_one_place(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Whether two outputs are one, or name one file or table."""
    return one is other or _place(one) == _place(other)


def refused_outputs(exposes: Sequence[Mapping[str, Any]], stream_count: int) -> str:
    """Why this build cannot fill each of ``exposes``, its outputs, else ``""``: it writes one
    per stream, and the others would stay empty with exit 0. Two exposes at one place are one
    output, and one that another stage delivers is none (:func:`outputs_another_stage_delivers`).
    """
    first_at: Dict[Tuple[str, ...], str] = {}
    for expose in _split_delivered(exposes)[0]:
        first_at.setdefault(_place(expose), str(expose.get("exposeId")))
    names = list(first_at.values())
    if len(names) <= max(stream_count, 1):
        return ""
    if stream_count <= 1:
        empty = ", ".join(repr(name) for name in names[1:])
        reads = f"the build reads one stream and writes it to {names[0]!r}: nothing would write "
        reads += empty
    else:
        listed = ", ".join(repr(name) for name in names)
        reads = (
            f"the build reads {stream_count} streams and names {len(names)} outputs ({listed}): "
            "not each of them would be written"
        )
    return f"outputs: {reads}. Give each output a build of its own, or take it out of the outputs."


def outputs_another_stage_delivers(exposes: Sequence[Mapping[str, Any]]) -> List[str]:
    """What to say about the outputs of a build that it does not write."""
    delivered = _split_delivered(exposes)[1]
    return [
        f"expose {expose.get('exposeId')!r} is named in the build's outputs, but binds "
        f"{_platform(_mapping(expose.get('binding')))}: another stage delivers it, and this build "
        "does not write it"
        for expose in delivered
    ]


def refused_destination(exposes: Sequence[Mapping[str, Any]], stream_count: int) -> str:
    """Why this build cannot land its rows where ``exposes`` say, else ``""``.

    ``exposes`` are the build's outputs, the one it lands first. One stream lands in that one;
    several are meant for all of them but those that another stage delivers
    (:func:`outputs_another_stage_delivers`).
    """
    for expose in _split_delivered(exposes)[0] if stream_count > 1 else exposes[:1]:
        reason = _refused_expose(expose, stream_count)
        if reason:
            return f"destination: {reason}"
    return ""


def new_place(product_id: str, build_id: str) -> str:
    """What to do before an incremental build writes to another place: its position is kept for
    the build, whatever the place."""
    return (
        "The build goes on from its last position, whatever the place: before its first run into "
        f"a new place, remove .fluid/runs/{product_id}/{build_id}/cursors/ beside the contract, or "
        "only newer rows arrive there."
    )


def run_that_wrote(records: Sequence[Any], stream: str, uri: str) -> str:
    """The id of the newest run in ``records`` that landed ``stream`` at ``uri``, else ``""``.
    Up to 0.55.0 a record names the object only by the stream, in ``facets.landed``."""
    for record in map(_mapping, records):
        landed = _mapping(_mapping(record.get("facets")).get("landed"))
        by_stream = _mapping(landed.get("destinations")).get(stream)
        streams = record.get("streams")
        for result in map(_mapping, streams if isinstance(streams, list) else []):
            if (result.get("name"), result.get("state")) == (stream, "succeeded"):
                if uri in (result.get("destination"), by_stream):
                    return str(record.get("run_id"))
    return ""


#: What ``facets.landed.rows_from`` says of a count that the write itself gave, with the rows that
#: a late-arrival split has moved into the file beside it since.
_COUNTED_AS_WRITTEN = ("write", "write_before_late_arrival_split")


class Landing(NamedTuple):
    """Where a run put the rows of a stream, when it started and in which ``source.mode``."""

    run: str
    place: str
    started_at: str
    mode: str
    #: How many rows it put there; ``None`` where its record does not say so for sure.
    rows: Optional[int] = None


def landings(records: Sequence[Any], stream: Optional[str]) -> List[Landing]:
    """Each run in ``records`` that landed ``stream``, any stream for ``None``, in the order of
    ``records``. The place is the table a BigQuery load names, else what :func:`run_that_wrote`
    compares."""
    found = []
    for record in map(_mapping, records):
        facets = _mapping(record.get("facets"))
        load = _mapping(facets.get("bigquery_load"))
        table = load.get("table")
        landed = _mapping(facets.get("landed"))
        by_stream = _mapping(landed.get("destinations"))
        streams = record.get("streams")
        for result in map(_mapping, streams if isinstance(streams, list) else []):
            name = result.get("name")
            if stream in (None, name) and result.get("state") == "succeeded":
                place = table or result.get("destination") or by_stream.get(str(name))
                if place:
                    run, began = (str(record.get(k) or "") for k in ("run_id", "started_at"))
                    mode = str(landed.get("mode") or "")
                    rows = _rows_of(load, "output_rows") if table else None
                    if not table and landed.get("rows_from") in _COUNTED_AS_WRITTEN:
                        rows = result.get("records")
                    counted = rows if isinstance(rows, int) else None
                    found.append(Landing(run, str(place), began, mode, counted))
    return found


def _rows_of(load: Mapping[str, Any], counted: str) -> Any:
    """The rows of a BigQuery load whose job counted them itself, not the table after it."""
    return load.get("rows") if load.get("rows_from") == counted else None


def refused_append(expose: Mapping[str, Any], uri: str, run_id: str, *, partitions: str) -> str:
    """Why this run cannot append to ``uri``, the object in a bucket that ``run_id`` wrote (``""``
    when no record says which run did): a store replaces an object whole. ``partitions``: the
    state folder of a build that could write a partitioned table instead, else ``""``."""
    from fluid_build.iac.providers.aws import _glue_table_declared
    from fluid_build.iac.providers.aws_layout import partitioned_hive_table

    binding = _mapping(expose.get("binding"))
    keyed = {**_mapping(binding.get("location")), "partitionBy": ["key"]}
    whose = f"run {run_id} of this build wrote" if run_id else "holds rows already"
    shown = uri.split("?", 1)[0]  # the query can hold a signature
    reason = (
        f"destination: this run would replace {shown}, which {whose}, with its new rows only. Mode "
        "incremental_append cannot add rows to one object in a bucket. Use mode full_refresh, "
        "which writes all rows in each run"
    )
    if _platform(binding) != "aws" or not _glue_table_declared(binding):
        return f"{reason}, or a location.path that is another one in each run."
    # The table reads one path: with another one in each run it would show only the last run.
    if not partitions or not partitioned_hive_table({**binding, "location": keyed}):
        return f"{reason}."
    return (
        f"{reason}, or set binding.location.partitionBy, so that each run adds files. For "
        f"partitionBy, first move {partitions} beside the contract away: the build then starts "
        "anew and writes all rows into the partitions."
    )
