# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Run ``fluid profile`` on the benchmark's tables, one fresh process per run, and record it.

Each run is one child process: its wall time from the parent's clock, its own peak resident
memory from ``os.wait4`` (exactly that child, not every child so far), and, for an
output-checked profile, the read, measure and check seconds ``--timings`` prints per table. A
private release prints no timings (they follow the row count), so only its wall time and peak
are kept.

The DuckDB floor is the same aggregate shapes the profile measures (counts, nulls, exact distinct
counts, sums, min and max, discrete quartiles, the two largest values, value histograms and the
counts at the extremes), as two queries over the 16-column table, on one thread and on every
core; and the read stage alone, every value fetched into Python. It is what the measure stage
could cost, not a profile: it forms no output check.
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from benchmarks.profiler import data

FORMAT = "fluid-profile-bench/1"
HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
RELEASE_FIXTURES = REPO / "tests" / "profiler" / "fixtures" / "release"

# The scales of each case, by preset. ``audit`` is the set the reference numbers were taken on;
# ``smoke`` is small enough for a pull request's CI run.
PRESETS: Dict[str, Dict[str, Sequence[int]]] = {
    "smoke": {"wide": (20_000,), "release": (20_000,), "related": (2_000,)},
    "audit": {
        "wide": (100_000, 1_000_000),
        "release": (100_000, 1_000_000),
        "related": (20_000, 100_000, 300_000),
    },
}

_TABLE_TIMINGS = re.compile(
    r"Timings for (?P<table>\S+): read (?P<read>[\d.]+) s, measure (?P<measure>[\d.]+) s, "
    r"check (?P<check>[\d.]+) s\."
)
_DOCUMENT_TIMINGS = re.compile(
    r"Timings for the document: write (?P<write>[\d.]+) s; total (?P<total>[\d.]+) s\."
)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_NUMBERS = ("order_id", "customer_id", "store_id", "quantity", "amount", "discount", "tax")
_CATEGORIES = ("market", "channel", "status", "sku", "note", "is_member")
_TIMES = ("order_date", "created_at", "shipped_at")


_PREPARE_IN_CHILD = (
    "import json, sys; from pathlib import Path; from benchmarks.profiler import run; "
    "run.prepare_scales(Path(sys.argv[1]), json.loads(sys.argv[2]))"
)


@dataclass
class Case:
    """One benchmark case: a name, the rows it reads, and the arguments after ``fluid profile``."""

    name: str
    kind: str
    rows: int
    argv: List[str]
    timed: bool
    record: Optional[Path] = None
    meta: Dict[str, Any] = field(default_factory=dict)


def prepare(work: Path, preset: str) -> List[Case]:
    """Write the preset's tables under *work* (each once) and return its cases, in run order."""
    return prepare_scales(work, PRESETS[preset])


def prepare_scales(work: Path, scales: Mapping[str, Sequence[int]]) -> List[Case]:
    """:func:`prepare` for the scales of each shape (``wide``, ``release``, ``related``: the billing tables)."""
    tables = work / "data"
    tables.mkdir(parents=True, exist_ok=True)
    out = work / "out"
    out.mkdir(parents=True, exist_ok=True)
    return [
        *_wide_cases(tables, out, scales["wide"]),
        *_release_cases(tables, out, scales["release"]),
        *_related_cases(tables, out, scales["related"]),
    ]


def _wide_cases(tables: Path, out: Path, scales: Sequence[int]) -> List[Case]:
    """The output-checked profile of the 16-column table, one case per scale."""
    cases: List[Case] = []
    for rows in scales:
        path = tables / f"wide-{rows}.parquet"
        if not path.exists():
            data.write_wide(path, rows)
        cases.append(
            Case(
                name=f"wide-{rows}",
                kind="output-checked, 1 table x 16 columns",
                rows=rows,
                argv=[
                    str(HERE / "wide.fluid.yaml"),
                    "--source",
                    f"wide={path}",
                    "--allow-non-dp-release",
                    "--timings",
                    "--out",
                    str(out / f"wide-{rows}.profile.json"),
                ],
                timed=True,
            )
        )
    return cases


