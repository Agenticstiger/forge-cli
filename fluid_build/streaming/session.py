# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Deploy managed Flink builds of ``management: session`` through a SQL Gateway.

A build is a job named ``forge:<product>/<build>:<digest16>``. What is running is found by
that name alone, with ``SHOW JOBS``: the same digest running means there is nothing to do,
no job means submit, another digest of the same build is a plan change. Two jobs under one
build's prefix are refused and nothing is stopped: which of them is right is not for a
tool to guess.

A run record is read back only if this machine wrote it (``fluid_build.util.record_trust``).
Before an old job is stopped for an upgrade a ``stop-requested`` record is written, so a stop
that is not confirmed is not forgotten: the next apply refuses until it is dealt with.

Nothing here dials the gateway before the operator's policy has passed for every build.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import stat
import time
from dataclasses import dataclass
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
from fluid_build.util import record_trust

LOG = logging.getLogger(__name__)

#: A job in any of these states is over; every other state is a job that holds the table.
_OVER = {"FINISHED", "CANCELED", "FAILED"}
_RECORD_BYTES = 1 << 20  # a run record is a few hundred bytes; more is not one of ours
_STATUS = re.compile(r"^[A-Z_]{2,16}\Z")
#: How long ``STOP JOB ... WITH SAVEPOINT`` may take. A large state needs far longer than the
#: gateway's generic statement deadline, and a stop that is given up on is not a stop that failed.
_STOP_DEADLINE = 900.0
_PENDING_STATES = ("stopped-for-upgrade", "stop-requested")
#: In every signed record, so that no other signed document (the mark) can pass for one.
_RECORD_KIND = "flink-session-run"


@contextlib.contextmanager
def _build_lock(store: Any, product: str, build_id: str, lease_seconds: float) -> Iterator[None]:
    """The apply lock of one build: a file under its run directory, made with O_EXCL.

    The lease is never renewed, so it must outlast everything one apply may legitimately do.
    """
    path = store._build_dir(product, build_id) / "apply.lock"
    try:
        with exclusive(path, lease_seconds):
            yield
    except LockBusy as busy:
        raise StreamingError(
            f"Another apply of build {product}/{build_id} is running ({busy.holder}); "
            f"nothing was changed. Wait for it, or remove {path} if that process is gone"
        ) from None


def _gateway_id(gateway: str) -> str:
    """A digest of the gateway's canonical address: lower-case scheme and host, no final slash."""
    from urllib.parse import urlsplit

    parts = urlsplit(gateway.strip())
    canonical = f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _lease_seconds(artifact: FlinkArtifacts, timeout_seconds: float) -> float:
    """The longest one apply can take: the stop and the wait for its result, every other
    statement and its result, and the wait for the new job to run."""
    # SHOW JOBS, DESCRIBE, the name, the settings, the restore key
    statements = len(artifact.statements) + len(artifact.settings) + 6
    each = 2 * GatewayClient.statement_deadline
    return 2 * _STOP_DEADLINE + statements * each + timeout_seconds + 60.0


def _scope(product: str, build_id: str) -> str:
    """What the latest-record mark is kept for: one build, whatever it is spelled to reach.

    Not the gateway: one gateway has many spellings (userinfo, an explicit default port, a
    host alias) and the allowlist reads the host only, so a mark per spelling could be gone
    around by changing it. The gateway is a field every record is checked against instead.
    """
    return hashlib.sha256("\0".join((product, build_id)).encode("utf-8")).hexdigest()


def _after(run_id: str) -> str:
    """A run id above ``run_id``, in the same shape: for a clock that went back."""
    from fluid_build.build_runners._acquisition_common import (
        _BASE32_ALPHABET,
        _rand_b32,
        _to_base32,
    )

    millis = 0
    for char in run_id[2:12]:
        millis = millis * 32 + _BASE32_ALPHABET.index(char)
    return f"01{_to_base32(millis + 1, width=10)}{_rand_b32(6)}"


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


def _build_jobs(client: GatewayClient, handle: str, prefix: str) -> list[dict[str, Any]]:
    """Every job of this build, over or not, by name; the rest of the cluster is not read."""
    found = []
    for row in client.rows(handle, "SHOW JOBS"):
        name = str(row.get("job name", ""))
        if name == prefix or name.startswith(prefix + ":"):
            found.append(row)
    return found


def _is_over(job: Mapping[str, Any]) -> bool:
    return str(job.get("status", "")).upper() in _OVER


