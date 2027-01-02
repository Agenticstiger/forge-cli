# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/local.py
# Production-grade Local provider for FLUID Build
#
# What’s new vs. previous version:
# - If the incoming plan has ONLY unsupported ops (e.g., ensure_dataset/table),
#   we now fall back to a runnable SQL action derived from the FLUID contract.
#   The original infra ops are kept as "noop" so the report remains complete.
# - Added explicit "noop" handler (skipped: true).
# - Clear logs for the fallback decision and model lookup.
#
# Requirements:
#   pip install 'duckdb>=1.5,<3' pandas pyarrow  (pyarrow optional, improves parquet)
#
from __future__ import annotations

import copy
import functools
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from fluid_build._console import cprint
from fluid_build._contract_loader import read_extensions
from fluid_build._errors import user_error_text
from fluid_build.observability.secret_redactor import redact_secret_text, redact_value
from fluid_build.providers._duckdb_compat import (
    NO_ROWS_TO_WRITE,
    is_one_statement,
    one_row,
    pin_session_zone_to_utc,
    query_relation,
    relation_view,
)
from fluid_build.providers._duckdb_read import build_register_view_sql
from fluid_build.providers._duckdb_sandbox import (
    DuckDBAllowlist,
    WorkspaceGrant,
    broad_root_reason,
    copy_tmp_path,
    copy_tmp_paths,
    folders_may_have_changed,
    is_sandbox_refusal,
    refuse_backslash,
    refuse_broad_root,
    sandbox_refusal_message,
    secure_duckdb_connect,
    unaliased_dir,
    workspace_grant,
)
from fluid_build.providers._sql_safety import quote_ansi_string_literal, validate_ident
from fluid_build.providers.base import ApplyResult, BaseProvider, ProviderMetadata
from fluid_build.util.location_scheme import lower_scheme, url_scheme

from . import iceberg_publish, masking_check
from .util.logging import (
    duration_ms,
    redact_dict,
    redact_sql,
)

# Import retry and logging utilities
from .util.retry import with_retry

JSONLike = Dict[str, Any]
PathLike = Union[str, Path]

#: ``local_sandbox_roots`` goes here, not to the provider's own logger: that
#: one is pinned at INFO (``providers/base.py``), which drops a DEBUG line
#: before ``--debug`` or a ``--log-file`` sink can see it. This logger follows
#: the level the CLI sets.
_SANDBOX_LOG = logging.getLogger("fluid_build.providers.local.sandbox")

# ------------------------------ Utilities ------------------------------ #

RESERVED_LOG_KEYS = {
    "name",
    "msg",
    "message",
    "args",
    "asctime",
    "created",
    "exc_info",
    "exc_text",
    "filename",
    "funcName",
    "levelname",
    "levelno",
    "lineno",
    "module",
    "msecs",
    "pathname",
    "process",
    "processName",
    "relativeCreated",
    "stack_info",
    "thread",
    "threadName",
}


def _log_sandbox_roots(
    provider: Any,
    grant: WorkspaceGrant,
    anchor: Optional[Path],
    runtime: Optional[str],
    scratch: Optional[Path],
) -> None:
    """Say which directories contract SQL may use, once per run, not per connection.

    ``local_sandbox_roots`` at DEBUG on each run (``fluid --debug``,
    ``FLUID_LOG_LEVEL=DEBUG``, or ``--log-level DEBUG --log-file``), and
    ``local_workspace_not_granted`` (a warning, shown by default) when the
    workspace found above the contract is too broad to grant, naming it and
    the fix.
    """
    roots = {
        "anchor": str(anchor) if anchor else None,
        "workspace": str(grant.granted) if grant.granted else None,
        "runtime": runtime,
        "scratch": str(scratch) if scratch else None,
    }
    key = tuple(roots.values())
    if getattr(provider, "_sandbox_roots_logged", None) == key:
        return
    provider._sandbox_roots_logged = key
    if grant.refused:
        provider._log_warn(
            grant.not_granted_message(),
            {"workspace": str(grant.found), "reason": grant.refused},
        )
    shown = ", ".join(f"{name}={value}" for name, value in roots.items() if value)
    _SANDBOX_LOG.debug(f"local_sandbox_roots: {shown}", extra=_safe_extra(redact_dict(roots)))


