# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A table that Redshift Serverless keeps gets no entry in the Glue catalog.

A binding with ``location.namespace`` and ``location.workgroup`` is served from Redshift, and its
``database`` and ``table`` are names inside the workgroup. An earlier module declared a Glue
database and a Glue table of those names as well: no build fills that table, and its files would
be in the account's default bucket. :func:`keeps_table` decides, in this one place, which exposes
get none; the module and every command that asks whether an expose has a Glue table follow it.

A state that holds the two forgets them (:func:`former_addresses`, ``removed`` blocks with
``destroy = false``). They are not destroyed: deleting a Glue database deletes every table in it,
also the ones that somebody else put there.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Set

from fluid_build.providers._iceberg_catalog import is_iceberg_format

from ..default_bucket import may_be_written_to_s3
from ..naming import safe_ident
from ..packaging import ContainerDecision, resolve_packaging
from ..provider_match import is_cloud

#: What a contract says of a table's files. One of them, and the Glue table is meant.
_FILES = ("bucket", "path", "partitionBy")


def keeps_table(contract: Mapping[str, Any], exposure: Any) -> bool:
    """Whether Redshift Serverless keeps the table of ``exposure``, and Glue has no part in it.

    Only for a binding that would have one: a file format and a database. Not when anything in the
    contract needs the Glue table: a place or partition keys for its files, Iceberg (Glue is that
    table's catalog), Lake Formation, a Redshift external schema over its database, or a build
    that may write its files to S3."""
    from .aws import _glue_cataloged

    binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
    loc = binding.get("location") if isinstance(binding, Mapping) else None
    if not isinstance(loc, Mapping) or not (loc.get("namespace") and loc.get("workgroup")):
        return False
    fmt = binding.get("format") or "parquet"
    if not is_cloud(binding, "aws") or is_iceberg_format(fmt) or not loc.get("database"):
        return False
    if not _glue_cataloged(binding, fmt):
        return False
    governance = binding.get("governance")
    if isinstance(governance, Mapping) and governance.get("lakeFormation"):
        return False
    if any(loc.get(key) for key in _FILES):
        return False
    if str(loc["database"]) in _external_schemas(contract):
        return False
    return not may_be_written_to_s3(_with_known_outputs(contract), exposure.get("exposeId"), loc)


def _with_known_outputs(contract: Mapping[str, Any]) -> Dict[str, Any]:
    """``contract`` with the ``outputs`` left out of each build where they name no expose, such as
    a dbt model: they do not say which expose the build writes, so it may be any
    (``util.contract.build_models_expose`` reads them so too)."""
    exposes = [e.get("exposeId") for e in contract.get("exposes") or [] if isinstance(e, Mapping)]
    builds = []
    for build in contract.get("builds") or []:
        if isinstance(build, Mapping):
            outputs = build.get("outputs")
            if not isinstance(outputs, list) or not any(name in exposes for name in outputs):
                build = {key: value for key, value in build.items() if key != "outputs"}
        builds.append(build)
    return {**contract, "builds": builds}


def _external_schemas(contract: Mapping[str, Any]) -> Set[str]:
    """The Glue databases that a Redshift external schema of the contract reads."""
    found: Set[str] = set()
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        loc = binding.get("location") if isinstance(binding, Mapping) else None
        if isinstance(loc, Mapping) and loc.get("glue_database"):
            found.add(str(loc["glue_database"]))
    return found


def former_addresses(contract: Mapping[str, Any]) -> List[str]:
    """The Glue database and table that an earlier module declared for each such expose. The
    database may be another expose's too: the caller leaves out what the module still declares."""
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    packaging = resolve_packaging(contract)
    addresses: Set[str] = set()
    for exposure in contract.get("exposes") or []:
        if not keeps_table(contract, exposure):
            continue
        loc = exposure["binding"]["location"]
        database, table = loc["database"], loc.get("table")
        shared = (
            not packaging.is_legacy
            and packaging.decision_for("database", exposure.get("exposeId"))
            is ContainerDecision.REFERENCED
        )
        if not shared:
            addresses.add(f"aws_glue_catalog_database.{safe_ident(f'{cid}_{database}')}")
        if table:
            addresses.add(f"aws_glue_catalog_table.{safe_ident(f'{cid}_{database}_{table}')}")
    return sorted(addresses)


__all__ = ["former_addresses", "keeps_table"]
