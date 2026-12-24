# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The engine step that writes changed column descriptions to Snowflake tables that exist.

What differs is worked out by :mod:`fluid_build.iac.providers.snowflake_column_comments` from the
state OpenTofu holds, so a run with nothing to write asks Snowflake nothing. The statements run
from a module of their own, in a folder that is removed again, with a state that is thrown away.

Nothing here fails a run: a description that cannot be written is warned about. What ``tofu``
prints is never shown, and a live comment is never printed, logged or written to a file.
"""

from __future__ import annotations

import json
import logging
import shutil
import tempfile
from pathlib import Path
from typing import Any, Iterable, List, Mapping

from fluid_build.cli.console import cprint_literal
from fluid_build.iac import data_dir, runner

#: How many column names one line shows.
_NAMES = 10
#: A statement up to this length is printed for the reader to run; a longer one is not.
_SHOWN_STATEMENT = 2000


def _found(module_text: str, state: Iterable[Mapping[str, Any]]) -> "tuple[Any, List[Any]]":
    from fluid_build.iac.providers import snowflake_column_comments as comments

    module = json.loads(module_text)
    return module, comments.updates(module, state)


def _describes_columns(eng: Any) -> bool:
    """Whether this run's module writes a comment on some column of a Snowflake table."""
    return eng.provider == "snowflake" and '"column"' in eng.module and '"comment"' in eng.module


def _said(update: Any) -> str:
    names = [name for name, _ in update.columns]
    more = f" and {len(names) - _NAMES} more" if len(names) > _NAMES else ""
    columns = "column" if len(names) == 1 else "columns"
    return (
        f"{len(names)} {columns} of {'.'.join(update.table)}: " f"{', '.join(names[:_NAMES])}{more}"
    )


def preview(eng: Any, logger: logging.Logger) -> None:
    """For a plan or a dry run: say which column descriptions an apply would update."""
    if not _describes_columns(eng):
        return
    try:
        _, found = _found(eng.module, runner.tofu_prior_state_resources(eng.workdir, env=eng.env))
    except Exception as exc:  # noqa: BLE001 - a preview never fails a plan
        logger.debug("column comment preview unavailable: %s", type(exc).__name__)
        return
    for update in found:
        cprint_literal(f"  column descriptions to update, {_said(update)}")


def report(found_report: Any, module_text: str, shown: Mapping[str, Any]) -> Any:
    """``fluid diff``: each table whose column comments differ is one the apply will update."""
    from fluid_build.iac import drift

    values = (shown.get("prior_state") or {}).get("values") or {}
    state = (values.get("root_module") or {}).get("resources") or []
    _, found = _found(module_text, state)
    differ = {update.address: update for update in found}
    live = {
        f"{entry.get('type')}.{entry.get('name')}": (entry.get("values") or {}).get("column") or []
        for entry in state
    }
    for resource in found_report.resources:
        update = differ.get(resource.address)
        if update is None:
            continue
        names = [name for name, _ in update.columns]
        more = f" and {len(names) - _NAMES} more" if len(names) > _NAMES else ""
        resource.planned.append(f"{drift.COMMENTS}{', '.join(names[:_NAMES])}{more}")
        # A comment the apply writes is not one it leaves as it is.
        written = {
            f"column[{index}].comment"
            for index, column in enumerate(live.get(resource.address) or [])
            if column.get("name") in names
        }
        resource.outside_contract = [p for p in resource.outside_contract if p not in written]
        if resource.status not in (drift.DRIFT, drift.PENDING):
            resource.status, resource.actions = drift.PENDING, ["update"]
    return found_report


def sync(eng: Any, logger: logging.Logger) -> None:
    """After an apply: write the descriptions that differ from the live column comments."""
    if not _describes_columns(eng):
        return
    try:
        module, found = _found(eng.module, runner.tofu_state_resources(eng.workdir, env=eng.env))
        if found:
            _write(eng, logger, module, found)
    except Exception as exc:  # noqa: BLE001 - a description never fails an apply
        logger.warning("snowflake_column_comments_failed error=%s", type(exc).__name__)
        cprint_literal(
            f"  ⚠️  column descriptions could not be updated ({type(exc).__name__}); "
            "`fluid diff` reports the ones that differ."
        )


def _write(eng: Any, logger: logging.Logger, module: Any, found: List[Any]) -> None:
    from fluid_build.iac.providers import snowflake_column_comments as comments

    # Outside the project, private (0700), and removed whole: its OpenTofu data is inside it.
    folder = Path(tempfile.mkdtemp(prefix="fluid-comments-"))
    env = data_dir.scratch_env(eng.env, folder)
    try:
        (folder / "main.tf.json").write_text(
            json.dumps(comments.document(module, found)), encoding="utf-8"
        )
        lock = Path(eng.workdir) / ".terraform.lock.hcl"
        if lock.is_file():
            shutil.copyfile(lock, folder / lock.name)
        done: List[str] = []
        if runner.tofu_init(str(folder), env=env).ok:
            if runner.tofu_plan(str(folder), env=env).ok:
                runner.tofu_apply(str(folder), env=env)
                done = runner.tofu_state_list(str(folder), env=env)
    finally:
        shutil.rmtree(folder, ignore_errors=True)

    written = []
    for number, update in enumerate(found):
        if f"snowflake_execute.comments_{number}" in done:
            written.append(update)
            cprint_literal(f"  column descriptions updated, {_said(update)}")
        else:
            _warn_not_written(logger, comments.statement(update), update)
    if written:
        # So the state no longer holds the texts just replaced. Reads those tables again.
        refreshed = runner.tofu_refresh(
            eng.workdir, targets=[update.address for update in written], env=eng.env
        )
        if not refreshed.ok:
            logger.warning("snowflake_column_comments_refresh_failed")
            cprint_literal(
                "  ⚠️  the state was not refreshed: it holds the earlier column comments "
                "until the next apply."
            )


def _warn_not_written(logger: logging.Logger, statement: str, update: Any) -> None:
    logger.warning(
        "snowflake_column_comments_not_written table=%s columns=%d",
        ".".join(update.table),
        len(update.columns),
    )
    cprint_literal(
        f"  ⚠️  column descriptions NOT updated, {_said(update)}. Changing a column comment "
        "takes OWNERSHIP of the table, which the apply's role may not have."
    )
    if len(statement) <= _SHOWN_STATEMENT:
        cprint_literal(f"      A role that owns the table can run: {statement};")
