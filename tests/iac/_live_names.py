# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Names for the objects the live IaC tiers create, and which of them a sweep may drop.

Several live runs can share one cloud account: two contributors, a CI job and a local
run, or the xdist workers of one run. A sweep that dropped every object carrying the
suite's prefix deleted the objects of a run still in flight (an S3 state bucket in the
middle of an apply, a Snowflake database under a running test). So every name carries a
token unique to the process that created it, and a sweep drops:

* every object of its own run, whatever its age, and
* an object of another run only once it is older than the stale period
  (``FLUID_IAC_LIVE_SWEEP_AFTER_HOURS``, 12 by default): such an object belongs to a run
  that crashed or was killed before its own sweep.

An object whose age the service does not report is never dropped for another run, and
nothing outside the prefix is ever touched. This is the rule the Snowflake OpenTofu
provider's own acceptance sweepers use (a fixed prefix, a per-run suffix and a
``created_on`` cutoff of 12 hours, snowflakedb/terraform-provider-snowflake
``pkg/sdk/sweepers_test.go``), with cloud-nuke's rule for an unknown age
(gruntwork-io/cloud-nuke, ``--older-than``).

``FLUID_IAC_LIVE_NAME_PREFIX`` moves a run to another prefix (``fluid-lane-docs`` gives
``fluid-lane-docs-<run>-...`` on AWS and GCP, ``FLUID_LANE_DOCS_<RUN>_...`` on
Snowflake); the stale rule then applies within that prefix only.
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Mapping, Optional

#: The prefix every live object carries unless the run names another.
DEFAULT_PREFIX = "fluid-iactest"

#: A run's own prefix, in the hyphenated form (``fluid-lane-docs``).
PREFIX_ENV = "FLUID_IAC_LIVE_NAME_PREFIX"

#: Hours after which another run's leftover is stale and may be dropped.
SWEEP_AFTER_ENV = "FLUID_IAC_LIVE_SWEEP_AFTER_HOURS"

#: The Snowflake provider's acceptance sweepers use the same period.
DEFAULT_SWEEP_AFTER = timedelta(hours=12)

#: S3 and GCS bucket names stop at 63 characters; a name is the prefix, the run, a
#: slug of up to 16 characters and a 10-character id, so the prefix stays short.
_MAX_PREFIX = 24

#: A prefix shorter than this (``fluid``) names too much to sweep other runs' objects
#: under it: with one, a sweep drops only its own run's objects.
_MIN_STALE_PREFIX = 8

#: The shortest stale period an operator may set: a live session runs for minutes.
_MIN_SWEEP_AFTER_HOURS = 1.0

#: A run token: six hex digits, then a separator, right after the family prefix.
_RUN_TOKEN = re.compile(r"^[0-9a-f]{6}[-_]")

#: A bare id of ten hex digits, or the capability probe's ``capprobe_`` plus eight.
_BARE_LEGACY = re.compile(r"^(?:[0-9a-f]{10}|capprobe_[0-9a-f]{8})$")

#: A token of six hex digits between separators looks like another run's token.
_HEX6 = re.compile(r"^[0-9a-f]{6}$")

#: A ten-digit id at the end.
_HEX10 = re.compile(r"^[0-9a-f]{10}$")


def _generated_rest(rest: str) -> bool:
    """Whether ``rest``, the part of a name after the family prefix, is a suite shape.

    It is one of: the run token right after the prefix (any rest); the shapes written
    before names carried a run token, a bare 10-digit id or the probe's
    ``capprobe_<8 digits>``; or one slug and a 10-digit id at the end
    (``<slug>-<id>``), where the slug holds no token of its own that looks like a run
    (``lane-x-3f9a1c-state-<id>`` belongs to a run whose prefix is ``<family>-lane-x``).
    A name somebody chose (``fluid-iactest-shared``, ``fluid-iactest-backup-20261201``)
    has none of them and is never swept for another run.
    """
    if _RUN_TOKEN.match(rest) or _BARE_LEGACY.match(rest):
        return True
    parts = re.split(r"[-_]", rest)
    if len(parts) < 2 or not _HEX10.match(parts[-1]):
        return False
    return not any(_HEX6.match(part) for part in parts[:-1])


def live_prefix(environ: Mapping[str, str] = os.environ) -> str:
    """The hyphenated prefix of this run: lower case letters, digits and hyphens.

    An operator's ``FLUID_IAC_LIVE_NAME_PREFIX`` is folded into that alphabet
    (``FLUID_lane_x`` becomes ``fluid-lane-x``), since the same prefix names S3 and
    GCS buckets, which take nothing else, and it always starts with ``fluid-``
    (``prod-data`` becomes ``fluid-prod-data``), so a sweep never reaches beyond the
    names this project gives.
    """
    raw = (environ.get(PREFIX_ENV) or "").strip().lower()
    folded = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    if not folded:
        return DEFAULT_PREFIX
    if folded != "fluid" and not folded.startswith("fluid-"):
        folded = f"fluid-{folded}"
    return folded[:_MAX_PREFIX].rstrip("-")


