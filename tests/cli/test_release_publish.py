# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid ship --release-dir DIR --release-to s3://bucket/prefix/``: the sealed release, published
write-once under ``<prefix>/<product>/<env>/<identity hex>/``.

- Each file is one PutObject with ``ChecksumSHA256`` and ``If-None-Match: *``, read back with
  ``ChecksumMode=ENABLED``; ``release.json`` goes last.
- A 412 on an object with our SHA-256 is already published (a re-run is idempotent); any other
  object, a denied write or a bad read-back refuses the run, and says what was written.
- The run's report names where the release went, or why it did not.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Tuple

import pytest

from fluid_build.api import release as api_release
from fluid_build.cli import _release_publish as publish
from fluid_build.cli import ship
from tests.cli._fake_s3 import FakeS3, S3Error, hex_of, sealed
from tests.cli.test_ship_release import (  # noqa: F401 - fixtures
    _UNTIL_4,
    _clean_env,
    _install,
    _ship,
    bundled,
    work,
)

pytestmark = pytest.mark.unit

COMMIT = "c0ffee" * 6 + "c0ff"


@pytest.fixture
def in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    """A CI run that names its commit: the release then has a code digest. boto3 counts as
    installed (the publish talks to fake clients), whether or not this environment has it."""
    monkeypatch.setattr("fluid_build.util.s3.installed", lambda: True)
    for name, value in {
        "GITHUB_RUN_ID": "42",
        "GITHUB_SHA": COMMIT,
        "GITHUB_REPOSITORY": "org/orders",
        "GITHUB_SERVER_URL": "https://github.com",
    }.items():
        monkeypatch.setenv(name, value)


TARGET = "s3://acme-releases/handoff/"


def _prefix(index: Any, env: str = "dev") -> str:
    return f"handoff/acme.orders/{hex_of(index)}/{env}/"


# ---------------------------------------------------------------------------
# The target
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, prefix",
    [
        ("s3://acme-releases", ""),
        ("s3://acme-releases/", ""),
        ("s3://acme-releases/a/b", "a/b/"),
        ("s3://acme-releases/a/b/", "a/b/"),
    ],
)
def test_a_target_is_a_bucket_and_a_prefix(value: str, prefix: str) -> None:
    assert publish.parse_target(value) == publish.Target("acme-releases", prefix)


@pytest.mark.parametrize(
    "value, problem",
    [
        ("acme-releases/a", "expected s3://bucket/prefix/"),
        ("s3://Acme/a", "is not an S3 bucket name"),
        ("s3://a..b/a", "is not an S3 bucket name"),
        ("s3://acme-releases/a/../b", "has characters a release key does not take"),
        ("s3://acme-releases/a b/", "has characters a release key does not take"),
        ("s3://acme-releases//a", "the prefix is not a/b/c"),
    ],
)
def test_a_target_that_is_not_one_is_refused(value: str, problem: str) -> None:
    with pytest.raises(publish.PublishError, match=problem):
        publish.parse_target(value)


def test_the_target_needs_a_release_a_ci_commit_and_boto3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_ci: None
) -> None:
    assert "add --release-dir" in str(publish.refusal(TARGET, None, ()))
    assert "add --release-to" in str(publish.refusal("", tmp_path, ("versioning",)))
    assert publish.refusal(TARGET, tmp_path, ()) is None
    monkeypatch.delenv("GITHUB_RUN_ID")
    assert "needs the commit the CI built" in str(publish.refusal(TARGET, tmp_path, ()))
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr("fluid_build.util.s3.installed", lambda: False)
    assert "pip install 'data-product-forge[aws]'" in str(publish.refusal(TARGET, tmp_path, ()))


# ---------------------------------------------------------------------------
# Publishing
# ---------------------------------------------------------------------------


def test_every_file_goes_up_with_its_checksum_and_the_index_last(tmp_path: Path) -> None:
    index = sealed(tmp_path / "rel")
    s3 = FakeS3()
    done = publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    prefix = _prefix(index)
    assert done == publish.Published(f"s3://acme-releases/{prefix}", written=4, already=0)
    assert s3.writes == [
        f"{prefix}artifacts/MANIFEST.json",
        f"{prefix}bundle.tgz",
        f"{prefix}reports/ship-report.json",
        f"{prefix}release.json",
    ]
    assert s3.objects[("acme-releases", f"{prefix}release.json")] == (
        (tmp_path / "rel" / "release.json").read_bytes()
    )
    assert api_release.verify_release(done.uri, clients=s3).intact


def test_a_rerun_of_the_same_release_writes_nothing_and_succeeds(tmp_path: Path) -> None:
    sealed(tmp_path / "rel")
    s3 = FakeS3()
    publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    again = publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    assert (again.written, again.already) == (0, 4)
    assert len(s3.writes) == 4


def test_a_rerun_finishes_a_publish_that_stopped_halfway(tmp_path: Path) -> None:
    index = sealed(tmp_path / "rel")
    s3 = FakeS3()
    s3.put("acme-releases", f"{_prefix(index)}bundle.tgz", b"bundle")
    done = publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    assert (done.written, done.already) == (3, 1)


def test_an_object_with_other_bytes_is_refused(tmp_path: Path) -> None:
    index = sealed(tmp_path / "rel")
    s3 = FakeS3()
    s3.put("acme-releases", f"{_prefix(index)}reports/ship-report.json", b"[]")
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    message = str(raised.value)
    assert "reports/ship-report.json already holds other bytes" in message
    assert "holds no release.json, so no reader takes it as a release" in message
    assert "run stopped partway. Delete the objects under s3://acme-releases/" in message
    assert "then run the same ship again" in message
    assert "Object Lock" not in message  # the bucket has none: the one remedy that works
    assert "2 object(s) were written" in message and "release.json is written last" in message
    assert not any(k.endswith("release.json") for k in s3.writes)


def _stopped_halfway(tmp_path: Path, s3: FakeS3) -> Any:
    """A publish that stopped before release.json, then a re-seal with other reports."""
    index = sealed(tmp_path / "first")
    s3.deny_put.add(f"{_prefix(index)}release.json")
    with pytest.raises(publish.PublishError):
        publish.publish_release(tmp_path / "first", TARGET, clients=s3)
    s3.deny_put.clear()
    assert not any(k.endswith("release.json") for _, k in s3.objects)
    sealed(tmp_path / "second", {"reports/ship-report.json": b'{"run": 2}'}, run_id="run-2")
    return index


