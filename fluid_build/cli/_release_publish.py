# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid ship --release-dir DIR --release-to s3://bucket/prefix/``: publish the sealed release
to S3, write-once.

Once the run has sealed ``DIR``, its files go to ``<prefix>/<product>/<code hex>/<env>/``: the
code digest (``release.json``'s ``code_digest``, of the commit, the external files and the
generator) is the same for every environment sealed from one commit and one lock, so each
environment's release sits beside the others of the same code, as Kargo keeps one Freight across
its Stages. A release that names no source commit has no code digest and is not published. Each
file is one single-part ``PutObject`` with ``ChecksumSHA256`` (S3 refuses bytes that are not that digest,
and a single-part upload keeps a full-object SHA-256) and ``If-None-Match: *`` (S3 refuses to
replace an object). ``release.json`` goes last: a reader that finds it finds every file it lists.

A key that already holds an object (HTTP 412) is published when its SHA-256, read back with
``HeadObject`` and ``ChecksumMode=ENABLED``, is ours, so a re-run of the same release finishes
or repeats the upload; any other object refuses the run. ``release.json`` is checked first: when
another run sealed this identity (another run id, other reports) and its release verifies intact
(``fluid_build.api.verify_release``, which ties the bundle, external files, artifacts and plan to
``identity``), that release stands and nothing is written; one that does not verify refuses. Every object written is read back the same way. A write that raced a delete of
its key (HTTP 409) is tried again, as S3 allows.

The rule is rclone's ``--immutable`` (a changed file is refused, an identical one is not),
compared by SHA-256; the checksum and the conditional write are the S3 API's own
(docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html). ``If-None-Match`` on
PutObject came with botocore 1.35.2; the ``[aws]`` extra's floor (``pyproject.toml``) is
higher, since ``fluid runs deploy`` copies on condition with ``CopyObject``.

boto3 is imported only when a release is published; module scope is standard library
(``fluid ship`` imports this on ``--help``).
"""

from __future__ import annotations

import datetime as dt
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

#: The largest object one single-part PutObject takes.
MAX_OBJECT_BYTES = 5 * 1024**3
#: ``--release-to-require`` checks of the bucket, before anything is written. ``object-lock`` may
#: carry a minimum, ``object-lock:N``: each object locked for at least N whole days.
REQUIREMENTS = ("versioning", "object-lock")
#: Seconds an object's retain-until may fall under ``LastModified + N days``. S3 counts a default
#: from the object's creation time (docs.aws.amazon.com/AmazonS3/latest/userguide/
#: object-lock-managing.html), and a store may floor the result to the second or compute it before
#: it creates the key (moto does both), so the object can read back a moment short.
LOCK_SLACK_S = 60
#: Days one year of a default retention counts for in the bucket pre-check. MinIO counts a calendar
#: year and moto 365 days, and AWS does not say: 365 never over-counts, so a refusal there is sure.
_YEAR_DAYS = 365
_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_PREFIX_SEGMENT = re.compile(r"[A-Za-z0-9._=+-]{1,255}")
#: A product id (the contract's ``$defs.identifier``: a leading ``_`` too) or an environment.
_KEY_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._=+-]{0,254}")
_HEX = re.compile(r"sha256:([0-9a-f]{64})")
#: Tries of one write that raced a delete of its key (HTTP 409).
_CONFLICT_TRIES = 3
#: Seconds before the next try, times the tries so far.
_CONFLICT_BACKOFF_S = 0.5

ClientFactory = Callable[[str, Optional[str]], Any]


class PublishError(RuntimeError):
    """The release cannot be published to the target, or not all of it was."""


@dataclass(frozen=True)
class Target:
    """``s3://bucket/prefix/``: ``prefix`` is "" or ends with ``/``."""

    bucket: str
    prefix: str

    @property
    def uri(self) -> str:
        return f"s3://{self.bucket}/{self.prefix}"