def sweep_after(environ: Mapping[str, str] = os.environ) -> timedelta:
    """The stale period, from ``FLUID_IAC_LIVE_SWEEP_AFTER_HOURS`` (a positive number)."""
    raw = (environ.get(SWEEP_AFTER_ENV) or "").strip()
    if not raw:
        return DEFAULT_SWEEP_AFTER
    try:
        hours = float(raw)
    except ValueError:
        raise ValueError(
            f"{SWEEP_AFTER_ENV}={raw!r} is not a number of hours; leave it unset for 12"
        ) from None
    if hours < _MIN_SWEEP_AFTER_HOURS:
        raise ValueError(
            f"{SWEEP_AFTER_ENV}={raw!r} must be at least {_MIN_SWEEP_AFTER_HOURS:g}: a "
            "shorter period would drop the objects of runs still in flight"
        )
    return timedelta(hours=hours)


@dataclass(frozen=True)
class LiveNames:
    """The names one run gives its live objects, and the test for what it may sweep."""

    prefix: str
    run: str

    @classmethod
    def for_this_process(cls, environ: Mapping[str, str] = os.environ) -> "LiveNames":
        """A token per process, so each xdist worker sweeps only its own objects."""
        return cls(prefix=live_prefix(environ), run=uuid.uuid4().hex[:6])

    # -- the forms each service accepts ---------------------------------------

    @property
    def hyphenated(self) -> str:
        """``fluid-iactest-3f9a1c``: S3, GCS, Kinesis, Lambda, Step Functions."""
        return f"{self.prefix}-{self.run}"

    @property
    def underscored(self) -> str:
        """``fluid_iactest_3f9a1c``: Glue databases, BigQuery datasets."""
        return self.hyphenated.replace("-", "_")

    @property
    def snowflake(self) -> str:
        """``FLUID_IACTEST_3F9A1C``: Snowflake folds unquoted identifiers to upper case."""
        return self.underscored.upper()

    def name(self, slug: str, uid: Optional[str] = None) -> str:
        """``<prefix>-<run>-<slug>-<uid>``: unique, and found again by :meth:`sweepable`."""
        return f"{self.hyphenated}-{slug}-{uid or uuid.uuid4().hex[:10]}"

    def snowflake_database(self, label: str = "") -> str:
        """``FLUID_IACTEST_3F9A1C[_<LABEL>]_<HEX>``, a database of this run."""
        middle = f"_{label.upper()}" if label else ""
        return f"{self.snowflake}{middle}_{uuid.uuid4().hex[:10].upper()}"

    def iceberg_contract_id(self) -> str:
        """The contract id whose derived external volume carries this run's family.

        An external volume is account level and is named from the contract id
        (``FLUID_<ID>_VOL``), so the id must start with the run's family for a sweep to
        find the volume: ``gate_3f9a1c_ab12cd.iceberg`` gives
        ``FLUID_GATE_3F9A1C_AB12CD_ICEBERG_VOL``. The ``external_volume`` binding override
        is not an option here: the emitter skips the CREATE for an override.
        """
        return f"{self.snowflake.removeprefix('FLUID_').lower()}.iceberg"

    # -- what a sweep may drop -------------------------------------------------

    def _family_forms(self) -> tuple:
        family = self.prefix
        return (f"{family}-", f"{family.replace('-', '_')}_")

    def owns(self, name: str) -> bool:
        """``name`` was made by this run (any of the three forms, any case)."""
        folded = name.lower()
        return folded.startswith(f"{self.hyphenated}-") or folded.startswith(f"{self.underscored}_")

    def in_family(self, name: str) -> bool:
        """``name`` carries this run's prefix, whichever run made it."""
        folded = name.lower()
        return any(folded.startswith(form) for form in self._family_forms())

    def generated(self, name: str) -> bool:
        """``name`` is in the family and has a shape this suite generates."""
        folded = name.lower()
        for form in self._family_forms():
            if folded.startswith(form):
                return _generated_rest(folded[len(form) :])
        return False

    def sweepable(
        self,
        name: str,
        created: Optional[datetime],
        *,
        now: datetime,
        after: timedelta,
    ) -> bool:
        """Whether a sweep of this run may drop the object ``name``, made at ``created``.

        Its own objects always; another run's only when ``created`` is known and older
        than ``after``, its name looks generated by this suite, and the prefix is
        specific enough; nothing outside the prefix.
        """
        if self.owns(name):
            return True
        if len(self.prefix) < _MIN_STALE_PREFIX or created is None:
            return False
        if not self.generated(name):
            return False
        return _aware(now) - _aware(created) >= after


def _aware(moment: datetime) -> datetime:
    """A naive time from a service is UTC (Snowflake's ``created_on`` carries its zone)."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


__all__ = [
    "DEFAULT_PREFIX",
    "DEFAULT_SWEEP_AFTER",
    "LiveNames",
    "PREFIX_ENV",
    "SWEEP_AFTER_ENV",
    "live_prefix",
    "sweep_after",
]
