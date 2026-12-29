# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Cross-CLI run-id correlation.

The 11-stage pipeline issues separate ``fluid bundle``, ``fluid plan``,
``fluid apply``, ``fluid verify``, ``fluid publish`` invocations.
Without a shared run-id, OpenTelemetry spans emitted by each stage
land in unrelated traces — operators can't reconstruct "what
happened on Monday's deploy of orders_v1?" by ID.

This module provides a single canonical run-id resolver:

1. ``$FLUID_RUN_ID`` env var (operator override / CI injection).
2. The scheduler's run, for a command a scheduler started (:func:`scheduler_run`): an id
   derived from it, never persisted.
3. ``.fluid/run-id.txt`` (persisted between stages).
4. Newly-generated id (first stage of a run).

Every CLI stage that emits OTel spans should call
:func:`get_or_create_run_id` early and stamp the result onto its root
span via ``traced_span(name, {"fluid.run_id": run_id})``. The id is
short (12 chars) so it fits in span attributes without truncation.

For the staged copilot pipeline, the run_id flows from the staged
session into ``fluid.copilot.staged.invocation`` spans (see
``coordinator.py``). For non-AI commands (bundle / plan / apply),
the run_id is read from this module at command entry.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import stat
from pathlib import Path
from typing import Dict, Mapping, NamedTuple, Optional

from fluid_build import paths

LOG = logging.getLogger("fluid.observability.run_id")

#: Canonical env var name. Set to override the persisted id.
RUN_ID_ENV_VAR = "FLUID_RUN_ID"

#: Persisted file location relative to ``.fluid/`` of the workspace (the working directory, or
#: ``$FLUID_WORKSPACE_ROOT``: :func:`fluid_build.paths.workspace_root`). ``fluid ship``
#: deletes it when it starts a new run (:func:`clear_run_id`).
RUN_ID_FILE = "run-id.txt"

#: The scheduler's run a command belongs to, set by whatever started it: the job the scheduler
#: runs (Airflow's DAG id) and its run of that job (Airflow's run id, which is unique per DAG
#: only). The DAGs ``fluid generate schedule`` writes set them from Airflow's task context.
SCHEDULER_JOB_ENV = "FLUID_SCHEDULER_JOB"
SCHEDULER_RUN_ID_ENV = "FLUID_SCHEDULER_RUN_ID"


#: What a persisted id looks like: one name, never a path. Wide enough for what a CI system calls
#: a run (``8123456-2``, ``jenkins-loans-12``, ``manual__2026-12-24T10:00:00+00:00``).
_USUAL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+@=-]{0,127}\Z")


class SchedulerRun(NamedTuple):
    """A scheduler's run: the job it runs (None when not named) and the run's id."""

    job: Optional[str]
    run_id: str


def scheduler_run(environ: Mapping[str, str] = os.environ) -> Optional[SchedulerRun]:
    """The scheduler run this command belongs to, or None when no scheduler started it.

    Read from :data:`SCHEDULER_RUN_ID_ENV` with :data:`SCHEDULER_JOB_ENV`, else from the task
    context Airflow 2 and 3 export to every task (``AIRFLOW_CTX_DAG_RUN_ID`` with
    ``AIRFLOW_CTX_DAG_ID``; a BashOperator's command always has them). A pair comes whole from
    one of the two, so a run id is never paired with another source's job. A job with no run
    names no run.
    """
    for job, run in (
        (environ.get(SCHEDULER_JOB_ENV), environ.get(SCHEDULER_RUN_ID_ENV)),
        (environ.get("AIRFLOW_CTX_DAG_ID"), environ.get("AIRFLOW_CTX_DAG_RUN_ID")),
    ):
        run_id = (run or "").strip()
        if run_id:
            return SchedulerRun((job or "").strip() or None, run_id)
    return None