def test_a_partial_publish_is_recovered_by_deleting_the_prefix_and_shipping_again(
    tmp_path: Path,
) -> None:
    s3 = FakeS3()
    index = _stopped_halfway(tmp_path, s3)
    prefix = _prefix(index)
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "second", TARGET, clients=s3)
    message = str(raised.value)
    for key in ("artifacts/MANIFEST.json", "bundle.tgz", "reports/ship-report.json"):
        assert f"s3://acme-releases/{prefix}{key}" in message  # each object to remove, named
    for bucket, key in [k for k in s3.objects if k[1].startswith(prefix)]:
        s3.delete_object(Bucket=bucket, Key=key)
    done = publish.publish_release(tmp_path / "second", TARGET, clients=s3)
    assert (done.written, done.already) == (4, 0)
    assert api_release.verify_release(done.uri, clients=s3).intact


def test_a_partial_publish_on_a_versioned_bucket_is_recovered_past_delete_markers(
    tmp_path: Path,
) -> None:
    # S3 (conditional-writes docs): "For buckets with versioning enabled, if there's no current
    # object version with the same name, or if the current object version is a delete marker,
    # the write operation succeeds." So after the delete, If-None-Match: * lets the keys through.
    s3 = FakeS3()
    s3.versions = True
    s3.versioning = "Enabled"
    index = _stopped_halfway(tmp_path, s3)
    for bucket, key in [k for k in s3.objects if k[1].startswith(_prefix(index))]:
        s3.delete_object(Bucket=bucket, Key=key)
    assert s3.deleted  # each key's current version is now a delete marker
    done = publish.publish_release(tmp_path / "second", TARGET, clients=s3)
    assert (done.written, done.already) == (4, 0)
    assert not s3.deleted


def test_the_remedy_with_object_lock_is_a_new_commit_not_a_delete(tmp_path: Path) -> None:
    s3 = FakeS3()
    s3.object_lock = True
    _stopped_halfway(tmp_path, s3)
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "second", TARGET, clients=s3)
    message = str(raised.value)
    assert "s3:BypassGovernanceRetention" in message and "seal from a new commit" in message
    assert "new code digest and so a new prefix" in message
    assert "Delete the objects" not in message


def test_the_remedy_gives_both_ways_when_object_lock_cannot_be_read(tmp_path: Path) -> None:
    s3 = FakeS3()
    _stopped_halfway(tmp_path, s3)

    def denied(**_: Any) -> Any:
        raise S3Error("AccessDenied", 403)

    s3.get_object_lock_configuration = denied  # type: ignore[method-assign]
    s3.list_objects_v2 = denied  # type: ignore[method-assign]
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "second", TARGET, clients=s3)
    message = str(raised.value)
    assert "Without Object Lock: delete every object under s3://acme-releases/" in message
    assert "then run the same ship again. With Object Lock the versions stay" in message


def test_other_bytes_beside_a_published_index_never_change(tmp_path: Path) -> None:
    index = sealed(tmp_path / "rel")
    s3 = FakeS3()
    publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    s3.objects[("acme-releases", f"{_prefix(index)}bundle.tgz")] = b"swapped"
    s3.checksums[("acme-releases", f"{_prefix(index)}bundle.tgz")] = None
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    assert "bundle.tgz already holds other bytes; a published release never changes" in str(
        raised.value
    )


def test_an_object_uploaded_without_a_checksum_is_not_taken_as_ours(tmp_path: Path) -> None:
    index = sealed(tmp_path / "rel")
    s3 = FakeS3()
    s3.put("acme-releases", f"{_prefix(index)}bundle.tgz", b"bundle", checksum=None)
    with pytest.raises(publish.PublishError, match="already holds other bytes"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3)


def test_another_run_of_this_identity_stands_and_nothing_is_written(tmp_path: Path) -> None:
    first = sealed(tmp_path / "one", run_id="run-1")
    sealed(tmp_path / "two", run_id="run-2")  # same identity, other provenance
    s3 = FakeS3()
    publish.publish_release(tmp_path / "one", TARGET, clients=s3)
    before = list(s3.writes)
    again = publish.publish_release(tmp_path / "two", TARGET, clients=s3)
    assert again == publish.Published(
        f"s3://acme-releases/{_prefix(first)}", written=0, already=0, by_another_run=True
    )
    assert s3.writes == before


def test_another_identity_for_this_code_and_environment_is_refused(tmp_path: Path) -> None:
    sealed(tmp_path / "one", {"bundle.tgz": b"bundle one"})
    sealed(tmp_path / "two", {"bundle.tgz": b"bundle two"})
    one = json.loads((tmp_path / "one" / "release.json").read_text(encoding="utf-8"))
    for name, data in (("one", b"bundle one"), ("two", b"bundle two")):  # pin each bundle
        index = json.loads((tmp_path / name / "release.json").read_text(encoding="utf-8"))
        index["identity"]["bundle"] = {"sha256": "sha256:" + hashlib.sha256(data).hexdigest()}
        from fluid_build.cli import _ship_release as release

        index["identity_digest"] = release.identity_digest(index["identity"])
        index["code_digest"] = release.code_digest(index["identity"])
        (tmp_path / name / "release.json").write_text(json.dumps(index), encoding="utf-8")
    s3 = FakeS3()
    publish.publish_release(tmp_path / "one", TARGET, clients=s3)
    before = list(s3.writes)
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "two", TARGET, clients=s3)
    message = str(raised.value)
    assert "already holds the release of another identity" in message
    assert "for this code and environment" in message and "nothing was written" in message
    assert s3.writes == before and one["code_digest"]


def test_another_release_there_that_is_not_intact_writes_nothing(tmp_path: Path) -> None:
    first = sealed(tmp_path / "one", run_id="run-1")
    sealed(tmp_path / "two", run_id="run-2")
    s3 = FakeS3()
    publish.publish_release(tmp_path / "one", TARGET, clients=s3)
    s3.objects[("acme-releases", f"{_prefix(first)}bundle.tgz")] = b"swapped"
    before = list(s3.writes)
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "two", TARGET, clients=s3)
    message = str(raised.value)
    assert "release.json already holds another release that does not verify as this one" in message
    assert "bundle.tgz: its bytes are not the sha256 the index names" in message
    assert "nothing was written" in message and s3.writes == before


