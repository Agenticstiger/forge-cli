# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Local Provider for FLUID Build
-----------------------------

Executes plan actions locally using DuckDB for SQL, with CSV/Parquet inputs/outputs.

Action schema (expected keys used here):
- op:          "add" | "update" | "delete" (we act on "add"/"update"; "delete" is no-op for SQL)
- resource_type: "sql" | (others ignored here)
- id:          resource identifier for logs
- engine:      optional; if "duckdb", forces duckdb. Default: duckdb.
- inputs:      dict[str, {path: str|list[str], format?: "csv"|"parquet", name?: str}]
               - The key is an alias; referenced as table/view name in SQL.
               - `path` can be a string (supports globs) or list of strings.
               - If `name` is set, it overrides the alias for the table/view name.
- sql:         the SQL string to execute; it must end in a SELECT of the result
               (for CREATE TABLE t AS SELECT ..., write just the SELECT ...)
- outputs:     dict with one or more outputs. Supported:
               {
                 "path": "runtime/out/high_value_churn_risk.csv",
                 "format": "csv" | "parquet",
                 "mode": "overwrite" | "append" (csv overwrite only; parquet append allowed),
               }

Provider context (from CLI):
- ctx.env:         environment name (dev/prod/etc)
- ctx.dry_run:     if True, we load inputs + parse SQL but DO NOT write outputs
- ctx.extras:      any extra fields passed by CLI

Environment variables:
- FLUID_LOCAL_DUCKDB_PATH: optional path to a persistent DuckDB db file; default: in-memory

"""

from __future__ import annotations

import glob
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from fluid_build.providers._duckdb_compat import NO_ROWS_TO_WRITE, one_row, query_relation
from fluid_build.providers._duckdb_sandbox import (
    BROAD_ROOT_REASONS,
    DuckDBAllowlist,
    DuckDBSandboxError,
    broad_root_reason,
    copy_tmp_paths,
    is_sandbox_refusal,
    sandbox_refusal_message,
    secure_duckdb_connect,
)

LOGGER = logging.getLogger("fluid.provider.local")

# -------------------------
# Helpers
# -------------------------


class LocalProviderError(RuntimeError):
    pass


def _as_list(v: Union[str, List[str]]) -> List[str]:
    if isinstance(v, list):
        return v
    return [v]


def _glob_all(paths: List[str]) -> List[str]:
    out: List[str] = []
    for p in paths:
        expanded = glob.glob(os.path.expanduser(os.path.expandvars(p)))
        out.extend(expanded)
    # Remove duplicates while preserving order
    seen = set()
    uniq = []
    for x in out:
        if x not in seen:
            uniq.append(x)
            seen.add(x)
    return uniq


def _require_duckdb():
    try:
        import duckdb  # noqa: F401
    except Exception as e:
        raise LocalProviderError(
            "duckdb not installed. Install it with: pip install 'duckdb>=1.5,<3'\n"
            "Alternatively pin a compatible Python (3.11+) and DuckDB version."
        ) from e


def _connect_duckdb(allow: Optional[DuckDBAllowlist] = None):
    """A sandboxed DuckDB that may touch only ``allow`` (nothing, by default).

    The action's SQL is contract input, so the connection reaches the files the
    action declares (``_action_allowlist``) and no others.
    """
    # Allow persistent db file for debugging/local exploration:
    # FLUID_LOCAL_DUCKDB_PATH=/tmp/fluid_local.duckdb
    _require_duckdb()

    db_path = os.environ.get("FLUID_LOCAL_DUCKDB_PATH", ":memory:")
    try:
        return secure_duckdb_connect(
            db_path,
            allow=allow if allow is not None else DuckDBAllowlist.none(),
            contract_dir=Path.cwd(),
        )
    except Exception as e:
        raise LocalProviderError(f"Failed to connect to duckdb at '{db_path}': {e}") from e


def _output_specs(outputs: Dict[str, Any]) -> List[Dict[str, Any]]:
    if isinstance(outputs, dict) and "path" in outputs:
        return [outputs]
    targets = outputs.get("targets", []) if isinstance(outputs, dict) else []
    return [t for t in targets if isinstance(t, dict)] if isinstance(targets, list) else []


def _action_allowlist(inputs: Dict[str, Any], outputs: Dict[str, Any]) -> DuckDBAllowlist:
    """Exactly what one action declares: each input file and each output file.

    Each must resolve inside the working directory (where the action's
    relative paths resolve) or a directory the operator lists in
    ``FLUID_DUCKDB_ALLOWED_DIRS``: a declared file is granted to the action's
    SQL, so declaring ``~/.aws/credentials`` must not make it readable. A
    working directory that is the host rather than a project (``$HOME``,
    ``/tmp``, ``/``: ``broad_root_reason``) does not count, as in the local
    provider; the operator can list one, or the project's directory, but not ``/``.

    An output also gets the ``tmp_`` sibling that a ``COPY ... TO`` over an
    existing file writes first (:func:`copy_tmp_paths`), beside the resolved
    path :func:`_write_output` copies to, and confined the same way. An input
    gets none, nor does a directory output (written in place).
    """
    within = [None if broad_root_reason(Path.cwd()) else Path.cwd()]
    allow = DuckDBAllowlist.none()
    for cfg in inputs.values():
        if isinstance(cfg, dict) and cfg.get("path"):
            files = _glob_all(_as_list(cfg["path"]))
            allow = allow.with_declared(*(str(Path(f).absolute()) for f in files), within=within)
    for spec in _output_specs(outputs):
        if spec.get("path"):
            out = Path(str(spec["path"]))
            sibling = copy_tmp_paths(out.resolve())
            allow = allow.with_declared(str(out.absolute()), *sibling, within=within)
    return allow


def _not_a_project() -> str:
    """Why the working directory did not count as the action's root, or ``""``."""
    reason = broad_root_reason(Path.cwd())
    if reason is None:
        return ""
    return (
        f" The working directory is {BROAD_ROOT_REASONS.get(reason, reason)}, which does not "
        "count as a project: run from the project's own directory."
    )


