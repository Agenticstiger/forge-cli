# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The account's default table bucket, ``<account>-fluid-data``: who uses it, and whose it is.

An AWS table whose binding names no bucket is placed there
(``providers/aws/util/warehouse.py``). Forge does not create the bucket, so nothing is created
or written there before S3 has said that the account owns it:

* ``fluid apply`` asks before it starts anything (``cli/_default_bucket.py``);
* the module that ``fluid generate iac`` writes asks at plan time (:func:`add_module_check`);
* the roles forge writes for a job reach the bucket only while the account owns it
  (:func:`expected_owner`).

The bucket is known by its name, so a contract that writes the name out is asked about too, in
``location.bucket`` or as an address in a binding or a build (:func:`_written_out`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from ..providers.aws.util.warehouse import bucket_uses_fallback, resolve_env_templates
from .naming import TofuExpr, safe_ident, tofu_ref
from .packaging import ContainerDecision, resolve_packaging
from .provider_match import canonical_cloud, is_cloud

#: The default bucket's name, written out.
ACCOUNT_BUCKET = re.compile(r"([0-9]{12})-fluid-data")
#: The first ``hashicorp/aws`` with the ``aws_s3_buckets`` data source.
PROVIDER_VERSION = "~> 6.56"
#: The other way out of a refusal. An existing bucket that is named and not marked becomes the
#: product's own: the module imports it, and destroying the product deletes what is in it.
ANOTHER_BUCKET = (
    "name another bucket in binding.location.bucket. If that bucket exists already, mark it shared "
    "as well, with binding.packaging: {mode: isolated, pool: <name>, containers: {bucket: shared}} "
    "(fluidVersion 0.7.6 or later): an unmarked bucket becomes this product's own, and destroying "
    "the product deletes everything in it"
)
_CALLER = "data.aws_caller_identity.fluid_lf_caller.account_id"
_LISTED = "fluid_default_bucket"


@dataclass(frozen=True)
class DefaultBucketUse:
    """One expose whose table, or whose job's state, is in the default bucket."""

    expose: str
    #: The account in a name that the contract writes out; ``None`` for the caller's own.
    account: Optional[str]
    #: Whether the module creates the bucket: written out, and not a shared pool.
    created_here: bool
    #: The Iceberg table in Glue: creating it writes there, a first metadata file with the names of
    #: the columns. ``None`` for any other table.
    iceberg_table: Optional[Tuple[str, str]] = None
    #: Whether a build of the contract writes the expose there.
    built: bool = False
    region: Optional[str] = None
    #: The field that names the bucket in an address; ``None`` for ``binding.location.bucket`` of an
    #: expose on AWS, written out or left out.
    field: Optional[str] = None
    #: Whether the apply itself has something written there, without a build.
    by_apply: bool = False


def _shown(value: Any) -> str:
    return str(resolve_env_templates(value) or "")


def _region(loc: Mapping[str, Any]) -> Optional[str]:
    """The region the binding names; ``None`` for one that cannot be read here."""
    region = _shown(loc.get("region"))
    return region if re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]", region) else None


def may_be_written_to_s3(
    contract: Mapping[str, Any], expose_id: Any, loc: Mapping[str, Any]
) -> bool:
    """Whether a build may write the expose's data to S3: every build, except two. SQL that runs on
    this machine writes a local file, unless the expose names a bucket with a path in it or a whole
    address. dbt on Redshift writes to Redshift."""
    from fluid_build.build_runners.base import (
        LOCAL_SQL_PLATFORMS,
        embedded_sql_platform,
        is_dbt_build,
    )
    from fluid_build.build_runners.dbt.runner import _infer_dbt_adapter

    path = _shown(loc.get("path"))
    a_local_file = not path or (bucket_uses_fallback(loc) and "://" not in path)
    for build in contract.get("builds") or []:
        if not isinstance(build, Mapping):
            continue
        outputs = build.get("outputs")
        if outputs and expose_id not in outputs:
            continue
        if is_dbt_build(dict(build)) and _infer_dbt_adapter(dict(build)) == "redshift":
            continue
        here = (
            str(build.get("engine") or "").lower() in ("sql", "duckdb")
            and (build.get("properties") or {}).get("sql")
            and embedded_sql_platform(dict(build)) in LOCAL_SQL_PLATFORMS
        )
        if not (here and a_local_file):
            return True
    return False