@dataclass(frozen=True)
class Published:
    """Where the release is, and how many objects this run wrote and found already there."""

    uri: str
    written: int
    already: int
    #: Another run sealed this identity and published it, intact, before this one: nothing was
    #: written, and the published release (other run times, other reports) stands.
    by_another_run: bool = False
    #: With ``--release-to-require object-lock``: what the objects read back carry at the least,
    #: as "GOVERNANCE, until 2027-01-31T08:00:00Z": the weaker mode among them (GOVERNANCE yields
    #: to ``s3:BypassGovernanceRetention``; COMPLIANCE yields to no one until it runs out) and
    #: the earliest end.
    retention: Optional[str] = None


def parse_target(value: str) -> Target:
    """``--release-to``, checked: ``s3://bucket/`` or ``s3://bucket/prefix/``.

    Raises:
        PublishError: anything else.
    """
    text = (value or "").strip()
    if not text.startswith("s3://"):
        raise PublishError(f"--release-to {text!r}: expected s3://bucket/prefix/")
    bucket, _, prefix = text[len("s3://") :].partition("/")
    if not _BUCKET.fullmatch(bucket) or ".." in bucket:
        raise PublishError(f"--release-to {text!r}: {bucket!r} is not an S3 bucket name")
    parts = [p for p in prefix.split("/") if p]
    if prefix.startswith("/") or "//" in prefix or len(prefix) > 512:
        raise PublishError(f"--release-to {text!r}: the prefix is not a/b/c")
    for part in parts:
        if part in (".", "..") or not _PREFIX_SEGMENT.fullmatch(part):
            raise PublishError(
                f"--release-to {text!r}: {part!r} has characters a release key does not take "
                "(letters, digits and ._=+- only in each segment)"
            )
    return Target(bucket, "".join(f"{p}/" for p in parts))


def refusal(target: str, release_dir: Optional[Path], require: Sequence[str]) -> Optional[str]:
    """Why ``--release-to`` cannot run, before any stage: no ``--release-dir``, a target that is
    not one, or no boto3. ``None`` when it can."""

    if release_dir is None:
        if target:
            return f"--release-to {target} publishes a sealed release: add --release-dir DIR"
        if require:
            return "--release-to-require checks the bucket of --release-to: add --release-to"
        return None
    if not target:
        if require:
            return "--release-to-require checks the bucket of --release-to: add --release-to"
        return None
    try:
        parse_target(target)
    except PublishError as exc:
        return str(exc)
    from fluid_build.util import s3

    if not s3.installed():
        return f"--release-to {target} needs boto3: pip install 'data-product-forge[aws]'"
    from . import _ship_release

    if _ship_release.source_identity(os.environ) is None:
        found = _ship_release.source_revision(os.environ) or {}
        if found.get("revision"):
            return (
                f"--release-to {target} files the release under the digest of its code, and the "
                f"CI names {found['revision']}, not a full 40- or 64-hex commit: set the CI's "
                "commit variable to the full commit"
            )
        return (
            f"--release-to {target} files the release under the digest of its code, which needs "
            "the commit the CI built, and no CI variable names one (GITHUB_SHA, CI_COMMIT_SHA, "
            "BUILD_SOURCEVERSION, ...)"
        )
    return None


def parse_requirements(checks: Sequence[str]) -> Tuple[Tuple[str, ...], Optional[int]]:
    """The ``--release-to-require`` checks, validated: ``versioning``, ``object-lock``, or
    ``object-lock:N`` (every object locked for at least N whole days, see
    :func:`~fluid_build.util.release_record.parse_lock_days`). Returns the check names without
    their numbers, each once and in order, and N (``None`` without one).

    Raises:
        PublishError: a check that is not one, a number that is not whole days, two numbers that
            differ, or ``object-lock`` beside ``object-lock:N``. The message names the fix.
    """
    from fluid_build.util.release_record import clean, parse_lock_days

    unknown = sorted({c for c in checks if c.partition(":")[0] not in REQUIREMENTS})
    if unknown:
        raise PublishError(
            f"--release-to-require: unknown check(s) {clean(', '.join(unknown), 80)}: use "
            f"{' or '.join(REQUIREMENTS)} (object-lock:N asks for at least N whole days)"
        )
    names: List[str] = []
    days: Dict[int, str] = {}  # each number given, with the check that gave it
    bare = False
    for check in checks:
        name, colon, number = check.partition(":")
        if name not in names:
            names.append(name)
        if not colon:
            bare = bare or name == "object-lock"
        elif name != "object-lock":
            raise PublishError(f"--release-to-require: {name} takes no number ({clean(check, 80)})")
        elif not number.strip():
            raise PublishError(
                "--release-to-require: object-lock: needs a number of whole days, such as "
                "object-lock:30"
            )
        else:
            try:
                days.setdefault(parse_lock_days(number), check)
            except ValueError as exc:
                raise PublishError(f"--release-to-require: {clean(check, 80)}: {exc}") from None
    if len(days) > 1:
        first, second = list(days.values())[:2]
        raise PublishError(
            f"--release-to-require: {clean(first, 80)} and {clean(second, 80)} disagree: give "
            "one number of days"
        )
    if bare and days:
        raise PublishError(
            f"--release-to-require: object-lock and {clean(next(iter(days.values())), 80)} "
            f"together: give {clean(next(iter(days.values())), 80)} alone"
        )
    return tuple(names), (next(iter(days)) if days else None)


