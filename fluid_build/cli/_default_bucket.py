# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` asks S3 whose the default table bucket is, before it creates or writes a table
there (``iac/default_bucket.py``).

HeadBucket with ``ExpectedBucketOwner`` needs only ``s3:ListBucket`` on the one bucket. A bucket
that answers without the expected owner and refuses with it is somebody else's. One that refuses
both may still be, so the account's own list of buckets decides. Where that is refused too, or the
account itself cannot be told, a run that writes stops, and one that only creates or changes a
table's entry in Glue says so and goes on. An Iceberg table counts as writing until Glue says that
it exists: Glue puts its first metadata file there.
"""

from __future__ import annotations

import os
from functools import partial
from typing import Any, Callable, Dict, FrozenSet, Mapping, Optional, Tuple, Union

from fluid_build._console import cprint_literal
from fluid_build.cli._common import CLIError
from fluid_build.iac.default_bucket import ANOTHER_BUCKET, default_bucket_uses

OURS, MISSING, FOREIGN, UNKNOWN = "ours", "missing", "foreign", "unknown"

#: ``client(service)``: a boto3 client.
Clients = Callable[[str], Any]


def _aws(service: str, region: Optional[str] = None) -> Any:
    from fluid_build.cli._live_client import aws_client
    from fluid_build.iac.s3_endpoint import s3_endpoint

    custom = service == "s3" and s3_endpoint(os.environ) is not None
    return aws_client(service, path_style=custom, region=region)


def _head(s3: Any, bucket: str, **owner: str) -> int:
    """HeadBucket's status; 0 when nothing answered."""
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        s3.head_bucket(Bucket=bucket, **owner)
        return 200
    except ClientError as exc:
        answer = exc.response.get("ResponseMetadata") or {}
        return int(answer.get("HTTPStatusCode") or 0)
    except BotoCoreError:
        return 0


def _in_the_accounts_list(s3: Any, bucket: str) -> Optional[bool]:
    """Whether ListBuckets, which names the account's own buckets only, holds ``bucket``;
    ``None`` when it may not be asked."""
    from botocore.exceptions import BotoCoreError, ClientError, ParamValidationError

    try:
        try:
            answer = s3.list_buckets(Prefix=bucket)
        except ParamValidationError:  # a botocore from before the parameter
            answer = s3.list_buckets()
    except (BotoCoreError, ClientError):
        return None
    return any(found.get("Name") == bucket for found in answer.get("Buckets") or [])


def whose_bucket(s3: Any, bucket: str, account: str) -> str:
    """:data:`OURS`, :data:`MISSING`, :data:`FOREIGN` or :data:`UNKNOWN`."""
    status = _head(s3, bucket, ExpectedBucketOwner=account)
    if status == 200:
        return OURS
    if status == 404:
        return MISSING
    if status == 403 and _head(s3, bucket) == 200:
        return FOREIGN
    listed = _in_the_accounts_list(s3, bucket)
    if listed is None:
        return UNKNOWN
    return OURS if listed else FOREIGN


def _caller_account(clients: Clients) -> Optional[str]:
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        return str(clients("sts").get_caller_identity()["Account"])
    except (BotoCoreError, ClientError, KeyError):
        return None


def _table_exists(clients: Clients, database: str, table: str) -> bool:
    """Whether Glue has the table, so that an apply changes its entry and writes no file."""
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        clients("glue").get_table(DatabaseName=database, Name=table)
    except (BotoCoreError, ClientError):
        return False
    return True


_ANOTHER = f"Or {ANOTHER_BUCKET}."


def _account_or_why_not(clients: Clients) -> Tuple[Optional[str], str]:
    """The caller's account, or ``None`` and what to do about that."""
    try:
        import boto3  # noqa: F401 - the client below needs it; botocore alone is not enough
    except ImportError:
        return None, "Install the AWS packages: pip install 'data-product-forge[aws]'."
    account = _caller_account(clients)
    return account, (
        ""
        if account
        else "Sign in to AWS where fluid apply runs: aws sts get-caller-identity "
        "has to answer there."
    )


