# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An ISO 8601 duration in seconds, as the contract schema's ``isoDuration`` allows it.

Standard library only: the IaC emitters that read a retention period (Databricks, Kafka)
import it, and an emitter may not depend on the dbt engine or on a build runner.
"""

from __future__ import annotations

import re
from typing import Any

#: The schema's ``isoDuration`` pattern (``fluid-schema-0.7.7.json``), as groups. The ``T``
#: needs a time part after it (``PT``, ``P1DT`` are not durations), digits are bounded,
#: and a fraction, a sign or a lower-case letter is not accepted.
_ISO_RE = re.compile(
    r"^P(?!$)(?:(\d{1,12})Y)?(?:(\d{1,12})M)?(?:(\d{1,12})W)?(?:(\d{1,12})D)?"
    r"(?:T(?=\d)(?:(\d{1,12})H)?(?:(\d{1,12})M)?(?:(\d{1,12})S)?)?$"
)

#: A year and a month are not fixed lengths. The *shortest* is taken, so a contract's
#: retention is never read as longer than it is, and the check that it covers the
#: history never passes one that does not: P1Y = 365 days (not 366), P1M = 28 days (not 30).
_YEAR_DAYS = 365
_MONTH_DAYS = 28


def iso_duration_seconds(text: Any, *, longest: bool = False) -> int:
    """An ISO 8601 duration in seconds, years and months at their shortest (``longest``: at
    their longest, 366 and 31 days, for a period a store deletes by).

    Raises ``ValueError`` for anything the schema's ``isoDuration`` does not allow.
    """
    if not isinstance(text, str) or not (match := _ISO_RE.match(text.strip())):
        raise ValueError(f"{text!r} is not an ISO 8601 duration")
    years, months, weeks, days, hours, minutes, seconds = (int(g or 0) for g in match.groups())
    return (
        (
            years * (366 if longest else _YEAR_DAYS)
            + months * (31 if longest else _MONTH_DAYS)
            + weeks * 7
            + days
        )
        * 86400
        + hours * 3600
        + minutes * 60
        + seconds
    )