def _default_clients(service: str, region: Optional[str]) -> Any:
    """boto3's client, bounded (``util.s3.bounded_clients``, as verify-release reads with)."""
    from fluid_build.util import s3

    return s3.bounded_clients(service, region)


def publish_release(
    release_dir: Path,
    target: str,
    *,
    require: Sequence[str] = (),
    clients: Optional[ClientFactory] = None,
    region: Optional[str] = None,
) -> Published:
    """Publish the sealed release in ``release_dir`` under ``target``, write-once.

    Raises:
        PublishError: the local release is not intact, an object at a key holds other bytes,
            a write or a read-back failed, or a ``require`` check of the bucket failed. The
            message names what was written.
    """
    from fluid_build.api import release as api_release
    from fluid_build.util import s3

    where = parse_target(target)
    checks, lock_days = parse_requirements(require)
    checked = api_release.verify_release(release_dir)
    if not checked.intact:
        raise PublishError(
            f"the release in {release_dir} is not intact, so it is not published: "
            + "; ".join(checked.problems)
        )
    checked_index = next(
        (o["sha256"] for o in checked.objects if o["path"] == "release.json"), None
    )
    files, product, environment, identity_hex, code_hex = _local_files(release_dir)
    if files[-1].sha256 != checked_index:
        raise PublishError(
            f"{release_dir}/release.json changed after it was verified, so it is not published"
        )
    for segment, what in ((product, "product id"), (environment, "environment")):
        if not _KEY_SEGMENT.fullmatch(segment):
            raise PublishError(
                f"the release's {what} {segment!r} cannot name an S3 key (letters, digits and "
                "._=+-, starting with a letter, digit or _, at most 255)"
            )
    if code_hex is None:
        raise PublishError(
            f"the release in {release_dir} names no source commit, so it has no code digest to "
            "publish under: seal it in a CI run that names its commit"
        )
    prefix = f"{where.prefix}{product}/{code_hex}/{environment}/"
    uri = f"s3://{where.bucket}/{prefix}"
    try:
        client = (clients or _default_clients)("s3", region)
    except s3.S3Unavailable:
        raise PublishError(
            f"publishing to {uri} needs boto3: pip install 'data-product-forge[aws]'"
        )
    except Exception as exc:  # noqa: BLE001 - botocore's errors: no client, nothing written
        raise PublishError(f"no S3 client could be made for {uri}: {type(exc).__name__}") from None
    upload = _Upload(client, where.bucket, prefix, uri, lock_days=lock_days)
    for check in checks:
        upload.require(check)
    if upload.check_index(files[-1], identity_hex):
        if upload.lock:  # each object the release there lists must carry its lock
            for rel in upload.remote_paths:
                head = upload._head(prefix + rel)
                if head is None:
                    raise upload._fail(f"{uri}{rel} is listed by {uri}release.json and is gone")
                upload._locked(head, f"{uri}{rel}")
            upload.refuse_locks()
        return Published(
            uri=uri, written=0, already=0, by_another_run=True, retention=upload.weakest_lock()
        )
    for item in files[:-1]:
        upload.put(item)
    if upload.index_there:  # this release, published before: its release.json counts too
        upload.put(files[-1])
    upload.refuse_locks()  # before release.json, so no reader takes the release as published
    if not upload.index_there:
        upload.put(files[-1])
        upload.refuse_locks()
    return Published(
        uri=uri, written=upload.written, already=upload.already, retention=upload.weakest_lock()
    )