def _release_cases(tables: Path, out: Path, scales: Sequence[int]) -> List[Case]:
    """The private release of the six-column orders table, one case per scale."""
    cases: List[Case] = []
    for rows in scales:
        path = tables / f"orders-{rows}.parquet"
        if not path.exists():
            data.write_orders(path, rows)
        record = out / f"release-{rows}.record.json"
        cases.append(
            Case(
                name=f"release-{rows}",
                kind="private release, 1 table x 6 columns, rho 1, unit key customer_id",
                rows=rows,
                argv=[
                    str(RELEASE_FIXTURES / "orders.fluid.yaml"),
                    "--request",
                    str(RELEASE_FIXTURES / "orders.profile-request.yml"),
                    "--source",
                    f"orders={path}",
                    "--privacy-unit",
                    "orders",
                    "--unit-key",
                    "customer_id",
                    "--max-rows-per-unit",
                    "3",
                    "--rho",
                    "1",
                    "--release-record",
                    str(record),
                    "--out",
                    str(out / f"release-{rows}.profile.json"),
                ],
                timed=False,
                record=record,
            )
        )
    return cases


def _related_cases(tables: Path, out: Path, scales: Sequence[int]) -> List[Case]:
    """The five billing tables, output-checked and as a release, two cases per scale."""
    cases: List[Case] = []
    related = tables / "billing"
    if scales and not (related / "billing.profile-request.yml").exists():  # written last
        data.write_related_contract(related)
    for units in scales:
        folder = related / f"accounts-{units}"
        counts_file = folder / "counts.json"
        if not counts_file.exists():
            counts = data.write_related(folder, units)
            partial = counts_file.with_name("counts.json.partial")
            partial.write_text(json.dumps(counts, sort_keys=True), encoding="utf-8")
            partial.replace(counts_file)  # last: the folder's tables are whole
        counts = json.loads(counts_file.read_text(encoding="utf-8"))
        rows = sum(counts.values())
        sources: List[str] = []
        for table in data.BILLING_TABLES:
            sources += ["--source", f"{table}={folder / (table + '.parquet')}"]
        common = [
            str(related / "billing.fluid.yaml"),
            "--request",
            str(related / "billing.profile-request.yml"),
            *sources,
        ]
        cases.append(
            Case(
                name=f"billing-{units}",
                kind="output-checked, 5 related tables, rich request",
                rows=rows,
                argv=[
                    *common,
                    "--allow-non-dp-release",
                    "--timings",
                    "--out",
                    str(out / f"billing-{units}.profile.json"),
                ],
                timed=True,
                meta={"tables": counts},
            )
        )
        record = out / f"billing-release-{units}.record.json"
        cases.append(
            Case(
                name=f"billing-release-{units}",
                kind="private release, 5 related tables following invoices (3) and lines (2)",
                rows=rows,
                argv=[
                    *common,
                    "--privacy-unit",
                    "account",
                    "--follow",
                    "account.id=invoice.account_id:3",
                    "--follow",
                    "invoice.invoice_id=line.invoice_id:2",
                    "--rho",
                    "1",
                    "--release-record",
                    str(record),
                    "--out",
                    str(out / f"billing-release-{units}.profile.json"),
                ],
                timed=False,
                record=record,
                meta={"tables": counts},
            )
        )
    return cases


def run_case(fluid: Sequence[str], case: Case, *, timeout: float) -> Dict[str, Any]:
    """One run of *case* in a fresh process: wall seconds, peak MiB, exit code, stage timings."""
    if case.record is not None and case.record.exists():
        case.record.unlink()  # a release record is created once, never overwritten
    env = dict(os.environ)
    env.setdefault("FLUID_FORGE_NO_WELCOME", "1")
    env.setdefault("COLUMNS", "200")
    # Without bytecode written, every run would compile every module again: a cost no
    # installed fluid pays.
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as log:
        started = time.perf_counter()
        child = subprocess.Popen(
            [*fluid, "profile", *case.argv], stdout=log, stderr=subprocess.STDOUT, env=env
        )
        reaped = threading.Event()
        guard = threading.Lock()

        def stop() -> None:
            # A signal, never a wait: only wait4 below reaps the child, so it reads its usage.
            with guard:
                if not reaped.is_set():
                    _signal(child.pid, signal.SIGKILL)

        watchdog = threading.Timer(timeout, stop)
        watchdog.start()
        try:
            # wait4 reaps this one child and returns its own usage (Popen.wait would reap it
            # without the usage, and RUSAGE_CHILDREN holds the largest child so far)
            _, status, usage = os.wait4(child.pid, 0)
        except BaseException:
            stop()  # interrupted: leave no profile running to load the next timing
            os.waitpid(child.pid, 0)
            reaped.set()
            raise
        finally:
            watchdog.cancel()
        with guard:
            reaped.set()
        wall = time.perf_counter() - started
        child.returncode = os.waitstatus_to_exitcode(status)
        log.seek(0)
        output = log.read()
    result: Dict[str, Any] = {
        "rc": child.returncode,
        "wall_s": round(wall, 3),
        "peak_mib": round(peak_bytes(usage.ru_maxrss) / 2**20, 1),
    }
    if case.timed:
        result["stages"] = parse_timings(output)
        if child.returncode == 0 and not result["stages"]["tables"]:
            result["problem"] = "no timings were printed"
    if not passed(result):
        result["tail"] = _ANSI.sub("", output)[-2000:]
    return result