def _scheduled_run_id(run: SchedulerRun) -> str:
    """A run id of the usual shape that names ``run`` alone: the same for every command of one
    scheduler run, another for each other run. OpenLineage's Airflow integration names its runs
    the same way, from the DAG run rather than from anything kept on the worker."""
    text = json.dumps([run.job, run.run_id], ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()[:12]


def _generate_id() -> str:
    """Build a fresh run-id. 12 hex chars (48 bits) is plenty of entropy
    for a single workspace + short enough for OTel attribute tags."""
    return secrets.token_hex(6)


#: Where the id is kept below the workspace.
_PERSISTED = os.path.join(".fluid", RUN_ID_FILE)

#: The id of each workspace whose ``.fluid`` keeps none (a link there leads outside it), made
#: once and kept for the life of the process, so every caller in one command uses the same id.
_UNKEPT: Dict[str, str] = {}


def _workspace(workspace_root: Optional[Path] = None) -> Path:
    return workspace_root or paths.workspace_root()


def _kept_folder(root: Path) -> Optional[str]:
    """The folder ``.fluid`` names below ``root``, when it stays inside the workspace: a link
    there that leads outside it is neither read nor written through (``util/own_files``)."""
    base = os.path.realpath(root)
    folder = os.path.realpath(os.path.join(base, ".fluid"))
    if folder != base and not folder.startswith(base.rstrip(os.sep) + os.sep):
        return None
    return folder


def _run_id_folder(root: Path) -> Optional[str]:
    """``<workspace>/.fluid``, made when missing, or ``None`` when a link there leads outside the
    workspace: no id is then read from it or kept in it. A ``.fluid`` that cannot be made (a
    file of that name, a read-only checkout) raises, as a caller such as ``fluid ship`` says."""
    from fluid_build.util.own_files import OwnFileRefused, make_folder

    os.makedirs(root, exist_ok=True)  # the workspace itself, as its caller names it
    try:
        make_folder(_PERSISTED, root=root)
    except OwnFileRefused as refused:
        LOG.debug("run_id_folder_refused: %s", refused)
        return None
    return _kept_folder(root)


def _persisted_run_id(folder: str) -> Optional[str]:
    """The id a prior stage kept in ``folder`` (``.fluid``), or ``None``.

    Read only from a regular file at ``run-id.txt``, opened without following a link there:
    state is read only from regular files inside the workspace. A file that is not UTF-8 text
    raises, as it always did. Text that is not an id (:data:`_USUAL_ID`) counts as none: the
    file comes with the checkout, and stages name folders and reports by the id.
    """
    path = os.path.join(folder, RUN_ID_FILE)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        if os.path.islink(path):  # where there is no O_NOFOLLOW (Windows)
            return None
        fd = os.open(path, flags | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None  # missing, a link at the name (ELOOP), or unreadable
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return None
        text = handle.read().decode("utf-8-sig").strip()  # Windows editors write a BOM
    if text and not _USUAL_ID.match(text):
        LOG.warning(
            "run_id_not_read: %s holds no run id (a letter or digit, then at most 127 of letters, "
            "digits and . _ : + @ = -); set %s to name the run yourself",
            path,
            RUN_ID_ENV_VAR,
        )
        return None
    return text or None


def folder_name(run_id: str) -> str:
    """``run_id`` as the name of one folder. ``$FLUID_RUN_ID`` may be any text, and a project's
    ``.env`` may set it: what is not a usual id, or begins like a Windows drive (``D:x``), has
    every other character replaced."""
    if _USUAL_ID.match(run_id) and run_id[1:2] != ":":
        return run_id
    return re.sub(r"[^A-Za-z0-9_-]", "_", run_id)[:128]


def get_or_create_run_id(
    workspace_root: Optional[Path] = None,
    *,
    create_persisted_file: bool = True,
) -> str:
    """Return the active run-id, creating one if none exists.

    Resolution order:

    1. ``$FLUID_RUN_ID`` (env var override).
    2. The run of the scheduler that started this command (:func:`scheduler_run`): an id
       derived from it, the same for each command of that run, neither read from nor written
       to ``.fluid/run-id.txt``. A worker's checkout keeps that file from run to run, so
       reading it would give every scheduled run one id.
    3. ``.fluid/run-id.txt`` (persisted from a prior stage).
    4. Newly generated id, persisted to ``.fluid/run-id.txt`` when
       ``create_persisted_file=True`` (the default).

    Args:
        workspace_root: Workspace directory containing ``.fluid``.
            Defaults to the current working directory.
        create_persisted_file: When True (default), a freshly
            generated id is persisted to ``.fluid/run-id.txt`` so
            subsequent CLI invocations in the same workspace can
            correlate. Set False to suppress the side effect (tests).

    Returns:
        12-char hex run-id, e.g. ``"a3f9b21c44d8"``.
    """
    env_value = os.environ.get(RUN_ID_ENV_VAR)
    if env_value:
        return env_value.strip()

    scheduled = scheduler_run()
    if scheduled is not None:
        return _scheduled_run_id(scheduled)

    root = _workspace(workspace_root)
    folder = _run_id_folder(root)
    if folder is None:
        return _unkept_run_id(root)
    existing = _persisted_run_id(folder)
    if existing:
        return existing

    run_id = _generate_id()
    if create_persisted_file:
        _keep(root, folder, run_id)
    return run_id


def _unkept_run_id(root: Path) -> str:
    """The id of a command whose workspace keeps none: one per workspace for this process."""
    key = os.path.realpath(root)
    if key not in _UNKEPT:
        _UNKEPT[key] = _generate_id()
        LOG.warning(
            "run_id_not_kept: %s is a symbolic link that leads outside %s, so the run id is "
            "not kept there; this command uses its own",
            os.path.join(root, ".fluid"),
            root,
        )
    return _UNKEPT[key]


def _keep(root: Path, folder: str, run_id: str) -> None:
    """Write ``run_id`` to ``.fluid/run-id.txt`` as a regular file of its own: a link at the
    name, which :func:`_persisted_run_id` never reads, is removed first, so the id is never
    written to where it leads (``util/own_files`` would write through one that stays in
    ``.fluid``)."""
    from fluid_build.util.own_files import write_text

    path = os.path.join(folder, RUN_ID_FILE)
    try:
        if os.path.islink(path):
            os.unlink(path)
        write_text(_PERSISTED, run_id + "\n", root=root)
    except OSError as exc:
        LOG.debug("run_id_write_failed: path=%s error=%s", root / _PERSISTED, exc)


def clear_run_id(workspace_root: Optional[Path] = None) -> None:
    """Delete the persisted run-id file.

    ``fluid ship`` calls it when it starts a new run, so that the run does not
    take the id of an earlier, unrelated one in the same workspace.
    """
    folder = _kept_folder(_workspace(workspace_root))
    if folder is None:  # a ``.fluid`` that leads outside the workspace keeps no id of ours
        return
    persisted_path = Path(folder) / RUN_ID_FILE
    try:
        persisted_path.unlink(missing_ok=True)
    except OSError as exc:  # pragma: no cover
        LOG.debug("run_id_clear_failed: path=%s error=%s", persisted_path, exc)


def run_id_span_attribute(workspace_root: Optional[Path] = None) -> dict:
    """Convenience helper for OTel span emission.

    Returns ``{"fluid.run_id": <id>}`` ready to merge into a
    ``traced_span(name, {...})`` attributes dict. Operators query by
    this attribute in observability dashboards to group all spans
    from one logical pipeline run.
    """
    return {"fluid.run_id": get_or_create_run_id(workspace_root)}


__all__ = [
    "RUN_ID_ENV_VAR",
    "RUN_ID_FILE",
    "folder_name",
    "get_or_create_run_id",
    "SCHEDULER_JOB_ENV",
    "SCHEDULER_RUN_ID_ENV",
    "SchedulerRun",
    "scheduler_run",
    "clear_run_id",
    "run_id_span_attribute",
]
