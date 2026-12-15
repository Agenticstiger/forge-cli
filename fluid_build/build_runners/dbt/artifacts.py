# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Defensive parser for dbt's ``target/run_results.json`` artifact.

``fluid apply --mode amend-and-build`` shells ``dbt build`` (models +
data-quality tests compiled from the contract's ``dq`` rules). dbt writes
its structured outcome to ``<project>/target/run_results.json`` — a stable,
versioned JSON artifact (current schema ``v6``, ``schemas.getdbt.com``).
This module parses that artifact into a small, version-agnostic shape so
the runner can turn it into a FLUID run record and ``fluid verify`` can
gate on failing contract tests.

**Why stdlib, not ``dbt-artifacts-parser``.** We surveyed
``yu-iskw/dbt-artifacts-parser`` (Apache-2.0) and the OpenMetadata fork —
both parse every ``run_results`` version into typed pydantic models. We
deliberately diverge (see the ``borrow-before-build`` receipts on the PR):

* The four fields FLUID needs — ``unique_id``, ``status``, ``failures``,
  ``execution_time`` — are **stable across run_results v1..v6**. A typed
  per-version parser buys us nothing here.
* That library pulls a heavy ``pydantic`` v2 dependency that would land on
  the light-CLI startup path, and it version-couples to dbt releases (a new
  ``vN`` needs a library bump). Defensive stdlib parsing tolerates any
  ``vN`` and never crashes on a partial / truncated artifact.

We *mirror* its version-agnostic dispatch idea (read
``metadata.dbt_schema_version`` for provenance) but keep parsing tolerant:
every field access is guarded, an unreadable / malformed artifact yields
``None`` rather than raising into the build path.

All imports here are stdlib and function-local where non-trivial, per the
light-CLI startup-budget invariant (this module is only imported from the
dbt runner's post-build hook, never on the ``fluid --help`` cold path).
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

# dbt status vocabularies (stable across artifact versions). Tests report
# ``pass`` / ``fail`` / ``error`` / ``warn`` / ``skipped``; models report
# ``success`` / ``error`` / ``skipped``; source-freshness reports
# ``pass`` / ``warn`` / ``error`` / ``runtime error``.
OK_STATUSES = frozenset({"success", "pass"})
WARN_STATUSES = frozenset({"warn"})
SKIP_STATUSES = frozenset({"skipped"})
# "error-severity": a hard failure of a model or a contract test. dbt uses
# ``error`` for a model that blew up and for a test at ``severity: error``;
# ``fail`` for a test that returned rows; ``runtime error`` for freshness.
ERROR_STATUSES = frozenset({"error", "fail", "runtime error"})


@dataclass
class NodeResult:
    """One entry from ``run_results.json`` ``results[]`` — the version-stable
    subset FLUID cares about."""

    unique_id: str
    status: str
    failures: Optional[int] = None
    execution_time: float = 0.0
    message: Optional[str] = None

    @property
    def is_test(self) -> bool:
        # dbt unique_ids are ``<resource_type>.<package>.<name>``; test nodes
        # are ``test.…`` (both schema tests and data/unit tests).
        return self.unique_id.startswith("test.")

    @property
    def is_error(self) -> bool:
        return self.status.strip().lower() in ERROR_STATUSES

    @property
    def is_warn(self) -> bool:
        return self.status.strip().lower() in WARN_STATUSES

    @property
    def is_ok(self) -> bool:
        return self.status.strip().lower() in OK_STATUSES


@dataclass
class RunResults:
    """Parsed, version-agnostic view of a ``run_results.json`` artifact."""

    schema_version: str = ""
    dbt_version: Optional[str] = None
    invocation_id: Optional[str] = None
    generated_at: Optional[str] = None
    elapsed_time: float = 0.0
    results: List[NodeResult] = field(default_factory=list)

    # ── rollups ──────────────────────────────────────────────────────────
    @property
    def tests(self) -> List[NodeResult]:
        return [n for n in self.results if n.is_test]

    @property
    def models(self) -> List[NodeResult]:
        return [n for n in self.results if not n.is_test]

    @property
    def error_nodes(self) -> List[NodeResult]:
        return [n for n in self.results if n.is_error]

    @property
    def failed_tests(self) -> List[NodeResult]:
        return [n for n in self.tests if n.is_error]

    @property
    def warned_tests(self) -> List[NodeResult]:
        return [n for n in self.tests if n.is_warn]

    @property
    def passed_tests(self) -> List[NodeResult]:
        return [n for n in self.tests if n.is_ok]

    def counts(self) -> Dict[str, int]:
        return {
            "nodes_total": len(self.results),
            "models_total": len(self.models),
            "models_errored": sum(1 for n in self.models if n.is_error),
            "tests_total": len(self.tests),
            "tests_passed": len(self.passed_tests),
            "tests_failed": len(self.failed_tests),
            "tests_warned": len(self.warned_tests),
            "error_severity_failures": len(self.error_nodes),
        }


def _coerce_int(value: Any) -> Optional[int]:
    """Best-effort int coercion. ``failures`` is an int for tests, ``null``
    for models, and occasionally a stringified int in older adapters."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def run_results_path(project_dir: Path) -> Path:
    """Canonical location of the artifact for a dbt project."""
    return Path(project_dir) / "target" / "run_results.json"


def _parse_node(raw: Any) -> Optional[NodeResult]:
    if not isinstance(raw, dict):
        return None
    unique_id = raw.get("unique_id")
    if not isinstance(unique_id, str) or not unique_id:
        return None
    status = raw.get("status")
    return NodeResult(
        unique_id=unique_id,
        status=str(status) if status is not None else "unknown",
        failures=_coerce_int(raw.get("failures")),
        execution_time=_coerce_float(raw.get("execution_time")),
        message=(str(raw["message"]) if raw.get("message") is not None else None),
    )


def parse_run_results_dict(data: Any) -> Optional[RunResults]:
    """Parse an already-loaded ``run_results.json`` mapping.

    Returns ``None`` when the payload is not a dict or lacks a ``results``
    array — a malformed / truncated artifact must never raise into the
    build path.
    """
    if not isinstance(data, dict):
        return None
    raw_results = data.get("results")
    if not isinstance(raw_results, list):
        return None

    metadata = data.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    schema_version = ""
    raw_schema = metadata.get("dbt_schema_version")
    if isinstance(raw_schema, str):
        # e.g. "https://schemas.getdbt.com/dbt/run-results/v6.json" → "v6"
        schema_version = raw_schema.rstrip("/").rsplit("/", 1)[-1].replace(".json", "")

    nodes: List[NodeResult] = []
    for raw in raw_results:
        node = _parse_node(raw)
        if node is not None:
            nodes.append(node)

    return RunResults(
        schema_version=schema_version,
        dbt_version=(str(metadata["dbt_version"]) if metadata.get("dbt_version") else None),
        invocation_id=(str(metadata["invocation_id"]) if metadata.get("invocation_id") else None),
        generated_at=(str(metadata["generated_at"]) if metadata.get("generated_at") else None),
        elapsed_time=_coerce_float(data.get("elapsed_time")),
        results=nodes,
    )


def parse_run_results(project_dir: Path) -> Optional[RunResults]:
    """Load and parse ``<project_dir>/target/run_results.json``.

    Best-effort: a missing file, an unreadable file, or malformed JSON all
    yield ``None`` rather than raising. The dbt runner treats ``None`` as
    "no artifact to record" and continues.
    """
    import json  # function-local: keep this off any hot import path

    path = run_results_path(project_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    return parse_run_results_dict(data)


# ── The manifest: which models a run rebuilt, and their model contracts ───────────────

#: A manifest or run results file larger than this many bytes is not read: one note is not
#: worth holding the whole graph of a project that large in memory.
MANIFEST_READ_LIMIT = 256 * 1024 * 1024

#: A file's modification time can trail the wall clock by a scheduler tick, so a file written
#: up to this many seconds before ``written_since`` still counts as this run's.
_MTIME_SLACK_S = 2.0


def manifest_path(project_dir: Path) -> Path:
    """Where dbt writes the manifest of a project's last invocation."""
    return Path(project_dir) / "target" / "manifest.json"


def _fresh_json(path: Path, written_since: float) -> Any:
    """The JSON document at ``path``, or ``None`` unless it is a regular file written no
    earlier than ``written_since`` and at most :data:`MANIFEST_READ_LIMIT` bytes. Neither the
    file nor the ``target`` folder it sits in may be a link, and a pipe is refused without
    waiting for a writer (``O_NONBLOCK``). A document nested too deep to parse is ``None``
    too, and every descriptor opened here is closed."""
    import json  # function-local: keep this off any hot import path

    try:
        if stat.S_ISLNK(os.lstat(path.parent).st_mode):
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
    except OSError:
        return None
    handle = None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size > MANIFEST_READ_LIMIT
            or info.st_mtime < written_since - _MTIME_SLACK_S
        ):
            return None
        handle = os.fdopen(fd, "rb")
        return json.loads(handle.read())
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        if handle is not None:
            handle.close()
        else:
            os.close(fd)


def built_models(project_dir: Path, *, written_since: float) -> Optional[List[Dict[str, Any]]]:
    """The model nodes of ``<project_dir>/target/manifest.json`` that ``run_results.json``
    records as built, when dbt wrote both at or after ``written_since`` (seconds since the
    epoch, taken before the build started). dbt writes the manifest for the whole project,
    whatever ``--select`` chose, so only the run results say which models this run built.

    ``None`` when there is nothing to trust: either file missing, older than the run (it
    describes the code of an earlier one), not a regular file, larger than
    :data:`MANIFEST_READ_LIMIT`, or not what dbt writes. dbt-checkpoint's
    ``check-model-has-contract`` and dbt-project-evaluator's
    ``fct_public_models_without_contract`` read models' contracts from the manifest too.
    """
    manifest = _fresh_json(manifest_path(project_dir), written_since)
    results = parse_run_results_dict(_fresh_json(run_results_path(project_dir), written_since))
    nodes = manifest.get("nodes") if isinstance(manifest, dict) else None
    if not isinstance(nodes, dict) or results is None:
        return None
    built = {result.unique_id for result in results.results if result.is_ok}
    return [
        node
        for unique_id, node in nodes.items()
        if unique_id in built and isinstance(node, dict) and node.get("resource_type") == "model"
    ]


def replaces_table(model: Mapping[str, Any], *, full_refresh: bool) -> bool:
    """Whether dbt-bigquery rebuilt ``model``'s table, with CREATE OR REPLACE TABLE (or a
    Python model's ``WRITE_TRUNCATE``): a ``table`` model always, an ``incremental`` one only
    under a full refresh (``--full-refresh``, or its own ``full_refresh: true``; its own
    ``full_refresh: false`` keeps it incremental under ``--full-refresh`` too, as dbt does). A
    merge or an insert-overwrite into an existing table keeps its schema and its row access
    policies."""
    config = model.get("config") if isinstance(model.get("config"), Mapping) else {}
    materialized = str(config.get("materialized") or "").strip().lower()
    if materialized == "incremental":
        own = config.get("full_refresh")
        return own is True or (full_refresh and own is not False)
    return materialized == "table"


def _enforced(model: Mapping[str, Any]) -> bool:
    """Whether dbt holds ``model`` to an enforced model contract (dbt records it both on the
    node and in its config)."""
    config = model.get("config") if isinstance(model.get("config"), Mapping) else {}
    return any(
        isinstance(holder, Mapping) and holder.get("enforced") is True
        for holder in (model.get("contract"), config.get("contract"))
    )


def _not_null_columns(model: Mapping[str, Any]) -> Set[str]:
    """The case-folded names of the columns a ``not_null`` constraint covers, on the column
    or in a model-level constraint naming it."""
    held: Set[str] = set()
    columns = model.get("columns") if isinstance(model.get("columns"), Mapping) else {}
    for name, column in columns.items():
        constraints = column.get("constraints") if isinstance(column, Mapping) else None
        if any(isinstance(c, Mapping) and c.get("type") == "not_null" for c in constraints or []):
            held.add(str(name).casefold())
    for constraint in model.get("constraints") or []:
        if isinstance(constraint, Mapping) and constraint.get("type") == "not_null":
            held.update(str(name).casefold() for name in constraint.get("columns") or [])
    return held


def contract_gaps(model: Mapping[str, Any], required: Iterable[str]) -> List[str]:
    """What keeps a rebuild of ``model`` from keeping the ``required`` columns REQUIRED: no
    enforced model contract, or a required column without a ``not_null`` constraint. Empty
    when nothing does. dbt-bigquery writes an enforced contract's column list, constraints
    included, into its CREATE OR REPLACE TABLE; without one the table takes the SELECT's
    columns, which are all NULLABLE. BigQuery column names are compared without case, as
    BigQuery compares them."""
    if not _enforced(model):
        return ["no enforced contract"]
    held = _not_null_columns(model)
    missing = [name for name in required if name.casefold() not in held]
    return [f"no not_null constraint on {', '.join(missing)}"] if missing else []