def _active_jobs(client: GatewayClient, handle: str, prefix: str) -> list[dict[str, Any]]:
    """The jobs of this build that are not over, by name."""
    return [row for row in _build_jobs(client, handle, prefix) if not _is_over(row)]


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
    job_name: Optional[str] = None,
    require_mark: bool = False,
) -> dict[str, Any]:
    """The run record: where, which job, which plan, and the savepoint when there was one.

    ``state`` is ``running``; ``stop-requested``, written before the old job's stop is sent
    (``job_id`` and ``job_name`` are the old job's), so that a stop that is not confirmed is not
    forgotten; or ``stopped-for-upgrade``: the old job is stopped with its savepoint in this
    record and the new one is not running yet, so the next apply restores from it. Never the
    SQL, never a token. The record carries this machine's check (see
    :mod:`fluid_build.util.record_trust`), which is what lets a later apply believe it.
    """
    from urllib.parse import urlsplit

    from fluid_build.build_runners._acquisition_common import generate_run_id, utc_now_iso
    from fluid_build.observability.secret_redactor import redact_value

    gateway_id = _gateway_id(artifact.extra["gateway"])
    scope = _scope(product, artifact.build_id)
    run_id = generate_run_id()
    mark = record_trust.latest(scope)
    if mark is not None and run_id <= mark:  # the clock went back: ids never do
        with contextlib.suppress(ValueError):
            run_id = _after(mark)
    record: dict[str, Any] = {
        "kind": _RECORD_KIND,
        "run_id": run_id,
        "state": "succeeded",
        "started_at": started,
        "finished_at": utc_now_iso(),
        "records_total": 0,
        "streams": [],
        "facets": {
            "flink_session": {
                "gateway": urlsplit(artifact.extra["gateway"]).netloc,
                "gateway_id": gateway_id,
                "product": product,
                "build": artifact.build_id,
                "job_id": job_id,
                "job_name": job_name or artifact.extra["jobName"],
                "prefix": artifact.extra["jobNamePrefix"],
                "digest": artifact.digest,
                "savepoint_path": savepoint,
                "state": state,
            }
        },
    }
    # Signed as it will be stored: the store redacts a record, and the check is over those bytes.
    try:
        record = record_trust.sign(redact_value(record))
    except record_trust.RecordTrustError as exc:
        LOG.warning("%s; this record is written without it", exc)
    store.write_run_record(product, artifact.build_id, record)
    kept = False
    try:  # after the record: a mark that is ahead of the files would refuse a real one
        kept = record_trust.remember_latest(scope, run_id)
    except (OSError, record_trust.RecordTrustError) as exc:
        LOG.warning("The latest-record mark could not be kept (%s)", type(exc).__name__)
    if not kept:
        if require_mark:  # nothing has been changed yet: take the record back and refuse
            with contextlib.suppress(OSError):
                store._run_record_path(product, artifact.build_id, run_id).unlink()
            raise StreamingError(
                "The mark of the latest run record could not be kept (the trust folder under "
                "FLUID_USER_HOME is locked or cannot be written), so the stop was not sent. "
                "Nothing was changed; apply again, or point FLUID_USER_HOME at a writable folder"
            )
        from fluid_build._console import warning

        warning(
            f"The mark of the latest run record of build {product}/{artifact.build_id} could not "
            "be kept (the trust folder under FLUID_USER_HOME is locked or cannot be written): "
            "if a newer record is deleted later, an older one may be restored from"
        )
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
    try:
        # Makes this machine's key if it has none, and proves that a mark can be written beside
        # it, before anything is changed: a key or folder that cannot be trusted or written
        # stops the apply here, not between the stop and the record.
        kept = record_trust.can_keep()
    except record_trust.RecordTrustError as exc:
        raise StreamingError(f"{exc}. Nothing was changed") from None
    if not kept:
        raise StreamingError(
            "No key and no mark of the latest run record can be kept on this machine (its state "
            "folder cannot be written), and a record without them is not believed by the next "
            "apply. Set "
            "FLUID_USER_HOME to a folder this account can write, then apply again. Nothing "
            "was changed"
        )
    # One apply at a time per build on this machine, across the look at what runs and the
    # submit. Two machines can still race; the check after the submit catches that.
    with _build_lock(store, product, artifact.build_id, _lease_seconds(artifact, timeout_seconds)):
        with GatewayClient(
            artifact.extra["gateway"], token_env=token_env, environ=environ
        ) as client:
            handle = client.open_session(f"forge:{product}/{artifact.build_id}")
            try:
                build_jobs = _build_jobs(client, handle, prefix)
                running = [j for j in build_jobs if not _is_over(j)]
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
                        if running_now and _pending(store, product, artifact, refuse=False):
                            # An upgrade started this job and its apply ended before it wrote
                            # the final record (or a stop was never confirmed and the job is
                            # here): settle it, so a later loss of the job does not restore
                            # from a savepoint older than the job's own state.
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

                    def remember(saved: str) -> bool:
                        # In the record as soon as the cluster has named it, before anything
                        # else can fail: the next apply restores from it.
                        from fluid_build.observability.secret_redactor import redact_value

                        if redact_value(saved) != saved:  # a record would hold the masked path
                            # Not shown: the screen masks it too, and the cluster has the path.
                            stopped = str(job["job id"])
                            shown = f" {stopped}" if _JOB_ID.match(stopped) else ""
                            raise StreamingError(
                                f"The job{shown} is stopped and no new job was started: its "
                                "savepoint's path holds text that a run record would mask, so "
                                "it is not shown here and not recorded. The stop wrote the "
                                "savepoint into the cluster's savepoint directory. The "
                                "stop-requested run record stays, and the next apply refuses "
                                "until it is dealt with. "
                                + _manual_route(
                                    artifact,
                                    where="Read the savepoint's path in the cluster's savepoint "
                                    "directory",
                                )
                            )
                        try:
                            record = _record(
                                store,
                                product,
                                artifact,
                                started,
                                str(job["job id"]),
                                saved,
                                state="stopped-for-upgrade",
                            )
                            return record_trust.FIELD in record
                        except OSError as exc:
                            raise StreamingError(
                                f"Job {job['job id']} is stopped, and its savepoint {saved} "
                                f"could not be recorded ({type(exc).__name__}), so no new job "
                                f"was started. {_manual_route(artifact, saved)}"
                            ) from None

                    def requested() -> Path:
                        # Before the stop is sent: a stop that is not confirmed is not forgotten.
                        record = _record(
                            store,
                            product,
                            artifact,
                            started,
                            str(job["job id"]),
                            None,
                            state="stop-requested",
                            job_name=str(job.get("job name")),
                            require_mark=True,
                        )
                        return Path(
                            store._run_record_path(product, artifact.build_id, record["run_id"])
                        )

                    path = _stop_with_savepoint(client, handle, job, artifact, remember, requested)
                    restore = (key, path)
                else:
                    # Before anything is created: a record that is not this machine's refuses.
                    pending = _pending(store, product, artifact)
                    if pending is not None and pending.savepoint is None:
                        raise StreamingError(
                            f"A stop of job {pending.job_id} of build {product}/{artifact.build_id} "
                            f"was requested by an earlier apply and never confirmed (run record "
                            f"{ascii(str(pending.path))}). The cluster may have written a "
                            "savepoint for it in its savepoint directory, and no new job was "
                            f"started without it. {_manual_route(artifact)}"
                        )
                    if pending is None:
                        _warn_if_ended_jobs(store, product, artifact, build_jobs, cfg["source"])
                    _prepare(client, handle, artifact)
                    if pending is not None:
                        restore = (_restore_key(client), str(pending.savepoint))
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
    artifact: FlinkArtifacts,
    remember: Optional[Callable[[str], bool]] = None,
    requested: Optional[Callable[[], Path]] = None,
) -> str:
    """Stop ``job`` with a savepoint and return its path; no path means the job is not replaced.

    ``requested`` writes the ``stop-requested`` record and is called before the stop is sent.
    ``remember`` is called with the path the moment the cluster has given it, before the
    checks that can still fail, so a failure after the stop does not lose the savepoint.
    A stop that is not confirmed (the deadline, or a gateway error) may still finish on the
    cluster: it is reported as such and the ``stop-requested`` record stays.
    """
    job_id = str(job.get("job id"))
    if not _JOB_ID.match(job_id):  # it goes into a statement: only 32 hex digits do
        raise StreamingError("The gateway listed a job whose id is not 32 hex digits")
    marker = requested() if requested is not None else None
    prefix = str(job.get("job name")).rsplit(":", 1)[0]
    try:
        result = client.execute(
            handle, f"STOP JOB {_quote(job_id)} WITH SAVEPOINT", deadline=_STOP_DEADLINE
        )
    except StreamingError as exc:
        alive = False
        try:
            alive = any(j.get("job id") == job_id for j in _active_jobs(client, handle, prefix))
            now = "the job is still running" if alive else "the job is not running any more"
        except StreamingError:
            now = "the job could not be looked up again"
        kept = f"The run record {ascii(str(marker))} was kept. " if marker else ""
        if alive:
            advice = (
                "A job that is still running was not stopped, so the next apply takes the "
                "upgrade path again and nothing else is needed; if the stop does finish first, "
                f"the next apply refuses and names that record. {kept}"
            )
        else:
            advice = (
                "The stop may have completed, and the cluster may still finish it and write a "
                f"savepoint that forge has no record of. {kept}The next apply refuses while it "
                "is the newest record. Find the savepoint in the cluster's savepoint directory. "
                f"{_manual_route(artifact)}. "
            )
        raise StreamingError(
            f"The stop of job {job_id} was not confirmed ({exc}); {now}. {advice}"
            "No new job was started"
        ) from None
    path = result.rows[0][0] if result.rows and result.rows[0] else None
    if not isinstance(path, str) or not _SAVEPOINT.match(path):
        raise StreamingError(
            f"Stopping job {job_id} returned no savepoint path that is safe to restore from"
            f"{f' (it returned {path!r})' if isinstance(path, str) else ''}, so no new job was "
            "started. Check that the cluster has a savepoint directory set, and read the "
            "savepoint of this job there before applying again"
        )
    recorded = remember(path) if remember is not None else False
    if marker is not None and recorded:  # the savepoint is in a newer, signed record
        marker.unlink(missing_ok=True)
    still = _active_jobs(client, handle, prefix)
    if any(j.get("job id") == job_id for j in still):
        raise StreamingError(
            f"Job {job_id} is still running after its stop (savepoint {path}); nothing was started"
        )
    return path


