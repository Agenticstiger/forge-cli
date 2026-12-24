# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import argparse
import logging
import os
import re
import shlex
from typing import Any, Dict, List, Optional, Tuple

from .._console import cprint
from ..providers.common.codegen_utils import (
    airflow_dag_import,
    airflow_standard_import,
    convert_schedule_to_airflow,
    py_str_literal,
    sanitize_identifier,
)
from ..util.contract import unscheduled_trigger_type
from ._acquisition_stage_ext import _validate_cron as _validate_cron_grammar
from ._common import CLIError, load_contract_with_overlay
from ._logging import info

COMMAND = "scaffold-composer"


def register(subparsers: argparse._SubParsersAction):
    p = subparsers.add_parser(COMMAND, help="Generate Cloud Composer DAG from contract")
    p.add_argument("contract", help="contract.fluid.yaml")
    p.add_argument("--env", help="overlay env")
    p.add_argument("--out-dir", default="runtime/composer/dags", help="DAGs directory")
    p.add_argument(
        "--force",
        action="store_true",
        help="Replace a file at the DAG's name that this command did not write",
    )
    p.set_defaults(cmd=COMMAND, func=run)


# Airflow 2.7+ and 3.x: see codegen_utils.airflow_dag_import. The import blocks hold
# no braces, so the template stays safe for str.format.
DAG_TMPL = (
    "from __future__ import annotations\n"
    + airflow_dag_import()
    + airflow_standard_import("BashOperator")
    + """from datetime import datetime
{zone_import}with DAG(
    dag_id={dag_id},
    start_date=datetime(2024,1,1{tzinfo}),
    schedule={cron},
    catchup=False,
    default_args={{"retries": 1}},
    tags=["FLUID"]
) as dag:
    validate = BashOperator(
        task_id="validate",
        bash_command={validate_cmd}
    )
    plan = BashOperator(
        task_id="plan",
        bash_command={plan_cmd}
    )
    apply = BashOperator(
        task_id="apply",
        bash_command={apply_cmd}
    )
    validate >> plan >> apply
"""
)


def _validate_cron(raw: object) -> str:
    """``raw`` checked by the cron allowlist it shares with the schedule-sync stage
    (:func:`fluid_build.cli._acquisition_stage_ext._validate_cron`), which holds no quote, no
    newline and no shell character; nightly (``0 2 * * *``) without one.

    A contract's own schedule goes through the stricter :func:`_airflow_schedule`. Either value
    also passes through :func:`py_str_literal` before it reaches the generated source."""
    cron = str(raw if raw is not None else "0 2 * * *")
    return _validate_cron_grammar(cron)


# A generated DAG's ``bash_command`` is executed by a shell at run time.
# The contract path comes in as ``args.contract`` (operator-supplied on the
# CLI) and is interpolated into that shell string, so a metacharacter
# (``;`` ``|`` ``&`` ``$`` ``` ` ``` ``(`` ``)`` newline …) or a leading
# ``-`` (option-injection into ``python -m fluid_build.cli``) must never
# reach the shell as an executable token. We ``shlex.quote`` the value
# (run-time shell safety) AND ``py_str_literal`` the whole command
# (DAG-parse-time Python-literal safety); this allowlist is a third wall
# that rejects the obviously-hostile shapes outright so the generated DAG
# fails loud rather than emitting an inert-but-surprising command.
_SAFE_CONTRACT_PATH = re.compile(r"^[A-Za-z0-9_./@:\-]+$")


def _validate_contract_path(raw: str) -> str:
    """Validate the operator-supplied contract path before it is woven into
    a generated shell command.

    ``shlex.quote`` already neutralises shell metacharacters, but a path
    that begins with ``-`` would be parsed by ``python -m fluid_build.cli``
    as an *option* even when shell-quoted (the argument-injection pattern),
    and an embedded newline/NUL has no business in a contract path. Reject
    those shapes here so the generated DAG never carries a surprising token.
    """
    path = str(raw)
    if not path or path != path.strip():
        raise ValueError(f"invalid contract path {path!r}: empty or has surrounding whitespace")
    if "\x00" in path or "\n" in path or "\r" in path:
        raise ValueError(f"invalid contract path {path!r}: contains a NUL/newline")
    if path.startswith("-"):
        raise ValueError(
            f"invalid contract path {path!r}: must not start with '-' (option-injection guard)"
        )
    if not _SAFE_CONTRACT_PATH.fullmatch(path):
        raise ValueError(
            f"invalid contract path {path!r}: only [A-Za-z0-9_./@:-] are allowed "
            "(it is interpolated into a generated shell command)"
        )
    return path