def _register_input(con, alias: str, cfg: Dict[str, Any]) -> str:
    """
    Register an input as a DuckDB view. Supports CSV/Parquet.
    Returns the final table/view name to be used in SQL (alias or overridden name).
    """
    fmt = (cfg.get("format") or "").lower()
    name = cfg.get("name") or alias
    raw_paths = cfg.get("path")
    if not raw_paths:
        raise LocalProviderError(f"Input '{alias}' missing 'path'")

    paths = _as_list(raw_paths)
    files = _glob_all(paths)
    if not files:
        raise LocalProviderError(f"No files found for input '{alias}'. Checked patterns: {paths}")

    # Normalize to absolute paths for robust COPY/scan
    files = [str(Path(p).resolve()) for p in files]

    # If format unspecified, infer from extension of first file
    if not fmt:
        ext = Path(files[0]).suffix.lower().lstrip(".")
        fmt = ext if ext in ("csv", "parquet") else "csv"

    try:
        if fmt == "csv":
            # Use read_csv_auto for robust inference, unify schema across many files
            # Create a view name bound to a UNION ALL of all files
            if len(files) == 1:
                con.execute(
                    f"CREATE OR REPLACE VIEW {name} AS SELECT * FROM read_csv_auto('{files[0]}');"
                )
            else:
                union = " UNION ALL ".join([f"SELECT * FROM read_csv_auto('{f}')" for f in files])
                con.execute(f"CREATE OR REPLACE VIEW {name} AS {union};")
        elif fmt == "parquet":
            # parquet_scan() can accept a glob. Join files to a single glob if possible.
            # If not, make a union.
            if len(files) == 1:
                con.execute(
                    f"CREATE OR REPLACE VIEW {name} AS SELECT * FROM parquet_scan('{files[0]}');"
                )
            else:
                union = " UNION ALL ".join([f"SELECT * FROM parquet_scan('{f}')" for f in files])
                con.execute(f"CREATE OR REPLACE VIEW {name} AS {union};")
        else:
            raise LocalProviderError(f"Unsupported input format '{fmt}' for '{alias}'")
    except Exception as e:
        raise LocalProviderError(f"DuckDB failed to register input '{alias}': {e}") from e

    return name


def _execute_sql(con, sql: str):
    """Execute SQL and return DuckDB relation."""
    sql_stripped = (sql or "").strip().rstrip(";")
    if not sql_stripped:
        raise LocalProviderError("No SQL provided for action")
    try:
        # A relation for a query; None when the last statement returns no rows
        # (CREATE TABLE AS, INSERT), on DuckDB 1.5 and 2.x alike.
        rel = query_relation(con, sql_stripped)
    except Exception as e:
        # Try to be helpful if the error hints at missing tables
        msg = str(e)
        if "Binder Error" in msg or "Catalog Error" in msg:
            raise LocalProviderError(
                "SQL failed to bind. Ensure your inputs are registered and "
                "the SQL references the correct table/view names. Error: " + msg
            ) from e
        raise LocalProviderError("SQL execution failed: " + msg) from e
    if rel is None:
        raise LocalProviderError(NO_ROWS_TO_WRITE)
    return rel