def passed(result: Dict[str, Any]) -> bool:
    """A run that exited 0 and printed what it was asked to."""
    return result["rc"] == 0 and "problem" not in result


def _signal(pid: int, sig: int) -> None:
    """Send *sig* to *pid*, unless it has already exited and been reaped.

    The watchdog and the cleanup path can both signal a run that has just ended on its own; a
    run that is gone has nothing left to stop, so that is not an error.
    """
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, sig)


def peak_bytes(ru_maxrss: int) -> int:
    """``ru_maxrss`` in bytes: macOS reports bytes, Linux KiB."""
    return int(ru_maxrss) if sys.platform == "darwin" else int(ru_maxrss) * 1024


def parse_timings(output: str) -> Dict[str, Any]:
    """The ``--timings`` lines: per table read, measure and check seconds, and their sums."""
    text = _ANSI.sub("", output)
    tables = {
        m["table"]: {k: float(m[k]) for k in ("read", "measure", "check")}
        for m in _TABLE_TIMINGS.finditer(text)
    }
    stages: Dict[str, Any] = {
        stage: round(sum(t[stage] for t in tables.values()), 2)
        for stage in ("read", "measure", "check")
    }
    document = _DOCUMENT_TIMINGS.search(text)
    if document:
        stages["write"] = float(document["write"])
        stages["total"] = float(document["total"])
    stages["tables"] = tables
    return stages


def floor(path: Path, *, repeat: int = 3) -> List[Dict[str, Any]]:
    """The DuckDB floor over one 16-column table: best of *repeat*, 1 thread and every core."""
    import duckdb

    rows: List[Dict[str, Any]] = []
    source = data._sql_path(path)
    every = os.cpu_count() or 1
    for threads in sorted({1, every}):
        con = duckdb.connect()
        con.execute(f"SET threads = {threads}")
        one = f"SELECT {_floor_select()} FROM '{source}'"
        two = f"SELECT {_floor_extremes(source)} FROM '{source}'"
        best = None
        for _ in range(repeat):
            started = time.perf_counter()
            con.execute(one).fetchall()
            con.execute(two).fetchall()
            took = time.perf_counter() - started
            best = took if best is None else min(best, took)
        con.close()
        rows.append({"what": "aggregates", "threads": threads, "best_s": round(best, 3)})
    con = duckdb.connect()
    con.execute("SET threads = 1")
    started = time.perf_counter()
    records = con.execute(f"SELECT * FROM '{source}'").fetchall()
    took = time.perf_counter() - started
    del records
    con.close()
    rows.append({"what": "fetch every value into Python", "threads": 1, "best_s": round(took, 3)})
    return rows


def _q(column: str) -> str:
    return '"' + column + '"'


def _floor_select() -> str:
    parts = ["count(*)"]
    for c in map(_q, _NUMBERS):
        parts += [
            f"count({c})",
            f"count(DISTINCT {c})",
            f"sum({c})",
            f"min({c})",
            f"max({c})",
            f"quantile_disc({c}, [0.25, 0.5, 0.75])",
            f"max({c}, 2)",
            f"sum(floor({c} * 65536)::HUGEINT)",
        ]
    for c in map(_q, _CATEGORIES):
        parts += [f"count({c})", f"count(DISTINCT {c})", f"histogram({c})"]
    for c in map(_q, _TIMES):
        parts += [
            f"count({c})",
            f"count(DISTINCT {c})",
            f"min({c})",
            f"max({c})",
            f"quantile_disc({c}, [0.25, 0.5, 0.75])",
            f"histogram(date_trunc('month', {c}))",
        ]
    return ", ".join(parts)


