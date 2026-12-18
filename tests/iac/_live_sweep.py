# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The session sweeps of the live IaC tiers, written over clients a test can fake.

Each sweep lists the objects carrying the run's prefix and drops what
:meth:`~tests.iac._live_names.LiveNames.sweepable` allows: the run's own objects, and
another run's once they are stale. It never stops at the first failure, and it reports
what it dropped, what it kept and what it could not drop, by name and error class only:
the live tiers run in CI, whose logs are public, and a cloud SDK's error text can carry
an account id or an ARN.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterable, List, Optional, Tuple

from ._live_names import LiveNames

#: The tag the Stage 3 bootstrap puts on the buckets it owns; a sweep never drops them.
BOOTSTRAP_TAG = ("purpose", "stage3-iac-testing")


@dataclass
class SweepReport:
    """What one sweep did, for the session summary."""

    cloud: str
    dropped: List[str] = field(default_factory=list)
    kept: List[str] = field(default_factory=list)
    failed: List[Tuple[str, str]] = field(default_factory=list)
    #: Whose clock the ages were read on: ``explicit`` (a time was given), ``service`` (the
    #: cloud's own) or ``local`` (this machine's, because the cloud gave no usable time).
    clock: str = ""

    def drop(self, name: str, action: Callable[[], Any]) -> None:
        """Run ``action``; record ``name`` as dropped, or the error's class if it failed."""
        try:
            action()
        except Exception as exc:  # noqa: BLE001 - one failure must not end the sweep
            self.failed.append((name, type(exc).__name__))
        else:
            self.dropped.append(name)

    def line(self) -> str:
        parts = [f"{self.cloud} live sweep: dropped {len(self.dropped)}"]
        if self.clock == "local":
            parts.append("ages read on this machine's clock (the service gave no usable time)")
        if self.kept:
            parts.append(f"kept {len(self.kept)} of other runs (not stale yet, or of unknown age)")
        if self.failed:
            failures = ", ".join(f"{name} ({error})" for name, error in self.failed)
            parts.append(f"could not drop {len(self.failed)}: {failures}")
        return "; ".join(parts)


#: Seconds a sweep waits for the cloud's own time before it uses this machine's clock.
_CLOCK_TIMEOUT = 30.0


def _local_now() -> datetime:
    """This machine's clock, the last resort when a service gives no time of its own."""
    return datetime.now(timezone.utc)


def _start_clock(report: SweepReport, now: Optional[datetime]) -> datetime:
    """The time to start from: ``now`` when one is given, else this machine's clock.

    The report records which (``explicit`` or ``local``) until a service gives its own.
    """
    report.clock = "explicit" if now is not None else "local"
    return now or _local_now()


def _service_clock(report: SweepReport, now: datetime, service_now: Optional[datetime]) -> datetime:
    """``service_now`` when the cloud gave one and no time was given; else ``now``."""
    if report.clock == "explicit" or service_now is None:
        return now
    report.clock = "service"
    return service_now


def _select(
    names: LiveNames,
    candidates: Iterable[Tuple[str, Optional[datetime]]],
    *,
    now: datetime,
    after: timedelta,
    report: SweepReport,
) -> List[str]:
    """The candidates this run may drop; the others of its prefix are counted as kept."""
    chosen: List[str] = []
    for name, created in candidates:
        if names.sweepable(name, created, now=now, after=after):
            chosen.append(name)
        elif names.in_family(name):
            report.kept.append(name)
    return chosen