def test_a_denied_write_is_refused_and_says_what_was_written(tmp_path: Path) -> None:
    index = sealed(tmp_path / "rel")
    s3 = FakeS3()
    s3.deny_put.add(f"{_prefix(index)}reports/ship-report.json")
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    assert "is denied (AccessDenied)" in str(raised.value)
    assert "2 object(s) were written" in str(raised.value)


def test_a_write_that_raced_a_delete_is_tried_again(tmp_path: Path) -> None:
    sealed(tmp_path / "rel")
    s3 = FakeS3()
    s3.conflicts = 2
    assert publish.publish_release(tmp_path / "rel", TARGET, clients=s3).written == 4
    s3 = FakeS3()
    s3.conflicts = 3
    with pytest.raises(publish.PublishError, match="ConditionalRequestConflict"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3)


def test_a_bad_read_back_is_refused(tmp_path: Path) -> None:
    index = sealed(tmp_path / "rel")
    s3 = FakeS3()
    s3.misreport.add(f"{_prefix(index)}bundle.tgz")
    with pytest.raises(publish.PublishError, match="does not read back with the sha256"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3)


def test_a_file_changed_after_the_seal_is_not_published(tmp_path: Path) -> None:
    sealed(tmp_path / "rel")
    (tmp_path / "rel" / "bundle.tgz").write_bytes(b"swapped")
    s3 = FakeS3()
    with pytest.raises(publish.PublishError, match="is not intact, so it is not published"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    assert s3.calls == []


def test_a_file_over_five_gib_is_refused_before_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sealed(tmp_path / "rel", {"bundle.tgz": b"x" * 10})
    monkeypatch.setattr(publish, "MAX_OBJECT_BYTES", 9)
    s3 = FakeS3()
    with pytest.raises(publish.PublishError, match="larger than 5 GiB"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    assert s3.calls == []


def test_a_key_segment_the_release_cannot_name_is_refused(tmp_path: Path) -> None:
    sealed(tmp_path / "rel", environment="prod/eu")
    with pytest.raises(publish.PublishError, match="environment 'prod/eu' cannot name"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=FakeS3())


def test_a_product_id_with_a_leading_underscore_is_published(tmp_path: Path) -> None:
    sealed(tmp_path / "rel", product="_internal.v1")
    done = publish.publish_release(tmp_path / "rel", TARGET, clients=FakeS3())
    assert "/_internal.v1/" in done.uri


def test_a_first_publish_needs_no_list_bucket(tmp_path: Path) -> None:
    index = sealed(tmp_path / "rel")
    s3 = FakeS3()
    real_head = s3.head_object

    def head(**kw: Any) -> Any:  # without s3:ListBucket a missing key answers 403
        if (kw["Bucket"], kw["Key"]) not in s3.objects:
            raise S3Error("AccessDenied", 403)
        return real_head(**kw)

    s3.head_object = head  # type: ignore[method-assign]
    assert publish.publish_release(tmp_path / "rel", TARGET, clients=s3).written == 4
    assert s3.writes[-1] == f"{_prefix(index)}release.json"


def test_another_release_there_that_cannot_be_read_is_not_taken(tmp_path: Path) -> None:
    first = sealed(tmp_path / "one", run_id="run-1")
    sealed(tmp_path / "two", run_id="run-2")
    s3 = FakeS3()
    publish.publish_release(tmp_path / "one", TARGET, clients=s3)
    s3.deny_get.add(f"{_prefix(first)}bundle.tgz")
    with pytest.raises(publish.PublishError, match="and it cannot be checked"):
        publish.publish_release(tmp_path / "two", TARGET, clients=s3)


def test_the_bucket_checks_run_before_any_write(tmp_path: Path) -> None:
    sealed(tmp_path / "rel")
    s3 = FakeS3()
    with pytest.raises(publish.PublishError, match="does not have versioning enabled"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("versioning",))
    with pytest.raises(publish.PublishError, match="does not have Object Lock enabled"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))
    assert s3.writes == []
    s3.versioning, s3.object_lock, s3.retention = "Enabled", True, ("GOVERNANCE", 1)
    done = publish.publish_release(
        tmp_path / "rel", TARGET, clients=s3, require=("versioning", "object-lock")
    )
    assert done.written == 4 and str(done.retention).startswith("GOVERNANCE, until 20")


def test_object_lock_with_no_default_retention_is_refused(tmp_path: Path) -> None:
    sealed(tmp_path / "rel")
    s3 = FakeS3()
    s3.object_lock, s3.lock_rule = True, False  # enabled, and nothing locks a new object
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))
    assert "Object Lock enabled and no default retention with a mode" in str(raised.value)
    assert s3.writes == []


def test_an_object_that_reads_back_unlocked_is_refused(tmp_path: Path) -> None:
    index = sealed(tmp_path / "rel")
    s3 = FakeS3()
    s3.object_lock, s3.retention = True, ("COMPLIANCE", 1)
    s3.unlocked.add(f"{_prefix(index)}bundle.tgz")
    with pytest.raises(publish.PublishError, match="bundle.tgz reads back with no Object Lock"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))


def test_a_refused_read_back_counts_the_object_it_wrote(tmp_path: Path) -> None:
    """The write happened, so the refusal says so; release.json was not written yet."""
    index = sealed(tmp_path / "rel")
    s3 = _locked_bucket()
    first = f"{_prefix(index)}artifacts/MANIFEST.json"
    s3.unlocked.add(first)
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))
    message = str(raised.value)
    assert s3.writes == [first]
    assert "1 object(s) were written and 0 were already there" in message
    assert "nothing was written" not in message
    assert "release.json is written last" in message


@pytest.mark.parametrize("fault", ["unlocked", "misreport"])
def test_a_refused_release_json_is_not_said_to_be_unwritten(tmp_path: Path, fault: str) -> None:
    """release.json is up, so a reader can see it: the refusal must not say otherwise."""
    index = sealed(tmp_path / "rel")
    s3 = _locked_bucket()
    getattr(s3, fault).add(f"{_prefix(index)}release.json")
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))
    message = str(raised.value)
    assert s3.writes[-1] == f"{_prefix(index)}release.json"
    assert f"{len(s3.writes)} object(s) were written" in message
    assert "release.json among them" in message
    assert "no reader takes this release as published" not in message


def _locked_bucket() -> FakeS3:
    s3 = FakeS3()
    s3.object_lock, s3.retention = True, ("GOVERNANCE", 1)
    return s3


