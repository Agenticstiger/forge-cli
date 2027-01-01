# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""File-backed state store + single-flight lock.

Layout::

    .fluid/runs/<product-id>/<build-id>/
      cursors/<stream>.json
      places/<place>/cursors/<stream>.json   ← from FLUID 0.8 on, for each other place
      watermarks/<stream>.json
      runs/<run-id>.json
      lock                     ← live lock file (PID + lease until)

All writes are atomic (temp + rename). Cursor / watermark / run-record
files are JSON; structure is documented in fluid_build.api.state.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import stat
import time
import uuid
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from pathlib import Path
from typing import Any, ContextManager, Dict, Iterator, List, Optional, Tuple

from fluid_build.api.state import Cursor, RunLock, StateStore, Watermark
from fluid_build.observability.secret_redactor import redact_value

from ._acquisition_common import utc_now_iso

DEFAULT_LEASE_SECONDS = 900  # 15 min

_LOG = logging.getLogger("fluid.build_runners._state")

#: A run record larger than this is not read: the records forge writes are a few kilobytes.
MAX_RECORD_BYTES = 4 << 20

#: Beside a build's ``cursors/``: one folder for each other place its rows go to, each with a
#: ``cursors/`` of its own (:mod:`._position`).
PLACES_FOLDER = "places"
#: How many of them are read. More is no product, it is somebody's experiment.
MAX_PLACES = 1000


@dataclass(frozen=True)
class KeptPosition:
    """A position of a stream as the store keeps it. ``folder`` is its folder in
    ``places/``, ``""`` for the build's own ``cursors/``. ``place`` is where the rows of the
    run that reached it went, ``environment`` the one it was for, and ``run`` its id. Releases
    before 0.60.0 wrote none of them down: then ``place`` is ``None``."""

    folder: str
    place: Optional[str]
    environment: Optional[str]
    run: str
    cursor: Cursor


@dataclass(frozen=True)
class _Keeping:
    """Where the position of one stream is read and written in this run."""

    folder: str
    place: str
    environment: Optional[str]
    run: str
    #: The position to go on from while the folder has none of its own.
    instead: Optional[Cursor]
    #: A position that is there does not count: the run goes on from ``instead``, and without one
    #: it reads the whole source.
    anew: bool
    #: The position that is there can be another build's. Until this build moves it, nothing is
    #: written beside it, as by the release that kept it, so that the next run can tell.
    unproven: bool = False


