# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Single source of truth for FLUID's filesystem layout.

Two roots:

* **Workspace-local** (``.fluid/``): per-project state — receipts,
  rollback snapshots, agent transcripts, lineage. Lives next to the
  contract. Path resolves against the current working directory by
  default; override via ``FLUID_WORKSPACE_ROOT``.

* **User-global** (``~/.fluid/``): per-engineer settings, credentials,
  cache. Path resolves against ``$HOME`` by default; override via
  ``FLUID_USER_HOME``.

Every site that previously hardcoded a string literal like
``".fluid/agents"`` or ``"~/.fluid/ai_config.json"`` should call
the helper here instead. One source of truth makes it possible to:

* Run multiple FLUID workspaces side-by-side (point ``FLUID_WORKSPACE_ROOT``
  at a per-test directory).
* Containerise (point ``FLUID_USER_HOME`` at a mounted volume).
* Audit (`fluid env --paths` enumerates every path).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping, Optional

# ── Roots ────────────────────────────────────────────────────────────


def workspace_root() -> Path:
    """Return the workspace root (where ``.fluid/`` lives).

    Defaults to ``Path.cwd()``. Override via ``$FLUID_WORKSPACE_ROOT``
    so test suites and per-tenant runners can sandbox their state
    files without colliding with the user's working directory.
    """
    return workspace_override() or Path.cwd()


def workspace_override() -> Optional[Path]:
    """The folder ``$FLUID_WORKSPACE_ROOT`` names, or ``None`` when it is not set: for a record
    that otherwise goes beside what it is about, a product folder and not the working one."""
    override = os.environ.get("FLUID_WORKSPACE_ROOT")
    return Path(override).expanduser().resolve() if override else None


def user_home() -> Path:
    """Return the user-global FLUID config root.

    Defaults to ``~/.fluid``. Override via ``$FLUID_USER_HOME`` for
    container deployments where ``$HOME`` is read-only or shared.
    """
    override = os.environ.get("FLUID_USER_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return Path("~/.fluid").expanduser().resolve()


def xdg_cache_home(environ: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """The user's cache root: an absolute ``$XDG_CACHE_HOME``, else ``~/.cache``.

    ``None`` when there is no absolute one (no usable home directory). ``environ`` defaults to
    this process's environment. Makes nothing. The roots forge keeps caches under (``fluid/jax``,
    ``fluid/tofu-data``) come from here, so none of them re-reads the variable on its own. On
    Windows ``~`` is the profile folder (``%USERPROFILE%``), so the root is
    ``%USERPROFILE%\\.cache`` unless ``XDG_CACHE_HOME`` names one.
    """
    env = os.environ if environ is None else environ
    base = env.get("XDG_CACHE_HOME")
    if base and os.path.isabs(base):
        return Path(base)
    home = os.path.expanduser("~")
    if not home or home == "~" or not os.path.isabs(home):
        return None
    return Path(home) / ".cache"


# ── Workspace-local paths (under .fluid/) ────────────────────────────


def workspace_dotfluid(*, root: Optional[Path] = None) -> Path:
    """``<root>/.fluid``"""
    return (root or workspace_root()) / ".fluid"


def rollback_state_file(*, root: Optional[Path] = None) -> Path:
    """``<root>/.fluid/rollback-state.json`` — destructive-apply backups."""
    return workspace_dotfluid(root=root) / "rollback-state.json"


def runs_dir(*, root: Optional[Path] = None) -> Path:
    """``<root>/.fluid/runs`` — engine run records (state-store)."""
    return workspace_dotfluid(root=root) / "runs"


def run_record_dir(product_id: str, build_id: str, *, root: Optional[Path] = None) -> Path:
    """``<root>/.fluid/runs/<product-id>/<build-id>``."""
    return runs_dir(root=root) / product_id / build_id


def dlq_dir(run_id: str, *, root: Optional[Path] = None) -> Path:
    """``<root>/.fluid/dlq/<run-id>`` — DLQ NDJSON sinks."""
    return workspace_dotfluid(root=root) / "dlq" / run_id


def context_file(*, root: Optional[Path] = None) -> Path:
    """``<root>/.fluid/context.json`` — interview state + interrupt resume."""
    return workspace_dotfluid(root=root) / "context.json"


def skills_compiled_cache(*, root: Optional[Path] = None) -> Path:
    """``<root>/.fluid/skills.compiled.json`` — industry skills pack."""
    return workspace_dotfluid(root=root) / "skills.compiled.json"


def runtime_dir(*, root: Optional[Path] = None) -> Path:
    """``<root>/runtime`` — apply outputs, generated parquet, reports."""
    return (root or workspace_root()) / "runtime"


def apply_report_html(*, root: Optional[Path] = None) -> Path:
    """``<root>/runtime/apply_report.html``."""
    return runtime_dir(root=root) / "apply_report.html"


# ── User-global paths (under ~/.fluid/) ──────────────────────────────


def user_ai_config(*, root: Optional[Path] = None) -> Path:
    """``~/.fluid/ai_config.json`` — interactive ai-setup state."""
    return (root or user_home()) / "ai_config.json"


def user_personal_memory(*, root: Optional[Path] = None) -> Path:
    """``~/.fluid/personal-memory.json`` — per-engineer copilot memory."""
    return (root or user_home()) / "personal-memory.json"


def user_usage_file(*, root: Optional[Path] = None) -> Path:
    """``~/.fluid/usage.json`` — first-run telemetry / tip cadence."""
    return (root or user_home()) / "usage.json"


def user_cache_dir(*, root: Optional[Path] = None) -> Path:
    """``~/.fluid/cache`` — model price snapshots, schema introspections."""
    return (root or user_home()) / "cache"


def user_store_dir(*, root: Optional[Path] = None) -> Path:
    """``~/.fluid/store`` — episodic memory store (semantic memory backend)."""
    return (root or user_home()) / "store"


__all__ = [
    "workspace_root",
    "user_home",
    "xdg_cache_home",
    "workspace_dotfluid",
    "rollback_state_file",
    "runs_dir",
    "run_record_dir",
    "dlq_dir",
    "context_file",
    "skills_compiled_cache",
    "runtime_dir",
    "apply_report_html",
    "user_ai_config",
    "user_personal_memory",
    "user_usage_file",
    "user_cache_dir",
    "user_store_dir",
]