def test_an_expired_retention_on_a_rerun_is_refused_with_the_ways_out(tmp_path: Path) -> None:
    index = sealed(tmp_path / "rel")
    s3 = _locked_bucket()
    publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))
    s3.expired |= {f"{_prefix(index)}bundle.tgz", f"{_prefix(index)}release.json"}
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))
    message = str(raised.value)
    assert "2 object(s) under s3://acme-releases/" in message
    assert "are no longer locked (the retention ran out, the last on 20" in message
    assert "aws s3api put-object-retention" in message
    assert "publish under a new code digest, from a new commit" in message
    # Without the requirement, the re-run of a published release stands.
    again = publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    assert (again.written, again.already) == (0, 4)


def test_an_expired_retention_is_refused_before_release_json_is_written(tmp_path: Path) -> None:
    index = sealed(tmp_path / "rel")
    s3 = _locked_bucket()
    s3.put("acme-releases", f"{_prefix(index)}bundle.tgz", b"bundle")  # an earlier run's
    s3.expired.add(f"{_prefix(index)}bundle.tgz")
    with pytest.raises(publish.PublishError, match=r"1 object\(s\) under .* no longer locked"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))
    assert not any(k.endswith("release.json") for k in s3.writes)


def test_an_expired_retention_on_another_runs_release_is_refused(tmp_path: Path) -> None:
    first = sealed(tmp_path / "one", run_id="run-1")
    sealed(tmp_path / "two", run_id="run-2")
    s3 = _locked_bucket()
    publish.publish_release(tmp_path / "one", TARGET, clients=s3, require=("object-lock",))
    s3.expired.add(f"{_prefix(first)}reports/ship-report.json")
    with pytest.raises(publish.PublishError, match="no longer locked"):
        publish.publish_release(tmp_path / "two", TARGET, clients=s3, require=("object-lock",))
    assert publish.publish_release(tmp_path / "two", TARGET, clients=s3).by_another_run


def test_object_lock_on_another_runs_release_checks_every_key_it_lists(tmp_path: Path) -> None:
    first = sealed(tmp_path / "one", {"reports/ship-report.json": b"{}", "reports/x.json": b"1"})
    sealed(tmp_path / "two", run_id="run-2")  # same identity, and no reports/x.json
    s3 = _locked_bucket()
    publish.publish_release(tmp_path / "one", TARGET, clients=s3, require=("object-lock",))
    s3.unlocked.add(f"{_prefix(first)}reports/x.json")  # only the remote release lists it
    with pytest.raises(publish.PublishError, match="reports/x.json reads back with no Object Lock"):
        publish.publish_release(tmp_path / "two", TARGET, clients=s3, require=("object-lock",))


@pytest.mark.parametrize(
    "period",
    [{"Days": True}, {"Days": "1"}, {"Days": 1.0}, {"Days": 0}, {"Years": -1}, {}],
)
def test_a_default_retention_period_that_is_not_a_positive_count_is_refused(
    tmp_path: Path, period: Any
) -> None:
    sealed(tmp_path / "rel")
    s3 = _locked_bucket()
    s3.rule_period = period
    with pytest.raises(publish.PublishError, match="no default retention with a period"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))
    assert s3.writes == []


@pytest.mark.parametrize(
    "fields",
    [
        {"ObjectLockMode": "LEGAL"},
        {"ObjectLockMode": ""},
        {"ObjectLockRetainUntilDate": "2099-01-01T00:00:00Z"},
        {"ObjectLockRetainUntilDate": __import__("datetime").datetime(2099, 1, 1)},  # naive
    ],
)
def test_a_lock_read_back_of_another_shape_is_not_a_lock(tmp_path: Path, fields: Any) -> None:
    sealed(tmp_path / "rel")
    s3 = _locked_bucket()
    s3.head_lock = fields
    with pytest.raises(publish.PublishError, match="reads back with no Object Lock retention"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))


def test_a_release_json_changed_after_verify_is_not_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sealed(tmp_path / "rel")
    real = publish._read_regular

    def swapped(path: Path) -> bytes:  # the second read of the index sees other bytes
        data = real(path)
        return data.replace(b"run-1", b"run-9") if path.name == "release.json" else data

    monkeypatch.setattr(publish, "_read_regular", swapped)
    with pytest.raises(publish.PublishError, match="changed after it was verified"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=FakeS3())


def test_a_release_json_another_run_committed_meanwhile_is_not_called_partial(
    tmp_path: Path,
) -> None:
    index = sealed(tmp_path / "rel")
    s3 = FakeS3()
    prefix = _prefix(index)
    s3.put("acme-releases", f"{prefix}bundle.tgz", b"theirs")
    real_put = s3.put_object

    def put_object(**kw: Any) -> Any:  # their release.json lands while ours uploads
        s3.put("acme-releases", f"{prefix}release.json", b"{}")
        return real_put(**kw)

    s3.put_object = put_object  # type: ignore[method-assign]
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    assert "a published release never changes" in str(raised.value)
    assert "Delete the objects" not in str(raised.value)


# ---------------------------------------------------------------------------
# fluid ship --release-to
# ---------------------------------------------------------------------------


def _report(work: Path) -> Any:
    return json.loads((work / "runtime" / "ship-report.json").read_text(encoding="utf-8"))


def test_ship_publishes_the_sealed_release(
    work: Path, bundled: Path, monkeypatch: pytest.MonkeyPatch, in_ci: None
) -> None:
    _install(monkeypatch, bundled)
    s3 = FakeS3()
    monkeypatch.setattr(publish, "_default_clients", s3)
    code = _ship([*_UNTIL_4, "--release-dir", "../rel", "--release-to", TARGET])
    assert code == 0
    remote = _report(work)["release"]["remote"]
    assert remote["status"] == "published" and remote["already_there"] == 0
    assert remote["uri"].startswith("s3://acme-releases/handoff/example.release/")
    sealed_index = json.loads((work.parent / "rel" / "release.json").read_text(encoding="utf-8"))
    code_hex = sealed_index["code_digest"].split(":", 1)[1]
    assert remote["uri"].endswith(f"/{code_hex}/dev/")
    assert s3.writes[-1].endswith("/release.json")
    assert api_release.verify_release(remote["uri"], clients=s3).intact
    assert api_release.verify_release(work.parent / "rel").intact


