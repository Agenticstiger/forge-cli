# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Acquisition-pattern hooks into the 11-stage pipeline.

Each pipeline stage (``policy-apply``, ``verify``, ``publish``,
``schedule-sync``) calls into this module when it sees a build with
``pattern: acquisition``. Keeping the acquisition-specific logic in one
place means the four large CLI files don't need to grow per-engine
``if/elif`` chains, and a single module owns the contract → stage
mapping.

Each entry point is pure: it accepts a contract + working directory +
optional state and returns a structured result dict. The CLI is
responsible for printing / exiting / writing logs based on that result.

**Security note (Sec-Fix 9/10):** the schedule-sync stage emits Python
files (Airflow DAGs, Dagster jobs, Prefect deployments) and cron
entries that downstream schedulers execute. Contract identifiers and
the ``schedule`` cron expression flow into those artifacts via string
templates. We validate every interpolated value before render so a
malicious contract cannot inject Python code or shell into the
generated artifact, and we constrain the artifact roots so a
``contract.id`` like ``../../etc/cron.d/x`` can't escape the workdir.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# The identifier grammar + validator are hoisted into the neutral
# ``build_runners._ids`` leaf so the runtime chokepoint
# (``build_runners.base.run_builds_from_args``) can share the EXACT same
# guard without a ``build_runners`` → ``cli`` reverse edge. ``cli`` →
# ``build_runners`` is an existing allowed edge. We re-export the symbols
# under their historical names (``_validate_identifier``, ``_IDENT_RE``,
# ``IdentifierViolation``) so existing call sites and tests that import
# them from this module keep resolving the same single class identity.
from fluid_build.build_runners._ids import (
    _IDENT_RE,
    IdentifierViolation,
)
from fluid_build.build_runners._ids import (
    validate_identifier as _validate_identifier,
)
from fluid_build.providers.common.codegen_utils import airflow_dag_import, airflow_standard_import
from fluid_build.util.contract import is_unscheduled_build

LOG = logging.getLogger("fluid.acquire.stage_ext")


# ── Cron validation (Sec-Fix 9 + 10) ─────────────────────────────────────


# ``contract.id`` and ``build.id`` show up in:
# * filesystem paths under .fluid/artifacts/<id>/ and .fluid/policies/<id>/
# * inline f-string interpolation into Airflow / Dagster / Prefect Python
# * cron entries
# They are validated via :func:`_validate_identifier` (hoisted above).
#
# Cron must be 5 (standard) or 6 (with seconds) whitespace-separated
# fields, each made of digits, ``*``, ``/``, ``,``, ``-``, ``?``, ``L``,
# ``W``, ``#``. We deliberately exclude any character that could survive
# a shell or Python-source escape.
_CRON_FIELD_RE = re.compile(r"^[0-9*/,\-?LW#]+$")


__all__ = [  # re-exported identifier symbols + this module's public surface
    "IdentifierViolation",
    "_IDENT_RE",
    "_validate_identifier",
]


def _validate_cron(value: str) -> str:
    if not isinstance(value, str):
        raise IdentifierViolation(f"cron schedule must be a string, got {type(value).__name__}")
    fields = value.strip().split()
    if len(fields) not in (5, 6):
        raise IdentifierViolation(
            f"cron schedule {value!r} must be 5 or 6 whitespace-separated fields"
        )
    for f in fields:
        if not _CRON_FIELD_RE.match(f):
            raise IdentifierViolation(
                f"cron schedule field {f!r} contains characters outside "
                "the allowed cron alphabet [0-9*/,?-LW#]"
            )
    return " ".join(fields)


