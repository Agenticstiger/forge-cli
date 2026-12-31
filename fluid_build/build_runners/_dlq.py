# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Dead-Letter Queue writer.

Records failing PII classification, schema validation, quality gates, or
destination write are routed here. Each DLQ record carries: payload,
failure reason, hook chain trace, run id, timestamp.

When ``maxRecordsBeforeAbort`` is exceeded, the run transitions to
``failed`` and the lock is released — the runner consults
``DLQOverflowError`` to decide.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shlex
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

# Re-exported from the typed-error catalog so a single class name has a
# single class identity. Keeping the symbol here lets existing
# ``from fluid_build.build_runners._dlq import DLQOverflowError`` imports
# (e.g., in meltano/runner.py) keep working unchanged.
from fluid_build._errors import DLQOverflowError  # noqa: E402,F401
from fluid_build.util.location_scheme import has_scheme

from ._acquisition_common import utc_now_iso

# ``dlq/<run-id>/.owner`` names the product behind a run's dead letters; the retention sweep
# reads it to hold the folder to that product's ``dlq`` period.
from ._retention import OWNER_FILE, read_owner_marker


@dataclass
class DLQConfig:
    enabled: bool = True
    sink_format: str = "ndjson"  # "ndjson" | "json" | "parquet"
    location: Optional[str] = None  # absolute or s3:// URI
    max_records_before_abort: int = 10_000
    alert_on: List[str] = None  # type: ignore[assignment]
    #: The field that raises the cap, as an overflow names it: empty where there is none.
    cap_setting: str = "delivery.dlq.maxRecordsBeforeAbort"

    @classmethod
    def from_dict(cls, d: Optional[Dict[str, Any]]) -> "DLQConfig":
        d = d or {}
        sink = d.get("sink") or {}
        return cls(
            enabled=bool(d.get("enabled", True)),
            sink_format=sink.get("format", "ndjson"),
            location=sink.get("location"),
            max_records_before_abort=int(d.get("maxRecordsBeforeAbort", 10_000)),
            alert_on=list(d.get("alertOn", [])),
        )


LOG = logging.getLogger("fluid.acquire.dlq")

#: A stream is often a path (``./data/people.csv``): these would end the name of its file.
#: Windows refuses more of them in a name, and reads ``C:name`` as a file on drive C.
_NOT_IN_A_NAME = "/\\" + (':*?"<>|' if os.name == "nt" else "")
#: A file name holds 255 bytes: this much, ``.ndjson`` and a number.
_MAX_STEM_BYTES = 240


def _file_stem(stream: str) -> str:
    """``stream`` as a file name in the run's folder: as it is when it already is one, else
    with each path separator, control character and ``%`` written as ``%XX``."""
    unsafe = [c in _NOT_IN_A_NAME or unicodedata.category(c) in ("Cc", "Cs") for c in stream]
    stem = stream
    if any(unsafe):
        stem = "".join(
            (
                "".join(f"%{byte:02X}" for byte in c.encode("utf-8", "surrogatepass"))
                if bad or c == "%"
                else c
            )
            for c, bad in zip(stream, unsafe, strict=True)
        )
    encoded = stem.encode("utf-8")
    if len(encoded) <= _MAX_STEM_BYTES:
        return stem
    digest = hashlib.sha256(stream.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return f"{encoded[: _MAX_STEM_BYTES - 17].decode('utf-8', 'ignore')}~{digest}"


def state_root_flag(root: Path) -> List[str]:
    """``--state-root`` for a ``fluid runs`` command that reads ``root``; nothing when it is
    the one the command reads by itself, ``./.fluid``."""
    default = (Path.cwd() / ".fluid").resolve()
    return [] if Path(root).resolve() == default else ["--state-root", str(root)]


def _marker_body(run_id: str, product_id: str, build_id: str) -> Dict[str, Any]:
    body: Dict[str, Any] = {"run_id": run_id, "product_id": product_id}
    if build_id:
        body["build_id"] = build_id
    return body


def _write_owner(folder: Path, run_id: str, product_id: str, build_id: str) -> None:
    """Leave ``folder/.owner`` naming the product (and build) that wrote the dead letters.

    The envelope of a dead letter carries the run id and no product, and the run record that
    does name the product is swept sooner than the dead letters, so for most of their life the
    owner of a folder would be unknown to the sweep. The file is made with ``O_EXCL``, so the
    first writer of a run keeps its claim, and never through a link.

    A run id is one product's. When a second product writes under the same one, the claim of
    the first is not the whole truth and the marker says the folder is shared (no owner: the
    sweep then holds it for the longest period any product declared, as it would with no
    marker). A marker the sweep would not believe (left empty by a crash, on a file system with
    no hard links) is replaced by this writer's claim. A marker that cannot be written costs the
    sweep its certainty and never the run: it is logged and the run goes on.
    """
    path = folder / OWNER_FILE
    claim = _marker_body(run_id, product_id, build_id)
    try:
        _create_marker(path, claim)
        return
    except FileExistsError:
        # A marker is already there: read it below and decide whose claim it is.
        pass
    except OSError as exc:
        LOG.warning("dlq.owner.write_failed run_id=%s err=%s", run_id, type(exc).__name__)
        return
    state, owner = read_owner_marker(folder)
    if state == "shared" or (state == "owner" and owner == product_id):
        return
    body = claim if state == "invalid" else {"run_id": run_id, "shared": True}
    try:
        _replace_marker(path, body)
    except OSError as exc:
        LOG.warning("dlq.owner.write_failed run_id=%s err=%s", run_id, type(exc).__name__)


def _marker_flags() -> int:
    return os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)