def test_ship_exits_1_when_the_publish_fails_and_keeps_the_sealed_release(
    work: Path, bundled: Path, monkeypatch: pytest.MonkeyPatch, in_ci: None
) -> None:
    _install(monkeypatch, bundled)
    s3 = FakeS3()
    s3.deny_put.add("*")
    monkeypatch.setattr(publish, "_default_clients", s3)
    code = _ship([*_UNTIL_4, "--release-dir", "../rel", "--release-to", TARGET])
    assert code == 1
    shipped = _report(work)["release"]
    assert shipped["status"] == "published"  # sealed locally
    assert shipped["remote"]["status"] == "not-published"
    assert "is denied (AccessDenied)" in shipped["remote"]["reason"]
    assert api_release.verify_release(work.parent / "rel").intact


@pytest.mark.parametrize(
    "argv, problem",
    [
        (["--release-to", TARGET], "add --release-dir"),
        (["--release-dir", "../rel", "--release-to", ""], "--release-to needs s3://"),
        (["--release-dir", "../rel", "--release-to", "s3://Bad/"], "is not an S3 bucket name"),
        (
            ["--release-dir", "../rel", "--release-to", TARGET, "--release-to-require", "acl"],
            "unknown check(s) acl",
        ),
        (["--release-dir", "../rel", "--release-to-require", "versioning"], "add --release-to"),
        (
            ["--release-dir", "../rel", "--release-to", TARGET, "--release-to-require", ""],
            "--release-to-require needs a check",
        ),
        (
            ["--release-dir", "../rel", "--release-to", TARGET, "--release-to-require", ","],
            "--release-to-require needs a check",
        ),
        *[
            (
                ["--release-dir", "../rel", "--release-to", TARGET, "--release-to-require", check],
                problem,
            )
            for check, problem in [
                ("object-lock:0", "at least 1 day"),
                ("object-lock:-1", "whole days"),
                ("object-lock:30d", "a year is 365"),
                ("object-lock:99999999999", "at most 36500"),
                ("object-lock:", "needs a number of whole days"),
                ("object-lock:7,object-lock:30", "object-lock:7 and object-lock:30 disagree"),
                ("object-lock,object-lock:7", "give object-lock:7 alone"),
                ("versioning:7", "versioning takes no number"),
            ]
        ],
    ],
)
def test_ship_refuses_a_target_it_cannot_publish_to_before_any_stage(
    work: Path, bundled: Path, monkeypatch: pytest.MonkeyPatch, argv: Any, problem: str, caplog: Any
) -> None:
    fake = _install(monkeypatch, bundled)
    assert _ship([*_UNTIL_4, *argv]) == 2
    assert problem in caplog.text
    assert fake.calls == []


def test_without_boto3_ship_refuses_before_any_stage(
    work: Path, bundled: Path, monkeypatch: pytest.MonkeyPatch, in_ci: None, caplog: Any
) -> None:
    fake = _install(monkeypatch, bundled)
    monkeypatch.setattr("fluid_build.util.s3.installed", lambda: False)
    assert _ship([*_UNTIL_4, "--release-dir", "../rel", "--release-to", TARGET]) == 2
    assert "pip install 'data-product-forge[aws]'" in caplog.text
    assert fake.calls == []


@pytest.mark.parametrize("commit", ["c0ffee1", COMMIT[:39], COMMIT + "a"])
def test_ship_refuses_a_commit_that_is_not_full_before_any_stage(
    work: Path,
    bundled: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_ci: None,
    caplog: Any,
    commit: str,
) -> None:
    fake = _install(monkeypatch, bundled)
    monkeypatch.setenv("GITHUB_SHA", commit)
    assert _ship([*_UNTIL_4, "--release-dir", "../rel", "--release-to", TARGET]) == 2
    assert f"the CI names {commit}, not a full 40- or 64-hex commit" in caplog.text
    assert fake.calls == []


def test_explain_names_where_the_release_goes(
    work: Path, capsys: pytest.CaptureFixture[str], in_ci: None
) -> None:
    assert (
        _ship(["--explain", "--release-dir", "../rel", "--release-to", "s3://acme-releases/h"]) == 0
    )
    assert (
        "remote: then published, write-once, under "
        "s3://acme-releases/h/<product>/<code hex>/<env>/"
    ) in capsys.readouterr().out


def test_the_flags_are_on_the_parser() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    ship.register(parser.add_subparsers())
    args = parser.parse_args(["ship", "--release-to", TARGET, "--release-to-require", "versioning"])
    assert (args.release_to, args.release_to_require) == (TARGET, ["versioning"])


def test_ship_refuses_a_checkout_at_another_commit_than_the_ci_names(
    work: Path,
    bundled: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_ci: None,
    caplog: Any,
) -> None:
    fake = _install(monkeypatch, bundled)
    monkeypatch.setattr("fluid_build.cli._ship_release.checkout_head", lambda _d: "b" * 40)
    assert _ship([*_UNTIL_4, "--release-dir", "../rel"]) == 2
    assert f"the CI names commit {COMMIT}, and the contract's checkout is at {'b' * 40}" in (
        caplog.text
    )
    # the remedy names both variables a release reads its source from
    assert "set both GITHUB_SHA to the commit checked out and GITHUB_REPOSITORY" in caplog.text
    assert fake.calls == []
    monkeypatch.setattr("fluid_build.cli._ship_release.checkout_head", lambda _d: COMMIT)
    assert _ship([*_UNTIL_4, "--release-dir", "../rel"]) == 0


def test_the_checkout_remedy_names_the_running_ci_s_commit_and_repository_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.cli import _ship_release
    from tests.cli._ci_env import clear_ci_source

    clear_ci_source(monkeypatch)
    for name, value in {
        "CI_JOB_ID": "7",
        "CI_COMMIT_SHA": COMMIT,
        "CI_PROJECT_URL": "https://gitlab.example.com/data/orders",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(_ship_release, "checkout_head", lambda _d: "b" * 40)
    problem = _ship_release._checkout_problem(tmp_path)
    assert problem is not None
    assert "set both CI_COMMIT_SHA to the commit checked out and CI_PROJECT_URL" in problem


def test_a_checkout_git_cannot_read_is_named_and_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    import subprocess

    from fluid_build.cli import _ship_release

    def dubious(argv: Any, **kw: Any) -> Any:
        return subprocess.CompletedProcess(
            argv, 128, "", "fatal: detected dubious ownership in repository at '/w'\n"
        )

    monkeypatch.setattr(subprocess, "run", dubious)
    assert _ship_release.checkout_head(tmp_path) is None
    assert "release_checkout_unknown" in caplog.text and "dubious ownership" in caplog.text
    caplog.clear()
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv, 128, "", "fatal: not a git repository (or any parent)\n"
        ),
    )
    assert _ship_release.checkout_head(tmp_path) is None and caplog.text == ""