def _safe_extra(extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Avoid clobbering LogRecord fields by nesting custom keys under ctx."""
    extra = extra or {}
    if any(k in RESERVED_LOG_KEYS for k in extra.keys()):
        return {"ctx": extra}
    if "ctx" not in extra:
        return {"ctx": extra}
    return extra


def _now_iso() -> str:
    import datetime as _dt

    return (
        _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )


def _validate_ident(name: str) -> str:
    """Compatibility wrapper around the shared SQL identifier validator."""
    return validate_ident(name)


def _mkdir(p: PathLike) -> Path:
    p = Path(p)
    refuse_backslash(p)  # DuckDB would write into another folder than this one
    p.mkdir(parents=True, exist_ok=True)
    return p


def _ext(p: Path) -> str:
    return p.suffix.lower().lstrip(".")


def _has_glob(path: Path) -> bool:
    s = path.as_posix()
    return any(ch in s for ch in ("*", "?", "["))


def _is_s3_uri(path: str) -> bool:
    return url_scheme(path) == "s3"


def _declared_location(spec: Any) -> Optional[str]:
    """The location an input or output spec declares, as the allowlist grants it."""
    raw = spec.get("path") if isinstance(spec, dict) else spec
    if not raw:
        return None
    raw = str(raw)
    # Only s3:// is remote here (``_register_mapping_input``): any other string
    # is a local path, as ``Path`` reads it.
    return raw if _is_s3_uri(raw) else str(Path(raw))


def _declared_io(action: Dict[str, Any]) -> Tuple[List[Any], List[Any]]:
    """``(inputs, outputs)``: what ``action`` declares it reads and writes through DuckDB."""
    op = (action.get("op") or action.get("type") or "").lower().strip()
    inputs: List[Any] = []
    outputs: List[Any] = []
    if op in {"sql", "query", "execute_sql"}:
        for key in ("inputs", "tables", "outputs", "out"):
            value = action.get(key) or []
            found = outputs if key in {"outputs", "out"} else inputs
            found.extend(value if isinstance(value, list) else [value])
    elif op == "load_data":
        inputs.append(action.get("path"))
    elif op in {"copy", "materialize"}:
        outputs.append(action.get("dst") or action.get("out") or action.get("path"))
    return [spec for spec in inputs if spec], [spec for spec in outputs if spec]


def _s3_bucket_regions(specs: Iterable[Any]) -> Dict[str, Optional[str]]:
    """``{bucket: region}`` for every ``s3://`` input or output spec.

    A spec's ``region`` is the binding's ``location.region``. The first spec
    that names a region for a bucket sets it: one bucket lives in one region.
    """
    buckets: Dict[str, Optional[str]] = {}
    for spec in specs:
        raw = spec.get("path") if isinstance(spec, dict) else spec
        if isinstance(spec, dict) and spec.get("files"):
            # A listed input: the objects were named one by one (``providers/_s3_listing``),
            # so the glob they came from is not read.
            raw = spec["files"][0]
        if not isinstance(raw, str) or not _is_s3_uri(raw):
            continue
        from fluid_build.providers._object_store_policy import refuse_s3_glob

        refuse_s3_glob(raw)
        bucket = raw.split("://", 1)[1].split("/", 1)[0]
        region = spec.get("region") if isinstance(spec, dict) else None
        if bucket and not buckets.get(bucket):
            buckets[bucket] = str(region) if region else None
    return buckets


def _env_values(action: Any) -> Dict[str, str]:
    """``{variable: value}`` for the variables the SQL of ``action`` names. A planned action holds
    its SQL as written; the build runner names them (``env_names``) beside the SQL it filled in."""
    from fluid_build.util.env_templates import placeholder_names

    if not isinstance(action, dict):
        return {}
    names = placeholder_names(action.get("sql")) or action.get("env_names") or []
    return {name: os.environ[name] for name in names if os.environ.get(name)}


def _with_placeholders(text: str, values: Dict[str, str]) -> str:
    """``text`` with each of ``values`` written back as ``{{ env.NAME }}``, in any case, as DuckDB
    lowers a name. One of one or two characters only where it stands alone."""
    if not values:
        return text
    names = {value.lower(): name for name, value in values.items()}
    found = "|".join(
        re.escape(value) if len(value) > 2 else rf"(?<!\w){re.escape(value)}(?!\w)"
        for value in sorted(values.values(), key=len, reverse=True)
    )
    return re.sub(
        found,
        lambda m: f"{{{{ env.{names.get(m[0].lower(), 'NAME')} }}}}",
        text,
        flags=re.IGNORECASE,
    )


#: A piece of a value, this long, that stands in a message is taken for the value.
_PIECE = 6


def _said_as_written(said: str, values: Dict[str, str], written: str) -> str:
    """``said``, DuckDB's words, with ``{{ env.NAME }}`` for each of ``values``. DuckDB cuts a long
    value short, reads the quotes of a text and quotes the statement (``LINE 1: ...``). Where a
    piece of a value is left, its words are left out and the statement is shown as ``written``."""
    if not values:
        return said
    text = re.sub(r"(?m)^\s*(LINE \d+:.*|\^)$\n?", "", said).rstrip()
    text = _with_placeholders(text, values)
    shown, known = text.lower(), written.lower()
    for name, value in values.items():
        low = value.lower()
        pieces = {low[i : i + _PIECE] for i in range(len(low) - _PIECE + 1)}
        if any(piece in shown and piece not in known for piece in pieces):
            kind = re.match(r"[A-Z][A-Za-z ]* Error", said)
            statement = f" The statement as written: {written.strip()[:400]}" if written else ""
            return (
                f"{kind[0] if kind else 'DuckDB error'}: its words are left out, because they "
                f"quote a part of what {{{{ env.{name} }}}} holds.{statement}"
            )
    return text


def _quoting_placeholders(run: Any, values: Dict[str, str], written: str) -> Any:
    """``run``, whose DuckDB errors are said by :func:`_said_as_written`."""
    if not values:
        return run
    import duckdb

    def asked() -> Any:
        try:
            return run()
        except duckdb.Error as exc:
            raise type(exc)(_said_as_written(str(exc), values, written)) from None

    return asked


def _guess_table_name_from_path(p: Path) -> str:
    stem = re.sub(r"[^A-Za-z0-9_]+", "_", p.stem)
    return stem or "t"


# --------------------------- DuckDB adaptor ---------------------------- #


@dataclass
class _StagedMasked:
    """A masked file that passed its check and waits, as ``tmp``, to be put at ``dst``."""

    tmp: Path
    dst: Path
    fmt: str
    previews: List[Path]


class _Duck:
    _duck = None

    @classmethod
    def get(cls):
        if cls._duck is None:
            try:
                import duckdb  # type: ignore
            except Exception as e:
                raise RuntimeError(
                    "duckdb not installed. Install it with: pip install 'duckdb>=1.5,<3'"
                ) from e
            cls._duck = duckdb
        return cls._duck


# ----------------------------- Provider -------------------------------- #


class LocalProvider(BaseProvider):
    """Local development provider using DuckDB.

    Runs FLUID contracts locally for rapid iteration and testing.
    Supports SQL execution, file loading, and CSV/Parquet output.
    """

    name = "local"

    @classmethod
    def get_provider_info(cls) -> ProviderMetadata:
        return ProviderMetadata(
            name="local",
            display_name="Local (DuckDB)",
            description="Local development provider — runs FLUID contracts via DuckDB for rapid iteration",
            version="0.7.1",
            author="Agentics AI / DustLabs",
            supported_platforms=["local", "duckdb"],
            tags=["local", "development", "duckdb", "sql"],
        )

    SUPPORTED_OPS = {
        "sql",
        "query",
        "copy",
        "materialize",
        "noop",
        "load_data",
        "execute_sql",
        iceberg_publish.PUBLISH_OP,
    }

    def __init__(
        self,
        *,
        project: Optional[str] = None,
        region: Optional[str] = None,
        logger: Optional[Any] = None,
        persist: bool = False,
        anchor_dir: Optional[PathLike] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(project=project, region=region, logger=logger, **kwargs)
        self.persist = persist  # Enable persistent DuckDB at ~/.fluid/local.db
        # Directory a relative ``exposes[].binding.location.path`` resolves
        # against: the SOURCE contract's directory (``fluid_build.util.
        # binding_paths``). ``None`` keeps the historical working-directory
        # semantics for callers that have no source contract to anchor to.
        self.anchor_dir: Optional[Path] = Path(anchor_dir) if anchor_dir else None

    def _anchored(self, contract: Dict[str, Any]) -> Dict[str, Any]:
        """``contract`` with its relative expose paths anchored at :attr:`anchor_dir`."""
        if self.anchor_dir is None or not isinstance(contract, dict):
            return contract
        from fluid_build.util.binding_paths import anchor_binding_paths

        return anchor_binding_paths(
            iceberg_publish.with_default_landings(contract), self.anchor_dir
        )

    # ------------------------- Sandboxed DuckDB ------------------------- #

    def _declare_run_io(self, actions: Iterable[Dict[str, Any]]) -> None:
        """Record what every action of this run declares, before any SQL runs.

        One apply shares one session database, so a view one action registers
        over a file is read again by a later action's SQL: every connection of
        the run gets the run's whole declared allowlist, not just its own.
        """
        inputs: List[Any] = []
        outputs: List[Any] = []
        for action in actions:
            flat = dict(action)
            payload = flat.pop("payload", None)
            if isinstance(payload, dict):
                for key, value in payload.items():
                    flat.setdefault(key, value)
            reads, writes = _declared_io(flat)
            inputs.extend(reads)
            outputs.extend(writes)
        self._run_io = (inputs, outputs)

    def _allowlist(self, inputs: Iterable[Any], *, outputs: Iterable[Any] = ()) -> DuckDBAllowlist:
        """What this provider's SQL may touch, and nothing else.

        The source contract's directory (``anchor_dir``) and the FLUID
        workspace it sits in (:func:`workspace_grant`), the run's session scratch directory,
        ``./runtime`` (where previews and default outputs land), and each
        location the actions declare: an input file, an output file, an
        ``s3://`` prefix. A contract's SQL that names any other path,
        ``/etc/passwd`` or ``~/.aws/credentials``, is refused by DuckDB.
        ``./runtime`` is left out when it is a symlink that leads outside the
        contract's directory and workspace (:func:`unaliased_dir`). A contract
        directory that is ``$HOME``, a home or temp directory or ``/`` is
        refused (:func:`refuse_broad_root`); without a contract directory, a
        working directory like that is not a root for declarations.

        A declared location is granted only inside those directories (plus
        the upstream roots in ``FLUID_UPSTREAM_CONTRACTS`` and the operator's
        ``FLUID_DUCKDB_ALLOWED_DIRS``): the contract's author writes the
        declaration, so it must not be a way to grant the host
        (``DuckDBAllowlist.with_declared``). A relative declared path is
        resolved where DuckDB opens it, the working directory, and is confined
        all the same.

        ``inputs`` are what the SQL reads, ``outputs`` what it writes. Each local
        output also gets the ``tmp_`` sibling a ``COPY ... TO`` over an existing
        file writes first (:func:`copy_tmp_path`), confined the same way:
        without it, an output outside the directories granted whole was written
        once and refused on every run after. Inputs get none, nor do ``s3://``
        and directory outputs (written in place, :func:`copy_tmp_paths`); the
        directory an output file is in is not granted for it.
        """
        from fluid_build.util.upstream_discovery import collect_search_roots

        session = getattr(self, "_session_db", None)
        scratch = Path(session).parent if session else None
        # The contract's directory is granted whole, so not one at $HOME, /tmp
        # or /. Without one (a bare ``apply`` of actions), the working directory
        # stands in for it as a root for declarations, but only a narrow one.
        anchor: Optional[Path]
        if self.anchor_dir is not None:
            refuse_broad_root(self.anchor_dir)
            anchor = self.anchor_dir
        else:
            anchor = None if broad_root_reason(Path.cwd()) else Path.cwd()
        # A contract inside a FLUID workspace may read its sibling products' files
        # by path, as consumes[] does; not one at $HOME, /tmp or /, nor one above the
        # contract's own repository (workspace_grant).
        workspace = (grant := workspace_grant(self.anchor_dir)).granted
        # ``./runtime`` is in the working directory, usually the contract's
        # own, so the contract's repository can ship it as a symlink
        # (``runtime -> ../../..``). Granted only where its name says it is, or
        # inside the contract's directory or workspace; otherwise not at all.
        runtime = unaliased_dir("runtime", within=[anchor, workspace])
        if runtime is None:
            self._log_warn(
                "local_runtime_not_granted",
                {"runtime": str(Path("runtime").absolute()), "reason": "symlink_leads_out"},
            )
        allow = DuckDBAllowlist.none().with_dirs(self.anchor_dir, workspace, runtime, scratch)
        within = [anchor, runtime, scratch, *collect_search_roots(workspace)]
        _log_sandbox_roots(self, grant, anchor, runtime, scratch)
        for spec in inputs:
            if (location := _declared_location(spec)) is not None:
                allow = allow.with_declared(location, within=within)
        for spec in outputs:
            if (location := _declared_location(spec)) is not None:
                allow = allow.with_declared(location, *copy_tmp_paths(location), within=within)
        return allow

    def _connect(
        self,
        inputs: Iterable[Any] = (),
        outputs: Iterable[Any] = (),
        *,
        config: Optional[Dict[str, Any]] = None,
    ):
        """The provider's one way to DuckDB: sandboxed to :meth:`_allowlist`.

        ``inputs`` and ``outputs`` are the calling action's own declared locations,
        added to the run's (:meth:`_declare_run_io`). The S3 buckets among them get
        their extensions and credential secret before the configuration is locked.
        """
        _Duck.get()
        run_inputs, run_outputs = getattr(self, "_run_io", ((), ()))
        all_inputs = [*run_inputs, *inputs]
        all_outputs = [*run_outputs, *outputs]
        allow = self._allowlist(all_inputs, outputs=all_outputs)
        self._last_allow = allow

        def _prepare(con: Any) -> None:
            # The session zone is UTC, as the runner that lands a build's rows sets it: a CSV
            # output holds a TIMESTAMPTZ as text in the session zone's offset, so the bytes of
            # an output followed the zone of the machine that applied the contract.
            pin_session_zone_to_utc(con)
            self._attach_object_stores(con, [*all_inputs, *all_outputs])

        return secure_duckdb_connect(
            self._get_db_path(),
            allow=allow,
            config=config,
            before_lock=_prepare,
        )

    def _get_db_path(self) -> str:
        """Get database path - persistent, session-scoped, or in-memory."""
        if self.persist:
            db_dir = Path.home() / ".fluid"
            db_dir.mkdir(parents=True, exist_ok=True)
            return str(db_dir / "local.db")
        # During an apply run, use a session-scoped file DB so tables
        # created by one action are visible to later actions.
        if hasattr(self, "_session_db"):
            return self._session_db
        return ":memory:"

    # ---------------------------- Public API ---------------------------- #

    def capabilities(self) -> Dict[str, bool]:
        """
        Advertise Local Provider capabilities.

        Updated to match GCP provider feature set for consistency.
        """
        return {
            "planning": True,  # Full planning engine with planner.py
            "apply": True,  # Execution via DuckDB
            "render": True,  # OPDS export support
            "graph": True,  # Dependency graphing
            "auth": False,  # No auth needed for local
        }

    def plan(
        self,
        contract: Dict[str, Any],
        *,
        mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Generate local execution plan from FLUID contract.

        Uses full planning engine to create properly ordered actions:
        - load_data: Import consumes[] files
        - execute_sql: Run transformations
        - materialize: Write exposes[] outputs
        - iceberg_publish: Replace an Iceberg table's rows with what was written

        The optional ``mode`` argument carries the apply-time mode
        (``replace`` / ``replace-and-build`` etc.). Forwarded to the
        planner so destructive modes can adjust materialisation
        strategy (e.g. CREATE OR REPLACE TABLE for SQL transforms,
        ``COPY ... TO`` overwriting for parquet sinks). Local SDP via
        DuckDB acquisition already overwrites parquet implicitly via
        ``COPY ... TO`` so this is mostly a no-op for SDP — but SQL
        transforms (engine: sql, pattern: embedded-logic) honour it.

        Args:
            contract: FLUID contract (0.7.x format)
            mode: apply-time mode; None for additive default

        Returns:
            List of actions ready for apply()
        """
        self._log_info("local_plan_start", {"contract_id": contract.get("id"), "mode": mode})
        written = contract  # a publish's identity is the contract as written
        contract = self._anchored(contract)

        # Import planner (lazy to avoid circular import)
        from .planner import plan_actions, validate_plan

        try:
            try:
                actions = plan_actions(
                    contract,
                    self.project,
                    self.region,
                    self.logger,
                    mode=mode,
                    identity_contract=written,
                )
            except TypeError:
                # Older planner signature without mode kwarg.
                actions = plan_actions(contract, self.project, self.region, self.logger)

            # Validate plan before returning
            is_valid, errors = validate_plan(actions, self.logger)

            if not is_valid:
                self._log_error("local_plan_validation_failed", {"errors": errors})
                # plan() only reports (``fluid plan`` and ``fluid diff`` read it too);
                # apply() refuses such a plan before it writes anything.

            self._log_info(
                "local_plan_complete",
                {"contract_id": contract.get("id"), "actions_count": len(actions)},
            )

            return actions

        except Exception as e:
            self._log_error("local_plan_error", {"error": redact_secret_text(user_error_text(e))})
            raise

    def apply(
        self,
        actions: Optional[List[Dict[str, Any]]] = None,
        plan: Optional[Dict[str, Any]] = None,
        out: Optional[str] = None,
        **kwargs: Any,
    ) -> ApplyResult:
        """
        Execute a plan locally. Accepts either `actions` or `plan` (or both).
        - If only `plan` passed, derive actions = plan["actions"] or from embedded contract.
        - If only `actions` passed, execute them.
        - If both passed, prefer explicit `actions`.
        Fallback:
        - If the plan contains ONLY unsupported ops (e.g., ensure_dataset/table),
          we keep those as 'noop' (skipped) AND append a derived SQL action from the contract
          so the run still produces tangible artifacts.
        """
        start_ts = time.time()
        self._log_info("local_apply_start", {"project": self.project, "region": self.region})
        folders_may_have_changed()  # a hook of a plugin may have run since they were looked at

        # ---- Normalize actions from inputs ----
        norm_actions: Optional[List[Dict[str, Any]]] = None
        if isinstance(actions, list):
            norm_actions = actions
        elif plan is not None:
            if isinstance(plan, dict):
                if isinstance(plan.get("actions"), list):
                    norm_actions = plan["actions"]
                elif isinstance(plan.get("contract"), dict):
                    norm_actions = self._derive_actions_from_contract(
                        read_extensions(plan["contract"])
                    )
                else:
                    norm_actions = self._derive_actions_from_contract(
                        read_extensions(plan)
                    )  # treat plan itself as contract
            else:
                raise TypeError(
                    "LocalProvider.apply: plan must be a dict with actions or a contract"
                )
        else:
            raise ValueError(
                "LocalProvider.apply needs actions, or a plan with actions or a contract"
            )

        if not isinstance(norm_actions, list):
            raise TypeError("LocalProvider.apply requires a list of action dicts (plan/actions)")

        # ---- If all ops unsupported, fall back to contract-derived SQL ----
        ops = [self._op_name(a) for a in norm_actions]
        has_supported = any(op in self.SUPPORTED_OPS for op in ops)
        if not has_supported:
            contract = None
            if isinstance(plan, dict):
                contract = plan.get("contract")
            if contract is None:
                contract = kwargs.get("contract")
            contract = read_extensions(contract)
            if isinstance(contract, dict):
                self._log_info(
                    "local_fallback_contract_actions", {"reason": "only_unsupported_ops"}
                )
                derived = self._derive_actions_from_contract(contract, strict=False)
                # Preserve original infra ops as explicit NOOPs for auditability
                norm_actions = [self._infra_as_noop(a) for a in norm_actions] + derived
            else:
                # No contract to derive SQL from: report each action as skipped. A demo
                # artifact used to be written here, and counted as the run's output.
                self._log_info("local_all_actions_skipped", {"reason": "no_supported_op"})
                norm_actions = [self._infra_as_noop(a) for a in norm_actions]

        # ---- Refuse a plan that cannot be backed with data, before writing anything ----
        # A planner-shaped action (it carries a ``payload``) that validate_plan rejects, an
        # expose with no source table for one, used to get a placeholder file and a green
        # "deployed successfully": the plan was logged as invalid and applied anyway.
        from .planner import (
            LocalPlanError,
            url_file_write_error,
            url_file_writes,
            validate_plan,
        )

        at_a_url = url_file_writes(norm_actions)
        if at_a_url:
            raise url_file_write_error(at_a_url)
        planned = [
            a for a in norm_actions if isinstance(a, dict) and isinstance(a.get("payload"), dict)
        ]
        valid, problems = validate_plan(planned, self.logger, report=False)
        if not valid:
            from fluid_build._errors import doc_url

            product = (plan or {}).get("contract", {}).get("id") if isinstance(plan, dict) else None
            raise LocalPlanError(
                code="local_plan_invalid",
                what=(
                    f"the local plan for {product or 'this contract'!r} has {len(problems)} "
                    "problem(s); nothing was written"
                ),
                why="; ".join(problems),
                fix=(
                    "Give each expose a build that names it in builds[].outputs and "
                    "carries properties.sql (or, for a pattern: multi-stage build, a stage "
                    "whose outputs name it), or declare the expose's source_table. An expose "
                    "that a script or a dbt project writes needs --mode amend-and-build."
                ),
                doc=doc_url(),
                extras={"errors": list(problems)},
            )

        contract = self._masking_contract(plan, kwargs)
        self._say_passed_over(norm_actions, contract)

        # ---- create-only: refuse an existing target before anything is written ----
        self._refuse_existing_files(norm_actions)

        # ---- Ask each Iceberg catalogue before anything is written ----
        self._preflight_publishes(norm_actions)

        # ---- A masked expose of a SQL build: refuse what cannot be checked, and mark the
        # files whose values are checked before they are put in place ----
        self._prepare_masking(norm_actions, contract)

        # ---- Execute ----
        # A session-scoped DB file, so tables persist across actions. Created only
        # once the plan is accepted (a refused plan leaves nothing behind) and
        # removed whatever happens to the actions.
        session_dir = tempfile.mkdtemp(prefix="fluid_")
        self._session_db = str(Path(session_dir) / "session.duckdb")
        try:
            self._declare_run_io(a for a in norm_actions if isinstance(a, dict))
            results: List[Dict[str, Any]] = []
            error_count = 0
            failed_builds: set = set()  # builds whose stage failed: their later stages do not run
            self._written_files: set = set()  # what this run wrote: all a publish may read
            unsuccessful: set[str] = set()  # builds that failed or were not run
            self._sql_values: Dict[str, str] = {}  # of every variable the run has filled in
            for idx, action in enumerate(norm_actions):
                of_build, waits_for = self._waits(action)
                missing = next((b for b in waits_for if b in unsuccessful), None)
                if missing is not None:
                    if of_build not in unsuccessful:
                        cprint(
                            f"⏭️  Build '{of_build}' skipped: it waits for build "
                            f"'{missing}', which did not succeed.",
                            markup=False,
                        )
                    unsuccessful.add(str(of_build))
                    results.append(
                        {
                            "i": idx,
                            "status": "skipped",
                            "skipped": True,
                            "reason": "dependency_not_successful",
                            "build": of_build,
                            "waits_for": missing,
                        }
                    )
                    continue
                build_key = self._stage_build(action)
                if build_key is not None and build_key in failed_builds:
                    self._log_warn(
                        "local_stage_skipped",
                        {"i": idx, "build": build_key, "reason": "earlier_stage_failed"},
                    )
                    results.append(
                        {
                            "i": idx,
                            "status": "ok",
                            "skipped": True,
                            "reason": "earlier_stage_failed",
                            "build": build_key,
                        }
                    )
                    continue
                if self._staged_masked and self._op_name(action) == iceberg_publish.PUBLISH_OP:
                    self._commit_masked()  # a publish reads the files the run put in place
                try:
                    res = self._execute_action(idx, action)
                    results.append({"i": idx, "status": "ok", **res})
                    self._written_files.update(os.path.abspath(p) for p in res.get("written", []))
                except Exception as e:
                    if isinstance(e, LocalPlanError) and e.code == "local_masking_unapplied":
                        raise  # a masked column without its shape: nothing more is written
                    error_count += 1
                    if of_build is not None:
                        unsuccessful.add(of_build)
                    if build_key is not None:
                        failed_builds.add(build_key)
                    # The error text can carry a value the SQL was templated with
                    # (``CAST('{{ env.X }}' AS INTEGER)`` echoes X's value), and the
                    # result is printed by the build runner and appended to
                    # ``runtime/out/local_apply_log.jsonl``: both get it redacted.
                    logged, values = action, self._sql_values
                    written = ""
                    if values and isinstance(action, dict) and isinstance(action.get("sql"), str):
                        written = _with_placeholders(action["sql"], values)
                        logged = {**action, "sql": written}
                    error_text = redact_secret_text(user_error_text(e))
                    error_text = _said_as_written(error_text, values, written)
                    self._log_error(
                        "local_apply_action_error",
                        {"i": idx, "error": error_text, "action": redact_value(logged)},
                    )
                    results.append({"i": idx, "status": "error", "error": error_text})

            # Every masked file of the run passed its check: put them all in place.
            self._commit_masked()

            # A skipped action (a no-op, an op this provider does not run) did not apply:
            # counting it made a 4-action plan report "Actions Applied 5". Each result
            # carries ``skipped``, so the CLI shows the two counts apart.
            skipped_count = sum(1 for r in results if r.get("skipped"))
            summary = ApplyResult(
                provider="local",
                applied=len(norm_actions) - error_count - skipped_count,
                failed=error_count,
                duration_sec=round(time.time() - start_ts, 3),
                timestamp=_now_iso(),
                results=results,
            )

            if out:
                self._write_text_or_stdout(out, summary.to_json() + "\n")

            self._append_jsonl("runtime/out/local_apply_log.jsonl", results)
            self._log_info(
                "local_apply_end", {"applied": summary["applied"], "failed": summary["failed"]}
            )
        finally:
            self._reset_masking()
            if hasattr(self, "_session_db"):
                shutil.rmtree(str(Path(self._session_db).parent), ignore_errors=True)
                del self._session_db

        return summary

    def render(
        self,
        src: Any = None,
        *,
        out: Optional[str] = None,
        fmt: Optional[str] = None,
        plan: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Delegate to apply() so exporter-oriented flows still produce artifacts locally.

        Signature aligned with SDK ``BaseProvider.render(src, *, out, fmt)`` while
        keeping backward-compat ``plan=`` keyword.
        """
        effective_plan = plan if plan is not None else (src if isinstance(src, dict) else None)
        return self.apply(actions=None, plan=effective_plan, out=out, **kwargs)

    # ------------------- Plan → Actions (from contract) ------------------ #

    def _derive_actions_from_contract(
        self, contract: Dict[str, Any], *, strict: bool = True, prevalidated: bool = False
    ) -> List[Dict[str, Any]]:
        """
        Build a single runnable SQL action for local execution:
          - Load SQL from build (v0.7.x canonical only formats).
          - Register consumes[*] files or parameters.inputs as DuckDB views.
          - Write to exposes[0] path if provided, else default under runtime/out/.
        """
        # Import contract utilities for version-agnostic access
        from fluid_build.util.contract import (
            get_primary_build,
            is_externally_run_build,
            is_spark_job_build,
        )

        written = contract
        contract = self._anchored(contract)
        build = get_primary_build(contract)
        if build and is_externally_run_build(build):
            # Flink SQL is not DuckDB's to run, and the demo fallback below
            # must not stand in for the job.
            self._log_info("local_build_runs_outside_forge", {"engine": build.get("engine")})
            return [{"op": "noop", "skipped": True, "reason": "build_runs_outside_forge"}]
        if build and is_spark_job_build(build):
            # Likewise a Spark build: forge's Spark runner runs it (fluid apply's
            # spark.reconcile) and writes its Iceberg output.
            self._log_info("local_build_runs_on_spark_runner", {"build": build.get("id")})
            return [{"op": "noop", "skipped": True, "reason": "build_runs_on_spark_runner"}]
        from .planner import is_multi_stage_build

        if build and is_multi_stage_build(build):
            return self._derive_stage_actions(
                contract, build, prevalidated=prevalidated, identity_contract=written
            )

        sql_text: Optional[str] = None
        inputs_spec: List[Any] = []

        if build:
            # Check for inline SQL in properties.sql (v0.7.x) or properties.model file (legacy, dropped)
            props = build.get("properties") or {}

            # Try inline SQL first (v0.7.x embedded-logic pattern)
            inline_sql = props.get("sql")
            if isinstance(inline_sql, str) and inline_sql.strip():
                sql_text = inline_sql
                self._log_info("local_sql_inline", {"length": len(sql_text)})

                # Get inputs from parameters.inputs (v0.7.x)
                inputs_spec.extend(self._param_inputs_spec(props))
            else:
                # Try model file path (legacy, dropped)
                trans = build.get("transformation") or {}
                trans_props = trans.get("properties") or {}
                model_path = trans_props.get("model")

                if isinstance(model_path, str) and model_path.strip():
                    mp = Path(model_path)
                    if mp.exists():
                        self._log_info("local_model_found", {"path": str(mp)})
                        sql_text = mp.read_text(encoding="utf-8")
                    else:
                        self._log_warn("local_model_missing", {"model": model_path})

        # consumes[] cannot be a fallback source of inputs, and saying so is
        # more useful than pretending otherwise. This block used to read
        # ``c["path"]`` / ``c["location"]["path"]`` / ``c["id"]``; the
        # consumeRef schema is ``additionalProperties: false`` and permits
        # none of them (only productId, exposeId, versionConstraint,
        # qosExpectations, requiredPolicies, purpose, tags, labels,
        # upstreamWorkspace, upstreamDigest), so it could never fire for a
        # contract that validates. A consumeRef carries a LOGICAL address
        # only; turning it into a physical one needs the upstream contract,
        # which is tracked separately as the consumes[]-wiring work.
        unbound = len(contract.get("consumes") or []) if not inputs_spec else 0
        if unbound:
            self._log_warn(
                "local_consumes_not_bound",
                {
                    "count": unbound,
                    "hint": (
                        "consumes[] declares upstream products but carries no "
                        "physical address. Declare the reader explicitly under "
                        "builds[].properties.parameters.inputs to bind it."
                    ),
                },
            )

        # Decide output: the exposes THIS build names in ``outputs``
        # (``build_output_exposes``), each at its declared path and format. It
        # used to be ``exposes[0]`` whichever build ran, so a second build
        # overwrote the first build's file and its own expose was never written.
        # A contract with one expose (or none) keeps it; several exposes and a
        # build that names none is refused (``BuildOutputsError``).
        # A contract that declares ``format: parquet`` at an ``output/*.parquet``
        # path used to get a CSV at the wrong (default) path: the format is read
        # from ``binding.format`` / ``format`` and the path from the binding
        # ``location.path`` or ``path``, as declared.
        from fluid_build.util.contract import build_output_exposes

        exposes = (
            build_output_exposes(contract, build) if build else (contract.get("exposes") or [])[:1]
        )
        output_paths: List[Any] = []
        landed: List[Tuple[Dict[str, Any], str]] = []
        for position, expose in enumerate(exposes):
            spec = self._expose_output_spec(contract, expose, first=position == 0)
            if spec is not None:
                output_paths.append(spec)
                landed.append((expose, spec["path"]))
        if not exposes:
            output_paths = [{"path": "runtime/out/output.csv", "format": "csv"}]

        # No SQL: a build that declares inputs and no SQL passes the first one through;
        # otherwise there is nothing to write. It used to write ``SELECT 1 AS demo_col``
        # (or skip, when the declared output already existed) and report success.
        if not sql_text:
            if inputs_spec:
                tbl = validate_ident(inputs_spec[0].get("table") or "t")
                sql_text = f"SELECT * FROM {tbl}"
            elif not build:
                # No build at all: there is nothing to run, and nothing to write.
                self._log_info("local_no_build", {"contract_id": contract.get("id")})
                return [{"op": "noop", "skipped": True, "reason": "no_build"}]
            elif not strict:
                # Reached from apply()'s fallback for a plan of ops this provider does not
                # run: the planner found nothing for this build (another runner owns it), so
                # it is reported as skipped, not refused. A build the local engine itself is
                # asked to run (the build runner's path) is refused below.
                self._log_info("local_build_without_sql_skipped", {"build": build.get("id")})
                return [{"op": "noop", "skipped": True, "reason": "build_has_no_sql"}]
            else:
                from fluid_build._errors import doc_url

                from .planner import LocalPlanError

                build_id = (build or {}).get("id") or "?"
                raise LocalPlanError(
                    code="build_has_no_sql",
                    what=f"build {build_id!r} has no SQL for the local engine to run",
                    why=(
                        "The local engine runs properties.sql (or a model file, or the "
                        "properties.stages of a multi-stage build); this build has none of them, "
                        "so there is nothing to write, and a placeholder file would stand in "
                        "for the rows."
                    ),
                    fix=(
                        f"Give builds[id={build_id}] a properties.sql (or properties.stages), "
                        "or run the build with the engine that owns it."
                    ),
                    doc=doc_url(),
                    extras={"buildId": str(build_id)},
                )

        # Written here, so an Iceberg table is refused here (not before the decisions above: a
        # build another runner owns lands nothing through this provider).
        self._refuse_iceberg(exposes)
        self._refuse_unchecked_masking(exposes, build or {})
        action = {"op": "sql", "sql": sql_text, "inputs": inputs_spec, "outputs": output_paths}
        return [action, *self._publish_actions(written, build or {}, landed)]

    def _derive_stage_actions(
        self,
        contract: Dict[str, Any],
        build: Dict[str, Any],
        *,
        prevalidated: bool = False,
        identity_contract: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """The actions of a ``pattern: multi-stage`` build: one SQL action per stage
        (and per extra output of a stage), in ``dependsOn`` order, then one publish per
        Iceberg expose.

        They run in the one ``apply`` call, so every stage reads the tables the
        stages before it created by their output names. The action that creates the
        table an expose is named by also writes that expose's file
        (:meth:`_stage_expose_spec`). Refuses before anything runs: a stage the
        local engine cannot run (:func:`~.planner.ordered_stages`), and an expose
        the build names that no stage produces (``local_plan_invalid``).
        """
        from fluid_build.util.contract import build_output_exposes, get_expose_id

        from .planner import validate_stage_build

        # The build runner wraps one build in a mini-contract and has already validated it
        # against the whole contract (``_plan_local_sql``): the "lands nothing" rule needs the
        # other builds, which the mini-contract does not carry.
        stages = validate_stage_build(contract, build, whole_contract=not prevalidated)
        exposes = build_output_exposes(contract, build)
        self._refuse_iceberg(exposes)
        self._refuse_unchecked_masking(exposes, build)
        by_table: Dict[str, List[Dict[str, Any]]] = {}
        for expose in exposes:
            by_table.setdefault(str(get_expose_id(expose)), []).append(expose)

        def specs_for(table: str) -> List[Dict[str, str]]:
            found = (self._stage_expose_spec(contract, e) for e in by_table.get(table, []))
            return [spec for spec in found if spec is not None]

        inputs_spec = self._param_inputs_spec(build.get("properties") or {})
        build_key = str(build.get("id") or "?")
        actions: List[Dict[str, Any]] = []
        for stage in stages:
            first = stage.tables[0]
            actions.append(
                {
                    "op": "sql",
                    "sql": stage.sql,
                    "inputs": list(inputs_spec),
                    "outputs": specs_for(first),
                    "output_table": first,
                    "preview": False,
                    "stage": stage.name,
                    "build": build_key,
                }
            )
            for extra in stage.tables[1:]:  # the other outputs are copies of the first
                actions.append(
                    {
                        "op": "sql",
                        "sql": f"SELECT * FROM {validate_ident(first)}",
                        "inputs": [],
                        "outputs": specs_for(extra),
                        "output_table": extra,
                        "preview": False,
                        "stage": stage.name,
                        "build": build_key,
                    }
                )
        landed = [
            (expose, spec["path"])
            for expose in exposes
            for spec in specs_for(str(get_expose_id(expose)))[:1]
        ]
        written = identity_contract if identity_contract is not None else contract
        return actions + self._publish_actions(written, build, landed)

    @staticmethod
    def _refuse_iceberg(exposes: List[Dict[str, Any]]) -> None:
        """Refuse an Iceberg expose this provider is about to write and cannot publish
        (``iceberg_publish.local_refusals``): a file would stand in for the table."""
        from fluid_build.util.binding_paths import asks_local_provider_for_iceberg

        from .planner import local_iceberg_plan_error

        found = [
            (position, expose)
            for position, expose in enumerate(exposes)
            if asks_local_provider_for_iceberg(expose.get("binding"))
        ]
        refused = iceberg_publish.local_refusals([expose for _, expose in found])
        if refused:
            raise local_iceberg_plan_error([found[index] for index, _problem in refused])

    @staticmethod
    def _refuse_unchecked_masking(exposes: List[Dict[str, Any]], build: Dict[str, Any]) -> None:
        """Refuse a masking rule on an expose this provider is about to write that no check of
        the written file can show (``planner.local_masking``): a rule with a value shape is
        checked as the file is written (:meth:`_write_checked`)."""
        from .planner import local_masking, local_masking_plan_error

        found = [local_masking(expose, build, position) for position, expose in enumerate(exposes)]
        refused = [item for item in found if item is not None and item.is_refused]
        if refused:
            raise local_masking_plan_error(refused)

    @staticmethod
    def _publish_actions(
        contract: Dict[str, Any],
        build: Dict[str, Any],
        landed: List[Tuple[Dict[str, Any], str]],
    ) -> List[Dict[str, Any]]:
        """One publish per Iceberg expose of ``landed``, ``(expose, file written for it)``."""
        from fluid_build.util.binding_paths import asks_local_provider_for_iceberg

        from .planner import publish_action

        return [
            publish_action(expose, path, contract=contract, build=build)
            for expose, path in landed
            if asks_local_provider_for_iceberg(expose.get("binding"))
        ]

    @staticmethod
    def _param_inputs_spec(props: Dict[str, Any]) -> List[Any]:
        """The files ``properties.parameters.inputs`` declares, as ``{path, table}`` specs."""
        inputs_spec: List[Any] = []
        params = props.get("parameters") or {}
        for inp in params.get("inputs") or []:
            if isinstance(inp, dict):
                path = inp.get("path")
                name = inp.get("name") or _guess_table_name_from_path(Path(path)) if path else None
                if path and name:
                    inputs_spec.append({"path": path, "table": name})
        return inputs_spec

    def _stage_expose_spec(
        self, contract: Dict[str, Any], expose: Dict[str, Any]
    ) -> Optional[Dict[str, str]]:
        """Where a stage writes ``expose``: its declared local path and format, else
        ``runtime/out/<exposeId>.csv`` (``.parquet`` for a parquet one). ``None`` for
        one bound to another platform, which another stage delivers
        (:meth:`_expose_output_spec` warns)."""
        spec = self._expose_output_spec(contract, expose, first=False)
        if spec is not None:
            return spec
        binding = expose.get("binding") or {}
        loc = binding.get("location") or expose.get("location") or {}
        if loc.get("path") or str(binding.get("platform") or "").strip().lower() not in {
            "",
            "local",
        }:
            return None  # another platform's: never a local file of that name
        fmt = str(binding.get("format") or expose.get("format") or "").lower()
        ext = "parquet" if fmt in {"parquet", "pq"} else "csv"
        return {"path": f"runtime/out/{expose.get('exposeId')}.{ext}", "format": ext}

    @staticmethod
    def _stage_build(action: Any) -> Optional[str]:
        """The build a stage action belongs to (``build`` beside ``stage``), else ``None``."""
        if not isinstance(action, dict):
            return None
        payload = action.get("payload")
        flat = {**(payload if isinstance(payload, dict) else {}), **action}
        if flat.get("stage") is None or flat.get("build") is None:
            return None
        return str(flat["build"])

    def _expose_output_spec(
        self, contract: Dict[str, Any], expose: Dict[str, Any], *, first: bool
    ) -> Optional[Dict[str, str]]:
        """``{"path", "format"}`` this provider writes ``expose`` to, or ``None``.

        The first expose of a build is always written: at its declared path, or
        under ``runtime/out/`` when it declares none. A further expose the build
        names is written beside it only when it is a local file (a local
        platform and a path); one bound to another platform is delivered by
        another stage, and this provider must not write a local file of that
        name (``further_outputs`` refuses a remote one).
        """
        from fluid_build.util.binding_paths import asks_local_provider_for_iceberg

        binding = expose.get("binding") or {}
        loc = binding.get("location") or expose.get("location") or {}
        out_path = loc.get("path")
        # An Iceberg expose is always written, a further one with no path included:
        # the file is what its publish reads.
        if not out_path and asks_local_provider_for_iceberg(binding):
            return {"path": iceberg_publish.landing_file(expose), "format": "parquet"}
        # Resolve declared output format so parquet contracts write parquet.
        fmt_raw = (binding.get("format") or expose.get("format") or "").lower()
        if out_path:
            platform = str(binding.get("platform") or "").strip().lower()
            if not first and platform not in {"", "local"}:
                self._log_warn(
                    "local_output_not_written",
                    {
                        "expose": expose.get("exposeId"),
                        "platform": platform,
                        "reason": "bound to another platform: delivered by another stage",
                    },
                )
                return None
            # The file name and format come from the one helper the
            # consumes[] reader also uses (``local_provider_landing``), so
            # a downstream build reads this file where, and as what, it was
            # written: a parquet binding whose path lacks the suffix gets
            # ``.parquet``, and any non-parquet format is written as CSV.
            from fluid_build.util.binding_paths import local_provider_landing

            path, fmt = local_provider_landing(str(out_path), fmt_raw)
            return {"path": path, "format": fmt}
        if not first:
            return None
        declared_fmt = "parquet" if fmt_raw in {"parquet", "pq"} else "csv"
        stem = (contract.get("id") or "product").replace(".", "_")
        ext = ".parquet" if declared_fmt == "parquet" else ".csv"
        return {"path": f"runtime/out/{stem}{ext}", "format": declared_fmt}

    def _infra_as_noop(self, action: Dict[str, Any]) -> Dict[str, Any]:
        """Turn infra-only action (e.g., ensure_dataset) into a harmless NOOP report entry."""
        op = self._op_name(action)
        return {"op": "noop", "original_op": op, "skipped": True}

    # ------------------------- Action execution ------------------------- #

    def _op_name(self, action: Dict[str, Any]) -> str:
        return (action.get("op") or action.get("type") or "").lower().strip()

    def _execute_action(self, idx: int, action: Dict[str, Any]) -> Dict[str, Any]:
        # Flatten payload into the action so executors can use top-level keys.
        # The planner wraps params in action["payload"], but executors expect
        # keys like "sql", "dst", "path" at the top level.
        flat = dict(action)
        payload = flat.pop("payload", None)
        if isinstance(payload, dict):
            for k, v in payload.items():
                flat.setdefault(k, v)
        op = self._op_name(flat)

        if op in {"sql", "query", "execute_sql"}:
            return self._run_sql_action(idx, flat)
        if op in {"load_data"}:
            return self._run_load_data_action(idx, flat)
        if op in {"copy", "materialize"}:
            return self._run_copy_action(idx, flat)
        if op == iceberg_publish.PUBLISH_OP:
            return self._run_publish_action(idx, flat)
        if op == "noop":
            self._log_info(
                "local_noop", {"i": idx, "original_op": flat.get("original_op", "<unknown>")}
            )
            return {"op": "noop", "skipped": True, "original_op": flat.get("original_op")}

        # Unknown op => treat as NOOP; don't fail the run.
        self._log_warn("local_unknown_action", {"i": idx, "op": op or "<missing>"})
        return {"op": op or "<missing>", "skipped": True}

    def _refuse_existing_files(self, actions: List[Dict[str, Any]]) -> None:
        """Refuse a ``create-only`` run that would overwrite a file, before any action runs.

        All of them are asked first, so a run with one new and one existing target writes
        neither. A link counts as there, also when what it names is gone.

        Raises:
            LocalPlanError: ``local_target_exists``; nothing was written.
        """
        existing: List[Tuple[str, str]] = []
        for action in actions:
            payload = action.get("payload") if isinstance(action, dict) else None
            if not isinstance(payload, dict) or not payload.get("create_only"):
                continue
            path = payload.get("path")
            if self._op_name(action) != "materialize" or not path or payload.get("landed_by"):
                continue
            # Confined as the write is, so a path outside is refused, not looked up.
            self._allowlist([], outputs=[path])
            if os.path.lexists(str(path)):
                existing.append(
                    (str(payload.get("expose_id") or action.get("resource_id")), str(path))
                )
        if not existing:
            return
        from fluid_build._errors import doc_url

        from .planner import LocalPlanError

        named = ", ".join(f"{path} (expose {expose!r})" for expose, path in existing)
        raise LocalPlanError(
            code="local_target_exists",
            what=f"already there: {named}; nothing was written",
            why="The apply mode is create-only, which never writes over a target that exists.",
            fix=(
                "Apply with --mode amend to write the files again, or move the existing ones "
                "away first."
            ),
            doc=doc_url(),
            extras={"exposeIds": [expose for expose, _path in existing]},
        )

    # --------------------------- Iceberg publish ------------------------ #

    def _preflight_publishes(self, actions: List[Dict[str, Any]]) -> None:
        """Ask the catalogue of every publish whether it would run, before any action does.

        Raises:
            LocalPlanError: ``local_iceberg_unsupported``; nothing was written.
        """
        publishes = [
            {**(a.get("payload") or {}), **a}
            for a in actions
            if isinstance(a, dict) and self._op_name(a) == iceberg_publish.PUBLISH_OP
        ]
        if not publishes:
            return
        iceberg_publish.announce_interim_path()
        writer = iceberg_publish.iceberg_writer()
        for action in publishes:
            target = iceberg_publish.PublishTarget.from_fields(action["target"])
            try:
                # Before connecting: a variable must not reach a host it is not paired with.
                problem = iceberg_publish.pairing_problem(target, action.get("variables") or {})
                if problem is not None:
                    raise iceberg_publish.IcebergPublishError(*problem)
                writer.preflight(target, create_only=bool(action.get("create_only")))
            except iceberg_publish.IcebergPublishError as exc:
                from fluid_build._errors import doc_url

                from .planner import LocalPlanError

                raise LocalPlanError(
                    code="local_iceberg_unsupported",
                    what=(
                        f"expose {target.expose_id!r}: Iceberg table {target.fq_table} cannot "
                        "be published; nothing was written"
                    ),
                    why=exc.why,
                    fix=exc.fix,
                    doc=doc_url(),
                    extras={"exposeIds": [target.expose_id]},
                ) from None

    def preflight_landed(self, actions: List[Dict[str, Any]]) -> None:
        """Ask the catalogue of each publish of ``actions`` whether it would run, before the
        build runner that lands their files does (:meth:`_preflight_publishes`)."""
        self._preflight_publishes(actions)

    def publish_landed(
        self, actions: List[Dict[str, Any]], landed: Iterable[str]
    ) -> List[Dict[str, Any]]:
        """Run the ``iceberg_publish`` actions of the files a build runner landed.

        The publish of :meth:`apply`, for a file the provider did not write itself: ``landed``
        are the files the caller has shown this run wrote, and a publish reads no other
        (:meth:`_run_publish_action`). A failed publish is recorded and raised.
        """
        self._written_files = {os.path.abspath(path) for path in landed}
        return [self._execute_action(idx, action) for idx, action in enumerate(actions)]

    def _run_publish_action(self, idx: int, action: Dict[str, Any]) -> Dict[str, Any]:
        """Replace the rows of one Iceberg table with the file this run wrote for it.

        A file this run did not write is not published, whatever an earlier run left
        there: the action that should have written it failed.
        """
        source = str(action["source"])
        target = iceberg_publish.PublishTarget.from_fields(action["target"])
        if os.path.abspath(source) not in getattr(self, "_written_files", set()):
            self._log_warn("local_iceberg_publish_skipped", {"i": idx, "source": source})
            return {
                "op": iceberg_publish.PUBLISH_OP,
                "table": target.fq_table,
                "skipped": True,
                "reason": "source_not_written",
            }

        from fluid_build.build_runners._acquisition_common import utc_now_iso

        started_at = utc_now_iso()
        identity = {**(action.get("identity") or {}), **iceberg_publish.run_id_identity()}
        record = functools.partial(
            iceberg_publish.write_run_record,
            self.anchor_dir or Path.cwd(),
            action.get("product_id"),
            action.get("build_id"),
            target,
            started_at=started_at,
            source=source,
            landed_by=action.get("landed_by"),
        )
        try:
            result = iceberg_publish.iceberg_writer().publish(
                target, source, identity=identity, create_only=bool(action.get("create_only"))
            )
        except Exception as exc:
            record(error=redact_secret_text(user_error_text(exc)))
            raise
        record(result=result)
        rows = f"{result.rows} row" + ("" if result.rows == 1 else "s")
        wrote = f"snapshot {result.snapshot_id}" if result.operation else "no snapshot written"
        cprint(
            f"Published Iceberg table {result.table} (warehouse {target.warehouse}): "
            f"{rows}, {wrote}.",
            markup=False,
        )
        return {
            "op": iceberg_publish.PUBLISH_OP,
            "table": result.table,
            "snapshot_id": result.snapshot_id,
            "rows": result.rows,
            "operation": result.operation,
        }

    # ----------------------- Load Data Action (NEW) --------------------- #

    def _run_load_data_action(self, idx: int, action: Dict[str, Any]) -> Dict[str, Any]:
        """
        Load data from file into DuckDB table with retry logic.

        Supports: CSV, TSV, Parquet, JSON, JSONL
        Handles: Globs, schemas, custom options, retries on transient errors
        """
        path = action.get("path")
        table_name = action.get("table_name") or action.get("resource_id")
        fmt = action.get("format", "csv")
        options = action.get("options", {})

        if not path:
            raise ValueError(f"load_data action {idx} missing path")
        if not table_name:
            raise ValueError(f"load_data action {idx} missing table_name")

        path_obj = Path(path)

        # Check if file exists (unless glob pattern)
        if not _has_glob(path_obj) and not path_obj.exists():
            raise FileNotFoundError(f"Input file not found: {path}")

        con = self._connect([path])

        # Closed on every path: every action of the run shares one session
        # database, and a connection left open (an exception's traceback keeps
        # it alive) holds that file's locked instance, which refuses the next
        # action's sandboxed connection.
        try:
            # Use retry logic for table registration (can fail with I/O errors)
            def _register_with_retry():
                self._register_one(con, table_name, path_obj, fmt, options)

            with_retry(_register_with_retry, logger=self.logger, max_attempts=3)

            # Get row count for reporting
            rowcount = one_row(con.execute(f"SELECT COUNT(*) FROM {validate_ident(table_name)}"))[0]

            self._log_info(
                "local_load_data_complete",
                {
                    "i": idx,
                    "table": table_name,
                    "path": str(path),
                    "rows": rowcount,
                    "persistent": self.persist,
                },
            )

            return {
                "op": "load_data",
                "table": table_name,
                "path": str(path),
                "rows": rowcount,
                "format": fmt,
            }

        except Exception as e:
            self._log_error(
                "local_load_data_error",
                {
                    "i": idx,
                    "error": redact_secret_text(user_error_text(e)),
                    "path": str(path),
                    "table": table_name,
                },
            )
            raise
        finally:
            con.close()

    # ------------- builds[].dependencies and {{ env.NAME }} ------------- #

    @staticmethod
    def _waits(action: Any) -> Tuple[Optional[str], List[str]]:
        """The build ``action`` is of, and the builds that have to succeed before it. The planner
        writes both where a build of the contract waits for another."""
        payload = action.get("payload") if isinstance(action, dict) else None
        payload = payload if isinstance(payload, dict) else {}
        return payload.get("of_build"), payload.get("waits_for") or []

    def _say_passed_over(self, actions: List[Any], contract: Any) -> None:
        """One warning about the ``builds[].dependencies`` entries that cannot hold, where the
        planner's SQL is about to run."""
        builds = contract.get("builds") if isinstance(contract, dict) else None
        planned = any(self._op_name(a) == "execute_sql" for a in actions if isinstance(a, dict))
        if not planned or not isinstance(builds, list):
            return
        from fluid_build.util.build_dependencies import build_graph

        warning = build_graph(builds).warning
        if warning:
            cprint(f"⚠️  {warning}", markup=False)

    # ----------------------- SQL (DuckDB) execution --------------------- #

    def _run_sql_action(self, idx: int, action: Dict[str, Any]) -> Dict[str, Any]:
        """Execute SQL with retry logic, persistent DB, and enhanced logging."""
        start_time = time.time()

        sql = action.get("sql") or action.get("query")
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("SQL action missing 'sql'/'query' string")

        _mkdir("runtime/out")

        # A planned action keeps ``{{ env.NAME }}`` as written, in the plan and in the logs
        # of this run; only the statement DuckDB gets has the value. The build runner's
        # actions arrive filled in.
        # What a later statement reads can hold the value of an earlier one.
        self._sql_values = {**getattr(self, "_sql_values", {}), **_env_values(action)}
        self._shown_sql = shown_sql = _with_placeholders(sql, self._sql_values)
        if self._op_name(action) == "execute_sql" and "{{" in sql:
            from fluid_build.build_runners.base import _resolve_for_sql

            sql = _resolve_for_sql(sql)

        inputs = action.get("inputs") or action.get("tables") or []
        outputs = action.get("outputs") or action.get("out") or []
        if isinstance(outputs, (str, Path)):
            outputs = [outputs]
        # Threads set at connect: the sandbox locks the configuration, so a
        # ``PRAGMA threads`` afterwards is refused.
        con = self._connect(inputs, outputs, config={"threads": 4})
        # Closed on every path, a failure included (see _run_load_data_action):
        # otherwise one failing SQL action fails every later action of the run.
        try:
            return self._run_sql_on(
                con, idx, action, sql, inputs, outputs, start_time, shown_sql=shown_sql
            )
        finally:
            con.close()

    def _retried(self, run: Any, max_attempts: int = 3) -> Any:
        """``with_retry`` of a step of the run: what DuckDB says of it quotes ``{{ env.NAME }}``
        and not the value."""
        written = getattr(self, "_shown_sql", "")
        run = _quoting_placeholders(run, getattr(self, "_sql_values", {}), written)
        return with_retry(run, logger=self.logger, max_attempts=max_attempts)

    def _run_sql_on(
        self,
        con: Any,
        idx: int,
        action: Dict[str, Any],
        sql: str,
        inputs: List[Any],
        outputs: List[Any],
        start_time: float,
        *,
        shown_sql: Optional[str] = None,
    ) -> Dict[str, Any]:
        """The body of :meth:`_run_sql_action`, on a connection it closes."""
        reg_info = self._register_inputs(con, inputs)

        # Log with redacted SQL (in case it contains sensitive data)
        redacted_sql = redact_sql(shown_sql or sql)
        self._log_info(
            "local_sql_begin",
            {
                "i": idx,
                "sql_len": len(sql),
                "sql_preview": redacted_sql[:200],
                "persistent": self.persist,
            },
        )

        try:
            # Execute SQL with retry logic (handles transient DuckDB errors). SQL of
            # several statements runs once: a retry repeated the INSERT ahead of the
            # statement that failed, and the doubled rows were reported as a success.
            def _execute_sql():
                return query_relation(con, sql)

            attempts = 3 if is_one_statement(con, sql) else 1
            rel = self._retried(_execute_sql, max_attempts=attempts)

        except Exception as e:
            self._log_error(
                "local_sql_error",
                {
                    "i": idx,
                    "error": redact_secret_text(user_error_text(e)),
                    "sql_preview": redacted_sql[:500],
                    "duration_ms": duration_ms(start_time),
                },
            )
            if not is_sandbox_refusal(e):
                raise
            # A path outside the sandbox: say what the SQL may read instead.
            # Raised from a helper, so this frame keeps no reference to the new
            # error (an error -> traceback -> frame -> error cycle would keep
            # the connection alive until the cyclic GC runs).
            raise self._sandbox_refusal(e) from e
        if rel is None:
            # The same on DuckDB 1.5 and 2.x (see query_relation); 1.5 used to
            # fail below on ``None.write_csv``.
            raise ValueError(NO_ROWS_TO_WRITE)

        # If an output_table is specified, persist the result as a DuckDB table
        # so downstream materialize/copy steps can reference it.
        # A failure is an error: it was a warning, and the expose that reads this
        # table was then written as a placeholder.
        output_table = action.get("output_table") or action.get("table_name")
        if output_table:
            rel = self._create_output_table(con, rel, output_table)

        written: List[str] = []
        if outputs:
            for out_spec in outputs:
                written.append(self._write_output(con, rel, out_spec))
        elif output_table and output_table in getattr(self, "_deferred_previews", ()):
            # The rows of this table are written to a masked expose, and its preview shows
            # the file that passed the check, not a second run of the SQL: it is written
            # when that file is (:meth:`_write_checked`).
            self._pending_previews.append((idx, str(output_table)))
        elif action.get("preview", True):  # a stage's intermediate table asks for none
            p = Path(f"runtime/out/preview_{idx}.csv")

            def _write_preview():
                rel.limit(50).write_csv(str(p))

            self._retried(_write_preview)
            written.append(str(p))

        rowcount = None
        try:
            rowcount = one_row(rel.aggregate("count(*)"))[0]
        except Exception:
            pass

        self._log_info(
            "local_sql_end",
            {
                "i": idx,
                "written": written,
                "rows": rowcount,
                "duration_ms": duration_ms(start_time),
            },
        )
        return {"op": "sql", "written": written, "rows": rowcount, "inputs": reg_info}

    def _create_output_table(self, con: Any, rel: Any, output_table: Any) -> Any:
        """Store the rows of *rel* as *output_table*; return the relation that reads it.

        Built from the relation, never from the author's SQL text: SQL of several
        statements, or with a comment after its last ``;``, does not fit in a subquery.
        The rows of a ``SELECT`` are read here, so this has its own retry. It repeats only
        that read, not the statements before it. What is written and counted afterwards
        reads the table, so the SQL runs once.

        A temp table or view the SQL left under the same name is dropped once the table
        holds the rows. It would hide the table from every later read, and its own rows
        would be written instead.
        """
        table = validate_ident(output_table)

        def _build():
            with relation_view(con, rel, "__fluid_output_table") as view:
                con.execute(f"CREATE OR REPLACE TABLE {table} AS SELECT * FROM {view}")

        self._retried(_build)
        hidden_by = con.execute(
            "SELECT table_type FROM information_schema.tables "
            "WHERE table_catalog = 'temp' AND lower(table_name) = lower(?)",
            [table],
        ).fetchall()
        for (kind,) in hidden_by:
            con.execute(f"DROP {'VIEW' if kind == 'VIEW' else 'TABLE'} temp.main.{table}")
        return con.table(table)

    def _sandbox_refusal(self, refused: BaseException) -> PermissionError:
        """``refused`` as a PermissionError that names what the SQL may read instead."""
        return PermissionError(sandbox_refusal_message(self._last_allow, refused))

    def _register_inputs(self, con: Any, inputs: Iterable[Any]) -> List[Dict[str, Any]]:
        info: List[Dict[str, Any]] = []
        for item in inputs or []:
            if isinstance(item, (str, Path)):
                path = Path(str(item))
                table = _guess_table_name_from_path(path)
                fmt = _ext(path)
                self._register_one(con, table, path, fmt, options=None)
                info.append({"table": table, "path": str(path), "format": fmt or "auto"})
            elif isinstance(item, dict):
                info.append(self._register_mapping_input(con, item))
            else:
                raise TypeError(f"Unsupported input spec: {item!r}")
        return info

    def _register_mapping_input(self, con: Any, item: Dict[str, Any]) -> Dict[str, Any]:
        """Register one ``{path, table?, format?, options?, quoted?}`` input spec."""
        raw = lower_scheme(str(item.get("path", "")))
        # An ``s3://`` URI stays a string: ``Path`` folds ``s3://`` into
        # ``s3:/``, which DuckDB cannot read. Only S3, whose access
        # ``_attach_object_stores`` sets up: any other scheme (``http://``,
        # ``gs://``) still takes the local-file path and its existence check,
        # rather than a fetch from a URL a contract names.
        path: Union[str, Path] = raw if _is_s3_uri(raw) else Path(raw)
        table = str(item.get("table") or _guess_table_name_from_path(Path(raw)))
        fmt = str(item.get("format") or _ext(Path(raw)) or "csv").lower()
        options = item.get("options") or {}
        listed = item.get("files")
        self._register_one(
            con,
            table,
            path,
            fmt,
            options,
            quote_identifier=bool(item.get("quoted")),
            files=[str(name) for name in listed] if listed else None,
        )
        entry: Dict[str, Any] = {
            "table": table,
            "path": str(path),
            "format": fmt,
            "options": options,
        }
        # A consumes[]-resolved input says which upstream it is, so the apply
        # log records the lineage that ran, not just a path.
        if item.get("productId"):
            entry.update(productId=item["productId"], exposeId=item.get("exposeId"), uri=str(path))
        return entry

    def _register_one(
        self,
        con: Any,
        table: str,
        path: Union[str, Path],
        fmt: str,
        options: Optional[Dict[str, Any]],
        *,
        quote_identifier: bool = False,
        files: Optional[Sequence[str]] = None,
    ) -> None:
        # Existence is checked for a local file only. An object-store URI is
        # checked by DuckDB when the view is created, which fails on a glob
        # that matches nothing, so an empty upstream prefix still fails here.
        if isinstance(path, Path) and not _has_glob(path) and not path.exists():
            raise FileNotFoundError(f"Input file not found: {path}")

        # The statement itself lives in ``providers/_duckdb_read`` because the
        # sql engine writes the same one into its generated script. One copy:
        # otherwise ``fluid apply`` and the emitted script drift, which is the
        # split that left six shipped examples generating SQL that will not run.
        con.execute(
            build_register_view_sql(
                table,
                path,
                fmt,
                options,
                quote_identifier=quote_identifier,
                files=files,
                con=con,
            )
        )

    def _attach_object_stores(self, con: Any, specs: Iterable[Any]) -> None:
        """Load httpfs and authenticate each bucket an input or output names.

        Reuses the duckdb acquisition runner's own helper, so a build reads an
        upstream's objects, and lands its own, with the same extensions and the
        same S3 secret (keys resolved from the ambient AWS chain) that runner writes them with. One
        secret per bucket, scoped to it, carrying that spec's ``region``.
        """
        buckets = _s3_bucket_regions(specs)
        if not buckets:
            return
        from fluid_build.build_runners.duckdb.runner import attach_object_store

        for n, (bucket, region) in enumerate(sorted(buckets.items())):
            attach_object_store(
                con,
                f"s3://{bucket}/",
                region=region,
                scope=f"s3://{bucket}",
                name=f"__fluid_s3_{n}",
            )

    def _write_output(self, con: Any, rel: Any, out_spec: Any) -> str:
        """Write the result to one output spec, with retry; return where it went.

        An ``s3://`` spec is ``COPY``-ed to that object (``_copy_relation_to_uri``);
        anything else is a local file, as it always was.
        """
        remote = self._remote_output(out_spec)
        if remote is not None:
            uri, remote_fmt = remote

            def _copy_with_retry():
                self._copy_relation_to_uri(con, rel, uri, remote_fmt)

            self._retried(_copy_with_retry)
            return uri
        p, fmt = self._normalize_output(out_spec)
        masked = self._masked_expose_for(p)
        if masked is not None:
            self._write_checked(con, rel, p, fmt, masked)
            return str(p)

        # Retry write operations (can fail with I/O errors)
        def _write_with_retry():
            self._write_relation(rel, p, fmt)

        self._retried(_write_with_retry)
        return str(p)

    @staticmethod
    def _remote_output(out_spec: Any) -> Optional[Tuple[str, str]]:
        """``(uri, format)`` for an ``s3://`` output spec, else ``None``."""
        raw = out_spec.get("path") if isinstance(out_spec, dict) else out_spec
        if not isinstance(raw, str) or not _is_s3_uri(raw):
            return None
        raw = lower_scheme(raw)
        fmt = str((out_spec.get("format") if isinstance(out_spec, dict) else "") or "parquet")
        return raw, fmt.lower()

    def _copy_relation_to_uri(self, con: Any, rel: Any, uri: str, fmt: str) -> None:
        """``COPY`` the result to an object-store URI, as the duckdb runner lands one.

        The statement is the runner's own (``_build_copy_destination``), so an
        embedded-SQL build writes the same bytes, format options included, as
        an acquisition build landing the same binding.
        """
        from fluid_build.build_runners.duckdb.runner import _build_copy_destination

        # ``replace`` on the first ``{select}``, not ``str.format``: the quoted
        # URI follows it in the template and may itself hold braces.
        template = _build_copy_destination(uri, fmt)
        with relation_view(con, rel, "__fluid_embedded_result") as view:
            con.execute(template.replace("{select}", f"SELECT * FROM {view}", 1))

    # ------------------ COPY / materialize (helper) --------------------- #

    def _run_copy_action(self, idx: int, action: Dict[str, Any]) -> Dict[str, Any]:
        src = action.get("src") or action.get("source_table")
        dst = action.get("dst") or action.get("out") or action.get("path")
        if not dst:
            raise ValueError("copy/materialize action requires 'dst', 'out', or 'path'")

        # Confined as every declared location is, before anything is read or made: the
        # destination, and a source file, must resolve inside the folders this run may use
        # (``_mkdir`` below creates the folders of a destination).
        file_src = None if action.get("source_table") else action.get("src")
        self._allowlist([file_src] if file_src else [], outputs=[dst])

        landed_by = action.get("landed_by")
        if landed_by and not src:
            # A build runner lands this expose (``--mode amend-and-build``): there is
            # nothing for this action to write, and it says so. Decided before a folder is
            # made: one for an ``s3://`` location was left behind as ``./s3:/bucket``.
            self._log_info("local_materialize_landed_by_build", {"i": idx, "dst": str(dst)})
            return {
                "op": "noop",
                "dst": str(dst),
                "skipped": True,
                "reason": "landed_by_build",
                "landed_by": list(landed_by),
            }

        if not src:
            from .planner import shown_location

            raise ValueError(
                f"materialize {shown_location(dst)}: no source table and no build lands it, so there is nothing to "
                "write (a placeholder file is never written)"
            )

        dst = Path(str(dst))
        _mkdir(dst.parent)

        source_table = action.get("source_table")
        fmt = (action.get("format") or _ext(dst) or "csv").lower()
        if source_table:
            return self._materialize_source_table(idx, dst, fmt, source_table)

        return self._copy_source_file(idx, Path(str(src)), dst, fmt)

    def _materialize_source_table(
        self, idx: int, dst: Path, fmt: str, source_table: Any
    ) -> Dict[str, Any]:
        """Write the input table *source_table* to *dst*, checked first when the expose is masked."""
        # A failure here is an error. It used to be logged as
        # ``local_materialize_fallback`` and answered with a placeholder file.
        con = self._connect(outputs=[dst])
        try:
            rel = con.sql(f"SELECT * FROM {validate_ident(source_table)}")
            masked = self._masked_expose_for(dst)
            if masked is not None:
                previews = self._write_checked(
                    con, rel, dst, fmt, masked, source_table=str(source_table)
                )
            else:
                previews = []
                self._write_relation(rel, dst, fmt)
            rowcount = one_row(rel.count("*"))[0] if hasattr(rel, "count") else -1
            del rel
        finally:
            # Closed on every path (see _run_load_data_action).
            con.close()
        self._log_info(
            "local_materialize_done",
            {"i": idx, "dst": str(dst), "source": source_table, "rows": rowcount},
        )
        return {
            "op": "materialize",
            "dst": str(dst),
            "source_table": source_table,
            "format": fmt,
            "written": [str(dst), *previews],
        }

    def _copy_source_file(self, idx: int, src: Path, dst: Path, fmt: str) -> Dict[str, Any]:
        """Copy the file *src* to *dst*, checked first when the expose is masked."""
        if not src.exists():
            raise FileNotFoundError(f"copy src not found: {src}")
        masked = self._masked_expose_for(dst)
        if masked is not None:
            con = self._connect(outputs=[dst])
            try:
                self._write_checked(con, src, dst, fmt, masked)
            finally:
                con.close()
        else:
            from fluid_build.util.own_files import write_bytes

            write_bytes(dst, src.read_bytes())
        self._log_info("local_copy_done", {"i": idx, "dst": str(dst)})
        return {"op": "copy", "dst": str(dst)}

    # -------------------------- Output writing -------------------------- #

    def _normalize_output(self, out_spec: Union[str, Path, Dict[str, Any]]) -> Tuple[Path, str]:
        if isinstance(out_spec, (str, Path)):
            p = Path(str(out_spec))
            e = _ext(p)
            fmt = "csv" if e in {"", "csv"} else ("parquet" if e in {"parquet", "pq"} else "csv")
            return p, fmt
        if isinstance(out_spec, dict):
            p = Path(str(out_spec.get("path")))
            fmt = (out_spec.get("format") or _ext(p) or "csv").lower()
            if fmt not in {"csv", "parquet"}:
                fmt = "csv"
            return p, fmt
        raise TypeError(f"Unsupported output spec: {out_spec!r}")

    # ----------------- masked exposes: check, then put in place ----------------- #

    @staticmethod
    def _masking_contract(plan: Any, kwargs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The contract whose masking rules the run checks: the plan's own, the plan itself when
        it is the contract (no ``actions``), else the one the caller passed."""
        found = plan.get("contract") if isinstance(plan, dict) else None
        if found is None and isinstance(plan, dict) and "actions" not in plan:
            found = plan  # the plan is the contract (derived above)
        return read_extensions(found if found is not None else kwargs.get("contract"))

    def _reset_masking(self) -> None:
        """Forget what a run staged: discard the files not put in place, drop the marks."""
        self._discard_staged_masked()
        self._masked_paths = {}
        self._deferred_previews = set()
        self._pending_previews = []

    def _prepare_masking(
        self, actions: List[Dict[str, Any]], contract: Optional[Dict[str, Any]]
    ) -> None:
        """Before anything is written: find every write of a masked local expose, refuse a
        masking rule no check can show, and note the files whose values are checked before
        they are put in place.

        A write is found by the action that makes it, not by a path derived from the binding:

        * a ``copy`` or ``materialize`` action is linked to its expose by the masking it
          carries (``payload.masking``, set by the planner), else by its ``resource_id`` in
          ``contract``, else by its ``dst`` being an expose's path; the file checked is its
          real ``dst``, whatever the binding says the path or format should be;
        * a ``sql`` action's ``outputs`` are linked by path (the paths the contract's exposes
          are written to: declared, and with the landing suffix the derived actions use).

        The decision on each is :func:`planner.local_masking`'s. ``self._masked_paths`` maps
        the real path of each such file to its expose; ``self._deferred_previews`` holds the
        tables whose preview waits for the check of the file they are written to.
        """
        self._masked_paths: Dict[str, Dict[str, Any]] = {}
        self._deferred_previews: set = set()
        self._pending_previews: List[Tuple[int, str]] = []
        self._staged_masked: List[_StagedMasked] = []
        from .planner import local_masking, local_masking_plan_error

        by_id, by_path = self._masked_exposes(contract)
        refused: List[Any] = []
        for action in actions:
            flat = dict(action) if isinstance(action, dict) else {}
            payload = flat.pop("payload", None)
            if isinstance(payload, dict):
                for key, value in payload.items():
                    flat.setdefault(key, value)
            op = self._op_name(flat)
            for dst, expose in self._writes_of(flat, op, by_id, by_path, refused):
                item = local_masking(expose, None) if expose is not None else None
                if item is None:
                    continue
                if item.is_refused:
                    refused.append(item)
                    continue
                key = self._real(dst)
                if key is not None:
                    self._masked_paths[key] = item.expose
                if op in {"copy", "materialize"} and flat.get("source_table"):
                    self._deferred_previews.add(str(flat["source_table"]))
        if refused:
            raise local_masking_plan_error(list({id(i.expose): i for i in refused}.values()))

    def _masked_exposes(
        self, contract: Optional[Dict[str, Any]]
    ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
        """``(by_id, by_path)``: the contract's exposes that declare masking, by ``exposeId`` and
        by the real path each is written to (declared, and with the landing suffix)."""
        from fluid_build.util.contract import get_expose_id

        from .planner import local_masking

        by_id: Dict[str, Dict[str, Any]] = {}
        by_path: Dict[str, Dict[str, Any]] = {}
        if not isinstance(contract, dict):
            return by_id, by_path
        anchored = self._anchored(contract)
        raw_exposes = contract.get("exposes") or []
        for position, expose in enumerate(anchored.get("exposes") or []):
            if not isinstance(expose, dict) or local_masking(expose, None) is None:
                continue
            by_id.setdefault(str(get_expose_id(expose)), expose)
            variants = [expose]
            if position < len(raw_exposes) and isinstance(raw_exposes[position], dict):
                variants.append(raw_exposes[position])
            for variant in variants:
                spec = self._expose_output_spec(anchored, variant, first=True)
                for raw in (
                    spec["path"] if spec is not None else None,
                    self._declared_path(expose),
                ):
                    key = self._real(raw) if raw is not None else None
                    if key is not None:
                        by_path[key] = expose
        return by_id, by_path

    def _writes_of(
        self,
        flat: Dict[str, Any],
        op: str,
        by_id: Dict[str, Dict[str, Any]],
        by_path: Dict[str, Dict[str, Any]],
        refused: List[Any],
    ) -> List[Tuple[Any, Optional[Dict[str, Any]]]]:
        """``(path, expose)`` for each file the action writes. An action that disagrees with the
        contract's expose is appended to *refused* and writes nothing here."""
        from .planner import LocalMasking

        writes: List[Tuple[Any, Optional[Dict[str, Any]]]] = []
        if op in {"copy", "materialize"}:
            dst = flat.get("dst") or flat.get("out") or flat.get("path")
            if dst and (flat.get("source_table") or flat.get("src")):
                expose = self._expose_of_write(flat, dst, by_id, by_path)
                if isinstance(expose, LocalMasking):
                    refused.append(expose)  # the action disagrees with the contract
                else:
                    writes.append((dst, expose))
        elif op in {"sql", "query", "execute_sql"}:
            for out_spec in flat.get("outputs") or flat.get("out") or []:
                raw = out_spec.get("path") if isinstance(out_spec, dict) else out_spec
                if isinstance(raw, (str, Path)) and not _is_s3_uri(str(raw)):
                    key = self._real(raw)
                    writes.append((raw, by_path.get(key) if key is not None else None))
        return writes

    def _expose_of_write(
        self,
        flat: Dict[str, Any],
        dst: Any,
        by_id: Dict[str, Dict[str, Any]],
        by_path: Dict[str, Dict[str, Any]],
    ) -> Any:
        """The expose a ``copy`` or ``materialize`` action writes, for its masking, or ``None``.

        When a contract is given, the write is linked to the contract's expose and its rules
        are the ones used. The rules an action carries are used only when no contract expose
        is found, and an action whose rules differ from the contract's is refused (returned
        as a :class:`LocalMasking` with a ``problem``).
        """
        found = by_id.get(str(flat.get("expose_id") or flat.get("resource_id")))
        if found is None:
            key = self._real(dst)
            found = by_path.get(key) if key is not None else None
        declared = flat.get("masking")
        carried = isinstance(declared, list) and bool(declared)
        if found is not None:
            if carried:
                from .planner import LocalMasking, _declared_masking

                if json.dumps(declared, sort_keys=True, default=str) != json.dumps(
                    _declared_masking(found), sort_keys=True, default=str
                ):
                    return LocalMasking(
                        -1,
                        found,
                        {},
                        problem=(
                            "the masking rules on the action differ from the policy.privacy."
                            "masking of the expose in the contract"
                        ),
                    )
            return found
        if carried:
            return {
                "exposeId": str(
                    flat.get("expose_id") or flat.get("resource_id") or Path(str(dst)).stem
                ),
                "binding": {"platform": "local"},
                "policy": {"privacy": {"masking": copy.deepcopy(declared)}},
            }
        return None

    @staticmethod
    def _declared_path(expose: Dict[str, Any]) -> Optional[str]:
        """The path an expose declares, as the planner's materialize writes it."""
        binding = expose.get("binding") or {}
        location = binding.get("location") or expose.get("location") or {}
        path = location.get("path") if isinstance(location, dict) else None
        return str(path) if path and not _is_s3_uri(str(path)) else None

    @staticmethod
    def _real(path: Any) -> Optional[str]:
        """The real path, or ``None`` for a text the file system cannot read as a path (a NUL
        character, a name too long); the path refusal of the write decides such a path."""
        try:
            return os.path.realpath(os.path.abspath(str(path)))
        except (ValueError, OSError):
            return None

    def _masked_expose_for(self, path: Any) -> Optional[Dict[str, Any]]:
        """The expose whose masked columns are checked for the file written at ``path``."""
        masked = getattr(self, "_masked_paths", None)
        key = self._real(path) if masked else None
        return masked.get(key) if key is not None else None

    def _write_checked(
        self,
        con: Any,
        source: Any,
        dst: Path,
        fmt: str,
        expose: Dict[str, Any],
        *,
        source_table: Optional[str] = None,
    ) -> List[str]:
        """Write ``source`` to ``dst``'s ``tmp_`` sibling, check the masked columns of that file,
        and hold it to be put in place with the run's other masked files
        (:meth:`_commit_masked`).

        ``source`` is a relation, written in ``fmt``, or a ``Path`` to a file, copied as it is.
        The sibling is the one path the sandbox grants beside the output (``copy_tmp_path``),
        so the connection reads back what it wrote and nothing more is opened. On a refusal
        the sibling is deleted and ``dst`` is as it was. The previews of the table the rows
        came from are taken from the checked file when it is put in place. Returns their paths.
        """
        tmp = Path(copy_tmp_path(dst))
        kind = "parquet" if fmt == "parquet" else "csv"
        _mkdir(dst.parent)
        try:
            # A sibling left by an earlier run would make DuckDB write a second one, which
            # the sandbox does not grant.
            tmp.unlink(missing_ok=True)
            inherited = self._take_staged(dst)
            if isinstance(source, Path):
                tmp.write_bytes(source.read_bytes())
            else:
                self._write_relation(source, tmp, fmt)
            masking_check.refuse_unshaped(con, tmp, kind, expose)
            return self._stage(tmp, dst, kind, source_table, inherited)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _take_staged(self, dst: Path) -> List[Path]:
        """A second write to ``dst`` in one run replaces the first, as two plain writes would:
        the first is dropped, and the previews that waited for it wait for the second."""
        kept: List[_StagedMasked] = []
        inherited: List[Path] = []
        for staged in self._staged_masked:
            if staged.dst == dst:
                inherited.extend(staged.previews)
            else:
                kept.append(staged)
        self._staged_masked = kept
        return inherited

    def _stage(
        self,
        tmp: Path,
        dst: Path,
        fmt: str,
        source_table: Optional[str],
        previews: List[Path],
    ) -> List[str]:
        """Hold the checked ``tmp`` for ``dst``, with the previews that wait for it."""
        if source_table is not None:
            for idx, table in list(self._pending_previews):
                if table == source_table:
                    previews.append(Path(f"runtime/out/preview_{idx}.csv"))
                    self._pending_previews.remove((idx, table))
        self._staged_masked.append(_StagedMasked(tmp, dst, fmt, previews))
        return [str(p) for p in previews]

    def _commit_masked(self) -> None:
        """Put every checked masked file in place, with its previews, now that all passed.

        Nothing of a masked expose is in place before this: a refusal of any of them leaves
        every target as it was and writes no preview. The previews are taken from the checked
        file, then the files are renamed into place.
        """
        staged, self._staged_masked = self._staged_masked, []
        try:
            for item in staged:
                if not item.previews:
                    continue
                con = self._connect(outputs=[item.dst])
                try:
                    for preview in item.previews:
                        masking_check.write_preview(con, item.tmp, item.fmt, preview)
                finally:
                    con.close()
            for item in staged:
                os.replace(item.tmp, item.dst)
        finally:
            for item in staged:
                item.tmp.unlink(missing_ok=True)

    def _discard_staged_masked(self) -> None:
        """Delete the ``tmp_`` files of a run that ended before they were put in place."""
        for item in getattr(self, "_staged_masked", []):
            item.tmp.unlink(missing_ok=True)
        self._staged_masked = []

    def _write_relation(self, rel: Any, path: Path, fmt: str) -> None:
        _mkdir(path.parent)
        if fmt == "parquet":
            rel.write_parquet(str(path), compression="snappy")
        else:
            rel.write_csv(str(path))

    # ---------------------------- I/O helpers --------------------------- #

    def _write_text_or_stdout(self, out: str, text: str) -> None:
        if out.strip() == "-":
            sys.stdout.write(text)
            sys.stdout.flush()
        else:
            from fluid_build.util.own_files import write_text

            write_text(out, text)

    def _append_jsonl(self, path: PathLike, items: List[Dict[str, Any]]) -> None:
        """Append one JSON line per item to the run log at ``path``.

        The log is forge's own: a link or a file with a second name at ``path``, or a folder link
        on the way that leads outside the working folder, is not written through, and the run
        goes on with a warning (``util/own_files``).
        """
        from fluid_build.util.own_files import OwnFileRefused, append_text

        try:
            append_text(path, "".join(json.dumps(item) + "\n" for item in items))
        except OwnFileRefused as refused:
            self._log_warn("local_apply_log_not_written", {"why": str(refused)})

    # ---------------------------- Logging -------------------------------- #

    def _log_info(self, msg: str, extra: Optional[Dict[str, Any]] = None) -> None:
        """Log info with automatic secret redaction.

        Emitted at DEBUG level so observability breadcrumbs
        (``local_plan_start``, ``local_apply_end``, ``local_sql_begin``,
        etc.) don't bleed into user-facing CLI output. Operators who
        want them surface them with ``--debug`` / ``FLUID_LOG_LEVEL=DEBUG``
        or by routing to a ``--log-file`` JSON sink.

        UX hardening pass — the ``info`` level here was creating ~6
        ``local_*_*`` event lines on every ``apply`` invocation, which
        operators consistently flagged as noise.
        """
        if self.logger:
            redacted_extra = redact_dict(extra) if extra else None
            self.logger.debug(msg, extra=_safe_extra(redacted_extra))

    def _log_warn(self, msg: str, extra: Optional[Dict[str, Any]] = None) -> None:
        """Log warning with automatic secret redaction."""
        if self.logger:
            redacted_extra = redact_dict(extra) if extra else None
            self.logger.warning(msg, extra=_safe_extra(redacted_extra))

    def _log_error(self, msg: str, extra: Optional[Dict[str, Any]] = None) -> None:
        """Log error with automatic secret redaction."""
        if self.logger:
            redacted_extra = redact_dict(extra) if extra else None
            self.logger.error(msg, extra=_safe_extra(redacted_extra))
