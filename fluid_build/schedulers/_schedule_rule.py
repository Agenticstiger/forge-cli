# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""When the tasks of ``orchestration`` run: one reading of the section, for every engine.

A schedule that is written is taken as it stands or refused, never replaced by another one. The
grammar is the one of the build DAGs (:mod:`fluid_build.schedulers.airflow.fluid_apply`), which
Dagster and Prefect load too.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, NamedTuple, Optional

logger = logging.getLogger(__name__)

DEFAULT_CRON = "0 2 * * *"
_FIELD = "orchestration.schedule"
#: What an author writes who starts the tasks by hand.
NEVER = ("manual", "none")
#: The keywords, taken with and without the ``@``, and the cron each one stands for.
_KEYWORDS = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}
#: The two that Airflow is given under another name, as before.
_IN_AIRFLOW = {"@midnight": "@daily", "@annually": "@yearly"}
#: The last Friday of the month (``L5``), one or several: a day of week that the engines load and
#: the rule of the build DAGs does not know. Beside a day of month it never comes.
_LAST_WEEKDAYS = re.compile(r"L[0-7](,L[0-7])*")


class When(NamedTuple):
    """``cron`` is ``None`` for tasks no schedule starts. ``said`` is what the contract says, for
    the header of a file; empty when it says nothing."""

    cron: Optional[str]
    timezone: str
    said: str = ""


def written_schedule(section: Dict[str, Any]) -> Any:
    """``orchestration.schedule``, or the one of its ``dagConfig``; ``None`` when neither is set."""
    config = section.get("dagConfig")
    nested = config.get("schedule") if isinstance(config, dict) else None
    return next((v for v in (section.get("schedule"), nested) if v not in (None, "")), None)


def readable_cron(value: Any, where: str) -> str:
    """``value`` as the engines load it: a preset, or a cron of five fields within their ranges.
    ``ValueError``, which begins with ``where``, for anything else."""
    from fluid_build.schedulers.airflow.fluid_apply import cron_or_preset

    fields = value.split() if isinstance(value, str) else []
    if len(fields) == 5 and fields[2] == "*" and _LAST_WEEKDAYS.fullmatch(fields[-1]):
        cron_or_preset(" ".join([*fields[:-1], "*"]), where)
        return " ".join(fields)
    return cron_or_preset(value, where)


def read_schedule(section: Dict[str, Any], engine: str, typed: Any = None) -> When:
    """When the tasks of ``section`` run in ``engine`` (``Airflow``, ``Dagster``, ``Prefect``);
    ``typed`` is the ``--schedule`` of the command, which comes first.

    Airflow gets a keyword as it is, the others the cron it stands for. ``ValueError`` for a
    schedule or a timezone that no engine loads."""
    from fluid_build.schedulers.airflow.fluid_apply import known_timezone

    try:
        timezone = known_timezone(section.get("timezone"), "orchestration.timezone")
    except ValueError as exc:
        raise ValueError(
            f"{exc}. Write one such as Europe/Zurich, or leave it out for UTC."
        ) from exc
    value, where = (typed, "--schedule") if typed else (written_schedule(section), _FIELD)
    if value is None:
        return When(DEFAULT_CRON, timezone)
    said = str(value).strip()
    word = value.strip().lower() if isinstance(value, str) else ""
    if word in NEVER:
        return When(None, timezone, said)
    keyword = f"@{word.removeprefix('@')}"
    if keyword == "@once":
        if engine == "Airflow":
            return When(keyword, timezone, said)
        raise ValueError(
            f"{where} {value!r}: {engine} has no schedule that runs once. Write "
            "manual, and start the run by hand."
        )
    if keyword in _KEYWORDS:
        named = _IN_AIRFLOW.get(keyword, keyword)
        return When(named if engine == "Airflow" else _KEYWORDS[keyword], timezone, said)
    try:
        return When(readable_cron(value, where), timezone, said)
    except ValueError as exc:
        hint = "" if isinstance(value, str) else f" ({value!r}). Write a cron such as '0 3 * * 1'"
        raise ValueError(f"{exc}{hint}. For tasks that no schedule starts, write manual.") from exc


def schedule_refusals(contract: Dict[str, Any], engine: str) -> List[str]:
    """What :func:`read_schedule` refuses of a contract whose section has tasks, for a warning."""
    section = contract.get("orchestration")
    if isinstance(section, dict) and section.get("tasks"):
        try:
            read_schedule(section, engine)
        except ValueError as exc:
            return [str(exc)]
    return []


def say_when_nobody_wrote_it(when: When, artifact: str) -> None:
    """One line for a section that names no schedule: its tasks run every night all the same."""
    if not when.said:
        logger.warning(
            "orchestration names no schedule, so the %s runs every night at 02:00 (%s). Write "
            "orchestration.schedule: a cron such as '%s', or manual for none.",
            artifact,
            when.timezone,
            DEFAULT_CRON,
        )