def test_a_checkout_without_git_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    import subprocess

    from fluid_build.cli import _ship_release

    def no_git(argv: Any, **kw: Any) -> Any:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", no_git)
    assert _ship_release.checkout_head(tmp_path) is None
    assert "release_checkout_unknown: git cannot run" in caplog.text


@pytest.mark.parametrize(
    "argv",
    [
        ["--stage", "1-2", "--ci-output", "plain", "--release-dir", "../rel"],
        [*_UNTIL_4, "--release-dir", "../rel", "--artifacts", "missing.lock.yaml"],
    ],
)
def test_a_refused_release_run_in_ci_runs_no_git(
    work: Path, bundled: Path, monkeypatch: pytest.MonkeyPatch, in_ci: None, argv: Any
) -> None:
    """In a CI runner the source commit is known, and the checkout check runs git: only once
    every other refusal passed, just before stage 1."""
    fake = _install(monkeypatch, bundled)
    asked = []
    monkeypatch.setattr(
        "fluid_build.cli._ship_release.checkout_head", lambda d: asked.append(d) or None
    )
    assert _ship(argv) == 2
    assert fake.calls == [] and asked == []
    assert _ship([*_UNTIL_4, "--release-dir", "../rel2"]) == 0
    assert len(asked) == 1


def test_a_key_the_bucket_holds_is_shown_cleaned_in_the_recovery(tmp_path: Path) -> None:
    """The recovery lists the keys under the prefix, which anyone with a write there chose: a
    control character in one never reaches the terminal."""
    index = sealed(tmp_path / "rel")
    s3 = FakeS3()
    s3.put("acme-releases", f"{_prefix(index)}reports/ship-report.json", b"[]")
    s3.put("acme-releases", f"{_prefix(index)}x\x1b[2J\nDelete nothing", b"x")
    with pytest.raises(publish.PublishError) as raised:
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3)
    message = str(raised.value)
    assert "\x1b" not in message and "\n" not in message
    assert "x?[2J?Delete nothing" in message


# ---------------------------------------------------------------------------
# object-lock:N: each object locked for at least N whole days
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "checks, want",
    [
        (("versioning",), (("versioning",), None)),
        (("object-lock",), (("object-lock",), None)),
        (("object-lock:7",), (("object-lock",), 7)),
        (("versioning", "object-lock:30"), (("versioning", "object-lock"), 30)),
        (("object-lock:7", "object-lock:7"), (("object-lock",), 7)),
    ],
)
def test_the_requirements_split_into_checks_and_a_minimum(
    checks: Tuple[str, ...], want: Tuple[Tuple[str, ...], Any]
) -> None:
    assert publish.parse_requirements(checks) == want


@pytest.mark.parametrize(
    "checks, problem",
    [
        (("object-lock:0",), "at least 1 day"),
        (("object-lock:abc",), "whole days"),
        (("object-lock:2y",), "a year is 365"),
        (("object-lock:36501",), "at most 36500"),
        (("object-lock:",), "needs a number of whole days"),
        (("object-lock:7", "object-lock:30"), "object-lock:7 and object-lock:30 disagree"),
        (("object-lock", "object-lock:7"), "give object-lock:7 alone"),
        (("versioning:7",), "versioning takes no number"),
        (("acl",), "unknown check"),
    ],
)
def test_a_requirement_that_is_not_one_is_refused_with_the_fix(
    checks: Tuple[str, ...], problem: str
) -> None:
    with pytest.raises(publish.PublishError, match=problem) as raised:
        publish.parse_requirements(checks)
    assert str(raised.value).startswith("--release-to-require: ")


@pytest.mark.parametrize(
    "checks",
    [
        ("versioning:7\x1b[2J",),
        ("object-lock:7\x1b[2J",),
        ("object-lock:7\x1b[2J", "object-lock:30"),
        ("object-lock\x1b[2J:7", "object-lock:30"),
        ("object-lock:7", "object-lock:30\x1b[2J"),
        ("object-lock", "object-lock:7\x1b[2J"),
    ],
)
def test_a_refusal_never_echoes_a_control_character_from_the_option(
    checks: Tuple[str, ...],
) -> None:
    with pytest.raises(publish.PublishError) as raised:
        publish.parse_requirements(checks)
    assert "\x1b" not in str(raised.value)


def _lock_bucket(days: int, **fields: Any) -> FakeS3:
    s3 = FakeS3()
    s3.object_lock, s3.retention = True, ("GOVERNANCE", days)
    for name, value in fields.items():
        setattr(s3, name, value)
    return s3


def _second() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _publish_min(tmp_path: Path, s3: FakeS3, days: int = 7, release: str = "rel") -> Any:
    return publish.publish_release(
        tmp_path / release, TARGET, clients=s3, require=(f"object-lock:{days}",)
    )


def test_a_bucket_default_under_the_minimum_is_refused_before_anything_is_written(
    tmp_path: Path,
) -> None:
    sealed(tmp_path / "rel")
    s3 = _lock_bucket(1)
    with pytest.raises(publish.PublishError) as raised:
        _publish_min(tmp_path, s3)
    message = str(raised.value)
    assert message.startswith("--release-to-require object-lock:7: ")
    assert "GOVERNANCE, 1 days" in message and "nothing was written" in message
    assert "aws s3api put-object-lock-configuration" in message
    assert s3.writes == []


@pytest.mark.parametrize("days", [7, 30])
def test_a_bucket_default_of_at_least_the_minimum_publishes(tmp_path: Path, days: int) -> None:
    sealed(tmp_path / "rel")
    stamped = _second()
    done = _publish_min(tmp_path, _lock_bucket(days, clock=stamped))
    ends = _shown(stamped + timedelta(days=days))
    assert done.retention == f"GOVERNANCE, until {ends}" and done.written == 4


def test_a_years_default_counts_365_days_a_year(tmp_path: Path) -> None:
    sealed(tmp_path / "rel")
    assert _publish_min(tmp_path, _lock_bucket(365, rule_period={"Years": 1}), 365).written == 4
    other = _lock_bucket(365, rule_period={"Years": 1})
    with pytest.raises(publish.PublishError) as raised:
        _publish_min(tmp_path, other, 366)
    message = str(raised.value)
    assert "GOVERNANCE, 1 years" in message and "a year counts 365 days" in message
    assert "nothing was written" in message and other.writes == []