def _warn_if_ended_jobs(
    store: Any,
    product: str,
    artifact: FlinkArtifacts,
    build_jobs: list[dict[str, Any]],
    source: Mapping[str, Any],
) -> None:
    """Say so when a new job starts without the state a record of this machine should give it.

    Always a warning, never a refusal. A mark says this machine signed a record for the build,
    but no record that counts (the same test as ``_pending``) is left, or the newest is older
    than the mark: a record of this machine is missing. Or the newest record says a job runs, and
    none does: it ended by itself (:func:`_state_lost`). Or there is no mark and no record, and
    the gateway lists an ended job of the build: a savepoint an interrupted upgrade took is not
    known here.
    """
    from fluid_build._console import cprint_literal, warning

    ended = [j for j in build_jobs if _is_over(j)]
    build_id = artifact.build_id
    mark = record_trust.latest(_scope(product, build_id))
    counted = None
    for path, record in _records_newest_first(store, product, build_id):
        facet = _facet(record)
        if (
            facet is not None
            and _counts(path, record)
            and _mismatch(facet, product, artifact) is None
        ):
            counted = record
            break
    behind = counted is not None and mark is not None and str(counted.get("run_id")) < mark
    if mark is not None and (counted is None or behind):
        warning(
            f"Build {product}/{build_id}: a run record of this machine for it is missing "
            "(it was deleted or replaced, or another checkout of this contract on this machine "
            "applied the build later). The new job starts WITHOUT restored state: its offsets "
            "and aggregates start over. If an upgrade of this build was interrupted, restore by "
            "hand from the savepoint in the cluster's savepoint directory"
        )
        return
    if counted is not None:
        job_id, status = str((_facet(counted) or {}).get("job_id")), None
        # The last one that ran, which need not be the recorded one: a job started by hand, by
        # another machine, or too slowly for its apply to record it.
        shaped = [j for j in ended if _JOB_ID.match(str(j.get("job id")))]
        if shaped:
            last = max(shaped, key=lambda j: (_started(j), j.get("job id") == job_id))
            job_id, status = str(last.get("job id")), str(last.get("status", "")).upper()
        # Literal: a group id is the contract's text, and markup in it would be read as such.
        cprint_literal(
            f"⚠️  Build {product}/{build_id}: {_state_lost(artifact, job_id, status, source)}"
        )
        return
    if not ended:
        return
    last = max(ended, key=_started)
    job_id, status = str(last.get("job id")), str(last.get("status"))
    # What the gateway says is shown only when it has the shape of a job id and a status.
    what = f"{job_id} ({status})" if _JOB_ID.match(job_id) and _STATUS.match(status) else "one"
    more = f" and {len(ended) - 1} more" if len(ended) > 1 else ""
    warning(
        f"Build {product}/{build_id} has no run record from this machine, and the gateway "
        f"lists an ended job of it: {what}{more}. The new job starts WITHOUT restored state: "
        "its offsets and aggregates start over. If an upgrade of this build was interrupted, "
        "restore by hand from the savepoint in the cluster's savepoint directory (the machine "
        "that took it, if it still exists, holds the record of it)"
    )


