# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Databricks jobs for dbt builds: FLUID ``builds[]`` → ``databricks_job`` + workspace files.

A dbt build whose ``execution.runtime.platform`` is ``databricks``
(:func:`~fluid_build.util.contract.is_databricks_job_build`) runs in the
workspace: one serverless job with a ``dbt_task``, which Databricks runs on the
SQL warehouse ``DATABRICKS_WAREHOUSE_ID`` names. No schema field is added
(fluid-schema 0.7.6); every input comes from the build:

* ``repository``: an ``https://`` Git URL is a GIT source. Its ref is exactly
  one of ``?branch=``, ``?tag=`` or ``?commit=``, three distinct settings in
  Databricks, and guessing a default branch is how the wrong code ships;
  ``&path=`` names a project below the repository root. Any other value is the
  local dbt project, found as the dbt runner finds it
  (``build_runners/dbt/runner.py::resolve_dbt_project_path``) and uploaded as
  ``databricks_workspace_file`` resources under the deploying identity's home,
  ``<home>/.fluid/<product>/<catalog.schema>/<build>/files``: the layout Databricks
  Asset Bundles deploy to (``<home>/.bundle/<bundle>/<target>/files``), so one
  product deployed to two schemas keeps two folders (``databricks_names.py``). Only what dbt reads
  is uploaded (``dbt_project.yml``, the package and selector files, and the
  directories its ``*-paths`` keys name), never ``profiles.yml``, a hidden file
  or a symbolic link.
* ``properties.select`` / ``models`` / ``model`` and ``vars``: the job runs
  ``dbt deps``, then ``dbt build`` with the selectors the local runner uses
  (``build_selectors``). A ``{{ env.* }}`` template in ``vars`` is refused on every
  path: the job's settings would hold its value in clear, and the apply path leaves it
  unrendered for that reason (``cli/_common.py::resolve_env_templates_in_contract``).