def _write_new(path: Path, body: Dict[str, Any]) -> None:
    """Make ``path`` with ``body``, or raise ``FileExistsError`` when it is there."""
    fd = os.open(path, _marker_flags(), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(body, sort_keys=True) + "\n")


def _create_marker(path: Path, body: Dict[str, Any]) -> None:
    """Make ``path`` holding ``body``, or raise ``FileExistsError`` when it is there.

    The marker is written beside ``path`` and linked into place, which fails when ``path``
    exists and otherwise shows the whole file at once: a second writer or the sweep never reads
    a marker that is still empty, and a crash leaves no empty marker. A file system with no hard
    links gets the file made in place."""
    staged = path.with_name(f"{OWNER_FILE}.tmp-{uuid.uuid4().hex}")
    try:
        _write_new(staged, body)
        os.link(staged, path)
    except FileExistsError:
        raise
    except OSError:
        # No hard links here (or the staged file could not be written): make the marker in place.
        with contextlib.suppress(OSError):
            staged.unlink()
        _write_new(path, body)
        return
    finally:
        with contextlib.suppress(OSError):
            staged.unlink()


def _replace_marker(path: Path, body: Dict[str, Any]) -> None:
    """Put ``body`` at ``path`` in one step (a file beside it, then a rename), so a reader sees
    the old marker or the new one and never half of either."""
    staged = path.with_name(f"{OWNER_FILE}.tmp-{uuid.uuid4().hex}")
    try:
        _write_new(staged, body)
        os.replace(staged, path)
    except OSError:
        with contextlib.suppress(OSError):
            staged.unlink()
        raise


