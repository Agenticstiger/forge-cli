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

import time
from pathlib import Path
from typing import Any, Mapping, Optional

from fluid_build.streaming.compiler import FlinkArtifacts, managed_config
from fluid_build.streaming.gateway import GatewayClient
from fluid_build.streaming.policy import (
    refuse_unless_catalog_targets_allowed,
    refuse_unless_contract_sql_allowed,
    refuse_unless_gateway_allowed,
    refuse_unless_source_hosts_allowed,
)
from fluid_build.streaming.runtime import StreamingError, _catalog_uri

#: A job in any of these states is over; every other state is a job that holds the table.
_OVER = {"FINISHED", "CANCELED", "FAILED"}
_LOCK_SECONDS = 900


def _quote(value: str) -> str:
    from fluid_build.providers._sql_safety import quote_ansi_string_literal

    return quote_ansi_string_literal(value)


def preflight(
    contract: Mapping[str, Any],
    compiled: tuple[tuple[Mapping[str, Any], FlinkArtifacts], ...],
    environ: Optional[Mapping[str, str]] = None,
) -> None:
    """The operator's policy for every session build, before any request or any change."""
    for build, artifact in compiled:
        cfg = managed_config(build) or {}
        session = cfg["session"]
        token_env = (session.get("auth") or {}).get("tokenEnv")
        refuse_unless_gateway_allowed(
            artifact.extra["gateway"], token_env=token_env, environ=environ
        )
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
) -> dict[str, Any]:
    """The run record: where, which job, which plan, and the savepoint when there was one.

    Never the SQL, never a token.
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
    with store.acquire_lock(
        "flink-session", f"{product}.{artifact.build_id}", _LOCK_SECONDS, "abort"
    ):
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
                if running:
                    job = running[0]
                    if mode == "create-only":
                        raise StreamingError(f"Managed Flink job {prefix} already exists")
                    if job.get("job name") == artifact.extra["jobName"]:
                        return {
                            "build": artifact.build_id,
                            "status": "unchanged",
                            "digest": artifact.digest,
                            "jobId": job.get("job id"),
                        }
                    raise StreamingError(
                        f"A different plan of {artifact.build_id} is running "
                        f"(job {job.get('job id')}); replacing it needs the savepoint upgrade"
                    )
                job_id = _submit_statements(client, handle, artifact)
                jobs = _wait_until_running(
                    client, handle, prefix, job_id, time.monotonic() + timeout_seconds
                )
                if len(jobs) > 1:
                    ids = ", ".join(sorted(str(j.get("job id")) for j in jobs))
                    raise StreamingError(
                        f"{len(jobs)} jobs named {prefix}:* are running after the submit "
                        f"({ids}); another apply raced this one. Nothing was stopped"
                    )
            finally:
                client.close_session(handle)
    record = _record(store, product, artifact, started, job_id, None)
    report = current_apply_run()
    if report is not None:
        report.record_build(build_id=artifact.build_id, status="succeeded", run=record)
    return {
        "build": artifact.build_id,
        "status": "running",
        "digest": artifact.digest,
        "jobId": job_id,
    }


def _submit_statements(client: GatewayClient, handle: str, artifact: FlinkArtifacts) -> str:
    """The job's name and settings, then its statements, in the one session; the INSERT's job id."""
    client.execute(handle, f"SET {_quote('pipeline.name')} = {_quote(artifact.extra['jobName'])}")
    for key, value in artifact.settings:
        client.execute(handle, f"SET {_quote(key)} = {_quote(value)}")
    job_id: Optional[str] = None
    for statement in artifact.statements:
        result = client.execute(handle, statement)
        if result.job_id:
            job_id = result.job_id
    if job_id is None:
        raise StreamingError("The gateway returned no job id for the INSERT")
    return job_id