def _build_pipeline_bash_commands(contract_path: str, provider: str) -> tuple[str, str, str]:
    """Return ``(validate_cmd, plan_cmd, apply_cmd)`` as ready-to-embed Python
    string literals for the three generated ``BashOperator`` tasks.

    Two independent layers make these injection-proof regardless of the
    inputs (the front-door ``_validate_contract_path`` is a third wall):

    1. ``shlex.quote`` on every interpolated value → at *run time* the shell
       sees the path/provider as a single inert token, never as a
       metacharacter (``;`` ``$(...)`` `` `…` `` newline …) it would execute.
    2. ``py_str_literal`` (``repr``) on the whole command → at *DAG-parse
       time* the value is a fully-escaped Python literal, so an embedded
       quote/newline cannot break out of ``bash_command=<literal>`` and
       inject a top-level statement Airflow would run.
    """
    q_contract = shlex.quote(contract_path)
    q_provider = shlex.quote(provider)
    validate_cmd = py_str_literal(f"python -m fluid_build.cli validate {q_contract}")
    plan_cmd = py_str_literal(
        f"python -m fluid_build.cli --provider {q_provider} plan {q_contract} --out /tmp/plan.json"
    )
    apply_cmd = py_str_literal(
        f"python -m fluid_build.cli --provider {q_provider} apply /tmp/plan.json --yes"
    )
    return validate_cmd, plan_cmd, apply_cmd


def _builds(c: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The contract's builds: the normalized ``builds: [...]`` list (what
    ``load_contract_with_overlay`` emits), then the legacy singular
    ``build: {...}`` mapping."""
    builds = c.get("builds")
    found = [b for b in builds if isinstance(b, dict)] if isinstance(builds, list) else []
    legacy = c.get("build")
    if isinstance(legacy, dict):
        found.append(legacy)
    return found


def _schedule_of(c: Dict[str, Any]) -> Tuple[str, str]:
    """The cron (or Airflow preset) and the timezone of the DAG.

    They come from the trigger of the builds (``schedule`` before ``cron``), or from the
    ``orchestration`` section when it declares the tasks or no build names a schedule. Nightly
    when nothing does. This command writes one DAG, so builds that run on different schedules,
    or when a dataset updates, are refused."""
    from fluid_build.schedulers.airflow import fluid_apply

    section = c.get("orchestration")
    section = section if isinstance(section, dict) else {}
    own = section.get("schedule")
    if not (own and fluid_apply.has_explicit_tasks(c)):
        found = _schedule_of_builds(c)
        if found:
            return found
    timezone = fluid_apply._validate_timezone(section.get("timezone"), "orchestration")
    if not own:
        return _validate_cron(None), timezone
    return _airflow_schedule(convert_schedule_to_airflow(str(own)), "orchestration"), timezone


def _timed_builds(
    c: Dict[str, Any],
) -> Tuple[List[Tuple[str, Dict[str, Any]]], List[Tuple[str, Dict[str, Any]]]]:
    """The name and the trigger of each build that names a cron: first those Airflow starts on
    it, then those that wait for another build or that another engine runs."""
    from fluid_build.schedulers.airflow import fluid_apply

    scheduled: List[Tuple[str, Dict[str, Any]]] = []
    others: List[Tuple[str, Dict[str, Any]]] = []
    managed = fluid_apply._managed_lane(c)
    for build in _builds(c):
        kind, _ = fluid_apply._classify(build, managed)
        # Started by its platform, or by a person or an event: its cron is no DAG's.
        if kind == fluid_apply._OUTSIDE or unscheduled_trigger_type(build):
            continue
        name = str(build.get("id") or "build")
        if kind in (fluid_apply._DATASET, fluid_apply._CRON_OR_DATASET):
            raise ValueError(
                f"build {name!r} runs when a dataset updates, and this command writes a DAG "
                "that runs on a cron only. Use fluid generate schedule"
            )
        execution = build.get("execution")
        trigger = execution.get("trigger") if isinstance(execution, dict) else None
        if isinstance(trigger, dict) and (trigger.get("schedule") or trigger.get("cron")):
            (scheduled if kind == fluid_apply._CRON else others).append((name, trigger))
    return scheduled, others


def _schedule_of_builds(c: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """The one schedule the builds name, ``None`` without one. A build that Airflow does not
    start itself sets the time only when no other does."""
    from fluid_build.schedulers.airflow import fluid_apply

    scheduled, others = _timed_builds(c)
    found: Dict[Tuple[str, str], str] = {}
    for name, trigger in scheduled or others:
        cron = _airflow_schedule(trigger.get("schedule") or trigger.get("cron"), name)
        timezone = fluid_apply._validate_timezone(trigger.get("timezone"), name)
        found.setdefault((cron, timezone), name)
    if len(found) > 1:
        listed = ", ".join(f"{name!r} on {cron} ({tz})" for (cron, tz), name in found.items())
        way_out = (
            "Use fluid generate schedule, which writes a DAG for each"
            if scheduled
            else "Give them one schedule, or set orchestration.schedule and remove theirs"
        )
        raise ValueError(
            f"builds run on different schedules ({listed}), and this command writes one DAG. "
            + way_out
        )
    return next(iter(found), None)


#: The last Friday of the month (``L5``), one or several: a day of week that Airflow loads and
#: the rule of ``fluid generate schedule`` does not know. Beside a day of month it never comes.
_LAST_WEEKDAYS = re.compile(r"L[0-7](,L[0-7])*")


def _airflow_schedule(value: object, name: str) -> str:
    """``value`` checked by the rule of ``fluid generate schedule``: a preset (``@daily``), or a
    five-field cron that Airflow loads."""
    from fluid_build.schedulers.airflow import fluid_apply

    fields = value.split() if isinstance(value, str) else []
    any_day = len(fields) == 5 and fields[fluid_apply._DAY_OF_MONTH] == "*"
    if any_day and _LAST_WEEKDAYS.fullmatch(fields[-1]):
        fluid_apply._validate_schedule(" ".join([*fields[:-1], "*"]), name)
        return " ".join(fields)
    return fluid_apply._validate_schedule(value, name)


def _wrote_dag(dag_path: str, dag_id: str) -> bool:
    """True when ``dag_path`` is a DAG this command wrote for ``dag_id``: it
    carries the template's ``tags=["FLUID"]``, the command of its first task and
    its ``dag_id``, quoted as ``py_str_literal`` writes it or as the template
    did before it. Every release's template has all three."""
    if not os.path.isfile(dag_path):
        return False
    try:
        with open(dag_path, encoding="utf-8", errors="replace") as f:
            head = f.read(65536)
    except OSError:
        return False
    ours = 'tags=["FLUID"]' in head and "python -m fluid_build.cli validate " in head
    return ours and (f"dag_id={py_str_literal(dag_id)}," in head or f'dag_id="{dag_id}",' in head)