@pytest.mark.parametrize("short", [0, 1, 60])
def test_a_fresh_object_may_end_a_minute_under_the_minimum(tmp_path: Path, short: int) -> None:
    """S3 counts a default from the object's creation time, floors it to the second, and moto
    does so before it creates the key: the reference is what S3 stamped on the object
    (``LastModified``), not the local clock, with 60 seconds of slack."""
    sealed(tmp_path / "rel")
    stamped = _second()
    s3 = _lock_bucket(7, clock=stamped)
    s3.head_lock = {"ObjectLockRetainUntilDate": stamped + timedelta(days=7, seconds=-short)}
    assert _publish_min(tmp_path, s3).written == 4


@pytest.mark.parametrize("short", [61, 3600])
def test_a_fresh_object_more_than_a_minute_under_the_minimum_is_refused(
    tmp_path: Path, short: int
) -> None:
    sealed(tmp_path / "rel")
    stamped = _second()
    s3 = _lock_bucket(7, clock=stamped)
    s3.head_lock = {"ObjectLockRetainUntilDate": stamped + timedelta(days=7, seconds=-short)}
    with pytest.raises(publish.PublishError) as raised:
        _publish_min(tmp_path, s3)
    message = str(raised.value)
    assert "--release-to-require object-lock:7: " in message
    assert "locked for under 7 days" in message and "the earliest lock ends 20" in message
    assert "aws s3api put-object-retention" in message
    assert not any(k.endswith("release.json") for k in s3.writes)  # no reader takes it as published


def _earlier_run_object(tmp_path: Path, s3: FakeS3, written: timedelta) -> str:
    """The bundle of ``rel`` as an earlier run left it, written ``written`` ago."""
    index = sealed(tmp_path / "rel")
    key = f"{_prefix(index)}bundle.tgz"
    s3.put("acme-releases", key, b"bundle")
    s3.modified[("acme-releases", key)] = datetime.now(timezone.utc) - written
    return key


@pytest.mark.parametrize(
    "written, default, days",
    [
        (timedelta(days=27), 30, 30),  # three days of the lock left
        (timedelta(days=23, seconds=30), 30, 30),  # a little under seven days left
        (timedelta(days=29), 30, 30),  # one day left
        (timedelta(days=1), 30, 30),
        (timedelta(days=25), 30, 7),  # a default longer than the minimum, five days left
        (timedelta(days=5), 7, 7),  # two days left, the default equal to the minimum
    ],
)
def test_an_object_already_there_is_counted_from_when_it_was_written(
    tmp_path: Path, written: timedelta, default: int, days: int
) -> None:
    """The bucket default gave it its lock at the write: that is what the minimum asks for,
    however much of it has run since."""
    s3 = _lock_bucket(default)
    _earlier_run_object(tmp_path, s3, written)
    done = _publish_min(tmp_path, s3, days)
    assert (done.written, done.already) == (3, 1)


@pytest.mark.parametrize("short, refused", [(0, False), (60, False), (61, True), (86400, True)])
def test_an_object_already_there_may_end_a_minute_under_its_write_plus_the_minimum(
    tmp_path: Path, short: int, refused: bool
) -> None:
    """A lock cut short after the write (here by hand) is refused, with the same minute of
    slack as an object this run writes."""
    s3 = _lock_bucket(30)
    key = _earlier_run_object(tmp_path, s3, timedelta(days=3))
    written = s3.modified[("acme-releases", key)]
    s3.locks[key] = written + timedelta(days=7, seconds=-short)
    if not refused:
        assert _publish_min(tmp_path, s3).already == 1
        return
    with pytest.raises(publish.PublishError) as raised:
        _publish_min(tmp_path, s3)
    assert "1 object(s) under s3://acme-releases/" in str(raised.value)
    assert "locked for under 7 days" in str(raised.value)
    assert not any(k.endswith("release.json") for k in s3.writes)


def test_an_object_older_than_the_minimum_passes_with_any_lock_that_has_not_run_out(
    tmp_path: Path,
) -> None:
    """Its write time plus the minimum is already past, so the time left is not asked."""
    s3 = _lock_bucket(365)
    key = _earlier_run_object(tmp_path, s3, timedelta(days=31))
    s3.locks[key] = datetime.now(timezone.utc) + timedelta(hours=1)
    assert _publish_min(tmp_path, s3, 30).already == 1


def test_a_lock_that_has_run_out_is_refused_on_a_re_run(tmp_path: Path) -> None:
    s3 = _lock_bucket(30)
    key = _earlier_run_object(tmp_path, s3, timedelta(days=31))
    s3.expired.add(key)
    with pytest.raises(publish.PublishError, match="1 object"):
        _publish_min(tmp_path, s3)


def test_a_re_run_of_the_same_release_passes_the_minimum_it_first_met(tmp_path: Path) -> None:
    sealed(tmp_path / "rel")
    s3 = _lock_bucket(7)
    first = _publish_min(tmp_path, s3)
    again = _publish_min(tmp_path, s3)
    assert first.written == 4 and (again.written, again.already) == (0, 4)


def test_another_runs_release_passes_the_minimum_its_objects_were_locked_with(
    tmp_path: Path,
) -> None:
    sealed(tmp_path / "one", run_id="run-1")
    sealed(tmp_path / "two", run_id="run-2")
    s3 = _lock_bucket(7)
    _publish_min(tmp_path, s3, release="one")
    done = _publish_min(tmp_path, s3, release="two")
    assert done.by_another_run and done.written == 0


def test_a_re_run_refuses_an_object_whose_lock_was_cut_short_since(tmp_path: Path) -> None:
    sealed(tmp_path / "rel")
    s3 = _lock_bucket(7)
    _publish_min(tmp_path, s3)
    key = next(k for k in s3.writes if k.endswith("bundle.tgz"))
    s3.locks[key] = s3.modified[("acme-releases", key)] + timedelta(days=2)
    with pytest.raises(publish.PublishError, match=r"1 object\(s\) under .* under 7 days"):
        _publish_min(tmp_path, s3)


def test_an_object_already_there_with_the_minimum_left_stands(tmp_path: Path) -> None:
    index = sealed(tmp_path / "rel")
    s3 = _lock_bucket(30)
    key = f"{_prefix(index)}bundle.tgz"
    s3.put("acme-releases", key, b"bundle")
    s3.modified[("acme-releases", key)] = datetime.now(timezone.utc) - timedelta(days=22)
    done = _publish_min(tmp_path, s3)
    assert (done.written, done.already) == (3, 1)


