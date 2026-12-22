# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Publish the Parquet file a build runner landed for a local Iceberg expose.

A DuckDB acquisition build, a dbt build and a script build land a file at the path of the
expose they write and know nothing of the catalogue. The local provider publishes the file
of a SQL build into the table (``providers.local.iceberg_publish``); this module gives the
files these runners land the same publish, so a table the contract names is never left
unwritten behind a green run. Nothing here is a second writer: the actions come from
``planner.publish_action`` and run through ``LocalProvider`` (the same preflight, pairing
rule, identity stamp, run record and message as a SQL build's).

What this module adds is the proof that the file is this run's: a publish reads the file of
a runner only when the runner wrote it during the run (``LandedPublish.publish``). A file an
earlier run left, which a build that did nothing would leave in place, is never sent; the one
exception is an incremental run that reports it landed no rows, which has nothing to send. And
the path is confined as the output of a SQL build is: the file must resolve inside the
contract's directory, its workspace or a folder the operator allows, links followed, both before
the build runs and again before the file is read.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

# ``(inode, size, mtime_ns, ctime_ns)`` of a file, or ``None`` when there is none: compared,
# never read against a clock, so a file server whose clock differs from this machine's changes
# nothing. A copy that keeps the source's size and modification time still moves the inode
# change time.
Snapshot = Optional[Tuple[int, int, int, int]]


def _snapshot(path: str) -> Snapshot:
    try:
        stat = os.stat(path)
    except (OSError, ValueError):  # a path no file can have (an embedded NUL) names no file
        return None
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


@dataclass
class LandedPublish:
    """The publishes that follow one build's run, planned and preflighted before it."""

    provider: Any
    product_id: str
    build_id: str
    actions: List[Dict[str, Any]]
    #: Per publish: the expose id, the path as the contract names it, and the file as anchored.
    landings: List[Tuple[str, str, str]]
    #: Whether the build names the exposes it writes (``outputs``). One that does not is taken
    #: to write the contract's one expose beside other builds: it publishes when it changed
    #: the file, and is no failure when it did not.
    declared: bool = True
    #: The state of each file at the moment its build started (:meth:`arm`).
    before: Optional[Dict[str, Snapshot]] = None
    #: Where the contract may name a local file (``declaration_roots``).
    roots: Tuple[Any, ...] = ()
    #: The exposes, one for each landing, and the contract's directory (where publishes are
    #: recorded): a run that landed no rows is excused only for a table that holds the file.
    exposes: Tuple[Any, ...] = ()
    contract_dir: Optional[Path] = None

    @classmethod
    def plan(
        cls, contract: Mapping[str, Any], position: int, contract_dir: Path
    ) -> Optional["LandedPublish"]:
        """The publishes of the build at ``contract["builds"][position]``, or ``None`` when
        its runner lands no local Iceberg expose.

        ``contract`` is the contract as written: a publish judges its variables by what the
        contract names. Nothing has run yet, so a refusal here (a binding the writer cannot
        publish, a runner that lands no file, a catalogue that is not reachable or not
        allowed) stops the build before it writes anything.

        Raises:
            FluidUserError: ``local_iceberg_unsupported``, as validate and plan say it.
        """
        # Function-local: the local provider and its planner are off the cold path.
        from fluid_build.providers._duckdb_sandbox import confine_declared, declaration_roots
        from fluid_build.providers.local import planner
        from fluid_build.providers.local.iceberg_publish import (
            landing_file,
            local_refusals,
            publish_record_build_id,
        )
        from fluid_build.providers.local.local import LocalProvider
        from fluid_build.util.binding_paths import resolve_binding_path

        builds = contract.get("builds") or []
        if not 0 <= position < len(builds) or not isinstance(builds[position], Mapping):
            return None
        build = builds[position]
        unlanded = [item for item in planner.runner_landing_refusals(contract) if item[2] is build]
        if unlanded:
            raise planner.local_iceberg_landing_error(unlanded)
        exposes = planner.runner_landed_exposes(contract, build)
        if not exposes:
            return None
        refused = local_refusals(exposes)
        if refused:
            raise planner.local_iceberg_plan_error([(i, exposes[i]) for i, _problem in refused])

        build_id = str(build.get("id") or "build")
        key = publish_record_build_id(build_id)
        if any(isinstance(b, Mapping) and str(b.get("id")) == key for b in builds):
            from fluid_build._errors import doc_url

            raise planner.LocalPlanError(
                code="local_iceberg_unsupported",
                what=(
                    f"build {key!r} has the id of the folder that keeps the record of the "
                    f"publish of build {build_id!r}"
                ),
                why=(
                    "Both would write their records into one folder, and a check that reads "
                    "the newest record of a build would read the other's."
                ),
                fix=f"Rename build {key!r}.",
                doc=doc_url(),
                extras={"buildId": build_id},
            )
        roots = tuple(declaration_roots(contract_dir))
        actions: List[Dict[str, Any]] = []
        landings: List[Tuple[str, str, str]] = []
        for expose in exposes:
            named = landing_file(expose)
            source = str(resolve_binding_path(named, contract_dir))
            confine_declared(source, within=roots)  # refused: outside what the contract may name
            action = planner.publish_action(expose, source, contract=contract, build=build)
            # The runner's own record stays alone in its build's folder.
            action["payload"]["build_id"] = publish_record_build_id(build_id)
            action["payload"]["landed_by"] = {"build": build_id}
            actions.append(action)
            landings.append((str(expose.get("exposeId")), named, source))
        provider = LocalProvider(project="local", region="local", anchor_dir=contract_dir)
        provider.preflight_landed(actions)
        declared = isinstance(build.get("outputs"), list) and bool(build["outputs"])
        return cls(
            provider=provider,
            product_id=str(contract.get("id", "unknown")),
            build_id=build_id,
            actions=actions,
            landings=landings,
            declared=declared,
            roots=roots,
            exposes=tuple(exposes),
            contract_dir=contract_dir,
        )

    def arm(self) -> None:
        """Note the state of each file as its build starts: an earlier build of the same run may
        have landed it, and only what this build changes is this build's."""
        from ._acquisition_common import forget_landed

        forget_landed(self.product_id, self.build_id)
        self.before = {source: _snapshot(source) for _id, _named, source in self.landings}

    def _table_holds(self, index: int, source: str) -> bool:
        """Whether the newest recorded publish of this table succeeded and sent exactly
        ``source`` (``publish_state``, the one reader of those records): only then has a run
        that landed no rows nothing to send."""
        from fluid_build.providers.local.iceberg_publish import publish_state

        root = self.contract_dir or Path.cwd()
        return publish_state(self.exposes[index], root, source) is None

    def publish(self) -> None:
        """Publish each file the build wrote, once the build has run and succeeded.

        A file the build left as it was is no failure when an incremental run reports that
        it landed no rows: there is nothing new to send, and the table keeps its last publish.

        Raises:
            FluidUserError: ``local_iceberg_not_landed``, a file the build did not write
                during this run (nothing is published then, for any expose), or the
                sandbox's refusal of a path that resolves outside what the contract may name.
        """
        from fluid_build._console import cprint, literal_error_text, one_line
        from fluid_build._errors import doc_url
        from fluid_build.providers._duckdb_sandbox import confine_declared
        from fluid_build.providers.local.planner import LocalPlanError

        from ._acquisition_common import last_landed

        if self.before is None:
            raise RuntimeError("LandedPublish.publish() before arm(): no file state to compare")
        noted = last_landed(self.product_id, self.build_id)
        nothing_new = noted is not None and noted[0] == 0 and noted[1] != "full_refresh"
        written: List[int] = []
        for index, (expose_id, named, source) in enumerate(self.landings):
            after = _snapshot(source)
            if after is not None and after != self.before.get(source):
                written.append(index)
            elif nothing_new and self._table_holds(index, source):
                target = self.actions[index]["payload"]["target"]
                cprint(
                    literal_error_text(
                        f"   Build '{one_line(self.build_id)}' landed no new rows, so Iceberg table "
                        f"{one_line(target['namespace'])}.{one_line(target['table'])} keeps its last publish.",
                    )
                )
            elif self.declared:
                raise LocalPlanError(
                    code="local_iceberg_not_landed",
                    what=(
                        f"build {self.build_id!r} ran, but it did not write {named} in this "
                        "run, so nothing was published"
                    ),
                    why=(
                        f"The Iceberg table of expose {expose_id!r} is published from that "
                        "file, and a file an earlier run left there may be stale."
                    ),
                    fix=(
                        "Make the build write the file at binding.location.path, or correct "
                        "the path."
                    ),
                    doc=doc_url(),
                    extras={"exposeIds": [expose_id], "buildId": self.build_id},
                )
        # The path as it is now: the build may have swapped the file for a link. The path that
        # passes is the one that is read.
        sources = [confine_declared(self.landings[i][2], within=self.roots) for i in written]
        for index, checked in zip(written, sources, strict=True):
            self.actions[index]["payload"]["source"] = checked
        published: List[str] = []
        for index in written:
            try:
                (result,) = self.provider.publish_landed([self.actions[index]], sources)
            except Exception:
                if published:
                    cprint(
                        literal_error_text(
                            f"   Published before this failure: {one_line(', '.join(published))}.",
                        )
                    )
                raise
            published.append(str(result.get("table")))