def _safe_subpath(root: Path, *segments: str) -> Path:
    """Return ``root / <validated segments>`` and assert the result stays
    inside ``root`` after resolution. Defends against ``..`` and absolute
    path injection if ``segments`` ever sneak past ``_validate_identifier``.

    Note: ``resolve()`` follows symlinks. We rely on the caller never
    pre-creating attacker-controlled symlinks under ``root``; in our
    flow ``root`` is ``<workdir>/.fluid/artifacts/<id>/`` which is
    Forge-owned. If that assumption ever changes, switch to a
    realpath-of-root comparison plus a no-follow walk.
    """
    candidate = root.joinpath(*segments).resolve()
    root_resolved = root.resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:  # pragma: no cover — defensive
        raise IdentifierViolation(
            f"path {candidate} escapes artifact root {root_resolved}"
        ) from exc
    return candidate


# ── Helpers ──────────────────────────────────────────────────────────────


def acquisition_builds(contract: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return only the builds with ``pattern: acquisition``."""
    return [
        b
        for b in contract.get("builds") or []
        if isinstance(b, dict) and b.get("pattern") == "acquisition"
    ]


def is_acquisition_contract(contract: Dict[str, Any]) -> bool:
    return bool(acquisition_builds(contract))


def latest_run_record(workdir: Path, product_id: str, build_id: str) -> Optional[Dict[str, Any]]:
    """Return the newest run record for ``product_id/build_id`` that this machine signed for
    that product and build, or None (``fluid_build.util.record_trust``)."""
    from fluid_build.build_runners._state import latest_trusted_run_record

    return latest_trusted_run_record(workdir, product_id, build_id).latest


def unusable_record_detail(workdir: Path, product_id: str, build_id: str) -> str:
    """Why a build with no usable latest run record cannot be checked: ``not checkable`` and,
    when records exist that were not used, the first one's file name (a plain name only)."""
    from fluid_build.build_runners._state import latest_trusted_run_record, shown_record_name

    found = latest_trusted_run_record(workdir, product_id, build_id).skipped
    if not found:
        return ""
    checked = [n for n, has_check in found if has_check]
    shown = shown_record_name((checked or [n for n, _ in found])[0])
    return (
        f"not checkable: {len(found)} run record(s) found{shown} that this machine did not "
        "sign for this build, so none is used as evidence; apply again on this machine, with "
        "a FLUID_USER_HOME where its key can be kept"
    )


# ── Stage: verify ────────────────────────────────────────────────────────

#: The checks whose failure fails ``fluid verify --strict`` (:func:`blocking_problems`).
#: ``records_landed`` is not one: an incremental load with nothing new, or a connector that
#: counts no rows, lands 0 in a run that succeeded. Neither is ``run_record_present``: verify
#: may run before the first apply, or on another machine than the apply, whose record it cannot
#: use. Such a build is not checked, and ``--strict`` fails when nothing else was.
CRITICAL_ACQUISITION_CHECK_NAMES = frozenset(
    {"run_state_succeeded", "no_unexpected_dlq_overflow", "cost_within_budget"}
)


@dataclass
class VerifyCheck:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class VerifyResult:
    product_id: str
    build_id: str
    checks: List[VerifyCheck] = field(default_factory=list)
    #: Said beside the checks, and counted by nothing.
    notes: List[str] = field(default_factory=list)

    @property
    def all_passed(self) -> bool:
        return all(c.passed for c in self.checks)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "product_id": self.product_id,
            "build_id": self.build_id,
            "all_passed": self.all_passed,
            "checks": [asdict(c) for c in self.checks],
            "notes": list(self.notes),
        }


def blocking_problems(results: List[VerifyResult]) -> List[str]:
    """``<build>: <check> (<detail>)`` for each failed check that fails a ``--strict`` run
    (:data:`CRITICAL_ACQUISITION_CHECK_NAMES`)."""
    return [
        f"{result.build_id}: {check.name} ({check.detail})"
        for result in results
        for check in result.checks
        if not check.passed and check.name in CRITICAL_ACQUISITION_CHECK_NAMES
    ]