def _started(job: Mapping[str, Any]) -> str:
    return str(job.get("start time", ""))


def _state_lost(
    artifact: FlinkArtifacts, job_id: str, status: Optional[str], source: Mapping[str, Any]
) -> str:
    """What a new job starts without when the last one ended by itself, and the way back.

    Forge does not restore here: its record holds the savepoint of the last upgrade at most,
    which is older than the state the job ended with, and the SQL Gateway does not name a
    checkpoint. What the cluster still has depends on how the job ended and on its settings
    (Flink's ``CheckpointProperties``): by default no checkpoint outlives a job, one can be kept
    for a job that failed or was cancelled, and none is for a job that finished.
    """
    known = status is not None and bool(_STATUS.match(status))
    shown = job_id if _JOB_ID.match(job_id) else "of its last run record"
    ended = f"ended ({status})" if known else "is not on the cluster any more"
    group = ascii(str(source.get("groupId")))
    if source.get("startupMode", "group-offsets") == "earliest-offset":
        reads = (
            "It reads the topic from the beginning again (startupMode: earliest-offset), so rows "
            "that are in the table already are written a second time"
        )
    else:
        reads = (
            f"It reads on from the offsets the consumer group {group} last committed; for a "
            "partition with none, or none any more, it reads from the beginning, which writes "
            "rows that are in the table already a second time"
        )
    if status == "FINISHED":
        kept = (
            "Flink keeps no checkpoint of a job that finished, but a savepoint taken when it was "
            "stopped by hand is still there"
        )
    else:
        kept = (
            "If the cluster keeps checkpoints (its setting "
            "execution.checkpointing.externalized-checkpoint-retention; Flink's default keeps "
            f"none), the last one is in its checkpoint directory, under {shown}"
        )
    return (
        f"job {shown} {ended}, and a new job starts WITHOUT its state: joins, aggregates and "
        f"windows start empty. {reads}. {kept}. To go back to one, stop the new job, then start "
        f"it by hand with the script `session/{artifact.build_id}/submit.sql` that `fluid "
        f"generate flink` writes, with a SET of the cluster's restore key ({_restore_keys()}) to "
        "its path before the INSERT"
    )