def _refusal(bucket: str, verdict: str, exposes: str, why_not: str) -> Dict[str, Any]:
    if verdict == MISSING:
        return {
            "error": f"the default bucket {bucket} of exposes[{exposes}] does not exist, and "
            "it has to be in your account",
            "remediation": [
                "Create it in your account first: aws s3api create-bucket --bucket "
                f"{bucket} --region <region> --create-bucket-configuration "
                "LocationConstraint=<region> (in us-east-1 without the last option).",
                _ANOTHER,
            ],
        }
    if verdict == FOREIGN:
        return {
            "error": f"the default bucket {bucket} of exposes[{exposes}] is not one of this "
            "account's buckets, so the tables would be in somebody else's bucket",
            "remediation": [
                f"{ANOTHER_BUCKET[0].upper()}{ANOTHER_BUCKET[1:]}.",
                "If tables were written there before, treat what they hold as read by others.",
            ],
        }
    return {
        "error": f"whether this account owns the default bucket {bucket} of exposes[{exposes}] "
        "cannot be told, and this run writes there",
        "remediation": [
            why_not
            or f"Give the role that runs fluid apply s3:ListBucket on arn:aws:s3:::{bucket}, "
            "without a condition on s3:prefix.",
            _ANOTHER,
        ],
    }


def check_default_bucket(
    contract: Mapping[str, Any],
    *,
    writes: Union[bool, FrozenSet[str]],
    preview: bool,
    builds: bool = False,
    only: Optional[FrozenSet[str]] = None,
    creates: bool = True,
    clients: Optional[Clients] = None,
) -> None:
    """Refuse an apply of ``contract`` whose default bucket is missing or somebody else's; with
    ``preview``, only say that the apply will stop. ``writes``: the run loads data there,
    into every expose or into these; ``builds``: it runs the contract's builds, which may. ``only``:
    the exposes that the run touches, when it leaves the others alone.
    ``creates``: it creates the buckets that the contract names, so one of those may be missing. Not
    the one of a table that a managed streaming job writes: no module holds that."""
    from fluid_build.streaming.compiler import without_managed

    uses = [use for use in default_bucket_uses(contract) if only is None or use.expose in only]
    if not uses:
        return
    if clients is None:
        clients = partial(_aws, region=next((use.region for use in uses if use.region), None))
    account, why_not = _account_or_why_not(clients)
    asked = [use for use in uses if use.account in (None, account) or account is None]
    if not asked:
        return  # each names another account's bucket on purpose
    bucket = f"{account or '<account>'}-fluid-data"
    verdict = whose_bucket(clients("s3"), bucket, account) if account else UNKNOWN
    if verdict == MISSING and creates:
        made = default_bucket_uses(without_managed(contract))
        if any(use.created_here and use.account == account for use in made):
            return
    if verdict == OURS:
        return
    refusal = _refusal(bucket, verdict, ", ".join(use.expose for use in asked), why_not)
    stops = (
        writes is True
        or any(use.expose in (writes or ()) for use in asked)
        or (builds and any(use.built for use in asked))
        or any(
            use.iceberg_table and not (account and _table_exists(clients, *use.iceberg_table))
            for use in asked
            if verdict == UNKNOWN
        )
    )
    if verdict == UNKNOWN and not stops:
        cprint_literal(
            f"\nWarning: whether this account owns the default bucket {bucket} cannot be told. "
            f"{refusal['remediation'][0]} A run that writes there stops until it can be told."
        )
        return
    if preview:
        cprint_literal(
            f"\nWarning: fluid apply will stop: {refusal['error']}. "
            + " ".join(refusal["remediation"])
        )
        return
    raise CLIError(1, "apply_default_bucket_refused", refusal)