class DLQWriter:
    """Append-only JSONL writer at ``location/<run-id>/<stream>.ndjson``. A stream whose
    name is no file name gets one made of it (:func:`_file_stem`); each line names its stream.

    Parquet sink is left for a later pass; NDJSON is universal and works
    on any object store via standard fs.

    File handles are cached per-stream and held open for the life of the
    writer so high-throughput batches don't pay an open/close syscall
    per record. Call :meth:`close` (or use ``with`` semantics by
    holding the writer in a try/finally) to flush + release the handles.

    ``product_id`` (and ``build_id``) name the writer's product: they are written to
    ``<run-id>/.owner`` so the retention sweep keeps the folder for that product's ``dlq``
    period. A writer that is not told its product writes no marker.
    """

    def __init__(
        self,
        config: DLQConfig,
        run_id: str,
        default_root: Path,
        *,
        product_id: str = "",
        build_id: str = "",
    ):
        self.config = config
        self.run_id = run_id
        loc = config.location
        self.product_id = product_id
        #: The state root ``fluid runs logs`` reads these records from, else ``None``.
        self._state_root: Optional[Path] = None
        if loc is None or has_scheme(loc, "s3", "gs", "azure"):
            # Cloud sinks are deferred — fall back to local file under .fluid/dlq.
            base = default_root / "dlq"
            self._state_root = default_root
        else:
            base = Path(loc)
        self.root = base / run_id
        self.root.mkdir(parents=True, exist_ok=True)
        if product_id:
            _write_owner(self.root, run_id, product_id, build_id)
        self.count = 0
        self._handles: Dict[str, Any] = {}
        # The file of each stream, and the names taken as a disk that ignores case and
        # Unicode form (the macOS default) compares them.
        self._files: Dict[str, str] = {}
        self._taken: Set[str] = set()

    def _file_of(self, stream: str) -> str:
        """The name of ``stream``'s file, which no other stream of this writer has."""
        name = self._files.get(stream)
        if name is None:
            stem = _file_stem(stream)
            name, number = f"{stem}.ndjson", 2
            while unicodedata.normalize("NFD", name).casefold() in self._taken:
                name, number = f"{stem}~{number}.ndjson", number + 1
            self._taken.add(unicodedata.normalize("NFD", name).casefold())
            self._files[stream] = name
        return name

    def _handle_for(self, stream: str):
        h = self._handles.get(stream)
        if h is None:
            path = self.root / self._file_of(stream)
            h = path.open("a", encoding="utf-8")
            self._handles[stream] = h
        return h

    def open(self, stream: str) -> None:
        """Open ``stream``'s file now, so that one that cannot be written raises here."""
        if self.config.enabled:
            self._handle_for(stream)

    def overflows(self, more: int) -> bool:
        """Whether ``more`` records would pass ``maxRecordsBeforeAbort``."""
        return self.config.enabled and self.count + more > self.config.max_records_before_abort

    def append(
        self,
        stream: str,
        record: Dict[str, Any],
        reason: str,
        hook_trace: Optional[List[str]] = None,
    ) -> None:
        if not self.config.enabled:
            return
        envelope = {
            "run_id": self.run_id,
            "stream": stream,
            "timestamp": utc_now_iso(),
            "reason": reason,
            "hook_trace": hook_trace or [],
            "record": record,
        }
        h = self._handle_for(stream)
        h.write(json.dumps(envelope, sort_keys=True) + "\n")
        # Flush so external readers (verify probes, alert handlers) see
        # the new line immediately. The OS still buffers the actual
        # write to disk; flush() only pushes Python's stdio buffer.
        h.flush()
        self.count += 1
        if self.count > self.config.max_records_before_abort:
            self.close()
            raise DLQOverflowError.for_run(
                count=self.count,
                cap=self.config.max_records_before_abort,
                alerts=list(self.config.alert_on or []),
                folder=str(self.root),
                command=self._read_command(),
                cap_setting=self.config.cap_setting,
            )

    def _read_command(self) -> str:
        """The command that prints this run's records, as a person types it, else ``""``."""
        if self._state_root is None:
            return ""
        command = ["fluid", "runs", "logs", self.product_id or "<product>", "--component", "dlq"]
        command += ["--run-id", self.run_id, *state_root_flag(self._state_root)]
        return shlex.join(command)

    def close(self) -> None:
        """Flush + close all open per-stream file handles."""
        for h in self._handles.values():
            try:
                h.flush()
                h.close()
            except Exception:  # noqa: BLE001
                pass
        self._handles.clear()

    def __enter__(self) -> "DLQWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:  # noqa: D401
        # Best-effort flush on GC. Tests rely on file contents being
        # readable mid-test; close() makes that explicit, but keep the
        # safety net for forgotten handles.
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass

    def total(self) -> int:
        return self.count


def process_batch_with_dlq(
    *,
    records: List[Dict[str, Any]],
    hook_chain: Any,  # HookChain — kept loose to avoid import cycle
    dlq_writer: Optional["DLQWriter"],
    alerter: Optional[Any] = None,  # Alerter
    stream: str,
    run_id: str,
    product_id: str = "",
    build_id: str = "",
    ctx: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Run the hook chain over ``records`` and route DLQ items to the writer + alerter.

    Returns the post-hook ``records`` list ready for destination write.

    This is the canonical glue between the per-batch hook chain and the
    DLQ + alerting subsystems. Runners that have row-level visibility
    (Meltano / Singer, dlt, Kafka Connect with custom transforms) call
    this once per batch. Bulk-SQL runners (DuckDB COPY, Airbyte
    SQL-target) need a different integration that runs hooks against a
    materialized DuckDB view; not in this helper.
    """
    from ._alerter import AlertEvent  # local to avoid import cycle

    result = hook_chain.run(records, ctx)
    if not result.dlq:
        return result.records
    if dlq_writer is None:
        return result.records

    by_reason: Dict[str, int] = {}
    for entry in result.dlq:
        rec = entry.get("record", entry)
        reason = entry.get("reason", "hook_chain_dropped")
        trace = entry.get("hook_trace") or []
        try:
            dlq_writer.append(stream, rec, reason, trace)
        except Exception as exc:  # noqa: BLE001
            # Re-raise overflow so the runner can transition to FAILED;
            # other writer errors are best-effort and logged.
            from . import _dlq

            if isinstance(exc, _dlq.DLQOverflowError):
                raise
        by_reason[reason] = by_reason.get(reason, 0) + 1

    if alerter is not None and (ctx or {}).get("alert_on"):
        alert_on = set(ctx.get("alert_on", []))  # type: ignore[union-attr]
        for reason, count in by_reason.items():
            if reason in alert_on:
                alerter.fire(
                    AlertEvent(
                        run_id=run_id,
                        product_id=product_id,
                        build_id=build_id,
                        category=reason,
                        severity="warn",
                        message=f"{count} record(s) routed to DLQ: {reason}",
                        count=count,
                        extras={"stream": stream},
                    )
                )
    return result.records