def _floor_extremes(source: str) -> str:
    parts = []
    for c in map(_q, _NUMBERS + _TIMES):
        parts += [
            f"count(*) FILTER (WHERE {c} = (SELECT min({c}) FROM '{source}'))",
            f"count(*) FILTER (WHERE {c} = (SELECT max({c}) FROM '{source}'))",
        ]
    return ", ".join(parts)


def environment(fluid: Sequence[str]) -> Dict[str, Any]:
    """What the numbers were taken on: no path, host name or user."""
    from importlib.metadata import version as installed

    version = subprocess.run(
        [*fluid, "--version"], capture_output=True, text=True, check=False
    ).stdout.strip()
    try:
        load = [round(x, 1) for x in os.getloadavg()]
    except OSError:
        load = []
    return {
        "python": platform.python_version(),
        "platform": f"{platform.system()} {platform.machine()}",
        "cpus": os.cpu_count(),
        "duckdb": installed("duckdb"),
        "fluid": _ANSI.sub("", version).splitlines()[-1] if version else "",
        "load_average": load,
        "threads_env": {
            k: os.environ.get(k)
            for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")
            if os.environ.get(k)
        },
    }


def run(
    *,
    work: Path,
    preset: str,
    repeat: int,
    fluid: Optional[Sequence[str]] = None,
    only: Optional[Sequence[str]] = None,
    with_floor: bool = True,
    timeout: float = 1800.0,
    say=print,
) -> Dict[str, Any]:
    """Prepare, run every case *repeat* times and the floor once; the results document."""
    fluid = list(fluid or [_default_fluid()])
    # The tables are written in a child: DuckDB's memory would otherwise stay in this process,
    # and on Linux a child spawned from it starts its peak memory at this process's own.
    subprocess.run(
        [sys.executable, "-c", _PREPARE_IN_CHILD, str(work), json.dumps(PRESETS[preset])],
        cwd=REPO,
        check=True,
    )
    cases = prepare(work, preset)
    if only:
        cases = [c for c in cases if any(re.search(p, c.name) for p in only)]
        if not cases:
            raise SystemExit(f"no case matches {', '.join(only)}")
    results: Dict[str, Any] = {
        "format": FORMAT,
        "preset": preset,
        "environment": environment(fluid),
        "cases": [],
    }
    for case in cases:
        runs = []
        for _ in range(repeat):
            runs.append(run_case(fluid, case, timeout=timeout))
            say(_line(case, runs[-1]))
        entry = {"name": case.name, "kind": case.kind, "rows": case.rows, "runs": runs}
        entry.update(case.meta)
        entry["summary"] = summarise(runs)
        results["cases"].append(entry)
    if with_floor:
        widest = max(PRESETS[preset]["wide"])
        path = work / "data" / f"wide-{widest}.parquet"
        if path.exists():
            results["floor"] = {"table": f"wide-{widest}", "rows": widest, "runs": floor(path)}
            for row in results["floor"]["runs"]:
                say(
                    f"floor wide-{widest}: {row['what']}, {row['threads']} threads: {row['best_s']} s"
                )
    return results


def summarise(runs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Medians over the runs that exited 0."""
    good = [r for r in runs if passed(r)]
    if not good:
        return {"ok": 0}
    out: Dict[str, Any] = {
        "ok": len(good),
        "wall_s": round(statistics.median(r["wall_s"] for r in good), 3),
        "peak_mib": round(statistics.median(r["peak_mib"] for r in good), 1),
    }
    if all("stages" in r for r in good):
        for stage in ("read", "measure", "check"):
            out[f"{stage}_s"] = round(statistics.median(r["stages"][stage] for r in good), 2)
    return out


def _line(case: Case, result: Dict[str, Any]) -> str:
    text = f"{case.name} ({case.rows:,} rows): rc {result['rc']}, {result['wall_s']:.2f} s"
    text += f", peak {result['peak_mib']:.0f} MiB"
    stages = result.get("stages")
    if stages:
        text += ", " + ", ".join(f"{k} {stages[k]:.2f} s" for k in ("read", "measure", "check"))
    return text


def _default_fluid() -> str:
    """The ``fluid`` beside this interpreter, else the one on PATH."""
    beside = Path(sys.executable).with_name("fluid")
    if beside.exists():
        return str(beside)
    found = shutil.which("fluid")
    if not found:
        raise SystemExit("no fluid executable: pass --fluid")
    return found