def verify_acquisition(contract: Dict[str, Any], workdir: Path) -> List[VerifyResult]:
    """Post-apply probes for each acquisition build.

    Checks (best-effort — missing data turns into a failed check, not a
    crash):

    * ``records_landed`` — last run's ``records_total`` > 0
    * ``run_state_succeeded`` — last run's state is SUCCEEDED or PARTIAL
    * ``no_unexpected_dlq_overflow`` — DLQ count <= configured ``maxRecordsBeforeAbort``
    * ``cost_within_budget`` — last run's cost facets within
      ``properties.cost.budget.monthly`` (when present)

    What a PII scan said is a note, not a check (:func:`_pii_scan_notes`): it reads a sample
    and goes by patterns, so it decides no exit code and no report.
    """
    results: List[VerifyResult] = []
    product_id = contract.get("id", "")
    for build in acquisition_builds(contract):
        bid = build.get("id", "")
        result = VerifyResult(product_id=product_id, build_id=bid)
        record = latest_run_record(workdir, product_id, bid)

        if record is None:
            result.checks.append(
                VerifyCheck(
                    name="run_record_present",
                    passed=False,
                    detail=unusable_record_detail(workdir, product_id, bid)
                    or "no run record found: has the build been applied?",
                )
            )
            results.append(result)
            continue

        # Bug A4-4: runners emit lowercase state values ("succeeded", "partial")
        # via RunState.value, but this check previously required uppercase.
        # Use case-insensitive comparison so all casing variants (uppercase
        # legacy records, lowercase new records, mixed) are handled uniformly.
        state = record.get("state", "UNKNOWN")
        result.checks.append(
            VerifyCheck(
                name="run_state_succeeded",
                passed=str(state).upper() in ("SUCCEEDED", "PARTIAL"),
                detail=f"state={state}",
            )
        )

        records_total = int(record.get("records_total", 0))
        result.checks.append(
            VerifyCheck(
                name="records_landed",
                passed=records_total > 0,
                detail=f"records_total={records_total}",
            )
        )

        dlq_records = int(record.get("dlq_records", 0))
        delivery = (build.get("properties", {}).get("delivery") or {}).get("dlq", {}) or {}
        max_dlq = int(delivery.get("maxRecordsBeforeAbort", 10_000))
        result.checks.append(
            VerifyCheck(
                name="no_unexpected_dlq_overflow",
                passed=dlq_records <= max_dlq,
                detail=f"dlq_records={dlq_records} max={max_dlq}",
            )
        )

        cost_props = build.get("properties", {}).get("cost", {}) or {}
        budget = (cost_props.get("budget") or {}).get("monthly", {}) or {}
        if budget:
            facets = record.get("facets", {}) or {}
            cost_used = float(facets.get("cost_records_total", records_total))
            row_cap = budget.get("rows")
            within = row_cap is None or cost_used <= int(row_cap)
            result.checks.append(
                VerifyCheck(
                    name="cost_within_budget",
                    passed=within,
                    detail=f"records_used={cost_used} row_cap={row_cap}",
                )
            )

        result.notes.extend(_pii_scan_notes(build, record))

        results.append(result)
    return results


#: The ids of ``properties.preLand`` that scan the landed rows for PII.
_PII_SCANS = frozenset({"dlp_scan", "tokenize_pii", "tokenize"})


def _pii_scan_notes(build: Dict[str, Any], record: Dict[str, Any]) -> List[str]:
    """What the PII scan of a build that names one said, from the facets of its run record."""
    named = (build.get("properties") or {}).get("preLand") or []
    if not isinstance(named, list) or not _PII_SCANS & {str(h).strip().lower() for h in named}:
        return []
    kept = record.get("facets")
    facets = kept if isinstance(kept, dict) else {}

    def held(name: str) -> Dict[str, Any]:
        value = facets.get(name)
        return value if isinstance(value, dict) else {}

    notes: List[str] = []
    for stream, columns in sorted(held("pii_findings").items()):
        shown = ", ".join(map(str, columns)) if isinstance(columns, list) else str(columns)
        notes.append(
            f"PII scan: {stream}: {shown} look like PII, by pattern, in a sample of the landed "
            "rows. The scan changes no value; policy.privacy.masking masks a column"
        )
    for stream, why in sorted(held("pii_scan_failures").items()):
        error = why.get("error") if isinstance(why, dict) else None
        where = "every stream" if stream == "*" else stream
        notes.append(f"PII scan: {where} was not scanned ({error or 'error'})")
    scanned = facets.get("pii_scanned_streams")
    if not notes:
        streams = ", ".join(map(str, scanned)) if isinstance(scanned, list) else ""
        notes.append(
            f"PII scan: nothing found in a sample of {streams}"
            if streams
            else "PII scan: the last run records no scan"
        )
    return notes