# ---------------------------------------------------------------------------
# Snowflake
# ---------------------------------------------------------------------------


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _rows_by_column(cursor: Any) -> List[dict]:
    """The fetched rows of ``cursor`` as dicts keyed by lower-case column name."""
    columns = [str(entry[0]).lower() for entry in cursor.description or ()]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def sweep_snowflake(conn: Any, names: LiveNames, *, after: timedelta) -> SweepReport:
    """Drop this run's databases and other runs' stale ones.

    Ages are read against the server's clock (``CURRENT_TIMESTAMP()``), so a laptop
    whose clock is off cannot make a database of a running test look stale. Only
    databases the session's role owns are considered: another role's database is not
    a test database of this suite, whatever its name.
    """
    report = SweepReport("Snowflake")
    family = names.prefix.replace("-", "_").upper()
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute("SELECT CURRENT_TIMESTAMP(), CURRENT_ROLE()")
        now, role = cur.fetchall()[0]
        # ``_`` is a one-character wildcard in LIKE, so this lists a little more than the
        # family; ``LiveNames`` decides on the exact prefix.
        cur.execute(f"SHOW DATABASES LIKE '{family}%'")
        rows = _rows_by_column(cur)
    candidates = [
        (str(row["name"]), row.get("created_on"))
        for row in rows
        if row.get("name") and role is not None and str(row.get("owner") or "") == str(role)
    ]
    for database in _select(names, candidates, now=now, after=after, report=report):

        def _drop(database: str = database) -> None:
            with contextlib.closing(conn.cursor()) as cur:
                cur.execute(f"DROP DATABASE IF EXISTS {_quoted(database)}")

        report.drop(database, _drop)
    return report


# ---------------------------------------------------------------------------
# AWS
# ---------------------------------------------------------------------------


