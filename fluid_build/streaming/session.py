# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Deploy managed Flink builds of ``management: session`` through a SQL Gateway.

A build is a job named ``forge:<product>/<build>:<digest16>``. What is running is found by
that name alone, with ``SHOW JOBS``: the same digest running means there is nothing to do,
no job means submit, another digest of the same build is a plan change. Two jobs under one
build's prefix are refused and nothing is stopped: which of them is right is not for a
tool to guess.

Nothing here dials the gateway before the operator's policy has passed for every build.
"""

from __future__ import annotations

import contextlib
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

from fluid_build.streaming._apply_lock import LockBusy, exclusive
from fluid_build.streaming.compiler import FlinkArtifacts, managed_config
from fluid_build.streaming.gateway import GatewayClient
from fluid_build.streaming.policy import (
    refuse_unless_catalog_targets_allowed,
    refuse_unless_contract_sql_allowed,
    refuse_unless_dead_letter_allowed,
    refuse_unless_gateway_allowed,
    refuse_unless_source_hosts_allowed,
)
from fluid_build.streaming.runtime import StreamingError, _catalog_uri
from fluid_build.streaming.target_schema import DESCRIBE_VERSIONS, describe_message, differences

#: A job in any of these states is over; every other state is a job that holds the table.
_OVER = {"FINISHED", "CANCELED", "FAILED"}
_LOCK_SECONDS = 900


@contextlib.contextmanager
def _build_lock(store: Any, product: str, build_id: str) -> Iterator[None]:
    """The apply lock of one build: a file under its run directory, made with O_EXCL."""
    path = store._build_dir(product, build_id) / "apply.lock"
    try:
        with exclusive(path, _LOCK_SECONDS):
            yield
    except LockBusy as busy:
        raise StreamingError(
            f"Another apply of build {product}/{build_id} is running ({busy.holder}); "
            f"nothing was changed. Wait for it, or remove {path} if that process is gone"
        ) from None


def _quote(value: str) -> str:
    from fluid_build.providers._sql_safety import quote_ansi_string_literal

    return quote_ansi_string_literal(value)


#: The key that restores a job from a savepoint, by Flink ``(major, minor)``. FLIP-406 renamed
#: it in 1.20; a version this has not been run on is refused rather than guessed.
_RESTORE_KEYS = {
    (1, 18): "execution.savepoint.path",
    (1, 19): "execution.savepoint.path",
    (1, 20): "execution.state-recovery.path",
}
_JOB_ID = re.compile(r"^[0-9a-f]{32}\Z")
_SAVEPOINT = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:/[^\s'\"\\]+\Z")


def _restore_key(client: GatewayClient) -> str:
    version = client.flink_version()
    key = _RESTORE_KEYS.get(version)
    if key is None:
        raise StreamingError(
            f"The cluster runs Flink {version[0]}.{version[1]}; a changed plan is replaced "
            f"through a savepoint only on {', '.join(f'{a}.{b}' for a, b in sorted(_RESTORE_KEYS))}"
        )
    return key


def gateway_policy(
    compiled: tuple[tuple[Mapping[str, Any], FlinkArtifacts], ...],
    environ: Optional[Mapping[str, str]] = None,
) -> None:
    """Which gateways this machine may send SQL to, and which topic may take dead letters.

    Asked for verify and diff as for apply, before any request is made.
    """
    for build, artifact in compiled:
        refuse_unless_gateway_allowed(
            artifact.extra["gateway"], token_env=_token_env(build), environ=environ
        )
        refuse_unless_dead_letter_allowed(
            managed_config(build) or {}, artifact.dead_letter_topic, environ
        )


def preflight(
    contract: Mapping[str, Any],
    compiled: tuple[tuple[Mapping[str, Any], FlinkArtifacts], ...],
    environ: Optional[Mapping[str, str]] = None,
) -> None:
    """The operator's policy for every session build, before any request or any change."""
    gateway_policy(compiled, environ)
    for build, artifact in compiled:
        cfg = managed_config(build) or {}
        refuse_unless_contract_sql_allowed(contract.get("id"), build, environ)
        # The cluster resolves these names, as a pod does for the operator.
        refuse_unless_catalog_targets_allowed(
            cfg,
            _catalog_uri(contract, artifact),
            s3_endpoint=(cfg.get("catalogProperties") or {}).get("s3.endpoint"),
            pod_side=True,
            environ=environ,
        )
        refuse_unless_source_hosts_allowed(cfg, environ=environ)