def _write_output(rel, outputs: Dict[str, Any], dry_run: bool) -> Tuple[int, Optional[str]]:
    """
    Write the relation to output path.
    Returns (row_count, path_written)
    """
    path = outputs.get("path")
    fmt = (outputs.get("format") or "").lower()
    mode = (outputs.get("mode") or "overwrite").lower()

    if not path:
        raise LocalProviderError("outputs.path is required for local sql action")
    if fmt not in ("csv", "parquet"):
        raise LocalProviderError("outputs.format must be 'csv' or 'parquet'")

    abs_path = Path(path).resolve()
    abs_path.parent.mkdir(parents=True, exist_ok=True)

    if dry_run:
        # Estimate count without writing
        try:
            cnt = one_row(rel.count("*"))[0]
        except Exception as e:
            LOGGER.warning(f"Failed to count rows in dry run: {e}")
            cnt = -1
        return cnt, None

    try:
        if fmt == "csv":
            # DuckDB COPY writes header by default
            if mode not in ("overwrite",):
                # Append for CSV is messy; stick to overwrite for determinism
                raise LocalProviderError("CSV output supports mode=overwrite only")
            rel.to_df().to_csv(abs_path, index=False)
        else:
            # parquet: DuckDB supports parquet writing via COPY as well,
            # but using to_parquet keeps pandas out for large volumes.
            # Here we prefer DuckDB's COPY for speed when available.
            # Use COPY (SELECT * FROM rel) TO 'path' (FORMAT PARQUET);
            # However duckdb.Relation doesn't expose COPY directly; use SQL.
            import duckdb  # noqa

            # Create a temp view and then COPY from it.
            tmp_view = "__fluid_tmp_out"
            try:
                rel.create_view(tmp_view, replace=True)
            except Exception as e:
                # DuckDB 2.0 refuses a view over rows it already holds (a PIVOT,
                # nextval(), RETURNING); the COPY below then fails too, and its
                # pandas fallback writes the file.
                LOGGER.debug(f"Failed to create temp view {tmp_view}: {e}")
            if mode == "append":
                # Append parquet: create if not exists then append is not trivial.
                # DuckDB supports COPY with APPEND (v0.10+). Try; else fallback.
                try:
                    rel._cursor.execute(
                        f"COPY (SELECT * FROM {tmp_view}) TO '{str(abs_path)}' (FORMAT PARQUET, APPEND 1);"
                    )
                except Exception as e:
                    # Fallback: read existing, union, rewrite (costly)
                    LOGGER.warning(f"COPY APPEND not supported, using fallback merge: {e}")
                    import pandas as pd

                    new_df = rel.to_df()
                    if abs_path.exists():
                        import pyarrow as pa
                        import pyarrow.parquet as pq

                        old_tbl = pq.read_table(abs_path)
                        old_df = old_tbl.to_pandas()
                        all_df = pd.concat([old_df, new_df], ignore_index=True)
                        table = pa.Table.from_pandas(all_df)
                        pq.write_table(table, abs_path)
                    else:
                        new_df.to_parquet(abs_path, index=False)
            else:
                # overwrite
                try:
                    rel._cursor.execute(
                        f"COPY (SELECT * FROM {tmp_view}) TO '{str(abs_path)}' (FORMAT PARQUET, FORCE 1);"
                    )
                except Exception as e:
                    # Fallback: pandas path
                    LOGGER.warning(f"COPY failed, using pandas fallback: {e}")
                    rel.to_df().to_parquet(abs_path, index=False)
            # Drop the temp view
            try:
                rel._cursor.execute(f"DROP VIEW IF EXISTS {tmp_view};")
            except Exception as e:
                LOGGER.debug(f"Failed to drop temp view {tmp_view}: {e}")

        # Count rows
        try:
            cnt = one_row(rel.count("*"))[0]
        except Exception as e:
            LOGGER.warning(f"Failed to count output rows: {e}")
            cnt = -1
        return cnt, str(abs_path)
    except LocalProviderError:
        raise
    except Exception as e:
        raise LocalProviderError(f"Failed to write output '{abs_path}': {e}") from e


# -------------------------
# Public API (used by CLI)
# -------------------------