def _restore_keys() -> str:
    """The keys of :data:`_RESTORE_KEYS`, each with the Flink versions that take it."""
    keys: dict[str, list[str]] = {}
    for (major, minor), key in sorted(_RESTORE_KEYS.items()):
        keys.setdefault(key, []).append(f"{major}.{minor}")
    return ", ".join(f"{key} on Flink {' and '.join(v)}" for key, v in keys.items())


def _counts(path: Path, record: Any) -> bool:
    """Whether a record file is one this machine wrote, as a session run record, under its name."""
    return (
        record_trust.is_trusted(record)
        and record.get("kind") == _RECORD_KIND
        and path.stem == record.get("run_id")
    )


def _facet(record: Any) -> Optional[Mapping[str, Any]]:
    facets = record.get("facets") if isinstance(record, Mapping) else None
    facet = facets.get("flink_session") if isinstance(facets, Mapping) else None
    return facet if isinstance(facet, Mapping) else None


def _read_record(path: Path) -> Any:
    """One record file, or ``None``: regular files only (never a link or a pipe), 1 MiB at most."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        LOG.warning("The run record %s was skipped (%s)", ascii(path.name), type(exc).__name__)
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > _RECORD_BYTES:
            LOG.warning(
                "The run record %s was skipped (not a small regular file)", ascii(path.name)
            )
            return None
        raw = handle.read(_RECORD_BYTES + 1)
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        LOG.warning("The run record %s was skipped (not readable JSON)", ascii(path.name))
        return None


def _records_newest_first(store: Any, product: str, build_id: str) -> Iterator[tuple[Path, Any]]:
    """Every run record file of the build, newest name first; one that does not parse is skipped."""
    runs = store._build_dir(product, build_id) / "runs"
    if not runs.is_dir():
        return
    for path in sorted(runs.glob("*.json"), reverse=True):
        record = _read_record(path)
        if record is not None:
            yield path, record


@dataclass(frozen=True)
class _Pending:
    """What the last record this machine wrote says is unfinished.

    ``savepoint`` is the path an upgrade took (``stopped-for-upgrade``); it is ``None`` for a
    ``stop-requested`` record, a stop whose outcome is not known.
    """

    path: Path
    job_id: str
    savepoint: Optional[str]


def _manual_route(
    artifact: FlinkArtifacts, saved: Optional[str] = None, where: Optional[str] = None
) -> str:
    """The two ways out of a refusal, and which is which. Forge takes no savepoint from a flag."""
    where = where or (
        f"The savepoint is {saved}"
        if saved
        else "Read the `savepoint_path` field of that record file first (forge does not trust "
        "it); when it is empty, the savepoint is in the cluster's savepoint directory"
    )
    return (
        f"{where}. To continue from it, start the job by hand with the script "
        f"`session/{artifact.build_id}/submit.sql` that `fluid generate flink` writes (it holds "
        f"the job's name '{artifact.extra['jobName']}' and its settings, which the files of "
        "single statements do not), with a SET of the cluster's restore key "
        f"({_restore_keys()}) to the savepoint's path added before its INSERT; then delete that "
        "record file. To start without state instead (offsets and aggregates start over), delete that "
        "record file and apply again"
    )


def _mismatch(facet: Mapping[str, Any], product: str, artifact: FlinkArtifacts) -> Optional[str]:
    """Why a record this machine wrote is not about this build on this gateway, if it is not."""
    if facet.get("gateway_id") != _gateway_id(artifact.extra["gateway"]):
        return "another gateway"
    if (
        facet.get("product") != product
        or facet.get("build") != artifact.build_id
        or facet.get("prefix") != artifact.extra["jobNamePrefix"]
    ):
        return "another build"
    job_id = facet.get("job_id")
    if not (isinstance(job_id, str) and _JOB_ID.match(job_id)):
        return "no valid job id"
    return None


def _pending(
    store: Any, product: str, artifact: FlinkArtifacts, *, refuse: bool = True
) -> Optional[_Pending]:
    """The unfinished upgrade of this build, if the newest record this machine wrote says so.

    A record counts only if this machine signed it and it sits under its own run id (a copy
    under another name does not). The newest such record decides. With ``refuse``, a record
    that says an upgrade is pending is never quietly passed over: one this machine did not
    write, and that is the newest record of all, stops the apply (the savepoint it names may
    be the only copy of the state); so does one that names another gateway or build, and one
    that is older than the latest record this machine signed for the build (a rollback).
    Records that do not count and are not pending are skipped.
    """
    product_build = f"{product}/{artifact.build_id}"
    mark = record_trust.latest(_scope(product, artifact.build_id))
    newest = True
    for path, record in _records_newest_first(store, product, artifact.build_id):
        first, newest = newest, False
        facet = _facet(record)
        state = facet.get("state") if facet else None
        trusted = _counts(path, record)
        where = ascii(str(path))
        if not trusted:
            if refuse and first and state in _PENDING_STATES:
                raise StreamingError(
                    f"The run record {where} says an upgrade of build {product_build} is "
                    "pending, but this machine did not write it (or it was moved, or edited), "
                    "so its savepoint is not used and nothing was changed. "
                    f"{_manual_route(artifact)}"
                )
            continue
        if facet is None:
            continue
        problem = _mismatch(facet, product, artifact)
        if problem is not None:
            if refuse and state in _PENDING_STATES:
                raise StreamingError(
                    f"The run record {where} of build {product_build} names {problem}, so it "
                    f"is not used and nothing was changed. {_manual_route(artifact)}"
                )
            continue
        if state not in _PENDING_STATES:
            return None
        if refuse and mark is None:
            raise StreamingError(
                f"The run record {where} says an upgrade of build {product_build} is pending, "
                "but this machine keeps no mark of its latest record for the build, so that "
                "this is the latest cannot be shown and nothing was changed. "
                f"{_manual_route(artifact)}"
            )
        if refuse and mark is not None and str(record.get("run_id")) < mark:
            raise StreamingError(
                f"The run record {where} says an upgrade of build {product_build} is pending, "
                "but a newer record of this machine for the build is missing (it was deleted "
                "or replaced, or another checkout of this contract on this machine applied the "
                "build later), so an older state may be restored and nothing was changed. "
                f"{_manual_route(artifact)}"
            )
        saved = facet.get("savepoint_path")
        job_id = str(facet.get("job_id"))
        if state == "stop-requested":
            return _Pending(path, job_id, None)
        if isinstance(saved, str) and _SAVEPOINT.match(saved):
            return _Pending(path, job_id, saved)
        return None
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