def _atomic_write_json(
    path: Path, payload: Dict[str, Any], *, default: Any = None, end: str = ""
) -> None:
    """Write ``payload`` beside ``path`` and move it into place, so a link at ``path`` is
    replaced and never written through."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp-{uuid.uuid4().hex}")
    tmp.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=default) + end, encoding="utf-8"
    )
    os.replace(tmp, path)


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _to_dict(obj: Any) -> Dict[str, Any]:
    if is_dataclass(obj):
        return asdict(obj)
    if isinstance(obj, dict):
        return obj
    raise TypeError(f"cannot serialize {type(obj).__name__}")


# Re-export from the typed-error catalog: same symbol, single class
# identity. Existing imports of ``LockHeldError`` keep resolving here.
from fluid_build._errors import LockHeldError  # noqa: E402,F401


class FileStateStore(StateStore):
    """Local filesystem implementation of ``api.StateStore``."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        #: By product, build and stream: :meth:`keep_position_in`.
        self._keeping: Dict[Tuple[str, str, str], _Keeping] = {}

    # ── path helpers ─────────────────────────────────────────────────────
    def _confine(self, candidate: Path) -> Path:
        """Assert ``candidate`` stays inside the state-store root after resolution.

        Belt-and-suspenders defence in depth: the runtime chokepoint
        (``build_runners.base.run_builds_from_args``) already validates
        ``contract.id`` / ``build.id`` against the shared identifier
        grammar before any path is created, so neither ``product_id`` nor
        ``build_id`` can carry ``..`` / a separator by the time they reach
        here. This guard is the second wall: if a future caller ever
        constructs a ``FileStateStore`` path from an unvalidated component
        (``product_id``, ``build_id``, ``stream``, ``run_id``), an escape
        is rejected here instead of writing outside the workspace.
        """
        root_resolved = self.root.resolve()
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            from fluid_build.build_runners._ids import IdentifierViolation

            raise IdentifierViolation(
                f"state path {resolved} escapes the state-store root {root_resolved}"
            ) from exc
        return resolved

    def _build_dir(self, product_id: str, build_id: str) -> Path:
        return self._confine(self.root / "runs" / product_id / build_id)

    def _cursor_path(
        self, product_id: str, build_id: str, stream: str, folder: Optional[str] = None
    ) -> Path:
        if folder is None:
            keeping = self._keeping.get((product_id, build_id, stream))
            folder = keeping.folder if keeping else ""
        base = self._build_dir(product_id, build_id)
        if folder:
            base = base / PLACES_FOLDER / folder
        return self._confine(base / "cursors" / f"{stream}.json")

    def _watermark_path(self, product_id: str, build_id: str, stream: str) -> Path:
        return self._confine(
            self._build_dir(product_id, build_id) / "watermarks" / f"{stream}.json"
        )

    def _run_record_path(self, product_id: str, build_id: str, run_id: str) -> Path:
        return self._confine(self._build_dir(product_id, build_id) / "runs" / f"{run_id}.json")

    def _lock_path(self, scope: str, resource_id: str) -> Path:
        # SECURITY (path traversal): ``scope`` / ``resource_id`` are
        # interpolated into the lock filename, so a value with a path
        # separator or ``..`` would escape the workspace. Route through the
        # same ``_confine`` backstop as every sibling helper
        # (``_build_dir`` / ``_cursor_path`` / ``_watermark_path`` /
        # ``_run_record_path``) so an unvalidated component is rejected here.
        return self._confine(self.root / "locks" / f"{scope}__{resource_id}.lock")

    # ── cursor / watermark ───────────────────────────────────────────────
    def get_cursor(self, product_id: str, build_id: str, stream: str) -> Optional[Cursor]:
        keeping = self._keeping.get((product_id, build_id, stream))
        if keeping and keeping.anew:
            return keeping.instead
        d = _read_json(self._cursor_path(product_id, build_id, stream))
        with contextlib.suppress(KeyError, TypeError):  # no position, as a damaged file is none
            return Cursor(stream=d["stream"], value=d["value"], updated_at=d["updated_at"])
        return keeping.instead if keeping else None

    def positions(
        self, product_id: str, build_id: str, stream: str, own: str = ""
    ) -> List[KeptPosition]:
        """Every position kept for ``stream``: the build's own first, then the one in the folder
        ``own``, then the one of each other place, up to :data:`MAX_PLACES`. A file that holds no
        position is passed over, and so is a link that leads out of the store (``_confine`` raises
        a ``ValueError``)."""
        # Its own is asked for by name: with a place for each run it can be past the last one.
        folders = dict.fromkeys(["", own])
        with contextlib.suppress(OSError):
            places = self._build_dir(product_id, build_id) / PLACES_FOLDER
            others = sorted(entry.name for entry in places.iterdir())[:MAX_PLACES]
            folders.update(dict.fromkeys(others))
        kept = (self._kept_in(product_id, build_id, stream, folder) for folder in folders)
        return [position for position in kept if position is not None]

    def _kept_in(
        self, product_id: str, build_id: str, stream: str, folder: str
    ) -> Optional[KeptPosition]:
        with contextlib.suppress(KeyError, ValueError, OSError):
            path = self._cursor_path(product_id, build_id, stream, folder)
            d = _read_json(path) if path.stat().st_size <= MAX_RECORD_BYTES else None
            if isinstance(d, dict):
                place, environment = d.get("place"), d.get("environment")
                return KeptPosition(
                    folder,
                    place if isinstance(place, str) else None,
                    environment if isinstance(environment, str) else None,
                    str(d.get("run") or ""),
                    Cursor(str(d["stream"]), d["value"], str(d["updated_at"])),
                )
        return None

    def is_unreadable(self, product_id: str, build_id: str, stream: str, folder: str) -> bool:
        """Whether the file of a position is there and no position can be read from it: it is
        damaged, or longer than :data:`MAX_RECORD_BYTES`."""
        try:
            there = self._cursor_path(product_id, build_id, stream, folder).exists()
        except (ValueError, OSError):  # a link that leads out of the store is no file of it
            return False
        return there and self._kept_in(product_id, build_id, stream, folder) is None

    def is_another_json(self, product_id: str, build_id: str, stream: str, folder: str) -> bool:
        """Whether the file of a position is JSON and holds none, such as one without its value."""
        path = self._cursor_path(product_id, build_id, stream, folder)
        d = _read_json(path)
        if d is None:  # no file, no JSON, or the word null
            return path.is_file() and path.read_bytes().strip() == b"null"
        return not (isinstance(d, dict) and {"stream", "value", "updated_at"} <= d.keys())

    def has_place(self, product_id: str, build_id: str, folder: str) -> bool:
        """Whether ``folder`` is there among the places of a build, with or without a position."""
        return (self._build_dir(product_id, build_id) / PLACES_FOLDER / folder).is_dir()

    def keep_position_in(
        self,
        product_id: str,
        build_id: str,
        stream: str,
        folder: str,
        place: str,
        environment: Optional[str] = None,
        *,
        run: str = "",
        instead: Optional[Cursor] = None,
        anew: bool = False,
        unproven: bool = False,
    ) -> None:
        """Read and write the position of ``stream`` in ``folder`` from now on, and write
        ``place``, ``environment`` and ``run`` beside it, for an ``unproven`` one only once it
        moves. ``instead`` counts while the folder has none, and with ``anew`` one that is there
        does not count. Nothing is written before a run has landed its rows."""
        self._keeping[(product_id, build_id, stream)] = _Keeping(
            folder, place, environment, run, instead, anew, unproven
        )

    def position_file(
        self, product_id: str, build_id: str, stream: str, folder: Optional[str] = None
    ) -> str:
        """The file of a position as a message names it, beside the contract: the one in
        ``folder``, or the one that this run keeps."""
        path = self._cursor_path(product_id, build_id, stream, folder).resolve()
        return f".fluid/{path.relative_to(self.root.resolve()).as_posix()}"

    def go_on_after(self, product_id: str, build_id: str, cursor: Cursor) -> None:
        """Let this run go on after ``cursor``, which it found in the place itself, and keep the
        next position where :meth:`keep_position_in` says."""
        key = (product_id, build_id, cursor.stream)
        self._keeping[key] = replace(self._keeping[key], instead=cursor, anew=True)

    def set_cursor(self, product_id: str, build_id: str, cursor: Cursor) -> None:
        # Capture the previous cursor value BEFORE writing the new one
        # so we can detect a rewind (reprocess) and mark every
        # downstream product that ``consumes[]`` from this product
        # dirty. See ``build_runners._replay`` for the marker contract.
        prev = self.get_cursor(product_id, build_id, cursor.stream)
        keeping = self._keeping.get((product_id, build_id, cursor.stream))
        beside = {}
        if keeping and not (keeping.unproven and prev is not None and prev.value == cursor.value):
            said = ("place", "environment", "run")
            beside = {name: getattr(keeping, name) for name in said}
        _atomic_write_json(
            self._cursor_path(product_id, build_id, cursor.stream), {**_to_dict(cursor), **beside}
        )
        if keeping:  # the folder has a position now
            kept = replace(keeping, instead=None, anew=False)
            self._keeping[(product_id, build_id, cursor.stream)] = kept

        if prev is None:
            return

        try:
            from ._replay import detect_cursor_rewind, mark_downstream_dirty
        except Exception:  # pragma: no cover — defensive
            return

        if not detect_cursor_rewind(old_cursor_value=prev.value, new_cursor_value=cursor.value):
            return

        # Workspace root is the parent of ``.fluid/runs/...``. The
        # state store is rooted at ``.fluid/runs``; walk up two to
        # land on the workspace dir that holds ``*.fluid.yaml``.
        workspace_root = self.root.parent.parent if self.root.name == "runs" else self.root.parent
        try:
            mark_downstream_dirty(
                workspace_root=workspace_root,
                upstream_product_id=product_id,
                upstream_build_id=build_id,
                upstream_stream=cursor.stream,
                old_cursor_value=prev.value,
                new_cursor_value=cursor.value,
            )
        except Exception as exc:  # pragma: no cover — defensive
            # Marking dirty must never block the cursor write itself.
            # Log + continue so the runner can finish its commit.
            import logging as _lg

            _lg.getLogger("fluid.build_runners._state").debug(
                "replay_mark_failed: product=%s error=%s", product_id, exc
            )

    def get_watermark(self, product_id: str, build_id: str, stream: str) -> Optional[Watermark]:
        d = _read_json(self._watermark_path(product_id, build_id, stream))
        if d is None:
            return None
        return Watermark(
            stream=d["stream"], kind=d["kind"], value=d["value"], updated_at=d["updated_at"]
        )

    def set_watermark(self, product_id: str, build_id: str, watermark: Watermark) -> None:
        _atomic_write_json(
            self._watermark_path(product_id, build_id, watermark.stream), _to_dict(watermark)
        )

    # ── run record ───────────────────────────────────────────────────────
    def write_run_record(self, product_id: str, build_id: str, run_record: Dict[str, Any]) -> None:
        run_id = run_record["run_id"]
        # Defence-in-depth: run records carry runner facets (e.g. a Kafka
        # Connect task-failure ``trace``) that can embed connector config —
        # database passwords, S3 keys, ``sasl.jaas.config``. This record is
        # written via ``json.dumps`` and never flows through the logging
        # ``SecretRedactingFilter``, so redact here — the single chokepoint
        # every runner's run-record write funnels through — before it lands
        # on disk. ``redact_value`` recurses through the dict/list/str shape
        # and is idempotent, so re-redacting an already-clean record is safe.
        #
        # The record is also bound to this product and build and signed with this machine's
        # key (``fluid_build.util.record_trust``), so ``fluid verify`` reads it back only from
        # the folder it was written for. ``sign`` replaces any field a writer already added.
        from fluid_build.util import record_trust

        record = record_trust.bind(redact_value(run_record), product_id, build_id)
        try:
            record = record_trust.sign(record)
        except record_trust.RecordTrustError as exc:
            _LOG.warning("%s; this run record is written without this machine's check", exc)
        _atomic_write_json(self._run_record_path(product_id, build_id, run_id), record)

    def read_run_record(
        self, product_id: str, build_id: str, run_id: str
    ) -> Optional[Dict[str, Any]]:
        return _read_json(self._run_record_path(product_id, build_id, run_id))

    def read_run_record_strict(
        self,
        product_id: str,
        build_id: str,
        run_id: str,
        *,
        retention_horizon: str = "P30D",
    ) -> Dict[str, Any]:
        """Read a run record or raise ``StaleReplayError`` when missing.

        Replay paths (``fluid apply --replay --run-id X``) need to fail
        loudly when the requested run is past retention so the user gets
        the five-field Panel instead of a silent empty manifest. The
        retention_horizon string is included in the error so the user
        knows how to extend retention if they want to keep replaying old
        runs.
        """
        rec = self.read_run_record(product_id, build_id, run_id)
        if rec is not None:
            return rec
        from fluid_build._errors import StaleReplayError

        raise StaleReplayError.for_run(run_id=run_id, retention_horizon=retention_horizon)

    def list_runs(
        self, product_id: str, build_id: str, limit: int = 50, after: str = ""
    ) -> List[Dict[str, Any]]:
        """The records of the last runs, the newest first: at most ``limit``, and none that is
        not newer than the run ``after``. The ids of runs sort by their time."""
        runs_dir = self._build_dir(product_id, build_id) / "runs"
        if not runs_dir.exists():
            return []
        records = []
        for p in sorted(runs_dir.glob("*.json"), reverse=True):
            if p.stem <= after:
                break
            d = _read_json(p)
            if d is not None:
                records.append(d)
            if len(records) >= limit:
                break
        return records

    # ── lock ─────────────────────────────────────────────────────────────
    @contextlib.contextmanager
    def acquire_lock(
        self,
        scope: str,
        resource_id: str,
        timeout_seconds: int = DEFAULT_LEASE_SECONDS,
        on_contended: str = "abort",
    ) -> ContextManager[RunLock]:
        path = self._lock_path(scope, resource_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        lease_until = now + timeout_seconds

        existing = _read_json(path)
        if existing is not None:
            existing_lease = float(existing.get("lease_until", 0.0))
            if now < existing_lease:
                # Still held.
                if on_contended == "abort":
                    raise LockHeldError.for_resource(
                        holder=str(existing.get("holder") or "?"),
                        scope=scope,
                        resource_id=resource_id,
                    )
                elif on_contended == "queue":
                    # Simple busy-wait; production-quality version uses fs notify.
                    while now < existing_lease:
                        time.sleep(0.5)
                        now = time.time()
                        existing = _read_json(path)
                        if existing is None:
                            break
                        existing_lease = float(existing.get("lease_until", 0.0))
                # else "replace": fall through and overwrite.

        holder = f"pid-{os.getpid()}"
        record = {
            "holder": holder,
            "scope": scope,
            "resource_id": resource_id,
            "acquired_at": now,
            "acquired_at_iso": utc_now_iso(),
            "lease_until": lease_until,
            "lease_until_iso": utc_now_iso(),
            "lease_seconds": timeout_seconds,
        }
        _atomic_write_json(path, record)
        lock = RunLock(
            holder=holder,
            acquired_at=record["acquired_at_iso"],
            lease_seconds=timeout_seconds,
            scope=scope,
            resource_id=resource_id,
        )
        try:
            yield lock
        finally:
            try:
                # Only remove if we still hold it.
                cur = _read_json(path)
                if cur is not None and cur.get("holder") == holder:
                    path.unlink(missing_ok=True)
            except Exception:
                pass


# ── reading run records back ─────────────────────────────────────────────


@dataclass
class TrustedRuns:
    """The run records of one build that may be used as evidence, newest first.

    ``skipped`` is ``(file name, carries a check)`` of each record that was found and not
    used: one that does not parse, is too large, carries no check of this machine's, was
    written for another product or build, or was edited. Only names, never a value.
    """

    records: List[Dict[str, Any]] = field(default_factory=list)
    skipped: List[Tuple[str, bool]] = field(default_factory=list)

    @property
    def latest(self) -> Optional[Dict[str, Any]]:
        return self.records[0] if self.records else None


_SHOWN_NAME = re.compile(r"[A-Za-z0-9._-]{1,128}")


def shown_record_name(name: str) -> str:
    """`` (<name>)`` for a message naming a record file, or ``""`` for a name that is not a
    plain file name: a name found on disk is shown only when it cannot carry anything else."""
    return f" ({name})" if _SHOWN_NAME.fullmatch(name) else ""


def run_records_dir(workdir: Path, product_id: str, build_id: str) -> Path:
    """Where the records of one build are, beside the contract."""
    return Path(workdir) / ".fluid" / "runs" / product_id / build_id / "runs"


def read_record_file(path: Path) -> Optional[Dict[str, Any]]:
    """The JSON object in the regular file at ``path``, read through one descriptor and at most
    :data:`MAX_RECORD_BYTES`; ``None`` for anything else (a link, a pipe, a device, a folder, a
    larger file, text that does not parse). A pipe is opened without waiting for a writer."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RECORD_BYTES:
                return None
            raw = handle.read(MAX_RECORD_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_RECORD_BYTES:
        return None
    try:
        record = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def read_usable_record(
    path: Path, product_id: str, build_id: str
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """``(record, carries_check)``: the record at ``path`` when it is a JSON object of a size
    forge writes, kept under its own run id, bound to this product and build and signed by this
    machine, else ``None``. A record under another name (an older one put back under a newer
    name, which would sort as the latest run) is not used."""
    from fluid_build.util import record_trust

    record = read_record_file(path)
    if record is None:
        return None, False
    if record.get("run_id") == path.stem and record_trust.is_trusted_for(
        record, product_id, build_id
    ):
        return record, True
    return None, record_trust.FIELD in record


def iter_usable_records(
    workdir: Path, product_id: str, build_id: str, skipped: List[Tuple[str, bool]]
) -> Iterator[Dict[str, Any]]:
    """The build's usable run records, newest to oldest (run ids sort by time), with no limit
    on how many are looked at, so records this machine did not sign cannot push a signed one
    out. Each one passed over is added to ``skipped``."""
    runs_dir = run_records_dir(workdir, product_id, build_id)
    try:
        names = sorted(
            (p for p in runs_dir.glob("*.json") if p.is_file()), key=lambda p: p.name, reverse=True
        )
    except (OSError, ValueError):
        return
    for path in names:
        record, checked = read_usable_record(path, product_id, build_id)
        if record is None:
            skipped.append((path.name, checked))
            continue
        yield record


def latest_trusted_run_record(workdir: Path, product_id: str, build_id: str) -> TrustedRuns:
    """The build's latest run record, when this machine signed it for this product and build.

    ``TrustedRuns.records`` holds that one record, or nothing when the newest record is not
    usable: a newer record this machine did not sign may be a later run's (another machine's,
    or one whose key could not be kept), so an older signed record does not stand in for the
    latest run. ``skipped`` names the records passed over, so the caller can say why a check
    could not be made.
    """
    out = TrustedRuns()
    for record in iter_usable_records(workdir, product_id, build_id, out.skipped):
        if not out.skipped:
            out.records.append(record)
        break
    return out


def run_record_entries(
    workdir: Path, product_id: str, build_id: str, limit: int
) -> Tuple[List[Optional[Dict[str, Any]]], List[Tuple[str, bool]]]:
    """The build's newest ``limit`` run record files, newest first: each the record when it is
    usable (as :func:`read_usable_record`), else ``None`` in its place, so a caller that reads
    runs in order can tell that a run it may not trust came between the ones it can. The second
    item is ``(file name, carries a check)`` of each ``None``."""
    runs_dir = run_records_dir(workdir, product_id, build_id)
    try:
        names = sorted(
            (p for p in runs_dir.glob("*.json") if p.is_file()), key=lambda p: p.name, reverse=True
        )[:limit]
    except (OSError, ValueError):
        return [], []
    entries: List[Optional[Dict[str, Any]]] = []
    skipped: List[Tuple[str, bool]] = []
    for path in names:
        record, checked = read_usable_record(path, product_id, build_id)
        entries.append(record)
        if record is None:
            skipped.append((path.name, checked))
    return entries, skipped