def _active_jobs(client: GatewayClient, handle: str, prefix: str) -> list[dict[str, Any]]:
    """The jobs of this build that are not over, by name; the rest of the cluster is not read."""
    found = []
    for row in client.rows(handle, "SHOW JOBS"):
        name = str(row.get("job name", ""))
        if (name == prefix or name.startswith(prefix + ":")) and (
            str(row.get("status", "")).upper() not in _OVER
        ):
            found.append(row)
    return found


def _wait_until_running(
    client: GatewayClient, handle: str, prefix: str, job_id: str, deadline: float
) -> list[dict[str, Any]]:
    """The build's active jobs once ``job_id`` is RUNNING; a job that ends first is an error."""
    while True:
        jobs = _active_jobs(client, handle, prefix)
        mine = [j for j in jobs if j.get("job id") == job_id]
        if mine and str(mine[0].get("status", "")).upper() == "RUNNING":
            return jobs
        if not mine:
            raise StreamingError(
                f"The job {job_id} ended before it was RUNNING; read the cluster's log for why"
            )
        if time.monotonic() >= deadline:
            raise StreamingError(f"The job {job_id} was not RUNNING before the timeout")
        time.sleep(1.0)


def _record(
    store: Any,
    product: str,
    artifact: FlinkArtifacts,
    started: str,
    job_id: str,
    savepoint: Optional[str],
    *,
    state: str = "running",
) -> dict[str, Any]:
    """The run record: where, which job, which plan, and the savepoint when there was one.

    ``state`` is ``running``, or ``stopped-for-upgrade``: the old job is stopped with its
    savepoint in this record and the new one is not running yet, so the next apply restores
    from it. Never the SQL, never a token.
    """
    from urllib.parse import urlsplit

    from fluid_build.build_runners._acquisition_common import generate_run_id, utc_now_iso

    record: dict[str, Any] = {
        "run_id": generate_run_id(),
        "state": "succeeded",
        "started_at": started,
        "finished_at": utc_now_iso(),
        "records_total": 0,
        "streams": [],
        "facets": {
            "flink_session": {
                "gateway": urlsplit(artifact.extra["gateway"]).netloc,
                "job_id": job_id,
                "job_name": artifact.extra["jobName"],
                "digest": artifact.digest,
                "savepoint_path": savepoint,
                "state": state,
            }
        },
    }
    store.write_run_record(product, artifact.build_id, record)
    return record


def submit(
    contract: Mapping[str, Any],
    compiled: tuple[tuple[Mapping[str, Any], FlinkArtifacts], ...],
    *,
    mode: str,
    dry_run: bool,
    workspace: Path,
    timeout_seconds: float,
    environ: Optional[Mapping[str, str]] = None,
) -> list[dict[str, Any]]:
    """Deploy each session build; ``preflight`` has passed. A dry run dials nothing."""
    results: list[dict[str, Any]] = []
    for build, artifact in compiled:
        if dry_run:
            results.append(
                {"build": artifact.build_id, "status": "planned", "digest": artifact.digest}
            )
            continue
        results.append(
            _submit_one(
                contract, build, artifact, mode, workspace, timeout_seconds, environ or None
            )
        )
    return results


