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
written beside it, the run records, or a look at the place. Where nothing does, the run goes on as
releases before 0.60.0 did, and says how to start anew.

A place without rows gets all of them, as dbt builds an incremental model whole where its table
does not exist (https://docs.getdbt.com/docs/build/incremental-models). A place with rows and no
position of its own, as after a full refresh or where the folder ``.fluid`` was not kept, would get
every row a second time. From 0.8 on the run goes on after the greatest value there
(``duckdb/_rows_alone.py``); before that it says so. That value says nothing where several builds
fill one place, since it can be the one of another build. There the run records say how many rows
each build has landed since the place was last written anew. Where those of the others are all the
rows that are there, this is the first load of the build, and it brings all of its rows; where rows
are left that can be its own, a run without a position stops. Meltano keeps the state
of a pipeline by the name of the environment (https://docs.meltano.com/guide/integration); here
the name does not count, because it does not say whether two environments share a place.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
import re
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from fluid_build._schema_versions import from_08_on
from fluid_build.util.contract import get_builds
from fluid_build.util.excerpt import excerpt

from ._acquisition_destination import Landing, landings
from ._state import FileStateStore, KeptPosition

LOG = logging.getLogger("fluid.build_runners._position")

_ENVIRONMENT: ContextVar[Optional[str]] = ContextVar("position_environment", default=None)

#: Below ``.fluid/runs``, where a message asks to move the state of a build that is no more.
_ASIDE = "gone/"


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
    #: Whether it holds rows, on any date for a name with a date, ``None`` when a look at it fails.
    #: ``None`` instead of a function where nobody can look. Asked only where it decides.
    holds: Optional[Callable[[], Optional[bool]]] = None
    #: The same spelling for the name that an earlier run wrote down.
    spelled: Callable[[str], str] = str
    #: Whether it is a file of this machine that is not there.
    is_gone: Callable[[], bool] = lambda: False
    #: How many rows it holds, on any date, ``None`` when nobody can say. Asked only where it
    #: decides, and no function where the answer would read every file of a bucket.
    count: Callable[[], Optional[int]] = lambda: None
    #: Whether a load adds its rows to the ones that are there. An object in a bucket is replaced.
    adds: bool = True
    #: The ids of the other builds in the contract that write there.
    beside: Callable[[], List[str]] = list


class NoPosition(RuntimeError):
    """Nothing shows how far the rows in the place go, and the run has to stop before it writes."""


class UnreadablePosition(NoPosition):
    """The file of a position is damaged, and nobody can look which rows are in the place."""


class Known(Enum):
    """What a run knows of its place: whether it holds only what the position has reached."""

    #: The last run wrote here, or this one reads the whole source, or the contract has one
    #: position for every place.
    ALL = "all"
    #: The last run wrote to the place of another date. Somebody else can have written to this one.
    ANOTHER_DATE = "another date"
    #: Nothing shows whose the position is.
    NOTHING = "nothing"
    #: It holds rows, and there is no position for them.
    ROWS_ALONE = "rows alone"
    #: The same, and they are the rows of a full refresh: all that the source had then.
    REFRESHED = "refreshed"


def holds_rows_of_others_alone(ctx: Any, stream: str, place: Place) -> bool:
    """Whether the run records show that every row in ``place`` is another build's."""
    if not isinstance(ctx.state_store, FileStateStore):
        return False
    return _Choice(ctx, stream, place).are_rows_of_others_alone()


def settle(ctx: Any, stream: str, place: Place) -> Known:
    """Choose the position that ``stream`` goes on from, and where this run keeps it. What an
    operator has to know, that rows may be left out or that the whole source is read, is logged.
    Raises :class:`NoPosition`."""
    if not isinstance(ctx.state_store, FileStateStore):
        return Known.ALL
    choice = _Choice(ctx, stream, place)
    here = [p for p in choice.kept if p.place and choice.is_here(p.place)]
    if here:
        newest = _newest(here)
        return choice.go_on_from(newest, str(newest.place))
    choice.see_to_an_unreadable_one()
    return choice.by_place() if choice.from_08 else choice.one_for_every_place()


class _Choice:
    """The choice for one stream of one run."""

    def __init__(self, ctx: Any, stream: str, place: Place) -> None:
        self.store: FileStateStore = ctx.state_store
        self.product, self.build, self.stream = ctx.product_id, ctx.build_id, stream
        self.place, self.environment, self.run = place, _ENVIRONMENT.get(), str(ctx.run_id)
        self.from_08 = from_08_on(ctx.contract.get("fluidVersion"))
        builds = (build for build in get_builds(ctx.contract) if isinstance(build, Mapping))
        self.builds = {str(build.get("id")) for build in builds}
        key = json.dumps([stream, undated(place.name)])
        self.folder = hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:16]
        # A Meltano build into a local file leaves an empty position: nothing to go on from.
        everything = self.store.positions(self.product, self.build, stream, self.folder)
        self.kept = [p for p in everything if p.cursor.value not in (None, "", {})]
        self._is_here: Dict[str, bool] = {}

    def see_to_an_unreadable_one(self) -> None:
        """A file that is there and holds no position is not one that was taken away by hand. Read
        as if it were, the run would load the whole source again. Where a look at the place shows
        how far its rows go, the run does not need the file. Before FLUID 0.8 a file that is no
        JSON counts as none, as it always did, and one that is JSON without a position stopped
        every run."""
        folders = [self.folder, ""] if self.from_08 else [""]
        ask = (self.product, self.build, self.stream)
        folder = next((f for f in folders if self.store.is_unreadable(*ask, f)), None)
        if folder is None or (self.from_08 and self.place.holds is not None):
            return
        if not self.from_08 and self.store.get_cursor(*ask) is not None:
            return  # only too long for the list of every place
        what = (
            f"the position of stream {self.stream} cannot be read: the file "
            f"{self.store.position_file(*ask, folder)} beside the contract is damaged or too long"
        )
        if self.from_08 or self.store.is_another_json(*ask, folder):
            raise UnreadablePosition(
                f"{what}. Nothing was loaded, because the whole source would be added to the rows "
                f"in {excerpt(self.place.name)} again. Put back a copy of the file. Without one, "
                f"{self._how_to_start_anew(folder)}"
            )
        LOG.warning("acquisition.position.unreadable stream=%s: %s.", self.stream, what)

    # ── the two rules, when no position names this place ────────────────
    def by_place(self) -> Known:
        """From FLUID 0.8 on."""
        if not self.kept:
            # The first load of the build: its position goes where every release looks for it.
            return self.without_a_position("")
        if self.store.has_place(self.product, self.build, self.folder):
            # Its position was taken away by hand, as the messages below ask for.
            return self.without_a_position(self.folder)
        # Releases before 0.60.0 did not write the place down.
        unnamed = self.kept[0] if self.kept[0].place is None else None
        written = self._written_until(unnamed) if unnamed is not None else []
        if unnamed is not None and written and all(map(self.is_here, written)):
            return self.go_on_from(unnamed, written[0])
        if self._holds_rows_already():
            return self.without_a_position(self.folder)
        if self._is_new(unnamed is not None):
            return self._start_anew(unnamed is not None)
        return self._go_on_unproven(unnamed or _newest(self.kept), self.folder)

    def one_for_every_place(self) -> Known:
        """Before FLUID 0.8. Says when the run goes on into another place than the last one."""
        self._keep("")
        own = next((p for p in self.kept if not p.folder), None)
        if own is None:
            rows = self._holds_rows_already()
            if rows and self.are_rows_of_others_alone():
                self._say_first_beside()
            elif rows is not False:
                self._say_rows_twice()
            return Known.ALL
        written = self._written_until(own)
        last = own.place or next(iter(written), None)
        if last is None:
            # An older position without a record: only an empty place shows that it is a new one.
            if self._is_new(unnamed=True):
                self._say_other_place(None)
        elif self.is_here(last):
            return self.go_on_from(own, last)
        elif not self._each_run_has_its_own(written):
            self._say_other_place(last)
        return Known.ALL

    # ── whose a position is ─────────────────────────────────────────────
    def is_here(self, name: str) -> bool:
        if name not in self._is_here:
            self._is_here[name] = undated(self.place.spelled(name)) == undated(self.place.name)
        return self._is_here[name]

    def _is_new(self, unnamed: bool) -> bool:
        """Whether this place surely has none of the rows, on any date. ``unnamed``: there is a
        position that can be the one of any place."""
        if self.place.holds is None:
            return not unnamed
        return self.place.holds() is False

    def _each_run_has_its_own(self, written: Sequence[str]) -> bool:
        """Whether the last runs wrote to a place each that differs in the run's number alone, so
        that this is how it is meant."""
        places = {self.place.name, *map(self.place.spelled, written[:3])}
        return len(places) == 4 and len({_RUN.sub("#", place) for place in places}) == 1

    def _written_until(self, position: KeptPosition) -> List[str]:
        """Where the runs on record that can have reached ``position`` put the rows, the newest
        first. A run that started later found no new row, so its place says nothing."""
        until = position.cursor.updated_at
        return [landing.place for landing in self._landings(None) if landing.started_at <= until]

    def _written_anew_after(self, position: KeptPosition) -> Optional[str]:
        """The build whose full refresh wrote this place after the run that reached ``position``,
        ``""`` for this one: then the rows there are its rows, and the position is not theirs.
        ``None`` when there is none."""
        since = position.cursor.updated_at
        # Asked in every run, so only what is newer than the position is read.
        beside = _landings_beside(
            self.store, self.product, self.build, self.run, after=position.run
        )
        for name, landed in (("", self._landings(since)), *beside):
            for landing in landed:
                # A full refresh writes the file of one date. Another build's counts where that is
                # the very file of this run.
                if name and self.place.spelled(landing.place) != self.place.name:
                    continue
                # The ids of runs sort by their time, more finely than the clock of a position.
                # Only the time is there for one that a release before 0.60.0 reached.
                after = landing.run > position.run if position.run else landing.started_at >= since
                if after and landing.mode == "full_refresh" and self.is_here(landing.place):
                    return name
        return None

    def _landings(self, since: Optional[str]) -> List[Landing]:
        """The runs on record that landed the stream, the newest first: all, or at least those
        that started at ``since`` or later."""
        limit = 32 if since is not None else sys.maxsize
        while True:
            records = self.store.list_runs(self.product, self.build, limit=limit)
            oldest = records[-1].get("started_at") if records else None
            if len(records) < limit or str(oldest or "") < str(since):
                return landings(records, self.stream)
            limit *= 8

    def _has_a_date(self) -> bool:
        return undated(self.place.name) != self.place.name

    @functools.cached_property
    def _beside(self) -> List[Tuple[str, List[Landing]]]:
        return _landings_beside(self.store, self.product, self.build, self.run)

    @functools.cached_property
    def _landed(self) -> List[Tuple[str, Landing]]:
        """The runs on record whose rows can be in this place, the oldest first, each with the
        name of its build: ``""`` for this one, and for one in another product with the product in
        front. A full refresh, whosever it is, wrote the place anew, so what came before it is
        gone. A run without a row is left out."""
        found = [("", landing) for landing in self._landings(None)]
        found += [(name, landing) for name, landed in self._beside for landing in landed]
        here = [each for each in found if self.is_here(each[1].place)]
        here.sort(key=lambda each: each[1].run)
        if not self._has_a_date():
            anew = [at for at, (_, landing) in enumerate(here) if landing.mode == "full_refresh"]
            here = here[anew[-1] :] if anew else here
        return [(name, landing) for name, landing in here if landing.rows != 0]

    @functools.cached_property
    def _builds_here(self) -> List[str]:
        """The builds that have rows in this place by the run records, ``""`` for this one."""
        return sorted({name for name, _ in self._landed})

    def _is_in_no_contract(self, build: str) -> bool:
        """Whether ``build`` can be this one under the name that it had before."""
        return bool(build) and "/" not in build and build not in self.builds

    @functools.cached_property
    def _gone(self) -> List[str]:
        """The builds with rows here that the contract has no more."""
        return [name for name in self._builds_here if self._is_in_no_contract(name)]

    @functools.cached_property
    def _gone_for_good(self) -> List[str]:
        """The names of the builds whose rows nobody can bring back."""
        aside = (name.removeprefix(_ASIDE) for name in self._builds_here if name.startswith(_ASIDE))
        return sorted({*self._gone, *aside})

    @functools.cached_property
    def _others(self) -> List[str]:
        """The other builds that fill this place: the ones that have rows there, and the ones that
        the contract lets write there."""
        here = {name for name in self._builds_here if name} - set(self._gone)
        return sorted({*here, *self.place.beside()})

    def are_rows_of_others_alone(self) -> bool:
        """Whether the run records show that every row in this place is another build's: this one
        has landed none, no build is gone that can be this one under another name, and there are
        no more rows than the others have landed. More of them can be rows of this build whose
        records are lost."""
        if not self._landed or "" in self._builds_here or self._gone:
            return False
        landed = [landing.rows for _, landing in self._landed]
        if None in landed:
            return True
        there = self.place.count()
        return there is None or there <= sum(rows or 0 for rows in landed)

    def _holds_rows_already(self) -> Optional[bool]:
        """Whether rows are there that this run would add its own to, ``None`` when a look at the
        place fails."""
        return self.place.holds() if self.place.adds and self.place.holds else False

    # ── what the run does ───────────────────────────────────────────────
    def _keep(self, folder: str, **how: Any) -> None:
        key = (self.product, self.build, self.stream)
        self.store.keep_position_in(
            *key, folder, self.place.name, self.environment, run=self.run, **how
        )

    def without_a_position(self, folder: str) -> Known:
        """The run has none for this place, and keeps the one it reaches in ``folder``."""
        self._keep(folder, anew=True)
        rows = self._holds_rows_already()
        if rows is None:
            self._say_rows_twice()
        if not rows:
            return Known.ALL
        if self.are_rows_of_others_alone():
            self._say_first_beside()
            return Known.ALL
        if self._landed:
            name, newest = self._landed[-1]
            if not name and newest.mode == "full_refresh":
                return Known.REFRESHED
        if self._others:
            raise NoPosition(
                f"{excerpt(self.place.name)} holds rows, and no position is kept for stream "
                f"{self.stream} of build {self.build}. This run would add every row again. The "
                "greatest value there does not say where to go on, because "
                f"{_listed(self._others)} {_fills(self._others)} the place too. Nothing was "
                f"loaded. {self._way_out(folder)}"
            )
        return Known.ROWS_ALONE

    def _after_an_older_release(self, position: KeptPosition) -> Optional[Known]:
        """What the run does where a release before 0.60.0 has loaded since ``position`` was
        reached, else ``None``. That release knows the build's own position alone and moved it, so
        there can be rows here that ``position`` does not know of."""
        moved = next((p for p in self.kept if not p.folder and p.place is None), None)
        since = position.cursor.updated_at
        if moved is None or not position.folder or moved.cursor.updated_at < since:
            return None
        until = moved.cursor.updated_at
        newest = next((x for x in self._landings(since) if x.started_at <= until), None)
        if newest is not None:
            if newest.run > position.run and self.is_here(newest.place):
                return self.without_a_position(position.folder)
            return None
        if until == since:
            return None
        if self.place.holds is None:
            return self._go_on_unproven(moved, position.folder)
        return self.without_a_position(position.folder)

    def go_on_from(self, position: KeptPosition, last: str) -> Known:
        """``position`` is the one of this place. The run that reached it wrote to ``last``."""
        known = self._after_an_older_release(position) if self.from_08 else None
        if known is not None:
            return known
        refreshed = self._written_anew_after(position)
        if refreshed is not None:
            # On other dates there can be rows of this build still: nobody knows which are gone.
            if self.from_08 and not (refreshed and self._has_a_date()):
                return self.without_a_position(position.folder)
            self._say_refreshed(position.folder, refreshed)
        unproven = position.place is None and self._can_be_of_another_build()
        if unproven:
            self._say_of_every_build(position.folder)
        self._keep(position.folder, unproven=unproven)
        if self.place.spelled(last) == self.place.name:
            self._say_if_gone(position.folder)
            return Known.ALL
        if position.place is not None and position.environment != self.environment:
            self._say_another_date(position, last)
        return Known.ANOTHER_DATE

    def _go_on_unproven(self, position: KeptPosition, folder: str) -> Known:
        self._keep(folder, instead=position.cursor, anew=True)
        LOG.warning(
            "acquisition.position.not_proven stream=%s: nothing shows how far the rows in %s go. "
            "This run goes on from the last position of the build, as releases before 0.60.0 did, "
            "and keeps it for this place. Rows can be missing there, or come twice. To have each "
            "row once, %s",
            self.stream,
            excerpt(self.place.name),
            self._how_to_start_anew(folder),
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
    def _positions_of(self, build: str) -> List[KeptPosition]:
        product, _, name = build.rpartition("/")
        with contextlib.suppress(ValueError, OSError):  # a link that leads out of the store
            return self.store.positions(product or self.product, name, self.stream, self.folder)
        return []

    def _has_a_position_here(self, builds: Sequence[str]) -> bool:
        """Whether one of ``builds`` has a position that its next run into this place can go on
        from."""
        return any(
            position.place is None or self.is_here(position.place)
            for build in builds
            for position in self._positions_of(build)
        )

    def _places_elsewhere(self, builds: Sequence[str]) -> List[str]:
        """The other places that ``builds`` have a position for."""
        kept = (position.place for build in builds for position in self._positions_of(build))
        return sorted({place for place in kept if place and not self.is_here(place)})

    def _folder_of(self, build: str) -> str:
        """Where the state of ``build`` is, beside the contract."""
        return f".fluid/runs/{build if '/' in build else f'{self.product}/{build}'}"

    def _way_out(self, folder: str) -> str:
        """What to do where the rows in the place can be this build's or another's."""
        if not self._gone:
            return (
                "Bring back the folder .fluid, if the one of the last runs was lost. Else "
                f"{self._how_to_start_anew(folder)}"
            )
        own, gone = self._folder_of(self.build), self._gone
        before = " or ".join(map(self._folder_of, gone))
        aside = [f"{self._folder_of(name)} to .fluid/runs/{_ASIDE}{name}" for name in gone]
        whose, which = ("their", ", the one it was,") if len(gone) > 1 else ("its", "")
        return (
            f"The contract has no build {_listed(gone)} any more, and {whose} rows are there. If "
            f"this build is {' or '.join(gone)} under a new name, delete the folder {own} beside "
            f"the contract, rename {before}{which} to {own} and run again: the run goes on from "
            "its position. Only if this build is a new one, which never had another name, move "
            f"{_listed(aside)} and run again: the run reads its whole source, and rows that are "
            "there already would come twice."
        )

    def _how_to_start_anew(self, folder: str) -> str:
        dated = self._has_a_date()
        file = self.store.position_file(self.product, self.build, self.stream, folder)
        if self._others:
            # Their rows go too, and their positions would not bring them back. Without the
            # records, each of them has its first load again. So has this one without those of a
            # build that is gone.
            builds = [self.build, *(name for name in self._others if not name.startswith(_ASIDE))]
            way = f"empty it{' on every date' if dated else ''}"
            elsewhere: List[str] = []
            # Before FLUID 0.8 this very run goes on, and leaves a record and a position.
            if self._landed or not self.from_08 or self._has_a_position_here(builds):
                named = dict.fromkeys((*builds, *self._others, *self._gone))
                folders = [self._folder_of(name) for name in named]
                way += f", delete the folders {_listed(folders)} beside the contract"
                elsewhere = self._places_elsewhere(builds)
            way += (
                f" and run each of these builds again: {_listed(builds)}. Each of them reads its "
                "whole source then."
            )
            if self._gone_for_good:
                way += f" The rows of {_listed(self._gone_for_good)} do not come back."
            if elsewhere:
                shown = _listed([excerpt(name) for name in elsewhere])
                way += (
                    f" These folders hold the positions of {shown} too: empty that as well, and "
                    "load it again, or its rows come twice."
                )
            return way
        return (
            f"empty it{' on every date' if dated else ''}, delete the file {file} beside the "
            "contract (only the file, not its folder) and run again: that run reads the whole "
            "source."
        )

    def _say_another_date(self, position: KeptPosition, last: str) -> None:
        """One environment goes on where another one was. That is right for one pipeline that is
        run with and without ``--env``, and wrong for two that have a date in their names."""
        LOG.warning(
            "acquisition.position.another_date stream=%s: the last run, %s, wrote to %s, and this "
            "one writes to %s. The two differ only in a date, so they count as one place, and only "
            "newer rows are loaded. If they are two, give one of them another name: then each gets "
            "every row.",
            self.stream,
            f"for {position.environment}" if position.environment else "without --env",
            excerpt(last),
            excerpt(self.place.name),
        )

    def _say_rows_twice(self) -> None:
        way_out = (
            f". {_listed(self._others)} {_fills(self._others)} the place too: to have each row "
            f"once, {self._how_to_start_anew('')}"
            if self._others
            else ", or empty the place before this run."
        )
        LOG.warning(
            "acquisition.position.none_kept stream=%s: no position is kept for %s, and it holds "
            "rows already or could not be looked at. This run reads the whole source and adds it, "
            "so rows can be there twice. Keep the folder .fluid beside the contract from one run "
            "to the next%s",
            self.stream,
            excerpt(self.place.name),
            way_out,
        )

    def _say_first_beside(self) -> None:
        """The first load of a build into a place that others fill. That is how it is meant, for
        builds of one contract. Another product can be this one under the id it had before."""
        landed = self._builds_here
        strange = [name for name in landed if "/" in name and not name.startswith(_ASIDE)]
        # Without a run on record, this can be one whose state was lost.
        unknown = not self.kept and not self._landings(None)
        doubt = ""
        if strange:
            are = "are" if len(strange) > 1 else "is"
            doubt = (
                f" If {_listed(strange)} {are} this product under the id it had before, rows come "
                "twice."
            )
        elif unknown:
            doubt = (
                f" There is no run of it on record: if it had rows there before, and its folder "
                f"{self._folder_of(self.build)} was lost, they come twice."
            )
        LOG.log(
            logging.WARNING if doubt else logging.INFO,
            "acquisition.position.first_beside stream=%s: the rows in %s came from %s. This build "
            "has landed none there yet, so the run reads its whole source and adds it.%s",
            self.stream,
            excerpt(self.place.name),
            _listed(landed),
            doubt,
        )

    def _say_refreshed(self, folder: str, whose: str) -> None:
        if whose:
            LOG.warning(
                "acquisition.position.replaced_since stream=%s: a full refresh of %s wrote %s anew "
                "after this position was reached, so the rows that this build had there are gone. "
                "This run goes on from the position and does not bring them back. To have each row "
                "once, %s",
                self.stream,
                whose,
                excerpt(self.place.name),
                self._how_to_start_anew(folder),
            )
            return
        LOG.warning(
            "acquisition.position.refreshed_since stream=%s: a full refresh wrote %s after this "
            "position was reached. This run goes on from the position, so rows can come twice or "
            "be left out. To have each row once, %s",
            self.stream,
            excerpt(self.place.name),
            self._how_to_start_anew(folder),
        )

    def _can_be_of_another_build(self) -> bool:
        """Whether a position that a release before 0.60.0 kept can be the one of another build:
        for a place that can be looked at, it took the greatest value of every row there."""
        return self.place.holds is not None and any(self._builds_here)

    def _say_of_every_build(self, folder: str) -> None:
        """Before FLUID 0.8 the run goes on, and each one says so until the build has landed rows
        of its own. From then on the run stops: it would leave rows out without an end."""
        others = [name for name in self._builds_here if name]
        what = (
            "the release that kept the position of this build took the greatest value in the whole "
            f"of {excerpt(self.place.name)}, where the rows of {_listed(others)} are too. Rows of "
            "this build with a lower value can be missing there, and would not come"
        )
        if self.from_08:
            raise NoPosition(
                f"{what}. Nothing was loaded. To have each row once, "
                f"{self._how_to_start_anew(folder)}"
            )
        LOG.warning(
            "acquisition.position.of_every_build stream=%s: %s. To have each row once, %s",
            self.stream,
            what,
            self._how_to_start_anew(folder),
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


@functools.lru_cache(maxsize=4)
def _landings_beside(
    store: FileStateStore, product: str, build: str, run: str, after: str = ""
) -> List[Tuple[str, List[Landing]]]:
    """The landings of each other build whose state is in ``store``, the newest first, with the
    name of the build; of one in another product with the product in front. Only those of runs
    that are newer than ``after``. Read once for all the streams of a ``run``."""
    found = []
    for folder in sorted(store.root.glob("runs/*/*")):
        whose, name = folder.parent.name, folder.name
        if (whose, name) == (product, build):
            continue
        with contextlib.suppress(ValueError, OSError):  # a link that leads out of the store
            landed = landings(store.list_runs(whose, name, sys.maxsize, after), None)
            found.append((name if whose == product else f"{whose}/{name}", landed))
    return found


def _listed(names: Sequence[str]) -> str:
    """``a``, ``a and b`` or ``a, b and c``."""
    *front, last = names
    return f"{', '.join(front)} and {last}" if front else last


def _fills(names: Sequence[str]) -> str:
    return "fill" if len(names) > 1 else "fills"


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


def any_date(name: str) -> str:
    """``name`` as a pattern that the same place has on every date, and maybe other places too."""
    return _DATE.sub("*", name)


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