def _account_in(address: Any) -> Optional[str]:
    """The account in a default bucket's name that an S3 address has as its bucket, by any
    spelling of the scheme; ``None`` for any other address, and for text that is none."""
    from fluid_build._dataset_names import object_identity

    named = object_identity(_shown(address))
    if named is None or named[1] != "s3":
        return None
    found = ACCOUNT_BUCKET.fullmatch(named[2])
    return found.group(1) if found else None


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _named_in(value: Any, at: str, *, names: bool) -> Iterator[Tuple[str, str]]:
    """``(field, account)`` for each text below ``value`` that is an address in a default bucket
    or, with ``names``, the name of one. The fields that hold one are many, and a job's own config
    is open, so none is listed here."""
    if isinstance(value, Mapping):
        for key, inner in value.items():
            yield from _named_in(inner, f"{at}.{key}", names=names)
    elif isinstance(value, (list, tuple)):
        for index, inner in enumerate(value):
            yield from _named_in(inner, f"{at}[{index}]", names=names)
    elif isinstance(value, str):
        account = _account_in(value)
        if account is None and names:
            alone = ACCOUNT_BUCKET.fullmatch(_shown(value).strip())
            account = alone.group(1) if alone else None
        if account:
            yield at, account


def _apply_writes(contract: Mapping[str, Any], binding: Mapping[str, Any]) -> bool:
    """Whether the apply itself has something written to the bucket of an expose that is not on AWS:
    Tableflow writes from its topic's creation on, and Snowflake a table's first metadata file, on a
    volume that the module makes. A volume the contract names has a place of its own."""
    from .providers.snowflake_platform import iceberg_storage, is_snowflake_cataloged

    if is_snowflake_cataloged(binding):
        storage = iceberg_storage(contract, binding)
        return storage is not None and storage.created_by_module
    return canonical_cloud(binding.get("platform")) == "confluent"


def _build_writes(binding: Mapping[str, Any], builds: List[Mapping[str, Any]]) -> bool:
    """Whether one of ``builds``, which write this expose, uses its ``location.bucket`` as a bucket
    in S3: any on Confluent or Snowflake, and on this machine a Spark build, for its checkpoint. Any
    other local build writes a file and leaves the bucket alone."""
    cloud = canonical_cloud(binding.get("platform"))
    if cloud == "local":
        return any(str(build.get("engine") or "").lower() == "spark" for build in builds)
    return bool(builds) and cloud in ("confluent", "snowflake")


def _written_out(contract: Mapping[str, Any]) -> Iterator[DefaultBucketUse]:
    """The default buckets that the contract names in another place than ``location.bucket`` on AWS:
    in an expose's binding, and in a build but for ``properties.source``, which it reads. The module
    creates none of them. A text counts when all of it is the address or the name: one inside SQL, a
    JSON text or a list in one text is not looked for, and neither is what a source writes to."""
    exposes = [e for e in contract.get("exposes") or [] if isinstance(e, Mapping)]
    builds = [b for b in contract.get("builds") or [] if isinstance(b, Mapping)]
    for exposure in exposes:
        binding = _mapping(exposure.get("binding"))
        loc = _mapping(binding.get("location"))
        expose = str(exposure.get("exposeId") or "?")
        own = [b for b in builds if not b.get("outputs") or expose in b["outputs"]]
        at = f"exposes[{expose}].binding"
        found = list(_named_in(binding, at, names=False))
        by_apply = _apply_writes(contract, binding)
        if by_apply or _build_writes(binding, own):
            found += _named_in(loc.get("bucket"), f"{at}.location.bucket", names=True)
        for field, account in found:
            yield DefaultBucketUse(
                expose,
                account,
                False,
                built=bool(own),
                region=_region(loc),
                field=field,
                by_apply=by_apply,
            )
    first = str(exposes[0].get("exposeId") or "?") if exposes else "?"
    for build in builds:
        expose = str((build.get("outputs") or [first])[0])
        at = f"builds[{build.get('id') or '?'}]"
        props = {k: v for k, v in _mapping(build.get("properties")).items() if k != "source"}
        for field, account in _named_in({**build, "properties": props}, at, names=True):
            yield DefaultBucketUse(expose, account, False, built=True, field=field)


def default_bucket_uses(contract: Mapping[str, Any]) -> List[DefaultBucketUse]:
    """What the contract keeps in a default bucket: the tables that :func:`_placed_there` gives,
    then each other address that names one."""
    return [*_placed_there(contract), *_written_out(contract)]


