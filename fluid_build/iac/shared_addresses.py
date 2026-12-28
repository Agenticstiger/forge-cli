# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Two objects of one contract that would share an OpenTofu address.

A resource name joins an object's parts with ``_`` and writes every other sign as ``_`` too
(:func:`~fluid_build.iac.naming.safe_ident`), so ``LENDING.RAW_LOANS`` and ``LENDING_RAW.LOANS``,
or ``RAW-LOANS`` and ``RAW_LOANS``, are one address and the module holds one of the two. When the
other one is live, its table is replaced, or renamed. The emitters of Snowflake, AWS and Google
Cloud refuse such a pair, as the Databricks one does, and ``fluid validate`` gives the same refusal. Two
exposes on the same object are no pair. BigQuery tables have addresses of their own
(``providers/gcp_addresses.py``), and what the module only looks up is not compared.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any, Callable, Dict, Iterator, List, Mapping, NamedTuple, Tuple

from ..util.excerpt import excerpt
from .base import UnsupportedBindingError
from .naming import safe_ident
from .packaging import resolve_packaging
from .provider_match import is_cloud

#: The clouds whose emitters refuse such a pair here.
CLOUDS = ("snowflake", "aws", "gcp")


class _Claim(NamedTuple):
    """One object the module writes: its resource type, what it is, the parts of its name, and
    what the emitter puts between the product and these parts. ``holds_tables``: the tables of
    each expose go into it, so when two meet, into the one that was created."""

    rtype: str
    what: str
    parts: Tuple[str, ...]
    infix: str = ""
    holds_tables: bool = False


class _Expose(NamedTuple):
    """One expose on the cloud asked about; ``place`` says which of its containers the module
    only refers to."""

    contract: Mapping[str, Any]
    cid: str
    exposure: Mapping[str, Any]
    binding: Mapping[str, Any]
    loc: Mapping[str, Any]
    place: Any


def _snowflake(one: _Expose) -> Iterator[_Claim]:
    from .providers.snowflake import _placed_and_provisioned
    from .providers.snowflake_tags import _expose_object

    loc = one.loc
    database, schema = str(loc.get("database") or ""), str(loc.get("schema") or "")
    if not (database and schema):
        return
    if not one.place.database_referenced:
        yield _Claim("snowflake_database", "database", (database,), holds_tables=True)
    if not one.place.schema_referenced:
        yield _Claim("snowflake_schema", "schema", (database, schema), holds_tables=True)
    # The module writes nothing for a view without a body or an Iceberg table of another catalog.
    written = _expose_object(one.exposure, one.cid)
    if written is not None and _placed_and_provisioned(one.binding)[1]:
        what = "view" if written[0] == "snowflake_view" else "table"
        name = str(loc.get("table") or loc.get("view"))
        yield _Claim(written[0], what, (database, schema, name))
    if one.place.warehouse_owned and loc.get("warehouse"):
        yield _Claim("snowflake_warehouse", "warehouse", (str(loc["warehouse"]),), "wh")


def _aws(one: _Expose) -> Iterator[_Claim]:
    from ..streaming.compiler import managed_lane_enabled
    from .providers import aws, aws_maintained

    if managed_lane_enabled(one.contract) and aws_maintained._maintained_only(
        one.contract, one.exposure
    ):
        return  # forge only maintains the table: the module writes nothing for it
    loc = one.loc
    database, table = loc.get("database"), loc.get("table")
    if database and aws._glue_cataloged(one.binding, one.binding.get("format") or "parquet"):
        if not one.place.database_referenced:
            yield _Claim(
                "aws_glue_catalog_database", "Glue database", (str(database),), holds_tables=True
            )
        if table:
            yield _Claim("aws_glue_catalog_table", "Glue table", (str(database), str(table)))
    if loc.get("bucket") and not one.place.bucket_referenced:
        yield _Claim("aws_s3_bucket", "bucket", (str(loc["bucket"]),))
    if loc.get("stream"):
        yield _Claim("aws_kinesis_stream", "stream", (str(loc["stream"]),))
    needed = ("external_schema", "workgroup", "glue_database", "iam_role_arn")
    if all(loc.get(key) for key in needed):
        parts = (str(loc["workgroup"]), str(loc["external_schema"]))
        yield _Claim("null_resource", "Redshift external schema", parts, "redshift_ext")


