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

The bucket is known by its name, so a contract that writes the name out is asked about too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..providers.aws.util.warehouse import bucket_uses_fallback, resolve_env_templates
from .naming import TofuExpr, safe_ident, tofu_ref
from .packaging import ContainerDecision, resolve_packaging
from .provider_match import is_cloud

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
    """One expose whose table is in the default bucket."""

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


def _shown(value: Any) -> str:
    return str(resolve_env_templates(value) or "")


def _region(loc: Mapping[str, Any]) -> Optional[str]:
    """The region the binding names; ``None`` for one that cannot be read here."""
    region = _shown(loc.get("region"))
    return region if re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]", region) else None


def _is_built(contract: Mapping[str, Any], expose_id: Any, loc: Mapping[str, Any]) -> bool:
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


def default_bucket_uses(contract: Mapping[str, Any]) -> List[DefaultBucketUse]:
    """The contract's AWS exposes whose table or files are in a default bucket."""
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
        built = _is_built(contract, exposure.get("exposeId"), loc)
        more = (iceberg, built, _region(loc))
        if bucket_uses_fallback(loc):
            # Redshift Serverless keeps the table itself, and the entry that Glue gets as well leads
            # to no data. The two keys are the contract's, so they do not count beside a build that
            # could write there after all: dbt on Athena appends at the place the entry names.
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
    uses = {use.expose: use for use in default_bucket_uses(contract)}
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
]