# ── Stage: publish ───────────────────────────────────────────────────────


@dataclass
class PublishResult:
    product_id: str
    expose_id: str
    target: str
    succeeded: bool
    urn: str = ""
    error: Optional[str] = None


def _ensure_builtin_registrars(targets: List[str]) -> None:
    """Register a built-in, env-configured registrar for any planned target
    that has none.

    Explicit registrations (a custom registrar, or a test's fake) are left
    untouched — ``get_registrar`` is checked first, so they take precedence
    over the built-ins. Targets with no environment config resolve to no
    registrar; the dispatcher then records a clear "not configured" result.
    """
    from fluid_build.build_runners import _catalog as orch
    from fluid_build.build_runners.catalog_registrars import build_registrar

    for target in targets:
        if orch.get_registrar(target) is not None:
            continue
        registrar = build_registrar(target)
        if registrar is not None:
            orch.register_registrar(target, registrar)


def publish_acquisition(contract: Dict[str, Any], workdir: Path) -> List[PublishResult]:
    """Register every acquisition build's catalog targets exactly once.

    Builds a :class:`~fluid_build.api.catalog_publication.CatalogPublicationPayload`
    *once per build* and threads it through every catalog target in the
    plan via :func:`register_all_payload`. That centralises the
    expensive bits (parsing the contract, rendering ODPS, rendering
    one ODCS per expose, computing lineage) so they happen exactly
    once regardless of how many catalogs the contract publishes to.

    Per-target configs are resolved from ``FluidConfig`` (env vars +
    ``catalogs.<target>`` blocks) and threaded through so backends
    declared only in ``providers/catalogs/CATALOG_PROVIDERS`` (the CLI
    ``--target`` registry) work here automatically — keeping the two
    surfaces from drifting. As a fallback for backends that haven't
    migrated to the unified config path, :func:`_ensure_builtin_registrars`
    pre-wires env-configured registrars into the legacy ``_catalog``
    dispatcher so a target declared in the contract still resolves.
    """
    from fluid_build.api.catalog_publication import CatalogPublicationPayload
    from fluid_build.build_runners import _catalog as catalog_orchestrator

    target_configs, refused = _collect_target_configs(contract)

    results: List[PublishResult] = []
    product_id = contract.get("id", "")
    classifications = _classifications_from_run_records(contract, workdir)
    payload = CatalogPublicationPayload.from_contract(contract, classifications)

    for build in acquisition_builds(contract):
        plan = catalog_orchestrator.CatalogPlan.from_dict(
            build.get("properties", {}).get("catalog", {})
        )
        # A refused target gets no registrar at all: one built from defaults
        # would fill the credential from the environment for another endpoint.
        for target in [t for t in plan.targets if t in refused]:
            for expose_id in list(build.get("outputs") or []) or [
                a.asset_id for a in payload.assets
            ]:
                results.append(
                    PublishResult(
                        product_id=product_id,
                        expose_id=expose_id,
                        target=target,
                        succeeded=False,
                        error=refused[target],
                    )
                )
        plan.targets = [t for t in plan.targets if t not in refused]
        if not plan.targets:
            continue
        _ensure_builtin_registrars(plan.targets)
        outcome = catalog_orchestrator.register_all_payload(
            plan,
            payload,
            target_configs=target_configs,
        )
        # The canonical path produces one ``RegistrationResult`` per
        # target. We project back to the ``PublishResult`` shape (per
        # product+expose+target) by emitting one entry per output the
        # build declared — every entry shares the target outcome since
        # the registrar's ``register_payload`` publishes the whole
        # product atomically. ``expose_id`` is the build's declared
        # output (preserved for CLI display).
        outputs = list(build.get("outputs") or []) or [a.asset_id for a in payload.assets]
        for r in outcome.results:
            for expose_id in outputs:
                results.append(
                    PublishResult(
                        product_id=product_id,
                        expose_id=expose_id,
                        target=r.target,
                        succeeded=r.succeeded,
                        urn=r.urn,
                        error=r.error,
                    )
                )
    return results