def _parse_aws_time(value: Any) -> Optional[datetime]:
    """boto3 returns datetimes, except Lambda's ``LastModified`` (an ISO 8601 string)."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        with contextlib.suppress(ValueError):
            return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")
    return None


def _aws_service_time(response: Any) -> Optional[datetime]:
    """The ``Date`` header of a boto3 response as an aware UTC time, or ``None``."""
    try:
        header = response["ResponseMetadata"]["HTTPHeaders"]["date"]
        moment = parsedate_to_datetime(header)
    except (AttributeError, KeyError, TypeError, ValueError, IndexError):
        return None
    if moment is None:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def _bootstrap_bucket(s3: Any, name: str) -> bool:
    """Whether the bucket belongs to the Stage 3 bootstrap, or might.

    Only S3's ``NoSuchTagSet`` answer means "untagged"; any other failure to read the
    tags (``AccessDenied``, a throttle) keeps the bucket, so a missing permission never
    turns the bootstrap's state bucket into a sweep target.
    """
    try:
        tags = s3.get_bucket_tagging(Bucket=name).get("TagSet") or []
    except Exception as exc:  # noqa: BLE001 - classified below
        code = ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code")
        return code != "NoSuchTagSet"
    return any((t.get("Key"), t.get("Value")) == BOOTSTRAP_TAG for t in tags)


def _empty_and_delete_bucket(s3_resource: Any, s3: Any, name: str) -> None:
    bucket = s3_resource.Bucket(name)
    bucket.objects.all().delete()
    bucket.object_versions.all().delete()
    s3.delete_bucket(Bucket=name)


def sweep_aws(
    client: Callable[[str], Any],
    resource: Callable[[str], Any],
    names: LiveNames,
    *,
    after: timedelta,
    now: Optional[datetime] = None,
) -> SweepReport:
    """Drop this run's AWS objects and other runs' stale ones.

    ``client(service)`` and ``resource(service)`` return boto3 clients and resources for
    the run's region. Covered: S3 buckets (never one tagged ``purpose=stage3-iac-testing``
    by the bootstrap), Glue databases and their tables, Kinesis streams, Lambda
    functions, Step Functions state machines, and Redshift Serverless workgroups then
    namespaces (AWS refuses to delete a namespace a workgroup still uses). A service
    that cannot be listed is recorded as a failure and the sweep goes on.

    Ages are measured on the service's clock: ``now`` is the ``Date`` header of the first
    S3 ``list_buckets`` response, so a machine whose clock runs fast cannot make another
    run's fresh objects look stale. An explicit ``now`` wins. The local clock is used only
    when S3 gives no usable time: its client or listing fails, or the header is missing or
    unreadable. Every service is then read on the local clock, and the report line says so.
    """
    report = SweepReport("AWS")
    now = _start_clock(report, now)

    def _listing(label: str, read: Callable[[], List[Tuple[str, Optional[datetime]]]]):
        try:
            return read()
        except Exception as exc:  # noqa: BLE001
            report.failed.append((f"<list {label}>", type(exc).__name__))
            return []

    def _service(name: str) -> Any:
        try:
            return client(name)
        except Exception as exc:  # noqa: BLE001 - one service must not end the sweep
            report.failed.append((f"<client {name}>", type(exc).__name__))
            return None

    # S3 is global; a bucket's CreationDate is its age.
    s3 = _service("s3")

    def _buckets():
        nonlocal now
        answer = s3.list_buckets()
        now = _service_clock(report, now, _aws_service_time(answer))
        return [(b["Name"], b.get("CreationDate")) for b in answer.get("Buckets", [])]

    buckets = [] if s3 is None else _listing("s3", _buckets)
    s3_resource = None
    for name in _select(names, buckets, now=now, after=after, report=report):
        if _bootstrap_bucket(s3, name):
            continue
        s3_resource = s3_resource or resource("s3")
        report.drop(name, lambda name=name: _empty_and_delete_bucket(s3_resource, s3, name))

    glue = _service("glue")

    def _glue_databases():
        found = []
        for page in glue.get_paginator("get_databases").paginate():
            found.extend((d["Name"], d.get("CreateTime")) for d in page.get("DatabaseList", []))
        return found

    def _drop_glue(name: str) -> None:
        for page in glue.get_paginator("get_tables").paginate(DatabaseName=name):
            for table in page.get("TableList", []):
                glue.delete_table(DatabaseName=name, Name=table["Name"])
        glue.delete_database(Name=name)

    glue_found = [] if glue is None else _listing("glue", _glue_databases)
    for name in _select(names, glue_found, now=now, after=after, report=report):
        report.drop(name, lambda name=name: _drop_glue(name))

    kinesis = _service("kinesis")

    def _streams():
        found = []
        for page in kinesis.get_paginator("list_streams").paginate():
            found.extend(
                (s["StreamName"], s.get("StreamCreationTimestamp"))
                for s in page.get("StreamSummaries", [])
            )
        return found

    streams = [] if kinesis is None else _listing("kinesis", _streams)
    for name in _select(names, streams, now=now, after=after, report=report):
        report.drop(
            name,
            lambda name=name: kinesis.delete_stream(StreamName=name, EnforceConsumerDeletion=True),
        )

    lam = _service("lambda")

    def _functions():
        found = []
        for page in lam.get_paginator("list_functions").paginate():
            found.extend(
                (f["FunctionName"], _parse_aws_time(f.get("LastModified")))
                for f in page.get("Functions", [])
            )
        return found

    functions = [] if lam is None else _listing("lambda", _functions)
    for name in _select(names, functions, now=now, after=after, report=report):
        report.drop(name, lambda name=name: lam.delete_function(FunctionName=name))

    sfn = _service("stepfunctions")
    machines = {}

    def _state_machines():
        found = []
        for page in sfn.get_paginator("list_state_machines").paginate():
            for machine in page.get("stateMachines", []):
                machines[machine["name"]] = machine["stateMachineArn"]
                found.append((machine["name"], machine.get("creationDate")))
        return found

    state_machines = [] if sfn is None else _listing("stepfunctions", _state_machines)
    for name in _select(names, state_machines, now=now, after=after, report=report):
        report.drop(
            name, lambda name=name: sfn.delete_state_machine(stateMachineArn=machines[name])
        )

    rs = _service("redshift-serverless")
    if rs is None:
        return report
    workgroups = _listing(
        "redshift-serverless workgroups",
        lambda: [
            (w["workgroupName"], w.get("creationDate"))
            for w in rs.list_workgroups().get("workgroups", [])
        ],
    )
    for name in _select(names, workgroups, now=now, after=after, report=report):
        report.drop(name, lambda name=name: rs.delete_workgroup(workgroupName=name))
    namespaces = _listing(
        "redshift-serverless namespaces",
        lambda: [
            (n["namespaceName"], n.get("creationDate"))
            for n in rs.list_namespaces().get("namespaces", [])
        ],
    )
    for name in _select(names, namespaces, now=now, after=after, report=report):
        report.drop(name, lambda name=name: rs.delete_namespace(namespaceName=name))
    return report


# ---------------------------------------------------------------------------
# Google Cloud
# ---------------------------------------------------------------------------


def _gcp_service_time(client: Callable[[str], Any]) -> Optional[datetime]:
    """BigQuery's own ``CURRENT_TIMESTAMP()`` as an aware time, or ``None``."""
    try:
        rows = (
            client("bigquery")
            .query("SELECT CURRENT_TIMESTAMP() AS now")
            .result(timeout=_CLOCK_TIMEOUT)
        )
        value = next(iter(rows))[0]
    except Exception:  # noqa: BLE001 - any failure means "use the local clock"
        return None
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value
    return None


