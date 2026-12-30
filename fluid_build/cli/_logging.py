# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import logging
import os
import sys
import time
from typing import Any, Dict

#: The packages whose lines below ``WARNING`` belong in a log of forge.
_OWN_PACKAGES = frozenset({"fluid", "fluid_build", "fluid_provider_sdk"})


def wire_log_wanted() -> bool:
    """Whether the operator asked for the lines of the client libraries too."""
    return os.getenv("FLUID_LOG_WIRE", "").strip().lower() in ("1", "true", "yes", "on")


class OwnLinesOnly(logging.Filter):
    """Lets a line below ``WARNING`` pass only when forge wrote it.

    A client library writes what it sends and receives: AWS answers with the caller's account and
    a login in them, the headers of every answer. A log is made to be passed on, so a library is
    left out until ``FLUID_LOG_WIRE`` asks for it, and one that nobody thought of is too. The root
    logger is nobody's name, so its lines are left out as well."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.WARNING or record.name.partition(".")[0] in _OWN_PACKAGES


def leave_libraries_out(logger: logging.Logger) -> None:
    """Put :class:`OwnLinesOnly` on each handler of ``logger``, unless the variable is set."""
    if wire_log_wanted():
        return
    for handler in logger.handlers:
        if not any(isinstance(present, OwnLinesOnly) for present in handler.filters):
            handler.addFilter(OwnLinesOnly())


def setup_logging(level: str = "INFO", file: str | None = None) -> logging.Logger:
    logger = logging.getLogger("fluid.cli")
    logger.handlers.clear()
    # The records reach a reader and a file through these handlers: they are masked there.
    from fluid_build.observability.secret_redactor import SecretRedactingFilter

    redactor = SecretRedactingFilter()
    lvl = getattr(logging, (level or "INFO").upper(), logging.INFO)
    logger.setLevel(lvl)

    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(logging.Formatter("%(message)s"))
    sh.addFilter(redactor)
    logger.addHandler(sh)

    if file:
        fh = logging.FileHandler(file)
        fh.setFormatter(logging.Formatter("%(message)s"))
        fh.addFilter(redactor)
        logger.addHandler(fh)
    return logger


#: The envelope keys every event carries. A payload key of the same name is
#: kept as ``extra_<key>`` instead of replacing the envelope's (the event
#: name is ``message``; a provider result with its own ``message`` would
#: otherwise have renamed the event).
_ENVELOPE_KEYS = frozenset({"time", "level", "name", "message"})


def _event(level: str, name: str, payload: Dict[str, Any]) -> str:
    # Renamed, not dropped: the pattern of WebbPulse/webbpulse-python#129
    # (``extra_<key>`` for an ``extra`` key that collides with a LogRecord
    # attribute). structlog's hynek/structlog#842 drops such keys instead,
    # which would lose the provider's own explanation here.
    fields = {(f"extra_{k}" if k in _ENVELOPE_KEYS else k): v for k, v in payload.items()}
    return json.dumps(
        {
            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "level": level,
            "name": "fluid.cli",
            "message": name,
            **fields,
        }
    )


# ``logger`` and ``message`` are positional-only (PEP 570), so a payload may
# carry keys of those names: ``info(logger, "policy_apply_result", **res)``
# raised ``TypeError: info() got multiple values for argument 'message'``
# for every provider whose result has a ``message`` (GCP's policy applier
# does), and failed stage 8 of every generated gcp pipeline.
def info(logger: logging.Logger, message: str, /, **payload: Any) -> None:
    """Emit a structured INFO event to the log sink.

    Routed at DEBUG level for the human-facing console handler so the
    ``{"time":"...","message":"plan_success",...}`` JSON line stops
    bleeding onto user terminals next to the user-facing
    ``cprint("✅ Plan saved to: ...")`` line. Operators can surface
    these structured events with ``--debug`` / ``FLUID_LOG_LEVEL=DEBUG``
    or by adding a ``--log-file`` JSON sink.

    UX hardening pass — the legacy ``logger.info`` emission was the
    single biggest source of "what is this JSON line on my terminal?"
    feedback from users.
    """
    logger.debug(_event("INFO", message, payload))


def warn(logger: logging.Logger, message: str, /, **payload: Any) -> None:
    """Emit a structured WARNING event — stays at WARNING level.

    Warnings are user-relevant ("we didn't break, but you should know
    about this") so they continue to surface on the console handler.
    """
    logger.warning(_event("WARNING", message, payload))


def error(logger: logging.Logger, message: str, /, **payload: Any) -> None:
    logger.error(_event("ERROR", message, payload))