def _collect_target_configs(
    contract: Dict[str, Any],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """Resolve per-target catalog configs for every target named in any
    acquisition build's ``properties.catalog.register``.

    Reading via ``FluidConfig`` picks up both the YAML config blocks
    and the env-var overrides applied in ``get_catalog_config``. Best-
    effort: a failed lookup degrades to an empty dict so the registrar
    factory falls back to its defaults. The exception is a target whose
    endpoint the project config names while its credential would come from
    the environment or the user config, or whose project endpoint fails the
    https / private-address host gate: it is returned in the second dict,
    with the reason, and must not be registered at all.
    """
    targets: List[str] = []
    for build in acquisition_builds(contract):
        for t in (build.get("properties", {}).get("catalog", {}) or {}).get("register", []) or []:
            if t not in targets:
                targets.append(t)
    if not targets:
        return {}, {}
    try:
        from fluid_build.config_manager import FluidConfig, UntrustedCatalogEndpoint
        from fluid_build.observability.reporter import project_endpoint_refusal

        cfg = FluidConfig()
    except Exception:  # noqa: BLE001
        return {}, {}
    out: Dict[str, Dict[str, Any]] = {}
    refused: Dict[str, str] = {}
    for t in targets:
        try:
            resolved = cfg.get_catalog_config(t) or {}
        except UntrustedCatalogEndpoint as exc:
            LOG.warning("Catalog %s: %s.", t, exc)
            refused[t] = str(exc)
            continue
        except Exception:  # noqa: BLE001
            resolved = {}
        # The same host gate ``fluid publish --target`` applies to an endpoint
        # the checkout named, even when that file carries its own key.
        refusal = (
            project_endpoint_refusal(t, resolved)
            if getattr(resolved, "project_endpoint_file", None)
            else None
        )
        if refusal:
            LOG.warning("%s.", refusal)
            refused[t] = refusal
            continue
        out[t] = resolved
    return out, refused


def _classifications_from_run_records(
    contract: Dict[str, Any], workdir: Path
) -> Dict[str, List[str]]:
    """Read PII classifications from the latest run record's facets, if present."""
    classifications: Dict[str, List[str]] = {}
    pid = contract.get("id", "")
    for build in acquisition_builds(contract):
        rec = latest_run_record(workdir, pid, build.get("id", ""))
        if rec is None:
            continue
        for col, labels in (rec.get("facets", {}).get("classifications", {}) or {}).items():
            existing = classifications.setdefault(col, [])
            for lbl in labels:
                if lbl not in existing:
                    existing.append(lbl)
    return classifications


# ── Stage: schedule-sync ─────────────────────────────────────────────────


@dataclass
class ScheduleArtifact:
    product_id: str
    build_id: str
    orchestrator: str  # "airflow" | "dagster" | "prefect" | "cron"
    artifact_path: str
    cron: Optional[str] = None


def schedule_sync_acquisition(
    contract: Dict[str, Any],
    workdir: Path,
    *,
    orchestrators: Optional[List[str]] = None,
) -> List[ScheduleArtifact]:
    """Emit per-orchestrator schedule artifacts for each acquisition build.

    By default emits Airflow + cron; ``orchestrators`` overrides that.
    Artifacts land under ``.fluid/artifacts/<contract-id>/schedule/``.
    """
    from fluid_build.schedulers._approval import refuse_unapproved

    refuse_unapproved(contract)
    chosen = orchestrators or ["airflow", "cron"]
    contract_id = _validate_identifier(contract.get("id", "unknown"), kind="contract.id")
    artifacts_parent = workdir / ".fluid" / "artifacts"
    artifacts_parent.mkdir(parents=True, exist_ok=True)
    artifacts_root = _safe_subpath(artifacts_parent, contract_id, "schedule")
    artifacts_root.mkdir(parents=True, exist_ok=True)

    out: List[ScheduleArtifact] = []
    for build in acquisition_builds(contract):
        bid = _validate_identifier(build.get("id", ""), kind="build.id")
        # A continuous connector keeps running on its own: a schedule beside it
        # is refused by schema 0.7.6, and must not start a second copy here.
        if is_unscheduled_build(build):
            continue
        execution = build.get("execution", {}) or {}
        trigger = execution.get("trigger", {}) or {}
        schedule = trigger.get("schedule")
        if not schedule:
            continue
        schedule = _validate_cron(schedule)

        if "airflow" in chosen:
            _warn_alerts_not_carried(contract, bid)
            dag_path = _safe_subpath(artifacts_root, f"{bid}_dag.py")
            dag_path.write_text(
                _render_airflow_dag(contract_id, bid, build, schedule), encoding="utf-8"
            )
            out.append(
                ScheduleArtifact(
                    product_id=contract_id,
                    build_id=bid,
                    orchestrator="airflow",
                    artifact_path=str(dag_path),
                    cron=schedule,
                )
            )

        if "dagster" in chosen:
            job_path = _safe_subpath(artifacts_root, f"{bid}_dagster.py")
            job_path.write_text(_render_dagster_job(contract_id, bid, schedule), encoding="utf-8")
            out.append(
                ScheduleArtifact(
                    product_id=contract_id,
                    build_id=bid,
                    orchestrator="dagster",
                    artifact_path=str(job_path),
                    cron=schedule,
                )
            )

        if "prefect" in chosen:
            depl_path = _safe_subpath(artifacts_root, f"{bid}_prefect.py")
            depl_path.write_text(
                _render_prefect_deployment(contract_id, bid, schedule), encoding="utf-8"
            )
            out.append(
                ScheduleArtifact(
                    product_id=contract_id,
                    build_id=bid,
                    orchestrator="prefect",
                    artifact_path=str(depl_path),
                    cron=schedule,
                )
            )

        if "cron" in chosen:
            cron_path = _safe_subpath(artifacts_root, f"{bid}.cron")
            cron_path.write_text(_render_cron_entry(contract_id, bid, schedule), encoding="utf-8")
            out.append(
                ScheduleArtifact(
                    product_id=contract_id,
                    build_id=bid,
                    orchestrator="cron",
                    artifact_path=str(cron_path),
                    cron=schedule,
                )
            )
    return out


def _python_safe_name(s: str) -> str:
    """Reduce a validated identifier to a Python-safe symbol.

    The caller already passed it through ``_validate_identifier`` so the
    only character class outside ``[A-Za-z0-9_]`` is dot/dash; we
    map both to ``_``.
    """
    return "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in s)


def _warn_alerts_not_carried(contract: Dict[str, Any], build_id: str) -> None:
    """Say, never drop silently: the acquisition DAG schedule-sync writes runs one ``fluid
    apply`` and carries no alert callbacks; the contract's ``alerts`` routes are wired into the
    DAGs ``fluid generate schedule`` writes (``schedulers/airflow/_alerts.py``)."""
    alerts = contract.get("alerts")
    routes = alerts.get("routes") if isinstance(alerts, dict) else None
    if routes:
        LOG.warning(
            "Acquisition build %s: the Airflow DAG schedule-sync writes carries no alerts; the "
            "contract's alerts.routes are in the DAGs fluid generate schedule writes.",
            build_id,
        )


def _render_airflow_dag(
    contract_id: str, build_id: str, build: Dict[str, Any], schedule: str
) -> str:
    """Render a deterministic Airflow DAG that calls ``fluid apply``.

    Caller MUST validate ``contract_id``, ``build_id``, and ``schedule``
    before calling this. The validators in
    :func:`schedule_sync_acquisition` ensure attacker-controlled
    contract metadata cannot inject Python code into the emitted DAG.
    """
    dag_id = _python_safe_name(f"fluid_{contract_id.replace('.', '_')}_{build_id}")
    # Bound retry count: a malicious contract that smuggles a giant int
    # past schema validation shouldn't be able to bloat the DAG file or
    # spawn 10**9 retries when Airflow loads it.
    raw_retries = build.get("execution", {}).get("retry", {}).get("count", 3)
    try:
        retries = max(0, min(int(raw_retries), 100))
    except (TypeError, ValueError):
        retries = 3
    contract_path = f"contracts/{contract_id}.fluid.yaml"
    return (
        '"""Auto-generated by fluid schedule-sync. Edit the contract, not this file."""\n\n'
        "from datetime import datetime, timedelta\n\n"
        + airflow_dag_import()
        + airflow_standard_import("BashOperator")
        + "\n"
        "default_args = {\n"
        '    "owner": "fluid",\n'
        '    "depends_on_past": False,\n'
        f'    "retries": {retries},\n'
        '    "retry_delay": timedelta(minutes=5),\n'
        "}\n\n"
        f"with DAG(\n"
        f'    dag_id="{dag_id}",\n'
        f'    schedule="{schedule}",\n'
        "    start_date=datetime(2024, 1, 1),\n"
        "    catchup=False,\n"
        "    default_args=default_args,\n"
        f'    tags=["fluid", "acquisition", "{contract_id}"],\n'
        ") as dag:\n"
        "    apply = BashOperator(\n"
        '        task_id="apply",\n'
        f'        bash_command="fluid apply {contract_path} '
        f'--mode amend-and-build --build-id {build_id}",\n'
        "    )\n"
    )


def _render_dagster_job(contract_id: str, build_id: str, schedule: str) -> str:
    """Render a Dagster job. Inputs must be validator-clean."""
    job_name = _python_safe_name(f"fluid_{contract_id.replace('.', '_')}_{build_id}")
    return (
        '"""Auto-generated by fluid schedule-sync. Edit the contract, not this file."""\n\n'
        "import subprocess\n"
        "from dagster import job, op, ScheduleDefinition\n\n"
        "@op\n"
        "def fluid_apply(_):\n"
        "    subprocess.run(\n"
        f'        ["fluid", "apply", "contracts/{contract_id}.fluid.yaml", '
        f'"--mode", "amend-and-build", "--build-id", "{build_id}"],\n'
        "        check=True,\n"
        "    )\n\n"
        "@job\n"
        f"def {job_name}():\n"
        "    fluid_apply()\n\n"
        f'schedule = ScheduleDefinition(job={job_name}, cron_schedule="{schedule}")\n'
    )


def _render_prefect_deployment(contract_id: str, build_id: str, schedule: str) -> str:
    """Render a Prefect deployment. Inputs must be validator-clean."""
    flow_name = _python_safe_name(f"fluid_{contract_id.replace('.', '_')}_{build_id}")
    return (
        '"""Auto-generated by fluid schedule-sync. Edit the contract, not this file."""\n\n'
        "import subprocess\n"
        "from prefect import flow, task\n"
        "from prefect.client.schemas.schedules import CronSchedule\n\n"
        "@task\n"
        "def fluid_apply():\n"
        "    subprocess.run(\n"
        f'        ["fluid", "apply", "contracts/{contract_id}.fluid.yaml", '
        f'"--mode", "amend-and-build", "--build-id", "{build_id}"],\n'
        "        check=True,\n"
        "    )\n\n"
        "@flow\n"
        f"def {flow_name}():\n"
        "    fluid_apply()\n\n"
        f'deployment = {flow_name}.to_deployment(name="{flow_name}", '
        f'schedule=CronSchedule(cron="{schedule}"))\n'
    )


def _render_cron_entry(contract_id: str, build_id: str, schedule: str) -> str:
    """Render a crontab line. Inputs must be validator-clean."""
    return (
        "# Auto-generated by fluid schedule-sync. Edit the contract, not this file.\n"
        f"{schedule} fluid apply contracts/{contract_id}.fluid.yaml "
        f"--mode amend-and-build --build-id {build_id}\n"
    )


# ── Stage: policy-apply ──────────────────────────────────────────────────


@dataclass
class PolicyApplyResult:
    product_id: str
    build_id: str
    actions_applied: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)


