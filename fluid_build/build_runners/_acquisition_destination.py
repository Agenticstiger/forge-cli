# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whether a DuckDB acquisition build can land its rows where its exposes say.

The runner reads ``binding.location`` only for one stream with a ``location.path``. Every other
shape fell to ``out/<stream>.<ext>`` on this machine, a cloud binding among them, and the build
reported success over an empty table. :func:`refused_destination` names those shapes before
anything connects.

Local exposes keep ``out/``: ``fluid discover`` writes one build that reads a stream per table
into one local expose each. So does an ``aws`` binding with a local path and no bucket, or one
that names nothing (a contract tried out on a laptop), as for an inline-SQL build.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from fluid_build.util.location_scheme import url_scheme

#: The clouds whose object store DuckDB writes, with the location keys that name a place there.
_STORES = {
    "aws": ("bucket", "database", "table"),
    "gcp": ("bucket",),
    "azure": ("bucket", "container"),
}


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


def _refused_expose(expose: Mapping[str, Any], stream_count: int) -> str:
    binding = _mapping(expose.get("binding"))
    loc = _mapping(binding.get("location"))
    platform = _platform(binding)
    path = loc.get("path")
    who = f"expose {expose.get('exposeId')!r} is bound to {platform}"
    on_this_machine = "so its rows would be a file on this machine"

    if platform == "snowflake":
        return (
            f"{who}, which a DuckDB build does not write, {on_this_machine}. Use an engine that "
            "loads Snowflake, such as dlt."
        )
    scheme = url_scheme(path)
    if platform not in _STORES and scheme is None:
        return ""

    bucket = loc.get("bucket") or loc.get("container")
    if stream_count > 1 and (scheme is not None or bucket):
        where = who if platform in _STORES else f"expose {expose.get('exposeId')!r} names a URI"
        return (
            f"{where}, and the build reads {stream_count} streams. A build lands one stream in an "
            "object store. Write one build per stream, each with its own output."
        )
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


def refused_destination(exposes: Sequence[Mapping[str, Any]], stream_count: int) -> str:
    """Why this build cannot land its rows where ``exposes`` say, else ``""``.

    ``exposes`` are the build's outputs, the one it lands first. One stream lands in that one;
    several are meant for all of them.
    """
    for expose in exposes if stream_count > 1 else exposes[:1]:
        reason = _refused_expose(expose, stream_count)
        if reason:
            return f"destination: {reason}"
    return ""