@dataclass(frozen=True)
class _File:
    rel: str
    path: Path
    size: int
    sha256: str  # hex


def _local_files(release_dir: Path) -> Tuple[List[_File], str, str, str, Optional[str]]:
    """The release's files in upload order (``release.json`` last), its product id, environment,
    identity hex and code hex (``None`` without a source commit). The release was verified just before: every file is the bytes its index
    names."""
    import hashlib
    import json

    index_path = release_dir / "release.json"
    data = _read_regular(index_path)
    index: Dict[str, Any] = json.loads(data)
    identity = index["identity"]
    match = _HEX.fullmatch(str(index["identity_digest"]))
    if match is None:
        raise PublishError("release.json names no sha256 identity_digest")
    files: List[_File] = []
    for rel in sorted(index["files"]):
        path = release_dir / rel
        files.append(_File(rel, path, _size(path), str(index["files"][rel]).split(":", 1)[1]))
    files.append(_File("release.json", index_path, len(data), hashlib.sha256(data).hexdigest()))
    big = [f.rel for f in files if f.size > MAX_OBJECT_BYTES]
    if big:
        raise PublishError(
            f"{', '.join(big)} is larger than 5 GiB, the most one single-part upload takes "
            "(a multipart upload keeps no full-object SHA-256), so the release is not published"
        )
    return (
        files,
        str(identity.get("product_id") or ""),
        str(identity.get("environment") or ""),
        match.group(1),
        code.group(1) if (code := _HEX.fullmatch(str(index.get("code_digest")))) else None,
    )