def _gcp(one: _Expose) -> Iterator[_Claim]:
    from ..providers._iceberg_catalog import iceberg_bucket_name
    from .providers import gcp

    loc, target = one.loc, gcp.resolve_gcp_target(one.binding)
    bucket = iceberg_bucket_name(one.binding) if target == gcp.ICEBERG_STORAGE else None
    if target == gcp.GCS_BUCKET:
        bucket = loc.get("bucket") or f"{one.cid}-bucket"
    if bucket and not one.place.bucket_referenced:
        yield _Claim("google_storage_bucket", "bucket", (str(bucket),))
    if target == gcp.PUBSUB_TOPIC:
        topic = str(loc.get("topic") or f"{one.cid}-topic")
        yield _Claim("google_pubsub_topic", "topic", (topic,))
        if loc.get("subscription"):
            parts = (str(loc["subscription"]),)
            yield _Claim("google_pubsub_subscription", "subscription", parts)


#: Per cloud, what an expose of it writes.
_WRITES: Mapping[str, Callable[[_Expose], Iterator[_Claim]]] = {
    "snowflake": _snowflake,
    "aws": _aws,
    "gcp": _gcp,
}


def _bound_to(contract: Mapping[str, Any], cloud: str) -> List[Mapping[str, Any]]:
    """The exposes of ``contract`` that name a place on ``cloud``."""
    exposes = contract.get("exposes")
    found: List[Mapping[str, Any]] = []
    for exposure in exposes if isinstance(exposes, (list, tuple)) else ():
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if not isinstance(binding, Mapping) or not is_cloud(binding, cloud):
            continue
        if isinstance(binding.get("location"), Mapping):
            found.append(exposure)
    return found


def _claims(contract: Mapping[str, Any], cloud: str, cid: str) -> Iterator[_Claim]:
    exposes = _bound_to(contract, cloud)
    if len(exposes) < 2:
        # One expose writes one object of a type, so it meets nothing. ``fluid plan`` asks for
        # every cloud, and loading an emitter is slow: a contract without a pair loads none.
        return
    placement = import_module(f"{__package__}.providers.{cloud}")._placement
    packaging = resolve_packaging(contract)
    for exposure in exposes:
        binding = exposure["binding"]
        place = placement(packaging, exposure)
        one = _Expose(contract, cid, exposure, binding, binding["location"], place)
        yield from _WRITES[cloud](one)


def shared_address_refusals(
    contract: Mapping[str, Any], cloud: str
) -> List[UnsupportedBindingError]:
    """One refusal per object of ``cloud`` that meets another one at its address."""
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    owners: Dict[str, _Claim] = {}
    found: Dict[Tuple[_Claim, _Claim], UnsupportedBindingError] = {}
    for claim in _claims(contract, cloud, cid):
        named = [part for part in (cid, claim.infix, *claim.parts) if part]
        address = f"{claim.rtype}.{safe_ident('_'.join(named))}"
        owner = owners.setdefault(address, claim)
        if owner != claim:
            found.setdefault((owner, claim), _refusal(owner, claim, address, cloud))
    return list(found.values())


def refuse_shared_addresses(contract: Mapping[str, Any], cloud: str) -> None:
    """Raise the first of :func:`shared_address_refusals`."""
    for refusal in shared_address_refusals(contract, cloud):
        raise refusal


def _refusal(one: _Claim, other: _Claim, address: str, cloud: str) -> UnsupportedBindingError:
    first, second = (excerpt(".".join(claim.parts)) for claim in (one, other))
    if one.holds_tables:
        longer = (
            "If the contract has had both for longer, only one of them was created and holds the "
            f"tables of both. Look which {one.what} exists, or which name the OpenTofu state holds at "
            "that address (tofu state show), and write that name in both exposes."
        )
    else:
        longer = (
            "If the contract has had both for longer, look which of the two exists and rename the "
            "one that does not. When both exist, keep the name the OpenTofu state holds at that "
            "address (tofu state show)."
        )
    return UnsupportedBindingError(
        f"{cloud}-name-collision",
        f"The {one.what}s {first} and {second} both resolve to the OpenTofu address "
        f"{excerpt(address)}, so one would silently replace the other.",
        (
            "Rename the one that is new so the joined names differ, or give it a product of "
            "its own.",
            longer,
        ),
    )