def _submit_one(
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    artifact: FlinkArtifacts,
    mode: str,
    workspace: Path,
    timeout_seconds: float,
    environ: Optional[Mapping[str, str]],
) -> dict[str, Any]:
    from fluid_build.build_runners._acquisition_common import utc_now_iso
    from fluid_build.build_runners._state import FileStateStore
    from fluid_build.observability.apply_run import current_apply_run

    cfg = managed_config(build) or {}
    token_env = (cfg["session"].get("auth") or {}).get("tokenEnv")
    product = str(contract.get("id"))
    prefix = artifact.extra["jobNamePrefix"]
    started = utc_now_iso()
    store = FileStateStore(workspace / ".fluid")
    # One apply at a time per build on this machine, across the look at what runs and the
    # submit. Two machines can still race; the check after the submit catches that.
    with _build_lock(store, product, artifact.build_id):
        with GatewayClient(
            artifact.extra["gateway"], token_env=token_env, environ=environ
        ) as client:
            handle = client.open_session(f"forge:{product}/{artifact.build_id}")
            try:
                running = _active_jobs(client, handle, prefix)
                if len(running) > 1:
                    ids = ", ".join(sorted(str(j.get("job id")) for j in running))
                    raise StreamingError(
                        f"{len(running)} jobs named {prefix}:* are running ({ids}); nothing was "
                        "stopped. Stop the ones that are not this build's, then apply again"
                    )
                restore: Optional[tuple[str, str]] = None
                if running:
                    job = running[0]
                    if mode == "create-only":
                        raise StreamingError(f"Managed Flink job {prefix} already exists")
                    if job.get("job name") == artifact.extra["jobName"]:
                        running_now = str(job.get("status", "")).upper() == "RUNNING"
                        if running_now and _pending_savepoint(store, product, artifact.build_id):
                            # An upgrade started this job and its apply ended before it wrote
                            # the final record: settle it, so a later loss of the job does not
                            # restore from a savepoint older than the job's own state.
                            _record(store, product, artifact, started, str(job["job id"]), None)
                        return {
                            "build": artifact.build_id,
                            "status": "unchanged",
                            "digest": artifact.digest,
                            "jobId": job.get("job id"),
                        }
                    # The table is read before the old job is stopped: a table the plan
                    # cannot write to must leave the running job alone.
                    _prepare(client, handle, artifact)
                    # Checked before anything is stopped: an untested Flink is refused with
                    # the old job still running.
                    key = _restore_key(client)

                    def remember(saved: str) -> None:
                        # In the record as soon as the cluster has named it, before anything
                        # else can fail: the next apply restores from it.
                        _record(
                            store,
                            product,
                            artifact,
                            started,
                            str(job["job id"]),
                            saved,
                            state="stopped-for-upgrade",
                        )

                    path = _stop_with_savepoint(client, handle, job, remember)
                    restore = (key, path)
                else:
                    _prepare(client, handle, artifact)
                    pending = _pending_savepoint(store, product, artifact.build_id)
                    if pending is not None:
                        restore = (_restore_key(client), pending)
                try:
                    job_id = _submit_statements(client, handle, artifact, restore)
                    jobs = _wait_until_running(
                        client, handle, prefix, job_id, time.monotonic() + timeout_seconds
                    )
                except StreamingError as exc:
                    if restore is None:
                        raise
                    raise StreamingError(
                        f"{exc}. It was started from the savepoint {restore[1]}, which stays in "
                        "the build's latest run record under .fluid/runs, so the next apply restores "
                        "from it again; to start from nothing instead, remove that record"
                    ) from exc
                if len(jobs) > 1:
                    ids = ", ".join(sorted(str(j.get("job id")) for j in jobs))
                    raise StreamingError(
                        f"{len(jobs)} jobs named {prefix}:* are running after the submit "
                        f"({ids}); another apply raced this one. Nothing was stopped"
                    )
            finally:
                client.close_session(handle)
        # Still under the build's lock: another apply must not read the stopped-for-upgrade
        # record of this one, or write its own, before this one is final.
        record = _record(store, product, artifact, started, job_id, restore[1] if restore else None)
    report = current_apply_run()
    if report is not None:
        report.record_build(build_id=artifact.build_id, status="succeeded", run=record)
    return {
        "build": artifact.build_id,
        "status": "running",
        "digest": artifact.digest,
        "jobId": job_id,
    }


