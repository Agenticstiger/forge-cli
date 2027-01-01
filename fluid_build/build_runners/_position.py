# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which position an incremental build goes on from: the one of the place its rows go to.

A build keeps the last value of its cursor field, its position, and the next run reads only what
came after it. Up to FLUID 0.7.7 a build has one position, whatever the place. The second
environment of a contract, or an output that moved, then got only the rows that came after the
last load into the other place, and the run ended with success.

From FLUID 0.8 on a position belongs to a place. Two environments that write to one place share
it, or the second would append every row again. Another place gets a position of its own, and the
one that was there stays as it is, for the runs that write where it belongs. Places that differ
only in a date, such as ``loans/2027-01-31/``, are one place: each run brings the next rows. The
first position of a build is kept where every release looks for it.

To read a source again into a place that has its rows doubles them, and to go on into an empty one
leaves rows out. So each choice here rests on something that shows whose the position is: the place
written beside it, the run records, or a place without rows. Where nothing does, the run goes on
as releases before 0.60.0 did, and says how to start anew.

A place without rows gets all of them, as dbt builds an incremental model whole where its table
does not exist (https://docs.getdbt.com/docs/build/incremental-models). Meltano keeps the state
of a pipeline by the name of the environment (https://docs.meltano.com/guide/integration); here
the name does not count, because it does not say whether two environments share a place.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Iterator, List, Mapping, Optional, Sequence

from fluid_build._schema_versions import from_08_on
from fluid_build.util.excerpt import excerpt

from ._acquisition_destination import places_written
from ._state import PLACES_FOLDER, FileStateStore, KeptPosition

LOG = logging.getLogger("fluid.build_runners._position")

_ENVIRONMENT: ContextVar[Optional[str]] = ContextVar("position_environment", default=None)


@contextlib.contextmanager
def positions_for(environment: Optional[str]) -> Iterator[None]:
    """The runs in the block are for ``environment`` (``--env``), which is written beside their
    positions."""
    token = _ENVIRONMENT.set(environment or None)
    try:
        yield
    finally:
        _ENVIRONMENT.reset(token)


@dataclass(frozen=True)
class Place:
    """Where the rows of a stream go. ``name`` is one spelling of it: two names are two places,
    unless they differ only in a date."""

    name: str
    #: Whether it holds rows, ``None`` when a look at it fails. ``None`` instead of a function
    #: where nobody can look. Asked only where it decides.
    has_rows: Optional[Callable[[], Optional[bool]]] = None
    #: The same spelling for the name that an earlier run wrote down.
    spelled: Callable[[str], str] = str
    #: Whether it is a file of this machine that is not there.
    is_gone: Callable[[], bool] = lambda: False


class Known(Enum):
    """What a run knows of its place: whether it holds only what the position has reached."""

    #: The last run wrote here, or this one reads the whole source, or the contract has one
    #: position for every place.
    ALL = "all"
    #: The last run wrote to the place of another date. Somebody else can have written to this one.
    ANOTHER_DATE = "another date"
    #: Nothing shows whose the position is.
    NOTHING = "nothing"


def settle(ctx: Any, stream: str, place: Place) -> Known:
    """Choose the position that ``stream`` goes on from, and where this run keeps it. What an
    operator has to know, that rows may be left out or that the whole source is read, is logged."""
    if not isinstance(ctx.state_store, FileStateStore):
        return Known.ALL
    choice = _Choice(ctx, stream, place)
    here = [p for p in choice.kept if p.place and choice.is_here(p.place)]
    if here:
        newest = _newest(here)
        return choice.go_on_from(newest, str(newest.place))
    if from_08_on(ctx.contract.get("fluidVersion")):
        return choice.by_place()
    return choice.one_for_every_place()


class _Choice:
    """The choice for one stream of one run."""

    def __init__(self, ctx: Any, stream: str, place: Place) -> None:
        self.store: FileStateStore = ctx.state_store
        self.product, self.build, self.stream = ctx.product_id, ctx.build_id, stream
        self.place, self.environment = place, _ENVIRONMENT.get()
        # A Meltano build into a local file leaves an empty position: nothing to go on from.
        everything = self.store.positions(self.product, self.build, stream)
        self.kept = [p for p in everything if p.cursor.value not in (None, "", {})]
        key = json.dumps([stream, undated(place.name)])
        self.folder = hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:16]

    # ── the two rules, when no position names this place ────────────────
    def by_place(self) -> Known:
        """From FLUID 0.8 on."""
        if not self.kept:
            # The first load of the build: its position goes where every release looks for it.
            self._keep("")
            return Known.ALL
        if self.store.has_place(self.product, self.build, self.folder):
            # Its position was taken away by hand, as the messages below ask for.
            self._keep(self.folder, anew=True)
            return Known.ALL
        # Releases before 0.60.0 did not write the place down.
        unnamed = self.kept[0] if self.kept[0].place is None else None
        written = self._written_until(unnamed) if unnamed is not None else []
        if unnamed is not None and written and all(map(self.is_here, written)):
            return self.go_on_from(unnamed, written[0])
        if self._is_new(unnamed is not None, written):
            return self._start_anew(unnamed is not None)
        return self._go_on_unproven(unnamed or _newest(self.kept))

    def one_for_every_place(self) -> Known:
        """Before FLUID 0.8. Says when the run goes on into another place than the last one."""
        self._keep("")
        own = next((p for p in self.kept if not p.folder), None)
        if own is None:
            return Known.ALL
        written = self._written_until(own)
        last = own.place or next(iter(written), None)
        if last is None:
            # An older position without a record: only an empty place shows that it is a new one.
            if self._is_new(True, []):
                self._say_other_place(None)
        elif self.is_here(last):
            if self.place.spelled(last) == self.place.name:
                self._say_if_gone("")
        elif not self._each_run_has_its_own(written):
            self._say_other_place(last)
        return Known.ALL

    # ── whose a position is ─────────────────────────────────────────────
    def is_here(self, name: str) -> bool:
        return undated(self.place.spelled(name)) == undated(self.place.name)

    def _is_new(self, unnamed: bool, written: Sequence[str]) -> bool:
        """Whether this place surely has none of the rows. ``unnamed``: there is a position that
        can be the one of any place, and the runs up to it wrote to ``written``."""
        if self.place.has_rows is None:
            return not unnamed
        if unnamed and undated(self.place.name) != self.place.name:
            # The place of a date is empty before each run. That shows something only where no
            # earlier run wrote to the place of another date.
            if not written or any(map(self.is_here, written)):
                return False
        return self.place.has_rows() is False

    def _each_run_has_its_own(self, written: Sequence[str]) -> bool:
        """Whether the last runs wrote to a place each that differs in the run's number alone, so
        that this is how it is meant."""
        places = {self.place.name, *map(self.place.spelled, written[:3])}
        return len(places) == 4 and len({_RUN.sub("#", place) for place in places}) == 1

    def _written_until(self, position: KeptPosition) -> List[str]:
        """Where the runs on record that can have reached ``position`` put the rows, the newest
        first. A run that started later found no new row, so its place says nothing."""
        records = self.store.list_runs(self.product, self.build, limit=sys.maxsize)
        return places_written(records, self.stream, until=position.cursor.updated_at)

    # ── what the run does ───────────────────────────────────────────────
    def _keep(self, folder: str, **how: Any) -> None:
        key = (self.product, self.build, self.stream)
        self.store.keep_position_in(*key, folder, self.place.name, self.environment, **how)

    def go_on_from(self, position: KeptPosition, last: str) -> Known:
        """``position`` is the one of this place. The run that reached it wrote to ``last``."""
        self._keep(position.folder)
        if self.place.spelled(last) == self.place.name:
            self._say_if_gone(position.folder)
            return Known.ALL
        if position.place is not None and position.environment != self.environment:
            self._say_another_date(position, last)
        return Known.ANOTHER_DATE

    def _go_on_unproven(self, position: KeptPosition) -> Known:
        self._keep(self.folder, instead=position.cursor)
        LOG.warning(
            "acquisition.position.not_proven stream=%s: nothing shows how far the rows in %s go. "
            "This run goes on from the last position of the build, as releases before 0.60.0 did, "
            "and keeps it for this place. Rows can be missing there, or come twice. To have each "
            "row once, %s",
            self.stream,
            excerpt(self.place.name),
            self._how_to_start_anew(self.folder),
        )
        return Known.NOTHING

    def _start_anew(self, unnamed: bool) -> Known:
        self._keep(self.folder, anew=True)
        # The first load of an environment is what somebody asked for. Any other can be a mistake.
        expected = not unnamed and self.environment not in {p.environment for p in self.kept}
        hint = (
            " For a path that is another one in each run, put the date of the run in it, written "
            "as 2027-01-31, such as {{ env.RUN_DATE }}: then only the new rows go there."
        )
        LOG.log(
            logging.INFO if expected else logging.WARNING,
            "acquisition.position.starts_anew stream=%s: this is the first load into %s, so the "
            "run reads the whole source. The position of the other place stays as it is.%s",
            self.stream,
            excerpt(self.place.name),
            "" if expected else hint,
        )
        return Known.ALL

    # ── what it says ────────────────────────────────────────────────────
    def _how_to_start_anew(self, folder: str) -> str:
        inside = f"{PLACES_FOLDER}/{folder}/" if folder else ""
        return (
            f"empty it, delete the file .fluid/runs/{self.product}/{self.build}/{inside}cursors/"
            f"{self.stream}.json beside the contract (only the file, not its folder) and run "
            "again: that run reads the whole source."
        )

    def _say_another_date(self, position: KeptPosition, last: str) -> None:
        """One environment goes on where another one was. That is right for one pipeline that is
        run with and without ``--env``, and wrong for two that have a year in their names."""
        LOG.warning(
            "acquisition.position.another_date stream=%s: the last run, %s, wrote to %s, and this "
            "one writes to %s. The two differ only in a date, so they count as one place, and only "
            "newer rows are loaded. If they are two, give one of them another name. To load every "
            "row here, %s",
            self.stream,
            f"for {position.environment}" if position.environment else "without --env",
            excerpt(last),
            excerpt(self.place.name),
            self._how_to_start_anew(position.folder),
        )

    def _say_if_gone(self, folder: str) -> None:
        if self.place.is_gone():
            LOG.warning(
                "acquisition.position.file_gone stream=%s: the file an earlier run wrote, %s, is "
                "not there. This run goes on from its position, so only newer rows are loaded. To "
                "have all of them, %s",
                self.stream,
                excerpt(self.place.name),
                self._how_to_start_anew(folder),
            )

    def _say_other_place(self, last: Optional[str]) -> None:
        LOG.warning(
            "acquisition.position.other_place stream=%s: %s. The build has one position for every "
            "place, so only the rows that came after its last load arrive in %s. To have all of "
            "them there, %s To load two environments, give each a folder of its own, such as a "
            "second checkout. From FLUID 0.8 on, each place has a position of its own.",
            self.stream,
            (
                f"the last run wrote to {excerpt(last)}"
                if last is not None
                else "this place holds no rows yet, and the build has a position already"
            ),
            excerpt(self.place.name),
            self._how_to_start_anew(""),
        )


def _newest(positions: Sequence[KeptPosition]) -> KeptPosition:
    return max(positions, key=lambda position: position.cursor.updated_at)


_DAY_OF = r"(?:0[1-9]|[12]\d|3[01])"
_MONTH = r"(?:0[1-9]|1[0-2])"
_YEAR = r"(?:19|20)\d\d"
_HOUR, _SIXTY = r"(?:[01]\d|2[0-3])", r"[0-5]\d"
_TIME = (
    rf"(?:T{_HOUR}(?:[-_.:]?{_SIXTY}){{0,2}}|[-_ ]{_HOUR}(?:[-_.:]?{_SIXTY}){{1,2}})"
    r"(?:[.,]\d{1,9})?(?:Z|[+-]\d\d:?\d\d)?"
)
#: A date in the name of a place. A number alone, such as 2001 or 200101, can be the one of a
#: store, and then two stores would share a position without a word.
_DATE = re.compile(
    "|".join(
        (
            rf"(?<!\d){_YEAR}{_MONTH}{_DAY_OF}(?:{_HOUR}(?:{_SIXTY}){{0,2}}|{_TIME})?(?!\d)",
            rf"(?<!\d){_YEAR}([-_.]){_MONTH}\1{_DAY_OF}(?:{_TIME})?(?!\d)",
            rf"(?<!\d){_DAY_OF}([-_.]){_MONTH}\2{_YEAR}(?!\d)",
            rf"(?<![^/]){_YEAR}/{_MONTH}(?:/{_DAY_OF}(?:/{_HOUR})?)?(?![^/])",
            rf"(?<!\d){_YEAR}-(?:{_MONTH}|[WQ]\d{{1,2}})(?!\d)",
            r"(?<![^\W_])(?:year|month|week|day|hour|minute)=\d{1,4}(?!\d)",
        )
    )
)
#: What a run can be called: a number, or a long one in hexadecimal digits.
_RUN = re.compile(r"[0-9A-Fa-f]{8,}(?:-[0-9A-Fa-f]{4,})*|\d+")


def undated(name: str) -> str:
    """``name`` with a sign in the place of each date: what places that differ only in a date
    have in common."""
    return _DATE.sub("#", name)


#: The members of a location that say which table or file it is, not how to reach it.
_NAMING = (
    "host",
    "uri",
    "baseUrl",
    "account",
    "project",
    "workspace",
    "workgroup",
    "environment_id",
    "kafka_cluster_id",
    "catalog",
    "glue_database",
    "external_schema",
    "database",
    "dataset",
    "namespace",
    "branch",
    "schema",
    "bucket",
    "path",
    "table",
    "topic",
    "stream",
)
#: The platforms that read a name without quotes in any case. BigQuery does not.
_FOLDS_NAMES = frozenset({"snowflake", "databricks", "redshift", "postgres", "aws"})


def place_of(binding: Mapping[str, Any]) -> str:
    """One spelling of the place of ``binding``, for an engine whose run record does not name it.
    It holds no credential and no query of a URL."""
    from fluid_build.iac.provider_match import canonical_cloud
    from fluid_build.observability.secret_redactor import redact_value

    platform_written = str(binding.get("platform") or "local").strip().lower()
    platform = canonical_cloud(platform_written) or platform_written
    written = binding.get("location")
    location: Mapping[str, Any] = written if isinstance(written, Mapping) else {}
    parts = []
    for name in _NAMING:
        value = str(location.get(name) or "").strip()
        if name == "host":
            value = value.rpartition("@")[2]  # who logs in there is before it
        value = str(redact_value(re.sub(r"^([^/]*//)[^/]*@", r"\1", value)))
        if name in ("path", "uri", "baseUrl"):
            value = value.split("?", 1)[0].rstrip("/")
        elif platform in _FOLDS_NAMES:
            value = value.casefold()
        if value:
            parts.append(f"{name}={value}")
    return f"{platform}: {', '.join(parts)}"