def _placed_there(contract: Mapping[str, Any]) -> List[DefaultBucketUse]:
    """The contract's AWS exposes whose ``location.bucket`` is a default bucket, named or left
    out: one for each expose."""
    from ..providers._iceberg_catalog import is_iceberg_format
    from .providers.aws import _glue_cataloged

    packaging = resolve_packaging(contract)
    found: List[DefaultBucketUse] = []
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        loc = binding.get("location") if isinstance(binding, Mapping) else None
        if not isinstance(loc, Mapping) or not is_cloud(binding, "aws"):
            continue
        expose = str(exposure.get("exposeId") or "?")
        fmt = binding.get("format") or "parquet"
        in_glue = bool(loc.get("database")) and _glue_cataloged(binding, fmt)
        iceberg = None
        if in_glue and is_iceberg_format(fmt):
            iceberg = (_shown(loc.get("database")), _shown(loc.get("table")))
        built = may_be_written_to_s3(contract, exposure.get("exposeId"), loc)
        more = (iceberg, built, _region(loc))
        if bucket_uses_fallback(loc):
            # Redshift Serverless keeps the table itself (``providers/aws_redshift.py``), and an
            # entry that Glue gets as well leads to no data. The two keys are the contract's, so they
            # do not count beside a build that could write there after all: dbt on Athena appends at
            # the place the entry names.
            in_redshift = bool(loc.get("namespace") and loc.get("workgroup"))
            if in_glue and not (in_redshift and not iceberg and not built):
                found.append(DefaultBucketUse(expose, None, False, *more))
            continue
        named = ACCOUNT_BUCKET.fullmatch(str(resolve_env_templates(loc["bucket"])))
        if named:
            shared = (
                not packaging.is_legacy
                and packaging.decision_for("bucket", exposure.get("exposeId"))
                is ContainerDecision.REFERENCED
            )
            found.append(DefaultBucketUse(expose, named.group(1), not shared, *more))
    return found


def expected_owner(bucket: Any, account: Any) -> List[Dict[str, Any]]:
    """The condition a policy statement on ``bucket`` gets: none, unless it is a default bucket,
    whose owner is the account in its name. ``account`` is the caller's, as the module writes it."""
    text = str(bucket)
    named = ACCOUNT_BUCKET.fullmatch(text)
    if named is None and text != f"{account}-fluid-data":
        return []
    owner = named.group(1) if named else account
    return [{"test": "StringEquals", "variable": "s3:ResourceAccount", "values": [owner]}]


def add_module_check(
    contract: Mapping[str, Any], cid: str, resources: Dict[str, Any], data: Dict[str, Any]
) -> bool:
    """Have the module stop at plan time unless the account owns the default bucket: a
    precondition on each table in it, read from the list of the account's buckets. Whether any
    table got one. A table in a default bucket that the module creates waits for that bucket, so
    there is no table when somebody else holds the name."""
    # Not the other addresses: one of them would take the place of the table's own bucket here.
    uses = {use.expose: use for use in _placed_there(contract)}
    # Not the bucket of a table forge only maintains: the module looks that one up.
    buckets = resources.get("aws_s3_bucket") or {}
    created = {
        use.account: f"aws_s3_bucket.{safe_ident(f'{cid}_{use.account}-fluid-data')}"
        for use in uses.values()
        if use.created_here
        and use.account
        and safe_ident(f"{cid}_{use.account}-fluid-data") in buckets
    }
    tables = resources.get("aws_glue_catalog_table") or {}
    checked = False
    for exposure in contract.get("exposes") or []:
        use = uses.get(str(exposure.get("exposeId") or "?")) if exposure else None
        loc = ((exposure or {}).get("binding") or {}).get("location") or {}
        body = tables.get(safe_ident(f"{cid}_{loc.get('database')}_{loc.get('table')}"))
        if use is None or body is None:
            continue
        if use.account in created or use.account is None:
            waits = [at for account, at in created.items() if use.account in (None, account)]
            if waits:
                body["depends_on"] = sorted({*(body.get("depends_on") or []), *waits})
        if use.account in created:
            continue
        listed, name = _LISTED, f"${{{_CALLER}}}-fluid-data"
        # The caller's own default bucket may be one that this module creates for another table.
        ours = "".join(f'{_CALLER} == "{account}" || ' for account in sorted(created))
        if use.account:
            listed, name = f"{_LISTED}_{use.account}", f"{use.account}-fluid-data"
            # Another account's bucket, named on purpose, is not in this account's list.
            ours = f'{_CALLER} != "{use.account}" || '
        data.setdefault("aws_caller_identity", {}).setdefault("fluid_lf_caller", {})
        data.setdefault("aws_s3_buckets", {})[listed] = {
            "prefix": name if use.account else TofuExpr(name)
        }
        shown = f"{use.account or '<account>'}-fluid-data"
        body.setdefault("lifecycle", {})["precondition"] = [
            {
                "condition": tofu_ref(
                    f'{ours}contains(data.aws_s3_buckets.{listed}.buckets[*].name, "{name}")'
                ),
                "error_message": (
                    f"The table's bucket {shown} is not one of this account's buckets, so the "
                    "table would be in a bucket that does not exist or belongs to somebody else. "
                    f"Create it in this account. Or {ANOTHER_BUCKET}. Then generate the module "
                    "again."
                ),
            }
        ]
        checked = True
    return checked


__all__ = [
    "ACCOUNT_BUCKET",
    "ANOTHER_BUCKET",
    "PROVIDER_VERSION",
    "DefaultBucketUse",
    "add_module_check",
    "default_bucket_uses",
    "expected_owner",
    "may_be_written_to_s3",
]