def _is_insert(statement: str) -> bool:
    """The statements that start the job: an INSERT, or the statement set of several."""
    head = statement.lstrip().upper()
    return head.startswith("INSERT ") or head.startswith("EXECUTE STATEMENT SET")


def _prepare(client: GatewayClient, handle: str, artifact: FlinkArtifacts) -> None:
    """Run the setup statements, then refuse a target table the plan cannot write to.

    The operator's runner does the same before its INSERT, so a session build is no easier
    on a table that drifted. A cluster whose ``DESCRIBE`` was not read is refused: an
    unchecked submit is never the fallback.
    """
    version = client.flink_version()
    if version not in DESCRIBE_VERSIONS:
        raise StreamingError(
            f"The cluster runs Flink {version[0]}.{version[1]}; the target table is checked "
            "with DESCRIBE, which was read on "
            f"{', '.join(f'{a}.{b}' for a, b in sorted(DESCRIBE_VERSIONS))} only, so the build "
            "is not submitted"
        )
    for statement in artifact.statements:
        if not _is_insert(statement):
            client.execute(handle, statement)
    target = artifact.extra["targetTable"]
    rows = client.rows(handle, f"DESCRIBE {target}")
    try:
        found = differences(artifact.target_fields, rows)
    except ValueError as exc:
        raise StreamingError(
            f"The target table {target} could not be checked: {exc}. No job was started"
        ) from None
    if found:
        raise StreamingError(describe_message(target, found))


def _submit_statements(
    client: GatewayClient,
    handle: str,
    artifact: FlinkArtifacts,
    restore: Optional[tuple[str, str]] = None,
) -> str:
    """The job's name, settings and restore point, then its INSERTs, in the one session.

    ``_prepare`` has run the setup statements in it. Returns the INSERT's job id.
    """
    client.execute(handle, f"SET {_quote('pipeline.name')} = {_quote(artifact.extra['jobName'])}")
    for key, value in artifact.settings:
        client.execute(handle, f"SET {_quote(key)} = {_quote(value)}")
    if restore is not None:
        client.execute(handle, f"SET {_quote(restore[0])} = {_quote(restore[1])}")
    job_id: Optional[str] = None
    for statement in artifact.statements:
        if not _is_insert(statement):
            continue
        result = client.execute(handle, statement)
        if result.job_id:
            job_id = result.job_id
    if job_id is None:
        raise StreamingError("The gateway returned no job id for the INSERT")
    return job_id


def _stop_with_savepoint(
    client: GatewayClient,
    handle: str,
    job: Mapping[str, Any],
    remember: Optional[Callable[[str], None]] = None,
) -> str:
    """Stop ``job`` with a savepoint and return its path; no path means the job is not replaced.

    ``remember`` is called with the path the moment the cluster has given it, before the
    checks that can still fail, so a failure after the stop does not lose the savepoint.
    """
    job_id = str(job.get("job id"))
    if not _JOB_ID.match(job_id):  # it goes into a statement: only 32 hex digits do
        raise StreamingError("The gateway listed a job whose id is not 32 hex digits")
    result = client.execute(handle, f"STOP JOB {_quote(job_id)} WITH SAVEPOINT")
    path = result.rows[0][0] if result.rows and result.rows[0] else None
    if not isinstance(path, str) or not _SAVEPOINT.match(path):
        raise StreamingError(
            f"Stopping job {job_id} returned no savepoint path that is safe to restore from"
            f"{f' (it returned {path!r})' if isinstance(path, str) else ''}, so no new job was "
            "started. Check that the cluster has a savepoint directory set, and read the "
            "savepoint of this job there before applying again"
        )
    if remember is not None:
        remember(path)
    still = [j for j in _active_jobs(client, handle, str(job.get("job name")).rsplit(":", 1)[0])]
    if any(j.get("job id") == job_id for j in still):
        raise StreamingError(
            f"Job {job_id} is still running after its stop (savepoint {path}); nothing was started"
        )
    return path