def test_the_minimum_holds_for_another_runs_release_too(tmp_path: Path) -> None:
    sealed(tmp_path / "one", run_id="run-1")
    sealed(tmp_path / "two", run_id="run-2")
    s3 = _lock_bucket(30)
    _publish_min(tmp_path, s3, release="one")
    s3.head_lock = {"ObjectLockRetainUntilDate": datetime.now(timezone.utc) + timedelta(days=3)}
    with pytest.raises(publish.PublishError, match=r"\d+ object\(s\) under .* under 7 days"):
        _publish_min(tmp_path, s3, release="two")


def test_the_minimum_is_not_asked_for_unless_it_is_named(tmp_path: Path) -> None:
    sealed(tmp_path / "rel")
    s3 = _lock_bucket(1)
    done = publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))
    assert done.written == 4  # a one-day lock still passes the plain check, as it always did


def _ship_with_lock(work: Path, bundled: Path, monkeypatch: pytest.MonkeyPatch, days: int) -> Any:
    _install(monkeypatch, bundled)
    monkeypatch.setattr(publish, "_default_clients", _lock_bucket(days))
    return _ship(
        [
            *_UNTIL_4,
            "--release-dir",
            "../rel",
            "--release-to",
            TARGET,
            "--release-to-require",
            "object-lock:7",
        ]
    )


def test_ship_publishes_when_the_bucket_default_meets_the_minimum(
    work: Path, bundled: Path, monkeypatch: pytest.MonkeyPatch, in_ci: None
) -> None:
    assert _ship_with_lock(work, bundled, monkeypatch, 30) == 0
    remote = _report(work)["release"]["remote"]
    assert remote["status"] == "published" and remote["retention"].startswith(
        "GOVERNANCE, until 20"
    )


def test_ship_exits_1_and_says_why_when_the_bucket_default_is_too_short(
    work: Path, bundled: Path, monkeypatch: pytest.MonkeyPatch, in_ci: None
) -> None:
    assert _ship_with_lock(work, bundled, monkeypatch, 1) == 1
    remote = _report(work)["release"]["remote"]
    assert remote["status"] == "not-published"
    assert "--release-to-require object-lock:7" in remote["reason"]


def _shown(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("require", ["object-lock", "object-lock:7"])
def test_the_weakest_lock_read_back_is_the_one_reported(tmp_path: Path, require: str) -> None:
    """The bucket default says COMPLIANCE for 30 days. One object has GOVERNANCE, and another
    one the earliest end: both count, and the default is not what is reported."""
    index = sealed(tmp_path / "rel")
    s3 = _lock_bucket(30, retention=("COMPLIANCE", 30))
    names = sorted(index["files"])
    ends = datetime.now(timezone.utc) + timedelta(days=9)
    s3.modes[f"{_prefix(index)}{names[0]}"] = "GOVERNANCE"
    s3.locks[f"{_prefix(index)}{names[1]}"] = ends

    done = publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=(require,))

    assert done.retention == f"GOVERNANCE, until {_shown(ends)}"


def test_the_weakest_lock_of_another_runs_release_is_reported(tmp_path: Path) -> None:
    sealed(tmp_path / "one", run_id="run-1")
    sealed(tmp_path / "two", run_id="run-2")
    s3 = _lock_bucket(30, retention=("COMPLIANCE", 30))
    _publish_min(tmp_path, s3, release="one")
    ends = datetime.now(timezone.utc) + timedelta(days=9)
    s3.locks[next(k for k in s3.writes if k.endswith("bundle.tgz"))] = ends

    done = _publish_min(tmp_path, s3, release="two")

    assert done.by_another_run and done.retention == f"COMPLIANCE, until {_shown(ends)}"


def test_an_object_put_there_ahead_counts_from_its_write_and_its_end_is_reported(
    tmp_path: Path,
) -> None:
    """Somebody else wrote the bytes 29 days ago, with a lock that ends 30 days after that. The
    minimum counts from the write, as for an object of an earlier run, so it is met; what is
    left of the lock is one day, and that is what the run says."""
    s3 = _lock_bucket(30)
    key = _earlier_run_object(tmp_path, s3, timedelta(days=29))
    ends = s3.modified[("acme-releases", key)] + timedelta(days=30, seconds=1)
    s3.locks[key] = ends

    done = _publish_min(tmp_path, s3, 30)

    assert done.already == 1 and done.retention == f"GOVERNANCE, until {_shown(ends)}"


def test_a_store_that_does_not_say_when_an_object_was_written_is_refused_a_minimum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sealed(tmp_path / "rel")
    s3 = _lock_bucket(30)
    real = s3.head_object

    def unstamped(**kw: Any) -> Any:
        return {k: v for k, v in real(**kw).items() if k != "LastModified"}

    monkeypatch.setattr(s3, "head_object", unstamped)
    with pytest.raises(publish.PublishError) as raised:
        _publish_min(tmp_path, s3)
    message = str(raised.value)
    assert "--release-to-require object-lock:7: " in message and "LastModified" in message
    assert not any(k.endswith("release.json") for k in s3.writes)
    plain = publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))
    assert plain.retention is not None  # without a minimum the write time is not asked for


def test_whether_a_lock_has_run_out_is_told_by_the_stores_clock(tmp_path: Path) -> None:
    """The clock of this machine says that a day is left. The store's says it is over."""
    sealed(tmp_path / "rel")
    s3 = _lock_bucket(1, store_time=datetime.now(timezone.utc) + timedelta(days=2))
    with pytest.raises(publish.PublishError, match="are no longer locked"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))


@pytest.mark.parametrize("date", ["", "soon", f"Thu, 24 Dec {'9' * 20} 21:00:00 GMT"])
def test_a_date_that_is_none_is_no_time(date: str) -> None:
    assert publish._store_time({"ResponseMetadata": {"HTTPHeaders": {"date": date}}}) is None


def test_a_store_that_gives_no_time_is_refused(tmp_path: Path) -> None:
    sealed(tmp_path / "rel")
    s3 = _lock_bucket(30, dated=False)
    with pytest.raises(publish.PublishError, match="no Date"):
        publish.publish_release(tmp_path / "rel", TARGET, clients=s3, require=("object-lock",))
    assert not any(k.endswith("release.json") for k in s3.writes)
    assert publish.publish_release(tmp_path / "rel", TARGET, clients=s3).written > 0