* ``execution.trigger``: a cron becomes ``schedule {}`` in Quartz
  (``util/cron.py::unix_to_quartz``) with its time zone as an exact zone id (Databricks
  reads a Java one, case-sensitive); ``continuous`` becomes ``continuous {}``,
  the Databricks trigger schema 0.7.6 named its own after (#734); ``manual``, or
  no trigger, a job nobody starts but a person or ``databricks jobs run-now``.
* ``execution.retries``, ``notifications``, ``runtime.timeout`` and
  ``runtime.serviceAccount``: the task's retries and timeout, the job's email
  notifications and its ``run_as``. An ``initialDelay`` needs ``maxAttempts`` of 2 or
  more. A continuous job takes no task retry policy, so its retries become
  ``task_retry_mode: ON_FAILURE`` and Databricks keeps the count and the backoff.
* ``exposes[].contract.dq.rules`` of each expose the build writes: one dbt test
  per check, uploaded beside the project under ``<test path>/fluid_dq/``
  (``databricks_dbt_tests.py``), which ``dbt build`` runs after the model; a
  rule no test can run is refused, and so is a Git source with rules, since no
  file can be added to a checkout.

The catalog and schema dbt writes to are those of the Databricks exposes the
build writes (``builds[].outputs``), which must share one. ``fluid validate``
does not check a templated ref, cron or time zone: the apply path checks the
value it renders. Everything the job would accept with exit 0 and not honour is
refused, as for tables.
"""

from __future__ import annotations

import base64
import functools
import json
import os
import re
import shlex
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)
from urllib.parse import SplitResult, parse_qs, urlsplit, urlunsplit

from ...attribution.keys import tags_for
from ...util.binding_paths import ENV_PLACEHOLDER_RE
from ...util.contract import builds_writing_expose, is_databricks_job_build
from ...util.cron import unix_to_quartz
from ..base import UnsupportedBindingError
from ..naming import TofuExpr, safe_ident, tofu_ref, unique_ident
from ..source import current_contract_source
from . import databricks_names as names
from .databricks_dbt_names import job_name_refusals, schemas_refusal
from .databricks_dbt_tests import rules_folders, runs_rules, written_tables
from .databricks_keys import REBUILD_FILE, REBUILD_TASK, REBUILD_TIMEOUT_SECONDS
from .databricks_retention import project_folder_is_absent

if TYPE_CHECKING:
    from ...build_runners.dbt.project_files import ProjectSelection

#: The serverless environment the dbt task runs in: client version 2 and the
#: dbt adapter, installed per run (Phase 0b ran exactly this against the provider).
ENVIRONMENT_VERSION = "2"
DBT_DATABRICKS = "dbt-databricks>=1.8.0,<2.0.0"

#: The service principals a contract may name as a job's run-as, by application id
#: (comma-separated). Unset, a contract can name none: a job runs as the applier.
RUN_AS_ALLOWLIST_ENV = "FLUID_DATABRICKS_RUN_AS_ALLOWLIST"

#: Workspace upload limits. Every file is base64 inside ``main.tf.json``, and the
#: provider allows "a few megabytes" per workspace file.
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_PROJECT_BYTES = 20 * 1024 * 1024
MAX_PROJECT_FILES = 1000

#: The tags every job carries. ``fluid apply --mode amend-and-build`` finds a build's job in
#: the apply's state by them (``build_runners/_databricks_job_run.py::jobs_in_state``).
PRODUCT_TAG = "fluid_product"
BUILD_TAG = "fluid_build"

#: The key of the job's dbt task: what a run's report finds the dbt output under.
DBT_TASK_KEY = "dbt"

#: The data source that names the deploying identity's home folder.
CURRENT_USER = "databricks_current_user"
_HOME = tofu_ref(f"data.{CURRENT_USER}.me.home")


def _under_home(prefix: str, suffix: str) -> TofuExpr:
    """``<prefix><home><suffix>``: the home reference stays an expression, and the
    suffix (file names come from the project) is escaped as the renderer escapes
    any other literal, so a file named ``${x}.sql`` cannot inject interpolation."""
    literal = suffix.replace("${", "$${").replace("%{", "%%{")
    return TofuExpr(prefix + _HOME + literal)


#: Git host → the Databricks ``git_source.provider`` value.
_GIT_PROVIDERS = {
    "github.com": "gitHub",
    "gitlab.com": "gitLab",
    "bitbucket.org": "bitbucketCloud",
    "dev.azure.com": "azureDevOpsServices",
}
_GIT_REFS = ("branch", "tag", "commit")
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*\Z")
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}\Z")
_REPO_PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+\Z")

#: ``1h``, ``30m``, ``45s``, ``2d``, a bare number of seconds, or ISO 8601 ``PT1H30M``.
_DURATION_RE = re.compile(r"^(\d+)\s*([smhd]?)$")
_ISO_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}

#: An email address (notifications) and a service principal's application id (``run_as``).
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_APPLICATION_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")


@dataclass(frozen=True)
class DbtJob:
    """One Databricks dbt job, as the planner lists it."""

    build_id: str
    name: str
    address: str
    source: str
    trigger: str
    files: Tuple[str, ...]
    #: Where the files go, below the applying identity's home (WORKSPACE source).
    root: str = ""
    #: The dbt tests its contract's DQ rules run as, by name (``databricks_dbt_tests.py``).
    tests: Tuple[str, ...] = ()
    #: Below ``root``, the folders such tests are run from and nothing but forge-cli writes;
    #: none for a Git source (``databricks_lost_state.remove_old_tests``).
    test_folders: Tuple[str, ...] = ()


@dataclass
class CompiledJobs:
    """The job resources for one contract, and every refusal."""

    #: ``(resource type, key, owner, body)``, each claimed by the caller.
    resources: List[Tuple[str, str, str, Dict[str, Any]]] = field(default_factory=list)
    data: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    refusals: List[UnsupportedBindingError] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    jobs: List[DbtJob] = field(default_factory=list)


def _refusal(kind: str, message: str, *remediation: str) -> UnsupportedBindingError:
    return UnsupportedBindingError(f"databricks-job-{kind}", message, tuple(remediation))


def _seconds(raw: Any, where: str, refusals: List[UnsupportedBindingError]) -> Optional[int]:
    """A duration in whole seconds, or ``None`` (and a refusal) when unreadable."""
    text = str(raw).strip()
    plain = _DURATION_RE.match(text.lower())
    if plain:
        return int(plain.group(1)) * _UNITS[plain.group(2)]
    iso = _ISO_DURATION_RE.match(text.upper())
    if iso and any(iso.groups()):
        hours, minutes, secs = (int(part or 0) for part in iso.groups())
        return hours * 3600 + minutes * 60 + secs
    refusals.append(
        _refusal(
            "duration",
            f"{where} is {raw!r}, which is not a duration.",
            "Write it as 45s, 30m, 2h, 1d or ISO 8601 (PT1H30M).",
        )
    )
    return None


@functools.lru_cache(maxsize=1)
def _zone_ids() -> FrozenSet[str]:
    """The IANA zone ids Databricks takes as a ``timezone_id`` (a Java zone id): exact,
    case-sensitive names. ``Factory`` and the files ``posixrules`` and ``localtime`` are in
    the tz database's folder but are no zone Java knows. Empty when the host has no tz
    database to list."""
    import zoneinfo

    return frozenset(zoneinfo.available_timezones()) - {"Factory", "posixrules", "localtime"}


def _is_zone_id(name: str) -> bool:
    ids = _zone_ids()
    if ids:
        return name in ids
    import zoneinfo

    try:
        zoneinfo.ZoneInfo(name)
    except (ValueError, OSError, zoneinfo.ZoneInfoNotFoundError):
        return False
    return True


def _schedule(
    trigger: Mapping[str, Any],
    expression: Any,
    where: str,
    refusals: List[UnsupportedBindingError],
    validating: bool,
) -> Tuple[str, Dict[str, Any]]:
    """``("schedule", job settings)`` for a cron ``expression`` and the trigger's time zone."""
    timezone = str(trigger.get("timezone") or "UTC")
    if validating and ENV_PLACEHOLDER_RE.search(f"{expression} {timezone}"):
        return "schedule", {}
    try:
        quartz = unix_to_quartz(str(expression)).upper()
    except ValueError as exc:
        refusals.append(
            _refusal(
                "cron",
                f"{where} execution.trigger: {exc}.",
                "Write a five-field cron (minute hour day-of-month month day-of-week) "
                "or a nickname such as @daily; to run on both some dates and some "
                "weekdays, split the build in two.",
            )
        )
        return "schedule", {}
    if not _is_zone_id(timezone):
        refusals.append(
            _refusal(
                "timezone",
                f"{where} execution.trigger.timezone {timezone!r} is not a time zone name. "
                "Databricks reads it as a Java zone id, which is exact and case-sensitive.",
                "Use an IANA name, spelled as the tz database does: UTC or Europe/Zurich.",
            )
        )
        return "schedule", {}
    return "schedule", {
        "schedule": {
            "quartz_cron_expression": quartz,
            "timezone_id": timezone,
            "pause_status": "UNPAUSED",
        }
    }


def _trigger(
    execution: Mapping[str, Any],
    where: str,
    refusals: List[UnsupportedBindingError],
    *,
    validating: bool = False,
) -> Tuple[str, Dict[str, Any]]:
    """``(kind, job settings)`` for ``execution.trigger``: schedule, continuous or manual.

    ``fluid validate`` runs before ``{{ env.* }}`` templates are resolved, so a templated
    cron or time zone is not checked there; the emit path checks the value it resolves to.
    """
    trigger = execution.get("trigger") or {}
    if not isinstance(trigger, Mapping):
        trigger = {}
    kind = str(trigger.get("type") or "").strip().lower()
    cron, schedule = trigger.get("cron"), trigger.get("schedule")
    if cron and schedule and str(cron).strip() != str(schedule).strip():
        refusals.append(
            _refusal(
                "trigger-conflict",
                f"{where} execution.trigger sets cron {cron!r} and schedule {schedule!r}; "
                "the job can run on one of them.",
                "Keep one of cron and schedule.",
            )
        )
        return "manual", {}
    expression = cron or schedule
    if kind == "continuous":
        # Databricks keeps one run going and starts the next when it ends.
        return "continuous", {"continuous": {"pause_status": "UNPAUSED"}}
    if kind in ("", "schedule") and expression:
        return _schedule(trigger, expression, where, refusals, validating)
    if kind == "schedule":
        refusals.append(
            _refusal(
                "cron",
                f"{where} execution.trigger is type schedule with no cron.",
                "Set execution.trigger.cron, or use type manual.",
            )
        )
        return "schedule", {}
    if kind in ("", "manual"):
        return "manual", {}
    refusals.append(
        _refusal(
            "trigger-unmapped",
            f"{where} execution.trigger is type {kind!r}, which the Databricks job emitter "
            "does not map: the job would never start.",
            "Use type schedule (with cron), continuous or manual.",
        )
    )
    return "manual", {}


def _delay_without_retry(
    policy: Mapping[str, Any], attempts: Any, where: str, refusals: List[UnsupportedBindingError]
) -> bool:
    """Refuse an ``initialDelay`` with no second attempt; whether it did."""
    if policy.get("initialDelay") and not (isinstance(attempts, int) and attempts >= 2):
        refusals.append(
            _refusal(
                "retries",
                f"{where} execution.retries sets initialDelay {policy['initialDelay']!r} and "
                f"maxAttempts {attempts!r}; with no second attempt the job never retries, so "
                "the interval would not apply.",
                "Set maxAttempts to 2 or more (it counts the first run), or remove initialDelay.",
            )
        )
        return True
    return False


def _retries(
    execution: Mapping[str, Any], where: str, refusals: List[UnsupportedBindingError]
) -> Dict[str, Any]:
    """Task retry settings: Databricks retries after a fixed minimum interval."""
    policy = execution.get("retries") or {}
    if not isinstance(policy, Mapping) or not policy:
        return {}
    settings: Dict[str, Any] = {}
    strategy = str(policy.get("backoffStrategy") or "fixed").strip().lower()
    if strategy != "fixed" or policy.get("maxDelay"):
        refusals.append(
            _refusal(
                "retries",
                f"{where} execution.retries asks for {strategy} backoff"
                + (" with a maxDelay" if policy.get("maxDelay") else "")
                + "; a Databricks job retries after a fixed interval.",
                "Set backoffStrategy: fixed (or remove it) and drop maxDelay; initialDelay is "
                "the interval between attempts.",
            )
        )
    attempts = policy.get("maxAttempts")
    if _delay_without_retry(policy, attempts, where, refusals):
        return {}
    if isinstance(attempts, int) and attempts >= 1:
        # maxAttempts counts the first run; max_retries counts only the retries.
        settings["max_retries"] = attempts - 1
    if policy.get("initialDelay"):
        delay = _seconds(
            policy["initialDelay"], f"{where} execution.retries.initialDelay", refusals
        )
        if delay is not None:
            settings["min_retry_interval_millis"] = delay * 1000
    return settings


def _notifications(
    execution: Mapping[str, Any],
    where: str,
    refusals: List[UnsupportedBindingError],
    owner: Optional[str] = None,
) -> Dict[str, Any]:
    """Job email notifications from ``execution.notifications``; with none set, the owner
    (``metadata.owner.email``) is emailed when a run fails, as a failed error rule fails it.
    An empty list is the build's own choice: no one is emailed."""
    if execution.get("notifications") is None and owner:
        return {"email_notifications": {"on_failure": [owner]}}
    on: Dict[str, List[str]] = {"on_success": [], "on_failure": []}
    for index, entry in enumerate(execution.get("notifications") or []):
        if not isinstance(entry, Mapping):
            continue
        kind = str(entry.get("type") or "").strip().lower()
        target = str(entry.get("target") or "").strip()
        if kind != "email" or not _EMAIL_RE.match(target):
            refusals.append(
                _refusal(
                    "notification",
                    f"{where} execution.notifications[{index}] is {kind or 'untyped'} to "
                    f"{target!r}; the Databricks job emitter maps email to an address only, "
                    "and the job would notify no one.",
                    "Use type email with an address, or configure the other channel as a "
                    "notification destination on the job in Databricks.",
                )
            )
            continue
        condition = str(entry.get("condition") or "failure").strip().lower()
        for key in ("on_success", "on_failure"):
            if condition == "always" or key == f"on_{condition}":
                if target not in on[key]:
                    on[key].append(target)
    found = {key: sorted(addresses) for key, addresses in on.items() if addresses}
    return {"email_notifications": found} if found else {}


def _runtime(
    runtime: Mapping[str, Any],
    where: str,
    refusals: List[UnsupportedBindingError],
    run_as_allowed: FrozenSet[str],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(job settings, task settings)`` from ``execution.runtime``."""
    job: Dict[str, Any] = {}
    task: Dict[str, Any] = {}
    resources = runtime.get("resources") if isinstance(runtime.get("resources"), Mapping) else {}
    unmapped = [
        name
        for name, value in (
            ("runtime.environment", runtime.get("environment")),
            ("runtime.image", runtime.get("image")),
            ("runtime.executor", runtime.get("executor")),
            ("runtime.resources.cpu", resources.get("cpu")),
            ("runtime.resources.memory", resources.get("memory")),
            ("runtime.resources.disk", resources.get("disk")),
        )
        if value
    ]
    if unmapped:
        refusals.append(
            _refusal(
                "runtime-unmapped",
                f"{where} execution sets {', '.join(unmapped)}, which a serverless Databricks "
                "dbt job does not take: it sizes itself, and its environment holds the dbt "
                "adapter only.",
                "Remove them from a build that runs on Databricks; read settings in the dbt "
                "project from a Databricks secret instead of an environment variable.",
            )
        )
    if runtime.get("timeout"):
        timeout = _seconds(runtime["timeout"], f"{where} execution.runtime.timeout", refusals)
        if timeout is not None:
            task["timeout_seconds"] = timeout
    run_as = _run_as(runtime, where, refusals, run_as_allowed)
    if run_as:
        job["run_as"] = run_as
    return job, task


def _run_as(
    runtime: Mapping[str, Any],
    where: str,
    refusals: List[UnsupportedBindingError],
    run_as_allowed: FrozenSet[str],
) -> Optional[Dict[str, str]]:
    """The job's ``run_as`` for ``execution.runtime.serviceAccount``, or ``None``
    (with a refusal unless it is unset): a service principal the operator lists."""
    account = str(runtime.get("serviceAccount") or "").strip()
    if not account:
        return None
    if not _APPLICATION_ID_RE.match(account):
        # A user is never taken from a contract: the identity that applies it is
        # often a workspace admin, who may set any user, so a contract author could
        # run their dbt code as anyone.
        refusals.append(
            _refusal(
                "run-as",
                f"{where} execution.runtime.serviceAccount is {account!r}, not a service "
                "principal's application id. A job runs as a service principal from a "
                "contract, never as a user.",
                "Set it to the service principal's application id (a UUID), or remove it "
                "to run the job as the identity that applies the contract.",
            )
        )
    elif account.lower() in run_as_allowed:
        return {"service_principal_name": account.lower()}
    else:
        # Nor a service principal the operator has not listed: the identity that
        # applies may hold Service Principal User on several, so a contract alone
        # could run its dbt code as a more privileged one.
        refusals.append(
            _refusal(
                "run-as-unlisted",
                f"{where} execution.runtime.serviceAccount names service principal "
                f"{account.lower()}, which {RUN_AS_ALLOWLIST_ENV} does not list: a job runs as "
                "a service principal only when the operator says so, never on the contract's "
                "word alone.",
                f"Where fluid apply runs, add it to {RUN_AS_ALLOWLIST_ENV} (application ids, "
                "comma-separated), or remove serviceAccount to run the job as the identity "
                "that applies the contract.",
            )
        )
    return None


def run_as_allowlist(env: Mapping[str, str]) -> FrozenSet[str]:
    """The service principals (application ids, lower-cased) ``RUN_AS_ALLOWLIST_ENV``
    lets a contract name as a job's run-as."""
    listed = str(env.get(RUN_AS_ALLOWLIST_ENV) or "").split(",")
    return frozenset(item.strip().lower() for item in listed if item.strip())


def _read_git_url(
    repository: str, where: str, remedy: str, refusals: List[UnsupportedBindingError]
) -> Optional[Tuple[SplitResult, Optional[str]]]:
    """``(parts, hostname)`` of a URL ``urlsplit`` can read, or ``None`` and a refusal."""
    try:
        parts = urlsplit(repository)
        return parts, parts.hostname
    except ValueError as exc:  # an unbalanced [ in the host, a bad port
        refusals.append(
            _refusal(
                "git-url",
                f"{where} repository {repository!r} is not a URL that can be read ({exc}).",
                remedy,
            )
        )
        return None


def _git_ref_and_path(
    parts: SplitResult,
    repository: str,
    where: str,
    remedy: str,
    refusals: List[UnsupportedBindingError],
) -> Optional[Tuple[str, str, Optional[str]]]:
    """``(ref kind, ref, project path)`` of a repository URL's query, or ``None`` and a refusal."""
    query = parse_qs(parts.query, keep_blank_values=True)
    unknown = sorted(set(query) - set(_GIT_REFS) - {"path"})
    refs = [name for name in _GIT_REFS if name in query]
    values = {name: query[name] for name in query}
    if unknown or len(refs) != 1 or any(len(v) != 1 for v in values.values()):
        refusals.append(
            _refusal(
                "git-ref",
                f"{where} repository {repository!r} must name exactly one ref (branch, tag or "
                "commit), once"
                + (f"; {', '.join(unknown)} is not a repository setting" if unknown else "")
                + ". Databricks would otherwise run whatever the default branch holds.",
                remedy,
            )
        )
        return None
    ref, value = refs[0], values[refs[0]][0]
    valid = _COMMIT_RE.match(value) if ref == "commit" else _GIT_REF_RE.match(value)
    project = values.get("path", [None])[0]
    if not valid or (
        project is not None
        and (
            not _REPO_PATH_RE.match(project)
            or project.startswith("/")
            or ".." in PurePosixPath(project).parts
        )
    ):
        refusals.append(
            _refusal(
                "git-ref",
                f"{where} repository names {ref} {value!r}"
                + (f" and path {project!r}" if project is not None else "")
                + ", which is not a valid "
                + ("commit hash" if ref == "commit" else "Git ref")
                + (" or a relative directory" if project is not None else "")
                + ".",
                remedy,
            )
        )
        return None
    return ref, value, project


def _git_source(
    repository: str,
    where: str,
    refusals: List[UnsupportedBindingError],
    *,
    validating: bool = False,
) -> Optional[Tuple[Dict[str, Any], Optional[str]]]:
    """``(git_source, project directory in the repository)`` for a Git URL, or ``None``.

    ``fluid validate`` runs before ``{{ env.* }}`` templates are resolved, so a templated
    URL is not checked there (``({}, None)``); the emit path checks the value it resolves to.
    """
    if validating and ENV_PLACEHOLDER_RE.search(repository):
        return {}, None
    remedy = (
        "Name the repository as https://<host>/<owner>/<repo>?tag=<tag> (or ?branch= / "
        "?commit=), with &path=<dir> when the dbt project is not at its root."
    )
    read = _read_git_url(repository, where, remedy, refusals)
    if read is None:
        return None
    parts, hostname = read
    if parts.scheme != "https" or not hostname:
        refusals.append(
            _refusal(
                "git-url",
                f"{where} repository {repository!r} is not an https:// Git URL; Databricks "
                "clones a dbt project's repository over HTTPS.",
                remedy,
            )
        )
        return None
    if parts.username or parts.password:
        refusals.append(
            _refusal(
                "git-url",
                f"{where} repository carries a user or password in its URL, which the job "
                "settings would store in clear.",
                "Remove it from the URL, and give Databricks a Git credential (User Settings > "
                "Linked accounts, or databricks_git_credential).",
            )
        )
        return None
    host = hostname.lower()
    provider = _GIT_PROVIDERS.get(host) or (
        "azureDevOpsServices" if host.endswith(".visualstudio.com") else None
    )
    if provider is None:
        refusals.append(
            _refusal(
                "git-host",
                f"{where} repository is on {host}, a Git host the Databricks job emitter does not "
                "map (github.com, gitlab.com, bitbucket.org, dev.azure.com).",
                "Use one of those hosts, or a local project directory, which is uploaded to "
                "the workspace.",
            )
        )
        return None
    chosen = _git_ref_and_path(parts, repository, where, remedy, refusals)
    if chosen is None:
        return None
    ref, value, project = chosen
    url = urlunsplit(("https", parts.netloc, parts.path, "", ""))
    return {"url": url, "provider": provider, ref: value}, project


def _or_instead(rules: bool) -> str:
    """How the fix of a local project's refusal ends: a GIT source, and when the build runs
    contract rules as dbt tests, without those rules, since a Git checkout cannot take their
    tests (``dq-git-source``)."""
    if rules:
        return (
            "or use a GIT source and remove the contract rules from the tables this build "
            "writes, since a GIT source cannot take their tests"
        )
    return "or use a GIT source"


def _too_big(rules: bool) -> str:
    """The fix of a project over the workspace upload's caps."""
    if rules:
        return (
            "Upload fewer files (keep out what dbt does not need for this build), "
            f"{_or_instead(True)}."
        )
    return "Use a GIT source for a project this size."


#: The fix of a project within the upload's caps that passes them with its rules' tests.
_TOO_BIG_WITH_TESTS = (
    "Upload fewer files (keep out what dbt does not need for this build), or remove the "
    "contract rules from the tables this build writes: the project fits without their tests."
)


def _project_files(
    project: Path,
    where: str,
    refusals: List[UnsupportedBindingError],
    rules: bool = False,
    build_id: Optional[str] = None,
) -> List[Tuple[str, bytes]]:
    """``(path relative to the project, bytes)`` for every file dbt reads, sorted.

    While a ``fluid apply`` binds the build's project (``bound_project(build_id)``),
    the bytes read here must be the bound ones, and nothing may be added or missing:
    the module is emitted after the apply's gate, so a file edited since is refused
    (``project-changed``) instead of uploaded.

    The selection is the one ``fluid bundle`` packs
    (``build_runners/dbt/project_files.py``): the files a bundle binds are the
    files uploaded here. ``rules``: the build runs contract rules (:func:`_or_instead`).
    """
    from ...build_runners.dbt.project_files import (
        DbtProjectFilesError,
        load_project_config,
        select_project_files,
    )

    try:
        config = load_project_config(project)
    except DbtProjectFilesError as exc:
        refusals.append(
            _refusal(
                "project-unreadable",
                f"{where} dbt_project.yml in {project} could not be read "
                f"({type(exc.__cause__ or exc).__name__}).",
                "Fix it; dbt parse reads it the same way.",
            )
        )
        return []
    selection = select_project_files(project, config)
    _refuse_unselectable(selection, where, refusals, rules)
    # A hidden file dbt would read (selection.hidden) is left out of the upload, so
    # the job's dbt does not read it either.
    before = len(refusals)
    files = _upload_files(selection.files, where, refusals, rules)
    if build_id is not None and len(refusals) == before:
        _check_bound_upload(files, build_id, where, refusals)
    return files


def _refuse_unselectable(
    selection: "ProjectSelection",
    where: str,
    refusals: List[UnsupportedBindingError],
    rules: bool,
) -> None:
    """Refuse what the upload cannot take from a project's selection: a ``*-paths``
    entry that is no plain directory inside the project, a symbolic link, and a
    directory that could not be listed."""
    for key, entry, problem in selection.bad_paths:
        refusals.append(
            _refusal(
                "project-path",
                f"{where} dbt_project.yml {key} names {entry!r}, {problem}; only "
                "the directories dbt reads, inside the project, are uploaded.",
                f"Name a plain directory inside the project, {_or_instead(rules)}.",
            )
        )
    for name in selection.links:
        refusals.append(
            _refusal(
                "project-link",
                f"{where} {name} in the dbt project is a symbolic link; the upload follows no "
                "link, so it could not reach a file outside the project.",
                f"Replace the link with the file itself, {_or_instead(rules)}.",
            )
        )
    for name in selection.unlisted:
        refusals.append(
            _refusal(
                "project-unreadable",
                f"{where} {name} in the dbt project could not be listed, so its files would "
                "not be uploaded.",
                f"Make it readable, {_or_instead(rules)}.",
            )
        )


def _check_bound_upload(
    files: Sequence[Tuple[str, bytes]],
    build_id: str,
    where: str,
    refusals: List[UnsupportedBindingError],
) -> None:
    """Refuse an upload that is not the project ``fluid apply`` bound for ``build_id``.

    Nothing is bound outside an apply (validate, generate and diff emit unchecked)."""
    from ...build_runners.dbt.project_files import (
        binding_active,
        bound_project,
        diff_trees,
        file_digests,
    )

    if not binding_active():
        return
    bound = bound_project(build_id)
    if bound is None:
        refusals.append(
            _refusal(
                "project-unbound",
                f"{where} the dbt project is not bound by the plan or bundle this apply "
                "verified.",
                "Re-run fluid plan (and fluid bundle for a bundle).",
            )
        )
        return
    difference = diff_trees(bound.files, file_digests(dict(files)))
    if difference:
        route = "fluid plan" if bound.source == "plan" else "fluid bundle"
        refusals.append(
            _refusal(
                "project-changed",
                f"{where} the dbt project changed since {route} bound it: "
                f"{difference.describe()}.",
                "Re-run fluid plan (and fluid bundle for a bundle) to bind the files as they "
                "are now, or restore them.",
            )
        )


def _upload_files(
    selected: Mapping[str, Path],
    where: str,
    refusals: List[UnsupportedBindingError],
    rules: bool = False,
) -> List[Tuple[str, bytes]]:
    """The selected files' bytes, within the workspace upload's limits."""
    from ...build_runners.dbt.project_files import DbtProjectFilesError, read_project_file

    files: List[Tuple[str, bytes]] = []
    total = 0

    def too_big(limit: str) -> List[Tuple[str, bytes]]:
        refusals.append(
            _refusal(
                "project-size",
                f"{where} the dbt project uploads more than {limit}; the workspace upload "
                f"takes {MAX_PROJECT_FILES} files and {MAX_PROJECT_BYTES} bytes at most, "
                "since each is a resource in the module.",
                _too_big(rules),
            )
        )
        return []

    for rel, path in selected.items():
        # The size comes from the file's entry, so a file over the cap is never read.
        try:
            size = os.stat(path, follow_symlinks=False).st_size
        except OSError as exc:
            reason = getattr(exc, "strerror", None) or type(exc).__name__
            refusals.append(
                _refusal(
                    "project-unreadable",
                    f"{where} {rel} could not be read ({reason}).",
                    f"Fix the file, {_or_instead(rules)}.",
                )
            )
            continue
        if size > MAX_FILE_BYTES:
            refusals.append(_file_size_refusal(where, rel, size, rules))
            continue
        if len(files) + 1 > MAX_PROJECT_FILES:
            return too_big(f"{MAX_PROJECT_FILES} files")
        if total + size > MAX_PROJECT_BYTES:
            return too_big(f"{MAX_PROJECT_BYTES} bytes")
        try:
            data = read_project_file(path, rel)
        except DbtProjectFilesError as exc:
            refusals.append(
                _refusal(
                    "project-unreadable",
                    f"{where} {exc}.",
                    f"Fix the file, {_or_instead(rules)}.",
                )
            )
            continue
        if len(data) > MAX_FILE_BYTES:  # grown since the size was taken
            refusals.append(_file_size_refusal(where, rel, len(data), rules))
            continue
        total += len(data)
        if total > MAX_PROJECT_BYTES:
            return too_big(f"{MAX_PROJECT_BYTES} bytes")
        files.append((rel, data))
    return files


def _file_size_refusal(where: str, rel: str, size: int, rules: bool) -> UnsupportedBindingError:
    return _refusal(
        "file-size",
        f"{where} {rel} is {size} bytes; a workspace file holds {MAX_FILE_BYTES} at most here.",
        f"Load data that size as a table, not a dbt seed; {_or_instead(rules)}.",
    )


def _commands(build: Mapping[str, Any], where: str, refusals: List[UnsupportedBindingError]):
    """``dbt deps``, then ``dbt build`` with the local runner's selectors and vars."""
    from ...build_runners.dbt.runner import build_selectors

    command = ["dbt", "build"]
    selectors = build_selectors(dict(build))
    if selectors:
        command += ["--select", *selectors]
    props = build.get("properties") or {}
    dbt_vars = props.get("vars") if isinstance(props, Mapping) else None
    if dbt_vars:
        if ENV_PLACEHOLDER_RE.search(json.dumps(dbt_vars)):
            refusals.append(
                _refusal(
                    "vars-template",
                    f"{where} properties.vars holds an {{{{ env.* }}}} template. The local "
                    "runner fills it from its environment; the job's settings would store the "
                    "value in clear, readable by everyone who can view the job.",
                    "Read the value in the dbt project instead (a Databricks secret), or set "
                    "a literal that is not a secret.",
                )
            )
        else:
            command += ["--vars", json.dumps(dbt_vars, sort_keys=True, separators=(",", ":"))]
    return ["dbt deps", shlex.join(command)]


def dbt_written_exposes(contract: Mapping[str, Any], tables: Sequence[Any]) -> Set[str]:
    """``expose_id`` of each table a dbt build writes, run locally or as a job.

    dbt's ``table`` materialization rebuilds such a table with CREATE OR REPLACE,
    so the module leaves its definition to dbt (``databricks.py``).
    """
    builds = [b for b in contract.get("builds") or [] if isinstance(b, Mapping)]
    written: Set[str] = set()
    for table in tables:
        for build in builds_writing_expose(table.exposure.get("exposeId"), builds):
            engine = str(build.get("engine") or "").strip().lower()
            if engine == "dbt" or engine.startswith("dbt-"):
                written.add(table.expose_id)
    return written


@dataclass(frozen=True)
class _Build:
    """One Databricks dbt build being compiled, and what its job is named after."""

    build: Mapping[str, Any]
    build_id: str
    where: str
    product: str
    warehouse: str
    run_as_allowed: FrozenSet[str] = frozenset()
    #: The cost-attribution tags the job carries (``attribution.keys``).
    attribution: Mapping[str, str] = field(default_factory=dict)
    #: ``metadata.owner.email`` when it can receive mail: a job with no notifications emails it.
    owner_email: Optional[str] = None
    #: The schema its job runs dbt in; known once the build's tables are (:func:`_target_table`),
    #: and needed from there on by :attr:`name` and :attr:`root`.
    target: Optional[names.Target] = None

    @property
    def key(self) -> str:
        return unique_ident(f"{safe_ident(self.product)}_{self.build_id}")

    @property
    def name(self) -> str:
        return names.build_name(self.product, self.build_id, self.target)

    @property
    def root(self) -> str:
        """Its uploaded project, below the applying identity's home: one folder per product,
        schema and build, never shared (``databricks_names.upload_root``). A second deployment
        of the product, into another schema, would otherwise upload into the first one's folder
        and overwrite its models (the provider never reads a file's content back, so its next
        plan would not notice)."""
        if self.target is None:
            raise ValueError("a job's upload folder needs the schema it runs in")
        return names.upload_root(self.product, self.build_id, self.target, "files")


@dataclass(frozen=True)
class _Settings:
    """What the build's ``execution`` and ``properties`` make of its job."""

    trigger: str
    job: Dict[str, Any]
    task: Dict[str, Any]
    commands: List[str]


@dataclass(frozen=True)
class _Source:
    """Where the job's dbt project comes from: a Git ref, or uploaded files."""

    git: Optional[Dict[str, Any]] = None
    directory: Optional[str] = None
    files: Tuple[Tuple[str, bytes], ...] = ()
    #: The dbt tests of the contract's DQ rules among ``files``, by name (``_with_tests``).
    tests: Tuple[str, ...] = ()


def job_product(contract: Mapping[str, Any]) -> str:
    """The product a job is named (``fluid <product> <build>``) and tagged (``PRODUCT_TAG``) after."""
    return str(contract.get("id") or contract.get("name") or "product")


def job_build_id(contract: Mapping[str, Any], build: Mapping[str, Any]) -> str:
    """The build a job is named and tagged (``BUILD_TAG``) after: its ``id``, or, since the
    schema does not require one, its position in ``builds[]``."""
    if build.get("id"):
        return str(build["id"])
    builds = list(contract.get("builds") or [])
    for index, candidate in enumerate(builds):
        if candidate is build:
            return str(index)
    for index, candidate in enumerate(builds):
        if candidate == build:
            return str(index)
    return "unknown"


def compile_dbt_jobs(
    contract: Mapping[str, Any],
    tables: Sequence[Any],
    warehouse: str,
    *,
    validating: bool = False,
    run_as_allowed: FrozenSet[str] = frozenset(),
    rebuild_script: Optional[Callable[[Mapping[str, Any]], Optional[str]]] = None,
    owner_email: Optional[str] = None,
) -> CompiledJobs:
    """Every Databricks dbt job of ``contract``, with its workspace files and refusals.

    ``tables`` are the resolved Databricks tables (``databricks.py::_Table``): a
    job runs dbt against the catalog and schema of the first one its build
    writes. ``fluid validate`` compiles with ``validating`` and no contract
    location may be known; the project files are then not read.

    ``rebuild_script`` gives, for a build, the SQL that declares again the Unity Catalog
    keys its dbt run drops (``databricks_keys.rebuild_script``), or ``None``: a job with one
    runs it in a second task, ``fluid_keys``, after dbt.
    """
    compiled = CompiledJobs()
    builds = [b for b in contract.get("builds") or [] if isinstance(b, Mapping)]
    product = job_product(contract)
    attribution_tags = tags_for("databricks", contract, compute=True)
    for index, build in enumerate(contract.get("builds") or []):
        if not isinstance(build, Mapping) or not is_databricks_job_build(build):
            continue
        build_id = job_build_id(contract, build)
        item = _Build(
            build,
            build_id,
            f"builds[{index}] ({build_id})",
            product,
            warehouse,
            run_as_allowed,
            attribution_tags,
            owner_email,
        )
        before = len(compiled.refusals)
        settings = _job_settings(item, compiled, validating=validating)
        written = written_tables(item.build, builds, tables)
        table = _target_table(item, written, compiled.refusals, validating)
        source = _project_source(
            item, compiled.refusals, validating=validating, rules=runs_rules(contract, written)
        )
        if source is not None:
            compiled.refusals.extend(job_name_refusals(item.where, written, source.files))
            source = _with_tests(contract, item, builds, tables, source, compiled.refusals)
        if len(compiled.refusals) == before and table is not None and source is not None:
            script = rebuild_script(build) if rebuild_script is not None else None
            # Every table the build writes is in this schema (_target_table refused otherwise).
            item = replace(item, target=names.Target(table.catalog, table.schema))
            _emit_job(compiled, item, table, settings, source, script)
    return compiled


def _with_tests(
    contract: Mapping[str, Any],
    item: _Build,
    builds: Sequence[Mapping[str, Any]],
    tables: Sequence[Any],
    source: _Source,
    refusals: List[UnsupportedBindingError],
) -> _Source:
    """``source`` with the dbt tests the contract's DQ rules run as (``databricks_dbt_tests.py``).
    A Git checkout takes none, so its rules are refused."""
    from .databricks_dbt_tests import compile_tests

    git = source.git is not None
    compiled = compile_tests(
        contract,
        item.build,
        item.where,
        written_tables(item.build, builds, tables),
        # No file at all: ``fluid validate`` without a contract location (``_project_source``).
        None if git or not source.files else source.files,
        git=git,
    )
    refusals.extend(compiled.refusals)
    if not compiled.files:
        return source
    files = tuple(sorted((*source.files, *compiled.files)))
    # A project over the caps alone is refused once, by the upload (_upload_files).
    if len(source.files) <= MAX_PROJECT_FILES < len(files):
        refusals.append(
            _refusal(
                "project-size",
                f"{item.where} the dbt project and the {len(compiled.files)} tests of its "
                f"contract rules upload {len(files)} files; the workspace upload takes "
                f"{MAX_PROJECT_FILES} at most, since each is a resource in the module.",
                _TOO_BIG_WITH_TESTS,
            )
        )
    tests = tuple(test.name for test in compiled.tests)
    return _Source(git=source.git, directory=source.directory, files=files, tests=tests)


def _job_settings(item: _Build, compiled: CompiledJobs, *, validating: bool = False) -> _Settings:
    build, where, refusals = item.build, item.where, compiled.refusals
    engine = str(build.get("engine") or "").strip().lower()
    if engine not in ("dbt", "dbt-databricks"):
        refusals.append(
            _refusal(
                "adapter",
                f"{where} is engine {engine!r} with runtime.platform databricks; a Databricks "
                "job runs dbt with the dbt-databricks adapter.",
                "Use engine dbt (or dbt-databricks), or a runtime.platform for that adapter.",
            )
        )
    execution = build.get("execution") if isinstance(build.get("execution"), Mapping) else {}
    runtime = execution.get("runtime") if isinstance(execution.get("runtime"), Mapping) else {}
    trigger, schedule = _trigger(execution, where, refusals, validating=validating)
    retries = _retries(execution, where, refusals)
    if trigger == "continuous" and retries:
        # A continuous job takes no task retry policy: with ON_FAILURE Databricks retries a
        # failed task itself, with its own backoff and count (Jobs API ``task_retry_mode``,
        # default NEVER).
        if retries.get("max_retries"):
            schedule = {"continuous": {**schedule["continuous"], "task_retry_mode": "ON_FAILURE"}}
            compiled.warnings.append(
                f"{where}: a continuous job retries a failed task with Databricks' own backoff "
                "and count; execution.retries maxAttempts and initialDelay are not applied as "
                "written. Remove them to accept that, or use a schedule trigger to keep them."
            )
        retries = {}
    run_job, run_task = _runtime(runtime, where, refusals, item.run_as_allowed)
    props = build.get("properties") if isinstance(build.get("properties"), Mapping) else {}
    if props.get("target"):
        compiled.warnings.append(
            f"{where}: properties.target {props['target']!r} applies to local dbt runs only; "
            "the Databricks job runs dbt with the profile Databricks generates from "
            "DATABRICKS_WAREHOUSE_ID and the expose's catalog and schema."
        )
    return _Settings(
        trigger=trigger,
        job={**schedule, **_notifications(execution, where, refusals, item.owner_email), **run_job},
        task={**retries, **run_task},
        commands=_commands(build, where, refusals),
    )


def _target_table(
    item: _Build,
    written: Sequence[Any],
    refusals: List[UnsupportedBindingError],
    validating: bool = False,
):
    """The first Databricks table the build writes; ``None`` and a refusal without one, or
    when they are in more than one schema: the job runs dbt in one catalog and schema.
    ``fluid validate`` does not compare a templated catalog or schema, which the apply path
    renders first."""
    refusal = schemas_refusal(
        item.where,
        [(table.catalog, table.schema) for table in written],
        validating=validating,
        job=True,
    )
    if refusal is not None:
        refusals.append(refusal)
        return None
    if written:
        return written[0]
    refusals.append(
        _refusal(
            "no-target",
            f"{item.where} runs on Databricks but writes no Databricks expose, so the job has "
            "no catalog and schema to run dbt in.",
            "List the Databricks expose(s) it writes in builds[].outputs.",
        )
    )
    return None


def _project_source(
    item: _Build, refusals: List[UnsupportedBindingError], *, validating: bool, rules: bool = False
) -> Optional[_Source]:
    """The build's ``repository`` as a Git source or the files to upload; ``None`` if refused.
    ``rules``: the build runs contract rules as dbt tests, so no fix points at a Git source."""
    repository = str(item.build.get("repository") or "").strip()
    if not repository:
        refusals.append(
            _refusal(
                "repository-missing",
                f"{item.where} names no repository, so the job has no dbt project to run.",
                "Set builds[].repository to the dbt project directory (it is uploaded to the "
                "workspace) or to its Git URL with a ref (?tag=, ?branch= or ?commit=).",
            )
        )
        return None
    if validating and ENV_PLACEHOLDER_RE.search(repository) and "://" not in repository:
        return _Source()  # fluid validate: what it renders to (a URL or a directory) is unknown
    if "://" in repository or repository.startswith("git@"):
        git = _git_source(repository, item.where, refusals, validating=validating)
        return None if git is None else _Source(git=git[0], directory=git[1])
    source = current_contract_source()
    if source is None:
        if validating:
            return _Source()  # fluid validate without a file: nothing to read yet
        refusals.append(
            _refusal(
                "source-unknown",
                f"{item.where} uploads a local dbt project, and the contract's location is not "
                "known here, so the project cannot be found.",
                "Run it through fluid apply / fluid generate iac with the contract's path.",
            )
        )
        return None
    from ...build_runners.dbt.runner import resolve_dbt_project_path

    project = resolve_dbt_project_path(Path(source), dict(item.build))
    if project is None and project_folder_is_absent(Path(source), item.build):
        refusals.append(
            _refusal(
                "project-absent",
                f"{item.where} repository {repository!r} holds no dbt_project.yml: there is no "
                f"such folder (looked from {Path(source).parent}).",
                "Point repository at the dbt project directory, relative to the contract.",
            )
        )
        return None
    if project is None:
        refusals.append(
            _refusal(
                "project-missing",
                f"{item.where} repository {repository!r} holds no dbt_project.yml (resolved "
                f"from {Path(source).parent}), or resolves outside the contract's workspace.",
                "Point repository at the dbt project directory, relative to the contract.",
            )
        )
        return None
    return _Source(
        files=tuple(
            _project_files(project, item.where, refusals, rules=rules, build_id=item.build_id)
        )
    )


def _emit_job(
    compiled: CompiledJobs,
    item: _Build,
    table: Any,
    settings: _Settings,
    source: _Source,
    keys_script: Optional[str] = None,
) -> None:
    """The job, its uploaded project, and, with ``keys_script``, the ``fluid_keys`` task that
    runs it after dbt (``databricks_keys.py``): uploaded next to the project, whose own files
    dbt reads never include a top-level ``.sql`` file."""
    keys_file = [(REBUILD_FILE, keys_script.encode("utf-8"))] if keys_script is not None else []
    dbt_task: Dict[str, Any] = {
        "commands": settings.commands,
        "warehouse_id": item.warehouse,
        "catalog": table.catalog,
        "schema": table.schema,
    }
    job: Dict[str, Any] = {
        "name": item.name,
        "max_concurrent_runs": 1,
        "tags": {**item.attribution, PRODUCT_TAG: item.product, BUILD_TAG: item.build_id},
        "environment": [
            {
                "environment_key": "dbt",
                "spec": {
                    "environment_version": ENVIRONMENT_VERSION,
                    "dependencies": [DBT_DATABRICKS],
                },
            }
        ],
        **settings.job,
    }
    if source.git is not None:
        job["git_source"] = source.git
        dbt_task["source"] = "GIT"
        if source.directory:
            dbt_task["project_directory"] = source.directory
        uploads = keys_file
    else:
        dbt_task["source"] = "WORKSPACE"
        # A workspace path as the jobs service reads it (Asset Bundles' file_path form).
        dbt_task["project_directory"] = _under_home("/Workspace", item.root)
        uploads = [*source.files, *keys_file]
        compiled.data.setdefault(CURRENT_USER, {})["me"] = {}
    depends = _emit_files(compiled, item, uploads)
    if depends:
        job["depends_on"] = depends
        compiled.data.setdefault(CURRENT_USER, {})["me"] = {}
    dbt = {"task_key": DBT_TASK_KEY, "environment_key": "dbt", "dbt_task": dbt_task}
    job["task"] = [{**dbt, **settings.task}, *([_keys_task(item)] if keys_file else [])]
    compiled.resources.append(("databricks_job", item.key, f"{item.where} job", job))
    compiled.jobs.append(
        DbtJob(
            build_id=item.build_id,
            name=item.name,
            address=f"databricks_job.{item.key}",
            source=dbt_task["source"],
            trigger=settings.trigger,
            files=tuple(rel for rel, _ in uploads),
            root=item.root,
            tests=source.tests,
            test_folders=rules_folders(source.files) if source.git is None else (),
        )
    )


def _keys_task(item: _Build) -> Dict[str, Any]:
    """The ``fluid_keys`` task: once dbt has ended, the uploaded script on the same warehouse.
    ``run_if: ALL_DONE``, not the default ALL_SUCCESS: a contract rule's test of severity
    error fails dbt after its model's CREATE OR REPLACE dropped the table's keys, and the
    run that finds bad data must not also leave the table keyless (the script passes over a
    key it cannot add, such as one on a table dbt did not rebuild)."""
    return {
        "task_key": REBUILD_TASK,
        "depends_on": [{"task_key": DBT_TASK_KEY}],
        "run_if": "ALL_DONE",
        "timeout_seconds": REBUILD_TIMEOUT_SECONDS,
        "sql_task": {
            "warehouse_id": item.warehouse,
            "file": {
                "path": _under_home("/Workspace", f"{item.root}/{REBUILD_FILE}"),
                "source": "WORKSPACE",
            },
        },
    }


def _emit_files(
    compiled: CompiledJobs, item: _Build, files: Sequence[Tuple[str, bytes]]
) -> List[str]:
    """One ``databricks_workspace_file`` per project file, each in a
    ``databricks_directory`` created before it; the files' addresses.

    The provider creates a file's missing parent folder only when, after the upload
    failed, the parent is still missing (``resource_workspace_file.go``, 1.140.0;
    databricks/terraform-provider-databricks#6145).
    Files uploading in parallel into a new tree then fail at a first apply when a
    sibling's mkdirs made the parent in between (``models/x.sql`` creates ``files/``
    under ``dbt_project.yml``). With every folder there first, no upload meets a
    missing parent. Each folder waits on its parent folder, so a removal deletes them
    deepest first; none deletes recursively, so a folder holding anything else stays
    and says so.
    """
    folders: Dict[str, str] = {}

    def folder(rel_dir: str) -> str:
        if rel_dir not in folders:
            body: Dict[str, Any] = {
                "path": _under_home("", f"{item.root}/{rel_dir}" if rel_dir else item.root)
            }
            if rel_dir:
                body["depends_on"] = [folder(rel_dir.rpartition("/")[0])]
            key = f"{item.key}_dir_{unique_ident(rel_dir)}" if rel_dir else f"{item.key}_dir"
            compiled.resources.append(
                ("databricks_directory", key, f"{item.where} folder {rel_dir or '.'}", body)
            )
            folders[rel_dir] = f"databricks_directory.{key}"
        return folders[rel_dir]

    depends: List[str] = []
    for rel, data in files:
        key = f"{item.key}_{unique_ident(rel)}"
        compiled.resources.append(
            (
                "databricks_workspace_file",
                key,
                f"{item.where} file {rel}",
                {
                    "path": _under_home("", f"{item.root}/{rel}"),
                    "content_base64": base64.b64encode(data).decode("ascii"),
                    "depends_on": [folder(rel.rpartition("/")[0])],
                },
            )
        )
        depends.append(f"databricks_workspace_file.{key}")
    return depends


__all__ = [
    "DBT_TASK_KEY",
    "CompiledJobs",
    "DbtJob",
    "compile_dbt_jobs",
    "dbt_written_exposes",
]