def _pending_savepoint(store: Any, product: str, build_id: str) -> Optional[str]:
    """The savepoint an upgrade took and has not restored from yet, if the last run says so."""
    latest = store.list_runs(product, build_id, limit=1)
    facet = (latest[0].get("facets") or {}).get("flink_session") if latest else None
    if isinstance(facet, Mapping) and facet.get("state") == "stopped-for-upgrade":
        path = facet.get("savepoint_path")
        if isinstance(path, str) and _SAVEPOINT.match(path):
            return path
    return None


def _session_jobs(
    artifact: FlinkArtifacts, token_env: Optional[str], environ: Optional[Mapping[str, str]]
) -> list[dict[str, Any]]:
    """The build's active jobs on its gateway, read in a session that is closed after."""
    with GatewayClient(artifact.extra["gateway"], token_env=token_env, environ=environ) as client:
        handle = client.open_session(f"forge:{artifact.extra['jobNamePrefix'][6:]}")
        try:
            return _active_jobs(client, handle, artifact.extra["jobNamePrefix"])
        finally:
            client.close_session(handle)


def _token_env(build: Mapping[str, Any]) -> Optional[str]:
    cfg = managed_config(build) or {}
    return (cfg["session"].get("auth") or {}).get("tokenEnv")


def verify_builds(
    contract: Mapping[str, Any],
    compiled: tuple[tuple[Mapping[str, Any], FlinkArtifacts], ...],
    environ: Optional[Mapping[str, str]] = None,
) -> list[dict[str, Any]]:
    """Evidence for each session build: its plan's job is RUNNING and the table is committing.

    The gateway does not offer checkpoint evidence, so the result says it was not checked;
    it is never filled in.
    """
    from fluid_build.streaming.runtime import _DeliveryPending, catalog_evidence

    gateway_policy(compiled, environ)
    results = []
    for build, artifact in compiled:
        jobs = _session_jobs(artifact, _token_env(build), environ)
        mine = [j for j in jobs if j.get("job name") == artifact.extra["jobName"]]
        if len(jobs) > 1:
            raise StreamingError(
                f"{len(jobs)} jobs named {artifact.extra['jobNamePrefix']}:* are running; "
                "one build has one job"
            )
        if not mine:
            what = "a different plan of it is running" if jobs else "it is not running"
            raise StreamingError(f"Build {artifact.build_id} is not at its planned job: {what}")
        if str(mine[0].get("status", "")).upper() != "RUNNING":
            raise _DeliveryPending(f"Job {mine[0].get('job id')} is {mine[0].get('status')}")
        evidence = catalog_evidence(contract, build, artifact)
        results.append(
            {
                "build": artifact.build_id,
                "status": "delivery-verified",
                "jobId": mine[0].get("job id"),
                "checkpointId": None,
                "checkpoint": "not checked: the gateway reports none",
                **evidence,
            }
        )
    return results


def inspect_builds(
    contract: Mapping[str, Any],
    compiled: tuple[tuple[Mapping[str, Any], FlinkArtifacts], ...],
    environ: Optional[Mapping[str, str]] = None,
) -> list[dict[str, Any]]:
    """Name and digest drift of each session build against the jobs its gateway holds.

    A job of another plan is ``pending`` (apply replaces it); two jobs under one build's
    name are ``drifted``, since nobody applied that.
    """
    preflight(contract, compiled, environ)
    results = []
    for build, artifact in compiled:
        jobs = _session_jobs(artifact, _token_env(build), environ)
        planned = artifact.extra["jobName"]
        row: dict[str, Any] = {"build": artifact.build_id, "plannedJob": planned}
        if len(jobs) > 1:
            row.update(status="drifted", has_drift=True, runningJobs=len(jobs))
        elif not jobs:
            row.update(status="pending", has_drift=False)
        elif jobs[0].get("job name") == planned:
            row.update(status="in-sync", has_drift=False, jobId=jobs[0].get("job id"))
        else:
            row.update(
                status="pending",
                has_drift=False,
                jobId=jobs[0].get("job id"),
                runningJob=jobs[0].get("job name"),
            )
        results.append(row)
    return results