def _open(path: Path) -> int:
    """``path`` opened without following a link, checked to be a regular file."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    except OSError as exc:
        raise PublishError(f"{path} cannot be read: {exc.strerror or exc}") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise PublishError(f"{path} is not a regular file")
    return fd


def _size(path: Path) -> int:
    fd = _open(path)
    try:
        return os.fstat(fd).st_size
    finally:
        os.close(fd)


def _read_regular(path: Path) -> bytes:
    fd = _open(path)
    try:
        with os.fdopen(fd, "rb") as handle:
            return handle.read()
    except OSError as exc:
        raise PublishError(f"{path} cannot be read: {exc.strerror or exc}") from None


def _utc(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _store_time(head: Mapping[str, Any]) -> Optional[dt.datetime]:
    """When the store answered, by its own clock: the ``Date`` header (RFC 9110, 6.6.1)."""
    from email.utils import parsedate_to_datetime

    answer = head.get("ResponseMetadata")
    headers = answer.get("HTTPHeaders") if isinstance(answer, Mapping) else None
    text = headers.get("date") if isinstance(headers, Mapping) else None
    try:
        when = parsedate_to_datetime(str(text)) if text else None
    except (ValueError, OverflowError):  # no date, or one no calendar holds
        return None
    return when if when is None or when.tzinfo else when.replace(tzinfo=dt.timezone.utc)


class _Upload:
    """The writes of one release, counted."""

    def __init__(
        self, client: Any, bucket: str, prefix: str, uri: str, *, lock_days: Optional[int] = None
    ) -> None:
        self.client, self.bucket, self.prefix, self.uri = client, bucket, prefix, uri
        #: ``object-lock:N``: each object's retain-until must reach N whole days.
        self.lock_days = lock_days
        self.written = 0
        self.already = 0
        self.index_there = False  # release.json was already published before this run
        self.index_written = False  # this run wrote release.json
        #: ``--release-to-require object-lock``: the bucket's default retention ("MODE, n days"),
        #: which every object read back must carry.
        self.lock: Optional[str] = None
        #: The lock of each object read back: (mode, retain-until date).
        self.locks: List[Tuple[str, dt.datetime]] = []
        #: Objects whose lock has run out: (shown uri, retain-until date).
        self.expired: List[Tuple[str, Any]] = []
        #: With a minimum: objects still locked, for less than it: (shown uri, retain-until date).
        self.short: List[Tuple[str, Any]] = []
        #: The paths the ``release.json`` another run published lists (``check_index``).
        self.remote_paths: List[str] = []

    def _done(self) -> str:
        """What this run left in S3, for a refusal's message."""
        if not (self.written or self.already):
            return "nothing was written"
        if self.index_there:
            return f"{self.written} object(s) were written; the release was already published"
        if self.index_written:
            return (
                f"{self.written} object(s) were written, release.json among them, so a reader "
                "can take this release as published although this run failed"
            )
        return (
            f"{self.written} object(s) were written and {self.already} were already there; "
            "release.json is written last, so no reader takes this release as published"
        )

    def _fail(self, what: str) -> PublishError:
        return PublishError(f"{what}; {self._done()}")

    def require(self, check: str) -> None:
        """A ``--release-to-require`` check of the bucket."""
        from fluid_build.util import s3

        try:
            if check == "versioning":
                status = self.client.get_bucket_versioning(Bucket=self.bucket).get("Status")
                ok = status == "Enabled"
            else:
                config = self.client.get_object_lock_configuration(Bucket=self.bucket)
                ok = self._retention(config.get("ObjectLockConfiguration") or {})
        except PublishError:
            raise
        except Exception as exc:  # noqa: BLE001 - botocore's errors, sorted by their code
            code = s3.error_code(exc)
            if code != "ObjectLockConfigurationNotFoundError":
                raise PublishError(
                    f"--release-to-require {check}: the bucket {self.bucket} cannot be read "
                    f"({code or type(exc).__name__}); nothing was written"
                ) from None
            ok = False
        if not ok:
            label = "versioning" if check == "versioning" else "Object Lock"
            raise PublishError(
                f"--release-to-require {check}: the bucket {self.bucket} does not have {label} "
                "enabled; nothing was written"
            )

    def _retention(self, config: Mapping[str, Any]) -> bool:
        """Object Lock enabled with a default retention, which every new object then gets: an
        enabled lock with no rule locks nothing. Records the mode and the period."""
        if config.get("ObjectLockEnabled") != "Enabled":
            return False
        rule = config.get("Rule") or {}
        default = rule.get("DefaultRetention") if isinstance(rule, Mapping) else None
        default = default if isinstance(default, Mapping) else {}
        mode = default.get("Mode")
        period = [
            (unit, default[unit])
            for unit in ("Days", "Years")
            if type(default.get(unit)) is int and default[unit] > 0
        ]
        if mode not in ("GOVERNANCE", "COMPLIANCE") or not period:
            missing = (
                "a mode (GOVERNANCE or COMPLIANCE)"
                if mode
                not in (
                    "GOVERNANCE",
                    "COMPLIANCE",
                )
                else "a period of days or years"
            )
            raise PublishError(
                f"--release-to-require object-lock: the bucket {self.bucket} has Object Lock "
                f"enabled and no default retention with {missing}, so new objects are not "
                "locked; nothing was written"
            )
        unit, count = period[0]
        self.lock = f"{mode}, {count} {unit.lower()}"
        covered = count if unit == "Days" else count * _YEAR_DAYS
        if self.lock_days is not None and covered < self.lock_days:
            # An object takes its lock from this default (the upload sets none of its own), so
            # nothing the run writes could reach the minimum: refuse before the first write.
            counted = (
                f" ({covered} days: a year counts {_YEAR_DAYS} days here)"
                if unit == "Years"
                else ""
            )
            raise PublishError(
                f"--release-to-require object-lock:{self.lock_days}: the bucket {self.bucket} "
                f"has a default retention of {self.lock}{counted}, under {self.lock_days} days, "
                "so new objects would be unlocked sooner. Raise the default (aws s3api "
                "put-object-lock-configuration), or ask for fewer days; nothing was written"
            )
        return True

    def _locked(self, head: Mapping[str, Any], shown: str) -> None:
        """With ``object-lock`` required: the object itself carries a lock (the bucket's rule is
        what the object should get; this is what it got). A lock that has run out, and with a
        minimum a lock that ends too soon, is noted, and :meth:`refuse_locks` refuses the run with
        every such object counted."""
        if not self.lock:
            return
        until = head.get("ObjectLockRetainUntilDate")
        if (
            head.get("ObjectLockMode") not in ("GOVERNANCE", "COMPLIANCE")
            or not isinstance(until, dt.datetime)
            or until.tzinfo is None
        ):
            raise self._fail(f"{shown} reads back with no Object Lock retention")
        self.locks.append((str(head["ObjectLockMode"]), until))
        now = _store_time(head)
        if now is None:
            raise self._fail(
                f"--release-to-require object-lock: the answer for {shown} carries no Date, so "
                "whether its lock has run out cannot be told by the store's clock"
            )
        if until <= now:
            self.expired.append((shown, until))
        elif self.lock_days is not None and until < self._reach(head, shown, self.lock_days):
            self.short.append((shown, until))

    def _reach(self, head: Mapping[str, Any], shown: str, days: int) -> dt.datetime:
        """The earliest retain-until that meets a minimum of ``days``: the object's own write
        stamp (``LastModified``, the clock its bucket default was counted on, and one the local
        clock cannot skew) plus ``days``, less :data:`LOCK_SLACK_S`. An object an earlier run
        wrote meets it with the lock the default gave it, however much of that lock has run since;
        one whose lock was cut short to end before that point does not. For an object older than
        ``days`` the point is past, so any lock that has not run out meets it.

        Raises:
            PublishError: the store gave no stamp. The local clock would count an object
                that was there before from now, and one it is behind for from too early.
        """
        stamped = head.get("LastModified")
        if not isinstance(stamped, dt.datetime) or stamped.tzinfo is None:
            raise self._fail(
                f"--release-to-require object-lock:{days}: the store gives no LastModified for "
                f"{shown}, so {days} days from its write cannot be counted. Ask for object-lock "
                "without a minimum, or publish to a store that gives it"
            )
        return stamped + dt.timedelta(days=days, seconds=-LOCK_SLACK_S)

    def weakest_lock(self) -> Optional[str]:
        """The weaker mode and the earliest end among the objects read back, for
        :attr:`Published.retention`. They can be of two objects. None when no lock was asked for."""
        if not self.locks:
            return None
        modes = {mode for mode, _ in self.locks}
        mode = "GOVERNANCE" if "GOVERNANCE" in modes else "COMPLIANCE"
        return f"{mode}, until {_utc(min(until for _, until in self.locks))}"

    def refuse_locks(self) -> None:
        """Refuse a run whose objects are no longer locked, or locked for under the minimum."""
        self.refuse_expired()
        self.refuse_short()

    def refuse_expired(self) -> None:
        """Refuse when an object already there is no longer locked: with ``object-lock``
        required, a release that can be deleted is not published. A re-run without that
        requirement stands, as any re-run of a published release does."""
        if not self.expired:
            return
        last = max(until for _, until in self.expired)
        raise self._fail(
            f"--release-to-require object-lock: {len(self.expired)} object(s) under {self.uri} "
            f"are no longer locked (the retention ran out, the last on "
            f"{_utc(last)}). Extend each version's retention "
            "(aws s3api put-object-retention), or publish under a new code digest, from a new "
            "commit"
        )

    def refuse_short(self) -> None:
        """Refuse when an object is locked, but for under the minimum ``object-lock:N`` asked
        for: its lock ends before its write time plus N days (less the slack)."""
        if not self.short:
            return
        earliest = min(until for _, until in self.short)
        raise self._fail(
            f"--release-to-require object-lock:{self.lock_days}: {len(self.short)} object(s) "
            f"under {self.uri} are locked for under {self.lock_days} days from their write (the "
            f"earliest lock ends {_utc(earliest)}). Extend each "
            "version's retention (aws s3api put-object-retention), raise the bucket default "
            "for new objects (aws s3api put-object-lock-configuration), or publish under a new "
            "code digest, from a new commit"
        )

    def _head(self, key: str, *, denied_is_missing: bool = False) -> Optional[Dict[str, Any]]:
        """The object's metadata with its checksum, or None when there is none.
        ``denied_is_missing``: without ``s3:ListBucket``, S3 answers a missing key with 403, so
        a check before any write takes a refusal as no object (the write is still conditional)."""
        from fluid_build.util import s3

        try:
            head: Dict[str, Any] = self.client.head_object(
                Bucket=self.bucket, Key=key, ChecksumMode="ENABLED"
            )
            return head
        except Exception as exc:  # noqa: BLE001 - botocore's errors, sorted by their code
            code = s3.error_code(exc)
            if s3.is_missing_code(code) or (denied_is_missing and s3.is_denied_code(code)):
                return None
            raise self._fail(
                f"s3://{self.bucket}/{key} cannot be read back ({code or type(exc).__name__})"
            ) from None

    @staticmethod
    def _same(head: Dict[str, Any], item: _File) -> bool:
        from fluid_build.util import s3

        return (
            head.get("ChecksumSHA256") == s3.sha256_b64(item.sha256)
            and head.get("ChecksumType", "FULL_OBJECT") == "FULL_OBJECT"
            and head.get("ContentLength", item.size) == item.size
        )

    def check_index(self, index: _File, identity_hex: str) -> bool:
        """Before any write: False when this release's ``release.json`` is not there or is ours;
        True when another run published this identity and the release there verifies intact
        (``identity`` pins the files that matter, so it holds what this run sealed). Raises
        otherwise: a release that is not intact, or whose identity is another one, is never
        taken as published."""
        from fluid_build.api import release as api_release

        head = self._head(self.prefix + index.rel, denied_is_missing=True)
        self.index_there = head is not None
        if head is None or self._same(head, index):
            return False
        there = api_release.verify_release(self.uri, clients=lambda _service, _region: self.client)
        if there.intact and there.identity_digest == f"sha256:{identity_hex}":
            self.remote_paths = [str(o["path"]) for o in there.objects]
            return True
        if there.intact:
            raise PublishError(
                f"{self.uri} already holds the release of another identity "
                f"({there.identity_digest}) for this code and environment, and this run sealed "
                f"sha256:{identity_hex}: the bundle, the artifacts or the plan differ. A "
                "published release never changes; nothing was written"
            )
        why = "; ".join(there.problems)
        if there.status == api_release.UNDECIDED:
            raise PublishError(
                f"{self.uri}release.json already holds another release, and it cannot be checked "
                f"({why}); nothing was written. Run again, or check it with fluid runs "
                "verify-release"
            )
        raise PublishError(
            f"{self.uri}release.json already holds another release that does not verify as this "
            f"one ({why}). A published release never changes; nothing was written"
        )

    def put(self, item: _File) -> None:
        """Write one object, or find it already there; then read it back."""
        key = self.prefix + item.rel
        for attempt in range(1, _CONFLICT_TRIES + 1):
            try:
                self._write(item, key)
                break
            except Exception as exc:  # noqa: BLE001 - botocore's errors, sorted by their code
                if self._after_refused_write(exc, item, key, attempt=attempt):
                    return  # already there, with our bytes
        # Counted as soon as S3 took it: a refusal from here on must not say it was not.
        self.written += 1
        self.index_written = self.index_written or item.rel == "release.json"
        head = self._head(key)
        if head is None or not self._same(head, item):
            raise self._fail(
                f"s3://{self.bucket}/{key} does not read back with the sha256 the release names"
            )
        self._locked(head, f"s3://{self.bucket}/{key}")

    def _write(self, item: _File, key: str) -> None:
        from fluid_build.util import s3

        with os.fdopen(_open(item.path), "rb") as body:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=body,
                ContentLength=item.size,
                ChecksumSHA256=s3.sha256_b64(item.sha256),
                IfNoneMatch="*",
            )

    def _after_refused_write(self, exc: Exception, item: _File, key: str, *, attempt: int) -> bool:
        """What a refused write means: True when the object is already there with our bytes,
        False to try again (a write that raced a delete, HTTP 409, while tries are left).

        Raises:
            PublishError: anything else.
        """
        from fluid_build.util import s3

        shown = f"s3://{self.bucket}/{key}"
        code, status = s3.error_code(exc), s3.http_status(exc)
        if isinstance(exc, PublishError):
            raise exc
        if code in s3.PRECONDITION_CODES or status == 412:
            head = self._head(key)
            if head is not None and self._same(head, item):
                self._locked(head, shown)
                self.already += 1
                return True
            raise self._fail(f"{shown} already holds other bytes; {self._why_other_bytes()}")
        if (code in s3.CONFLICT_CODES or status == 409) and attempt < _CONFLICT_TRIES:
            time.sleep(_CONFLICT_BACKOFF_S * attempt)  # then try again, as S3 says one may
            return False
        if s3.is_denied_code(code):
            raise self._fail(f"writing {shown} is denied (AccessDenied)")
        if code in ("BadDigest", "InvalidDigest", "XAmzContentSHA256Mismatch"):
            raise self._fail(
                f"{item.path} changed while it was uploaded: S3 refused bytes that are not the "
                "sha256 the release names"
            )
        raise self._fail(f"{shown} cannot be written ({code or type(exc).__name__})")

    def _why_other_bytes(self) -> str:
        if self.index_there or self._head(f"{self.prefix}release.json", denied_is_missing=True):
            # published before this run, or by another run while this one wrote
            return "a published release never changes"
        # An earlier run stopped before its release.json. Blobs first and the manifest last is the
        # OCI distribution-spec's order too, and there a retried push is idempotent because blobs
        # are content-addressed. Here reports/ holds run-specific bytes under fixed keys, so a
        # re-seal cannot repeat the upload: the objects must go first (or the commit change).
        return (
            f"{self.uri} holds no release.json, so no reader takes it as a release: an earlier "
            f"run stopped partway. {self._recovery()}"
        )

    def _locked_bucket(self) -> Optional[bool]:
        """Whether the bucket has Object Lock; None when it cannot be read (denied or failed)."""
        from fluid_build.util import s3

        if self.lock:  # read already, with ``--release-to-require object-lock``
            return True
        try:
            config = self.client.get_object_lock_configuration(Bucket=self.bucket)
        except Exception as exc:  # noqa: BLE001 - botocore's errors, sorted by their code
            if s3.error_code(exc) == "ObjectLockConfigurationNotFoundError":
                return False
            return None
        inner = config.get("ObjectLockConfiguration") or {}
        return bool(inner.get("ObjectLockEnabled") == "Enabled")

    def _keys_there(self) -> Optional[List[str]]:
        """The keys under the release prefix, or None when they cannot be listed."""
        keys: List[str] = []
        token = ""
        try:
            while True:
                extra = {"ContinuationToken": token} if token else {}
                page = self.client.list_objects_v2(Bucket=self.bucket, Prefix=self.prefix, **extra)
                keys += [str(item["Key"]) for item in page.get("Contents") or []]
                token = str(page.get("NextContinuationToken") or "")
                if not (page.get("IsTruncated") and token):
                    return keys
        except Exception:  # noqa: BLE001 - no s3:ListBucket, or a failed read: name the prefix
            return None

    def _recovery(self) -> str:
        """The way out of a partial publish whose reports differ from this run's: the objects to
        remove, by whether the bucket has Object Lock (both ways when that cannot be read)."""
        keys = self._keys_there()
        if keys:
            from fluid_build.util.release_record import clean

            # the keys are the bucket's, not ours: they must not rewrite the terminal
            shown = ", ".join(clean(f"s3://{self.bucket}/{k}", 200) for k in keys[:10])
            more = f" and {len(keys) - 10} more" if len(keys) > 10 else ""
            what = f"the objects under {self.uri} ({shown}{more})"
        else:
            what = f"every object under {self.uri}"
        plain = f"Delete {what}, then run the same ship again."
        locked = (
            "With Object Lock the versions stay until their retention ends, and in GOVERNANCE "
            "mode only s3:BypassGovernanceRetention deletes them early; seal from a new commit, "
            "which gives a new code digest and so a new prefix."
        )
        state = self._locked_bucket()
        if state is True:
            return locked
        if state is False:
            return plain
        return f"Without Object Lock: {plain[0].lower()}{plain[1:]} {locked}"
