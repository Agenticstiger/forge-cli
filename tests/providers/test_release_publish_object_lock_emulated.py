# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A release publish under ``object-lock:N``, run twice against the in-process S3 emulator.

The first run writes each object under the bucket's default retention. A second run of the
same release reads those objects back: each one still carries the lock the default gave it
when it was written, so it meets the minimum. An object whose lock was cut short after the
write does not. Runs on every PR with zero credentials (moto, in process).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any, Iterator, List

import pytest

from fluid_build.cli import _release_publish as publish
from tests._infrastructure.emulator_fixtures import EMULATED_AWS_REGION, requires_moto
from tests.cli._fake_s3 import sealed

pytestmark = [pytest.mark.integration, pytest.mark.emulated, requires_moto()]

BUCKET = "forge-emulated-releases"
TARGET = f"s3://{BUCKET}/handoff/"


def _checksum_header_hook(seen: List[bool]) -> Any:
    """A hook for this test's own client. moto 5.2.7 accepts a write into a bucket with a default
    retention only when ``x-amz-sdk-checksum-algorithm`` is present; real S3 takes the
    ``x-amz-checksum-sha256`` header the publish sends (a publish under a default retention
    succeeds on S3). The hook only adds the algorithm header, and records whether the request
    already carried the checksum, so it cannot hide a missing one."""

    def add(params: Any, **_: Any) -> None:
        seen.append("x-amz-checksum-sha256" in params["headers"])
        params["headers"]["x-amz-sdk-checksum-algorithm"] = "SHA256"

    return add


def _date_header(parsed: Any, **_: Any) -> None:
    """moto in process answers without a ``Date`` header, which every HTTP server sends (RFC 9110,
    6.6.1) and by which the publish tells whether a lock has run out."""
    parsed["ResponseMetadata"]["HTTPHeaders"]["date"] = format_datetime(
        datetime.now(timezone.utc), usegmt=True
    )


@pytest.fixture
def sent_checksums() -> List[bool]:
    """One entry per write the client under test sent: did it carry the SHA-256 checksum."""
    return []


@pytest.fixture
def locked_bucket(sent_checksums: List[bool]) -> Iterator[Any]:
    """A bucket with Object Lock and a one-day default retention, behind a boto3 S3 client."""
    import boto3
    from moto import mock_aws

    with mock_aws():
        client = boto3.client(
            "s3",
            region_name=EMULATED_AWS_REGION,
            aws_access_key_id="testing",
            aws_secret_access_key="testing",  # noqa: S106  # pragma: allowlist secret
            aws_session_token="testing",
        )
        client.meta.events.register(
            "before-call.s3.PutObject", _checksum_header_hook(sent_checksums)
        )
        client.meta.events.register("after-call.s3.HeadObject", _date_header)
        client.create_bucket(Bucket=BUCKET, ObjectLockEnabledForBucket=True)
        client.put_object_lock_configuration(
            Bucket=BUCKET,
            ObjectLockConfiguration={
                "ObjectLockEnabled": "Enabled",
                "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 1}},
            },
        )
        yield client


def _publish(client: Any, release: Path) -> Any:
    return publish.publish_release(
        release, TARGET, clients=lambda _service, _region: client, require=("object-lock:1",)
    )


def test_a_re_run_passes_the_minimum_the_first_run_met(
    locked_bucket: Any, sent_checksums: List[bool], tmp_path: Path
) -> None:
    sealed(tmp_path / "rel")
    first = _publish(locked_bucket, tmp_path / "rel")
    again = _publish(locked_bucket, tmp_path / "rel")
    assert first.written == 4 and str(first.retention).startswith("GOVERNANCE, until 20")
    assert (again.written, again.already) == (0, 4)
    assert sent_checksums and all(sent_checksums)  # every write carried its own checksum


def test_a_re_run_refuses_an_object_whose_lock_was_cut_short_after_the_write(
    locked_bucket: Any, tmp_path: Path
) -> None:
    sealed(tmp_path / "rel")
    _publish(locked_bucket, tmp_path / "rel")
    listed = locked_bucket.list_objects_v2(Bucket=BUCKET)["Contents"]
    key = next(item["Key"] for item in listed if item["Key"].endswith("bundle.tgz"))
    locked_bucket.put_object_retention(
        Bucket=BUCKET,
        Key=key,
        Retention={
            "Mode": "GOVERNANCE",
            "RetainUntilDate": datetime.now(timezone.utc) + timedelta(hours=1),
        },
        BypassGovernanceRetention=True,
    )
    with pytest.raises(publish.PublishError, match=r"1 object\(s\) under .* under 1 days"):
        _publish(locked_bucket, tmp_path / "rel")