def sweep_gcp(
    client: Callable[[str], Any],
    project: str,
    names: LiveNames,
    *,
    after: timedelta,
    now: Optional[datetime] = None,
) -> SweepReport:
    """Drop this run's GCP objects and other runs' stale ones.

    BigQuery datasets (with their tables) and GCS buckets report a creation time.
    Pub/Sub topics and subscriptions do not, so only this run's own are dropped.

    Ages are measured on the service's clock: ``now`` is BigQuery's
    ``CURRENT_TIMESTAMP()``, so a machine whose clock runs fast cannot make another run's
    fresh objects look stale. An explicit ``now`` wins; the local clock is used only when
    the query is unavailable or its answer is not a timezone-aware time.
    """
    report = SweepReport("GCP")
    now = _start_clock(report, now)
    if report.clock != "explicit":
        now = _service_clock(report, now, _gcp_service_time(client))

    try:
        bq = client("bigquery")
        datasets = []
        for item in bq.list_datasets():
            dataset_id = item.dataset_id
            created = None
            if names.in_family(dataset_id) and not names.owns(dataset_id):
                with contextlib.suppress(Exception):
                    created = bq.get_dataset(item.reference).created
            datasets.append((dataset_id, created))
    except Exception as exc:  # noqa: BLE001
        report.failed.append(("<list bigquery>", type(exc).__name__))
        datasets = []
    for name in _select(names, datasets, now=now, after=after, report=report):
        report.drop(
            name,
            lambda name=name: bq.delete_dataset(name, delete_contents=True, not_found_ok=True),
        )

    try:
        gcs = client("storage")
        buckets = {b.name: b for b in gcs.list_buckets(prefix=names.prefix)}
    except Exception as exc:  # noqa: BLE001
        report.failed.append(("<list storage>", type(exc).__name__))
        buckets = {}

    def _drop_bucket(name: str) -> None:
        bucket = gcs.bucket(name)
        for blob in bucket.list_blobs():
            blob.delete()
        bucket.delete(force=True)

    gcs_candidates = [(name, getattr(b, "time_created", None)) for name, b in buckets.items()]
    for name in _select(names, gcs_candidates, now=now, after=after, report=report):
        report.drop(name, lambda name=name: _drop_bucket(name))

    try:
        publisher = client("pubsub_publisher")
        topics = {
            t.name.rsplit("/", 1)[-1]: t.name
            for t in publisher.list_topics(request={"project": f"projects/{project}"})
        }
        subscriber = client("pubsub_subscriber")
        subscriptions = {
            s.name.rsplit("/", 1)[-1]: s.name
            for s in subscriber.list_subscriptions(request={"project": f"projects/{project}"})
        }
    except Exception as exc:  # noqa: BLE001
        report.failed.append(("<list pubsub>", type(exc).__name__))
        topics, subscriptions = {}, {}
    for name in _select(
        names, [(n, None) for n in subscriptions], now=now, after=after, report=report
    ):
        report.drop(
            name,
            lambda name=name: subscriber.delete_subscription(
                request={"subscription": subscriptions[name]}
            ),
        )
    for name in _select(names, [(n, None) for n in topics], now=now, after=after, report=report):
        report.drop(name, lambda name=name: publisher.delete_topic(request={"topic": topics[name]}))
    return report


__all__ = ["BOOTSTRAP_TAG", "SweepReport", "sweep_aws", "sweep_gcp", "sweep_snowflake"]