def apply_plan(plan: List[Dict[str, Any]], ctx) -> Dict[str, int]:
    """
    Apply a list of actions with fail-fast = False semantics.
    Returns summary dict: {applied, failed, skipped}
    """
    applied = failed = skipped = 0
    for idx, action in enumerate(plan):
        try:
            apply_action(action, ctx)
            applied += 1
            LOGGER.info(json_log("apply_action_ok", idx=idx, resource=action.get("id")))
        except LocalProviderError as e:
            failed += 1
            LOGGER.error(
                json_log("apply_action_failed", idx=idx, resource=action.get("id"), error=str(e))
            )
        except Exception as e:
            failed += 1
            LOGGER.exception(
                json_log(
                    "apply_action_unexpected", idx=idx, resource=action.get("id"), error=str(e)
                )
            )
    return {"applied": applied, "failed": failed, "skipped": skipped}


def apply_action(action: Dict[str, Any], ctx) -> None:
    """
    Apply a single action. Supports resource_type == 'sql'.
    """
    op = (action.get("op") or "add").lower()
    rtype = (action.get("resource_type") or action.get("type") or "").lower()
    rid = action.get("id") or "<unnamed>"

    LOGGER.info(json_log("apply_action_begin", op=op, resource_type=rtype, resource_id=rid))

    if rtype != "sql":
        # No-op for other resources in local provider, but keep it explicit.
        LOGGER.info(
            json_log(
                "apply_action_skip",
                reason="unsupported_resource_type",
                resource_type=rtype,
                resource_id=rid,
            )
        )
        return

    # For "delete" on sql resource in local mode, do nothing (idempotent local semantics)
    if op == "delete":
        LOGGER.info(
            json_log(
                "apply_action_skip",
                reason="delete_noop_local",
                resource_type=rtype,
                resource_id=rid,
            )
        )
        return

    # Validate action payload
    sql = action.get("sql")
    if not sql:
        raise LocalProviderError(f"Action '{rid}' missing SQL")

    inputs = action.get("inputs") or {}
    outputs = action.get("outputs") or {}
    if not outputs:
        raise LocalProviderError(f"Action '{rid}' missing outputs block")

    # Connect to DuckDB, confined to what this action declares
    try:
        allow = _action_allowlist(inputs, outputs)
    except DuckDBSandboxError as e:
        raise LocalProviderError(f"Action '{rid}': {e}{_not_a_project()}") from e
    con = _connect_duckdb(allow)
    # Closed on every path: with FLUID_LOCAL_DUCKDB_PATH set, a connection left
    # open by a failure holds the file's locked instance and refuses the next.
    try:
        _run_action_sql(con, rid, sql, inputs, outputs, allow, ctx)
    finally:
        try:
            con.close()
        except Exception:  # the action's own outcome is what the caller needs
            LOGGER.debug("closing the DuckDB connection of action %r failed", rid, exc_info=True)


def _run_action_sql(
    con, rid: str, sql: str, inputs: Dict[str, Any], outputs: Dict[str, Any], allow, ctx
) -> None:
    """Register the inputs, run the SQL and write the outputs on ``con``."""
    # Register inputs
    for alias, cfg in inputs.items():
        _register_input(con, alias, cfg)

    # Execute SQL
    try:
        rel = _execute_sql(con, sql)
    except LocalProviderError as e:
        refused = e.__cause__ or e
        if is_sandbox_refusal(refused):
            raise LocalProviderError(sandbox_refusal_message(allow, refused, e)) from e
        raise

    # Write output(s)
    # We support a single output dict or a dict with 'path' etc.
    if isinstance(outputs, dict) and "path" in outputs:
        _rowcnt, path = _write_output(rel, outputs, dry_run=bool(getattr(ctx, "dry_run", False)))
        LOGGER.info(json_log("apply_action_output", rows=_rowcnt, path=path or "(dry-run)"))
    else:
        # Support outputs = {"targets": [ {path,format}, ... ]}
        targets = outputs.get("targets", [])
        if not isinstance(targets, list) or not targets:
            raise LocalProviderError(
                f"Action '{rid}' outputs invalid (expected dict with path or targets[])"
            )
        total = 0
        for out in targets:
            rc, path = _write_output(rel, out, dry_run=bool(getattr(ctx, "dry_run", False)))
            total += max(rc, 0)
            LOGGER.info(json_log("apply_action_output", rows=rc, path=path or "(dry-run)"))
        LOGGER.info(json_log("apply_action_outputs_total", rows=total))


# -------------------------
# Logging helper
# -------------------------


def json_log(message: str, **kwargs) -> str:
    payload = {"message": message}
    payload.update(kwargs)
    # Keep it compact; CLI wraps with its own JSON formatter too
    return str(payload)