def _report_nothing_to_schedule(
    dag_path: str, dag_id: str, *, keepalive: bool = False, reasons: Optional[List[str]] = None
) -> None:
    """Say why no DAG is written, as ``fluid generate schedule`` does, and name
    a DAG this command wrote for the product before: left in place, it keeps
    scheduling the product wherever it was deployed. A file of the same name
    that it did not write is someone else's, and is not mentioned. With
    ``keepalive``, a stream declares ``execution.retries``: say which command
    writes the DAG that keeps it running."""
    if reasons:
        cprint(
            f"No build needs a DAG, so there is nothing to schedule: {'; '.join(reasons)}. "
            "No DAG written."
        )
    else:
        cprint(
            "Every build runs outside forge-cli (a Flink job, for example), as a stream that "
            "fluid apply keeps running, or continuously (trigger.type: continuous), so there is "
            "nothing to schedule. No DAG written."
        )
    if keepalive:
        cprint(
            "A stream that declares execution.retries gets a keepalive DAG from fluid generate "
            "schedule, which restarts it when it stops."
        )
    if _wrote_dag(dag_path, dag_id):
        # Printed as written: soft_wrap leaves wrapping to the terminal, so the
        # path is never broken by an inserted newline and copies whole, and no
        # [markup] or :emoji: code in it is rendered.
        cprint(
            f"A DAG this command wrote for the product before is still at {dag_path}: delete "
            "it, and remove it from Cloud Composer if you deployed it there.",
            markup=False,
            emoji=False,
            soft_wrap=True,
        )