def _remove_stale_retention(policy_root: Path) -> None:
    """Remove the ``retention.json`` an earlier run wrote for a block the contract no longer has.

    Best effort, and never at the cost of the other policy files: a file that cannot be removed
    stays, and the sweep says the contract and the file disagree. ``policy_root`` is already
    confined to the policy folder, and a link named ``retention.json`` is removed itself, not
    the file it points at."""
    try:
        (policy_root / "retention.json").unlink(missing_ok=True)
    except OSError as exc:
        LOG.warning("policy_apply.retention_file_not_removed err=%s", type(exc).__name__)


def policy_apply_acquisition(contract: Dict[str, Any], workdir: Path) -> List[PolicyApplyResult]:
    """Translate acquisition-level policy declarations into runtime actions.

    For each acquisition build we register:

    * **PII column masking**: when the run record carries column-level
      classifications, write them to
      ``.fluid/policies/<product>/<build>_pii_masking.json``.
    * **Retention**: write the contract's top-level ``retention`` block
      into ``.fluid/policies/<product>/retention.json``, which ``fluid
      retention sweep`` reads (and compares with the contract). A contract
      with no ``retention`` block takes a file an earlier run wrote with it:
      a block that went away must not keep its old periods.
    * **DLQ alert routing**: write ``observability.alert`` to
      ``.fluid/policies/<product>/alert_channels.json``.
    * **Cost budgets**: write each build's ``properties.cost`` to
      ``.fluid/policies/<product>/<build>_cost_budget.json``.

    Only ``retention.json`` is read back by anything in forge-cli; the other three files are
    written for a tool that reads the policy folder.

    Returning a list of applied actions makes the result inspectable by
    the CLI for human-readable output.
    """
    out: List[PolicyApplyResult] = []
    pid = _validate_identifier(contract.get("id", ""), kind="contract.id")
    policies_parent = workdir / ".fluid" / "policies"
    policies_parent.mkdir(parents=True, exist_ok=True)
    policy_root = _safe_subpath(policies_parent, pid)
    policy_root.mkdir(parents=True, exist_ok=True)

    retention = contract.get("retention")
    if retention:
        _safe_subpath(policy_root, "retention.json").write_text(
            json.dumps(retention, indent=2), encoding="utf-8"
        )
    else:
        _remove_stale_retention(policy_root)

    obs = (contract.get("observability") or {}).get("alert") or {}
    if obs:
        _safe_subpath(policy_root, "alert_channels.json").write_text(
            json.dumps(obs, indent=2), encoding="utf-8"
        )

    for build in acquisition_builds(contract):
        bid = _validate_identifier(build.get("id", ""), kind="build.id")
        applied: List[str] = []
        skipped: List[str] = []

        record = latest_run_record(workdir, pid, bid)
        classifications = (record or {}).get("facets", {}).get("classifications", {}) or {}
        if classifications:
            _safe_subpath(policy_root, f"{bid}_pii_masking.json").write_text(
                json.dumps({"masking": classifications}, indent=2), encoding="utf-8"
            )
            applied.append(f"pii_masking:{len(classifications)}_columns")
        else:
            skipped.append("pii_masking:no_classifications_yet")

        cost = build.get("properties", {}).get("cost")
        if cost:
            _safe_subpath(policy_root, f"{bid}_cost_budget.json").write_text(
                json.dumps(cost, indent=2), encoding="utf-8"
            )
            applied.append("cost_budget")

        if retention:
            applied.append("retention")
        if obs:
            applied.append("alert_channels")

        out.append(
            PolicyApplyResult(
                product_id=pid, build_id=bid, actions_applied=applied, skipped=skipped
            )
        )
    return out