def run(args, logger: logging.Logger) -> int:
    try:
        c = load_contract_with_overlay(args.contract, getattr(args, "env", None), logger)
        # SECURITY (path traversal + filename injection): the contract's
        # id/name is attacker-influenced and was previously only ``.``->``_``
        # cleaned, which leaves ``/`` (path traversal) and an absolute name
        # (``os.path.join`` discards ``out_dir`` on an absolute right-hand
        # side) in play — either writes the DAG OUTSIDE ``out_dir``.
        # ``sanitize_identifier`` collapses every non-``[A-Za-z0-9_]`` char
        # to ``_`` and strips leading digits, yielding a single safe path
        # component that doubles as a valid Python ``dag_id``.
        dag_id = sanitize_identifier(c.get("id") or c.get("name") or "fluid_product")
        # No scheduler starts a Flink job, a continuous build or a stream fluid
        # apply keeps running, so a contract with no other build has nothing to
        # schedule and gets no DAG. The test is `fluid generate schedule`'s,
        # hand-declared orchestration tasks included, so the two commands agree
        # on such a contract. A stream's keepalive DAG is generate schedule's
        # alone: this command's validate, plan and apply DAG cannot keep a
        # stream running, so here a stream with execution.retries is outside too.
        from fluid_build.schedulers.airflow.fluid_apply import (
            has_explicit_tasks,
            nothing_to_schedule,
            runs_only_outside_schedulers,
        )

        if runs_only_outside_schedulers(c, keepalive=False) and not has_explicit_tasks(c):
            dag_path = os.path.join(os.path.abspath(args.out_dir), f"{dag_id}.py")
            kept_alive = not runs_only_outside_schedulers(c)
            _report_nothing_to_schedule(dag_path, dag_id, keepalive=kept_alive)
            return 0
        # The builds a person, an event or a timetable starts are no more a DAG's to run here.
        held = nothing_to_schedule(c, keepalive=False)
        if held and not has_explicit_tasks(c):
            dag_path = os.path.join(os.path.abspath(args.out_dir), f"{dag_id}.py")
            _report_nothing_to_schedule(dag_path, dag_id, reasons=held)
            return 0
        cron, timezone = _schedule_of(c)
        # SECURITY (shell + Python-literal injection): the contract path is
        # interpolated into a generated ``bash_command`` that a shell runs at
        # task time AND into Python source Airflow imports at DAG-parse time.
        # Validate its shape, ``shlex.quote`` it for the shell layer, and
        # ``py_str_literal`` the whole command for the Python-literal layer —
        # three independent walls. ``provider`` is fixed (``gcp``) today but is
        # ``sanitize_identifier``-cleaned + shell-quoted so a future dynamic
        # value can't inject either.
        contract_path = _validate_contract_path(args.contract)
        provider = sanitize_identifier("gcp")
        validate_cmd, plan_cmd, apply_cmd = _build_pipeline_bash_commands(contract_path, provider)
        out_dir = os.path.abspath(args.out_dir)
        path = os.path.join(out_dir, f"{dag_id}.py")
        # Defence in depth: confirm the write target stays inside ``out_dir`` even
        # though ``dag_id`` is already a safe component.
        target = os.path.realpath(path)
        if os.path.commonpath([os.path.realpath(out_dir), target]) != os.path.realpath(out_dir):
            raise ValueError(f"refusing to write DAG outside out_dir: {path!r}")
        # A link that leads nowhere yet holds no one's work.
        if os.path.exists(path) and not getattr(args, "force", False):
            if not _wrote_dag(path, dag_id):
                raise ValueError(
                    f"{path} is there, and this command did not write it for {dag_id!r}. "
                    "Nothing was changed. Move the file, choose another --out-dir, or pass "
                    "--force to replace it"
                )
        from fluid_build.util.own_files import write_text

        # Written at its name in out_dir, never through a link (util/own_files).
        write_text(
            path,
            DAG_TMPL.format(
                dag_id=py_str_literal(dag_id),
                cron=py_str_literal(cron),
                zone_import="" if timezone == "UTC" else "from zoneinfo import ZoneInfo\n",
                tzinfo=(
                    "" if timezone == "UTC" else f", tzinfo=ZoneInfo({py_str_literal(timezone)})"
                ),
                validate_cmd=validate_cmd,
                plan_cmd=plan_cmd,
                apply_cmd=apply_cmd,
            ),
        )
        info(logger, "composer_dag_written", path=path)
        return 0
    except Exception as e:
        raise CLIError(1, "scaffold_composer_failed", {"error": str(e)})
